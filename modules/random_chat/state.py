# -*- coding: utf-8 -*-
from datetime import datetime
from modules.random_chat import build_speaker_sequence
from modules.random_chat import choose_message_count
from modules.random_chat import force_wake_nap
import random
from modules.random_chat import select_topic
import time
import uuid
from modules.file_lock import _CrossProcessFileLock
from modules.life.state import _clear_banter_state, _life_timestamp
from modules.memory_bank.temporal import stamp_fields
from modules.settings import LIFE_BANTER_START_HOUR, LIFE_BEDTIME_HOUR, LIFE_TIMEZONE
from modules.settings import LIFE_BANTER_CHANCE_PER_MINUTE, LIFE_BANTER_CLAIM_LEASE_SECONDS, LIFE_BANTER_COOLDOWN_MAX_SECONDS, LIFE_BANTER_COOLDOWN_MIN_SECONDS, LIFE_BANTER_MAX_RETRIES, LIFE_BANTER_TURN_MAX_SECONDS, LIFE_BANTER_TURN_MIN_SECONDS, LIFE_NAP_AWAKE_MAX_MINUTES, LIFE_NAP_AWAKE_MIN_MINUTES, LIFE_OWNER_AWAY_SECONDS, LIFE_SCHEDULER_INTERVAL_SECONDS

class BanterStateMixin:
    def maybe_start_banter(
        self, now, roll, initiator, topic_pool, topic_config, time_context, force=False, custom_topic=None
    ):
        """在共享锁内完成资格检查、子话题去重、选题和任务创建。

        force=True 供 /r 使用：跳过主人离开时长、随机概率和普通冷却；
        若已有一条台词正在认领，则排队到该台词结束后启动。固定夜间睡眠仍受保护。
        """
        now = _life_timestamp(now or time.time())
        # 仅限制自动启动；/r 仍走原有固定夜间睡眠保护。
        if not force and not (LIFE_BANTER_START_HOUR <= datetime.fromtimestamp(now, LIFE_TIMEZONE).hour < LIFE_BEDTIME_HOUR):
            return None
        with _CrossProcessFileLock(self.storage_path):
            if not self._reload_locked():
                return None
            state = self._runtime_state
            banter = state["banter"]
            # Explicit commands replace the pending request; scheduler retries
            # consume the value under the lock instead of overwriting it.
            if force:
                if custom_topic is not None:
                    state["manual_banter_pending"] = custom_topic.strip()[:200] or True
                elif not state.get("manual_banter_pending"):
                    return None  # another process already consumed this request
            if banter["active"]:
                if force:
                    self._save_locked()
                return None

            # 两个 Bot 都必须有自己的群发送目标；否则可能启动后轮到缺少目标的角色而无法发言。
            group_targets = state.get("group_openids", {})
            if not all(
                isinstance(group_targets.get(name), str) and group_targets.get(name).strip()
                for name in ("香子兰", "巧克力")
            ):
                if force:
                    self._save_locked()
                return None

            if not force:
                if state.get("manual_banter_pending"):
                    return None
                if now < banter["cooldown_until"]:
                    return None
                last_human = state["last_human_message_at"]
                session_starts = [
                    state["bots"][name]["session_started_at"]
                    for name in ("香子兰", "巧克力")
                ]
                # 无论历史中是否出现过主人消息，都从最近一次真人发言或任一 Bot
                # 最近一次启动的较晚时间开始计算空闲时长。
                if not all(session_starts):
                    return None
                idle_since = max([last_human] + session_starts)
                if now - idle_since < LIFE_OWNER_AWAY_SECONDS:
                    return None

            # nap 可以被自主聊天唤醒；固定 night 睡眠仍然阻止启动。
            for name in ("香子兰", "巧克力"):
                bot = state["bots"][name]
                if bot["status"] == "sleeping":
                    if bot["sleep_kind"] != "nap":
                        if force:
                            state["manual_banter_pending"] = False
                            self._save_locked()
                        return None
                elif bot["status"] != "awake":
                    if force:
                        self._save_locked()
                    return None
                if not bot["session_started_at"]:
                    if force:
                        self._save_locked()
                    return None
                if now - bot["last_heartbeat_at"] > 180:
                    if force:
                        self._save_locked()
                    return None

            # 手动指令不经过随机概率；自动调度仍保持原有每分钟约5%的概率。
            if not force and roll >= LIFE_BANTER_CHANCE_PER_MINUTE * (LIFE_SCHEDULER_INTERVAL_SECONDS / 60.0):
                return None

            requested_topic = state.get("manual_banter_pending") if force else None
            if isinstance(requested_topic, str):
                topic = {"subtopic_id": "", "category_id": "custom",
                         "title": requested_topic, "prompt_hint": requested_topic}
            else:
                if topic_pool is None:
                    # A newer random request replaced the custom request while
                    # the scheduler was loading config; retry with the pool.
                    return None
                topic = select_topic(
                    topic_pool, topic_config, time_context,
                    state.get("topic_history", []), now=now,
                )
            if topic is None:
                if force:
                    state["manual_banter_pending"] = False
                    self._save_locked()
                if self.logger:
                    self.logger.info("随机聊天跳过：所有子话题均处于最近8轮/24小时去重窗口")
                return None

            message_count = choose_message_count(topic_config)
            first_speaker = initiator if initiator in ("香子兰", "巧克力") else random.choice(("香子兰", "巧克力"))
            dialogue_config = topic_config.get("dialogue", {})
            speaker_sequence = build_speaker_sequence(
                message_count,
                first_speaker,
                max_consecutive=dialogue_config.get("max_consecutive_same_speaker", 3),
            )

            # 选题和启动已经确定后才唤醒 nap，避免失败的随机抽签无意义地打断小睡。
            for name in ("香子兰", "巧克力"):
                bot = state["bots"][name]
                if force_wake_nap(
                    bot, now, LIFE_NAP_AWAKE_MIN_MINUTES, LIFE_NAP_AWAKE_MAX_MINUTES
                ) and self.logger:
                    self.logger.info("自主聊天优先级生效，强制结束随机小睡 | bot=%s", name)

            banter.update({
                "active": True,
                "banter_id": uuid.uuid4().hex,
                "next_bot": speaker_sequence[0],
                "turns_remaining": message_count,
                "last_line": "",
                "next_turn_at": now,
                "claim_bot": None,
                "claim_until": 0.0,
                "retry_count": 0,
                "topic_subtopic_id": topic["subtopic_id"],
                "topic_category_id": topic["category_id"],
                "topic_title": topic["title"],
                "topic_prompt": topic["prompt_hint"],
                "topic_requires_history": topic.get("requires_history") is True,
                "time_context": topic.get("time_context", time_context),
                "topic_recorded": False,
                "speaker_sequence": speaker_sequence,
                "speaker_index": 0,
                "turn_phase": "idle",
                "claim_turn_index": -1,
                "last_sent_index": -1,
                "cancel_requested": False,
                "manual_trigger": bool(force),
            })
            state["manual_banter_pending"] = False
            if not self._save_locked():
                return None
            if self.logger:
                self.logger.info(
                    "已启动 RealLife-QQbot 1.0-hotfix 自主闲聊 | first=%s | messages=%s | topic=%s | subtopic_id=%s",
                    banter["next_bot"], message_count, banter["topic_title"], banter["topic_subtopic_id"],
                )
            return dict(banter)

    def claim_banter_turn(self, bot_name, now=None):
        """原子认领当前台词；必须等上一条 QQ 发送确认并提交后才允许认领下一条。"""
        now = _life_timestamp(now or time.time())
        if bot_name not in ("香子兰", "巧克力"):
            return None
        with _CrossProcessFileLock(self.storage_path):
            if not self._reload_locked():
                return None
            banter = self._runtime_state["banter"]
            bot = self._runtime_state["bots"][bot_name]
            if not banter["active"]:
                return None
            if banter.get("cancel_requested"):
                # 若当前台词仍在生成/发送，让当前持有人先到消息边界；不允许下一位越过。
                if banter.get("claim_bot") and now < banter.get("claim_until", 0.0):
                    return None
                _clear_banter_state(banter)
                self._save_locked()
                return None

            target_name = banter["next_bot"]
            target_bot = self._runtime_state["bots"].get(target_name, {})
            if target_name and now - target_bot.get("last_heartbeat_at", 0.0) > 180:
                _clear_banter_state(banter)
                self._save_locked()
                return None
            if target_name != bot_name:
                return None

            turn_index = int(banter.get("speaker_index", 0))
            last_sent_index = int(banter.get("last_sent_index", turn_index - 1))
            if last_sent_index != turn_index - 1:
                # 上一条还没有成功提交发送确认，严格禁止下一条开始生成。
                return None

            phase = banter.get("turn_phase", "idle")
            claim_until = float(banter.get("claim_until", 0.0) or 0.0)
            if phase == "sending":
                if now < claim_until:
                    return None
                # Sending may have reached QQ even if the local confirmation was lost.
                # Never regenerate/replay an expired sending turn.
                if self.logger:
                    self.logger.error("自主聊天发送确认超时，终止本轮以防重复发送 | bot=%s | turn_index=%s", bot_name, turn_index)
                banter["cooldown_until"] = now + 10 * 60
                _clear_banter_state(banter)
                self._save_locked()
                return None
            if phase == "generating" and now < claim_until:
                return None
            if phase == "generating" and now >= claim_until:
                # 租约过期只允许同一 next_bot 重试同一个 turn_index，绝不跳到下一位。
                if self.logger:
                    self.logger.warning(
                        "自主聊天当前台词认领超时，保持原发言序号并由同一角色重试 | bot=%s | turn_index=%s | phase=%s",
                        bot_name, turn_index, phase,
                    )
                banter["turn_phase"] = "idle"
                banter["claim_bot"] = None
                banter["claim_until"] = 0.0
                banter["claim_turn_index"] = -1
            elif phase not in ("idle", "generating", "sending"):
                return None

            if now < banter["next_turn_at"]:
                return None
            if bot["status"] == "sleeping" and bot["sleep_kind"] == "nap":
                force_wake_nap(bot, now, LIFE_NAP_AWAKE_MIN_MINUTES, LIFE_NAP_AWAKE_MAX_MINUTES)
            if bot["status"] != "awake":
                _clear_banter_state(banter)
                self._save_locked()
                return None

            banter["claim_bot"] = bot_name
            banter["claim_turn_index"] = turn_index
            banter["turn_phase"] = "generating"
            banter["claim_until"] = now + LIFE_BANTER_CLAIM_LEASE_SECONDS
            if not self._save_locked():
                return None
            task = dict(banter)
            task["turn_index"] = turn_index
            return task

    def mark_banter_sending(self, bot_name, banter_id, turn_index, now=None):
        """标记当前台词进入 QQ 发送阶段；只有当前序号的认领者可以提交。"""
        now = _life_timestamp(now or time.time())
        try:
            turn_index = int(turn_index)
        except (TypeError, ValueError):
            return False
        with _CrossProcessFileLock(self.storage_path):
            if not self._reload_locked():
                return False
            state = self._runtime_state
            banter = state["banter"]
            if not (
                banter.get("active") is True
                and banter.get("banter_id") == banter_id
                and banter.get("next_bot") == bot_name
                and banter.get("claim_bot") == bot_name
                and banter.get("turn_phase") == "generating"
                and int(banter.get("speaker_index", -1)) == turn_index
                and int(banter.get("claim_turn_index", -2)) == turn_index
                and int(banter.get("last_sent_index", turn_index - 1)) == turn_index - 1
            ):
                return False
            banter["turn_phase"] = "sending"
            # QQ API send timeout may be longer than the generation step; refresh the lease.
            banter["claim_until"] = now + LIFE_BANTER_CLAIM_LEASE_SECONDS
            return self._save_locked()

    def banter_turn_is_valid(self, bot_name, banter_id, now=None, *, turn_index=None):
        now = _life_timestamp(now or time.time())
        with _CrossProcessFileLock(self.storage_path):
            if not self._reload_locked():
                return False
            state = self._runtime_state
            banter = state["banter"]
            bot = state["bots"].get(bot_name, {})
            if not (
                banter["active"] and banter["banter_id"] == banter_id
                and banter["next_bot"] == bot_name and banter["claim_bot"] == bot_name
                and banter.get("turn_phase") == "generating"
                and (turn_index is None or int(banter.get("speaker_index", -1)) == turn_index)
                and int(banter.get("claim_turn_index", -1)) == int(banter.get("speaker_index", 0))
                and int(banter.get("last_sent_index", -1)) == int(banter.get("speaker_index", 0)) - 1
            ):
                return False
            session_starts = [
                state["bots"][name]["session_started_at"]
                for name in ("香子兰", "巧克力")
            ]
            idle_since = max([state["last_human_message_at"]] + session_starts)
            owner_returned = (
                not all(session_starts)
                or now - idle_since < LIFE_OWNER_AWAY_SECONDS
            )
            # /r 是主人明确发起的自主聊天；允许主人仍在场，但之后任何新群消息
            # 仍会通过 cancel_requested 在当前台词边界暂停本轮。
            if owner_returned and not banter.get("manual_trigger") and not banter.get("cancel_requested"):
                # 当前 turn 已被本 Bot 原子认领；主人介入只阻止下一条，不能丢弃正在生成的这条。
                banter["cancel_requested"] = True
                self._save_locked()
            # cancel_requested 时仍允许当前 claim 进入发送并完成；complete_banter_turn
            # 会在发送成功后清理整轮，确保“当前消息完成后暂停”。
            if bot.get("status") != "awake" or now - bot.get("last_heartbeat_at", 0.0) > 180:
                # 固定夜间睡眠/进程失联优先于尚未发送的自主台词。
                _clear_banter_state(banter)
                self._save_locked()
                return False
            return True

    def complete_banter_turn(self, bot_name, banter_id, line, now=None, turn_index=None, *, stop_after_turn=False, important=False):
        """仅在当前台词的 QQ 发送调用成功返回后提交，并开放下一条台词。"""
        now = _life_timestamp(now or time.time())
        if bot_name not in ("香子兰", "巧克力") or not isinstance(line, str) or not line.strip():
            return False
        try:
            turn_index = int(turn_index)
        except (TypeError, ValueError):
            return False
        with _CrossProcessFileLock(self.storage_path):
            if not self._reload_locked():
                return False
            banter = self._runtime_state["banter"]
            if not (
                banter["active"] and banter["banter_id"] == banter_id
                and banter["next_bot"] == bot_name and banter["claim_bot"] == bot_name
                and banter.get("turn_phase") == "sending"
                and int(banter.get("speaker_index", -1)) == turn_index
                and int(banter.get("claim_turn_index", -2)) == turn_index
                and int(banter.get("last_sent_index", turn_index - 1)) == turn_index - 1
            ):
                if self.logger:
                    self.logger.error(
                        "拒绝提交未确认或序号错位的自主台词 | bot=%s | banter_id=%s | turn_index=%s",
                        bot_name, banter_id, turn_index,
                    )
                return False
            # 只有发送函数成功返回后才会调用此方法；提交该序号的发送确认。
            banter["last_sent_index"] = turn_index
            # 自主对话只追加真实的角色发言，不伪造 user 消息。
            entry = {
                "role": "assistant", "bot_name": bot_name,
                "content": line.strip(), "source": "autonomous", **stamp_fields(now),
            }
            if important is True and not stop_after_turn:
                entry["important"] = True
            self._history.append(entry)
            self.last_group_turn_at = now
            banter["last_line"] = line.strip()[:800]

            # 一轮只记录一次话题；只在至少一条台词成功发送后进入去重历史。
            if not banter.get("topic_recorded") and banter.get("topic_subtopic_id"):
                topic_history = self._runtime_state.setdefault("topic_history", [])
                topic_history.append({
                    "subtopic_id": banter["topic_subtopic_id"],
                    "category_id": banter.get("topic_category_id", ""),
                    "used_at": now,
                    "banter_id": banter_id,
                })
                self._runtime_state["topic_history"] = topic_history[-256:]
                banter["topic_recorded"] = True

            banter["turns_remaining"] -= 1
            banter["speaker_index"] = min(10, turn_index + 1)
            banter["claim_bot"] = None
            banter["claim_until"] = 0.0
            banter["claim_turn_index"] = -1
            banter["turn_phase"] = "idle"
            banter["retry_count"] = 0

            if stop_after_turn or banter.get("cancel_requested") or banter["turns_remaining"] <= 0:
                banter["cooldown_until"] = now + random.uniform(
                    LIFE_BANTER_COOLDOWN_MIN_SECONDS, LIFE_BANTER_COOLDOWN_MAX_SECONDS
                )
                _clear_banter_state(banter)
            else:
                sequence = banter.get("speaker_sequence", [])
                index = banter["speaker_index"]
                if index < len(sequence):
                    banter["next_bot"] = sequence[index]
                else:
                    banter["next_bot"] = "巧克力" if bot_name == "香子兰" else "香子兰"
                banter["next_turn_at"] = now + random.uniform(
                    LIFE_BANTER_TURN_MIN_SECONDS, LIFE_BANTER_TURN_MAX_SECONDS
                )
            return self._save_locked()

    def release_banter_turn(self, bot_name, banter_id, now=None, *, turn_index=None):
        now = _life_timestamp(now or time.time())
        with _CrossProcessFileLock(self.storage_path):
            if not self._reload_locked():
                return False
            banter = self._runtime_state["banter"]
            if not banter["active"] or banter["banter_id"] != banter_id or banter["claim_bot"] != bot_name:
                return False
            if turn_index is not None and banter.get("claim_turn_index") != turn_index:
                return False
            if banter.get("cancel_requested") or banter.get("turn_phase") == "sending":
                # A send error is ambiguous: QQ might have accepted the message.
                # Stop rather than retry an already-attempted logical reply.
                if banter.get("turn_phase") == "sending":
                    banter["cooldown_until"] = now + 10 * 60
                _clear_banter_state(banter)
                return self._save_locked()
            banter["retry_count"] += 1
            banter["claim_bot"] = None
            banter["claim_until"] = 0.0
            banter["claim_turn_index"] = -1
            banter["turn_phase"] = "idle"
            if banter["retry_count"] >= LIFE_BANTER_MAX_RETRIES:
                banter["cooldown_until"] = now + 10 * 60
                _clear_banter_state(banter)
            else:
                banter["next_turn_at"] = now + 15
            return self._save_locked()

