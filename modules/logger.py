# -*- coding: utf-8 -*-
import json
import logging
import sys

def _force_utf8_stdio():
    """让子进程日志始终以 UTF-8 输出，避免 Windows 本地代码页造成中文乱码。"""
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


_force_utf8_stdio()


# ============================================================
# 5. 日志
# ============================================================
# 桌面程序会捕获此进程的 stdout/stderr，统一写入程序目录的 qqbot.log。
# 使用独立 logger，确保本项目日志始终带有时间戳且不会因 botpy 的日志配置被忽略。
logger = logging.getLogger("qq_llama_bot")
logger.setLevel(logging.INFO)
logger.propagate = False
if not any(getattr(handler, "_qqbot_handler", False) for handler in logger.handlers):
    _log_handler = logging.StreamHandler(sys.stdout)
    _log_handler._qqbot_handler = True
    _log_handler.setFormatter(logging.Formatter(
        "%(asctime)s [%(levelname)s] [%(processName)s] [QQBot] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))
    logger.addHandler(_log_handler)


def _log_text(value: str) -> str:
    """将完整聊天文本编码成单行 JSON 字符串，避免换行破坏日志格式。"""
    return json.dumps(value or "", ensure_ascii=False)

