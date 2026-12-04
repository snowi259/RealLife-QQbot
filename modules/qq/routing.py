# -*- coding: utf-8 -*-
import asyncio
import re
from modules import runtime
from modules.prompts import WAKE_UP_PROMPT
from modules import memory as shared_memory
import time
from modules.logger import _log_text, logger
from modules.media import extract_image_urls
from modules.qq.text import clean_group_message
from modules.qq.faces import filter_qq_faces
from modules.commands import COMMAND_EXECUTOR, command_router

class RoutingMixin:
    @staticmethod
    def _group_author_is_bot(message):
        author = getattr(message, "author", None)
        value = getattr(author, "bot", False)
        return value is True or str(value).strip().lower() in ("1", "true", "yes")

    @staticmethod
    def _group_message_has_any_mention(message):
        mentions = getattr(message, "mentions", None) or []
        if mentions:
            return True
        content = getattr(message, "content", "") or ""
        return bool(re.search(r"<@!?[^>]+>|<qqbot-at-user\b", content, re.IGNORECASE))

    def _remember_self_group_openid(self, message):
        group_id = str(getattr(message, "group_openid", "") or "")
        if not group_id:
            return
        for mention in getattr(message, "mentions", None) or []:
            if getattr(mention, "is_you", False) is True:
                value = getattr(mention, "member_openid", None) or getattr(mention, "id", None)
                if value:
                    self._group_bot_openids[group_id] = str(value)
                    return

    def _group_message_mentions_this_bot(self, message):
        group_id = str(getattr(message, "group_openid", "") or "")
        known_openid = self._group_bot_openids.get(group_id)
        robot_id = getattr(getattr(self, "robot", None), "id", None)
        robot_id = str(robot_id) if robot_id is not None else None
        mentions = getattr(message, "mentions", None) or []
        for mention in mentions:
            if getattr(mention, "is_you", False) is True:
                self._remember_self_group_openid(message)
                return True
            mention_id = getattr(mention, "id", None)
            member_openid = getattr(mention, "member_openid", None)
            if robot_id and mention_id is not None and str(mention_id) == robot_id:
                return True
            if known_openid and (str(mention_id or "") == known_openid
                                 or str(member_openid or "") == known_openid):
                return True

        if known_openid:
            content = getattr(message, "content", "") or ""
            if known_openid in re.findall(r"<@!?([^>]+)>", content):
                return True
        return False

    @staticmethod
    def _message_explicitly_calls_bot_by_name(content, bot_name):
        """只把开头的直接呼唤视为点名，避免普通提及角色名字就唤醒。"""
        text = clean_group_message(content or "").strip()
        if not text:
            return False
        name = re.escape(bot_name)
        # 允许“香子兰，你在吗”“喂巧克力”“巧克力醒醒”等直接称呼。
        pattern = r"^\s*(?:(?:喂|嘿|欸|哎)[，,、\s]*)?@?" + name + r"(?:喵)?(?=$|[\s，,、:：!！?？~～]|你|在|醒|起|来|听|看|帮|说|答|摸|抱|亲|别|出)"
        match = re.match(pattern, text, re.IGNORECASE)
        if not match:
            return False
        rest = text[match.end():].lstrip(" \\t，,、:：!！?？~～")
        if not rest:
            return True
        call_starters = (
            "你", "在吗", "醒", "起床", "过来", "来一下", "听", "看", "帮", "说", "回答",
            "答", "摸", "抱", "亲", "别睡", "出来", "等等", "我叫你", "早", "晚安", "看看",
        )
        return rest.startswith(call_starters)

    def _name_call_targets(self, content):
        return {
            name for name in ("香子兰", "巧克力")
            if self._message_explicitly_calls_bot_by_name(content, name)
        }

    def _claim_human_activity(self, message):
        group_id = str(getattr(message, "group_openid", "") or "")
        message_id = str(getattr(message, "id", "") or "")
        if not message_id:
            return True
        key = (group_id, message_id)
        now = time.monotonic()
        while self._seen_human_activity:
            oldest_key, oldest_time = next(iter(self._seen_human_activity.items()))
            if now - oldest_time <= 600 and len(self._seen_human_activity) < 1024:
                break
            self._seen_human_activity.popitem(last=False)
        if key in self._seen_human_activity:
            return False
        self._seen_human_activity[key] = now
        while len(self._seen_human_activity) > 1024:
            self._seen_human_activity.popitem(last=False)
        return True

    def _is_latest_local_group_message(self, message_id):
        """仅比较本 Bot 进程收到的消息 ID，避免两个 QQ 应用的 ID 相互覆盖。"""
        message_id = str(message_id or "").strip()
        if not message_id:
            return True
        return message_id == self._latest_human_group_message_id

    async def _record_human_activity(self, message, interrupt_banter=True):
        """真人群消息刷新主人在场时间，并持久化本 Bot 的主动发送目标。"""
        if self._group_author_is_bot(message):
            return
        # Deduplicate before changing the local latest ID: a delayed duplicate must never rewind it.
        if not self._claim_human_activity(message):
            return
        received_at = time.time()
        message_id = str(getattr(message, "id", "") or "").strip()
        if message_id:
            previous_id = self._latest_human_group_message_id
            self._latest_human_group_message_id = message_id
            if previous_id and previous_id != message_id:
                logger.debug(
                    "本 Bot 收到更新的主人消息，旧排队请求将失效 | bot=%s | previous_id=%s | latest_id=%s",
                    runtime.BOT_NAME, previous_id, message_id,
                )
        self._last_group_api = getattr(message, "_api", None) or self._last_group_api or getattr(self, "api", None)
        group_openid = str(getattr(message, "group_openid", "") or "").strip()
        if group_openid:
            self._last_group_openid = group_openid
            try:
                await asyncio.to_thread(
                    shared_memory.context_memory.set_group_openid, runtime.BOT_NAME, group_openid
                )
            except Exception:
                logger.exception("持久化群发送目标失败 | bot=%s", runtime.BOT_NAME)
        # A newer local event may have arrived while saving the group target.
        if message_id and not self._is_latest_local_group_message(message_id):
            return
        try:
            await asyncio.to_thread(
                shared_memory.context_memory.record_human_group_message,
                runtime.BOT_NAME, received_at, getattr(message, "id", None), interrupt_banter,
            )
        except Exception:
            logger.exception("更新主人在场时间失败 | bot=%s | message_id=%s", runtime.BOT_NAME, getattr(message, "id", None))

    def _claim_group_event(self, message):
        group_id = str(getattr(message, "group_openid", "") or "")
        message_id = str(getattr(message, "id", "") or "")
        if not message_id:
            logger.warning("群消息缺少 message_id，无法执行事件去重 | bot=%s", runtime.BOT_NAME)
            return True
        key = (group_id, message_id)
        now = time.monotonic()
        # 只保留最近 10 分钟、最多 1024 条，避免缓存无限增长。
        while self._seen_group_events:
            oldest_key, oldest_time = next(iter(self._seen_group_events.items()))
            if now - oldest_time <= 600 and len(self._seen_group_events) < 1024:
                break
            self._seen_group_events.popitem(last=False)
        if key in self._seen_group_events:
            self._seen_group_events.move_to_end(key)
            return False
        self._seen_group_events[key] = now
        while len(self._seen_group_events) > 1024:
            self._seen_group_events.popitem(last=False)
        return True

    @staticmethod
    def _registered_group_command(message):
        # 只对可能是指令的文本检查，普通聊天保持原路由。
        raw = getattr(message, "content", "") or ""
        if "/" not in raw:
            return None
        filtered_text, _ = filter_qq_faces(message)
        text = clean_group_message(filtered_text)
        return text if command_router.is_registered(text) else None

    async def _handle_registered_group_command(self, message, command_text, explicit_wake=False):
        if runtime.BOT_NAME != COMMAND_EXECUTOR:
            return
        self._remember_self_group_openid(message)
        if not self._claim_group_event(message):
            return
        if explicit_wake:
            await asyncio.to_thread(shared_memory.context_memory.wake_bot, runtime.BOT_NAME, time.time())
        context = "group message_id={}".format(message.id)
        async def send_reply(text, sequence, log_content=True):
            await self._reply_group(message, text, sequence, log_content, proactive=not explicit_wake)
        # 控制指令不受普通聊天睡眠拦截，/r 仍由原状态机检查夜间保护。
        await self._process_chat_message(
            "global", context, command_text, "群聊", send_reply,
            remember_group=True, message=message,
        )

    async def _handle_group_message_event(self, message, event_source, proactive, explicit_wake=False, public_mode=False, user_timestamp=None):
        if self._group_author_is_bot(message):
            logger.info("忽略机器人账号发出的群消息，防止两个 Bot 相互触发 | bot=%s | source=%s | message_id=%s",
                        runtime.BOT_NAME, event_source, getattr(message, "id", None))
            return
        self._remember_self_group_openid(message)
        if not self._claim_group_event(message):
            logger.info("重复群消息事件已忽略 | bot=%s | source=%s | message_id=%s",
                        runtime.BOT_NAME, event_source, getattr(message, "id", None))
            return

        context = "group message_id={}".format(message.id)
        session_key = "global"
        raw_text = message.content or ""
        if explicit_wake:
            woke = await asyncio.to_thread(shared_memory.context_memory.wake_bot, runtime.BOT_NAME, time.time())
            if woke:
                logger.info("收到明确呼唤，已唤醒并处理本条消息 | bot=%s | context=%s", runtime.BOT_NAME, context)
        status = await asyncio.to_thread(shared_memory.context_memory.get_bot_life_status, runtime.BOT_NAME)
        if status == "sleeping":
            logger.info("当前猫娘处于睡眠状态，忽略未呼唤消息 | bot=%s | context=%s", runtime.BOT_NAME, context)
            return
        life_prompt = ""
        just_woke = await asyncio.to_thread(shared_memory.context_memory.consume_just_woke, runtime.BOT_NAME)
        if just_woke:
            life_prompt = WAKE_UP_PROMPT
        filtered_text, had_face = filter_qq_faces(message)
        user_text = clean_group_message(filtered_text)
        if public_mode:
            # 仅普通公屏消息忽略图片/表情/贴纸附件：不枚举附件、不下载、不传给模型。
            # 保留 Unicode Emoji 和普通方括号文本；明确 QQ 表情标记已过滤。
            image_urls = []
            mode = "公屏文字消息"
            logger.info("收到%s | bot=%s | source=%s | context=%s | text=%s | attachments=ignored",
                        mode, runtime.BOT_NAME, event_source, context, _log_text(user_text))
            if not user_text:
                logger.info("公屏消息没有文字内容，忽略图片/表情/贴纸附件 | bot=%s | context=%s",
                            runtime.BOT_NAME, context)
                return
        else:
            # @消息及未启用公屏模式的群聊路径保持原有附件读取行为不变。
            image_urls = extract_image_urls(message)
            mode = "主动群消息" if proactive else "@机器人消息"
            logger.info("收到%s | bot=%s | source=%s | context=%s | raw_text=%s | image_count=%s",
                        mode, runtime.BOT_NAME, event_source, context, _log_text(raw_text), len(image_urls))

        if had_face and not user_text and not image_urls:
            logger.info("仅含已识别的 QQ 表情，忽略 | bot=%s | context=%s", runtime.BOT_NAME, context)
            return

        async def send_reply(text, sequence, log_content=True):
            await self._reply_group(message, text, sequence, log_content, proactive=proactive)

        await self._process_chat_message(
            session_key, context, user_text, "群聊", send_reply,
            remember_group=True, image_urls=image_urls, message=message,
            life_prompt=life_prompt, user_timestamp=user_timestamp,
        )

