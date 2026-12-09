# -*- coding: utf-8 -*-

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
