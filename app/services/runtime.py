"""Unified in-process background runtime replacing standalone scheduler.py."""
from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from loguru import logger

from app.core.telemetry import detect_scrape_anomalies, log_structured
from app.db.backup import create_verified_snapshot, prune_retention
from app.services.jd_enricher import JDEnricher
from app.services.link_verifier import SmartLinkVerifier
from app.services.outbox import OutboxRelay
from database import JobDatabase


class UnifiedBackgroundRuntime:
    """Runs periodic scrape, JD enrichment, outbox/canary alerts, link verification, and verified backups inside aiohttp."""

    def __init__(
        self,
        db: JobDatabase,
        writer: Any,
        outbox_relay: OutboxRelay,
        *,
        config_path: str = "config.yaml",
        notifier: Any = None,
        scrape_callback: Callable[[], Awaitable[None]] | None = None,
        verify_lock: asyncio.Lock | None = None,
    ):
        self.db = db
        self.writer = writer
        self.outbox_relay = outbox_relay
        self.config_path = config_path
        self.notifier = notifier
        self.scrape_callback = scrape_callback
        self._verify_lock = verify_lock or asyncio.Lock()

        self.running = False
        self.interval_hours = 4
        self.last_scheduled_run: str | None = None
        self.next_scheduled_run: str | None = None
        self.last_verify_at: str | None = None
        self.last_jd_enrich: dict[str, int] = {}
        self.last_backup_path: str | None = None
        self._tasks: list[asyncio.Task[Any]] = []

    def start(self, interval_hours: int = 4) -> None:
        if self.running:
            return
        self.running = True
        self.interval_hours = max(1, interval_hours)
        self.next_scheduled_run = (datetime.now(timezone.utc) + timedelta(hours=self.interval_hours)).isoformat()
        self._tasks = [
            asyncio.create_task(self._scrape_loop(), name="runtime-scrape-loop"),
            asyncio.create_task(self._verify_loop(), name="runtime-verify-loop"),
            asyncio.create_task(self._backup_loop(), name="runtime-backup-loop"),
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
        """Run JD enrichment, lifecycle pruning, outbox relay, and 24h-throttled Telegram canary check."""
        enricher = JDEnricher(self.db, keywords=keywords or [], writer=self.writer)
        enrich_stats = await enricher.enrich_pending(limit=25, concurrency=4)
        self.last_jd_enrich = {
            "attempted": enrich_stats.attempted,
            "enriched": enrich_stats.enriched,
            "skipped": enrich_stats.skipped,
            "failed": enrich_stats.failed,
        }

        try:
            await self.writer.execute(lambda: self.db.purge_expired_and_experienced_jobs(max_days=14))
        except Exception as exc:
            log_structured("error", "lifecycle_purge_failed", error=str(exc))

        await self.outbox_relay.drain_once(batch_size=100)

        # Canary health check -> throttled 24h per source
        canaries_sent = 0
        try:
            runs = await asyncio.to_thread(self.db.get_scrape_history, 200)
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

        return {"jd_enrich": self.last_jd_enrich, "canaries_sent": canaries_sent}

    async def verify_stale_links(self, limit: int = 40) -> dict[str, int]:
        """Verify oldest unchecked & Kanban application links incrementally."""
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

    async def _scrape_loop(self) -> None:
        while self.running:
            try:
                await asyncio.sleep(self.interval_hours * 3600)
                if not self.running:
                    break
                if self.scrape_callback is not None:
                    await self.scrape_callback()
                self.last_scheduled_run = datetime.now(timezone.utc).isoformat()
                self.next_scheduled_run = (datetime.now(timezone.utc) + timedelta(hours=self.interval_hours)).isoformat()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(f"Scheduled scrape loop error: {exc}")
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

    async def _backup_loop(self) -> None:
        while self.running:
            try:
                await asyncio.sleep(24 * 3600)
                if not self.running:
                    break
                snap = await asyncio.to_thread(create_verified_snapshot, self.db.db_path)
                await asyncio.to_thread(prune_retention, self.db.db_path)
                self.last_backup_path = str(snap)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(f"Backup loop error: {exc}")
                await asyncio.sleep(3600)

    def get_status(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "interval_hours": self.interval_hours,
            "last_scheduled_run": self.last_scheduled_run,
            "next_scheduled_run": self.next_scheduled_run,
            "last_jd_enrich": self.last_jd_enrich,
            "last_verify_at": self.last_verify_at,
            "last_backup_path": self.last_backup_path,
        }
