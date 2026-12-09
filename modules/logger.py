# -*- coding: utf-8 -*-
import datetime
import json
import logging
import os
from pathlib import Path
import re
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
# 分天日志
# ============================================================
# 根目录以 main.py 所在位置为准，与启动时的工作目录无关。
# 当天继续使用 qqbot.log；跨天后自动归档为 qqbot.log.YYYY-MM-DD。
LOG_FILE = Path(__file__).resolve().parents[1] / "qqbot.log"

try:
    # 默认保留最近 30 天；设为 0 可关闭自动清理。
    LOG_RETENTION_DAYS = max(0, int(os.getenv("QQBOT_LOG_RETENTION_DAYS", "30")))
except (TypeError, ValueError):
    LOG_RETENTION_DAYS = 30


class _DailySharedLogFileHandler(logging.Handler):
    """支持多进程安全写入的按天日志处理器。

    两个 QQ Bot 和独立记忆进程可能同时写日志，因此不直接使用
    TimedRotatingFileHandler（其轮转操作不是跨进程原子的）。
    每条日志写入前使用现有跨进程文件锁；跨天时只有一个进程负责归档，
    其他进程检测到当天活动文件后直接重新打开，不会重复轮转或覆盖归档。
    """

    _ARCHIVE_SUFFIX = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:\.\d+)?$")

    def __init__(self, filename, retention_days=30):
        super().__init__()
        self.baseFilename = str(Path(filename).resolve())
        self.basePath = Path(self.baseFilename)
        self.retention_days = max(0, int(retention_days))
        self.stream = None
        self.active_day = None
        self.terminator = "\n"

        # 启动时先打开当天文件；失败会由外层捕获并输出明确错误。
        with _CrossProcessFileLock(self.baseFilename):
            self._ensure_today(datetime.datetime.now().date())

    def _close_stream(self):
        if self.stream is not None:
            try:
                self.stream.flush()
            finally:
                self.stream.close()
                self.stream = None

    def _archive_stale_active_file(self, today):
        """将上一天的活动文件归档；不覆盖同名归档。必须在跨进程锁内调用。"""
        try:
            stat = self.basePath.stat()
        except FileNotFoundError:
            return

        file_day = datetime.datetime.fromtimestamp(stat.st_mtime).date()
        if file_day >= today:
            # 另一个进程已经创建了今天的活动文件，无需再次轮转。
            return

        archive = Path(self.baseFilename + "." + file_day.isoformat())
        if archive.exists():
            index = 1
            while True:
                candidate = Path(str(archive) + ".{}".format(index))
                if not candidate.exists():
                    archive = candidate
                    break
                index += 1

        os.replace(str(self.basePath), str(archive))

    def _cleanup_old_archives(self, today):
        if self.retention_days <= 0:
            return

        cutoff = today - datetime.timedelta(days=self.retention_days)
        prefix = self.basePath.name + "."
        try:
            candidates = list(self.basePath.parent.iterdir())
        except OSError:
            return

        for candidate in candidates:
            if not candidate.is_file() or not candidate.name.startswith(prefix):
                continue
            suffix = candidate.name[len(prefix):]
            match = self._ARCHIVE_SUFFIX.fullmatch(suffix)
            if not match:
                continue
            try:
                archive_day = datetime.date.fromisoformat(match.group(1))
            except ValueError:
                continue
            if archive_day < cutoff:
                try:
                    candidate.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    # 归档清理失败不应影响机器人正常写日志。
                    pass

    def _ensure_today(self, today):
        if (
            self.active_day == today
            and self.stream is not None
            and not self.stream.closed
        ):
            return

        self._close_stream()
        self._archive_stale_active_file(today)
        self.stream = open(
            self.baseFilename,
            mode="a",
            encoding="utf-8",
            errors="backslashreplace",
        )
        self.active_day = today
        self._cleanup_old_archives(today)

    def emit(self, record):
        try:
            # 使用固定的 qqbot.log.lock，而不是按日期变化的锁名，
            # 确保跨午夜时两个 Bot 仍然竞争同一把锁。
            with _CrossProcessFileLock(self.baseFilename):
                today = datetime.datetime.now().date()
                self._ensure_today(today)
                message = self.format(record)
                self.stream.write(message + self.terminator)
                self.stream.flush()
        except Exception:
            self.handleError(record)

    def close(self):
        self.acquire()
        try:
            try:
                self._close_stream()
            finally:
                super().close()
        finally:
            self.release()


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
        _file_handler = _DailySharedLogFileHandler(
            LOG_FILE,
            retention_days=LOG_RETENTION_DAYS,
        )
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
