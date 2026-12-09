# -*- coding: utf-8 -*-
import asyncio
from modules.random_chat import build_time_context
from modules.random_chat import load_random_chat_config
from modules.random_chat import load_topic_pool
from modules.random_chat.state import get_life_banter_trigger
import random
from modules import runtime, settings
from modules import memory as shared_memory
import time
from modules.logger import logger
from modules.settings import LIFE_BANTER_CHANCE_PER_MINUTE, LIFE_BANTER_ACTIVE_POLL_SECONDS, LIFE_BEDTIME_HOUR, LIFE_SCHEDULER_INTERVAL_SECONDS, LIFE_TIMEZONE, LIFE_TIMEZONE_OFFSET_HOURS, RANDOM_CHAT_CONFIG_FILE, RANDOM_TOPIC_POOL_FILE

class LifeSchedulerMixin:
    async def _life_scheduler_loop(self):
        """每个 Bot 进程独立运行；自主聊天先于随机小睡，并可唤醒 nap。"""
        logger.info("生活状态调度器启动 | bot=%s | timezone=UTC%+.1f | bedtime=%02d:00",
                    runtime.BOT_NAME, LIFE_TIMEZONE_OFFSET_HOURS, LIFE_BEDTIME_HOUR)
        while True:
            now = time.time()
            active_banter = False
            try:
                await asyncio.to_thread(shared_memory.context_memory.heartbeat_life_session, runtime.BOT_NAME, now)
                snapshot = await asyncio.to_thread(shared_memory.context_memory.get_life_snapshot)

                # /r 的排队请求优先于普通随机启动；自动启动仍按主人离开时长和概率执行。
                if self._last_group_api is not None and self._last_group_openid:
                    pending_request = snapshot.get("manual_banter_pending")
                    manual_pending = bool(pending_request)
                    life_trigger = None if manual_pending else get_life_banter_trigger(snapshot, now)
                    if manual_pending or not snapshot.get("banter", {}).get("active"):
                        try:
                            initiator = random.choice(("香子兰", "巧克力"))
                            roll = random.random()
                            # Failed automatic rolls cannot start a conversation.
                            # Avoid loading, copying and validating the topic pool
                            # on those ticks. Manual /r always follows the full path.
                            if manual_pending or life_trigger or roll < LIFE_BANTER_CHANCE_PER_MINUTE * (LIFE_SCHEDULER_INTERVAL_SECONDS / 60.0):
                                topic_pool = None if isinstance(pending_request, str) else await asyncio.to_thread(load_topic_pool, RANDOM_TOPIC_POOL_FILE)
                                topic_config = await asyncio.to_thread(load_random_chat_config, RANDOM_CHAT_CONFIG_FILE)
                                time_context = build_time_context(now, LIFE_TIMEZONE)
                                await asyncio.to_thread(
                                    shared_memory.context_memory.maybe_start_banter,
                                    now, roll, initiator,
                                    topic_pool, topic_config, time_context, manual_pending,
                                    life_trigger=life_trigger,
                                )
                        except Exception:
                            # 话题配置损坏不能阻断原有睡眠/心跳维护。
                            logger.exception("V2.1 话题池或配置加载失败，本轮不启动自主聊天")

                # tick 在选题/启动之后执行：活跃 banter 会阻止 nap；若已有 nap 则在 tick 中唤醒。
                event = await asyncio.to_thread(shared_memory.context_memory.tick_bot_sleep, runtime.BOT_NAME, now)
                if event:
                    logger.info("猫娘作息状态变化 | bot=%s | event=%s", runtime.BOT_NAME, event)

                # The actual claim occurs inside the same reply slot as generation and sending.
                # Avoid waiting for the shared gate on every idle scheduler tick.
                pending = (await asyncio.to_thread(shared_memory.context_memory.get_life_snapshot)).get("banter", {})
                if (pending.get("active") and pending.get("next_bot") == runtime.BOT_NAME
                        and time.time() >= pending.get("next_turn_at", 0)):
                    await self._run_autonomous_banter_turn()

                latest = await asyncio.to_thread(shared_memory.context_memory.get_life_snapshot)
                active_banter = bool(latest.get("banter", {}).get("active"))
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("生活状态调度循环异常 | bot=%s", runtime.BOT_NAME)
            # 空闲时每2秒检查；聊天进行中缩短到1秒，兼顾3～6秒额外发言等待和低开销。
            await asyncio.sleep(
                LIFE_BANTER_ACTIVE_POLL_SECONDS if active_banter else LIFE_SCHEDULER_INTERVAL_SECONDS
            )

