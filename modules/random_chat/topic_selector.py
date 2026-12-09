# -*- coding: utf-8 -*-
"""JSON-backed topic loading, time context, weighted selection and turn planning."""

from modules import prompts as p
import copy
import json
import random
import math
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set

_CACHE = {}
_WEEKDAYS = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")


def _load_cached_json(path: Path, cache_key: str) -> Dict[str, Any]:
    path = Path(path)
    stat = path.stat()
    key = (str(path.resolve()), stat.st_mtime_ns, stat.st_size)
    cached = _CACHE.get((cache_key, key))
    if cached is not None:
        return copy.deepcopy(cached)
    with path.open("r", encoding="utf-8-sig") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError("{} 顶层必须是 JSON 对象".format(path.name))
    # Keep only the newest cached version for this logical file.
    for old_key in list(_CACHE):
        if old_key[0] == cache_key:
            _CACHE.pop(old_key, None)
    _CACHE[(cache_key, key)] = payload
    return copy.deepcopy(payload)


def load_topic_pool(path: Any) -> Dict[str, Any]:
    """Load and validate the single-file topic pool."""
    payload = _load_cached_json(Path(path), "topics")
    categories = payload.get("categories")
    if not isinstance(categories, list) or not categories:
        raise ValueError("random_topics.json 必须包含非空 categories 数组")
    seen_categories = set()
    seen_subtopics = set()
    for category in categories:
        if not isinstance(category, dict):
            raise ValueError("话题分类必须是对象")
        category_id = category.get("category_id")
        subtopics = category.get("subtopics")
        if not isinstance(category_id, str) or not category_id.strip():
            raise ValueError("话题分类缺少 category_id")
        if category_id in seen_categories:
            raise ValueError("重复的 category_id: {}".format(category_id))
        seen_categories.add(category_id)
        if not isinstance(subtopics, list) or not subtopics:
            raise ValueError("分类 {} 缺少 subtopics".format(category_id))
        for topic in subtopics:
            if not isinstance(topic, dict):
                raise ValueError("子话题必须是对象")
            subtopic_id = topic.get("subtopic_id")
            if not isinstance(subtopic_id, str) or not subtopic_id.strip():
                raise ValueError("子话题缺少 subtopic_id")
            if subtopic_id in seen_subtopics:
                raise ValueError("重复的 subtopic_id: {}".format(subtopic_id))
            seen_subtopics.add(subtopic_id)
            for required in ("title", "prompt_hint"):
                if not isinstance(topic.get(required), str) or not topic[required].strip():
                    raise ValueError("子话题 {} 缺少 {}".format(subtopic_id, required))
            tags = topic.get("time_tags", ["any"])
            if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
                raise ValueError("子话题 {} 的 time_tags 格式无效".format(subtopic_id))
            topic.setdefault("time_tags", ["any"])
            topic.setdefault("requires_history", False)
            topic.setdefault("enabled", True)
    payload["category_count"] = len(seen_categories)
    payload["subtopic_count"] = len(seen_subtopics)
    return payload


def load_random_chat_config(path: Any) -> Dict[str, Any]:
    """Load the independent runtime configuration."""
    payload = _load_cached_json(Path(path), "config")
    if not isinstance(payload.get("topic_weights", {}), dict):
        raise ValueError("topic_weights 必须是对象")
    dedup = payload.get("dedup", {})
    if not isinstance(dedup, dict):
        raise ValueError("dedup 必须是对象")
    if dedup.get("method", "subtopic_id") != "subtopic_id":
        raise ValueError("V2.1 仅支持 subtopic_id 精确去重")
    message_count = payload.get("message_count", {})
    if not isinstance(message_count, dict):
        raise ValueError("message_count 必须是对象")
    return payload


def build_time_context(now: float, tzinfo: Any) -> Dict[str, str]:
    """Build basic local date/time context using the caller's LIFE_TIMEZONE."""
    local = datetime.fromtimestamp(float(now), tzinfo)
    hour = local.hour
    if 5 <= hour < 7:
        slot = "early_morning"
        slot_name = "清晨"
    elif 7 <= hour < 10:
        slot = "morning"
        slot_name = "早晨"
    elif 10 <= hour < 12:
        slot = "late_morning"
        slot_name = "上午"
    elif 12 <= hour < 14:
        slot = "noon"
        slot_name = "中午"
    elif 14 <= hour < 17:
        slot = "afternoon"
        slot_name = "下午"
    elif 17 <= hour < 19:
        slot = "evening"
        slot_name = "傍晚"
    elif 19 <= hour < 23:
        slot = "night"
        slot_name = "晚上"
    else:
        slot = "late_night"
        slot_name = "深夜"
    weekday = _WEEKDAYS[local.weekday()]
    return {
        "date": local.strftime("%Y-%m-%d"),
        "time": local.strftime("%H:%M"),
        "weekday": weekday,
        "time_slot": slot,
        "time_slot_name": slot_name,
        "formatted": "{} {}（{}，{}）".format(
            local.strftime("%Y年%m月%d日"),
            local.strftime("%H:%M"),
            weekday,
            slot_name,
        ),
    }


def get_blocked_subtopic_ids(
    topic_history: Sequence[Dict[str, Any]],
    now: float,
    last_rounds: int = 8,
    cooldown_hours: float = 24,
) -> Set[str]:
    """Union of the last N successful runs and all runs inside the time window."""
    valid = []
    for item in topic_history or []:
        if not isinstance(item, dict):
            continue
        subtopic_id = item.get("subtopic_id")
        try:
            used_at = float(item.get("used_at", 0))
        except (TypeError, ValueError, OverflowError):
            continue
        if isinstance(subtopic_id, str) and subtopic_id and 0 <= used_at <= now + 60:
            valid.append((used_at, subtopic_id))
    valid.sort(key=lambda item: item[0])
    blocked = {subtopic_id for _, subtopic_id in valid[-max(0, int(last_rounds)):]} if last_rounds else set()
    cutoff = now - max(0.0, float(cooldown_hours)) * 3600.0
    blocked.update(subtopic_id for used_at, subtopic_id in valid if used_at >= cutoff)
    return blocked


def select_topic(
    topic_pool: Dict[str, Any],
    config: Dict[str, Any],
    time_context: Dict[str, str],
    topic_history: Sequence[Dict[str, Any]],
    now: Optional[float] = None,
    rng: Any = random,
    *,
    trigger_category: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Select one enabled subtopic by category, subtopic and time weights."""
    now = float(now if now is not None else datetime.now().timestamp())
    dedup = config.get("dedup", {})
    blocked = get_blocked_subtopic_ids(
        topic_history,
        now,
        last_rounds=dedup.get("last_rounds", 8),
        cooldown_hours=dedup.get("cooldown_hours", 24),
    )
    topic_weights = config.get("topic_weights", {})
    subtopic_weights = config.get("subtopic_weights", {})
    time_adjustment = config.get("time_adjustment", {})
    slot = time_context.get("time_slot", "")
    slot_multipliers = time_adjustment.get("slot_multipliers", {}).get(slot, {})
    tag_multiplier = float(time_adjustment.get("matching_tag_multiplier", 1.0))
    min_multiplier = float(time_adjustment.get("min_multiplier", 0.7))
    max_multiplier = float(time_adjustment.get("max_multiplier", 1.5))
    use_time = time_adjustment.get("enabled", True) is True

    candidates = []
    weights = []
    for category in topic_pool.get("categories", []):
        category_id = category.get("category_id")
        # 作息专属分类只能由作息触发，普通随机闲聊与 /r 不会抽到。
        if trigger_category is None:
            if category.get("trigger_only") is True:
                continue
        elif category_id != trigger_category or category.get("trigger_only") is not True:
            continue
        category_weight = float(topic_weights.get(category_id, 1.0))
        if category_weight <= 0:
            continue
        time_multiplier = float(slot_multipliers.get(category_id, 1.0)) if use_time else 1.0
        time_multiplier = max(min_multiplier, min(max_multiplier, time_multiplier))
        for topic in category.get("subtopics", []):
            subtopic_id = topic.get("subtopic_id")
            if topic.get("enabled", True) is False or subtopic_id in blocked:
                continue
            tags = topic.get("time_tags", ["any"])
            matches_time = "any" in tags or slot in tags
            # Prefer matching time-tagged items, but never let time alone empty the pool.
            if not matches_time and tags:
                topic_time_multiplier = 0.85
            else:
                topic_time_multiplier = tag_multiplier if tags and "any" not in tags else 1.0
            subtopic_weight = float(subtopic_weights.get(subtopic_id, 1.0))
            weight = category_weight * time_multiplier * topic_time_multiplier * max(0.0, subtopic_weight)
            if weight > 0:
                candidates.append((category, topic))
                weights.append(weight)
    if not candidates:
        return None
    category, topic = rng.choices(candidates, weights=weights, k=1)[0]
    selected = copy.deepcopy(topic)
    selected["category_id"] = category["category_id"]
    selected["category_name"] = category.get("name", category["category_id"])
    selected["time_context"] = copy.deepcopy(time_context)
    return selected


TOPIC_SOURCE_WEIGHTS = {"memory": 40, "continuation": 35, "random": 15, "free": 10}


def select_dialogue_topic(topic_pool, config, time_context, topic_history, history, now, rng=random):
    """Pick a source, then resolve it; unavailable sources are removed and redrawn."""
    dedup = config.get("dedup", {})
    blocked = get_blocked_subtopic_ids(topic_history, now,
        dedup.get("last_rounds", 8), dedup.get("cooldown_hours", 24))
    custom = config.get("topic_source_weights", {})
    if not isinstance(custom, dict):
        custom = {}
    weights = {}
    for name, default in TOPIC_SOURCE_WEIGHTS.items():
        try:
            weight = float(custom.get(name, default))
        except (TypeError, ValueError):
            weight = default
        if math.isfinite(weight) and weight > 0:
            weights[name] = weight

    while weights:
        names = list(weights)
        source = rng.choices(names, weights=list(weights.values()), k=1)[0]
        del weights[source]
        if source == "random":
            topic = select_topic(topic_pool, config, time_context, topic_history, now=now, rng=rng)
            if topic is not None:
                topic["source_mode"] = source
                return topic
            continue
        if source == "memory":
            try:
                from modules.memory_bank.storage import choose_banter_memory
                memory_id = choose_banter_memory(blocked, now, rng)
            except Exception:
                # An unavailable database must not block ordinary chats.
                from modules.logger import logger
                logger.warning("自主聊天长期记忆来源不可用，按剩余权重重抽", exc_info=True)
                memory_id = None
            if memory_id is None:
                continue
            return {"source_mode": source, "category_id": "source_memory",
                    "subtopic_id": "memory:{}".format(memory_id), "title": p.MEMORY_TOPIC_TITLE,
                    "prompt_hint": p.MEMORY_TOPIC_PROMPT,
                    "requires_history": True}
        if source == "continuation":
            # The model decides semantic relevance, not Python. A history offset
            # only identifies the actual available context, not the topic meaning.
            key = "continuation:{}".format(len(history))
            if not history or key in blocked:
                continue
            return {"source_mode": source, "category_id": "source_continuation",
                    "subtopic_id": key, "title": p.CONTINUATION_TOPIC_TITLE,
                    "prompt_hint": p.CONTINUATION_TOPIC_PROMPT,
                    "requires_history": True}
        if source == "free":
            return {"source_mode": source, "category_id": "source_free",
                    "subtopic_id": "free:" + uuid.uuid4().hex, "title": p.FREE_TOPIC_TITLE,
                    "prompt_hint": p.FREE_TOPIC_PROMPT,
                    "requires_history": False}
    return None


def choose_message_count(config: Dict[str, Any], rng: Any = random) -> int:
    """Choose 3-10 individual messages; configured weights make 5-7 common."""
    settings = config.get("message_count", {})
    minimum = max(3, int(settings.get("min", 3)))
    maximum = min(10, int(settings.get("max", 10)))
    raw_weights = settings.get("weights", {})
    counts = list(range(minimum, maximum + 1))
    weights = []
    for count in counts:
        try:
            weight = float(raw_weights.get(str(count), 1.0))
        except (TypeError, ValueError):
            weight = 0.0
        weights.append(max(0.0, weight))
    if not any(weights):
        return rng.randint(minimum, maximum)
    return int(rng.choices(counts, weights=weights, k=1)[0])


def build_speaker_sequence(
    message_count: int,
    first_speaker: str,
    max_consecutive: int = 3,
    rng: Any = random,
) -> List[str]:
    """Build a natural speaking schedule with short 1-3 message runs."""
    count = max(3, min(10, int(message_count)))
    if first_speaker not in ("香子兰", "巧克力"):
        first_speaker = rng.choice(("香子兰", "巧克力"))
    other = "巧克力" if first_speaker == "香子兰" else "香子兰"
    max_run = max(1, min(3, int(max_consecutive)))
    sequence = []
    speaker = first_speaker
    while len(sequence) < count:
        remaining = count - len(sequence)
        run_limit = min(max_run, remaining)
        if not sequence:
            run_limit = min(run_limit, count - 1)  # Ensure both Bots speak.
        run_length = rng.randint(1, max(1, run_limit))
        sequence.extend([speaker] * run_length)
        speaker = other if speaker == first_speaker else first_speaker
    if len(set(sequence)) == 1:
        sequence[-1] = other
    return sequence[:count]
