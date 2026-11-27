"""Unified dual-lane background runtime with snooze wake, WAL hygiene, off-host backup & dead-man switch."""
from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any

import aiohttp
from loguru import logger

from app.core.config import get_settings
from app.core.telemetry import detect_scrape_anomalies, log_structured
from app.db import JobDatabase
from app.db.backup import create_verified_snapshot, prune_retention, push_offhost_telegram_backup
from app.services.jd_enricher import JDEnricher
from app.services.link_verifier import SmartLinkVerifier
from app.services.outbox import OutboxRelay


async def ping_heartbeat(url: str | None = None) -> bool:
    """Ping external dead-man's switch (e.g., Healthchecks.io) after healthy scrape completion."""
    target = (url or get_settings().heartbeat_ping_url or "").strip()
    if not target or not target.startswith(("http://", "https://")):
        return False
    try:
        async with aiohttp.ClientSession() as sess:
            async with sess.get(target, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                return resp.status < 400
    except Exception as exc:
        log_structured("debug", "heartbeat_ping_failed", error=str(exc))
        return False


class UnifiedBackgroundRuntime:
    """Runs fast/slow scrape lanes, snooze resurrection, JD FSM enrichment, outbox/canary, verify, backup & hygiene."""

    def __init__(
        self,
        db: JobDatabase,
        writer: Any,
        outbox_relay: OutboxRelay,
        *,
        config_path: str = "config.yaml",
        notifier: Any = None,
        fast_scrape_callback: Callable[[], Awaitable[None]] | None = None,
        slow_scrape_callback: Callable[[], Awaitable[None]] | None = None,
        scrape_callback: Callable[[], Awaitable[None]] | None = None,
        verify_lock: asyncio.Lock | None = None,
    ):
        self.db = db
        self.writer = writer
        self.outbox_relay = outbox_relay
        self.config_path = config_path
        self.notifier = notifier
        self.fast_scrape_callback = fast_scrape_callback or scrape_callback
        self.slow_scrape_callback = slow_scrape_callback
        self._verify_lock = verify_lock or asyncio.Lock()

        self.running = False
        self.fast_interval_hours = 2
        self.slow_interval_hours = 4
        self.last_scheduled_run: str | None = None
        self.next_scheduled_run: str | None = None
        self.last_slow_run: str | None = None
        self.last_verify_at: str | None = None
        self.last_jd_enrich: dict[str, int] = {}
        self.last_backup_path: str | None = None
        self.last_hygiene_at: str | None = None
        self._tasks: list[asyncio.Task[Any]] = []

    def start(self, interval_hours: int = 2, slow_interval_hours: int = 4) -> None:
        if self.running:
            return
        self.running = True
        self.fast_interval_hours = max(1, interval_hours)
        self.slow_interval_hours = max(2, slow_interval_hours)
        self.next_scheduled_run = (datetime.now(timezone.utc) + timedelta(hours=self.fast_interval_hours)).isoformat()
        self._tasks = [
            asyncio.create_task(self._fast_scrape_loop(), name="runtime-fast-lane"),
            asyncio.create_task(self._slow_scrape_loop(), name="runtime-slow-lane"),
            asyncio.create_task(self._snooze_wake_loop(), name="runtime-snooze-wake"),
            asyncio.create_task(self._verify_loop(), name="runtime-verify-loop"),
            asyncio.create_task(self._backup_and_hygiene_loop(), name="runtime-backup-hygiene"),
        ]

    async def stop(self) -> None:
        self.running = False
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await t
        self._tasks.clear()

    async def run_post_scrape_pipeline(self, keywords: list[str] | None = None) -> dict[str, Any]:
        """Run JD FSM enrichment, snooze wake, lifecycle purge, outbox relay, 24h canary, and dead-man ping."""
        enricher = JDEnricher(self.db, keywords=keywords or [], writer=self.writer)
        enrich_stats = await enricher.enrich_pending(limit=25, concurrency=4)
        self.last_jd_enrich = {
            "attempted": enrich_stats.attempted,
            "enriched": enrich_stats.enriched,
            "skipped": enrich_stats.skipped,
            "failed": enrich_stats.failed,
        }

        try:
            await self.writer.execute(lambda: self.db.wake_expired_snoozes())
            await self.writer.execute(lambda: self.db.purge_expired_and_experienced_jobs(max_days=14))
        except Exception as exc:
            log_structured("error", "lifecycle_purge_failed", error=str(exc))

        await self.outbox_relay.drain_once(batch_size=100)

        canaries_sent = 0
        try:
            runs = await asyncio.to_thread(self.db.get_scrape_history, 250)
            anomalies = detect_scrape_anomalies(runs)
            if anomalies:
                unthrottled = await self.writer.execute(
                    lambda: self.db.filter_unthrottled_anomalies(anomalies, cooldown_hours=24)
                )
                if unthrottled and self.notifier is not None:
                    ok = await self.notifier.send_operational_anomaly(unthrottled)
                    if ok:
                        canaries_sent = len(unthrottled)
        except Exception as exc:
            log_structured("error", "canary_check_failed", error=str(exc))

        await ping_heartbeat()
        return {"jd_enrich": self.last_jd_enrich, "canaries_sent": canaries_sent}

    async def verify_stale_links(self, limit: int = 40) -> dict[str, int]:
        async with self._verify_lock:
            rows = await asyncio.to_thread(self.db.get_stale_links_for_verification, limit)
            if not rows:
                self.last_verify_at = datetime.now(timezone.utc).isoformat()
                return {"checked": 0, "alive": 0, "dead": 0, "inconclusive": 0}
            verifier = SmartLinkVerifier(concurrency=8, timeout_seconds=7.0)
            results = await verifier.verify_batch(rows)
            summary = await self.writer.execute(lambda: self.db.apply_link_verification_results(results))
            self.last_verify_at = datetime.now(timezone.utc).isoformat()
            return summary

    async def _fast_scrape_loop(self) -> None:
        while self.running:
            try:
                await asyncio.sleep(self.fast_interval_hours * 3600)
                if not self.running:
                    break
                if self.fast_scrape_callback is not None:
                    await self.fast_scrape_callback()
                self.last_scheduled_run = datetime.now(timezone.utc).isoformat()
                self.next_scheduled_run = (datetime.now(timezone.utc) + timedelta(hours=self.fast_interval_hours)).isoformat()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(f"Fast scrape lane error: {exc}")
                await asyncio.sleep(300)

    async def _slow_scrape_loop(self) -> None:
        while self.running:
            try:
                await asyncio.sleep(self.slow_interval_hours * 3600)
                if not self.running:
                    break
                if self.slow_scrape_callback is not None:
                    await self.slow_scrape_callback()
                self.last_slow_run = datetime.now(timezone.utc).isoformat()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(f"Slow scrape lane error: {exc}")
                await asyncio.sleep(600)

    async def _snooze_wake_loop(self) -> None:
        while self.running:
            try:
                await asyncio.sleep(3600)
                if not self.running:
                    break
                woken = await self.writer.execute(lambda: self.db.wake_expired_snoozes())
                if woken > 0:
                    logger.info(f"Self-healing snooze sweep restored {woken} jobs to inbox")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(f"Snooze sweep error: {exc}")
                await asyncio.sleep(300)

    async def _verify_loop(self) -> None:
        while self.running:
            try:
                await asyncio.sleep(6 * 3600)
                if not self.running:
                    break
                await self.verify_stale_links(limit=40)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(f"Link verification loop error: {exc}")
                await asyncio.sleep(600)

    async def _backup_and_hygiene_loop(self) -> None:
        day_tick = 0
        while self.running:
            try:
                await asyncio.sleep(24 * 3600)
                if not self.running:
                    break
                snap = await asyncio.to_thread(create_verified_snapshot, self.db.db_path)
                await push_offhost_telegram_backup(snap)
                self.last_backup_path = str(snap)

                day_tick += 1
                if day_tick >= 7:
                    day_tick = 0
                    await asyncio.to_thread(prune_retention, self.db.db_path, 90, 14)
                    await self.writer.execute(lambda: self.db.checkpoint_and_vacuum())
                    self.last_hygiene_at = datetime.now(timezone.utc).isoformat()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(f"Backup & hygiene loop error: {exc}")
                await asyncio.sleep(3600)

    def get_status(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "interval_hours": self.fast_interval_hours,
            "slow_interval_hours": self.slow_interval_hours,
            "last_scheduled_run": self.last_scheduled_run,
            "next_scheduled_run": self.next_scheduled_run,
            "last_slow_run": self.last_slow_run,
            "last_jd_enrich": self.last_jd_enrich,
            "last_verify_at": self.last_verify_at,
            "last_backup_path": self.last_backup_path,
            "last_hygiene_at": self.last_hygiene_at,
        }
