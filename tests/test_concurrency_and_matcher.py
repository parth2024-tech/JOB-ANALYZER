"""Concurrency stress, outbox relay, weighted taxonomy matcher, telemetry anomaly, and backup tests."""
from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timezone

import pytest

from app.core.events import EventBus
from app.core.telemetry import detect_scrape_anomalies
from app.db.backup import create_online_backup, prune_retention
from app.db.writer import AsyncDBWriter
from app.domain.matcher import score_job_match
from app.domain.models import JobEntry
from app.services.outbox import OutboxRelay


@pytest.mark.asyncio
async def test_single_writer_concurrency_stress(temp_db):
    """Concurrent writes and reads complete without SQLITE_BUSY contention."""
    writer = AsyncDBWriter()
    writer.start()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    async def write_task(i: int) -> bool:
        job = JobEntry(
            id=f"conc_{i}",
            source="StressSource",
            source_url="https://example.com",
            title=f"Security Engineer Intern #{i}",
            company=f"CyberCorp_{i}",
            location="Bengaluru, India",
            remote=False,
            job_type="internship",
            domain_tags=[],
            description="SOC and Python scripting",
            apply_url=f"https://boards.greenhouse.io/cybercorp{i}/jobs/{1000 + i}",
            posted_date=now,
        )
        return await writer.execute(lambda: temp_db.insert_job(job, ["soc"]))

    async def read_task() -> int:
        stats = await asyncio.to_thread(temp_db.get_detailed_stats)
        return stats["total"]

    try:
        writes = [write_task(i) for i in range(25)]
        reads = [read_task() for _ in range(25)]
        results = await asyncio.gather(*writes, *reads)
        assert sum(1 for r in results[:25] if r is True) == 25
        assert temp_db.get_stats()["total"] == 25
    finally:
        writer.stop()


@pytest.mark.asyncio
async def test_transactional_outbox_relay_and_event_bus(temp_db):
    temp_db.add_subscription(company="CloudSEK", role="Security", notify_telegram=True)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    job = JobEntry(
        id="outbox_1",
        source="Greenhouse",
        source_url="https://boards.greenhouse.io/cloudsek",
        title="Security Consultant Intern",
        company="CloudSEK",
        location="Bengaluru, India",
        remote=False,
        job_type="internship",
        domain_tags=[],
        description="VAPT and threat intelligence",
        apply_url="https://boards.greenhouse.io/cloudsek/jobs/999",
        posted_date=now,
    )
    assert temp_db.insert_job(job, ["vapt"]) is True

    received: list[tuple[str, dict]] = []
    bus = EventBus()

    async def _handler(ev_type: str, payload: dict) -> None:
        received.append((ev_type, payload))

    bus.subscribe_all(_handler)
    relay = OutboxRelay(temp_db, bus, notifier=None)
    count = await relay.drain_once(batch_size=10)
    assert count == 1
    assert received[0][0] == "watchlist_match"
    assert received[0][1]["company"] == "CloudSEK"
    # Second drain returns 0 (already processed)
    assert await relay.drain_once(batch_size=10) == 0


def test_weighted_taxonomy_matcher_synonyms_and_server_sort(temp_db):
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    j_match = JobEntry(
        id="match_high",
        source="Test",
        source_url="https://example.com",
        title="Penetration Testing Intern",
        company="Astra",
        location="Bengaluru, India",
        remote=False,
        job_type="internship",
        domain_tags=[],
        description="Perform web DAST, Kubernetes security, and Python automation",
        apply_url="https://jobs.lever.co/astra/1",
        posted_date=now,
    )
    j_low = JobEntry(
        id="match_low",
        source="Test",
        source_url="https://example.com",
        title="GRC Audit Manager",
        company="AuditCo",
        location="London",
        remote=False,
        job_type="full-time",
        domain_tags=[],
        description="Executive compliance oversight only",
        apply_url="https://jobs.lever.co/audit/2",
        posted_date=now,
    )
    temp_db.insert_job(j_match, ["pentest"])
    temp_db.insert_job(j_low, ["grc"])

    # Candidate uses synonyms: "vapt" (matches Penetration Testing), "burp suite" (matches DAST/AppSec), "k8s" (matches Kubernetes)
    user_skills = ["vapt", "burp suite", "k8s", "python"]
    s1 = score_job_match({"title": j_match.title, "description": j_match.description, "job_type": "internship", "is_india": True}, user_skills, prefer_india=True)
    s2 = score_job_match({"title": j_low.title, "description": j_low.description, "job_type": "full-time", "is_india": False}, user_skills, prefer_india=True)
    assert s1["score"] > s2["score"]

    res = temp_db.get_jobs_filtered(sort_by="match_score", user_skills=user_skills)
    assert res["items"][0]["id"] == "match_high"
    assert res["items"][0]["match_score"] > res["items"][1]["match_score"]


def test_scrape_anomaly_canary_detection():
    runs = [
        {"source": "Wellfound India", "total_fetched": 0, "status": "ok"},
        {"source": "Wellfound India", "total_fetched": 0, "status": "ok"},
        {"source": "Wellfound India", "total_fetched": 18, "status": "ok"},
    ]
    anomalies = detect_scrape_anomalies(runs, consecutive_zero_threshold=2)
    assert len(anomalies) == 1
    assert anomalies[0]["source"] == "Wellfound India"
    assert anomalies[0]["kind"] == "zero_yield_canary"


def test_online_backup_and_retention(temp_db, tmp_path):
    backup_file = tmp_path / "snap.db"
    out = create_online_backup(temp_db.db_path, backup_file)
    assert out.exists()
    with sqlite3.connect(out) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "jobs" in tables
        assert "outbox_events" in tables
    res = prune_retention(temp_db.db_path)
    assert set(res.keys()) == {"pruned_runs", "pruned_snapshots", "pruned_outbox"}


@pytest.mark.asyncio
async def test_multi_task_concurrent_sqlite_writer_and_fts_parity(temp_db):
    """Simultaneous upserts, JD enrichment, chunked rescore, FTS5 queries, and Kanban updates keep 100% parity."""
    writer = AsyncDBWriter(max_queue_size=512)
    writer.start()
    now = datetime.now(timezone.utc).isoformat()
    try:
        async def batch_ingester(worker_id: int):
            entries = [
                JobEntry(
                    id=f"conc_{worker_id}_{k}",
                    source="Greenhouse",
                    source_url="https://boards.greenhouse.io/cloudflare",
                    title=f"AppSec Intern {worker_id}-{k}",
                    company=f"SecVendor{worker_id}",
                    location="Bengaluru, India",
                    remote=False,
                    job_type="internship",
                    domain_tags=[],
                    description="Short title",
                    apply_url=f"https://boards.greenhouse.io/cloudflare/jobs/{worker_id}{k:03d}",
                    posted_date=now,
                )
                for k in range(10)
            ]
            await writer.execute(lambda: temp_db.insert_jobs_batch(entries, ["appsec"], cold_start=True))

        async def enricher_worker():
            await asyncio.sleep(0.02)
            for k in range(5):
                await writer.execute(
                    lambda idx=k: temp_db.apply_jd_enrichment(
                        f"conc_0_{idx}",
                        "Hands-on Python, OWASP, SIEM, Wireshark and Burp Suite vulnerability testing internship with full telemetry description.",
                        ["appsec", "siem"],
                    )
                )

        async def rescorer_worker():
            await asyncio.sleep(0.01)
            await temp_db.rescore_in_background(writer=writer, chunk_size=5)

        async def query_and_kanban_worker():
            for _ in range(8):
                await asyncio.to_thread(temp_db.get_jobs_filtered, search="AppSec", sort_by="match_score")
                await asyncio.sleep(0.01)
            await writer.execute(lambda: temp_db.mark_applied("conc_0_0", status="interviewing"))

        await asyncio.gather(
            batch_ingester(0),
            batch_ingester(1),
            batch_ingester(2),
            enricher_worker(),
            rescorer_worker(),
            query_and_kanban_worker(),
        )
        assert temp_db.verify_or_rebuild_fts() is True
        with temp_db._conn() as conn:
            jobs_c = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
            fts_c = conn.execute("SELECT COUNT(*) FROM jobs_fts").fetchone()[0]
            assert jobs_c == 30 and fts_c == 30
    finally:
        writer.stop()


def test_snooze_auto_resurrects_into_inbox(temp_db):
    temp_db.insert_job(
        JobEntry(
            id="snooze_1",
            source="Greenhouse",
            source_url="https://boards.greenhouse.io/cloudflare",
            title="SOC Analyst Intern",
            company="Cloudflare",
            location="Remote",
            remote=True,
            job_type="internship",
            domain_tags=[],
            description="SIEM alerts",
            apply_url="https://boards.greenhouse.io/cloudflare/jobs/999",
        ),
        ["soc"],
    )
    temp_db.triage_job("snooze_1", "snooze", snooze_days=7)
    assert temp_db.get_jobs_filtered(triage_view="inbox")["total"] == 0
    assert temp_db.get_jobs_filtered(triage_view="snoozed")["total"] == 1

    # Simulate snoozed_until passing -> self-healing sweep restores to inbox
    with temp_db._write_conn() as conn:
        conn.execute("UPDATE jobs SET snoozed_until = '2020-01-01T00:00:00+00:00' WHERE id = 'snooze_1'")
    assert temp_db.wake_expired_snoozes() == 1
    assert temp_db.get_jobs_filtered(triage_view="inbox")["total"] == 1
    assert temp_db.get_jobs_filtered(triage_view="snoozed")["total"] == 0
