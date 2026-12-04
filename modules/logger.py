# -*- coding: utf-8 -*-
import json
import logging
import os
from pathlib import Path
import sys

from modules.file_lock import _CrossProcessFileLock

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
# 根目录以 main.py 所在位置为准，与启动时的工作目录无关。
LOG_FILE = Path(__file__).resolve().parents[1] / "qqbot.log"


class _SharedLogFileHandler(logging.FileHandler):
    """独立日志锁保护跨进程追加；每条记录写完后立即 flush。"""

    def emit(self, record):
        try:
            with _CrossProcessFileLock(self.baseFilename):
                super().emit(record)
        except Exception:
            self.handleError(record)


def _same_log_destination(stream):
    # 已经把 stdout 重定向到 qqbot.log 时，不再重复写一遍。
    try:
        return os.path.samestat(os.fstat(stream.fileno()), LOG_FILE.stat())
    except (AttributeError, OSError, ValueError):
        return False


logger = logging.getLogger("qq_llama_bot")
logger.setLevel(logging.INFO)
logger.propagate = False
_formatter = logging.Formatter(
    "%(asctime)s [%(levelname)s] [%(processName)s] [QQBot] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
if not any(getattr(handler, "_qqbot_file_handler", False) for handler in logger.handlers):
    try:
        _file_handler = _SharedLogFileHandler(LOG_FILE, mode="a", encoding="utf-8", errors="backslashreplace")
        _file_handler._qqbot_file_handler = True
        _file_handler.setFormatter(_formatter)
        logger.addHandler(_file_handler)
    except OSError as exc:
        # 不因日志目录不可写而关闭 Bot；明确输出错误，便于排查权限。
        print("[QQBot] 无法打开日志文件 {}: {}".format(LOG_FILE, exc), file=sys.stderr, flush=True)
if not any(getattr(handler, "_qqbot_handler", False) for handler in logger.handlers):
    if not _same_log_destination(sys.stdout):
        _log_handler = logging.StreamHandler(sys.stdout)
        _log_handler._qqbot_handler = True
        _log_handler.setFormatter(_formatter)
        logger.addHandler(_log_handler)


def _log_text(value: str) -> str:
    """将完整聊天文本编码成单行 JSON 字符串，避免换行破坏日志格式。"""
    return json.dumps(value or "", ensure_ascii=False)

