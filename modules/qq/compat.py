# -*- coding: utf-8 -*-
from botpy.connection import ConnectionState
from botpy.message import GroupMessage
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


_install_group_message_compat()

