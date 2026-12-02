# -*- coding: utf-8 -*-
from botpy.message import C2CMessage
from botpy.message import GroupMessage
from modules import runtime
import time
from modules.logger import _log_text, logger

class SenderMixin:
    async def _reply_c2c(
        self,
        message: C2CMessage,
        text: str,
        sequence: int,
        log_content: bool = True,
    ):
        """调用 QQ 官方 C2C API；记录发送结果和失败原因。"""
        context = f"c2c message_id={message.id} seq={sequence}"
        if log_content:
            logger.info("QQ 私聊待发送文本 | context=%s | chars=%s | text=%s", context, len(text), _log_text(text))
        else:
            logger.info("QQ 私聊发送开始 | context=%s | chars=%s", context, len(text))
        started_at = time.perf_counter()
        try:
            result = await message._api.post_c2c_message(
                openid=message.author.user_openid,
                msg_type=0,
                content=text,
                msg_id=message.id,
                msg_seq=sequence,
            )
        except Exception as exc:
            logger.error(
                "QQ 私聊 API 发送失败 | context=%s | elapsed=%.2fs | error_type=%s | error=%s",
                context, time.perf_counter() - started_at, type(exc).__name__, exc,
            )
            raise
        result_keys = list(result.keys()) if isinstance(result, dict) else type(result).__name__
        logger.info("QQ 私聊 API 发送成功 | context=%s | elapsed=%.2fs | result=%s", context, time.perf_counter() - started_at, result_keys)

    async def _send_autonomous_group_message(self, text, context="autonomous"):
        """使用已鉴权 Bot API 和持久化的本 Bot 群 OpenID 主动发言。"""
        if self._last_group_api is None or not self._last_group_openid:
            raise RuntimeError("缺少主动发送所需的 Bot API 或群 OpenID；请检查启动日志及 .env 配置")
        started_at = time.perf_counter()
        result = await self._last_group_api.post_group_message(
            group_openid=self._last_group_openid,
            msg_type=0,
            content=text,
        )
        result_keys = list(result.keys()) if isinstance(result, dict) else type(result).__name__
        logger.info("后台主动群消息发送成功 | bot=%s | context=%s | elapsed=%.2fs | result=%s",
                    runtime.BOT_NAME, context, time.perf_counter() - started_at, result_keys)
        return result

    async def _reply_group(
        self,
        message: GroupMessage,
        text: str,
        sequence: int,
        log_content: bool = True,
        proactive: bool = False,
    ):
        """群聊发送：@ 消息走 msg_id 被动回复；无 @ 消息走主动发送接口。"""
        mode = "主动发送" if proactive else "被动回复"
        context = f"group message_id={message.id} seq={sequence} mode={mode}"
        if log_content:
            logger.info("QQ 群聊待发送文本 | context=%s | chars=%s | text=%s", context, len(text), _log_text(text))
        else:
            logger.info("QQ 群聊发送开始 | context=%s | chars=%s", context, len(text))
        started_at = time.perf_counter()
        try:
            if proactive:
                # 已通过 test_group_active.py 验证的主动消息调用方式：不传 msg_id/event_id。
                result = await message._api.post_group_message(
                    group_openid=message.group_openid,
                    msg_type=0,
                    content=text,
                )
            else:
                result = await message._api.post_group_message(
                    group_openid=message.group_openid,
                    msg_type=0,
                    content=text,
                    msg_id=message.id,
                    msg_seq=sequence,
                )
        except Exception as exc:
            logger.error(
                "QQ 群聊 API %s失败 | context=%s | elapsed=%.2fs | error_type=%s | error=%s",
                mode, context, time.perf_counter() - started_at, type(exc).__name__, exc,
            )
            raise
        result_keys = list(result.keys()) if isinstance(result, dict) else type(result).__name__
        logger.info("QQ 群聊 API %s成功 | context=%s | elapsed=%.2fs | result=%s",
                    mode, context, time.perf_counter() - started_at, result_keys)

