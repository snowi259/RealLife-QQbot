"""Manual maintenance entry point; lifecycle runs in the existing memory worker."""
from modules.memory_bank.storage import run_lifecycle_maintenance
from modules.logger import logger


def main():
    result = run_lifecycle_maintenance()
    logger.info('原子记忆生命周期维护完成 | %s', result)
    return 0
