"""Legacy maintenance entry point: no persistent queue remains to reset."""
from modules.logger import logger


def main():
    logger.info('已取消历史世代；每次正常启动自动创建新的待提取队列，无需手动重置。')
    return 0
