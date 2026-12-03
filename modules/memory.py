# -*- coding: utf-8 -*-
from pathlib import Path
import asyncio
import json
import os
import tempfile
import time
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
        self._runtime_state = _default_life_runtime_state()
        # 用于已有的双 @ 接话判断，并非情感时间记录。
        self.last_group_turn_at = 0.0
        self._async_lock = None
        self._load_from_disk()

    def lock_for(self, session_key=None):
        """同一 Bot 的群聊及私聊使用一把锁，保证数值更新顺序。"""
        if self._async_lock is None:
            self._async_lock = asyncio.Lock()
        return self._async_lock

    def get_history(self, session_key=None):
        """每次响应前重读共享文件，获取两个 Bot 的最新历史。"""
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

    def add_turn(self, session_key, user_text, assistant_text, bot_name=None):
        """在跨进程锁内追加一轮；始终保留 bot_name 以区分回复来源。"""
        if not isinstance(user_text, str) or not isinstance(assistant_text, str):
            raise TypeError("user_text 和 assistant_text 必须为字符串")
        if not isinstance(bot_name, str) or not bot_name.strip():
            raise ValueError("需要明确传入 bot_name")
        try:
            with _CrossProcessFileLock(self.storage_path):
                if not self._reload_locked():
                    return False
                self._history.append({"role": "user", "content": user_text})
                self._history.append({"role": "assistant", "bot_name": bot_name.strip(), "content": assistant_text})
                self.last_group_turn_at = time.time()
                return self._save_locked()
        except (OSError, TimeoutError) as exc:
            if self.logger:
                self.logger.exception("共享记忆追加失败 | file=%s | error=%s", self.storage_path, exc)
            return False

    def clear(self, session_key=None):
        """清除全部共享群记忆，不区分 QQ 群及 Bot；当前版本未公开该指令。"""
        try:
            with _CrossProcessFileLock(self.storage_path):
                if not self._reload_locked():
                    return False
                self._history = []
                self.last_group_turn_at = 0.0
                self._processed_command_ids = []
                return self._save_locked()
        except (OSError, TimeoutError) as exc:
            if self.logger:
                self.logger.exception("清除共享记忆失败 | file=%s | error=%s", self.storage_path, exc)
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
        if not isinstance(messages, list):
            raise ValueError("messages 应为数组")
        cleaned = []
        for item in messages:
            if not isinstance(item, dict):
                continue
            role, content = item.get("role"), item.get("content")
            if role not in ("user", "assistant") or not isinstance(content, str) or not content.strip():
                continue
            entry = {"role": role, "content": content}
            if role == "assistant":
                if isinstance(item.get("bot_name"), str) and item["bot_name"].strip():
                    entry["bot_name"] = item["bot_name"].strip()
                if item.get("source") == "autonomous":
                    entry["source"] = "autonomous"
            else:
                for key in ("username", "member_openid"):
                    if isinstance(item.get(key), str) and item[key].strip():
                        entry[key] = item[key]
            cleaned.append(entry)
        return cleaned

    def _reload_locked(self):
        """调用方持有文件锁；发现旧 sessions 自动迁移成扁平 messages。"""
        try:
            if not self.storage_path.is_file():
                self._history = []
                self.last_group_turn_at = 0.0
                self._admin_mode = False
                self._image_recognition_enabled = False
                self._processed_command_ids = []
                self._runtime_state = _default_life_runtime_state()
                self._emotion_scores = self._load_legacy_scores()
                # 有旧独立分数时，即便尚无群历史，也完成一次持久化迁移。
                legacy = self.storage_path.parent / "emotion_scores.json"
                if legacy != self.storage_path and legacy.is_file():
                    if not self._save_locked():
                        return False
                    if self.logger:
                        self.logger.info("旧情感数值已合并到共享记忆 | file=%s", self.storage_path)
                return True
            old_mtime = self.storage_path.stat().st_mtime
            with self.storage_path.open("r", encoding="utf-8-sig") as file_obj:
                payload = json.load(file_obj)
            if not isinstance(payload, dict):
                raise ValueError("共享记忆顶层必须是 JSON 对象")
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
            self._runtime_state = _normalize_life_runtime_state(payload.get("runtime_state"))
            if "emotion_scores" in payload:
                # 共同文件一旦包含分数，即永远优先使用，不再读取旧文件。
                scores = _read_emotion_scores(payload["emotion_scores"])
            else:
                scores = self._load_legacy_scores()
            if "messages" in payload:
                self._history = self._clean_messages(payload["messages"])
                self._emotion_scores = scores
                timestamp = payload.get("last_group_turn_at", old_mtime if self._history else 0.0)
                # 该字段仅为原有双 @ 接话服务。无效时间不用于匹配。
                if type(timestamp) not in (int, float) or not 0 <= timestamp < float("inf"):
                    timestamp = 0.0
                self.last_group_turn_at = float(timestamp)
                if needs_migration:
                    if not self._save_locked():
                        return False
                    if self.logger:
                        self.logger.info("共享记忆已合并情感数值 | file=%s | messages=%s", self.storage_path, len(self._history))
                return True
            if "sessions" not in payload or not isinstance(payload["sessions"], dict):
                raise ValueError("不支持的记忆格式：既无 messages 也无 sessions")
            # 旧数据无法凭 group OpenID 判断两个 Bot 的消息时间先后；
            # 保留每个旧组内的原顺序，再按 JSON 中的分组出现顺序拼接，不臆造时间戳。
            combined = []
            for messages in payload["sessions"].values():
                combined.extend(self._clean_messages(messages))
            # 在原子改写之前创建一份原版备份；备份存在时永不覆盖。
            backup_path = Path(str(self.storage_path) + ".v1.bak")
            if not backup_path.exists():
                with self.storage_path.open("rb") as source:
                    with backup_path.open("xb") as backup:
                        import shutil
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
        except (OSError, ValueError, TypeError) as exc:
            if self.logger:
                self.logger.exception("共享记忆加载失败，禁止覆盖原文件 | file=%s | error=%s", self.storage_path, exc)
            return False

    def _save_locked(self):
        """调用者已持有跨进程锁，使用临时文件原子替换。"""
        parent = self.storage_path.parent
        temp_path = None
        try:
            parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": self.FILE_VERSION,
                "messages": self._history,
                "emotion_scores": self._emotion_scores,
                "last_group_turn_at": self.last_group_turn_at,
                "admin_mode": self._admin_mode,
                "image_recognition_enabled": self._image_recognition_enabled,
                "processed_command_ids": self._processed_command_ids[-128:],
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
            try:
                os.chmod(str(self.storage_path), 0o600)
            except OSError:
                pass
            return True
        except OSError as exc:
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

