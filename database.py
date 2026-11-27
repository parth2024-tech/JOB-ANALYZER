"""Thin backward-compatible facade delegating SQLite persistence to app/db/ repositories."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.db.applications_repo import ApplicationsRepository
from app.db.connection import DBConnectionManager
from app.db.jobs_repo import JobsRepository
from app.db.outbox_repo import OutboxRepository
from app.db.telemetry_repo import TelemetryRepository
from app.domain.normalization import (
    INDIA_LOCATIONS,
    INR_LPA_DIVISOR,
    JOBSCOOP_STOP_WORDS,
    ROLE_BUCKETS,
    USD_TO_INR,
    classify_company,
    compute_freshness_bucket,
    detect_seniority,
    extract_compensation,
    extract_experience,
    extract_min_exp_years,
    extract_salary,
    extract_skills,
    extract_stipend_inr,
    generate_application_routes,
    is_fresher_or_intern,
    is_in_office_india_opportunity,
    is_india_location,
    is_strictly_cyber_job,
    is_target_opportunity,
    is_tech_or_cyber_job,
    is_within_max_age,
    match_subscription,
    parse_year_ranges,
    sanitize_apply_url,
)

__all__ = [
    "USD_TO_INR",
    "INR_LPA_DIVISOR",
    "INDIA_LOCATIONS",
    "JOBSCOOP_STOP_WORDS",
    "ROLE_BUCKETS",
    "JobEntry",
    "JobDatabase",
    "SourceHealth",
    "SourceHealthTracker",
    "classify_company",
    "compute_freshness_bucket",
    "detect_seniority",
    "extract_compensation",
    "extract_experience",
    "extract_min_exp_years",
    "extract_salary",
    "extract_skills",
    "extract_stipend_inr",
    "generate_application_routes",
    "is_fresher_or_intern",
    "is_in_office_india_opportunity",
    "is_india_location",
    "is_strictly_cyber_job",
    "is_target_opportunity",
    "is_tech_or_cyber_job",
    "is_within_max_age",
    "match_subscription",
    "parse_year_ranges",
    "sanitize_apply_url",
]


@dataclass
class JobEntry:
    id: str
    source: str
    source_url: str
    title: str
    company: str
    location: str
    remote: bool
    job_type: str
    domain_tags: list[str]
    salary_min: int | None = None
    salary_max: int | None = None
    salary_currency: str = "USD"
    description: str = ""
    apply_url: str = ""
    posted_date: str | None = None
    discovered_at: str = ""
    hash: str = ""
    seniority_level: str = ""
    skills_required: str = "[]"
    logo_url: str = ""
    min_exp_years: float | None = None
    is_in_office_india: bool = False
    stipend_inr_monthly: float | None = None
    credibility_score: float = 1.0
    ats_provider: str = ""
    salary_display: str = ""


class JobDatabase:
    """Unified facade delegating to specialized domain repositories under app/db/."""

    def __init__(self, db_path: str | Path = "jobs.db"):
        self._cm = DBConnectionManager(db_path)
        self.db_path = self._cm.db_path
        self._write_lock = self._cm._write_lock
        self.jobs_repo = JobsRepository(self._cm)
        self.apps_repo = ApplicationsRepository(self._cm)
        self.telemetry_repo = TelemetryRepository(self._cm)
        self.outbox_repo = OutboxRepository(self._cm)

    def _conn(self):
        return self._cm.read_conn()

    def _write_conn(self):
        return self._cm.write_conn()

    def verify_or_rebuild_fts(self) -> bool:
        return self._cm.verify_or_rebuild_fts()

    def insert_job(self, job: JobEntry, keywords: list[str]) -> bool:
        return self.jobs_repo.insert_job(job, keywords)

    def insert_jobs_batch(self, jobs: list[JobEntry], keywords: list[str]) -> int:
        return self.jobs_repo.insert_jobs_batch(jobs, keywords)

    def mark_source_misses(
        self, source_name: str, seen_job_ids: set[str], expire_after: int = 3, healthy_full_crawl: bool = True
    ) -> dict[str, int]:
        return self.jobs_repo.mark_source_misses(source_name, seen_job_ids, expire_after=expire_after, healthy_full_crawl=healthy_full_crawl)

    def get_user_profile(self) -> dict[str, Any]:
        return self.jobs_repo.get_user_profile()

    def update_user_profile(self, skills: list[str] | None = None, muted_companies: list[str] | None = None, prefer_internship: bool | None = None) -> dict[str, Any]:
        return self.jobs_repo.update_user_profile(skills=skills, muted_companies=muted_companies, prefer_internship=prefer_internship)

    def mute_company(self, company: str) -> dict[str, Any]:
        return self.jobs_repo.mute_company(company)

    def rescore_all_jobs(self, user_skills: list[str] | None = None, muted_companies: set[str] | None = None, prefer_internship: bool = True) -> int:
        return self.jobs_repo.rescore_all_jobs(user_skills=user_skills, muted_companies=muted_companies, prefer_internship=prefer_internship)

    def get_jobs_needing_jd_enrichment(self, limit: int = 25) -> list[dict[str, Any]]:
        return self.jobs_repo.get_jobs_needing_jd_enrichment(limit=limit)

    def apply_jd_enrichment(self, job_id: str, full_description: str, keywords: list[str]) -> bool:
        return self.jobs_repo.apply_jd_enrichment(job_id, full_description, keywords)

    def triage_job(self, job_id: str, action: str, snooze_days: int = 7) -> bool:
        return self.jobs_repo.triage_job(job_id, action, snooze_days=snooze_days)

    def get_stale_links_for_verification(self, limit: int = 40) -> list[dict[str, Any]]:
        return self.jobs_repo.get_stale_links_for_verification(limit=limit)

    def apply_link_verification_results(self, results: list[Any]) -> dict[str, int]:
        return self.jobs_repo.apply_link_verification_results(results)

    def purge_expired_and_experienced_jobs(self, max_days: int = 14) -> dict[str, int]:
        return self.jobs_repo.purge_expired_and_experienced_jobs(max_days=max_days)

    def get_new_jobs(self, since: str, limit: int = 100) -> list[dict[str, Any]]:
        return self.jobs_repo.get_new_jobs(since, limit=limit)

    def get_new_jobs_count_since(self, since: str) -> int:
        return self.jobs_repo.get_new_jobs_count_since(since)

    def get_search_suggestions(self, q: str, limit: int = 10) -> dict[str, list[str]]:
        return self.jobs_repo.get_search_suggestions(q, limit=limit)

    def get_job_by_id(self, job_id: str) -> dict[str, Any] | None:
        return self.jobs_repo.get_job_by_id(job_id)

    def get_jobs_filtered(self, **kwargs: Any) -> dict[str, Any]:
        return self.jobs_repo.get_jobs_filtered(**kwargs)

    def log_scrape_run(self, *args: Any, **kwargs: Any) -> None:
        self.telemetry_repo.log_scrape_run(*args, **kwargs)

    def get_scrape_history(self, limit: int = 100) -> list[dict[str, Any]]:
        return self.telemetry_repo.get_scrape_history(limit=limit)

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

    def vacuum(self) -> None:
        with self._cm.write_conn() as conn:
            conn.execute("PRAGMA incremental_vacuum")

    def close(self) -> None:
        pass


@dataclass
class SourceHealth:
    """Track health metrics for a source."""

    name: str
    total_runs: int = 0
    successful_runs: int = 0
    failed_runs: int = 0
    total_jobs_found: int = 0
    total_new_jobs: int = 0
    last_run_at: str = ""
    last_success_at: str = ""
    last_error: str = ""
    consecutive_failures: int = 0
    avg_latency_ms: float = 0.0

    @property
    def success_rate(self) -> float:
        return 1.0 if self.total_runs == 0 else self.successful_runs / self.total_runs

    @property
    def is_healthy(self) -> bool:
        if self.total_runs < 3:
            return True
        return self.success_rate >= 0.5 and self.consecutive_failures < 3


class SourceHealthTracker:
    """Track and report health of all sources."""

    def __init__(self, db: JobDatabase):
        self.db = db
        self._health: dict[str, SourceHealth] = {}

    def record_run(self, source_name: str, success: bool, jobs_found: int, new_jobs: int, latency_ms: float, error: str = "") -> None:
        if source_name not in self._health:
            self._health[source_name] = SourceHealth(name=source_name)
        h = self._health[source_name]
        h.total_runs += 1
        h.total_jobs_found += jobs_found
        h.total_new_jobs += new_jobs
        h.last_run_at = datetime.now(timezone.utc).isoformat()
        if success:
            h.successful_runs += 1
            h.last_success_at = h.last_run_at
            h.consecutive_failures = 0
            h.last_error = ""
        else:
            h.failed_runs += 1
            h.consecutive_failures += 1
            h.last_error = error
        h.avg_latency_ms = (h.avg_latency_ms * (h.total_runs - 1) + latency_ms) / h.total_runs

    def get_health_report(self) -> list[dict[str, Any]]:
        return [
            {
                "name": h.name,
                "total_runs": h.total_runs,
                "success_rate": round(h.success_rate * 100, 1),
                "total_jobs_found": h.total_jobs_found,
                "total_new_jobs": h.total_new_jobs,
                "last_run_at": h.last_run_at,
                "last_success_at": h.last_success_at,
                "consecutive_failures": h.consecutive_failures,
                "avg_latency_ms": round(h.avg_latency_ms, 1),
                "is_healthy": h.is_healthy,
                "last_error": h.last_error,
            }
            for h in sorted(self._health.values(), key=lambda x: -x.total_runs)
        ]

    def get_unhealthy_sources(self) -> list[str]:
        return [h.name for h in self._health.values() if not h.is_healthy]
