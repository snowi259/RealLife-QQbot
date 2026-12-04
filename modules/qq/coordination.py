# -*- coding: utf-8 -*-
"""One logical reply owns the local and cross-process gates until delivery/commit ends."""
import asyncio
from contextlib import asynccontextmanager
import time
import hashlib
import json

from modules import memory as shared_memory, runtime
from modules.logger import logger


@asynccontextmanager
async def reply_slot(client, *, group, context, current=None):
    # Same acquisition order for group, private, commands, autonomous and reconnect.
    # Never hold a history-file lock while waiting for a reply slot.
    async with shared_memory.context_memory.lock_for():
        if current is not None and not current():
            yield False
            return
        gate = getattr(client, '_shared_reply_gate', None) if group else None
        if gate is None:
            yield True
            return
        started = time.monotonic()
        while not gate.acquire(False):
            if current is not None and not current():
                logger.info('已淘汰过期的跨进程排队回复 | bot=%s | context=%s', runtime.BOT_NAME, context)
                yield False
                return
            await asyncio.sleep(0.05)
        try:
            if current is not None and not current():
                yield False
                return
            logger.info('已获得双 Bot 群聊回复协调锁 | bot=%s | context=%s | waited=%.2fs',
                        runtime.BOT_NAME, context, time.monotonic() - started)
            yield True
        finally:
            gate.release()


async def finish_inflight(coro):
    """Drain an in-flight generation or delivery operation before releasing the gate.

    A shield alone would release the surrounding gate while its child task still runs.
    Keep waiting even after repeated cancellation, then propagate cancellation to the caller.
    This cannot protect against process termination or an unknown remote delivery result.
    """
    task = asyncio.create_task(coro)
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            if task.cancelled():
                raise
            cancelled = True
            # Loop once more even if done; a late child error must not turn a
            # cancelled generation into a new outbound error reply.
        except Exception as exc:
            if cancelled:
                logger.exception("已取消的任务在结束前发生异常；保留取消状态")
                raise asyncio.CancelledError from exc
            raise
    if cancelled:
        raise asyncio.CancelledError
    return result


def _question_digest(text):
    # Match the existing same-question normalization, never compare app-local IDs.
    from modules.deepseek import _normalize_same_question
    return hashlib.sha256(_normalize_same_question(text).encode('utf-8')).hexdigest()


def mark_failed_group_reply(client, text, *, started_at):
    """Publish a terminal failure under the group gate, even if JSON writes failed."""
    marker = getattr(client, '_shared_reply_failure', None)
    if marker is None:
        return
    marker.value = json.dumps({
        'q': _question_digest(text), 'bot': runtime.BOT_NAME,
        'start': started_at, 'end': time.time(),
    }, ensure_ascii=True, separators=(',', ':')).encode('ascii')


def failed_group_reply_pending(client, text, *, received_at):
    """Only block an overlapping, matching request from the other Bot.

    A newly received message after the failure is allowed. App-local message IDs
    are not a common event identity, so use the existing conservative text/time rule.
    The marker is shared in memory and accessed exclusively under the reply gate.
    """
    marker = getattr(client, '_shared_reply_failure', None)
    if marker is None or not marker.value:
        return False
    try:
        row = json.loads(marker.value)
        return (row['bot'] != runtime.BOT_NAME and row['q'] == _question_digest(text)
                and row['start'] - 30 <= received_at <= row['end'])
    except (ValueError, TypeError, KeyError):
        logger.exception('群聊失败轮次标记无法解析，拒绝本次回复以避免错序')
        return True
