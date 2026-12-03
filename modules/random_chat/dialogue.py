# -*- coding: utf-8 -*-
import asyncio
import json
from modules import runtime
from modules import memory as shared_memory
import time
from modules.deepseek import call_deepseek
from modules.logger import logger
from modules.qq.text import split_text
from modules.prompts import AUTONOMOUS_CONTINUATION_PROMPT, AUTONOMOUS_LIFE_PROMPT, AUTONOMOUS_TASK_PROMPT

class BanterDialogueMixin:
    async def _run_autonomous_banter_turn(self, task):
        """当前 Bot 认领自己的台词；发送成功后再把下一轮交给另一进程。"""
        banter_id = task.get("banter_id")
        turn_index = int(task.get("turn_index", task.get("speaker_index", 0)))
        if not banter_id or self._last_group_api is None or not self._last_group_openid:
            await asyncio.to_thread(shared_memory.context_memory.release_banter_turn, runtime.BOT_NAME, banter_id or "")
            return
        reply_gate = getattr(self, "_shared_reply_gate", None)
        acquired = False
        try:
            if reply_gate is not None:
                while not reply_gate.acquire(False):
                    await asyncio.sleep(0.05)
                acquired = True
            now = time.time()
            valid = await asyncio.to_thread(shared_memory.context_memory.banter_turn_is_valid, runtime.BOT_NAME, banter_id, now)
            if not valid:
                return
            logger.info(
                "自主聊天按序开始生成台词 | bot=%s | banter_id=%s | turn_index=%s | last_sent_index=%s",
                runtime.BOT_NAME, banter_id, turn_index,
                task.get("last_sent_index", turn_index - 1),
            )

            history = await asyncio.to_thread(shared_memory.context_memory.get_history, "global")
            previous_line = task.get("last_line") or ""
            other_name = "巧克力" if runtime.BOT_NAME == "香子兰" else "香子兰"
            topic_title = task.get("topic_title") or "【待填写：自主聊天话题标题】"
            topic_prompt = task.get("topic_prompt") or "【待填写：自主聊天话题引导提示词】"
            time_context = task.get("time_context") if isinstance(task.get("time_context"), dict) else {}
            time_text = time_context.get("formatted", "")
            history_required = task.get("topic_requires_history") is True
            task_data = {
                "topic_title": topic_title,
                "topic_prompt": topic_prompt,
                "current_time": time_text or "时间信息暂不可用",
                "topic_requires_history": history_required,
            }
            user_text = (
                AUTONOMOUS_TASK_PROMPT
                + "\n<autonomous_task_data>\n"
                + json.dumps(task_data, ensure_ascii=False)
                + "\n</autonomous_task_data>"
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
                user_text += (
                    "\n<previous_turn_data>\n"
                    + json.dumps(
                        {
                            "previous_speaker": "self" if same_speaker else "other_bot",
                            "previous_line": previous_line,
                        },
                        ensure_ascii=False,
                    )
                    + "\n</previous_turn_data>"
                )
                if not same_speaker:
                    paired = {"bot_name": other_name, "reply": previous_line}
            life_prompt = AUTONOMOUS_LIFE_PROMPT
            if same_speaker:
                life_prompt += (
                    "\n\n" + AUTONOMOUS_CONTINUATION_PROMPT
                    + "\n<previous_self_reply>\n"
                    + json.dumps(
                        {"speaker": runtime.BOT_NAME, "line": previous_line},
                        ensure_ascii=False,
                    )
                    + "\n</previous_self_reply>"
                )
            request_history = history + [{"role": "user", "content": user_text}]
            try:
                previous_score = await asyncio.to_thread(shared_memory.context_memory.read_score, runtime.BOT_NAME)
            except Exception:
                logger.exception("自主闲聊读取情感数值失败 | bot=%s", runtime.BOT_NAME)
                previous_score = 0
            answer, next_score = await asyncio.to_thread(
                call_deepseek, user_text, "autonomous_banter/{}".format(banter_id),
                request_history, True, None, False, paired, previous_score, life_prompt,
                "当前自主聊天任务",
            )
            answer = (answer or "").strip()
            if not answer:
                raise RuntimeError("DeepSeek 没有生成自主闲聊台词")

            # 用户可能在模型生成期间回来；发送前再次检查，避免主人已出现仍继续闲聊。
            valid = await asyncio.to_thread(shared_memory.context_memory.banter_turn_is_valid, runtime.BOT_NAME, banter_id, time.time())
            if not valid:
                logger.info("主人已重新出现或自主任务失效，取消未发送台词 | bot=%s", runtime.BOT_NAME)
                return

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
                return
            logger.info(
                "自主聊天台词进入发送阶段 | bot=%s | banter_id=%s | turn_index=%s",
                runtime.BOT_NAME, banter_id, turn_index,
            )
            for chunk_index, chunk in enumerate(split_text(answer), start=1):
                await self._send_autonomous_group_message(
                    chunk, context="banter/{}/turn/{}/chunk/{}".format(banter_id, turn_index, chunk_index)
                )
            if next_score is not None:
                try:
                    await asyncio.to_thread(shared_memory.context_memory.write_score, runtime.BOT_NAME, next_score)
                except Exception:
                    logger.exception("自主闲聊情感数值保存失败 | bot=%s", runtime.BOT_NAME)
            completed = await asyncio.to_thread(
                shared_memory.context_memory.complete_banter_turn, runtime.BOT_NAME, banter_id, answer, time.time(), turn_index
            )
            if completed:
                logger.info(
                    "自主闲聊台词发送确认并提交 | bot=%s | banter_id=%s | turn_index=%s | chars=%s | remaining=%s",
                    runtime.BOT_NAME, banter_id, turn_index, len(answer), max(0, task.get("turns_remaining", 1) - 1),
                )
            else:
                logger.warning("自主闲聊消息已发送，但共享轮次状态未能提交 | bot=%s | banter_id=%s", runtime.BOT_NAME, banter_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("自主闲聊执行失败 | bot=%s | banter_id=%s", runtime.BOT_NAME, banter_id)
            try:
                await asyncio.to_thread(shared_memory.context_memory.release_banter_turn, runtime.BOT_NAME, banter_id, time.time())
            except Exception:
                logger.exception("释放自主闲聊认领失败 | bot=%s", runtime.BOT_NAME)
        finally:
            if acquired:
                reply_gate.release()

