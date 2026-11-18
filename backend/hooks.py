"""Lifecycle hooks for the Kiro Crew 'virtual-product-animator' app.

``on_startup`` keeps the ctx and starts ONE background loop that runs the
dispatcher every ``TICK_SECS``. ``on_shutdown`` cancels it. Every DB call runs
off the event loop on a connection opened and closed in the worker thread.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from .db import get_db, init_db

logger = logging.getLogger("kirocrew.app.virtual-product-animator.hooks")

TICK_SECS = 60

_CTX: Any = None
_TASK: asyncio.Task | None = None


def get_app_ctx() -> Any:
    return _CTX


def tick() -> dict:
    from .dispatcher import run_once

    init_db()
    conn = get_db()
    try:
        counts = run_once(conn)
        conn.commit()
        return counts
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


async def _loop() -> None:
    while True:
        try:
            counts = await asyncio.to_thread(tick)
            if any(counts.get(k) for k in ("sent", "dry", "skipped", "moved", "failed")):
                logger.info("vpa dispatcher: %s", counts)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("vpa dispatcher: tick failed")
        await asyncio.sleep(TICK_SECS)


async def on_startup(ctx: Any) -> None:
    global _CTX, _TASK
    _CTX = ctx
    if _TASK is not None and not _TASK.done():
        return
    _TASK = asyncio.create_task(_loop(), name="vpa-dispatcher")


async def on_shutdown(ctx: Any) -> None:
    global _CTX, _TASK
    task, _TASK = _TASK, None
    _CTX = None
    if task is None or task.done():
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
