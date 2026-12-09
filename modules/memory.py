# -*- coding: utf-8 -*-
from pathlib import Path
import asyncio
from copy import deepcopy
import hashlib
import json
import os
import tempfile
import time
import shutil
import uuid
from modules import settings
from modules.memory_bank import storage
from modules.memory_bank.temporal import clean_time, stamp_fields
from modules.emotion import _read_emotion_scores, _valid_emotion_score
from modules.file_lock import _CrossProcessFileLock
from modules.life.sleep import SleepMixin
from modules.life.state import LifeStateMixin, _default_life_runtime_state, _normalize_life_runtime_state
from modules.logger import logger
from modules.random_chat.state import BanterStateMixin
from modules.settings import CONTEXT_HISTORY_LIMIT, CONTEXT_MEMORY_FILE

class ContextMemory(LifeStateMixin, SleepMixin, BanterStateMixin):
    """两位机器人共享一个 JSON：平铺群聊记录与各自独立的情感整数。

    本地文件只在 _CrossProcessFileLock 保护下进行读-改-写。
    保存全部历史；向模型只取最近 max_messages 条，以限制请求 token。
    旧版 sessions 格式会自动合并并保存一次不可覆盖的备份。
    """

    FILE_VERSION = 9

    def __init__(self, max_messages=20, max_sessions=500, storage_path=None, logger=None):
        try:
            max_messages = int(max_messages)
        except (TypeError, ValueError):
            max_messages = 20
        self.max_messages = max(2, max_messages)
        self.storage_path = Path(storage_path) if storage_path else Path("data/group_context_memory.json")
        self.logger = logger
        self._history = []
        self._emotion_scores = {"香子兰": 0, "巧克力": 0}
        self._admin_mode = False
        self._image_recognition_enabled = False
        # 跨进程指令去重：避免两个 Bot 同时收到同一条 /admin 时翻转两次。
        self._processed_command_ids = []
        self._turn_receipts = []
        self._runtime_state = _default_life_runtime_state()
        # 用于已有的双 @ 接话判断，并非情感时间记录。
        self.last_group_turn_at = 0.0
        self._async_lock = None
        self._memory_wakeup = None
        self._archive_id = None
        self._verified_history = None
        self._archive_seen = False
        self._backup_count = None
        self._backup_id = None
        self._loaded_snapshot = None
        self._load_from_disk()

    def lock_for(self, session_key=None):
        """同一 Bot 的群聊及私聊使用一把锁，保证数值更新顺序。"""
        if self._async_lock is None:
            self._async_lock = asyncio.Lock()
        return self._async_lock

    def get_history(self, session_key=None, *, require_fresh=False):
        """回复路径严格读取最新已提交历史；其他调用保留旧版兼容行为。"""
        if require_fresh:
            with _CrossProcessFileLock(self.storage_path):
                if not self._reload_locked():
                    raise RuntimeError("共享历史读取失败，禁止基于旧快照生成回复")
                return [dict(item) for item in self._history[-self.max_messages:]]
        self._load_from_disk()
        return [dict(item) for item in self._history[-self.max_messages:]]

    def read_score(self, bot_name):
        """与群聊记忆使用同一把跨进程锁。"""
        with _CrossProcessFileLock(self.storage_path):
            if not self._reload_locked():
                raise ValueError("共享记忆读取失败，无法读取情感数值")
            return self._emotion_scores[bot_name]

    def read_scores(self):
        """一次读取两位角色的分数，使用相同的共享文件锁和快照。"""
        with _CrossProcessFileLock(self.storage_path):
            if not self._reload_locked():
                raise ValueError("共享记忆读取失败，无法读取情感数值")
            return dict(self._emotion_scores)

    def write_score(self, bot_name, score):
        """只更新本角色分数，保留全部消息、另一位角色分数及接话时间。"""
        if not _valid_emotion_score(score):
            raise ValueError("DeepSeek 情感数值格式无效")
        with _CrossProcessFileLock(self.storage_path):
            if not self._reload_locked():
                raise ValueError("共享记忆读取失败，禁止覆盖原文件")
            previous = self._emotion_scores[bot_name]
            self._emotion_scores[bot_name] = score
            if not self._save_locked():
                raise OSError("共享记忆情感数值保存失败")
            return previous

    def read_admin_mode(self):
        """读取两只猫娘共同的模式开关，每次请求重新读取磁盘。"""
        with _CrossProcessFileLock(self.storage_path):
            if not self._reload_locked():
                raise ValueError("共享记忆读取失败，无法读取无条件执行模式")
            return self._admin_mode

    def toggle_admin_mode(self):
        """在同一把跨进程文件锁内翻转开关，两个 Bot 共用一份状态。"""
        with _CrossProcessFileLock(self.storage_path):
            if not self._reload_locked():
                raise ValueError("共享记忆读取失败，禁止切换模式")
            previous = self._admin_mode
            self._admin_mode = not previous
            if not self._save_locked():
                self._admin_mode = previous
                raise OSError("无条件执行模式保存失败")
            return self._admin_mode

    def read_image_recognition(self):
        """两个 Bot 共用识图开关；仅有图片的请求才额外读取。"""
        with _CrossProcessFileLock(self.storage_path):
            if not self._reload_locked():
                raise ValueError("共享记忆读取失败，无法确认识图状态")
            return self._image_recognition_enabled

    def toggle_image_recognition(self):
        """与 /admin 一样在共享文件锁内原子翻转并持久化。"""
        with _CrossProcessFileLock(self.storage_path):
            if not self._reload_locked():
                raise ValueError("共享记忆读取失败，禁止切换识图")
            previous = self._image_recognition_enabled
            self._image_recognition_enabled = not previous
            if not self._save_locked():
                self._image_recognition_enabled = previous
                raise OSError("识图开关保存失败")
            return self._image_recognition_enabled

    def set_image_recognition(self, enabled):
        """显式设置而不是翻转，跨应用重复指令不会导致反向切换。"""
        if type(enabled) is not bool:
            raise ValueError("识图开关必须为布尔值")
        with _CrossProcessFileLock(self.storage_path):
            if not self._reload_locked():
                raise ValueError("共享记忆读取失败，禁止切换识图")
            previous = self._image_recognition_enabled
            if previous != enabled:
                self._image_recognition_enabled = enabled
                if not self._save_locked():
                    self._image_recognition_enabled = previous
                    raise OSError("识图开关保存失败")
            return enabled

    def _load_legacy_scores(self):
        """仅当共享文件还没有 emotion_scores 字段时，导入上版本的独立文件。"""
        legacy = self.storage_path.parent / "emotion_scores.json"
        if legacy == self.storage_path:
            return {"香子兰": 0, "巧克力": 0}
        if legacy.is_file():
            with legacy.open("r", encoding="utf-8-sig") as f:
                return _read_emotion_scores(json.load(f))
        return {"香子兰": 0, "巧克力": 0}

    def claim_command_once(self, message_key):
        """跨两个 Bot 进程原子认领一条已注册指令，防止副作用执行两次。"""
        if message_key is None or not str(message_key).strip():
            return True
        key = str(message_key).strip()
        with _CrossProcessFileLock(self.storage_path):
            if not self._reload_locked():
                raise ValueError("共享记忆读取失败，无法安全去重指令")
            if key in self._processed_command_ids:
                return False
            previous = list(self._processed_command_ids)
            self._processed_command_ids = (previous + [key])[-128:]
            if not self._save_locked():
                self._processed_command_ids = previous
                raise OSError("指令去重状态保存失败")
            return True

    def _claim_user_turn_locked(self, bot_name, user_entry):
        """Pair app-local receipts once inside the existing history write lock.
        QQ's identifiers are application-local; compare receipt timestamps, not reply times.
        """
        key = user_entry.get("message_key")
        stamp = user_entry.get("timestamp")
        content = user_entry["content"]
        if not key:
            return True
        exact = any(r.get("role") == "user" and r.get("message_key") == key
                    and r.get("content") == content for r in self._history[-128:])
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        for receipt in self._turn_receipts:
            if receipt["digest"] == digest and receipt["bots"].get(bot_name) == key:
                return False
        if exact:
            return False
        if stamp is None or bot_name not in ("香子兰", "巧克力"):
            return True
        # One receipt can match at most one distinct message from each bot.
        matches = [r for r in self._turn_receipts
                   if r["digest"] == digest and bot_name not in r["bots"]
                   and abs(r["timestamp"] - stamp) <= 1.0]
        if matches:
            receipt = min(matches, key=lambda r: abs(r["timestamp"] - stamp))
            receipt["bots"][bot_name] = key
            return False
        self._turn_receipts.append({"digest": digest, "timestamp": stamp,
                                    "bots": {bot_name: key}})
        self._turn_receipts = self._turn_receipts[-256:]
        return True

    def add_turn(self, session_key, user_text, assistant_text, bot_name=None, *, user_timestamp=None, important=False, message_key=None):
        """在跨进程锁内追加一轮；assistant_text=None 表示仅保存真人消息。"""
        if not isinstance(user_text, str) or (assistant_text is not None and not isinstance(assistant_text, str)):
            raise TypeError("user_text 必须为字符串，assistant_text 必须为字符串或 None")
        if not isinstance(bot_name, str) or not bot_name.strip():
            raise ValueError("需要明确传入 bot_name")
        try:
            with _CrossProcessFileLock(self.storage_path):
                if not self._reload_locked():
                    return False
                now = time.time()
                user_entry = {"role": "user", "content": user_text}
                if user_timestamp is not None:
                    clean_time(stamp_fields(user_timestamp), user_entry)
                if isinstance(message_key, str) and message_key:
                    user_entry["message_key"] = message_key
                if self._claim_user_turn_locked(bot_name.strip(), user_entry):
                    self._history.append(user_entry)
                if assistant_text is not None:
                    assistant_entry = {"role": "assistant", "bot_name": bot_name.strip(), "content": assistant_text, **stamp_fields(now)}
                    if important is True:
                        assistant_entry["important"] = True
                    self._history.append(assistant_entry)
                    self.last_group_turn_at = now
                return self._save_locked()
        except (OSError, TimeoutError) as exc:
            if self.logger:
                self.logger.exception("共享记忆追加失败 | file=%s | error=%s", self.storage_path, exc)
            return False

    def clear(self, session_key=None):
        """History is append-only; explicit offline recovery is required."""
        if self.logger:
            self.logger.error("禁止在线清空共享历史 | file=%s", self.storage_path)
        return False

    def message_count(self, session_key=None):
        return len(self._history)

    def session_count(self):
        return 1 if self._history else 0

    def _load_from_disk(self):
        try:
            with _CrossProcessFileLock(self.storage_path):
                return self._reload_locked()
        except (OSError, TimeoutError) as exc:
            if self.logger:
                self.logger.exception("共享记忆读取失败 | file=%s | error=%s", self.storage_path, exc)
            return False

    @staticmethod
    def _clean_messages(messages):
        return storage.clean_history_rows(messages)

    def prepare_startup(self):
        """Before spawning bots, require a valid archive and persistent recovery copy."""
        with _CrossProcessFileLock(self.storage_path):
            backup = storage.recovery_path(self.storage_path)
            if not os.path.lexists(self.storage_path) and backup.is_file():
                saved = storage.read_archive(backup)
                storage.archive_records(saved)
                storage.archive_identity(saved)
                fd, name = tempfile.mkstemp(prefix='.history_restore_', suffix='.tmp', dir=str(self.storage_path.parent))
                try:
                    with os.fdopen(fd, 'wb') as target, backup.open('rb') as source:
                        shutil.copyfileobj(source, target)
                        target.flush()
                        os.fsync(target.fileno())
                    os.replace(name, self.storage_path)
                finally:
                    if os.path.exists(name):
                        os.unlink(name)
                if self.logger:
                    self.logger.info('主聊天历史缺失，已从恢复副本还原 | file=%s', self.storage_path)
            if not self._reload_locked():
                raise RuntimeError('历史读取/保护校验失败')
            if not self.storage_path.is_file() or self._archive_id is None:
                if not self._save_locked():
                    raise OSError('历史档案初始化失败')
            # A committed main write can survive a failed backup write. At startup
            # do not launch until its redundant copy has caught up.
            if not self._reload_locked():
                raise RuntimeError('历史恢复副本初始化失败')
            return len(self._history), self._archive_id

    def _refresh_recovery_locked(self):
        """Independent atomic copy; never truncate the last valid backup in-place."""
        target = storage.recovery_path(self.storage_path)
        fd, name = tempfile.mkstemp(prefix='.history_recovery_', suffix='.tmp', dir=str(target.parent))
        try:
            with os.fdopen(fd, 'wb') as backup:
                with self.storage_path.open('rb') as source:
                    shutil.copyfileobj(source, backup)
                backup.flush()
                os.fsync(backup.fileno())
            os.replace(name, target)
            self._sync_parent()
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def _sync_parent(self):
        # Directory fsync on POSIX; Windows does not support directory handles here.
        if os.name != 'nt':
            fd = os.open(str(self.storage_path.parent), os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def _archive_signature_locked(self):
        return (storage.file_signature(self.storage_path),
                storage.file_signature(storage.recovery_path(self.storage_path)))

    def _remember_loaded_locked(self, signature):
        # History rows are append-only; keep just one validated copy, not a
        # second parsed JSON document. Mutable runtime fields need a snapshot
        # so even unsuccessful in-memory changes cannot leak into the next read.
        self._loaded_snapshot = (signature, deepcopy((
            self._emotion_scores, self._admin_mode, self._image_recognition_enabled,
            self._processed_command_ids, self._turn_receipts, self._runtime_state,
            self.last_group_turn_at,
        )))

    def _restore_loaded_locked(self):
        _, snapshot = self._loaded_snapshot
        (self._emotion_scores, self._admin_mode, self._image_recognition_enabled,
         self._processed_command_ids, self._turn_receipts, self._runtime_state,
         self.last_group_turn_at) = deepcopy(snapshot)
        self._history = list(self._verified_history)

    def _reload_locked(self):
        """调用方持有文件锁；发现旧 sessions 自动迁移成扁平 messages。"""
        try:
            signature = self._archive_signature_locked()
            if (signature[0] is not None and signature[1] is not None
                    and self._loaded_snapshot is not None
                    and signature == self._loaded_snapshot[0]):
                self._restore_loaded_locked()
                return True
            self._loaded_snapshot = None
            if not self.storage_path.is_file():
                if (os.path.lexists(self.storage_path) or self._archive_seen
                        or os.path.lexists(storage.recovery_path(self.storage_path))
                        or os.path.lexists(str(self.storage_path) + ".v1.bak")):
                    raise ValueError('已有历史档案缺失或路径异常，禁止初始化空历史')
                self._history = []
                self.last_group_turn_at = 0.0
                self._admin_mode = False
                self._image_recognition_enabled = False
                self._processed_command_ids = []
                self._turn_receipts = []
                self._runtime_state = _default_life_runtime_state()
                self._emotion_scores = self._load_legacy_scores()
                self._verified_history = []
                # 有旧独立分数时，即便尚无群历史，也完成一次持久化迁移。
                legacy = self.storage_path.parent / "emotion_scores.json"
                if legacy != self.storage_path and legacy.is_file():
                    if not self._save_locked():
                        return False
                    if self.logger:
                        self.logger.info("旧情感数值已合并到共享记忆 | file=%s", self.storage_path)
                return True
            old_mtime = self.storage_path.stat().st_mtime
            payload = storage.read_archive(self.storage_path)
            records = storage.archive_records(payload)
            identity = storage.archive_identity(payload)
            backup_count, backup_id = storage.validate_recovery(self.storage_path, payload, records)
            if self._archive_id is not None and identity != self._archive_id:
                raise ValueError('运行期间历史档案标识改变')
            if self._verified_history is not None and (len(records) < len(self._verified_history) or records[:len(self._verified_history)] != self._verified_history):
                raise ValueError('运行期间历史回退或被替换')
            self._archive_seen = True
            self._archive_id = identity
            self._verified_history = records
            self._backup_count, self._backup_id = backup_count, backup_id
            needs_migration = ("emotion_scores" not in payload or "last_group_turn_at" not in payload
                               or int(payload.get("version", 0) or 0) < self.FILE_VERSION)
            # 旧文件没有此键时默认为关闭；不把字符串 "false" 等值误判为开启。
            self._admin_mode = payload.get("admin_mode", False) is True
            self._image_recognition_enabled = payload.get("image_recognition_enabled", False) is True
            raw_command_ids = payload.get("processed_command_ids", [])
            if isinstance(raw_command_ids, list):
                self._processed_command_ids = [
                    item for item in raw_command_ids
                    if isinstance(item, str) and item.strip()
                ][-128:]
            else:
                self._processed_command_ids = []
            # Only a bounded receipt cache; historical messages and their offsets are unchanged.
            raw_receipts = payload.get("recent_turn_receipts", [])
            self._turn_receipts = [
                r for r in raw_receipts[-256:] if isinstance(r, dict)
                and isinstance(r.get("digest"), str)
                and type(r.get("timestamp")) in (int, float) and 0 < r["timestamp"] < 253402214400
                and isinstance(r.get("bots"), dict) and 1 <= len(r["bots"]) <= 2
                and all(b in ("香子兰", "巧克力") and isinstance(k, str) and k
                        for b, k in r["bots"].items())
            ] if isinstance(raw_receipts, list) else []
            self._runtime_state = _normalize_life_runtime_state(payload.get("runtime_state"))
            if "emotion_scores" in payload:
                # 共同文件一旦包含分数，即永远优先使用，不再读取旧文件。
                scores = _read_emotion_scores(payload["emotion_scores"])
            else:
                scores = self._load_legacy_scores()
            if "messages" in payload:
                self._history = list(records)
                self._emotion_scores = scores
                timestamp = payload.get("last_group_turn_at", old_mtime if self._history else 0.0)
                # 该字段仅为原有双 @ 接话服务。无效时间不用于匹配。
                if type(timestamp) not in (int, float) or not 0 <= timestamp < float("inf"):
                    timestamp = 0.0
                self.last_group_turn_at = float(timestamp)
                if backup_count != len(records) or backup_id != identity:
                    self._refresh_recovery_locked()
                    self._backup_count, self._backup_id = len(records), identity
                if needs_migration:
                    if not self._save_locked():
                        return False
                    if self.logger:
                        self.logger.info("共享记忆已合并情感数值 | file=%s | messages=%s", self.storage_path, len(self._history))
                # Never cache missing/lagging backups or a file changed while
                # being read. Migration/repair will take the normal path again.
                if (not needs_migration and signature[1] is not None
                        and backup_count == len(records) and backup_id == identity
                        and signature == self._archive_signature_locked()):
                    self._remember_loaded_locked(signature)
                return True
            if "sessions" not in payload or not isinstance(payload["sessions"], dict):
                raise ValueError("不支持的记忆格式：既无 messages 也无 sessions")
            # 旧数据无法凭 group OpenID 判断两个 Bot 的消息时间先后；
            # 保留每个旧组内的原顺序，再按 JSON 中的分组出现顺序拼接，不臆造时间戳。
            combined = list(records)
            # 在原子改写之前创建一份原版备份；备份存在时永不覆盖。
            backup_path = Path(str(self.storage_path) + ".v1.bak")
            if not backup_path.exists():
                with self.storage_path.open("rb") as source:
                    with backup_path.open("xb") as backup:
                        shutil.copyfileobj(source, backup)
                        backup.flush()
                        os.fsync(backup.fileno())
            self._history = combined
            self._emotion_scores = scores
            self.last_group_turn_at = old_mtime if combined else 0.0
            if not self._save_locked():
                return False
            if self.logger:
                self.logger.info("已将旧版分组记忆迁移为全局消息流 | messages=%s | backup=%s", len(combined), backup_path)
            return True
        except (OSError, ValueError, TypeError, RuntimeError, KeyError, storage.sqlite3.Error) as exc:
            if self.logger:
                self.logger.exception("共享记忆加载失败，禁止覆盖原文件 | file=%s | error=%s", self.storage_path, exc)
            return False

    def _save_locked(self):
        """调用者已持有跨进程锁，使用临时文件原子替换。"""
        # A write attempt can change mutable fields even if it fails. Next
        # read must validate/reload the committed on-disk state.
        self._loaded_snapshot = None
        parent = self.storage_path.parent
        temp_path = None
        try:
            if self._verified_history is None or self._history[:len(self._verified_history)] != self._verified_history:
                raise ValueError('拒绝非追加式历史写入')
            appended = len(self._history) > len(self._verified_history)
            storage.clean_history_rows(self._history[len(self._verified_history):])
            archive_id = self._archive_id or uuid.uuid4().hex
            parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": self.FILE_VERSION,
                "archive_id": archive_id,
                "messages": self._history,
                "emotion_scores": self._emotion_scores,
                "last_group_turn_at": self.last_group_turn_at,
                "admin_mode": self._admin_mode,
                "image_recognition_enabled": self._image_recognition_enabled,
                "processed_command_ids": self._processed_command_ids[-128:],
                "recent_turn_receipts": self._turn_receipts[-256:],
                "runtime_state": self._runtime_state,
            }
            fd, temp_name = tempfile.mkstemp(prefix=".group_context_memory_", suffix=".tmp", dir=str(parent))
            temp_path = Path(temp_name)
            try:
                try:
                    os.fchmod(fd, 0o600)
                except (AttributeError, OSError):
                    pass
                with os.fdopen(fd, "w", encoding="utf-8") as file_obj:
                    json.dump(payload, file_obj, ensure_ascii=False, indent=2)
                    file_obj.write("\n")
                    file_obj.flush()
                    os.fsync(file_obj.fileno())
            except BaseException:
                raise
            os.replace(str(temp_path), str(self.storage_path))
            temp_path = None
            # os.replace is the commit point. Do not report a failed chat commit
            # after it has already succeeded; a failed backup is retried on load.
            self._archive_seen = True
            self._archive_id = archive_id
            self._verified_history = list(self._history)
            # Both bots publish only newly committed messages. The reader does not
            # acquire the QQ reply gate and the notification carries no history data.
            if appended and self._memory_wakeup is not None:
                try:
                    self._memory_wakeup.set()
                except Exception:
                    # The independent worker also checks periodically.
                    pass
            try:
                self._sync_parent()
                if self._backup_count != len(self._history) or self._backup_id != archive_id:
                    self._refresh_recovery_locked()
                    self._backup_count, self._backup_id = len(self._history), archive_id
            except OSError as exc:
                if self.logger:
                    self.logger.error('历史已提交但恢复副本/目录同步失败，后续读取将复查 | file=%s | error=%s', self.storage_path, exc)
            try:
                os.chmod(str(self.storage_path), 0o600)
            except OSError:
                pass
            return True
        except (OSError, ValueError) as exc:
            if self.logger:
                self.logger.exception("共享记忆文件写入失败 | file=%s | error=%s", self.storage_path, exc)
            return False
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink()
                except OSError:
                    pass


# 群聊读写消息和分数；私聊只读取/更新共享文件内的本角色分数，不保存私聊消息。
context_memory = ContextMemory(
    max_messages=CONTEXT_HISTORY_LIMIT,
    storage_path=CONTEXT_MEMORY_FILE,
    logger=logger,
)

