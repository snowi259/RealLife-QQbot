# -*- coding: utf-8 -*-
import re

def _valid_emotion_score(value):
    """只检查传输协议的整数范围，不做情绪判断、加减分或限幅。"""
    return type(value) is int and -100 <= value <= 100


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


_SCORE_TAG = re.compile(r"<emotion_score\s*>\s*([+＋−-]?\d{1,3})\s*</emotion_score\s*>",
                        re.IGNORECASE)
_SCORE_ANY_TAG = re.compile(r"<emotion_score\s*>[\s\S]*?(?:</emotion_score\s*>|$)",
                            re.IGNORECASE)


def _extract_emotion_score(answer):
    """仅从模型专用标记读取整数；正常的角色台词永远不是情感输入。"""
    matches = list(_SCORE_TAG.finditer(answer))
    score = None
    if len(matches) == 1 and len(_SCORE_ANY_TAG.findall(answer)) == 1:
        value = int(matches[0].group(1).replace("−", "-").replace("＋", "+"))
        if _valid_emotion_score(value):
            score = value
    # 即使标记内容格式不合格也不发给 QQ；不把其他聊天数字误当情感数值。
    reply = _SCORE_ANY_TAG.sub("", answer)
    reply = re.sub(r"</?emotion_score\s*>", "", reply, flags=re.IGNORECASE).strip()
    return reply, score


def _parse_score_only(text):
    """补取请求只接受一个明确整数或一个完整数字标记。"""
    value = text.strip().replace("−", "-").replace("＋", "+")
    match = re.fullmatch(r"[+-]?\d{1,3}", value)
    if match:
        score = int(value)
        return score if _valid_emotion_score(score) else None
    match = _SCORE_TAG.fullmatch(value)
    if match:
        score = int(match.group(1).replace("−", "-").replace("＋", "+"))
        return score if _valid_emotion_score(score) else None
    return None

