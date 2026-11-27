"""Cohesive repository bundle uniting connection management and specialized single-purpose repos."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from app.db.applications_repo import ApplicationsRepository
from app.db.connection import DBConnectionManager
from app.db.jobs_query_repo import JobsQueryRepository
from app.db.jobs_write_repo import JobsWriteRepository
from app.db.outbox_repo import OutboxRepository
from app.db.telemetry_repo import SourceHealth, SourceHealthTracker, TelemetryRepository
from app.db.triage_repo import TriageRepository
from app.domain.models import JobEntry

__all__ = [
    "ApplicationsRepository",
    "DBConnectionManager",
    "JobDatabase",
    "JobEntry",
    "JobsQueryRepository",
    "JobsWriteRepository",
    "OutboxRepository",
    "SourceHealth",
    "SourceHealthTracker",
    "TelemetryRepository",
    "TriageRepository",
]


class JobDatabase:
    """Repository coordinator bundling specialized single-purpose storage repositories."""

    def __init__(self, db_path: str | Path = "jobs.db"):
        self._cm = DBConnectionManager(db_path)
        self.db_path = self._cm.db_path
        self._write_lock = self._cm._write_lock
        self.triage_repo = TriageRepository(self._cm)
        self.write_repo = JobsWriteRepository(self._cm, self.triage_repo)
        self.query_repo = JobsQueryRepository(self._cm)
        self.apps_repo = ApplicationsRepository(self._cm)
        self.telemetry_repo = TelemetryRepository(self._cm)
        self.outbox_repo = OutboxRepository(self._cm)

    def _conn(self):
        return self._cm.read_conn()

    def _write_conn(self):
        return self._cm.write_conn()

    def verify_or_rebuild_fts(self) -> bool:
        return self._cm.verify_or_rebuild_fts()

    def checkpoint_and_vacuum(self) -> None:
        self._cm.checkpoint_and_vacuum()

    def vacuum(self) -> None:
        self._cm.checkpoint_and_vacuum()

    def close(self) -> None:
        pass

    # Write & lifecycle
    def insert_job(self, job: JobEntry, keywords: list[str]) -> bool:
        return self.write_repo.insert_job(job, keywords)

    def insert_jobs_batch(self, jobs: list[JobEntry], keywords: list[str], *, cold_start: bool | None = None) -> int:
        return self.write_repo.insert_jobs_batch(jobs, keywords, cold_start=cold_start)

    def mark_source_misses(self, source_name: str, seen_job_ids: set[str], expire_after: int = 3, outcome: Any = None, healthy_full_crawl: bool = True) -> dict[str, int]:
        return self.write_repo.mark_source_misses(source_name, seen_job_ids, expire_after=expire_after, outcome=outcome, healthy_full_crawl=healthy_full_crawl)

    def get_jobs_needing_jd_enrichment(self, limit: int = 25) -> list[dict[str, Any]]:
        return self.write_repo.get_jobs_needing_jd_enrichment(limit=limit)

    def mark_jd_attempt_result(self, job_id: str, new_status: str, *, backoff_hours: int = 0) -> None:
        self.write_repo.mark_jd_attempt_result(job_id, new_status, backoff_hours=backoff_hours)

    def apply_jd_enrichment(self, job_id: str, full_description: str, keywords: list[str]) -> bool:
        return self.write_repo.apply_jd_enrichment(job_id, full_description, keywords)

    def get_stale_links_for_verification(self, limit: int = 40) -> list[dict[str, Any]]:
        return self.write_repo.get_stale_links_for_verification(limit=limit)

    def apply_link_verification_results(self, results: list[Any]) -> dict[str, int]:
        return self.write_repo.apply_link_verification_results(results)

    def purge_expired_and_experienced_jobs(self, max_days: int = 14) -> dict[str, int]:
        return self.write_repo.purge_expired_and_experienced_jobs(max_days=max_days)

    # Triage & profile
    def get_user_profile(self) -> dict[str, Any]:
        return self.triage_repo.get_user_profile()

    def update_user_profile(self, skills: list[str] | None = None, muted_companies: list[str] | None = None, prefer_internship: bool | None = None, max_exp_years: float | None = None, *, rescore: bool = True) -> dict[str, Any]:
        return self.triage_repo.update_user_profile(skills=skills, muted_companies=muted_companies, prefer_internship=prefer_internship, max_exp_years=max_exp_years, rescore=rescore)

    def mute_company(self, company: str, *, rescore: bool = True) -> dict[str, Any]:
        return self.triage_repo.mute_company(company, rescore=rescore)

    def rescore_all_jobs(self, user_skills: list[str] | None = None, muted_companies: set[str] | None = None, prefer_internship: bool = True, max_exp_years: float | None = None) -> int:
        return self.triage_repo.rescore_all_jobs(user_skills=user_skills, muted_companies=muted_companies, prefer_internship=prefer_internship, max_exp_years=max_exp_years)

    async def rescore_in_background(self, writer: Any = None, chunk_size: int = 100) -> int:
        return await self.triage_repo.rescore_in_background(writer=writer, chunk_size=chunk_size)

    def triage_job(self, job_id: str, action: str, snooze_days: int = 7) -> bool:
        return self.triage_repo.triage_job(job_id, action, snooze_days=snooze_days)

    def wake_expired_snoozes(self) -> int:
        return self.triage_repo.wake_expired_snoozes()

    # Query
    def get_jobs_filtered(self, **kwargs: Any) -> dict[str, Any]:
        return self.query_repo.get_jobs_filtered(**kwargs)

    def get_job_by_id(self, job_id: str) -> dict[str, Any] | None:
        return self.query_repo.get_job_by_id(job_id)

    def get_new_jobs(self, since: str, limit: int = 100) -> list[dict[str, Any]]:
        return self.query_repo.get_new_jobs(since, limit=limit)

    def get_new_jobs_count_since(self, since: str) -> int:
        return self.query_repo.get_new_jobs_count_since(since)

    def get_search_suggestions(self, q: str, limit: int = 10) -> dict[str, list[str]]:
        return self.query_repo.get_search_suggestions(q, limit=limit)

    # Telemetry, Apps & Outbox
    def log_scrape_run(self, *args: Any, **kwargs: Any) -> None:
        self.telemetry_repo.log_scrape_run(*args, **kwargs)

    def get_scrape_history(self, limit: int = 100) -> list[dict[str, Any]]:
        return self.telemetry_repo.get_scrape_history(limit=limit)

    def get_dead_slugs(self, min_404_streak: int = 3) -> list[dict[str, Any]]:
        return self.telemetry_repo.get_dead_slugs(min_404_streak=min_404_streak)

    def get_http_cache(self, url: str) -> dict[str, str] | None:
        return self.telemetry_repo.get_http_cache(url)

    def set_http_cache(self, url: str, etag: str = "", last_modified: str = "", git_sha: str = "") -> None:
        self.telemetry_repo.set_http_cache(url, etag=etag, last_modified=last_modified, git_sha=git_sha)

    def filter_unthrottled_anomalies(self, anomalies: list[dict[str, Any]], cooldown_hours: int = 24) -> list[dict[str, Any]]:
        return self.telemetry_repo.filter_unthrottled_anomalies(anomalies, cooldown_hours=cooldown_hours)

    def get_sources_stats(self) -> list[dict[str, Any]]:
        return self.telemetry_repo.get_sources_stats()

    def get_jobs_history_by_day(self, days: int = 30) -> list[dict[str, Any]]:
        return self.telemetry_repo.get_jobs_history_by_day(days=days)

    def get_domain_counts(self) -> list[dict[str, Any]]:
        return self.telemetry_repo.get_domain_counts()

    def get_stats(self) -> dict[str, Any]:
        return self.telemetry_repo.get_stats()

    def get_detailed_stats(self) -> dict[str, Any]:
        return self.telemetry_repo.get_detailed_stats()

    def get_trends_summary(self, days: int = 30) -> dict[str, Any]:
        return self.telemetry_repo.get_trends_summary(days=days)

    def mark_applied(self, job_id: str, notes: str = "", status: str = "applied") -> bool:
        return self.apps_repo.mark_applied(job_id, notes=notes, status=status)

    def unmark_applied(self, job_id: str) -> bool:
        return self.apps_repo.unmark_applied(job_id)

    def get_applications(self) -> list[dict[str, Any]]:
        return self.apps_repo.get_applications()

    def fetch_pending_outbox(self, limit: int = 50) -> list[dict[str, Any]]:
        return self.outbox_repo.fetch_pending_outbox(limit=limit)

    def mark_outbox_sent(self, event_id: int) -> None:
        self.outbox_repo.mark_outbox_sent(event_id)

    def mark_outbox_retry(self, event_id: int, error: str, backoff_seconds: int = 60) -> None:
        self.outbox_repo.mark_outbox_retry(event_id, error, backoff_seconds=backoff_seconds)

    def is_alert_sent(self, fingerprint: str) -> bool:
        return self.outbox_repo.is_alert_sent(fingerprint)

    def mark_alert_sent(self, fingerprint: str) -> None:
        self.outbox_repo.mark_alert_sent(fingerprint)

    def add_subscription(self, company: str, role: str, notify_telegram: bool = True) -> int:
        return self.outbox_repo.add_subscription(company, role, notify_telegram=notify_telegram)

    def get_subscriptions(self) -> list[dict[str, Any]]:
        return self.outbox_repo.get_subscriptions()

    def get_active_subscriptions(self) -> list[dict[str, Any]]:
        return self.outbox_repo.get_active_subscriptions()

    def delete_subscription(self, sub_id: int) -> bool:
        return self.outbox_repo.delete_subscription(sub_id)

    def toggle_subscription(self, sub_id: int) -> bool:
        return self.outbox_repo.toggle_subscription(sub_id)
