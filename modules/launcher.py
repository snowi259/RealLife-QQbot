# -*- coding: utf-8 -*-
from modules.logger import logger
from modules import settings, runtime
from modules.qq import compat
import botpy
import multiprocessing as mp
from modules.prompts import CHOCOLA_SYSTEM_PROMPT, VANILLA_SYSTEM_PROMPT
from modules.qq.client import MyClient
from modules.settings import CHOCOLA_APP_ID, CHOCOLA_APP_SECRET, CHOCOLA_DEEPSEEK_API_KEY, CONTEXT_HISTORY_LIMIT, CONTEXT_MEMORY_FILE, ENABLE_THINKING, MODEL, VANILLA_APP_ID, VANILLA_APP_SECRET, VANILLA_DEEPSEEK_API_KEY

def _run_bot(role: str, shared_reply_gate):
    """子进程入口：每个 QQ 应用和 DeepSeek Token 独立，共用回复协调锁。"""
    if role == "vanilla":
        runtime.BOT_NAME = "香子兰"
        runtime.SYSTEM_PROMPT = VANILLA_SYSTEM_PROMPT
        app_id, app_secret = VANILLA_APP_ID, VANILLA_APP_SECRET
        runtime.BOT_DEEPSEEK_API_KEY = VANILLA_DEEPSEEK_API_KEY
    elif role == "chocola":
        runtime.BOT_NAME = "巧克力"
        runtime.SYSTEM_PROMPT = CHOCOLA_SYSTEM_PROMPT
        app_id, app_secret = CHOCOLA_APP_ID, CHOCOLA_APP_SECRET
        runtime.BOT_DEEPSEEK_API_KEY = CHOCOLA_DEEPSEEK_API_KEY
    else:
        raise ValueError("未知的机器人身份：{}".format(role))

    if not runtime.BOT_DEEPSEEK_API_KEY:
        raise RuntimeError("{} 未配置独立的 DeepSeek API Token".format(runtime.BOT_NAME))

    runtime.BOT_APP_ID = str(app_id or "").strip()
    logger.info(
        "QQ Bot 子进程启动 | bot=%s | model=%s | global_memory=%s",
        runtime.BOT_NAME, MODEL, CONTEXT_MEMORY_FILE,
    )
    intents = botpy.Intents(public_messages=True)
    client = MyClient(intents=intents)
    client._shared_reply_gate = shared_reply_gate
    try:
        # 监听 GROUP_AT_MESSAGE_CREATE 与已授权的 GROUP_MESSAGE_CREATE；
        # 两个 Bot 都能收到无 @ 消息，但机器人自身发言会被 author.bot 过滤。
        client.run(appid=app_id, secret=app_secret)
    except KeyboardInterrupt:
        logger.info("QQ Bot 已收到停止信号 | bot=%s", runtime.BOT_NAME)
    except Exception as exc:
        logger.exception(
            "QQ Bot 运行异常 | bot=%s | error_type=%s | error=%s",
            runtime.BOT_NAME, type(exc).__name__, exc,
        )
        raise
    finally:
        logger.info("QQ Bot 连接已结束 | bot=%s", runtime.BOT_NAME)


def main():
    """一条 python main.py 命令，同时运行香子兰和巧克力。"""
    required_values = {
        "VANILLA_APP_ID": VANILLA_APP_ID,
        "VANILLA_APP_SECRET": VANILLA_APP_SECRET,
        "CHOCOLA_APP_ID": CHOCOLA_APP_ID,
        "CHOCOLA_APP_SECRET": CHOCOLA_APP_SECRET,
        "VANILLA_DEEPSEEK_API_KEY": VANILLA_DEEPSEEK_API_KEY,
        "CHOCOLA_DEEPSEEK_API_KEY": CHOCOLA_DEEPSEEK_API_KEY,
    }
    missing = [name for name, value in required_values.items() if not value]
    if missing:
        raise SystemExit("请先在同一个 .env 中填写：" + ", ".join(missing))
    if VANILLA_APP_ID == CHOCOLA_APP_ID:
        raise SystemExit("香子兰和巧克力不能使用相同的 QQ APP_ID，请填写两套独立凭据。")

    logger.info(
        "双 QQ Bot 启动 | vanilla=香子兰 | chocola=巧克力 | model=%s | thinking=%s | "
        "group_context_limit=%s | group_context_file=%s | private_memory=disabled",
        MODEL, ENABLE_THINKING, CONTEXT_HISTORY_LIMIT, CONTEXT_MEMORY_FILE,
    )
    # botpy.Client.run() 自己维护事件循环。使用 spawn 让两个 Bot 的连接与
    # 人格上下文彻底隔离，避免同一线程启动两个 run() 引起事件循环冲突。
    # Windows/Linux 均可运行；两个进程只共享同一平铺 JSON 文件及其 .lock 文件。
    ctx = mp.get_context("spawn")
    # 保留原有双 Bot 群聊路由：每个进程独立判断是否应答，共用同一把锁串行化生成与发送。
    # 新主人消息只更新共享 last_human_message_id，使旧等待请求失效，不另建回复队列。
    shared_reply_gate = ctx.Lock()
    workers = [
        ctx.Process(target=_run_bot, args=("vanilla", shared_reply_gate), name="香子兰", daemon=True),
        ctx.Process(target=_run_bot, args=("chocola", shared_reply_gate), name="巧克力", daemon=True),
    ]
    started = []
    try:
        for worker in workers:
            worker.start()
            started.append(worker)
            logger.info("已启动子进程 | name=%s | pid=%s", worker.name, worker.pid)
        # 保持父进程存活；其中一个 Bot 异常退出则同时关闭另一位，避免半在线。
        while True:
            for worker in started:
                worker.join(timeout=0.5)
                if not worker.is_alive():
                    logger.error("QQ Bot 子进程已退出 | name=%s | exit_code=%s", worker.name, worker.exitcode)
                    # 长驻机器人不应在未收到用户停止信号时自行结束。
                    # 即使子进程以 0 退出，也把双 Bot 意外断开报告给服务管理器。
                    return 1
    except KeyboardInterrupt:
        logger.info("收到 Ctrl+C，正在同时停止两个 QQ Bot")
        return 0
    finally:
        for worker in started:
            if worker.is_alive():
                worker.terminate()
        for worker in started:
            worker.join(timeout=5)
            if worker.is_alive() and hasattr(worker, "kill"):
                worker.kill()
                worker.join(timeout=2)
        logger.info("两个 QQ Bot 的子进程已结束")

