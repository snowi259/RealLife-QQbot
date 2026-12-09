# -*- coding: utf-8 -*-
from modules import prompts as p
import json
import hashlib
import asyncio
from modules import runtime
from modules import memory as shared_memory
import time
from modules.commands import COMMAND_EXECUTOR, CommandContext, command_router
from modules.deepseek import _find_first_reply_for_same_turn, call_deepseek
from modules.emotion import is_important_emotion
from modules.life.state import life_status_prompt
from modules.logger import _log_text, logger
from modules.media import _image_text_marker, download_qq_images_as_data_urls
from modules.settings import CONTEXT_HISTORY_LIMIT, CONTEXT_MEMORY_FILE

from modules.qq.text import REPLY_CHUNK_INTERVAL, split_reply_text
from modules.qq.coordination import reply_slot, finish_inflight, mark_failed_group_reply, failed_group_reply_pending

class ChatMixin:
    async def _image_recognition_allowed(self, context):
        from modules.api.client import image_supported
        from modules.settings import MODEL
        if not image_supported(MODEL):
            return False
        try:
            return await asyncio.to_thread(shared_memory.context_memory.read_image_recognition)
        except (OSError, ValueError, TimeoutError):
            logger.exception("无法确认识图状态，本轮禁止图片输入 | context=%s", context)
            return False

    async def _process_chat_message(
        self, session_key, context, user_text, chat_kind, send_reply,
        remember_group=False, image_urls=None, message=None, life_prompt="", user_timestamp=None, participation=False,
    ):
        """统一入口：沿用原双 Bot 路由和共享回复锁；本进程收到新消息时淘汰自己的旧请求。"""
        user_timestamp = user_timestamp if user_timestamp is not None else time.time()
        command_context = CommandContext(
            runtime.BOT_NAME, chat_kind, context, session_key, message
        )
        # 所有已注册指令仅由香子兰执行，巧克力不认领、不回复、不交给模型。
        if command_router.is_registered(user_text) and runtime.BOT_NAME != COMMAND_EXECUTOR:
            return
        # 保留香子兰自己的事件去重，防止全量和专用 @ 事件重复执行。
        if remember_group and message is not None and command_router.is_registered(user_text):
            group_id = getattr(message, "group_openid", "") or ""
            message_id = getattr(message, "id", None)
            command_key = "{}:{}".format(group_id, message_id) if message_id else None
            try:
                claimed = await asyncio.to_thread(shared_memory.context_memory.claim_command_once, command_key)
            except Exception:
                logger.exception("群聊指令跨进程去重失败，已阻止执行以避免重复副作用 | context=%s", context)
                return
            if not claimed:
                logger.info("同一条群聊指令已由另一个 Bot 处理，跳过重复执行 | bot=%s | context=%s", runtime.BOT_NAME, context)
                return
        if command_router.is_registered(user_text):
            # /r acknowledgement and all other command feedback share the same send barrier.
            async with reply_slot(self, group=remember_group, context=context):
                await finish_inflight(command_router.dispatch(user_text, command_context, send_reply))
            return

        if not user_text and not image_urls and not remember_group:
            async with reply_slot(self, group=False, context=context):
                await finish_inflight(send_reply("主人你好喵！", 1, True))
            return

        group_message_id = getattr(message, "id", None) if remember_group and message is not None else None
        if remember_group and group_message_id:
            is_latest = self._is_latest_local_group_message(group_message_id)
            if not is_latest:
                logger.info("新消息已取代当前群聊请求，跳过旧请求 | bot=%s | context=%s | message_id=%s",
                            runtime.BOT_NAME, context, group_message_id)
                return

        image_data_urls = []
        if image_urls and not await self._image_recognition_allowed(context):
            logger.info("识图已关闭，忽略图片附件 | context=%s", context)
            if not user_text:
                return
            image_urls = []
        if image_urls:
            try:
                # 沿用原有流程：在等待跨进程回复锁前完成附件读取。
                image_data_urls = await asyncio.to_thread(download_qq_images_as_data_urls, image_urls)
                logger.info("QQ %s图片读取成功 | context=%s | count=%s", chat_kind, context, len(image_data_urls))
            except Exception as exc:
                logger.warning("QQ %s图片读取失败 | context=%s | error=%s", chat_kind, context, str(exc)[:160])
                try:
                    async with reply_slot(self, group=remember_group, context=context,
                                          current=(lambda: self._is_latest_local_group_message(group_message_id)) if group_message_id else None) as acquired:
                        if acquired:
                            await finish_inflight(send_reply("这张图片暂时没法查看：{}。请重新发送喵~".format(str(exc)[:100]), 1, True))
                except Exception:
                    logger.exception("图片读取失败后向 QQ 发送提示失败 | context=%s", context)
                return

        # App-local IDs deduplicate same-app deliveries. Shared history pairs
        # the two bots' receipts using their receive timestamps under its write lock.
        group_id = getattr(message, "group_openid", None) if remember_group else None
        message_key = hashlib.sha256(json.dumps([str(group_id), str(group_message_id)], separators=(",", ":")).encode()).hexdigest() if group_id and group_message_id else None
        # Local message IDs are never compared between QQ applications for routing.
        current = (lambda: self._is_latest_local_group_message(group_message_id)) if group_message_id else None
        async with reply_slot(self, group=remember_group, context=context, current=current) as acquired:
            if acquired:
                await self._process_chat_message_locked(
                    session_key, context, user_text, chat_kind, send_reply,
                    remember_group=remember_group, image_data_urls=image_data_urls, life_prompt=life_prompt,
                    group_message_id=group_message_id, user_timestamp=user_timestamp, message_key=message_key, participation=participation,
                )

    async def _process_chat_message_locked(
        self, session_key, context, user_text, chat_kind, send_reply,
        remember_group, image_data_urls=None, life_prompt="", group_message_id=None, user_timestamp=None, message_key=None, participation=False,
    ):
        # 最新消息优先：本进程在等待回复锁期间若收到新消息，旧请求拿到锁后立即退出。
        if remember_group and group_message_id:
            try:
                is_latest = self._is_latest_local_group_message(group_message_id)
            except Exception:
                logger.exception(
                    "无法确认排队群消息是否最新，为避免发送过期回复而跳过 | bot=%s | context=%s | message_id=%s",
                    runtime.BOT_NAME, context, group_message_id,
                )
                return
            if not is_latest:
                logger.info(
                    "跳过已被新消息取代的排队请求 | bot=%s | context=%s | message_id=%s",
                    runtime.BOT_NAME, context, group_message_id,
                )
                return

        # 下载或等待回复锁期间开关可能已改变；在构造模型输入前重新确认。
        if image_data_urls and not await self._image_recognition_allowed(context):
            if not user_text:
                return
            image_data_urls = []
        sent_count = 0
        send_attempted = False
        sent_chunks = []
        try:
            if remember_group and not user_text and not image_data_urls:
                # 无正文的 @ 消息也在共享回复锁内发送，避免两个 Bot 并发发送默认问候。
                send_attempted = True
                await finish_inflight(send_reply("主人你好喵！", 1, True))
                return
            # 共享 JSON 只存文本，不存图片 URL / Base64。仅本轮 API 带图片。
            image_count = len(image_data_urls or [])
            memory_user_text = (
                ("{} {}".format(_image_text_marker(image_count), user_text)).strip()
                if image_count else user_text
            )
            request_user_text = (
                ("{} {}".format(memory_user_text, p.IMAGE_ONLY_USER_MESSAGE if not user_text else "")).strip()
                if image_count else user_text
            )
            paired_first_reply = None
            if remember_group:
                if failed_group_reply_pending(self, memory_user_text, received_at=user_timestamp or time.time()):
                    logger.warning("同轮前一位 Bot 发送或历史提交失败，取消排队接话 | context=%s", context)
                    return
                history = await asyncio.to_thread(shared_memory.context_memory.get_history, session_key, require_fresh=True)
                # 只有同一轮中“另一位 Bot 刚回答了相同提问”时，才启用接话指导。
                paired_first_reply = _find_first_reply_for_same_turn(
                    history, memory_user_text, runtime.BOT_NAME, CONTEXT_MEMORY_FILE,
                    last_group_turn_at=shared_memory.context_memory.last_group_turn_at,
                )
                if paired_first_reply:
                    logger.info(
                        "检测到双人连续回复 | current=%s | previous=%s | context=%s",
                        runtime.BOT_NAME, paired_first_reply["bot_name"], context,
                    )
                request_history = history + [{"role": "user", "content": request_user_text}]
                logger.info(
                    "全局共享上下文读取 | context=%s | previous_messages=%s | request_messages=%s | limit=%s | storage=%s",
                    context, len(history), len(request_history), CONTEXT_HISTORY_LIMIT,
                    str(CONTEXT_MEMORY_FILE),
                )
            else:
                # 私聊无聊天历史；只发送本轮用户消息及本角色当前情感数值。
                request_history = [{"role": "user", "content": request_user_text}]

            previous_score_valid = True
            try:
                previous_score = await asyncio.to_thread(shared_memory.context_memory.read_score, runtime.BOT_NAME)
            except (OSError, ValueError, TimeoutError):
                # 不覆盖坏文件。正常台词继续工作，临时以数轴中点为参考。
                logger.exception("情感文件读取失败，临时参考 0；原文件不会被覆盖 | context=%s", context)
                previous_score = 0
                previous_score_valid = False
            # 在回复锁内读取最新共享状态，避免排队期间对方已入睡/醒来却使用旧状态。
            if remember_group:
                snapshot = await asyncio.to_thread(shared_memory.context_memory.get_life_snapshot)
                life_prompt = (life_prompt + "\n" + life_status_prompt(snapshot)).strip()
            # Cancellation does not stop the synchronous HTTP call. Drain before unlocking.
            participation = bool(remember_group and participation)
            result = await finish_inflight(asyncio.to_thread(
                call_deepseek, request_user_text, context, request_history,
                remember_group, image_data_urls, False, paired_first_reply, previous_score, life_prompt,
                participation=participation,
            ))
            answer, next_score = result[:2]
            should_reply = result[2] if participation else True
            # 生成期间若本进程收到主人新消息，丢弃旧结果，不保存情感分数/历史，也不发送过期回复。
            if remember_group and group_message_id:
                try:
                    still_latest = self._is_latest_local_group_message(group_message_id)
                except Exception:
                    logger.exception(
                        "生成后无法确认群消息是否仍为最新，为避免过期回复而丢弃 | bot=%s | context=%s",
                        runtime.BOT_NAME, context,
                    )
                    return
                if not still_latest:
                    logger.info(
                        "主人已发送新消息，丢弃尚未发送的旧回复 | bot=%s | context=%s | message_id=%s",
                        runtime.BOT_NAME, context, group_message_id,
                    )
                    return

            if not should_reply:
                # No outbound attempt, no fake assistant message or emotion update.
                # Preserve the real user message even if both roles choose silence.
                try:
                    persisted = await finish_inflight(asyncio.to_thread(
                        shared_memory.context_memory.add_turn, session_key, memory_user_text, None,
                        bot_name=runtime.BOT_NAME, user_timestamp=user_timestamp, message_key=message_key,
                    ))
                    if not persisted:
                        logger.warning("不参与时真人消息保存失败 | context=%s", context)
                except Exception:
                    # A local persistence error must not turn a silence decision into speech.
                    logger.exception("不参与时真人消息保存异常 | context=%s", context)
                logger.info("角色自主选择不参与 | bot=%s | context=%s", runtime.BOT_NAME, context)
                return

            logger.info(
                "AI 完整回复（%s） | context=%s | chars=%s | text=%s",
                chat_kind, context, len(answer), _log_text(answer),
            )

            chunks = split_reply_text(answer)
            logger.info(
                "%s回复分段完成 | context=%s | chunks=%s",
                chat_kind, context, len(chunks),
            )
            async def deliver():
                nonlocal sent_count, send_attempted
                # Final check at the actual send boundary; once the first chunk is attempted,
                # finish the logical reply even if a newer message arrives or caller is cancelled.
                if remember_group and group_message_id and not self._is_latest_local_group_message(group_message_id):
                    logger.info("发送前发现新消息，丢弃未发送旧回复 | context=%s", context)
                    return
                for sequence, chunk in enumerate(chunks, start=1):
                    try:
                        if sequence > 1:
                            await asyncio.sleep(REPLY_CHUNK_INTERVAL)
                        send_attempted = True
                        await send_reply(chunk, sequence, False)
                    except (Exception, asyncio.CancelledError) as exc:
                        if remember_group:
                            mark_failed_group_reply(self, memory_user_text, started_at=user_timestamp or time.time())
                        if sent_chunks:
                            logger.exception("AI 回复部分发送失败 | context=%s | sent=%s/%s | 仅保存已确认台词，不重发", context, sent_count, len(chunks))
                            if remember_group:
                                persisted = shared_memory.context_memory.add_turn(
                                    session_key, memory_user_text, "\n".join(sent_chunks),
                                    bot_name=runtime.BOT_NAME, user_timestamp=user_timestamp, message_key=message_key,
                                )
                                if not persisted:
                                    logger.warning("部分台词保存失败 | context=%s", context)
                            if isinstance(exc, asyncio.CancelledError):
                                raise
                            return
                        raise
                    sent_chunks.append(chunk)
                    sent_count += 1

                # 只有群聊消息才追加到 messages，并且必须等本轮 QQ 消息发送成功。
                if remember_group:
                    try:
                        persisted = shared_memory.context_memory.add_turn(
                            session_key, memory_user_text, answer, bot_name=runtime.BOT_NAME,
                            user_timestamp=user_timestamp, message_key=message_key,
                            important=previous_score_valid and is_important_emotion(previous_score, next_score),
                        )
                    except Exception:
                        mark_failed_group_reply(self, memory_user_text, started_at=user_timestamp or time.time())
                        raise
                    if persisted:
                        logger.info(
                            "全局记忆已持久化 | context=%s | total_stored_messages=%s | context_limit=%s | file=%s",
                            context, shared_memory.context_memory.message_count(session_key),
                            CONTEXT_HISTORY_LIMIT, str(CONTEXT_MEMORY_FILE),
                        )
                    else:
                        mark_failed_group_reply(self, memory_user_text, started_at=user_timestamp or time.time())
                        logger.warning(
                            "群聊记忆仅保留在当前进程内，未能写入文件 | context=%s | file=%s",
                            context, str(CONTEXT_MEMORY_FILE),
                        )

                if next_score is not None:
                    try:
                        await asyncio.to_thread(shared_memory.context_memory.write_score, runtime.BOT_NAME, next_score)
                        logger.info("DeepSeek 情感数值已保存 | bot=%s | previous=%+d | current=%+d | context=%s",
                                    runtime.BOT_NAME, previous_score, next_score, context)
                    except (OSError, ValueError, TimeoutError):
                        logger.exception("台词已发送，情感数值保存失败 | context=%s", context)
                else:
                    logger.warning("本轮没有有效 DeepSeek 数值，保留上次分数，正常发送台词 | bot=%s | context=%s",
                                   runtime.BOT_NAME, context)
                logger.info(
                    "%s回复全部发送完成 | context=%s | sent_chunks=%s",
                    chat_kind, context, sent_count,
                )
            await finish_inflight(deliver())

        except Exception as exc:
            logger.exception(
                "处理 QQ %s消息失败 | context=%s | error_type=%s | error=%s",
                chat_kind, context, type(exc).__name__, exc,
            )
            # First-send timeout may mean remote delivery; never reuse the sequence.
            if send_attempted or (remember_group and group_message_id and not self._is_latest_local_group_message(group_message_id)):
                return
            try:
                await finish_inflight(send_reply("处理失败：{}".format(str(exc)[:300]), sent_count + 1, True))
            except Exception as send_exc:
                logger.exception(
                    "向 QQ %s发送错误提示失败 | context=%s | error_type=%s | error=%s",
                    chat_kind, context, type(send_exc).__name__, send_exc,
                )

