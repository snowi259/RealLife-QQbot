"""Conservative heuristic, not an exact tokenizer. Keep explicit headroom."""
import json
import math
from modules.api.client import CONTEXT_LIMITS


def estimate(text):
    # CJK commonly costs 1–2 tokens; reserve two per character. ASCII is
    # conservatively budgeted at one token/character (URLs/code may be dense).
    return sum(1 if ord(c)<128 else 2 if ord(c)<0x10000 else 4 for c in text)


def fit_text(text, budget):
    size=0
    for i,c in enumerate(text):
        size+=1 if ord(c)<128 else 2 if ord(c)<0x10000 else 4
        if size>budget:
            return text[:i]
    return text


def input_budget(model, output=1024):
    limit = CONTEXT_LIMITS.get(model)
    return max(0, limit - output - 384) if limit else None


def size_messages(messages):
    return estimate(json.dumps(messages, ensure_ascii=False, separators=(',', ':'))) + 32 * len(messages)
