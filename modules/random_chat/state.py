# -*- coding: utf-8 -*-
from datetime import datetime, timedelta
from modules.random_chat import build_speaker_sequence
from modules.random_chat import choose_message_count
from modules.random_chat import force_wake_nap
import random
from modules.random_chat import select_topic
from modules.random_chat.topic_selector import select_dialogue_topic
import time
import uuid
from modules.file_lock import _CrossProcessFileLock
from modules.life.state import _clear_banter_state, _life_timestamp, NAP_START, NAP_WAKE, NAP_CATEGORIES
from modules.memory_bank.temporal import stamp_fields
from modules.settings import LIFE_BANTER_START_HOUR, LIFE_BEDTIME_HOUR, LIFE_TIMEZONE, LIFE_NAP_SLEEP_MIN_MINUTES, LIFE_NAP_SLEEP_MAX_MINUTES
from modules.settings import LIFE_BANTER_CHANCE_PER_MINUTE, LIFE_BANTER_CLAIM_LEASE_SECONDS, LIFE_BANTER_COOLDOWN_MAX_SECONDS, LIFE_BANTER_COOLDOWN_MIN_SECONDS, LIFE_BANTER_MAX_RETRIES, LIFE_BANTER_TURN_MAX_SECONDS, LIFE_BANTER_TURN_MIN_SECONDS, LIFE_NAP_AWAKE_MAX_MINUTES, LIFE_NAP_AWAKE_MIN_MINUTES, LIFE_OWNER_AWAY_SECONDS, LIFE_SCHEDULER_INTERVAL_SECONDS

# 专属话题仍走同一个自主闲聊状态机；仅启动资格不同。
LIFE_TRIGGER_CATEGORIES = {"bedtime": "life_bedtime", "wakeup": "life_wakeup"}


def get_life_banter_trigger(state, now):
    """纯状态判断：无 IO、无随机抽签。真正启动时在共享锁内再次检查。"""
    if state.get("manual_banter_pending") or state.get("banter", {}).get("active"):
        return None
    local = datetime.fromtimestamp(now, LIFE_TIMEZONE)
    today = local.date().isoformat()
    done = state.get("life_banter_dates", {})
    bots = state.get("bots", {})
    if not all(name in bots for name in ("香子兰", "巧克力")):
        return None
    if not all(state.get("group_openids", {}).get(name) for name in bots):
        return None
    if any(not bot.get("session_started_at") or now - bot.get("last_heartbeat_at", 0) > 180
           for bot in bots.values()):
        return None
    # 作息话题跳过普通30分钟空闲限制，但不抢真人正在进行的交流。
    if now - state.get("last_human_message_at", 0) < 60:
        return None
    bedtime = local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=LIFE_BEDTIME_HOUR)
    if 0 < (bedtime - local).total_seconds() <= 600 and done.get("bedtime") != today:
        if all(bot.get("status") == "awake" or bot.get("sleep_kind") == "nap" for bot in bots.values()):
            return "bedtime"
    if 7 <= local.hour < 10 and done.get("wakeup") != today:
        yesterday = (local.date() - timedelta(days=1)).isoformat()
        # 等两只均结束本晚作息；至少一只确实发生自然夜间醒来。
        if all(bot.get("status") == "awake" and bot.get("night_sleep_date") == yesterday
               and not bot.get("night_wake_at") for bot in bots.values()):
            last_woke = max(bot.get("last_night_woke_at", 0) for bot in bots.values())
            if 0 <= now - last_woke <= 900 and datetime.fromtimestamp(last_woke, LIFE_TIMEZONE).date() == local.date():
                return "wakeup"
    return None


def _bedtime_banter_expired(banter, now):
    # 24:00 到达后不再认领/发送新的睡前台词，已进入 QQ 发送的台词仍可提交。
    return (banter.get("topic_category_id") == LIFE_TRIGGER_CATEGORIES["bedtime"]
            and banter.get("time_context", {}).get("date") != datetime.fromtimestamp(now, LIFE_TIMEZONE).date().isoformat())


class BanterStateMixin:
    def maybe_start_banter(
        self, now, roll, initiator, topic_pool, topic_config, time_context, force=False, custom_topic=None, *, life_trigger=None
    ):
        """在共享锁内完成资格检查、子话题去重、选题和任务创建。

        force=True 供 /r 使用：跳过主人离开时长、随机概率和普通冷却；
        若已有一条台词正在认领，则排队到该台词结束后启动。固定夜间睡眠仍受保护。
        """
        now = _life_timestamp(now or time.time())
        # 仅限制自动启动；/r 仍走原有固定夜间睡眠保护。
        if life_trigger is not None and (force or life_trigger not in LIFE_TRIGGER_CATEGORIES):
            return None
        if not force and life_trigger is None and not (LIFE_BANTER_START_HOUR <= datetime.fromtimestamp(now, LIFE_TIMEZONE).hour < LIFE_BEDTIME_HOUR):
            return None
        with _CrossProcessFileLock(self.storage_path):
            if not self._reload_locked():
                return None
            state = self._runtime_state
            banter = state["banter"]
            if life_trigger is not None and get_life_banter_trigger(state, now) != life_trigger:
                return None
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

            if not force and life_trigger is None:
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
            if not force and life_trigger is None and roll >= LIFE_BANTER_CHANCE_PER_MINUTE * (LIFE_SCHEDULER_INTERVAL_SECONDS / 60.0):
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
                if life_trigger is not None:
                    topic = select_topic(
                        topic_pool, topic_config, time_context,
                        state.get("topic_history", []), now=now,
                        trigger_category=LIFE_TRIGGER_CATEGORIES[life_trigger],
                    )
                else:
                    topic = select_dialogue_topic(topic_pool, topic_config, time_context,
                        state.get("topic_history", []), self._history, now)
            if topic is None:
                if force:
                    state["manual_banter_pending"] = False
                    self._save_locked()
                if self.logger:
                    self.logger.info("随机聊天跳过：可用来源为空或话题处于去重窗口")
                return None

            message_count = choose_message_count(topic_config)
            first_speaker = random.choice(("香子兰", "巧克力"))
            # Persist only successfully sent first lines. Never let the same
            # role open more than two observed rounds in succession.
            last_starter = state.get("last_banter_starter")
            if state.get("banter_starter_streak", 0) >= 2 and last_starter in ("香子兰", "巧克力"):
                first_speaker = "巧克力" if last_starter == "香子兰" else "香子兰"
            # 真实叫醒场景由清醒者开口；普通轮次继续原有开场轮换。
            nap_woken_bot = next((name for name in ("香子兰", "巧克力")
                if state["bots"][name]["status"] == "sleeping" and state["bots"][name]["sleep_kind"] == "nap"), "")
            if nap_woken_bot:
                first_speaker = "巧克力" if nap_woken_bot == "香子兰" else "香子兰"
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
                "nap_woken_bot": nap_woken_bot,
            })
            state["manual_banter_pending"] = False
            if life_trigger is not None:
                state["life_banter_dates"][life_trigger] = datetime.fromtimestamp(now, LIFE_TIMEZONE).date().isoformat()
            if not self._save_locked():
                return None
            if self.logger:
                self.logger.info(
                    "已启动双猫自主闲聊 | first=%s | max_messages=%s | source=%s | topic=%s | subtopic_id=%s",
                    banter["next_bot"], message_count, topic.get("source_mode", topic["category_id"]), banter["topic_title"], banter["topic_subtopic_id"],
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
                if banter.get("topic_category_id") not in NAP_CATEGORIES:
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

            if _bedtime_banter_expired(banter, now):
                _clear_banter_state(banter)
                self._save_locked()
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
            if _bedtime_banter_expired(banter, now):
                _clear_banter_state(banter)
                self._save_locked()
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
            if (owner_returned and not banter.get("manual_trigger")
                    and banter.get("topic_category_id") not in (*LIFE_TRIGGER_CATEGORIES.values(), *NAP_CATEGORIES)
                    and not banter.get("cancel_requested")):
                # 当前 turn 已被本 Bot 原子认领；主人介入只阻止下一条，不能丢弃正在生成的这条。
                banter["cancel_requested"] = True
                self._save_locked()
            # cancel_requested 时仍允许当前 claim 进入发送并完成；complete_banter_turn
            # 会在发送成功后清理整轮，确保“当前消息完成后暂停”。
            if (_bedtime_banter_expired(banter, now) or bot.get("status") != "awake"
                    or now - bot.get("last_heartbeat_at", 0.0) > 180):
                # 固定夜间睡眠/进程失联优先于尚未发送的自主台词。
                _clear_banter_state(banter)
                self._save_locked()
                return False
            return True

    def complete_banter_turn(self, bot_name, banter_id, line, now=None, turn_index=None, *, stop_after_turn=False, important=False, continue_dialogue=True, next_speaker=None):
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

            if turn_index == 0 and banter.get("topic_category_id") not in NAP_CATEGORIES:
                state = self._runtime_state
                previous = state.get("last_banter_starter")
                state["banter_starter_streak"] = min(2, state.get("banter_starter_streak", 0) + 1) if previous == bot_name else 1
                state["last_banter_starter"] = bot_name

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

            # 小睡通知使用相同发送屏障，但固定 1/2/3 句，不消耗普通自主聊天冷却。
            category = banter.get("topic_category_id")
            if category in NAP_CATEGORIES:
                cancelled = stop_after_turn or banter.get("cancel_requested")
                if cancelled or banter["turns_remaining"] <= 0:
                    if category == NAP_START and not cancelled:
                        state = self._runtime_state
                        sleeper = banter["speaker_sequence"][0]
                        bot = state["bots"][sleeper]
                        peer = state["bots"]["巧克力" if sleeper == "香子兰" else "香子兰"]
                        local = datetime.fromtimestamp(now, LIFE_TIMEZONE)
                        if (bot["status"] == "awake" and peer["status"] == "awake"
                                and bot["nap_date"] != local.date().isoformat()
                                and 10 <= local.hour < LIFE_BEDTIME_HOUR
                                and now - state["last_human_message_at"] >= LIFE_OWNER_AWAY_SECONDS
                                and not state.get("manual_banter_pending")):
                            bot.update(status="sleeping", sleep_kind="nap", just_woke=False,
                                       sleep_until=now + random.uniform(LIFE_NAP_SLEEP_MIN_MINUTES, LIFE_NAP_SLEEP_MAX_MINUTES)*60,
                                       next_nap_at=0.0, nap_date=local.date().isoformat())
                            if self.logger:
                                self.logger.info("猫娘作息状态变化 | bot=%s | event=nap_sleep", sleeper)
                    _clear_banter_state(banter)
                else:
                    banter["next_bot"] = banter["speaker_sequence"][banter["speaker_index"]]
                    banter["next_turn_at"] = now + random.uniform(LIFE_BANTER_TURN_MIN_SECONDS, LIFE_BANTER_TURN_MAX_SECONDS)
                return self._save_locked()

            # AI may end early only after both roles have actually spoken.
            # Partial/failed send and owner cancellation retain higher priority.
            spoken = set(banter.get("speaker_sequence", [])[:turn_index + 1])
            spoken.add(bot_name)
            natural_end = continue_dialogue is False and turn_index >= 1 and len(spoken) >= 2
            if natural_end and self.logger:
                self.logger.info("自主聊天由模型自然结束 | bot=%s | id=%s | turns=%s", bot_name, banter_id, turn_index + 1)
            if stop_after_turn or natural_end or banter.get("cancel_requested") or banter["turns_remaining"] <= 0:
                banter["cooldown_until"] = now + random.uniform(
                    LIFE_BANTER_COOLDOWN_MIN_SECONDS, LIFE_BANTER_COOLDOWN_MAX_SECONDS
                )
                _clear_banter_state(banter)
            else:
                sequence = banter.get("speaker_sequence", [])
                index = banter["speaker_index"]
                other = "巧克力" if bot_name == "香子兰" else "香子兰"
                # Keep confirmed prefix immutable; adapt only the next slot after QQ commit.
                # The original sequence is the fallback for older callers.
                planned = sequence[index] if index < len(sequence) else other
                chosen = bot_name if next_speaker == "self" else other if next_speaker == "partner" else planned
                # 叫醒者首句成功后，必须由刚醒的角色接话；之后恢复原 AI 交接逻辑。
                if turn_index == 0 and banter.get("nap_woken_bot"):
                    chosen = banter["nap_woken_bot"]
                if sequence[max(0, index - 3):index] == [bot_name] * 3:
                    chosen = other
                if len(spoken) < 2 and (continue_dialogue is False or banter["turns_remaining"] == 1):
                    chosen = other  # Allow both to participate even in the shortest round.
                if index < len(sequence):
                    sequence[index] = chosen
                else:
                    sequence.append(chosen)
                banter["next_bot"] = chosen
                if self.logger:
                    self.logger.info("自主聊天下一位 | bot=%s | requested=%s | next=%s | turn_index=%s",
                                     bot_name, next_speaker, chosen, index)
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
                if banter.get("turn_phase") == "sending" and banter.get("topic_category_id") not in NAP_CATEGORIES:
                    banter["cooldown_until"] = now + 10 * 60
                _clear_banter_state(banter)
                return self._save_locked()
            banter["retry_count"] += 1
            banter["claim_bot"] = None
            banter["claim_until"] = 0.0
            banter["claim_turn_index"] = -1
            banter["turn_phase"] = "idle"
            if banter["retry_count"] >= LIFE_BANTER_MAX_RETRIES:
                if banter.get("topic_category_id") not in NAP_CATEGORIES:
                    banter["cooldown_until"] = now + 10 * 60
                _clear_banter_state(banter)
            else:
                banter["next_turn_at"] = now + 15
            return self._save_locked()

