"""Actual provider usage; unknown cache fields are not zero."""
from threading import Lock
from modules.logger import logger

_totals = {}
_lock = Lock()


def normalize_usage(usage):
    usage = usage if isinstance(usage, dict) else {}
    def number(v):
        return v if type(v) is int and v >= 0 else None
    total = number(usage.get("prompt_tokens"))
    output = number(usage.get("completion_tokens"))
    details = usage.get("prompt_tokens_details")
    # Treat absent/null fields as unknown, but reject malformed or inconsistent
    # explicit counters rather than silently interpreting them as a cache miss.
    raw_hits = [usage.get("prompt_cache_hit_tokens")]
    if isinstance(details, dict):
        raw_hits.append(details.get("cached_tokens"))
    raw_hits = [v for v in raw_hits if v is not None]
    raw_miss = usage.get("prompt_cache_miss_tokens")
    invalid = (any(number(v) is None for v in raw_hits)
               or (raw_miss is not None and number(raw_miss) is None)
               or (usage.get("prompt_tokens") is not None and total is None))
    hits = [number(v) for v in raw_hits]
    if invalid or len(set(hits)) > 1:
        return total, output, None, None
    hit = hits[0] if hits else None
    miss = number(raw_miss)
    if total is None and hit is not None and miss is not None:
        total = hit + miss
    if total is not None:
        if (hit is not None and hit > total) or (miss is not None and miss > total):
            return total, output, None, None
        if hit is not None and miss is not None and hit + miss != total:
            return total, output, None, None
        if hit is not None:
            miss = total - hit
        elif miss is not None:
            hit = total - miss
    return total, output, hit, miss


def log_usage(usage, model, actor, context):
    total, output, hit, miss = normalize_usage(usage)
    kind = "memory_extract" if actor == "记忆库" else "emotion_recovery" if "/emotion_score" in context else "reply_retry" if "/reply_retry" in context else "autonomous" if context.startswith("autonomous") else "private" if context.startswith("c2c") else "group"
    with _lock:
        stats = _totals.setdefault((actor, model, kind), [0, 0, 0, 0, 0, 0, 0, 0])
        stats[0] += 1
        stats[1] += total or 0
        stats[2] += output or 0
        if total is not None:
            stats[5] += 1
        if output is not None:
            stats[6] += 1
        if total is not None and hit is not None:
            stats[3] += total
            stats[4] += hit
            stats[7] += 1
        calls, inputs, outputs, known, cached, input_calls, output_calls, cache_calls = stats
    rate = f"{100*hit/total:.2f}%" if total and hit is not None else "unknown"
    accumulated = f"{100*cached/known:.2f}%" if known else "unknown"
    logger.info("API usage | actor=%s | model=%s | type=%s | input=%s | output=%s | cached=%s | uncached=%s | hit_rate=%s | calls=%s | cumulative_input=%s | cumulative_output=%s | cumulative_known_input=%s | cumulative_hit=%s | input_unknown_calls=%s | output_unknown_calls=%s | cache_unknown_calls=%s", actor, model, kind, total, output, hit, miss, rate, calls, inputs, outputs, known, accumulated, calls-input_calls, calls-output_calls, calls-cache_calls)
