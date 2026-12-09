# -*- coding: utf-8 -*-
from modules import prompts as p
import json
import re
import time
from modules.file_lock import _CrossProcessFileLock
from modules.settings import LIFE_BANTER_MAX_RETRIES, LIFE_NIGHT_WAKE_OVERRIDE_MINUTES, LIFE_TIMEZONE
from datetime import datetime

NAP_START = "life_nap_start"
NAP_WAKE = "life_nap_wake"
NAP_CATEGORIES = (NAP_START, NAP_WAKE)

def life_status_prompt(state):
    bots = state.get("bots", {})
    labels = {"nap": "正在小睡", "night": "正在夜间睡眠"}
    return "【当前生活状态】" + "；".join(
        name + "：" + (labels.get(bots.get(name, {}).get("sleep_kind"), "正在睡觉")
                        if bots.get(name, {}).get("status") == "sleeping" else "清醒")
        for name in ("香子兰", "巧克力")
    ) + "。" + p.LIFE_STATUS_PROMPT

def _default_life_runtime_state():
    """生活状态只保存客观状态和时间戳，不包含本地情绪判定。"""
    return {
        "last_human_message_at": 0.0,
        "last_human_message_id": "",
        "recent_human_message_ids": [],
        # 每个 QQ 应用独立保存自己的群 OpenID，供重启后主动群发恢复目标。
        "group_openids": {name: "" for name in ("香子兰", "巧克力")},
        "bots": {
            name: {
                "status": "awake",
                "sleep_kind": None,
                "sleep_until": 0.0,
                "night_sleep_date": "",
                "night_wake_at": 0.0,
                "last_night_woke_at": 0.0,
                "wake_override_until": 0.0,
                "just_woke": False,
                "next_nap_at": 0.0,
                "nap_date": "",
                "session_started_at": 0.0,
                "last_group_context_at": 0.0,
                "last_heartbeat_at": 0.0,
            }
            for name in ("香子兰", "巧克力")
        },
        "topic_history": [],
        "last_banter_starter": "",
        "banter_starter_streak": 0,
        # 每个作息主题每天最多启动一次，双 Bot 与重启共用。
        "life_banter_dates": {"bedtime": "", "wakeup": ""},
        # /r 请求可在当前已认领的台词结束后排队启动。
        "manual_banter_pending": False,
        "banter": {
            "active": False,
            "banter_id": "",
            "next_bot": None,
            "turns_remaining": 0,
            "last_line": "",
            "next_turn_at": 0.0,
            "cooldown_until": 0.0,
            "claim_bot": None,
            "claim_until": 0.0,
            "retry_count": 0,
            "topic_subtopic_id": "",
            "topic_category_id": "",
            "topic_title": "",
            "topic_prompt": "",
            "topic_requires_history": False,
            "time_context": {},
            "topic_recorded": False,
            "speaker_sequence": [],
            "speaker_index": 0,
            # Explicit per-message barrier: the next turn cannot be claimed until
            # the current Bot's QQ send call has completed successfully and committed.
            "turn_phase": "idle",
            "claim_turn_index": -1,
            "last_sent_index": -1,
            "cancel_requested": False,
            "manual_trigger": False,
            "nap_woken_bot": "",
        },
    }


def _clear_banter_state(banter):
    """Clear one active run while preserving its cooldown timestamp."""
    banter.update({
        "active": False,
        "banter_id": "",
        "next_bot": None,
        "turns_remaining": 0,
        "last_line": "",
        "next_turn_at": 0.0,
        "claim_bot": None,
        "claim_until": 0.0,
        "retry_count": 0,
        "topic_subtopic_id": "",
        "topic_category_id": "",
        "topic_title": "",
        "topic_prompt": "",
        "topic_requires_history": False,
        "time_context": {},
        "topic_recorded": False,
        "speaker_sequence": [],
        "speaker_index": 0,
        "turn_phase": "idle",
        "claim_turn_index": -1,
        "last_sent_index": -1,
        "cancel_requested": False,
        "manual_trigger": False,
        "nap_woken_bot": "",
    })


def _life_timestamp(value):
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return value if 0.0 <= value < 1e15 else 0.0


def _normalize_life_runtime_state(raw):
    """兼容旧 JSON；损坏或缺失的生活状态字段安全回退默认值。"""
    state = _default_life_runtime_state()
    if not isinstance(raw, dict):
        return state
    state["last_human_message_at"] = _life_timestamp(raw.get("last_human_message_at"))
    last_human_message_id = raw.get("last_human_message_id")
    state["last_human_message_id"] = last_human_message_id if isinstance(last_human_message_id, str) else ""
    raw_recent_human_ids = raw.get("recent_human_message_ids", [])
    if isinstance(raw_recent_human_ids, list):
        state["recent_human_message_ids"] = [
            item for item in raw_recent_human_ids[-128:]
            if isinstance(item, str) and item.strip()
        ]
    if state["last_human_message_id"] and state["last_human_message_id"] not in state["recent_human_message_ids"]:
        state["recent_human_message_ids"].append(state["last_human_message_id"])
        state["recent_human_message_ids"] = state["recent_human_message_ids"][-128:]
    pending = raw.get("manual_banter_pending")
    state["manual_banter_pending"] = pending.strip()[:200] if isinstance(pending, str) and pending.strip() else pending is True
    raw_life_dates = raw.get("life_banter_dates")
    if isinstance(raw_life_dates, dict):
        for key in state["life_banter_dates"]:
            value = raw_life_dates.get(key)
            if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                state["life_banter_dates"][key] = value
    raw_group_openids = raw.get("group_openids")
    if isinstance(raw_group_openids, dict):
        for name in ("香子兰", "巧克力"):
            value = raw_group_openids.get(name)
            if isinstance(value, str):
                state["group_openids"][name] = value.strip()[:256]
    raw_bots = raw.get("bots") if isinstance(raw.get("bots"), dict) else {}
    for name in ("香子兰", "巧克力"):
        item = raw_bots.get(name)
        if not isinstance(item, dict):
            continue
        target = state["bots"][name]
        status = item.get("status")
        if status in ("awake", "sleeping"):
            target["status"] = status
        sleep_kind = item.get("sleep_kind")
        if sleep_kind in ("night", "nap"):
            target["sleep_kind"] = sleep_kind
        target["sleep_until"] = _life_timestamp(item.get("sleep_until"))
        target["night_wake_at"] = _life_timestamp(item.get("night_wake_at"))
        target["last_night_woke_at"] = _life_timestamp(item.get("last_night_woke_at"))
        target["wake_override_until"] = _life_timestamp(item.get("wake_override_until"))
        target["next_nap_at"] = _life_timestamp(item.get("next_nap_at"))
        target["session_started_at"] = _life_timestamp(item.get("session_started_at"))
        target["last_group_context_at"] = _life_timestamp(item.get("last_group_context_at"))
        target["last_heartbeat_at"] = _life_timestamp(item.get("last_heartbeat_at"))
        target["just_woke"] = item.get("just_woke") is True
        nap_date = item.get("nap_date")
        if isinstance(nap_date, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", nap_date):
            target["nap_date"] = nap_date
        night_date = item.get("night_sleep_date")
        if isinstance(night_date, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", night_date):
            target["night_sleep_date"] = night_date
        if target["status"] == "awake":
            target["sleep_kind"] = None
            target["sleep_until"] = 0.0
        elif target["sleep_kind"] is None:
            target["sleep_kind"] = "nap"
        # 兼容升级时仍处于小睡中的旧状态。小睡不会跨固定午夜作息。
        if target["sleep_kind"] == "nap" and not target["nap_date"] and target["sleep_until"]:
            try:
                target["nap_date"] = datetime.fromtimestamp(target["sleep_until"], LIFE_TIMEZONE).date().isoformat()
            except (ValueError, OSError, OverflowError):
                pass
    starter = raw.get("last_banter_starter")
    if starter in ("香子兰", "巧克力"):
        state["last_banter_starter"] = starter
        streak = raw.get("banter_starter_streak", 0)
        state["banter_starter_streak"] = max(0, min(2, streak)) if type(streak) is int else 0
    raw_topic_history = raw.get("topic_history", [])
    if isinstance(raw_topic_history, list):
        for item in raw_topic_history[-256:]:
            if not isinstance(item, dict):
                continue
            subtopic_id = item.get("subtopic_id")
            used_at = _life_timestamp(item.get("used_at"))
            if not isinstance(subtopic_id, str) or not subtopic_id.strip() or not used_at:
                continue
            state["topic_history"].append({
                "subtopic_id": subtopic_id[:120],
                "category_id": str(item.get("category_id", ""))[:80],
                "used_at": used_at,
                "banter_id": str(item.get("banter_id", ""))[:80],
            })

    raw_banter = raw.get("banter") if isinstance(raw.get("banter"), dict) else {}
    banter = state["banter"]
    banter["active"] = raw_banter.get("active") is True
    banter_id = raw_banter.get("banter_id")
    banter["banter_id"] = banter_id[:80] if isinstance(banter_id, str) else ""
    next_bot = raw_banter.get("next_bot")
    banter["next_bot"] = next_bot if next_bot in ("香子兰", "巧克力") else None
    try:
        turns = int(raw_banter.get("turns_remaining", 0))
    except (TypeError, ValueError):
        turns = 0
    banter["turns_remaining"] = max(0, min(10, turns))
    last_line = raw_banter.get("last_line")
    banter["last_line"] = last_line[:800] if isinstance(last_line, str) else ""
    banter["next_turn_at"] = _life_timestamp(raw_banter.get("next_turn_at"))
    banter["cooldown_until"] = _life_timestamp(raw_banter.get("cooldown_until"))
    claim_bot = raw_banter.get("claim_bot")
    banter["claim_bot"] = claim_bot if claim_bot in ("香子兰", "巧克力") else None
    banter["claim_until"] = _life_timestamp(raw_banter.get("claim_until"))
    try:
        retries = int(raw_banter.get("retry_count", 0))
    except (TypeError, ValueError):
        retries = 0
    banter["retry_count"] = max(0, min(LIFE_BANTER_MAX_RETRIES, retries))
    for key, limit in (("topic_subtopic_id", 120), ("topic_category_id", 80),
                       ("topic_title", 200), ("topic_prompt", 1200)):
        value = raw_banter.get(key)
        banter[key] = value[:limit] if isinstance(value, str) else ""
    banter["topic_requires_history"] = raw_banter.get("topic_requires_history") is True
    raw_time_context = raw_banter.get("time_context")
    if isinstance(raw_time_context, dict):
        banter["time_context"] = {
            str(key)[:40]: str(value)[:160]
            for key, value in raw_time_context.items()
            if isinstance(key, str) and isinstance(value, (str, int, float))
        }
    banter["topic_recorded"] = raw_banter.get("topic_recorded") is True
    banter["cancel_requested"] = raw_banter.get("cancel_requested") is True
    banter["manual_trigger"] = raw_banter.get("manual_trigger") is True
    woken = raw_banter.get("nap_woken_bot")
    banter["nap_woken_bot"] = woken if woken in ("香子兰", "巧克力") else ""
    raw_sequence = raw_banter.get("speaker_sequence", [])
    if isinstance(raw_sequence, list):
        banter["speaker_sequence"] = [
            item for item in raw_sequence[:10] if item in ("香子兰", "巧克力")
        ]
    try:
        speaker_index = int(raw_banter.get("speaker_index", 0))
    except (TypeError, ValueError):
        speaker_index = 0
    banter["speaker_index"] = max(0, min(10, speaker_index))
    raw_phase = raw_banter.get("turn_phase")
    if raw_phase in ("idle", "generating", "sending"):
        banter["turn_phase"] = raw_phase
    else:
        # V2.1.1 compatibility: a persisted claim means that turn was in progress.
        banter["turn_phase"] = "generating" if banter["claim_bot"] else "idle"
    try:
        claim_turn_index = int(raw_banter.get("claim_turn_index", speaker_index if banter["claim_bot"] else -1))
    except (TypeError, ValueError):
        claim_turn_index = speaker_index if banter["claim_bot"] else -1
    banter["claim_turn_index"] = max(-1, min(9, claim_turn_index))
    try:
        last_sent_index = int(raw_banter.get("last_sent_index", speaker_index - 1))
    except (TypeError, ValueError):
        last_sent_index = speaker_index - 1
    banter["last_sent_index"] = max(-1, min(9, last_sent_index))
    if not banter["active"] or not banter["next_bot"] or banter["turns_remaining"] <= 0:
        cooldown_until = banter["cooldown_until"]
        _clear_banter_state(banter)
        banter["cooldown_until"] = cooldown_until
    return state


class LifeStateMixin:
    def set_group_openid(self, bot_name, group_openid):
        """持久化当前 Bot 的目标群 OpenID，避免重启后依赖新群消息恢复发送目标。"""
        if bot_name not in ("香子兰", "巧克力"):
            return False
        group_openid = str(group_openid or "").strip()[:256]
        if not group_openid:
            return False
        with _CrossProcessFileLock(self.storage_path):
            if not self._reload_locked():
                return False
            targets = self._runtime_state.setdefault(
                "group_openids", {"香子兰": "", "巧克力": ""}
            )
            if targets.get(bot_name) == group_openid:
                return True
            targets[bot_name] = group_openid
            return self._save_locked()

    def get_group_openid(self, bot_name):
        """读取当前 Bot 已持久化的群发送目标。"""
        if bot_name not in ("香子兰", "巧克力"):
            return ""
        with _CrossProcessFileLock(self.storage_path):
            if not self._reload_locked():
                return ""
            targets = self._runtime_state.get("group_openids", {})
            value = targets.get(bot_name, "") if isinstance(targets, dict) else ""
            return value if isinstance(value, str) else ""

    def register_life_session(self, bot_name, now=None):
        """Bot 每次登录建立新会话；随机聊天空闲计时从最近启动或主人发言时间起算。"""
        now = _life_timestamp(now or time.time())
        if bot_name not in ("香子兰", "巧克力"):
            return False
        with _CrossProcessFileLock(self.storage_path):
            if not self._reload_locked():
                return False
            bot = self._runtime_state["bots"][bot_name]
            bot["session_started_at"] = now
            bot["last_heartbeat_at"] = now
            bot["last_group_context_at"] = 0.0
            # 任一 Bot 重启都终止旧进程遗留的自主聊天任务，避免旧任务卡住或重复发送。
            banter = self._runtime_state["banter"]
            if banter["active"]:
                _clear_banter_state(banter)
            return self._save_locked()

    def heartbeat_life_session(self, bot_name, now=None):
        now = _life_timestamp(now or time.time())
        if bot_name not in ("香子兰", "巧克力"):
            return False
        with _CrossProcessFileLock(self.storage_path):
            if not self._reload_locked():
                return False
            bot = self._runtime_state["bots"][bot_name]
            if now - bot["last_heartbeat_at"] < 55:
                return True
            bot["last_heartbeat_at"] = now
            return self._save_locked()

    def is_latest_human_group_message(self, message_id):
        """判断排队中的群聊请求是否仍对应主人最新一条消息。

        两个 Bot 进程共享 last_human_message_id。等待双 Bot 回复协调锁期间，
        如果主人又发了新消息，旧请求拿到锁后会被丢弃，不再调用 DeepSeek。
        """
        message_id = str(message_id or "").strip()
        if not message_id:
            # 极少数没有 QQ message_id 的事件无法可靠比较，维持兼容行为。
            return True
        with _CrossProcessFileLock(self.storage_path):
            if not self._reload_locked():
                # 无法确认是否最新时采取 fail-closed，避免发送过期回复。
                return False
            return message_id == self._runtime_state.get("last_human_message_id", "")

    def record_human_group_message(self, bot_name, now=None, message_id=None, interrupt_banter=True):
        """记录真人群消息；同一 QQ 消息被两个 Bot 进程重复投递时只应用一次副作用。"""
        now = _life_timestamp(now or time.time())
        if bot_name not in ("香子兰", "巧克力"):
            return False
        message_id = str(message_id or "").strip()
        with _CrossProcessFileLock(self.storage_path):
            if not self._reload_locked():
                return False
            state = self._runtime_state
            bot = state["bots"][bot_name]

            # 两个 Bot 都需要记录自己收到过群上下文，但同一条消息不能被第二个进程
            # 再次当作“主人重新介入”，否则可能刚启动的 /r 任务会被重复事件立即取消。
            recent_ids = state.setdefault("recent_human_message_ids", [])
            if message_id and (message_id == state.get("last_human_message_id") or message_id in recent_ids):
                bot["last_group_context_at"] = now
                bot["last_heartbeat_at"] = now
                return self._save_locked()

            state["last_human_message_at"] = max(state["last_human_message_at"], now)
            # 非执行者收到控制指令仍记录活动与续期，但不认领中断副作用；
            # 两应用 ID 不同，巧克力的迟到 /r 事件不能取消香子兰刚启动的任务。
            if interrupt_banter:
                if message_id:
                    state["last_human_message_id"] = message_id
                    recent_ids.append(message_id)
                    state["recent_human_message_ids"] = recent_ids[-128:]
                state["manual_banter_pending"] = False
            bot["last_group_context_at"] = now
            bot["last_heartbeat_at"] = now
            # 若夜间已被叫醒，真人群消息为两只已临时清醒的 Bot 顺延清醒时间。
            # 在同一个事务中处理，避免另一进程收到相同 ID 后走去重分支而漏掉续期。
            # 不唤醒正在睡眠的 Bot，也不改变未被叫醒时的固定夜间作息。
            for awake_bot in state["bots"].values():
                if (awake_bot["status"] == "awake" and awake_bot["night_wake_at"] > now
                        and awake_bot["wake_override_until"] > 0):
                    awake_bot["wake_override_until"] = max(
                        awake_bot["wake_override_until"], now + LIFE_NIGHT_WAKE_OVERRIDE_MINUTES * 60
                    )
            # 主人回来后不再开启下一条；若当前 Bot 已认领一条消息，则在该条边界暂停。
            banter = state["banter"]
            if interrupt_banter and banter["active"]:
                if banter.get("claim_bot"):
                    banter["cancel_requested"] = True
                else:
                    _clear_banter_state(banter)
            return self._save_locked()

    def get_life_snapshot(self):
        with _CrossProcessFileLock(self.storage_path):
            if not self._reload_locked():
                return _default_life_runtime_state()
            # JSON round-trip 给调用方独立副本，防止修改内存态。
            return json.loads(json.dumps(self._runtime_state, ensure_ascii=False))

