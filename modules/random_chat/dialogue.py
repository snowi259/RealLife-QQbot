# -*- coding: utf-8 -*-
import asyncio
import json
from modules import runtime
from modules.prompts import (AUTONOMOUS_MANUAL_TASK_PROMPT, AUTONOMOUS_AUTO_TASK_PROMPT, AUTONOMOUS_TASK_PROMPT,
    AUTONOMOUS_LIFE_PROMPT, AUTONOMOUS_HISTORY_PROMPT, AUTONOMOUS_CONTINUATION_PROMPT,
    BANTER_FALLBACK_TOPIC_TITLE, BANTER_FALLBACK_TOPIC_PROMPT)
from modules import memory as shared_memory
import time
from modules.deepseek import call_deepseek
from modules.emotion import is_important_emotion
from modules.logger import logger
from modules.qq.text import REPLY_CHUNK_INTERVAL, split_reply_text
from modules.qq.coordination import reply_slot, finish_inflight

class BanterDialogueMixin:
    async def _run_autonomous_banter_turn(self, task=None):
        """Acquire the reply slot before claiming; the lease never runs while queued."""
        if self._last_group_api is None or not self._last_group_openid:
            return
        async with reply_slot(self, group=True, context="autonomous_banter"):
            if task is None:
                async def claim():
                    nonlocal task
                    task = await asyncio.to_thread(shared_memory.context_memory.claim_banter_turn, runtime.BOT_NAME, time.time())
                try:
                    await finish_inflight(claim())
                except asyncio.CancelledError:
                    if task:
                        await finish_inflight(asyncio.to_thread(shared_memory.context_memory.release_banter_turn,
                            runtime.BOT_NAME, task['banter_id'], time.time(), turn_index=task['turn_index']))
                    raise
            if task:
                await self._run_claimed_banter_turn(task)

    async def _run_claimed_banter_turn(self, task):
        banter_id = task.get("banter_id")
        turn_index = int(task.get("turn_index", task.get("speaker_index", 0)))
        if not banter_id:
            return
        try:
            now = time.time()
            valid = await asyncio.to_thread(shared_memory.context_memory.banter_turn_is_valid, runtime.BOT_NAME, banter_id, now, turn_index=turn_index)
            if not valid:
                return
            logger.info(
                "自主聊天按序开始生成台词 | bot=%s | banter_id=%s | turn_index=%s | last_sent_index=%s",
                runtime.BOT_NAME, banter_id, turn_index,
                task.get("last_sent_index", turn_index - 1),
            )

            history = await asyncio.to_thread(shared_memory.context_memory.get_history, "global", require_fresh=True)
            previous_line = task.get("last_line") or ""
            other_name = "巧克力" if runtime.BOT_NAME == "香子兰" else "香子兰"
            topic_title = task.get("topic_title") or BANTER_FALLBACK_TOPIC_TITLE
            topic_prompt = task.get("topic_prompt") or BANTER_FALLBACK_TOPIC_PROMPT
            time_context = task.get("time_context") if isinstance(task.get("time_context"), dict) else {}
            time_text = time_context.get("formatted", "")
            user_text = (
                (AUTONOMOUS_MANUAL_TASK_PROMPT if task.get("manual_trigger") else AUTONOMOUS_AUTO_TASK_PROMPT)
                + "\n【本轮选定话题】{}\n【话题引导】{}\n【当前时间】{}\n".format(topic_title, topic_prompt, time_text or "时间信息暂不可用")
                + AUTONOMOUS_TASK_PROMPT
            )
            paired = None
            sequence = task.get("speaker_sequence", [])
            last_sent_index = task.get("last_sent_index", -1)
            same_speaker = (
                bool(previous_line) and last_sent_index == turn_index - 1
                and 0 <= last_sent_index < len(sequence)
                and sequence[last_sent_index] == runtime.BOT_NAME
            )
            if previous_line:
                if same_speaker:
                    user_text += "\n你自己刚刚说：" + previous_line
                else:
                    user_text += "\n另一只猫娘刚刚说：" + previous_line
                    paired = {"bot_name": other_name, "reply": previous_line}
            request_history = history + [{"role": "user", "content": user_text}]
            previous_score_valid = True
            try:
                previous_score = await asyncio.to_thread(shared_memory.context_memory.read_score, runtime.BOT_NAME)
            except Exception:
                logger.exception("自主闲聊读取情感数值失败 | bot=%s", runtime.BOT_NAME)
                previous_score = 0
                previous_score_valid = False
            history_required = task.get("topic_requires_history") is True
            life_prompt = AUTONOMOUS_LIFE_PROMPT + ("\n" + AUTONOMOUS_HISTORY_PROMPT if history_required else "")
            if same_speaker:
                life_prompt += ("\n\n" + AUTONOMOUS_CONTINUATION_PROMPT + "\n"
                    + json.dumps({"说话者": runtime.BOT_NAME, "台词": previous_line}, ensure_ascii=False))
            answer, next_score = await finish_inflight(asyncio.to_thread(
                call_deepseek, user_text, "autonomous_banter/{}".format(banter_id),
                request_history, True, None, False, paired, previous_score, life_prompt,
                "当前自主聊天任务",
            ))
            answer = (answer or "").strip()
            if not answer:
                raise RuntimeError("DeepSeek 没有生成自主闲聊台词")

            # 用户可能在模型生成期间回来；发送前再次检查，避免主人已出现仍继续闲聊。
            valid = await asyncio.to_thread(shared_memory.context_memory.banter_turn_is_valid, runtime.BOT_NAME, banter_id, time.time(), turn_index=turn_index)
            if not valid:
                logger.info("主人已重新出现或自主任务失效，取消未发送台词 | bot=%s", runtime.BOT_NAME)
                return

            async def deliver():
                # 关键发送屏障：DeepSeek 可以先完成生成，但只有当前 turn_index
                # 的认领者能进入 sending；下一位必须等本条 QQ API 调用成功并提交后才能生成。
                marked_sending = await asyncio.to_thread(
                    shared_memory.context_memory.mark_banter_sending, runtime.BOT_NAME, banter_id, turn_index, time.time()
                )
                if not marked_sending:
                    logger.warning(
                        "自主聊天发送屏障拒绝当前台词，未调用 QQ 发送接口 | bot=%s | banter_id=%s | turn_index=%s",
                        runtime.BOT_NAME, banter_id, turn_index,
                    )
                    await asyncio.to_thread(shared_memory.context_memory.release_banter_turn, runtime.BOT_NAME, banter_id, time.time(), turn_index=turn_index)
                    return
                logger.info(
                    "自主聊天台词进入发送阶段 | bot=%s | banter_id=%s | turn_index=%s",
                    runtime.BOT_NAME, banter_id, turn_index,
                )
                chunks = split_reply_text(answer)
                logger.info("自主聊天台词分段完成 | bot=%s | banter_id=%s | turn_index=%s | chunks=%s",
                            runtime.BOT_NAME, banter_id, turn_index, len(chunks))
                sent_chunks = []
                for chunk_index, chunk in enumerate(chunks, start=1):
                    try:
                        if chunk_index > 1:
                            await asyncio.sleep(REPLY_CHUNK_INTERVAL)
                        await self._send_autonomous_group_message(
                            chunk, context="banter/{}/turn/{}/chunk/{}".format(banter_id, turn_index, chunk_index)
                        )
                    except (Exception, asyncio.CancelledError) as exc:
                        if not sent_chunks:
                            raise  # 请求可能已经被 QQ 接收；发送阶段禁止自动重发。
                        # 已发出的片段不能撤回；提交确认的前缀并结束闲聊，禁止重发本轮。
                        logger.exception("自主聊天部分发送失败 | bot=%s | banter_id=%s | turn_index=%s | sent=%s/%s",
                                         runtime.BOT_NAME, banter_id, turn_index, len(sent_chunks), len(chunks))
                        try:
                            committed = await asyncio.to_thread(
                                shared_memory.context_memory.complete_banter_turn, runtime.BOT_NAME,
                                banter_id, "\n".join(sent_chunks), time.time(), turn_index, stop_after_turn=True,
                            )
                            if not committed:
                                raise RuntimeError("自主聊天部分台词未能提交")
                        except Exception:
                            logger.exception("自主聊天部分台词保存失败 | banter_id=%s", banter_id)
                            await asyncio.to_thread(shared_memory.context_memory.release_banter_turn, runtime.BOT_NAME, banter_id, time.time(), turn_index=turn_index)
                        if isinstance(exc, asyncio.CancelledError):
                            raise
                        return
                    sent_chunks.append(chunk)
                if next_score is not None:
                    try:
                        await asyncio.to_thread(shared_memory.context_memory.write_score, runtime.BOT_NAME, next_score)
                    except Exception:
                        logger.exception("自主闲聊情感数值保存失败 | bot=%s", runtime.BOT_NAME)
                completed = await asyncio.to_thread(
                    shared_memory.context_memory.complete_banter_turn, runtime.BOT_NAME, banter_id, answer, time.time(), turn_index,
                    important=previous_score_valid and is_important_emotion(previous_score, next_score),
                )
                if completed:
                    logger.info(
                        "自主闲聊台词发送确认并提交 | bot=%s | banter_id=%s | turn_index=%s | chars=%s | remaining=%s",
                        runtime.BOT_NAME, banter_id, turn_index, len(answer), max(0, task.get("turns_remaining", 1) - 1),
                    )
                else:
                    raise RuntimeError("自主闲聊消息已发送，但共享轮次状态未能提交")
            await finish_inflight(deliver())
        except asyncio.CancelledError:
            # If generation was cancelled, release the exact claim; a sending claim is
            # never retried. A completed turn is unaffected by this guarded release.
            await finish_inflight(asyncio.to_thread(shared_memory.context_memory.release_banter_turn,
                                                     runtime.BOT_NAME, banter_id, time.time(), turn_index=turn_index))
            raise
        except Exception:
            logger.exception("自主闲聊执行失败 | bot=%s | banter_id=%s", runtime.BOT_NAME, banter_id)
            try:
                await asyncio.to_thread(shared_memory.context_memory.release_banter_turn, runtime.BOT_NAME, banter_id, time.time(), turn_index=turn_index)
            except Exception:
                logger.exception("释放自主闲聊认领失败 | bot=%s", runtime.BOT_NAME)

