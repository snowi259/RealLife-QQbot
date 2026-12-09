# -*- coding: utf-8 -*-
from botpy.message import C2CMessage
from botpy.message import GroupMessage
from collections import OrderedDict
import asyncio
import botpy
from modules import runtime
from modules import memory as shared_memory
import time
from modules.life.scheduler import LifeSchedulerMixin
from modules.logger import _log_text, logger
from modules.media import extract_image_urls
from modules.qq.faces import filter_qq_faces
from modules.qq.chat import ChatMixin
from modules.qq.coordination import reply_slot, finish_inflight
from modules.qq.routing import RoutingMixin
from modules.commands import COMMAND_EXECUTOR
from modules.qq.sender import SenderMixin
from modules.random_chat.dialogue import BanterDialogueMixin
from modules.settings import CHOCOLA_GROUP_OPENID, CONTEXT_MEMORY_FILE, LIFE_BEDTIME_HOUR, LIFE_OWNER_AWAY_SECONDS, MODEL, VANILLA_GROUP_OPENID

class MyClient(RoutingMixin, LifeSchedulerMixin, BanterDialogueMixin, ChatMixin, SenderMixin, botpy.Client):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # 每个 Bot 进程各自去重；不能跨 Bot 共用这份缓存，否则会误删另一只猫娘的回复。
        self._seen_group_events = OrderedDict()
        self._seen_human_activity = OrderedDict()
        self._group_bot_openids = {}
        # 每个 QQ 应用收到的 message.id 可能不同；最新消息校验必须按进程独立维护。
        self._latest_human_group_message_id = ""
        self._last_group_api = None
        self._last_group_openid = None
        self._life_scheduler_task = None

    async def on_ready(self):
        logger.info("QQ 机器人登录成功 | bot_name=%s", runtime.BOT_NAME)
        logger.info("全局共享群聊记忆文件=%s | json_format=messages", CONTEXT_MEMORY_FILE)
        logger.info("使用 DeepSeek 模型：%s", MODEL)
        logger.info("情感数轴系统已启用 | bot=%s | file=%s | only_deepseek=True", runtime.BOT_NAME, CONTEXT_MEMORY_FILE)
        # botpy.Client 自身持有已鉴权 API；重启后无需等待消息对象注入 message._api。
        self._last_group_api = getattr(self, "api", None)
        configured_group_openid = (
            VANILLA_GROUP_OPENID if runtime.BOT_NAME == "香子兰" else CHOCOLA_GROUP_OPENID
        )
        if configured_group_openid:
            await asyncio.to_thread(
                shared_memory.context_memory.set_group_openid, runtime.BOT_NAME, configured_group_openid
            )
        self._last_group_openid = await asyncio.to_thread(
            shared_memory.context_memory.get_group_openid, runtime.BOT_NAME
        )
        if self._last_group_api is None:
            logger.warning("botpy API 尚未就绪，暂不能执行后台主动群发 | bot=%s", runtime.BOT_NAME)
        if not self._last_group_openid:
            logger.warning(
                "尚未保存本 Bot 的目标群 OpenID；首次升级请在 .env 配置对应 GROUP_OPENID，"
                "或等待一条群消息自动初始化 | bot=%s", runtime.BOT_NAME
            )
        else:
            logger.info("已恢复主动群发目标 | bot=%s | source=%s",
                        runtime.BOT_NAME, "env" if configured_group_openid else "shared_memory")
        # Reconnect cannot clear the active turn while either Bot is sending its chunks.
        async with reply_slot(self, group=True, context="on_ready"):
            await finish_inflight(asyncio.to_thread(shared_memory.context_memory.register_life_session, runtime.BOT_NAME, time.time()))
        initial_sleep_event = await asyncio.to_thread(shared_memory.context_memory.tick_bot_sleep, runtime.BOT_NAME, time.time())
        if initial_sleep_event:
            logger.info("登录后立即应用作息状态 | bot=%s | event=%s", runtime.BOT_NAME, initial_sleep_event)
        if self._life_scheduler_task is None or self._life_scheduler_task.done():
            self._life_scheduler_task = asyncio.create_task(self._life_scheduler_loop())
        logger.info("双猫生活状态已启用 | bedtime=%02d:00 | owner_away=%smin | random_naps=True | banter_v2.1=True | latest_message_priority=True | nap_wake_for_banter=True",
                    LIFE_BEDTIME_HOUR, LIFE_OWNER_AWAY_SECONDS // 60)
        logger.info("已开始监听 QQ 群聊 @ 消息、群全量消息和 QQ 私聊消息")

    async def on_group_message_create(self, message: GroupMessage):
        """全量群消息：无 @ 两只都可回复；单 @ 或直接叫名字只处理目标 Bot。"""
        if self._group_author_is_bot(message):
            logger.info("忽略 GROUP_MESSAGE_CREATE 中的机器人发言 | bot=%s | message_id=%s",
                        runtime.BOT_NAME, getattr(message, "id", None))
            return
        user_timestamp = time.time()
        # 即使本条消息 @ 的是另一只 Bot，本进程也要知道真人刚刚发言，刷新主人在场计时。
        command_text = self._registered_group_command(message)
        await self._record_human_activity(
            message, interrupt_banter=not command_text or runtime.BOT_NAME == COMMAND_EXECUTOR
        )
        if command_text:
            if runtime.BOT_NAME == COMMAND_EXECUTOR:
                await self._handle_registered_group_command(
                    message, command_text, explicit_wake=self._group_message_mentions_this_bot(message)
                )
            return

        raw_text = message.content or ""
        has_mention = self._group_message_has_any_mention(message)
        if has_mention:
            if not self._group_message_mentions_this_bot(message):
                logger.info("全量群消息含 @，但目标不是当前 Bot，跳过回复 | bot=%s | message_id=%s",
                            runtime.BOT_NAME, getattr(message, "id", None))
                return
            await self._handle_group_message_event(
                message, "GROUP_MESSAGE_CREATE", False, explicit_wake=True, user_timestamp=user_timestamp
            )
            return

        name_targets = self._name_call_targets(raw_text)
        if name_targets:
            if runtime.BOT_NAME not in name_targets:
                logger.info("消息直接呼唤了另一只猫娘，当前 Bot 不回复 | bot=%s | targets=%s",
                            runtime.BOT_NAME, ",".join(sorted(name_targets)))
                return
            # 文字直接叫名字不属于 QQ @，使用已验证成功的主动发送方式。
            await self._handle_group_message_event(
                message, "GROUP_MESSAGE_CREATE_NAME_CALL", True,
                explicit_wake=True, public_mode=True, user_timestamp=user_timestamp,
            )
            return

        # 无 @、无点名：公屏模式只读取文字，附件中的图片/表情/贴纸直接忽略。
        await self._handle_group_message_event(
            message, "GROUP_MESSAGE_CREATE", True, public_mode=True, user_timestamp=user_timestamp
        )

    async def on_group_at_message_create(self, message: GroupMessage):
        """专用 @ 事件只会投递给目标 Bot；@ 本身就是明确唤醒。"""
        if self._group_author_is_bot(message):
            return
        user_timestamp = time.time()
        command_text = self._registered_group_command(message)
        await self._record_human_activity(
            message,
            interrupt_banter=not command_text or runtime.BOT_NAME == COMMAND_EXECUTOR,
            is_bot_target=True,
        )
        if command_text:
            await self._handle_registered_group_command(message, command_text, explicit_wake=True)
            return
        await self._handle_group_message_event(
            message, "GROUP_AT_MESSAGE_CREATE", False, explicit_wake=True, user_timestamp=user_timestamp
        )

    async def on_c2c_message_create(self, message: C2CMessage):
        """腾讯 botpy 官方 C2C 私聊事件；私聊使用当前消息及本角色分数，不读取聊天历史。"""
        context = "c2c message_id={}".format(message.id)
        filtered_text, had_face = filter_qq_faces(message)
        user_text = filtered_text.strip()
        image_urls = extract_image_urls(message)
        if had_face and not user_text and not image_urls:
            logger.info("仅含已识别的 QQ 表情，忽略 | context=%s", context)
            return
        logger.info("私聊图片附件检测 | context=%s | count=%s", context, len(image_urls))
        logger.info(
            "收到 QQ 私聊消息 | context=%s | user_text=%s",
            context, _log_text(user_text),
        )

        async def send_reply(text, sequence, log_content=True):
            await self._reply_c2c(message, text, sequence, log_content)

        await self._process_chat_message(
            None, context, user_text, "私聊", send_reply,
            remember_group=False, image_urls=image_urls, message=message,
        )

