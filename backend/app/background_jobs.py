"""
In-process periodic jobs, started/stopped by app/main.py's lifespan
(Phase 1 — no Redis, no separate worker service).

  - Activation-email outbox sweep, every SWEEP_INTERVAL_SECONDS.
  - Abandoned-signup cleanup and stale auth-record pruning (expired or
    revoked sessions, trusted devices, reset tokens), at most once per
    CLEANUP_INTERVAL_SECONDS.

Safe with any number of app instances/workers running this loop at once:
the outbox claims rows with an atomic conditional UPDATE and every send
carries a stable Resend idempotency key; the cleanup's deletes are
conditional too. More loops only means more polling, never a duplicate
send or an unsafe delete.

The blocking database/HTTP work runs in a worker thread
(asyncio.to_thread) so it never stalls the event loop serving requests.
Every iteration's exceptions are caught and logged — one bad iteration
can never kill the loop. On shutdown the loop stops promptly; a send
already in flight in its thread is not interrupted, and if the process
exits mid-send the row's lease simply expires and the next sweep (on any
instance) recovers it, with the idempotency key preventing a duplicate.
"""

import asyncio
import logging
import time

from .account_provisioning import SWEEP_INTERVAL_SECONDS, run_activation_outbox_sweep
from .sessions import prune_stale_auth_records
from .signup_cleanup import cleanup_abandoned_signups

logger = logging.getLogger(__name__)

CLEANUP_INTERVAL_SECONDS = 3600
SHUTDOWN_GRACE_SECONDS = 10


async def run_background_jobs(stop_event: asyncio.Event, interval_seconds: float = SWEEP_INTERVAL_SECONDS) -> None:
    last_cleanup = None
    while not stop_event.is_set():
        try:
            await asyncio.to_thread(run_activation_outbox_sweep)
        except Exception:
            logger.exception("Activation outbox sweep iteration failed")

        now = time.monotonic()
        if last_cleanup is None or now - last_cleanup >= CLEANUP_INTERVAL_SECONDS:
            last_cleanup = now
            try:
                await asyncio.to_thread(cleanup_abandoned_signups)
            except Exception:
                logger.exception("Abandoned-signup cleanup iteration failed")
            try:
                await asyncio.to_thread(prune_stale_auth_records)
            except Exception:
                logger.exception("Stale auth-record pruning iteration failed")

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
        except asyncio.TimeoutError:
            pass


async def stop_background_jobs(task: asyncio.Task, stop_event: asyncio.Event) -> None:
    stop_event.set()
    try:
        await asyncio.wait_for(task, timeout=SHUTDOWN_GRACE_SECONDS)
    except asyncio.TimeoutError:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
