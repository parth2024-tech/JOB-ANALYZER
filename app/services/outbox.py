"""Transactional outbox relay enforcing canonical company mute, triage, and cold-start checks before Telegram dispatch."""
from __future__ import annotations

import asyncio
import json
from typing import Any

from loguru import logger

from app.core.events import EventBus
from app.db import JobDatabase
from app.domain.eligibility import is_company_muted


class OutboxRelay:
    """Drains outbox_events via single-writer DB updates and pushes to EventBus / Notifier."""

    def __init__(self, db: JobDatabase, event_bus: EventBus, notifier: Any = None, writer: Any = None):
        self.db = db
        self.event_bus = event_bus
        self.notifier = notifier
        self.writer = writer

    async def _write(self, fn):
        if self.writer is not None:
            return await self.writer.execute(fn)
        return await asyncio.to_thread(fn)

    async def drain_once(self, batch_size: int = 50) -> int:
        events = await asyncio.to_thread(self.db.fetch_pending_outbox, batch_size)
        if not events:
            return 0

        profile = await asyncio.to_thread(self.db.get_user_profile)
        muted_companies = set(profile.get("muted_companies", []))
        watchlist_jobs: list[dict[str, Any]] = []
        processed = 0

        for ev in events:
            ev_id = int(ev["id"])
            ev_type = ev["event_type"]
            try:
                payload = json.loads(ev["payload_json"])
                await self.event_bus.publish(ev_type, payload)

                if ev_type == "watchlist_match" and not payload.get("suppress_telegram"):
                    jid = payload.get("id", "")
                    comp = payload.get("company", "")
                    if not is_company_muted(comp, muted_companies):
                        live_row = await asyncio.to_thread(self.db.get_job_by_id, jid) if jid else None
                        if live_row is None or (
                            live_row.get("triage_status", "inbox") != "dismissed"
                            and live_row.get("eligibility_passed", True)
                            and live_row.get("status", "active") != "expired"
                        ):
                            payload["is_subscribed_match"] = True
                            watchlist_jobs.append(payload)

                await self._write(lambda eid=ev_id: self.db.mark_outbox_sent(eid))
                processed += 1
            except Exception as exc:
                logger.error(f"Outbox relay failed for event {ev_id}: {exc}")
                await self._write(lambda eid=ev_id, err=str(exc): self.db.mark_outbox_retry(eid, err, 60))

        if watchlist_jobs and self.notifier is not None:
            try:
                watchlist_jobs.sort(key=lambda j: j.get("match_score", 0), reverse=True)
                await self.notifier.send_job_alert(watchlist_jobs, db=self.db)
            except Exception as exc:
                logger.error(f"Outbox Telegram dispatch error: {exc}")

        return processed
