# -*- coding: utf-8 -*-
from pathlib import Path
import json
import re
import requests
from modules import runtime
from modules import memory as shared_memory
import time
from modules.emotion import _extract_emotion_score, _parse_score_only
from modules.logger import _log_text, logger
from modules.prompts import (
    ADMIN_MODE_PROMPT,
    AUTONOMOUS_CHAT_CONTEXT_PROMPT,
    EMOTION_OUTPUT_PROTOCOL_PROMPT,
    EMOTION_RECOVERY_CONTEXT_PROMPT,
    EMOTION_RECOVERY_OUTPUT_PROMPT,
    EMOTION_RECOVERY_SYSTEM_PROMPT,
    GROUP_CHAT_CONTEXT_PROMPT,
    GROUP_HISTORY_CONTEXT_PROMPT,
    IMAGE_ONLY_USER_MESSAGE,
    SINGLE_SPEAKER_RETRY_PROMPT,
    _build_followup_guidance,
    _emotion_axis_context,
)
from modules.settings import DEEPSEEK_API_URL, DEEPSEEK_BASE_URL, ENABLE_THINKING, MAX_COMPLETION_TOKENS, MODEL, REQUEST_TIMEOUT_SECONDS, TEMPERATURE

# ============================================================
# 6. DeepSeek API 调用（同步请求，由 asyncio.to_thread 执行）
# ============================================================
# 某些旧版模型上下文把“另一个 Bot 的发言”冒充成 API user 消息，
# 容易使模型模仿这些身份标签，输出整段多人剧本。以下只负责
# 从新回复和传入模型的旧历史中识别并隔离这种特定格式，不改 JSON。
_MULTISPEAKER_LINE = re.compile(
    r"(?m)^[ \t]*(?:"
    r"[\[【]\s*(?:群内机器人|群成员|群友|用户|机器人)"
    r"[^\]】\n]{0,90}[\]】]"
    r"|(?:香子兰(?:喵)?|巧克力(?:喵)?|群成员|用户|主人)\s*[：:]"
    r")"
)


def _single_speaker_prefix(text):
    """返回首次多人对话标签之前的本角色台词，以及是否出现串场格式。"""
    match = _MULTISPEAKER_LINE.search(text or "")
    if match is None:
        return (text or "").strip(), False
    return text[:match.start()].strip(), True


def _format_admin_user_command(text):
    """仅为发给 DeepSeek 的本轮用户输入添加命令前缀，避免重复添加。"""
    text = text or IMAGE_ONLY_USER_MESSAGE
    if text.lstrip().startswith("【用户命令】"):
        return text
    return "【用户命令】 " + text


def _build_shared_group_input(history, current_text, admin_mode=False, current_label="主人此刻对你说"):
    """把多人的历史作为带说话者的“资料”，绝不模拟其他人的 API role。"""
    turns = [item for item in (history or []) if isinstance(item, dict)]
    # 调用方通常传入 history + 当前 user。本条只在底部出现一次。
    if (turns and turns[-1].get("role") == "user"
            and turns[-1].get("content") == current_text):
        turns = turns[:-1]

    # 先用原始文本排除历史里的本轮重复消息，再添加仅供 API 使用的标记。
    if admin_mode:
        current_text = _format_admin_user_command(current_text)

    records = []
    for item in turns:
        content = item.get("content")
        role = item.get("role")
        if role not in ("user", "assistant") or not isinstance(content, str) or not content.strip():
            continue
        if role == "assistant":
            # 历史中已经被串场污染的回答，不再作为示范传播给模型。
            content, contaminated = _single_speaker_prefix(content)
            if contaminated and not content:
                continue
            speaker = item.get("bot_name")
            speaker = speaker.strip() if isinstance(speaker, str) and speaker.strip() else "未知角色"
            record = {"身份": "角色", "说话者": speaker[:40], "内容": content}
        else:
            speaker = item.get("username")
            speaker = speaker.strip() if isinstance(speaker, str) and speaker.strip() else "主人"
            record = {"身份": "真人", "说话者": speaker[:40], "内容": content}
        records.append(record)

    if not records:
        if current_label and current_label != "主人此刻对你说":
            return str(current_label) + "：\n" + (current_text or IMAGE_ONLY_USER_MESSAGE)
        return current_text or IMAGE_ONLY_USER_MESSAGE

    return (
        GROUP_HISTORY_CONTEXT_PROMPT
        + "\n<past_dialogue_json>\n"
        + json.dumps(records, ensure_ascii=False, separators=(",", ":"))
        + "\n</past_dialogue_json>\n\n"
        + str(current_label or "主人此刻对你说") + "：\n"
        + (current_text or IMAGE_ONLY_USER_MESSAGE)
    )


# ============================================================
# 双 @ 自然接话：只为同一轮的第二位角色提供任务导向，不做机械相似度重试。
# 不修改共享 JSON 结构；仍使用现有跨进程回复锁保证先后顺序。
# ============================================================
_DUAL_REPLY_MATCH_WINDOW_SECONDS = 30.0


def _normalize_same_question(text):
    """忽略两个 QQ 应用可能保留不同 @ 标签的差异，不篡改原始记忆。"""
    text = re.sub(r"<@!?[^>]+>", "", text or "")
    text = re.sub(r"@\s*(?:香子兰(?:喵)?|巧克力(?:喵)?)", "", text)
    return re.sub(r"\s+", "", text)


def _find_first_reply_for_same_turn(history, current_text, self_bot_name, storage_path, last_group_turn_at=None):
    """检测第二位 Bot：最近一轮是其他角色回答了与当前完全相同的提问。

    不依靠两套 QQ API 的 group_openid / message.id 相等，因为可能并不相同。
    只有最新的 user -> assistant 成对记录匹配、且最近群聊结束在 30 秒内才启用。
    这是无公共消息 ID 情况下的保守判定，不强行把其他旧对话视为双 @。
    """
    if not isinstance(history, list) or len(history) < 2:
        return None
    user, reply = history[-2], history[-1]
    if user.get("role") != "user" or reply.get("role") != "assistant":
        return None
    other_name = reply.get("bot_name")
    if other_name not in ("香子兰", "巧克力") or other_name == self_bot_name:
        return None
    previous_text = user.get("content", "")
    if not isinstance(previous_text, str) or not isinstance(current_text, str):
        return None
    normalized_now = _normalize_same_question(current_text)
    if not normalized_now or normalized_now != _normalize_same_question(previous_text):
        return None
    try:
        timestamp = Path(storage_path).stat().st_mtime if last_group_turn_at is None else last_group_turn_at
        age = time.time() - timestamp
    except OSError:
        return None
    if not 0 <= age <= _DUAL_REPLY_MATCH_WINDOW_SECONDS:
        return None
    previous_answer, contaminated = _single_speaker_prefix(reply.get("content", ""))
    if not previous_answer.strip():
        return None
    return {"bot_name": other_name, "reply": previous_answer.strip()[:800]}


def _deepseek_text(messages, request_context, user_text,
                   max_tokens=MAX_COMPLETION_TOKENS, temperature=TEMPERATURE):
    """复用原本正常工作的 DeepSeek 普通文本接口，不发送 response_format。"""
    headers = {
        "Authorization": "Bearer {}".format(runtime.BOT_DEEPSEEK_API_KEY),
        "Content-Type": "application/json",
    }
    payload = {
        "model": MODEL,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
        # DeepSeek 当前文档中的思考模式格式；false 时明确关闭思考模式。
        "thinking": {"type": "enabled" if ENABLE_THINKING else "disabled"},
    }

    started_at = time.perf_counter()
    logger.info(
        "DeepSeek API 请求开始 | context=%s | model=%s | endpoint=%s | timeout=%ss | thinking=%s | input_chars=%s | request_messages=%s",
        request_context,
        MODEL,
        DEEPSEEK_API_URL.replace(DEEPSEEK_BASE_URL, ""),
        REQUEST_TIMEOUT_SECONDS,
        ENABLE_THINKING,
        len(user_text),
        max(0, len(messages) - 1),
    )

    try:
        response = requests.post(
            DEEPSEEK_API_URL,
            headers=headers,
            json=payload,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
    except requests.exceptions.Timeout as exc:
        elapsed = time.perf_counter() - started_at
        logger.error(
            "DeepSeek API 请求超时 | context=%s | elapsed=%.2fs | timeout=%ss | error=%s",
            request_context, elapsed, REQUEST_TIMEOUT_SECONDS, exc,
        )
        raise RuntimeError(
            "DeepSeek API 请求超时（等待 {} 秒）；请检查网络连接、代理设置或稍后重试。".format(
                REQUEST_TIMEOUT_SECONDS
            )
        ) from exc
    except requests.exceptions.SSLError as exc:
        elapsed = time.perf_counter() - started_at
        logger.error(
            "DeepSeek API TLS/SSL 连接失败 | context=%s | elapsed=%.2fs | error=%s",
            request_context, elapsed, exc,
        )
        raise RuntimeError("连接 DeepSeek API 时发生 TLS/SSL 错误：{}".format(exc)) from exc
    except requests.exceptions.ConnectionError as exc:
        elapsed = time.perf_counter() - started_at
        logger.error(
            "DeepSeek API 网络连接失败 | context=%s | elapsed=%.2fs | error=%s",
            request_context, elapsed, exc,
        )
        raise RuntimeError("连接 DeepSeek API 失败：{}".format(exc)) from exc
    except requests.exceptions.RequestException as exc:
        elapsed = time.perf_counter() - started_at
        logger.error(
            "DeepSeek API HTTP 客户端请求失败 | context=%s | elapsed=%.2fs | error_type=%s | error=%s",
            request_context, elapsed, type(exc).__name__, exc,
        )
        raise RuntimeError("DeepSeek API 请求失败（{}）：{}".format(type(exc).__name__, exc)) from exc

    elapsed = time.perf_counter() - started_at
    logger.info(
        "DeepSeek API 响应已收到 | context=%s | HTTP %s | elapsed=%.2fs | response_bytes=%s",
        request_context, response.status_code, elapsed, len(response.content or b""),
    )
    if not response.ok:
        # 只记录响应正文，不记录 Authorization 头或 API Key。
        logger.error(
            "DeepSeek API 返回 HTTP 错误 | context=%s | status=%s | body=%s",
            request_context, response.status_code, response.text[:1200],
        )
        raise RuntimeError(
            "DeepSeek API 返回 HTTP {}: {}".format(response.status_code, response.text[:1200])
        )

    try:
        data = response.json()
    except ValueError as exc:
        logger.exception("DeepSeek API 返回无效 JSON | context=%s", request_context)
        raise RuntimeError("DeepSeek API 返回的不是有效 JSON：{}".format(response.text[:500])) from exc

    if not isinstance(data, dict):
        raise RuntimeError("DeepSeek API 返回了非预期的 JSON 类型：{}".format(type(data).__name__))

    choices = data.get("choices")
    answer = ""
    finish_reason = None
    if isinstance(choices, list) and choices:
        first_choice = choices[0] or {}
        if isinstance(first_choice, dict):
            finish_reason = first_choice.get("finish_reason")
            message = first_choice.get("message") or {}
            if isinstance(message, dict):
                content = message.get("content")
                if isinstance(content, str):
                    answer = content.strip()
                elif isinstance(content, list):
                    # 为兼容可能返回文本分块的 API 网关，拼接 content 文本块。
                    parts = []
                    for part in content:
                        if isinstance(part, str):
                            parts.append(part)
                        elif isinstance(part, dict) and isinstance(part.get("text"), str):
                            parts.append(part["text"])
                    answer = "".join(parts).strip()

    if not answer:
        logger.error(
            "DeepSeek API 响应中没有可用文本 | context=%s | response_keys=%s | finish_reason=%s | model=%s",
            request_context, list(data.keys()), finish_reason, MODEL,
        )
        raise RuntimeError(
            "DeepSeek API 已返回响应，但没有可用文本；finish_reason={}，请检查模型及 API 响应。".format(
                finish_reason
            )
        )

    usage = data.get("usage") or {}
    total_tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
    logger.info(
        "DeepSeek API 文本提取成功 | context=%s | elapsed=%.2fs | output_chars=%s | total_tokens=%s | finish_reason=%s",
        request_context, time.perf_counter() - started_at, len(answer), total_tokens, finish_reason,
    )
    return answer


def _recover_emotion_score(previous_score, chat_messages, reply, request_context, user_text):
    """Request a missing numeric emotion value without changing the generated reply."""
    prompt = EMOTION_RECOVERY_SYSTEM_PROMPT + _emotion_axis_context(previous_score)
    context_text = [
        EMOTION_RECOVERY_CONTEXT_PROMPT,
        "<role_context>",
        runtime.SYSTEM_PROMPT,
        "</role_context>",
        "<turn_context>",
    ]
    images = []
    for item in chat_messages[1:]:
        content = item["content"]
        if isinstance(content, str):
            context_text.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    context_text.append(part["text"])
                elif isinstance(part, dict) and part.get("type") == "image_url":
                    images.append(part)
    context_text += [
        "</turn_context>",
        "<generated_reply>",
        reply,
        "</generated_reply>",
        EMOTION_RECOVERY_OUTPUT_PROMPT,
    ]
    user_content = "\n".join(context_text)
    if images:
        user_content = [{"type": "text", "text": user_content}] + images
    evidence = [{"role": "system", "content": prompt}, {"role": "user", "content": user_content}]
    try:
        raw = _deepseek_text(evidence, request_context + "/emotion_score", user_text,
                             max_tokens=256, temperature=0.3)
        score = _parse_score_only(raw)
        if score is not None:
            return score
        logger.warning("DeepSeek 补取情感数值格式无效 | context=%s | raw=%s", request_context, _log_text(raw[:100]))
    except RuntimeError as exc:
        logger.warning("DeepSeek 补取情感数值失败 | context=%s | error=%s", request_context, str(exc)[:200])
    return None

def _get_admin_mode_prompt():
    """每一轮重新读取共享开关；关闭时返回空字符串。"""
    try:
        return "\n\n" + ADMIN_MODE_PROMPT if shared_memory.context_memory.read_admin_mode() else ""
    except (OSError, ValueError, TimeoutError):
        logger.exception("读取无条件执行模式失败；本轮使用原有人格 | bot=%s", runtime.BOT_NAME)
        return ""


def call_deepseek(
    user_text: str,
    request_context: str = "unknown",
    conversation_history=None,
    group_mode=False,
    image_data_urls=None,
    _single_voice_retry=False,
    paired_first_reply=None,
    emotion_score=0,
    life_prompt="",
    input_label="主人此刻对你说",
):
    """普通文本回复 + 隐藏分数标记；每轮优先只调用一次 DeepSeek。"""
    prompt = runtime.SYSTEM_PROMPT
    if group_mode:
        prompt += "\n\n" + (
            AUTONOMOUS_CHAT_CONTEXT_PROMPT
            if input_label == "当前自主聊天任务"
            else GROUP_CHAT_CONTEXT_PROMPT
        )
        if paired_first_reply:
            prompt += _build_followup_guidance(paired_first_reply)
    if life_prompt:
        prompt += "\n\n" + str(life_prompt).strip()
    if _single_voice_retry:
        prompt += "\n\n" + SINGLE_SPEAKER_RETRY_PROMPT

    prompt += _emotion_axis_context(emotion_score)
    prompt += "\n\n" + EMOTION_OUTPUT_PROTOCOL_PROMPT
    # 追加用户配置的模式字符串；模式状态与提示词内容分离。
    admin_prompt = _get_admin_mode_prompt()
    if admin_prompt:
        prompt += admin_prompt
        logger.info("本轮已启用无条件执行模式 | bot=%s | context=%s", runtime.BOT_NAME, request_context)
    messages = [{"role": "system", "content": prompt}]
    if group_mode:
        # 关键修复：将有说话者标记的历史放在一个数据段里，
        # 当前真人消息保持为唯一的本轮 user 输入，而不是把其他 Bot 冒充 user。
        messages.append({
            "role": "user",
            "content": _build_shared_group_input(conversation_history, user_text, admin_mode=bool(admin_prompt), current_label=input_label),
        })
    elif conversation_history:
        # 私聊维持原有行为：不读取群聊记忆，保留当前 user 内容。
        for item in conversation_history:
            if not isinstance(item, dict):
                continue
            role, content = item.get("role"), item.get("content")
            if role in ("user", "assistant") and isinstance(content, str) and content.strip():
                messages.append({"role": role, "content": content})
    else:
        messages.append({"role": "user", "content": user_text})

    # 私聊同样只标记本轮真实用户消息，不修改传入的历史。
    if admin_prompt and not group_mode:
        if messages[-1]["role"] == "user" and messages[-1]["content"] == user_text:
            messages[-1]["content"] = _format_admin_user_command(user_text)
        else:
            messages.append({"role": "user", "content": _format_admin_user_command(user_text)})

    # 视觉请求只修改当前 user 消息：历史 JSON 只含文本，不含 Base64。
    if image_data_urls:
        if not messages or messages[-1]["role"] != "user":
            messages.append({"role": "user", "content": user_text or IMAGE_ONLY_USER_MESSAGE})
        current_text = messages[-1]["content"]
        mixed_content = [{"type": "text", "text": current_text or IMAGE_ONLY_USER_MESSAGE}]
        for data_url in image_data_urls:
            mixed_content.append({"type": "image_url", "image_url": {"url": data_url}})
        messages[-1]["content"] = mixed_content

    answer = _deepseek_text(messages, request_context, user_text)
    reply, next_score = _extract_emotion_score(answer)
    if not reply:
        # 数字单独返回不能当作聊天台词；重新生成一次正常台词。
        if not _single_voice_retry:
            return call_deepseek(user_text, request_context + "/reply_retry", conversation_history,
                                 group_mode, image_data_urls, True, paired_first_reply, emotion_score, life_prompt, input_label)
        raise RuntimeError("DeepSeek 没有生成可发送的角色台词")

    if group_mode:
        single_voice, leaked = _single_speaker_prefix(reply)
        if leaked:
            logger.warning(
                "检测到模型输出多人对白标签，已阻止原文发送 | context=%s | bot=%s | clean_prefix_chars=%s",
                request_context, runtime.BOT_NAME, len(single_voice),
            )
            if single_voice:
                # 保留当前角色已经生成的有效台词，丢弃之后由模型臆造的他人发言。
                reply = single_voice
            elif not _single_voice_retry:
                # 只有整条答复从伪造说话者标题开始时才额外重试一次。
                return call_deepseek(
                    user_text, request_context, conversation_history,
                    group_mode, image_data_urls, _single_voice_retry=True,
                    paired_first_reply=paired_first_reply, emotion_score=emotion_score,
                    life_prompt=life_prompt, input_label=input_label,
                )
            else:
                # 若原回复无法使用，不根据被丢弃的台词保存本轮分数。
                logger.error("角色回复连续两次出现多人对话标签，使用安全的单角色兜底 | context=%s", request_context)
                return "（轻轻歪头）主人，可以再说一遍吗喵~", None
            # 被截去的多人台词可能影响原判定，仅按实际保留的台词重新询问模型。
            next_score = None
    if next_score is None:
        logger.warning("DeepSeek 未提供有效情感标签，单独补取数字 | context=%s | bot=%s", request_context, runtime.BOT_NAME)
        next_score = _recover_emotion_score(
            emotion_score, messages, reply, request_context, user_text
        )
    return reply, next_score

