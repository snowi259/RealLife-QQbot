# -*- coding: utf-8 -*-
from botpy.connection import ConnectionState
from botpy.message import GroupMessage, C2CMessage
from modules.qq.faces import is_face_attachment, face_attachment_title
from modules.logger import logger

# ============================================================
# botpy 全量群消息兼容层
# 某些 qq-botpy 版本缺少 GROUP_MESSAGE_CREATE 解析器；
# 这里仅在缺失时补齐，不修改 site-packages。
# 同时保留 author.bot / mentions[].is_you 等原始字段，
# 用于过滤机器人自己的消息并识别被 @ 的目标机器人。
# ============================================================
_GROUP_MESSAGE_PARSER_PATCHED = False
_GROUP_MESSAGE_USER_METADATA_PATCHED = False


def _install_group_message_compat():
    global _GROUP_MESSAGE_PARSER_PATCHED, _GROUP_MESSAGE_USER_METADATA_PATCHED

    if not hasattr(ConnectionState, "parse_group_message_create"):
        def _parse_group_message_create(self, payload):
            data = payload.get("d", {}) if isinstance(payload, dict) else {}
            event_id = payload.get("id") if isinstance(payload, dict) else None
            message = GroupMessage(self.api, event_id, data or {})
            self._dispatch("group_message_create", message)

        ConnectionState.parse_group_message_create = _parse_group_message_create
        _GROUP_MESSAGE_PARSER_PATCHED = True

    # 官方部分 botpy 版本的 GroupMessage._User 只保留 member_openid，
    # 会丢弃 author.bot 和 mentions[].is_you。扩展对象字段，不改原有字段。
    try:
        user_class = GroupMessage._User
        original_init = user_class.__init__
        if not getattr(original_init, "_qqbot_keep_group_metadata", False):
            def _group_user_init(self, data):
                original_init(self, data)
                if isinstance(data, dict):
                    self.bot = data.get("bot")
                    self.is_you = data.get("is_you")
                    self.id = data.get("id")

            _group_user_init._qqbot_keep_group_metadata = True
            user_class.__init__ = _group_user_init
            _GROUP_MESSAGE_USER_METADATA_PATCHED = True
    except Exception:
        logger.exception("安装 GroupMessage 用户元数据兼容补丁失败")

    logger.info(
        "群全量消息兼容层已初始化 | parser_added=%s | metadata_extended=%s",
        _GROUP_MESSAGE_PARSER_PATCHED, _GROUP_MESSAGE_USER_METADATA_PATCHED,
    )


def _install_face_attachment_compat():
    # 官方 SDK 附件类会丢弃未列入字段的类型元数据。只保留派生的分类与标题。
    # 群聊和私聊常共享 BaseMessage._Attachments；标记避免重复包装。
    for message_class in (GroupMessage, C2CMessage):
        try:
            attachment_class = message_class._Attachments
            original = attachment_class.__init__
            if getattr(original, "_qqbot_face_metadata", False):
                continue

            def make_init(original_init):
                def init(self, data):
                    original_init(self, data)
                    if isinstance(data, dict) and is_face_attachment(data):
                        self._qqbot_is_face = True
                        self._qqbot_face_title = face_attachment_title(data)
                init._qqbot_face_metadata = True
                return init

            attachment_class.__init__ = make_init(original)
        except Exception:
            logger.exception("安装 QQ 表情附件元数据兼容补丁失败")


_install_group_message_compat()
_install_face_attachment_compat()

