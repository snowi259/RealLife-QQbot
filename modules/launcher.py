# -*- coding: utf-8 -*-
from modules.logger import logger
from modules import settings, runtime
import multiprocessing as mp
from modules.settings import CHOCOLA_APP_ID, CHOCOLA_APP_SECRET, CHOCOLA_DEEPSEEK_API_KEY, CONTEXT_HISTORY_LIMIT, CONTEXT_MEMORY_FILE, ENABLE_THINKING, MODEL, VANILLA_APP_ID, VANILLA_APP_SECRET, VANILLA_DEEPSEEK_API_KEY

def _run_bot(role: str, shared_reply_gate, memory_wakeup=None, shared_reply_failure=None):
    """子进程入口：每个 QQ 应用和 DeepSeek Token 独立，共用回复协调锁。"""
    # Only the connected child processes need the QQ SDK and chat stack.
    import botpy
    from modules.qq import compat
    from modules.prompts import CHOCOLA_SYSTEM_PROMPT, VANILLA_SYSTEM_PROMPT
    from modules.qq.client import MyClient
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
    client._shared_reply_failure = shared_reply_failure
    from modules.memory import context_memory
    context_memory._memory_wakeup = memory_wakeup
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

    from modules.api.client import validate_model
    try:
        validate_model(settings.MODEL)
        if settings.MEMORY_ENABLED and settings.MEMORY_API_KEY:
            validate_model(settings.MEMORY_MODEL)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    from modules.memory import context_memory
    logger.info('存储路径 | history=%s | database=%s | recovery=%s',
                settings.CONTEXT_MEMORY_FILE.resolve(), settings.MEMORY_DATABASE_FILE.resolve(),
                str(settings.CONTEXT_MEMORY_FILE.resolve()) + '.recovery.bak')
    try:
        count, archive_id = context_memory.prepare_startup()
        logger.info('历史档案安全检查通过 | records=%s | archive_id=%s', count, archive_id)
    except Exception as exc:
        logger.error('历史档案安全检查失败，禁止启动两个 Bot | error=%s', exc)
        return 1
    memory_ready = False
    if settings.MEMORY_ENABLED:
        payload = None
        try:
            from modules.memory_bank import storage
            storage.initialize()
            payload = storage.read_archive(settings.CONTEXT_MEMORY_FILE)
            with storage.connection() as db:
                storage.verify_history_cursor(storage.read_history_cursor(db), payload,
                                              storage.archive_records(payload))
            memory_ready = bool(settings.MEMORY_API_KEY)
            if not settings.MEMORY_API_KEY:
                logger.warning('缺少 MEMORY_API_KEY；记忆整理暂停，聊天继续')
            elif settings.MEMORY_API_KEY in (VANILLA_DEEPSEEK_API_KEY,CHOCOLA_DEEPSEEK_API_KEY):
                logger.warning('MEMORY_API_KEY 与聊天 Token 相同；如需独立计费请配置独立 Key')
        except Exception as exc:
            logger.warning('记忆库初始化失败，正常聊天继续 | error=%s', str(exc))
        finally:
            # Do not retain the separately parsed startup archive in the
            # supervisor frame for the entire life of the service.
            payload = None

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
    # Failure marker has no independent lock: all reads/writes hold shared_reply_gate.
    shared_reply_failure = ctx.Array("c", 512, lock=False)
    memory_wakeup = ctx.Event() if memory_ready else None
    memory_stop = ctx.Event() if memory_ready else None
    memory_process = None
    if memory_ready:
        from modules.memory_bank.scheduler import run_memory_worker
        memory_process = ctx.Process(target=run_memory_worker, args=(count, memory_wakeup, memory_stop), name="记忆库", daemon=True)
    workers = [
        ctx.Process(target=_run_bot, args=("vanilla", shared_reply_gate, memory_wakeup, shared_reply_failure), name="香子兰", daemon=True),
        ctx.Process(target=_run_bot, args=("chocola", shared_reply_gate, memory_wakeup, shared_reply_failure), name="巧克力", daemon=True),
    ]
    started = []
    try:
        if memory_process is not None:
            try:
                memory_process.start()
            except Exception:
                logger.exception('独立记忆进程启动失败；聊天继续')
                memory_process = None
        for worker in workers:
            worker.start()
            started.append(worker)
            logger.info("已启动子进程 | name=%s | pid=%s", worker.name, worker.pid)
        # 保持父进程存活；其中一个 Bot 异常退出则同时关闭另一位，避免半在线。
        while True:
            if memory_process is not None and not memory_process.is_alive():
                logger.error('独立记忆进程异常退出 | exit_code=%s | 聊天继续，重启项目可重建队列',memory_process.exitcode)
                memory_process.join()
                memory_process = None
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
        if memory_stop is not None:
            memory_stop.set()
            memory_wakeup.set()
        for worker in started:
            if worker.is_alive():
                worker.terminate()
        for worker in started:
            worker.join(timeout=5)
            if worker.is_alive() and hasattr(worker, "kill"):
                worker.kill()
                worker.join(timeout=2)
        if memory_process is not None:
            memory_process.join(timeout=2)
            if memory_process.is_alive():
                memory_process.terminate()
                memory_process.join(timeout=5)
                if memory_process.is_alive() and hasattr(memory_process, 'kill'):
                    memory_process.kill()
                    memory_process.join(timeout=2)
        logger.info("两个 QQ Bot 的子进程已结束")

