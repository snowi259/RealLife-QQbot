import hashlib
from modules.logger import logger


def log_prefix(prefix, actor, context):
    raw = prefix.encode('utf-8')
    logger.info('稳定提示前缀 | bot=%s | context=%s | sha256=%s | bytes=%s', actor, context, hashlib.sha256(raw).hexdigest()[:16], len(raw))
