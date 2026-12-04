# -*- coding: utf-8 -*-
from collections import OrderedDict
import asyncio
from modules.random_chat import build_time_context
from modules.random_chat import load_random_chat_config
from modules.random_chat import load_topic_pool
import re
from modules import runtime
from modules import memory as shared_memory
import time
from modules.logger import logger
from modules.qq.text import split_text
from modules.settings import LIFE_TIMEZONE, RANDOM_CHAT_CONFIG_FILE, RANDOM_TOPIC_POOL_FILE

def _stats_reply():
    try:
        scores = shared_memory.context_memory.read_scores()
        return "\n".join(
            "{}情感数值：{}".format(name, "{:+d}".format(scores[name]) if scores[name] else "0")
            for name in ("香子兰", "巧克力")
        )
    except (OSError, ValueError, TimeoutError):
        logger.exception("情感数值读取失败 | bot=%s", runtime.BOT_NAME)
        return "情感数值读取失败，请检查 group_context_memory.json。"


# ============================================================
# 8A. 文本指令系统（不依赖 QQ 平台命令注册）
# ============================================================
class CommandContext:
    """指令运行上下文；未来新增指令可使用原始 QQ 消息及当前 Bot 身份。"""

    def __init__(self, bot_name, chat_kind, request_context, session_key, message):
        self.bot_name = bot_name
        self.chat_kind = chat_kind
        self.request_context = request_context
        self.session_key = session_key
        self.message = message


class CommandRouter:
    """负责注册、精确匹配及执行指令，不接管普通聊天流程。"""

    def __init__(self):
        self._commands = OrderedDict()

    def register(self, name, description=""):
        """装饰器：新增指令只需注册一个异步处理函数。"""
        name = name.strip().lower()
        if not re.fullmatch(r"/[^/\s]+", name):
            raise ValueError("指令名必须以 / 开头且不能包含空格")
        if name in self._commands:
            raise ValueError("指令已注册：{}".format(name))

        def decorator(handler):
            if name in self._commands:
                raise ValueError("指令已注册：{}".format(name))
            self._commands[name] = {
                "handler": handler,
                "description": description,
            }
            return handler

        return decorator

    def menu(self):
        return "\n".join(
            ["【指令菜单】"] + [
                "{}：{}".format(name, item["description"])
                for name, item in self._commands.items()
            ]
        )

    def is_registered(self, text):
        """判断文本是否精确命中已注册指令；未知 /xxx 仍交给 DeepSeek。"""
        if not isinstance(text, str):
            return False
        candidate = text.strip()
        if not candidate.startswith("/"):
            return False
        name = candidate.split(maxsplit=1)[0].lower()
        return name in self._commands

    async def dispatch(self, text, ctx, send_reply):
        """仅处理已注册指令，返回 True 表示消费消息；False 表示直接正常聊天。"""
        if not isinstance(text, str):
            return False
        candidate = text.strip()
        if not candidate.startswith("/"):
            return False

        parts = candidate.split(maxsplit=1)
        name = parts[0].lower()
        args = parts[1] if len(parts) > 1 else ""
        item = self._commands.get(name)
        if item is None:
            # 不改写原文、不拦截未知指令，由调用方按原流程交给 DeepSeek。
            return False

        if ctx.bot_name != COMMAND_EXECUTOR:
            return True

        logger.info("命中文本指令 | bot=%s | command=%s | context=%s",
                    ctx.bot_name, name, ctx.request_context)
        try:
            result = await item["handler"](ctx, args)
            if not isinstance(result, str) or not result.strip():
                raise ValueError("指令处理函数未返回有效文本")
        except Exception:
            # 已注册的指令即使处理失败，也不能落入 DeepSeek 聊天。
            logger.exception("文本指令执行失败 | command=%s | context=%s",
                             name, ctx.request_context)
            result = "指令执行失败，请检查日志。"

        try:
            for sequence, chunk in enumerate(split_text(result), start=1):
                await send_reply(chunk, sequence, True)
        except Exception:
            logger.exception("文本指令结果发送失败 | command=%s | context=%s",
                             name, ctx.request_context)
        return True


# 指令注册区：在这里增加 @command_router.register(...) 即可扩展指令。
# 每个处理函数接收 ctx（当前消息上下文）和 args（命令后的参数），返回结果文本。
command_router = CommandRouter()
COMMAND_EXECUTOR = "香子兰"


@command_router.register("/stats", "查询香子兰和巧克力各自的情感数值")
async def _command_stats(ctx, args):
    if args:
        return "用法：/stats"
    # 在同一次共享文件读取中取得两位角色的分数。
    return await asyncio.to_thread(_stats_reply)


@command_router.register("/admin", "切换两个 Bot 的无条件执行模式")
async def _command_admin(ctx, args):
    if args:
        return "用法：/admin"
    enabled = await asyncio.to_thread(shared_memory.context_memory.toggle_admin_mode)
    logger.info("双 Bot 无条件执行模式已切换 | by_bot=%s | enabled=%s | context=%s",
                ctx.bot_name, enabled, ctx.request_context)
    return "香子兰和巧克力的无条件执行模式：{}".format("已开启" if enabled else "已关闭")


@command_router.register("/i", "切换两只 Bot 的识图模式，也可使用 /i on、/i off、/i status")
async def _command_image(ctx, args):
    arg = args.strip().lower()
    if arg not in ("", "on", "off", "status"):
        return "用法：/i（切换），/i on（开启），/i off（关闭），/i status（查询）"
    if not arg:
        enabled = await asyncio.to_thread(shared_memory.context_memory.toggle_image_recognition)
    elif arg == "status":
        enabled = await asyncio.to_thread(shared_memory.context_memory.read_image_recognition)
    else:
        enabled = await asyncio.to_thread(shared_memory.context_memory.set_image_recognition, arg == "on")
    return "香子兰和巧克力的识图功能：{}（文字及 Unicode Emoji 不受影响）".format("已开启" if enabled else "已关闭")


@command_router.register("/r", "立即触发自主对话；/r 话题 可指定任意话题")
async def _command_random_banter(ctx, args):
    topic = args.strip()
    if len(topic) > 200:
        return "自定义话题请控制在200字符以内。"
    if ctx.chat_kind != "群聊" or ctx.message is None or not getattr(ctx.message, "group_openid", None):
        return "/r 仅支持在 QQ 群聊中使用。"

    now = time.time()
    try:
        topic_pool = None if topic else await asyncio.to_thread(load_topic_pool, RANDOM_TOPIC_POOL_FILE)
        topic_config = await asyncio.to_thread(load_random_chat_config, RANDOM_CHAT_CONFIG_FILE)
        time_context = build_time_context(now, LIFE_TIMEZONE)
        task = await asyncio.to_thread(
            shared_memory.context_memory.maybe_start_banter,
            now, 0.0, ctx.bot_name, topic_pool, topic_config, time_context, True, topic,
        )
        if task:
            logger.info(
                "收到 /r，已立即启动手动自主聊天 | by_bot=%s | topic=%s | subtopic_id=%s | time=%s",
                ctx.bot_name, task.get("topic_title"), task.get("topic_subtopic_id"),
                time_context.get("formatted", ""),
            )
            return "已触发自主对话喵！话题：{}。香子兰和巧克力马上开始～".format(
                task.get("topic_title") or "今日随机话题"
            )

        snapshot = await asyncio.to_thread(shared_memory.context_memory.get_life_snapshot)
        if snapshot.get("manual_banter_pending"):
            label = "指定话题：{}".format(topic) if topic else "随机话题"
            if snapshot.get("banter", {}).get("active"):
                return "收到喵！当前发言收尾后开始新的对话（{}）。".format(label)
            return "收到喵！等待两只猫娘的群聊状态同步后开始对话（{}）。".format(label)
        if snapshot.get("banter", {}).get("active"):
            return "两只猫娘已经在自主聊天中了喵！"
        for name in ("香子兰", "巧克力"):
            bot = snapshot.get("bots", {}).get(name, {})
            if bot.get("status") == "sleeping" and bot.get("sleep_kind") == "night":
                return "现在是固定夜间休息时间，暂时不能启动自主对话喵。"
        return "暂时没有可用的未重复话题，或另一只 Bot 尚未完成上线同步，请稍后再试喵。"
    except Exception:
        logger.exception("/r 手动触发随机对话失败 | bot=%s | context=%s", ctx.bot_name, ctx.request_context)
        return "随机对话启动失败，请检查日志和话题配置。"

