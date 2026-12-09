# -*- coding: utf-8 -*-
from modules import prompts as p
from pathlib import Path
import json
import re
import requests
from modules import runtime, settings
from modules.api.client import (make_payload, image_supported, BASE_URL, STRICT_BASE_URL,
                                REPLY_TOOL, reply_tool, parse_structured_reply, parse_strict_arguments, StructuredReplyError)
from modules.cache.statistics import log_usage
from modules.cache.prefix import log_prefix
from modules.context.builder import memory_sections, inject_memory, log_injection
from modules.context.budget import input_budget, size_messages
from modules.memory_bank.temporal import record_date
from datetime import datetime
from modules import memory as shared_memory
import time
from modules.logger import _log_text, logger
from modules.prompts import ADMIN_MODE_PROMPT, EMOTION_AXIS_RULES, _build_followup_guidance, _emotion_axis_context
from modules.settings import MAX_COMPLETION_TOKENS, MODEL, REQUEST_TIMEOUT_SECONDS, TEMPERATURE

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
    text = text or p.IMAGE_ONLY_USER_MESSAGE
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
        if settings.MEMORY_ENABLED and (day:=record_date(item)) is not None:
            record["对话日期"] = day.isoformat()
        records.append(record)

    if not records:
        if current_label and current_label != "主人此刻对你说":
            return str(current_label) + "：\n" + (current_text or p.IMAGE_ONLY_USER_MESSAGE)
        return current_text or p.IMAGE_ONLY_USER_MESSAGE

    return (
        p.GROUP_HISTORY_CONTEXT_PROMPT + "\n<past_dialogue_json>\n"
        + json.dumps(records, ensure_ascii=False, separators=(",", ":"))
        + "\n</past_dialogue_json>\n\n"
        + str(current_label or "主人此刻对你说") + "：\n"
        + (current_text or p.IMAGE_ONLY_USER_MESSAGE)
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
                   max_tokens=MAX_COMPLETION_TOKENS, temperature=TEMPERATURE,
                   *, api_key=None, model=None, actor=None, thinking=False, structured=None, strict_tool=None, participation=False):
    """Same HTTP/response path; memory has explicit independent credentials."""
    model = model if model is not None else MODEL
    if structured is not None and strict_tool is not None:
        raise ValueError("不得同时指定聊天与自定义严格输出")
    use_strict = structured is not None or strict_tool is not None
    base_url = STRICT_BASE_URL if use_strict else BASE_URL
    endpoint = base_url + '/chat/completions'
    actor = actor or runtime.BOT_NAME
    if actor == '记忆库' and not api_key:
        raise RuntimeError('缺少独立记忆 API Token')
    key = runtime.BOT_DEEPSEEK_API_KEY if api_key is None else api_key
    if use_strict:
        thinking = False
    headers = {'Authorization': 'Bearer {}'.format(key), 'Content-Type': 'application/json'}
    payload = make_payload(model, messages, temperature, max_tokens, thinking)
    if structured is not None:
        payload["tools"] = [reply_tool(autonomous=structured, participation=participation)]
        payload["tool_choice"] = {"type": "function", "function": {"name": REPLY_TOOL}}
    elif strict_tool is not None:
        payload["tools"] = [strict_tool]
        payload["tool_choice"] = {"type": "function", "function": {"name": strict_tool["function"]["name"]}}
    budget = input_budget(model,max_tokens)
    # For text-only calls guard known model limits. Image base64 is not a text token count.
    if budget and not any(isinstance(m.get('content'),list) for m in messages) and size_messages(messages)>budget:
        raise RuntimeError('请求超过模型保守输入预算，请缩短消息或切换长上下文模型')

    started_at = time.perf_counter()
    logger.info(
        "DeepSeek API 请求开始 | context=%s | model=%s | endpoint=%s | timeout=%ss | thinking=%s | input_chars=%s | request_messages=%s",
        request_context,
        model,
        "/beta/chat/completions" if use_strict else "/chat/completions",
        REQUEST_TIMEOUT_SECONDS,
        thinking,
        len(user_text),
        max(0, len(messages) - 1),
    )

    try:
        response = requests.post(
            endpoint,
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

    if settings.CACHE_ENABLED:
        log_usage(data.get("usage"),model,actor,request_context)

    choices = data.get("choices")
    if strict_tool is not None:
        choice = choices[0] if isinstance(choices, list) and len(choices) == 1 else None
        return parse_strict_arguments(choice, strict_tool["function"]["name"])
    if structured is not None:
        choice = choices[0] if isinstance(choices, list) and len(choices) == 1 else None
        result = parse_structured_reply(choice, autonomous=structured, participation=participation)
        logger.info("DeepSeek 严格输出校验通过 | context=%s | bot=%s | chars=%s | emotion=%s | continue=%s | participate=%s | next_speaker=%s",
                    request_context, actor, len(result["reply"]), result["emotion_score"],
                    result.get("continue_dialogue"), result.get("should_reply"), result.get("next_speaker"))
        return result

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
            request_context, list(data.keys()), finish_reason, model,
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
    *,
    autonomous=False,
    memory_event_id=None,
    autonomous_query=None,
    participation=False,
):
    """普通返回二元组；可选参与返回三元组；自主返回四元组。"""
    prompt = runtime.SYSTEM_PROMPT
    fixed_output = "\n" + p.EMOTION_OUTPUT_PROTOCOL_PROMPT
    if participation:
        fixed_output += "\n" + p.PARTICIPATION_OUTPUT_PROMPT
    if autonomous:
        fixed_output += "\n" + p.AUTONOMOUS_OUTPUT_PROMPT
    if settings.CACHE_ENABLED:
        prompt += "\n\n" + EMOTION_AXIS_RULES + fixed_output
        log_prefix(prompt, runtime.BOT_NAME, request_context)
    if group_mode:
        if input_label == "当前自主聊天任务":
            prompt += "\n\n" + p.AUTONOMOUS_CHAT_CONTEXT_PROMPT + "\n角色：" + runtime.BOT_NAME
        else:
            prompt += "\n\n" + p.GROUP_CHAT_CONTEXT_PROMPT + "\n角色：" + runtime.BOT_NAME
    if group_mode and paired_first_reply:
        prompt += _build_followup_guidance(paired_first_reply)
    if participation:
        prompt += "\n" + p.PARTICIPATION_PROMPT
    if life_prompt:
        prompt += "\n\n" + str(life_prompt).strip()
    if _single_voice_retry:
        prompt += "\n" + p.SINGLE_SPEAKER_RETRY_PROMPT

    if settings.CACHE_ENABLED:
        prompt += "\n你的上一轮情感数值是：{:+d}。".format(emotion_score)
    else:
        prompt += _emotion_axis_context(emotion_score) + fixed_output
    # 置于原有提示词之后，明确本轮行为模式；原有系统提示词字符串完全不变。
    admin_prompt = _get_admin_mode_prompt()
    if admin_prompt:
        prompt += admin_prompt
        logger.info("本轮已启用无条件执行模式 | bot=%s | context=%s", runtime.BOT_NAME, request_context)
    messages = [{"role": "system", "content": prompt}]
    reminder = "\n\n" + p.EMOTION_OUTPUT_REMINDER_PROMPT
    if autonomous:
        reminder += "\n" + p.AUTONOMOUS_OUTPUT_REMINDER_PROMPT
    if participation:
        reminder += "\n" + p.PARTICIPATION_OUTPUT_REMINDER_PROMPT
    history, summary, recalls = [], "", ""
    if group_mode:
        history = list(conversation_history or [])
        memory_trace = {}
        summary, recalls = memory_sections(user_text, history, memory_trace, autonomous=autonomous,
                                           event_id=memory_event_id, autonomous_query=autonomous_query)
        date_context = "【当前本地日期】" + datetime.now(settings.LIFE_TIMEZONE).date().isoformat() + "\n" if settings.MEMORY_ENABLED else ""
        def build_user():
            return {"role":"user", "content":date_context + inject_memory(_build_shared_group_input(history,user_text,admin_mode=bool(admin_prompt),current_label=input_label), summary, recalls) + reminder}
        messages.append(build_user())
        budget = input_budget(MODEL, MAX_COMPLETION_TOKENS)
        if budget:
            # Drop optional memory first, then oldest complete history units. Never trim current input or paired guidance.
            if size_messages(messages)>budget and recalls:
                recalls=''; messages[-1]=build_user()
            if size_messages(messages)>budget and summary:
                summary=''; messages[-1]=build_user()
            while size_messages(messages)>budget and len(history)>1:
                history.pop(0)
                if len(history)>1 and history[0].get('role')=='assistant' and history[0].get('source')!='autonomous':
                    history.pop(0)
                messages[-1]=build_user()
            if size_messages(messages)>budget:
                raise RuntimeError('当前消息和必要提示词超过模型输入预算')
        log_injection(memory_trace, summary, recalls, request_context)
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

    if not group_mode:
        if messages[-1]["role"] == "user":
            messages[-1]["content"] += reminder
        else:
            messages.append({"role": "user", "content": reminder.strip()})

    # 视觉请求只修改当前 user 消息：历史 JSON 只含文本，不含 Base64。
    if image_data_urls and image_supported(MODEL):
        if not messages or messages[-1]["role"] != "user":
            messages.append({"role": "user", "content": user_text or p.IMAGE_ONLY_USER_MESSAGE})
        current_text = messages[-1]["content"]
        mixed_content = [{"type": "text", "text": current_text or p.IMAGE_ONLY_USER_MESSAGE}]
        for data_url in image_data_urls:
            mixed_content.append({"type": "image_url", "image_url": {"url": data_url}})
        messages[-1]["content"] = mixed_content

    # A failed/truncated strict result may be regenerated once, before any QQ
    # send. There is no separate emotion-only request and no raw-text fallback.
    try:
        result = _deepseek_text(messages, request_context, user_text,
                                structured=autonomous, participation=participation)
        reply = result["reply"]
        if group_mode and _single_speaker_prefix(reply)[1]:
            # Do not keep a truncated prefix with an emotion/decision computed
            # for discarded text. Retry the complete structured output instead.
            raise StructuredReplyError("回复包含多人对白标签")
    except StructuredReplyError as exc:
        logger.warning("严格回复无效 | context=%s | reason=%s", request_context, exc)
        if not _single_voice_retry:
            return call_deepseek(
                user_text, request_context + "/reply_retry", conversation_history,
                group_mode, image_data_urls, True, paired_first_reply, emotion_score,
                life_prompt, input_label, autonomous=autonomous,
                memory_event_id=memory_event_id, autonomous_query=autonomous_query, participation=participation,
            )
        raise
    if autonomous:
        return reply, result["emotion_score"], result["continue_dialogue"], result["next_speaker"]
    if participation:
        return reply, result["emotion_score"], result["should_reply"]
    return reply, result["emotion_score"]
