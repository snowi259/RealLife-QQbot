# -*- coding: utf-8 -*-
"""只过滤具有明确表情类型标记的内容，不猜测普通方括号标题。"""
import re

# 官方 QQ 机器人事件中公开报告的 faceType/faceId/ext 标记。
# CQ face 是兼容格式；不匹配普通图片、Unicode emoji 或任意方括号。
_FACE_MARKER = re.compile(
    r'<faceType\s*=\s*"?\d+"?\s*,\s*faceId\s*=\s*(?:"[^"<>\r\n]*"|\d+)'
    r'(?:\s*,\s*ext\s*=\s*"[^"<>\r\n]*")?\s*>'
    r'|\[CQ:face,id=\d+(?:,[^\]\r\n]*)?\]', re.IGNORECASE
)
_FACE_TYPES = frozenset(("face", "sticker", "custom_face", "qq_face", "market_face", "mface"))


def _field(item, key):
    return item.get(key) if isinstance(item, dict) else getattr(item, key, None)


def is_face_attachment(item):
    """仅明确标识为 QQ 表情/贴纸的附件；普通 GIF 和 image/* 不算。"""
    if _field(item, "_qqbot_is_face") is True:
        return True
    for key in ("type", "file_type"):
        value = _field(item, key)
        if isinstance(value, str) and value.strip().lower() in _FACE_TYPES:
            return True
    for key in ("emoji_id", "emoji_package_id", "faceId", "face_id", "faceType", "face_type"):
        value = _field(item, key)
        if value is not None and value is not False and value != "":
            return True
    return False


def face_attachment_title(item):
    """只有已确认类型的附件才允许用其明确标题匹配正文占位。"""
    if not is_face_attachment(item):
        return None
    for key in ("_qqbot_face_title", "summary", "title"):
        value = _field(item, key)
        if isinstance(value, str):
            value = value.strip()
            if re.fullmatch(r"\[[^\[\]\r\n]{1,200}\]", value):
                return value
    return None


def filter_qq_faces(message):
    """返回过滤后的正文及是否确认存在表情，供空消息判断使用。"""
    text = getattr(message, "content", "") or ""
    text, count = _FACE_MARKER.subn("", text)
    had_face = bool(count)
    for item in getattr(message, "attachments", None) or []:
        if is_face_attachment(item):
            had_face = True
            title = face_attachment_title(item)
            if title:
                text = text.replace(title, "", 1)
    return text, had_face
