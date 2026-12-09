"""Independent single-writer worker. The committed archive offset survives restarts."""
import time

from modules import settings
from modules.logger import logger
from modules.memory_bank import storage
from modules.memory_bank.extractor import extract_batch, consolidate_summary, SUMMARY_LIMIT
from modules.memory_bank.retrieval import related_candidates


def summary_snapshot(db, memory_id):
    """A coherent full event snapshot, safe for use outside the write lock."""
    row = db.execute(
        "SELECT m.id,m.category,m.scope,m.content,m.event_status,m.updated_at,m.participants,"
        "t.event_date,t.evidence_type FROM memories m LEFT JOIN memory_temporal t ON t.memory_id=m.id "
        "WHERE m.id=? AND m.status='active'", (memory_id,)).fetchone()
    if not row:
        return None
    atoms = [dict(r) for r in db.execute(
        "SELECT id,atom_type,content,entities,metadata,status,review_required FROM memory_atoms "
        "WHERE parent_memory_id=? ORDER BY id", (memory_id,))]
    if not atoms or any(a['status'] not in ('active','dormant') or a['review_required'] for a in atoms):
        # Mixed trusted/retired/review events use the existing safe atom-only
        # route. Do not ask a model to rewrite possibly contaminated old prose.
        return None
    return dict(row, atoms=atoms)


def compact_event(memory_id, *, force=False, apply=True):
    with storage.connection() as db:
        db.execute('BEGIN')
        snapshot = summary_snapshot(db, memory_id)
    if snapshot is None:
        return {'status': 'skipped_unsafe_or_missing'}
    original = snapshot['content']
    if not force and max(len(original), sum(len(a['content']) + 1 for a in snapshot['atoms'])) <= SUMMARY_LIMIT:
        return {'status': 'skipped_small'}
    compact = consolidate_summary(snapshot)
    result = {'status': 'preview', 'before_chars': len(original), 'after_chars': len(compact),
              'atoms': len(snapshot['atoms']), 'summary': compact}
    if not apply:
        return result
    with storage.connection(write=True) as db:
        db.execute('BEGIN IMMEDIATE')
        if summary_snapshot(db, memory_id) != snapshot:
            result['status'] = 'skipped_changed'
        elif compact == original:
            result['status'] = 'unchanged'
        else:
            changed = db.execute("UPDATE OR IGNORE memories SET content=? WHERE id=? AND content=? AND status='active'",
                                 (compact, memory_id, original)).rowcount
            if changed:
                storage.index_memory(db, memory_id)
            result['status'] = 'updated' if changed else 'skipped_conflict'
    logger.info('事件摘要综合完成 | memory_id=%s | status=%s | before=%s | after=%s | atoms=%s',
                memory_id, result['status'], len(original), len(compact), len(snapshot['atoms']))
    return result


def process_batch(batch, recent=(), *, checkpoint, next_checkpoint):
    with storage.connection() as db:
        db.execute('BEGIN')
        start = storage.next_evidence_index(db)
        if storage.read_history_cursor(db) != checkpoint:
            raise RuntimeError('历史处理位置已改变')
        related = related_candidates(db, batch, limit=5, recent=recent)
    # No SQLite lock is held during the API request.
    events = extract_batch(start, batch, related)
    summary_jobs = {}
    with storage.connection(write=True) as db:
        db.execute('BEGIN IMMEDIATE')
        stats = storage.save_batch(db, start, batch, events, summary_jobs=summary_jobs)
        if next_checkpoint['position'] - checkpoint['position'] != len(batch):
            raise ValueError('批次大小与历史位置不一致')
        storage.advance_history_cursor(db, checkpoint, next_checkpoint)
    logger.info(
        '原子记忆批次提交成功 | records=%s | cursor=%s | events_added=%s | events_updated=%s | atoms_added=%s | atoms_reinforced=%s | atoms_superseded=%s',
        len(batch), next_checkpoint['position'],
        stats['events_added'], stats['events_updated'], stats['atoms_added'],
        stats['atoms_reinforced'], stats['atoms_superseded'],
    )

    # Commit evidence and cursor first; no network request holds a SQLite write lock.
    # Reinforcement-only batches do not re-compress an unchanged large event.
    for memory_id in sorted(summary_jobs):
        try:
            compact_event(memory_id, force=summary_jobs[memory_id])
        except Exception:
            logger.exception('事件摘要综合未完成；保留安全旧摘要、新原子及已提交游标 | memory_id=%s', memory_id)


def process_next(start_count, size, idle_cache=None):
    """Drain all pre-launch records (including a short tail), then full live batches."""
    with storage.connection() as db:
        checkpoint = storage.read_history_cursor(db)
    signature = storage.file_signature(settings.CONTEXT_MEMORY_FILE)
    # Only cache a confirmed insufficient batch, never a processed batch.
    # Still read the durable SQLite cursor on every check.
    if (idle_cache is not None and signature is not None
            and idle_cache.get('key') == (signature, checkpoint, start_count, size)):
        return False
    if idle_cache is not None:
        idle_cache.clear()
    payload = storage.read_archive(settings.CONTEXT_MEMORY_FILE)
    history = storage.archive_records(payload)
    identity = storage.verify_history_cursor(checkpoint, payload, history)
    offset = checkpoint['position']
    if len(history) < start_count:
        raise RuntimeError('聊天档案较启动时缩短')
    if offset < start_count:
        end = min(offset + size, start_count)
    elif len(history) - offset >= size:
        end = offset + size
    else:
        if (idle_cache is not None and signature is not None
                and signature == storage.file_signature(settings.CONTEXT_MEMORY_FILE)):
            idle_cache['key'] = (signature, checkpoint, start_count, size)
        return False
    next_checkpoint = storage.history_checkpoint(identity, history, end)
    process_batch(history[offset:end], recent=[r['content'] for r in history[max(0, offset-4):offset]],
                  checkpoint=checkpoint, next_checkpoint=next_checkpoint)
    return True


def run_memory_worker(start_count, wakeup, stop):
    from modules import runtime
    runtime.BOT_NAME = '记忆库'
    size = max(1, settings.MEMORY_EXTRACT_BATCH_SIZE)
    failures = 0
    next_maintenance = 0.0
    idle_cache = {}
    logger.info('原子记忆进程启动 | 本次启动历史总数=%s | batch_size=%s | 启动时补齐未完成批次', start_count, size)
    while not stop.is_set():
        try:
            now = time.time()
            if now >= next_maintenance:
                stats = storage.run_lifecycle_maintenance()
                logger.info('记忆生命周期维护完成 | %s', stats)
                next_maintenance = now + 86400
            wakeup.clear()
            if not process_next(start_count, size, idle_cache):
                wakeup.wait(5)
            failures = 0
        except Exception as exc:
            failures += 1
            delay = min(3600, 15 * 2 ** min(failures - 1, 8))
            logger.exception('原子记忆整理失败；已提交游标不变，下次重试 | attempt=%s | error_type=%s | error=%s | retry_seconds=%s | 正常聊天继续', failures, type(exc).__name__, exc, delay)
            stop.wait(delay)
    logger.info('独立记忆进程停止；未提交历史将在下次启动补齐')


if __name__ == '__main__':
    import argparse
    import json
    parser = argparse.ArgumentParser(description='单个事件摘要综合；默认只预览，不写数据库')
    parser.add_argument('--compact-event', required=True, type=int)
    parser.add_argument('--apply', action='store_true', help='明确允许写入摘要和事件索引')
    args = parser.parse_args()
    print(json.dumps(compact_event(args.compact_event, force=True, apply=args.apply), ensure_ascii=False, indent=2))
