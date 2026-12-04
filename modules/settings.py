# -*- coding: utf-8 -*-
from pathlib import Path
import logging
import os
import sys
from datetime import timedelta
from datetime import timezone

def _load_local_env():
    """从 main.py 同目录读取 .env；已存在的系统环境变量优先。"""
    env_path = Path(__file__).resolve().parents[1] / ".env"
    if not env_path.is_file():
        return
    try:
        lines = env_path.read_text(encoding="utf-8-sig").splitlines()
    except OSError as exc:
        print("[WARN] 无法读取 .env：{}".format(exc), file=sys.stderr)
        return
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key or key in os.environ:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("\"", "'"):
            value = value[1:-1]
        os.environ[key] = value


_load_local_env()



# ============================================================
# 1. QQ 机器人配置：填写 QQ 机器人开放平台提供的值
# ============================================================
# 一份 .env 管理两个 QQ Bot。每个 Bot 使用自己独立的开放平台凭据。
VANILLA_APP_ID = os.getenv("VANILLA_APP_ID", "").strip()
VANILLA_APP_SECRET = os.getenv("VANILLA_APP_SECRET", "").strip()
CHOCOLA_APP_ID = os.getenv("CHOCOLA_APP_ID", "").strip()
CHOCOLA_APP_SECRET = os.getenv("CHOCOLA_APP_SECRET", "").strip()
# 可选：首次升级时可在 .env 中配置目标群 OpenID，避免等待第一条群消息来初始化。
# 两个 QQ 应用的 group_openid 可能不同，因此分别配置；后续会自动写入共享记忆文件。
VANILLA_GROUP_OPENID = os.getenv("VANILLA_GROUP_OPENID", "").strip()
CHOCOLA_GROUP_OPENID = os.getenv("CHOCOLA_GROUP_OPENID", "").strip()



# ============================================================
# 2. DeepSeek API 配置
# DeepSeek 使用 OpenAI 兼容的 Chat Completions 接口。
# ============================================================
# 每个 Bot 使用独立的 DeepSeek API Token；由各自子进程在启动时选择。
VANILLA_DEEPSEEK_API_KEY = os.getenv("VANILLA_DEEPSEEK_API_KEY", "").strip()
CHOCOLA_DEEPSEEK_API_KEY = os.getenv("CHOCOLA_DEEPSEEK_API_KEY", "").strip()


MODEL = os.getenv("MODEL", "deepseek-chat").strip()
API_PROVIDER = os.getenv("API_PROVIDER", "auto").strip().lower()
_default_base = "https://dashscope.aliyuncs.com/compatible-mode/v1" if MODEL.startswith("qwen-") else "https://api.deepseek.com"
API_BASE_URL = (os.getenv("API_BASE_URL") or os.getenv("DEEPSEEK_BASE_URL") or _default_base).strip().rstrip("/")
API_URL = API_BASE_URL if API_BASE_URL.endswith("/chat/completions") else API_BASE_URL + "/chat/completions"
ENABLE_THINKING = os.getenv("ENABLE_THINKING", "false").strip().lower() in {"1", "true", "yes", "on"}
CACHE_ENABLED = os.getenv("CACHE_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}
MEMORY_ENABLED = os.getenv("MEMORY_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}
MEMORY_API_KEY = os.getenv("MEMORY_API_KEY", "").strip()
MEMORY_MODEL = os.getenv("MEMORY_MODEL", "same").strip()
if MEMORY_MODEL in ("", "same"):
    MEMORY_MODEL = MODEL
MEMORY_API_BASE_URL = (os.getenv("MEMORY_API_BASE_URL") or API_BASE_URL).strip().rstrip("/")
MEMORY_API_PROVIDER = os.getenv("MEMORY_API_PROVIDER", "auto").strip().lower()


# ============================================================
# 4. 参数
# ============================================================
TEMPERATURE = 1.3
# 限制输出上限可减少生成很长答案的时间；复杂回答可能因此被截断。
MAX_COMPLETION_TOKENS = 1024
REQUEST_TIMEOUT_SECONDS = 60
# 留出余量，避免单条群消息过长
QQ_MAX_MESSAGE_LENGTH = 1200


def _read_int_env(name: str, default: int, minimum: int = 1) -> int:
    """安全读取整数环境变量；无效值回退到默认值。"""
    try:
        value = int(os.getenv(name, str(default)).strip())
    except (TypeError, ValueError):
        return default
    return max(minimum, value)


# 向 DeepSeek 发送的最近消息条数；JSON 中完整保存两个机器人的所有历史。
CONTEXT_HISTORY_LIMIT = _read_int_env("CONTEXT_HISTORY_LIMIT", 20, minimum=2)
PROJECT_DIR = Path(__file__).resolve().parents[1]
_context_file_setting = os.getenv(
    "CONTEXT_MEMORY_FILE", "data/group_context_memory.json"
).strip() or "data/group_context_memory.json"
CONTEXT_MEMORY_FILE = Path(_context_file_setting)
if not CONTEXT_MEMORY_FILE.is_absolute():
    CONTEXT_MEMORY_FILE = PROJECT_DIR / CONTEXT_MEMORY_FILE

# 两个机器人使用同一份全局历史，不再使用群 OpenID 分组或 GROUP_MEMORY_MAP。
# 注意：此模式会合并程序接收的所有群聊消息，适合私人单群部署。


# ============================================================
# 双猫娘生活状态系统参数
# 默认使用 UTC+8；可通过 LIFE_TIMEZONE_OFFSET_HOURS 调整。
# 每天 24:00（次日 00:00）夜间睡眠，白天仍会随机小睡。
# ============================================================
def _read_timezone_offset_hours():
    try:
        value = float(os.getenv("LIFE_TIMEZONE_OFFSET_HOURS", "8").strip())
        if not -12 <= value <= 14:
            raise ValueError
        return value
    except (TypeError, ValueError):
        logger_name = "qq_llama_bot"
        logging.getLogger(logger_name).warning(
            "LIFE_TIMEZONE_OFFSET_HOURS 无效，回退 UTC+8"
        )
        return 8.0


LIFE_TIMEZONE_OFFSET_HOURS = _read_timezone_offset_hours()
LIFE_TIMEZONE = timezone(timedelta(hours=LIFE_TIMEZONE_OFFSET_HOURS))
LIFE_BEDTIME_HOUR = 24
LIFE_BANTER_START_HOUR = 8  # 自动自主聊天最早允许启动的本地小时
LIFE_NIGHT_SLEEP_MIN_HOURS = 7
LIFE_NIGHT_SLEEP_MAX_HOURS = 9
LIFE_NAP_AWAKE_MIN_MINUTES = 45
LIFE_NAP_AWAKE_MAX_MINUTES = 120
LIFE_NAP_SLEEP_MIN_MINUTES = 15
LIFE_NAP_SLEEP_MAX_MINUTES = 45
LIFE_NIGHT_WAKE_OVERRIDE_MINUTES = 30
LIFE_OWNER_AWAY_SECONDS = 30 * 60
LIFE_SCHEDULER_INTERVAL_SECONDS = 2
LIFE_BANTER_CHANCE_PER_MINUTE = 0.05
LIFE_BANTER_TURN_MIN_SECONDS = 3
LIFE_BANTER_TURN_MAX_SECONDS = 6
LIFE_BANTER_COOLDOWN_MIN_SECONDS = 30 * 60
LIFE_BANTER_COOLDOWN_MAX_SECONDS = 60 * 60
LIFE_BANTER_CLAIM_LEASE_SECONDS = 180
LIFE_BANTER_MAX_RETRIES = 2
LIFE_BANTER_ACTIVE_POLL_SECONDS = 1


RANDOM_TOPIC_POOL_FILE = PROJECT_DIR / "config" / "random_topics.json"
RANDOM_CHAT_CONFIG_FILE = PROJECT_DIR / "config" / "random_chat_config.json"


MEMORY_DATABASE_FILE = PROJECT_DIR / (os.getenv("MEMORY_DATABASE_FILE") or "data/memory_bank.sqlite3")
MEMORY_EXTRACT_BATCH_SIZE = _read_int_env("MEMORY_EXTRACT_BATCH_SIZE", 30)
MEMORY_RETRIEVAL_LIMIT = min(5, _read_int_env("MEMORY_RETRIEVAL_LIMIT", 5))
