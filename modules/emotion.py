# -*- coding: utf-8 -*-
import re

def _valid_emotion_score(value):
    """只检查传输协议的整数范围，不做情绪判断、加减分或限幅。"""
    return type(value) is int and -100 <= value <= 100


def is_important_emotion(previous, current):
    """仅标记重大变化；不修改模型给出的情感数值。"""
    if not (_valid_emotion_score(previous) and _valid_emotion_score(current)):
        return False
    delta = current - previous
    return (delta >= 25 or delta <= -30
            or previous < 60 <= current or previous > -80 >= current)


def _read_emotion_scores(data):
    """仅验证传输/存储格式；不改变任何有效的 DeepSeek 分数。"""
    if not isinstance(data, dict):
        raise ValueError("emotion_scores 必须是 JSON 对象")
    scores = {}
    for name in ("香子兰", "巧克力"):
        score = data.get(name, 0)
        if not _valid_emotion_score(score):
            raise ValueError("情感数值文件中存在无效整数：" + name)
        scores[name] = score
    return scores


_SCORE_TAG = re.compile(r"<emotion_score\s*>\s*([+＋−－-]?\d{1,3})\s*</emotion_score\s*>",
                        re.IGNORECASE)
_SCORE_ANY_TAG = re.compile(r"<emotion_score\s*>[\s\S]*?(?:</emotion_score\s*>|$)",
                            re.IGNORECASE)
_SCORE_OPEN = re.compile(r"<emotion_score\b", re.IGNORECASE)
_SCORE_CLOSE = re.compile(r"</emotion_score\b", re.IGNORECASE)


def _normalize_signs(value):
    return value.replace("−", "-").replace("－", "-").replace("＋", "+")


def _extract_emotion_details(answer):
    """Return (reply, score, reason). Never infer a score from ordinary dialogue."""
    matches = list(_SCORE_TAG.finditer(answer))
    opens, closes = len(_SCORE_OPEN.findall(answer)), len(_SCORE_CLOSE.findall(answer))
    score = None
    if opens > 1 or closes > 1:
        reason = "multiple_tags"
    elif not opens and not closes:
        reason = "missing_tag"
    elif len(matches) != 1 or opens != 1 or closes != 1:
        reason = "malformed_tag"
    else:
        value = int(_normalize_signs(matches[0].group(1)))
        if _valid_emotion_score(value):
            score, reason = value, "valid"
        else:
            reason = "out_of_range"
    reply = _SCORE_ANY_TAG.sub("", answer)
    # Do not expose malformed or truncated protocol markers, including attributes.
    reply = re.sub(r"<emotion_score\b[^>]*(?:>|$)[\s\S]*?(?:</emotion_score\b[^>]*(?:>|$)|$)", "", reply, flags=re.IGNORECASE)
    reply = re.sub(r"</?emotion_score\b[^>]*(?:>|$)", "", reply, flags=re.IGNORECASE).strip()
    if re.fullmatch(r"[+-]?\d+", _normalize_signs(reply)):
        reply, score, reason = "", None, "numeric_only_reply"
    elif not reply:
        score, reason = None, "empty_reply" if reason == "valid" else reason
    return reply, score, reason


def _extract_emotion_score(answer):
    """Compatibility interface for other callers."""
    reply, score, _ = _extract_emotion_details(answer)
    return reply, score


def _parse_score_only(text):
    """补取请求只接受一个明确整数或一个完整数字标记。"""
    value = _normalize_signs(text.strip())
    match = re.fullmatch(r"[+-]?\d{1,3}", value)
    if match:
        score = int(value)
        return score if _valid_emotion_score(score) else None
    match = _SCORE_TAG.fullmatch(value)
    if match:
        score = int(_normalize_signs(match.group(1)))
        return score if _valid_emotion_score(score) else None
    return None
