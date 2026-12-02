# -*- coding: utf-8 -*-
import re
from typing import List
from modules.settings import QQ_MAX_MESSAGE_LENGTH

def clean_group_message(content: str) -> str:
    """删除 QQ 事件文本中的 @ 提及标记。"""
    text = content or ""
    text = re.sub(r"<@!?[^>]+>", "", text)
    return text.strip()


def split_text(text: str, max_length: int = QQ_MAX_MESSAGE_LENGTH) -> List[str]:
    """将长回复分段；优先按换行或空格断开，避免硬切词语。"""
    result = []
    remaining = text.strip()

    while remaining:
        if len(remaining) <= max_length:
            result.append(remaining)
            break

        cut = remaining.rfind("\n", 0, max_length)
        if cut < max_length // 2:
            cut = remaining.rfind(" ", 0, max_length)
        if cut < max_length // 2:
            cut = max_length

        part = remaining[:cut].strip()
        if part:
            result.append(part)
        remaining = remaining[cut:].strip()

    return result or ["模型没有生成可发送的文本。"]
