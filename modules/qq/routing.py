# -*- coding: utf-8 -*-
from modules import prompts as p
import asyncio
import re
import unicodedata
from modules import runtime
from modules import memory as shared_memory
import time
from modules.logger import _log_text, logger
from modules.media import extract_image_urls
from modules.qq.text import clean_group_message
from modules.qq.faces import filter_qq_faces
from modules.commands import COMMAND_EXECUTOR, command_router
from modules.settings import CHOCOLA_APP_ID, VANILLA_APP_ID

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

        content = getattr(message, "content", "") or ""
        raw_mention_ids = re.findall(r"<@!?([^>]+)>", content)
        raw_mention_ids.extend(re.findall(
            r'<qqbot-at-user\b[^>]*\b(?:id|openid|member_openid)\s*=\s*["\']?([^"\'\s/>]+)',
            content, re.IGNORECASE,
        ))
        if any(
            (robot_id and mention_id == robot_id)
            or (known_openid and mention_id == known_openid)
            for mention_id in raw_mention_ids
        ):
            return True
        return False

    def _group_message_mentions_peer_bot(self, message):
        """识别被 @ 的另一只 Bot；不能把 @ 另一只 Bot 误当作 @ 普通群成员。"""
        peer_app_id = CHOCOLA_APP_ID if runtime.BOT_NAME == "香子兰" else VANILLA_APP_ID
        peer_app_id = str(peer_app_id or "").strip()
        if not peer_app_id:
            return False

        for mention in getattr(message, "mentions", None) or []:
            mention_id = getattr(mention, "id", None)
            member_openid = getattr(mention, "member_openid", None)
            if (str(mention_id or "") == peer_app_id
                    or str(member_openid or "") == peer_app_id):
                return True

        content = getattr(message, "content", "") or ""
        raw_mention_ids = re.findall(r"<@!?([^>]+)>", content)
        raw_mention_ids.extend(re.findall(
            r'<qqbot-at-user\b[^>]*\b(?:id|openid|member_openid)\s*=\s*["\']?([^"\'\s/>]+)',
            content, re.IGNORECASE,
        ))
        return peer_app_id in raw_mention_ids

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

    @staticmethod
    def _allows_optional_participation(user_text, *, public_mode, explicit_wake):
        # Only exactly one distinct full role name in cleaned ordinary public text.
        # Explicit calls and @ stay on their original mandatory route.
        return (public_mode and not explicit_wake and
                sum(name in user_text for name in ("香子兰", "巧克力")) == 1)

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

    @staticmethod
    def _has_meaningful_interrupt_text(content):
        """仅判断是否含有真正的文字/数字；Emoji、符号、标点和 QQ @ 标签不算正文。"""
        text = content or ""
        # 两种 QQ 群 @ 表示形式都只用于路由，不作为可中断队列的正文。
        text = re.sub(r"<@!?[^>]+>", "", text)
        text = re.sub(r"</?qqbot-at-user\b[^>]*>", "", text, flags=re.IGNORECASE)
        # Keycap Emoji（例如 1️⃣、#️⃣）含有数字/井号底字符，需先整体移除。
        text = re.sub(r"[#*0-9]\ufe0f?\u20e3", "", text)
        # Emoji 的符号、变体选择符、ZWJ、肤色修饰符等不会落入 L/N 类别。
        # 只要剩余内容中存在 Unicode 字母或数字，就视为有效文字。
        return any(unicodedata.category(char)[0] in ("L", "N") for char in text)

    def _group_message_interrupt_state(self, message, is_bot_target=False):
        """返回 (有正文文字, 是否定向其他成员)；不改变实际送入模型的原始正文。"""
        filtered_text, _ = filter_qq_faces(message)
        has_text = self._has_meaningful_interrupt_text(filtered_text)
        has_mention = self._group_message_has_any_mention(message)
        mentions_a_bot = (
            is_bot_target
            or self._group_message_mentions_this_bot(message)
            or self._group_message_mentions_peer_bot(message)
        )
        directed_to_other = has_mention and not mentions_a_bot
        return has_text, directed_to_other

    async def _record_human_activity(self, message, interrupt_banter=True, is_bot_target=False):
        """只有有效文字且并非发给其他群成员的消息，才能淘汰当前回复/自主聊天队列。"""
        if self._group_author_is_bot(message):
            return

        has_text, directed_to_other = self._group_message_interrupt_state(
            message, is_bot_target=is_bot_target
        )

        # Deduplicate before changing the local latest ID: a delayed duplicate must never rewind it.
        if not self._claim_human_activity(message):
            return
        received_at = time.time()
        message_id = str(getattr(message, "id", "") or "").strip()
        should_interrupt = has_text and not directed_to_other

        # 只有真正发给机器人的有效文字才能成为“最新消息”，淘汰正在生成或等待发送的旧回复。
        if should_interrupt and message_id:
            previous_id = self._latest_human_group_message_id
            self._latest_human_group_message_id = message_id
            if previous_id and previous_id != message_id:
                logger.debug(
                    "本 Bot 收到新的有效文字消息，旧排队请求将失效 | bot=%s | previous_id=%s | latest_id=%s",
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

        # 纯媒体、Emoji、QQ 表情/贴纸或只有 @ 标记的消息不触碰回复队列。
        if not has_text:
            logger.debug(
                "收到无有效文字的群消息，不中断自主聊天或双 Bot 回复队列 | bot=%s | message_id=%s",
                runtime.BOT_NAME, message_id or "unknown",
            )
            return

        # @ 其他成员的消息属于群成员之间的交流，必须完全排除在“主人重新出现”检测之外。
        # 不能只传 interrupt_banter=False：record_human_group_message 仍会更新
        # last_human_message_at，而 /r 状态机也会据此判定主人返回并取消后续轮次。
        if directed_to_other:
            logger.info(
                "收到定向其他群成员的 @ 消息，完全忽略队列中断及主人返回检测 | bot=%s | message_id=%s",
                runtime.BOT_NAME, message_id or "unknown",
            )
            return

        if message_id and not self._is_latest_local_group_message(message_id):
            # A newer interrupting text event may have arrived while saving the group target.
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
            life_prompt = p.WAKE_UP_PROMPT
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
            participation=self._allows_optional_participation(
                user_text, public_mode=public_mode, explicit_wake=explicit_wake),
        )

