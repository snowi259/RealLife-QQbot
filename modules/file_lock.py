# -*- coding: utf-8 -*-
from pathlib import Path
import os
import time

# ============================================================
# 群聊持久化记忆模块：跨进程文件锁
# ============================================================
class _CrossProcessFileLock:
    """跨进程排他锁：两个 Python 实例操作同一个 JSON 时避免相互覆盖。

    使用同目录的 .lock 文件，并在整个读取-修改-写入事务期间持锁。
    Linux/macOS 使用 fcntl；Windows 使用 msvcrt；无需第三方依赖。
    """

    def __init__(self, storage_path):
        self.path = Path(str(storage_path) + ".lock")
        self._file = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR, 0o600)
        self._file = os.fdopen(fd, "r+b", buffering=0)
        try:
            if os.name == "nt":
                import msvcrt
                # Windows 对锁文件首字节加排他锁；即使文件为空也可以锁定该区域。
                deadline = time.monotonic() + 15
                while True:
                    self._file.seek(0)
                    try:
                        msvcrt.locking(self._file.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError("等待群聊记忆跨进程锁超时：{}".format(self.path))
                        time.sleep(0.05)
            else:
                import fcntl
                fcntl.flock(self._file.fileno(), fcntl.LOCK_EX)
            return self
        except BaseException:
            self._file.close()
            self._file = None
            raise

    def __exit__(self, exc_type, exc, tb):
        if self._file is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                self._file.seek(0)
                msvcrt.locking(self._file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._file.fileno(), fcntl.LOCK_UN)
        finally:
            self._file.close()
            self._file = None

