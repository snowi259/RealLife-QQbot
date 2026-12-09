# -*- coding: utf-8 -*-
from modules import prompts as p
from datetime import datetime
from datetime import time as datetime_time
from modules.random_chat import force_wake_nap
import random
import time
from datetime import timedelta
from modules.file_lock import _CrossProcessFileLock
from modules.life.state import _life_timestamp, _clear_banter_state, NAP_START, NAP_WAKE
from modules.random_chat import build_time_context
import uuid
from modules.settings import LIFE_BEDTIME_HOUR, LIFE_NAP_AWAKE_MAX_MINUTES, LIFE_NAP_AWAKE_MIN_MINUTES, LIFE_NIGHT_SLEEP_MAX_HOURS, LIFE_NIGHT_SLEEP_MIN_HOURS, LIFE_NIGHT_WAKE_OVERRIDE_MINUTES, LIFE_OWNER_AWAY_SECONDS, LIFE_TIMEZONE

def _nap_task_ready(state, names, now):
    return (not state["banter"]["active"] and not state.get("manual_banter_pending")
            and all(state["group_openids"].get(n) and state["bots"][n]["session_started_at"]
                    and now - state["bots"][n]["last_heartbeat_at"] <= 180
                    and state["bots"][n]["status"] == "awake" for n in names))


def _queue_nap_banter(state, category, sequence, now):
    """Use the existing autonomous claim/send/commit barrier, without regular cooldown or topic history."""
    banter = state["banter"]
    _clear_banter_state(banter)
    title = p.NAP_START_TOPIC_TITLE if category == NAP_START else p.NAP_WAKE_TOPIC_TITLE
    banter.update(active=True, banter_id=uuid.uuid4().hex, next_bot=sequence[0],
                  turns_remaining=len(sequence), next_turn_at=now, speaker_sequence=sequence,
                  topic_category_id=category, topic_title=title, topic_prompt=title,
                  time_context=build_time_context(now, LIFE_TIMEZONE))


class SleepMixin:
    def get_bot_life_status(self, bot_name):
        if bot_name not in ("香子兰", "巧克力"):
            return "awake"
        snapshot = self.get_life_snapshot()
        return snapshot["bots"][bot_name]["status"]

    def wake_bot(self, bot_name, now=None):
        """只由真正 @ 或明确点名触发；返回是否从睡眠中唤醒。"""
        now = _life_timestamp(now or time.time())
        if bot_name not in ("香子兰", "巧克力"):
            return False
        with _CrossProcessFileLock(self.storage_path):
            if not self._reload_locked():
                return False
            bot = self._runtime_state["bots"][bot_name]
            if bot["status"] != "sleeping":
                return False
            was_night = bot["sleep_kind"] == "night" and bot["night_wake_at"] > now
            bot["status"] = "awake"
            bot["sleep_kind"] = None
            bot["sleep_until"] = 0.0
            bot["just_woke"] = True
            bot["next_nap_at"] = now + random.uniform(
                LIFE_NAP_AWAKE_MIN_MINUTES, LIFE_NAP_AWAKE_MAX_MINUTES
            ) * 60
            bot["wake_override_until"] = (
                now + LIFE_NIGHT_WAKE_OVERRIDE_MINUTES * 60 if was_night else 0.0
            )
            if not self._save_locked():
                return False
            if self.logger:
                self.logger.info("猫娘被明确呼叫唤醒 | bot=%s | kind=%s", bot_name, "night" if was_night else "nap")
            return True

    def consume_just_woke(self, bot_name):
        if bot_name not in ("香子兰", "巧克力"):
            return False
        with _CrossProcessFileLock(self.storage_path):
            if not self._reload_locked():
                return False
            bot = self._runtime_state["bots"][bot_name]
            if not bot["just_woke"]:
                return False
            bot["just_woke"] = False
            if not self._save_locked():
                return False
            return True

    def tick_bot_sleep(self, bot_name, now=None):
        """检查固定夜间作息和白天随机小睡；不负责情绪变化。"""
        now = _life_timestamp(now or time.time())
        if bot_name not in ("香子兰", "巧克力"):
            return None
        local_now = datetime.fromtimestamp(now, LIFE_TIMEZONE)
        today = local_now.date()
        # 24:00 归属于前一天的夜间作息；沿用原 night_sleep_date 键，兼容旧记录。
        if local_now.hour >= LIFE_BEDTIME_HOUR:
            night_date = today
        elif local_now.hour < 10:
            night_date = today - timedelta(days=1)
        else:
            night_date = None
        night_key = night_date.isoformat() if night_date else ""
        event = None
        changed = False
        with _CrossProcessFileLock(self.storage_path):
            if not self._reload_locked():
                return None
            runtime = self._runtime_state
            bot = runtime["bots"][bot_name]
            other_name = "巧克力" if bot_name == "香子兰" else "香子兰"
            other = runtime["bots"][other_name]
            banter_active = runtime["banter"]["active"]

            # 自主聊天优先于白天随机小睡：任务进行中可强制唤醒 nap；固定夜间睡眠不受影响。
            if banter_active and force_wake_nap(
                bot, now, LIFE_NAP_AWAKE_MIN_MINUTES, LIFE_NAP_AWAKE_MAX_MINUTES
            ):
                event = "nap_woke_for_banter"
                changed = True

            # 固定夜间睡眠优先于尚未结束的白天小睡。
            if bot["status"] == "sleeping" and bot["sleep_kind"] == "nap" and night_key:
                bot["status"] = "awake"
                bot["sleep_kind"] = None
                bot["sleep_until"] = 0.0
                changed = True

            if bot["status"] == "sleeping":
                if now < bot["sleep_until"]:
                    if now - bot["last_heartbeat_at"] >= 55:
                        bot["last_heartbeat_at"] = now
                        changed = True
                    if changed:
                        self._save_locked()
                    return None
                # 自然睡眠结束。
                old_kind = bot["sleep_kind"]
                bot["status"] = "awake"
                bot["sleep_kind"] = None
                bot["sleep_until"] = 0.0
                bot["wake_override_until"] = 0.0
                bot["just_woke"] = False
                bot["next_nap_at"] = now + random.uniform(
                    LIFE_NAP_AWAKE_MIN_MINUTES, LIFE_NAP_AWAKE_MAX_MINUTES
                ) * 60
                if old_kind == "night":
                    bot["night_wake_at"] = 0.0
                    event = "night_woke"
                else:
                    event = "nap_woke"
                    if not night_key and _nap_task_ready(runtime, (bot_name,), now):
                        _queue_nap_banter(runtime, NAP_WAKE, [bot_name], now)
                changed = True

            # 24:00 固定夜间作息。以此前的日历日作为 night_sleep_date。
            if night_key:
                if bot["night_sleep_date"] != night_key:
                    # datetime.time 不接受 hour=24；从当日零点加小时数，正确跨日。
                    bedtime = datetime.combine(night_date, datetime_time(0, 0), tzinfo=LIFE_TIMEZONE) + timedelta(hours=LIFE_BEDTIME_HOUR)
                    duration = random.uniform(LIFE_NIGHT_SLEEP_MIN_HOURS, LIFE_NIGHT_SLEEP_MAX_HOURS) * 3600
                    bot["night_sleep_date"] = night_key
                    bot["night_wake_at"] = bedtime.timestamp() + duration
                    changed = True
                night_wake_at = bot["night_wake_at"]
                if night_wake_at > now:
                    # 仅已被叫醒的 Bot 可延长夜间清醒期；普通群消息不能唤醒睡眠中的 Bot。
                    override_until = bot["wake_override_until"]
                    if bot["status"] == "awake" and override_until > 0:
                        override_until = max(
                            override_until,
                            runtime["last_human_message_at"] + LIFE_NIGHT_WAKE_OVERRIDE_MINUTES * 60,
                        )
                    if override_until > now:
                        # 自唤醒或最后一条真人群消息起不足 30 分钟。
                        if bot["status"] != "awake":
                            bot["status"] = "awake"
                            bot["sleep_kind"] = None
                            bot["sleep_until"] = 0.0
                            changed = True
                    else:
                        if bot["status"] != "sleeping" or bot["sleep_kind"] != "night":
                            bot["status"] = "sleeping"
                            bot["sleep_kind"] = "night"
                            bot["sleep_until"] = night_wake_at
                            bot["just_woke"] = False
                            event = "night_sleep"
                            changed = True
                else:
                    if bot["night_wake_at"]:
                        bot["night_wake_at"] = 0.0
                        bot["wake_override_until"] = 0.0
                        changed = True
                    if bot["status"] == "sleeping" and bot["sleep_kind"] == "night":
                        bot["status"] = "awake"
                        bot["sleep_kind"] = None
                        bot["sleep_until"] = 0.0
                        bot["next_nap_at"] = now + random.uniform(
                            LIFE_NAP_AWAKE_MIN_MINUTES, LIFE_NAP_AWAKE_MAX_MINUTES
                        ) * 60
                        event = "night_woke"
                        changed = True
            else:
                # 白天随机小睡：每只猫娘独立计时，但最多允许一只处于 nap。
                if bot["status"] == "awake" and bot["nap_date"] != today.isoformat():
                    if bot["next_nap_at"] <= 0:
                        bot["next_nap_at"] = now + random.uniform(
                            LIFE_NAP_AWAKE_MIN_MINUTES, LIFE_NAP_AWAKE_MAX_MINUTES
                        ) * 60
                        changed = True
                    elif now >= bot["next_nap_at"]:
                        if banter_active:
                            bot["next_nap_at"] = now + 20 * 60
                            changed = True
                        elif now - runtime["last_human_message_at"] < LIFE_OWNER_AWAY_SECONDS:
                            # 真人仍在交流：两个 Bot 共用最近活动时间；到期小睡暂缓。
                            # 保留原 next_nap_at，不反复写盘；空闲满 30 分钟后再检查入睡资格。
                            pass
                        elif other["status"] == "sleeping" and other["sleep_kind"] == "nap":
                            bot["next_nap_at"] = now + random.uniform(20, 40) * 60
                            changed = True
                        elif _nap_task_ready(runtime, (bot_name, other_name), now):
                            # 先发送睡前交流，最后一条确认后才真正入睡并计入每日次数。
                            roll = random.random()
                            sequence = [bot_name] if roll < .6 else [bot_name, other_name] if roll < .9 else [bot_name, other_name, bot_name]
                            _queue_nap_banter(runtime, NAP_START, sequence, now)
                            # 若任务被主人中断或 API 失败，延后尝试，避免连续重复宣布小睡。
                            bot["next_nap_at"] = now + 20 * 60
                            event = "nap_banter_queued"
                            changed = True

            if event == "night_woke":
                bot["last_night_woke_at"] = now
                changed = True
            if now - bot["last_heartbeat_at"] >= 55:
                bot["last_heartbeat_at"] = now
                changed = True
            if changed and not self._save_locked():
                return None
        return event

