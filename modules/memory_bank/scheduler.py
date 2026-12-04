"""Independent single-writer process; a fresh in-memory batch queue per launch."""
from itertools import islice
from collections import deque
from modules import settings
from modules.logger import logger
from modules.memory_bank import storage
from modules.memory_bank.extractor import extract_batch
from modules.memory_bank.conflicts import related_candidates


def process_batch(batch):
    with storage.connection() as db:
        db.execute('BEGIN')
        start = storage.next_evidence_index(db)
        prior = storage.summary(db)
        related = related_candidates(db, batch, previous_summary=prior)
    # No JSON/SQLite lock is held across the separate memory API request.
    new_summary, memories = extract_batch(start, batch, prior, related)
    with storage.connection(write=True) as db:
        db.execute('BEGIN IMMEDIATE')
        stats = storage.save_batch(db, start, batch, memories, new_summary)
    logger.info('记忆批次提交成功 | records=%s | memories=%s | conflict_review=%s | confirmed_updates=%s | updated=%s | deleted=%s',
                len(batch), len(memories), stats['review'], stats['confirmed'], stats['updated'], stats['deleted'])


def run_memory_worker(start_count, wakeup, stop):
    """Only messages appended since this launch enter this transient FIFO.

    The JSON is atomically replaced by chat; reading a committed snapshot is safe
    without holding the chat lock. This local read offset is never persisted.
    """
    from modules import runtime
    runtime.BOT_NAME = '记忆库'
    pending = deque()
    offset = start_count
    size = settings.MEMORY_EXTRACT_BATCH_SIZE
    failures = 0
    logger.info('独立记忆进程启动 | 本次启动历史基准=%s | batch_size=%s',offset,size)
    while not stop.is_set():
        try:
            if len(pending) < size:
                # Clear before reading, so writes during a read/extraction trigger another scan.
                wakeup.clear()
                history = storage.archive_records(storage.read_archive(settings.CONTEXT_MEMORY_FILE))
                if len(history) < offset:
                    # Never mix an unexpectedly replaced live archive with pending records.
                    logger.warning('运行期间聊天历史缩短；清空当前待提取队列 | old=%s | new=%s',offset,len(history))
                    pending.clear()
                    offset = len(history)
                pending.extend(history[offset:])
                offset = len(history)
            if len(pending) < size:
                # Event normally wakes us immediately; timeout also covers a missed notification.
                wakeup.wait(5)
                continue
            batch = list(islice(pending, size))
            process_batch(batch)
            for _ in range(size):
                pending.popleft()
            failures = 0
        except Exception as exc:
            failures += 1
            delay = min(300, 15 * 2 ** min(failures-1,5))
            logger.warning('记忆整理失败；本批保留并重试 | attempt=%s | error_type=%s | 正常聊天继续',failures,type(exc).__name__)
            stop.wait(delay)
    logger.info('独立记忆进程停止；未提交队列丢弃 | pending=%s',len(pending))
