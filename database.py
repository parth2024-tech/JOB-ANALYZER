"""Hardened SQLite persistence layer delegating domain parsing & entity resolution to app/."""
from __future__ import annotations

import base64
import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.db.migrations import apply_migrations, rebuild_fts, sync_fts_for_rowids
from app.domain.entity_resolution import resolve_canonical_identity
from app.domain.matcher import score_job_match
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
from app.services.link_verifier import SmartLinkVerifier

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


def _india_location_predicate() -> tuple[str, tuple[str, ...]]:
    likes = " OR ".join(["LOWER(location) LIKE ?" for _ in INDIA_LOCATIONS])
    sql = f"(({likes}) AND LOWER(COALESCE(location, '')) NOT LIKE ? AND LOWER(COALESCE(location, '')) NOT LIKE ?)"
    params = tuple(f"%{city}%" for city in INDIA_LOCATIONS) + ("%indiana%", "%indianapolis%")
    return sql, params


def _encode_cursor(ts: str, jid: str) -> str:
    raw = json.dumps({"ts": ts, "id": jid}).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_cursor(cursor: str | None) -> tuple[str, str] | None:
    if not cursor:
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8"))
        ts, jid = str(data.get("ts", "")), str(data.get("id", ""))
        return (ts, jid) if ts and jid else None
    except Exception:
        return None


class JobDatabase:
    def __init__(self, db_path: str = "jobs.db"):
        self.db_path = Path(db_path)
        self._write_lock = threading.RLock()
        self._init_db()

    def _init_db(self) -> None:
        with self._write_lock:
            conn = sqlite3.connect(self.db_path, timeout=15)
            try:
                conn.execute("PRAGMA busy_timeout=10000")
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
                conn.execute("PRAGMA cache_size=10000")
                conn.execute("PRAGMA foreign_keys=ON")
                apply_migrations(conn)
            finally:
                conn.close()

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 10000")
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    @contextmanager
    def _write_conn(self):
        with self._write_lock:
            conn = sqlite3.connect(self.db_path, timeout=15, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 10000")
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    @staticmethod
    def _generate_hash(job: JobEntry) -> str:
        ident = resolve_canonical_identity(
            job.company, job.title, job.location, job.remote, job.apply_url
        )
        return ident.canonical_hash

    @staticmethod
    def _classify_job_type(title: str, description: str) -> str:
        text = (title + " " + description).lower()
        if any(re.search(rf"\b{re.escape(k)}\b", text) for k in ("intern", "trainee", "co-op", "coop", "apprentice")):
            return "internship"
        if any(re.search(rf"\b{re.escape(k)}\b", text) for k in ("contract", "contractor", "freelance")):
            return "contract"
        if any(re.search(rf"\b{re.escape(k)}\b", text) for k in ("part-time", "part time")):
            return "part-time"
        return "full-time"

    @staticmethod
    def _extract_domain_tags(text: str, keywords: list[str]) -> list[str]:
        text_lower = text.lower()
        found = []
        for kw in keywords:
            kw_lower = kw.lower()
            if re.search(rf"\b{re.escape(kw_lower)}\b", text_lower):
                found.append(kw)
        return found

    def _prepare_job(self, job: JobEntry, keywords: list[str]) -> tuple[dict[str, Any], Any] | None:
        if not is_tech_or_cyber_job(job.title, job.description):
            return None
        if (job.job_type == "internship" or "intern" in job.title.lower()) and not is_fresher_or_intern(
            job.title, job.description, job.job_type
        ):
            return None
        if not is_within_max_age(job.posted_date, job.discovered_at, max_days=14):
            return None

        now_iso = datetime.now(timezone.utc).isoformat()
        job.discovered_at = now_iso

        ident = resolve_canonical_identity(job.company, job.title, job.location, job.remote, job.apply_url)
        job.hash = ident.canonical_hash
        if not job.ats_provider and ident.ats_provider:
            job.ats_provider = ident.ats_provider
        clean_apply_url = ident.canonical_url or job.apply_url or ""

        if not job.job_type:
            job.job_type = self._classify_job_type(job.title, job.description)
        job.domain_tags = self._extract_domain_tags(f"{job.title} {job.description}", keywords)
        if not job.seniority_level:
            job.seniority_level = detect_seniority(job.title, job.job_type)
        if not job.skills_required or job.skills_required == "[]":
            job.skills_required = json.dumps(extract_skills(job.description))

        job.is_in_office_india = (
            is_in_office_india_opportunity(job.location, job.remote, job.job_type)
            or getattr(job, "is_in_office_india", False)
        )

        comp = extract_compensation(
            f"{job.title} {job.description} {getattr(job, 'salary_display', '')}",
            job_type=job.job_type,
        )
        if getattr(job, "stipend_inr_monthly", None) and comp.monthly_inr_stipend is None:
            comp.monthly_inr_stipend = job.stipend_inr_monthly
            comp.normalized_monthly_inr = job.stipend_inr_monthly
            lpa = round((job.stipend_inr_monthly * 12.0) / INR_LPA_DIVISOR, 2)
            comp.annual_inr_lpa_min = comp.annual_inr_lpa_min or lpa
            comp.annual_inr_lpa_max = comp.annual_inr_lpa_max or lpa
            if not getattr(job, "salary_display", ""):
                comp.salary_display = f"₹{int(job.stipend_inr_monthly):,}/mo (~₹{lpa:.1f}L/yr)"

        if comp.monthly_inr_stipend is not None:
            job.stipend_inr_monthly = comp.monthly_inr_stipend
        salary_display = getattr(job, "salary_display", "") or comp.salary_display
        if getattr(job, "stipend_inr_monthly", None) and not comp.annual_inr_lpa_max:
            lpa = round((job.stipend_inr_monthly * 12.0) / INR_LPA_DIVISOR, 2)
            comp.annual_inr_lpa_min = lpa
            comp.annual_inr_lpa_max = lpa
            comp.normalized_monthly_inr = job.stipend_inr_monthly
            if not salary_display:
                salary_display = f"₹{int(job.stipend_inr_monthly):,}/mo (~₹{lpa:.1f}L/yr)"

        exp_res = extract_experience(job.title, job.description, job.job_type)
        if job.min_exp_years is None:
            job.min_exp_years = exp_res.min_exp_years

        record = {
            "id": job.id,
            "source": job.source,
            "source_url": job.source_url,
            "title": job.title,
            "company": job.company,
            "location": job.location,
            "remote": int(job.remote),
            "job_type": job.job_type,
            "domain_tags": json.dumps(job.domain_tags),
            "salary_min": job.salary_min,
            "salary_max": job.salary_max,
            "salary_currency": job.salary_currency,
            "description": job.description,
            "apply_url": clean_apply_url or job.apply_url,
            "posted_date": job.posted_date,
            "discovered_at": now_iso,
            "hash": ident.canonical_hash,
            "seniority_level": job.seniority_level,
            "skills_required": job.skills_required,
            "salary_display": salary_display,
            "salary_inr_lpa_min": comp.annual_inr_lpa_min,
            "salary_inr_lpa_max": comp.annual_inr_lpa_max,
            "company_category": classify_company(job.company),
            "logo_url": getattr(job, "logo_url", "") or "",
            "min_exp_years": job.min_exp_years,
            "max_exp_years": exp_res.max_exp_years,
            "exp_confidence": exp_res.confidence,
            "is_in_office_india": int(job.is_in_office_india),
            "stipend_inr_monthly": job.stipend_inr_monthly,
            "credibility_score": getattr(job, "credibility_score", 1.0),
            "ats_provider": job.ats_provider or "",
            "canonical_id": job.id,
            "canonical_key": ident.canonical_key,
            "comp_raw_min": comp.comp_raw_min,
            "comp_raw_max": comp.comp_raw_max,
            "comp_currency": comp.comp_currency,
            "comp_period": comp.comp_period,
            "fx_rate_used": comp.fx_rate_used,
            "fx_timestamp": comp.fx_timestamp,
            "normalized_monthly_inr": comp.normalized_monthly_inr,
            "first_seen_at": now_iso,
            "last_seen_at": now_iso,
            "status": "active",
            "consecutive_misses": 0,
            "link_status": "unverified",
        }
        return record, ident

    def _upsert_prepared_in_tx(
        self,
        conn: sqlite3.Connection,
        record: dict[str, Any],
        ident: Any,
        active_subs: list[dict[str, Any]],
    ) -> tuple[bool, int | None]:
        """Insert or merge canonical job inside an active write transaction."""
        now_iso = record["discovered_at"]

        # Stage 1/2 lookup: check external_key in job_sources OR canonical_key/hash in jobs
        existing = None
        if ident.external_key:
            src_hit = conn.execute(
                "SELECT canonical_job_id FROM job_sources WHERE external_key = ? LIMIT 1",
                (ident.external_key,),
            ).fetchone()
            if src_hit:
                existing = conn.execute("SELECT * FROM jobs WHERE id = ?", (src_hit[0],)).fetchone()

        if existing is None:
            existing = conn.execute(
                "SELECT * FROM jobs WHERE hash = ? OR canonical_key = ? OR id = ? LIMIT 1",
                (record["hash"], record["canonical_key"], record["id"]),
            ).fetchone()

        if existing is not None:
            canon_id = existing["id"]
            # Upgrade apply_url if incoming source ranks strictly higher than existing ATS provider
            from app.domain.entity_resolution import extract_external_key

            _, _, existing_prio = extract_external_key(existing["apply_url"] or "")
            should_upgrade = ident.source_rank_priority > existing_prio and bool(record["apply_url"])

            if should_upgrade:
                conn.execute(
                    """
                    UPDATE jobs SET last_seen_at = ?, consecutive_misses = 0, status = 'active',
                        source = ?, source_url = ?, apply_url = ?, ats_provider = ?
                    WHERE id = ?
                    """,
                    (
                        now_iso,
                        record["source"],
                        record["source_url"],
                        record["apply_url"],
                        record["ats_provider"],
                        canon_id,
                    ),
                )
            else:
                conn.execute(
                    "UPDATE jobs SET last_seen_at = ?, consecutive_misses = 0, status = 'active' WHERE id = ?",
                    (now_iso, canon_id),
                )

            conn.execute(
                """
                INSERT INTO job_sources (canonical_job_id, source_name, source_url, apply_url, canonical_url, external_key, rank_priority, first_seen_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(canonical_job_id, canonical_url) DO UPDATE SET last_seen_at = excluded.last_seen_at
                """,
                (
                    canon_id,
                    record["source"],
                    record["source_url"],
                    record["apply_url"],
                    ident.canonical_url or record["apply_url"],
                    ident.external_key,
                    ident.source_rank_priority,
                    now_iso,
                    now_iso,
                ),
            )
            return False, None

        cursor = conn.execute(
            """
            INSERT INTO jobs (
                id, source, source_url, title, company, location, remote,
                job_type, domain_tags, salary_min, salary_max, salary_currency,
                description, apply_url, posted_date, discovered_at, hash,
                seniority_level, skills_required, salary_display,
                salary_inr_lpa_min, salary_inr_lpa_max, company_category,
                logo_url, min_exp_years, max_exp_years, exp_confidence,
                is_in_office_india, stipend_inr_monthly, credibility_score, ats_provider,
                canonical_id, canonical_key, comp_raw_min, comp_raw_max,
                comp_currency, comp_period, fx_rate_used, fx_timestamp,
                normalized_monthly_inr, first_seen_at, last_seen_at, status,
                consecutive_misses, link_status
            ) VALUES (
                :id, :source, :source_url, :title, :company, :location, :remote,
                :job_type, :domain_tags, :salary_min, :salary_max, :salary_currency,
                :description, :apply_url, :posted_date, :discovered_at, :hash,
                :seniority_level, :skills_required, :salary_display,
                :salary_inr_lpa_min, :salary_inr_lpa_max, :company_category,
                :logo_url, :min_exp_years, :max_exp_years, :exp_confidence,
                :is_in_office_india, :stipend_inr_monthly, :credibility_score, :ats_provider,
                :canonical_id, :canonical_key, :comp_raw_min, :comp_raw_max,
                :comp_currency, :comp_period, :fx_rate_used, :fx_timestamp,
                :normalized_monthly_inr, :first_seen_at, :last_seen_at, :status,
                :consecutive_misses, :link_status
            )
            """,
            record,
        )
        new_rowid = cursor.lastrowid

        conn.execute(
            """
            INSERT OR IGNORE INTO job_sources (
                canonical_job_id, source_name, source_url, apply_url, canonical_url,
                external_key, rank_priority, first_seen_at, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record["id"],
                record["source"],
                record["source_url"],
                record["apply_url"],
                ident.canonical_url or record["apply_url"],
                ident.external_key,
                ident.source_rank_priority,
                now_iso,
                now_iso,
            ),
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO raw_job_snapshots (job_id, source, payload_json, captured_at)
            VALUES (?, ?, ?, ?)
            """,
            (
                record["id"],
                record["source"],
                json.dumps(
                    {
                        "title": record["title"],
                        "company": record["company"],
                        "location": record["location"],
                        "description": record["description"][:4000],
                        "apply_url": record["apply_url"],
                    }
                ),
                now_iso,
            ),
        )

        # Emit transactional outbox event inside the same atomic commit
        matched_sub = match_subscription(record["title"], record["company"], active_subs)
        event_type = "watchlist_match" if matched_sub else "job_discovered"
        outbox_payload = {
            "id": record["id"],
            "title": record["title"],
            "company": record["company"],
            "location": record["location"],
            "remote": bool(record["remote"]),
            "job_type": record["job_type"],
            "apply_url": record["apply_url"],
            "source": record["source"],
            "seniority_level": record["seniority_level"],
            "stipend_inr_monthly": record["stipend_inr_monthly"],
            "matched_subscription": matched_sub,
        }
        conn.execute(
            """
            INSERT INTO outbox_events (event_type, aggregate_id, payload_json, status, attempts, next_retry_at, created_at)
            VALUES (?, ?, ?, 'pending', 0, ?, ?)
            """,
            (event_type, record["id"], json.dumps(outbox_payload), now_iso, now_iso),
        )
        return True, new_rowid

    def insert_job(self, job: JobEntry, keywords: list[str]) -> bool:
        prepared = self._prepare_job(job, keywords)
        if prepared is None:
            return False
        record, ident = prepared
        with self._write_conn() as conn:
            active_subs = [
                dict(r)
                for r in conn.execute("SELECT * FROM subscriptions WHERE active = 1 ORDER BY id ASC").fetchall()
            ]
            inserted, new_rowid = self._upsert_prepared_in_tx(conn, record, ident, active_subs)
            if inserted and new_rowid is not None:
                sync_fts_for_rowids(conn, [new_rowid])
            return inserted

    def insert_jobs_batch(self, jobs: list[JobEntry], keywords: list[str]) -> int:
        """Chunked batch upsert updating FTS5 once per batch rather than per row."""
        prepared_list = []
        for j in jobs:
            prep = self._prepare_job(j, keywords)
            if prep is not None:
                prepared_list.append(prep)
        if not prepared_list:
            return 0

        new_count = 0
        new_rowids: list[int] = []
        with self._write_conn() as conn:
            active_subs = [
                dict(r)
                for r in conn.execute("SELECT * FROM subscriptions WHERE active = 1 ORDER BY id ASC").fetchall()
            ]
            for record, ident in prepared_list:
                inserted, rowid = self._upsert_prepared_in_tx(conn, record, ident, active_subs)
                if inserted and rowid is not None:
                    new_count += 1
                    new_rowids.append(rowid)
            if new_rowids:
                sync_fts_for_rowids(conn, new_rowids)
        return new_count

    def mark_source_misses(self, source_name: str, seen_job_ids: set[str], expire_after: int = 3) -> dict[str, int]:
        """Advance lifecycle state for active jobs from an authoritative source not seen in this run."""
        transitioned_stale = 0
        transitioned_expired = 0
        with self._write_conn() as conn:
            rows = conn.execute(
                "SELECT id, consecutive_misses FROM jobs WHERE source = ? AND status IN ('active', 'stale')",
                (source_name,),
            ).fetchall()
            for r in rows:
                jid = r["id"]
                if jid in seen_job_ids:
                    continue
                misses = (r["consecutive_misses"] or 0) + 1
                new_status = "expired" if misses >= expire_after else "stale"
                conn.execute(
                    "UPDATE jobs SET consecutive_misses = ?, status = ? WHERE id = ?",
                    (misses, new_status, jid),
                )
                if new_status == "expired":
                    transitioned_expired += 1
                else:
                    transitioned_stale += 1
        return {"stale": transitioned_stale, "expired": transitioned_expired}

    def log_scrape_run(
        self,
        source: str,
        new_jobs: int,
        total_fetched: int,
        status: str = "ok",
        error: str = "",
        run_id: str = "",
        latency_ms: float = 0.0,
        http_status: int = 200,
        parse_errors: int = 0,
    ) -> None:
        with self._write_conn() as conn:
            conn.execute(
                """
                INSERT INTO scrape_runs (
                    source, run_at, new_jobs, total_fetched, status, error,
                    run_id, latency_ms, http_status, parse_errors
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source,
                    datetime.now(timezone.utc).isoformat(),
                    new_jobs,
                    total_fetched,
                    status,
                    error,
                    run_id,
                    latency_ms,
                    http_status,
                    parse_errors,
                ),
            )

    def get_scrape_history(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM scrape_runs ORDER BY run_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def get_http_cache(self, url: str) -> dict[str, str] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT etag, last_modified, git_sha FROM http_cache_state WHERE url = ?",
                (url,),
            ).fetchone()
            return dict(row) if row else None

    def set_http_cache(self, url: str, etag: str = "", last_modified: str = "", git_sha: str = "") -> None:
        with self._write_conn() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO http_cache_state (url, etag, last_modified, git_sha, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (url, etag, last_modified, git_sha, datetime.now(timezone.utc).isoformat()),
            )

    def fetch_pending_outbox(self, limit: int = 50) -> list[dict[str, Any]]:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM outbox_events
                WHERE status = 'pending' AND next_retry_at <= ?
                ORDER BY id ASC LIMIT ?
                """,
                (now_iso, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_outbox_sent(self, event_id: int) -> None:
        with self._write_conn() as conn:
            conn.execute(
                "UPDATE outbox_events SET status = 'sent', processed_at = ? WHERE id = ?",
                (datetime.now(timezone.utc).isoformat(), event_id),
            )

    def mark_outbox_retry(self, event_id: int, error: str, backoff_seconds: int = 60) -> None:
        next_dt = (datetime.now(timezone.utc) + timedelta(seconds=backoff_seconds)).isoformat()
        with self._write_conn() as conn:
            conn.execute(
                """
                UPDATE outbox_events
                SET attempts = attempts + 1,
                    next_retry_at = ?,
                    last_error = ?,
                    status = CASE WHEN attempts + 1 >= 5 THEN 'dead' ELSE 'pending' END
                WHERE id = ?
                """,
                (next_dt, error[:300], event_id),
            )

    def get_new_jobs(self, since: str, limit: int = 100) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE discovered_at > ? AND status != 'expired' ORDER BY discovered_at DESC LIMIT ?",
                (since, limit),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_new_jobs_count_since(self, since: str) -> int:
        with self._conn() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE discovered_at > ? AND status != 'expired'", (since,)
            ).fetchone()[0]

    def get_stats(self) -> dict[str, Any]:
        with self._conn() as conn:
            total = conn.execute("SELECT COUNT(*) FROM jobs WHERE status != 'expired'").fetchone()[0]
            internships = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE status != 'expired' AND job_type = 'internship'"
            ).fetchone()[0]
            by_type = conn.execute(
                "SELECT job_type, COUNT(*) as c FROM jobs WHERE status != 'expired' GROUP BY job_type"
            ).fetchall()
            return {
                "total": total,
                "internships": internships,
                "by_type": {r["job_type"]: r["c"] for r in by_type},
            }

    def _hydrate_job_row(
        self,
        row: sqlite3.Row | dict[str, Any],
        applied_ids: set[str],
        active_subs: list[dict[str, Any]],
        user_skills: list[str] | None = None,
    ) -> dict[str, Any]:
        item = dict(row)
        try:
            item["domain_tags"] = json.loads(item.get("domain_tags") or "[]")
        except Exception:
            item["domain_tags"] = []
        try:
            item["skills_required"] = json.loads(item.get("skills_required") or "[]")
        except Exception:
            item["skills_required"] = []

        loc = item.get("location")
        rem = item.get("remote")
        jt = item.get("job_type")
        tit = item.get("title", "")
        comp = item.get("company", "")
        is_ind = is_india_location(loc)
        is_tgt = is_target_opportunity(loc, rem, jt, tit)

        matched_sub = match_subscription(tit, comp, active_subs)
        item["is_india"] = is_ind
        item["is_in_office_india"] = bool(item.get("is_in_office_india", 0))
        item["stipend_inr_monthly"] = item.get("stipend_inr_monthly")
        item["credibility_score"] = item.get("credibility_score", 1.0)
        item["ats_provider"] = item.get("ats_provider", "")
        item["is_target_match"] = is_tgt
        item["is_subscribed_match"] = matched_sub is not None
        item["matched_subscription"] = matched_sub
        item["target_badge"] = (
            "India • In-Office Intern"
            if item["is_in_office_india"] and jt == "internship"
            else ("India • Cybersecurity" if is_ind else "Global • Cybersecurity")
        )
        item["application_routes"] = generate_application_routes(tit, comp, item.get("apply_url"))
        item["apply_url"] = item["application_routes"]["direct_url"]
        item["applied"] = item["id"] in applied_ids
        item["freshness_bucket"] = compute_freshness_bucket(item.get("posted_date"), item.get("discovered_at"))
        item["logo_url"] = item.get("logo_url") or ""
        item["min_exp_years"] = item.get("min_exp_years")

        if user_skills:
            match_res = score_job_match(item, user_skills, prefer_india=True)
            item["match_score"] = match_res["score"]
            item["matched_skills"] = match_res["matched_skills"]
            item["missing_skills"] = match_res["missing_skills"]
        return item

    def get_job_by_id(self, job_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not row:
                return None
            applied_row = conn.execute("SELECT * FROM applications WHERE job_id = ?", (job_id,)).fetchone()
            subs = self.get_active_subscriptions()
            data = self._hydrate_job_row(row, {job_id} if applied_row else set(), subs)
            data["applied"] = dict(applied_row) if applied_row else None
            sources = conn.execute(
                "SELECT source_name, apply_url, canonical_url, rank_priority, last_seen_at FROM job_sources WHERE canonical_job_id = ? ORDER BY rank_priority DESC",
                (job_id,),
            ).fetchall()
            data["provenance"] = [dict(s) for s in sources]
            return data

    def get_sources_stats(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT source, COUNT(*) as count, MAX(discovered_at) as last_seen
                FROM jobs WHERE status != 'expired'
                GROUP BY source ORDER BY count DESC
                """
            ).fetchall()
            return [
                {"source": r["source"], "count": r["count"], "last_seen": r["last_seen"], "status": "operational"}
                for r in rows
            ]

    def get_search_suggestions(self, q: str, limit: int = 10) -> dict[str, list[str]]:
        q_pattern = f"%{q}%"
        with self._conn() as conn:
            title_rows = conn.execute(
                "SELECT DISTINCT title FROM jobs WHERE status != 'expired' AND title LIKE ? LIMIT ?",
                (q_pattern, limit),
            ).fetchall()
            company_rows = conn.execute(
                "SELECT DISTINCT company FROM jobs WHERE status != 'expired' AND company LIKE ? LIMIT ?",
                (q_pattern, limit),
            ).fetchall()
            return {
                "titles": [r[0] for r in title_rows],
                "companies": [r[0] for r in company_rows],
            }

    def mark_applied(self, job_id: str, notes: str = "", status: str = "applied") -> bool:
        allowed_stages = {"wishlist", "applied", "interviewing", "offer", "rejected"}
        clean_status = status if status in allowed_stages else "applied"
        with self._write_conn() as conn:
            try:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO applications (job_id, applied_at, notes, status)
                    VALUES (?, ?, ?, ?)
                    """,
                    (job_id, datetime.now(timezone.utc).isoformat(), notes, clean_status),
                )
                return True
            except Exception:
                return False

    def unmark_applied(self, job_id: str) -> bool:
        with self._write_conn() as conn:
            conn.execute("DELETE FROM applications WHERE job_id = ?", (job_id,))
            return True

    def get_applications(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT j.*, a.applied_at, a.notes, a.status as app_status
                FROM applications a
                JOIN jobs j ON j.id = a.job_id
                ORDER BY a.applied_at DESC
                """
            ).fetchall()
            items = []
            for row in rows:
                item = dict(row)
                try:
                    item["domain_tags"] = json.loads(item.get("domain_tags") or "[]")
                except Exception:
                    item["domain_tags"] = []
                try:
                    item["skills_required"] = json.loads(item.get("skills_required") or "[]")
                except Exception:
                    item["skills_required"] = []
                item["application_routes"] = generate_application_routes(
                    item.get("title", ""), item.get("company", ""), item.get("apply_url")
                )
                items.append(item)
            return items

    def is_alert_sent(self, fingerprint: str) -> bool:
        with self._conn() as conn:
            row = conn.execute("SELECT 1 FROM sent_alerts WHERE fingerprint = ?", (fingerprint,)).fetchone()
            return row is not None

    def mark_alert_sent(self, fingerprint: str) -> None:
        with self._write_conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO sent_alerts (fingerprint, sent_at) VALUES (?, ?)",
                (fingerprint, datetime.now(timezone.utc).isoformat()),
            )

    def get_jobs_history_by_day(self, days: int = 30) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT DATE(discovered_at) as day, COUNT(*) as count
                FROM jobs
                WHERE status != 'expired' AND discovered_at >= DATE('now', ?)
                GROUP BY DATE(discovered_at)
                ORDER BY day ASC
                """,
                (f"-{int(days)} days",),
            ).fetchall()
            return [{"day": r["day"], "count": r["count"]} for r in rows]

    def add_subscription(self, company: str, role: str, notify_telegram: bool = True) -> int:
        with self._write_conn() as conn:
            now = datetime.now(timezone.utc).isoformat()
            cursor = conn.execute(
                "INSERT INTO subscriptions (company, role, active, notify_telegram, created_at) VALUES (?, ?, 1, ?, ?)",
                (company.strip(), role.strip(), 1 if notify_telegram else 0, now),
            )
            return int(cursor.lastrowid)

    def get_subscriptions(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM subscriptions ORDER BY created_at DESC").fetchall()
            subs = [dict(r) for r in rows]
            for s in subs:
                s["active"] = bool(s.get("active", 1))
                s["notify_telegram"] = bool(s.get("notify_telegram", 1))
                c = (s.get("company") or "").strip()
                r = (s.get("role") or "").strip()
                params: list[Any] = []
                where_parts = ["status != 'expired'"]
                if c and c != "*":
                    where_parts.append("company LIKE ?")
                    params.append(f"%{c}%")
                if r and r != "*":
                    where_parts.append("title LIKE ?")
                    params.append(f"%{r}%")
                where_sql = f"WHERE {' AND '.join(where_parts)}"
                cnt = conn.execute(f"SELECT COUNT(*) FROM jobs {where_sql}", tuple(params)).fetchone()[0]
                s["match_count"] = cnt
            return subs

    def get_active_subscriptions(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM subscriptions WHERE active = 1 ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]

    def delete_subscription(self, sub_id: int) -> bool:
        with self._write_conn() as conn:
            conn.execute("DELETE FROM subscriptions WHERE id = ?", (sub_id,))
            return True

    def toggle_subscription(self, sub_id: int) -> bool:
        with self._write_conn() as conn:
            conn.execute(
                "UPDATE subscriptions SET active = CASE WHEN active = 1 THEN 0 ELSE 1 END WHERE id = ?",
                (sub_id,),
            )
            return True

    def get_trends_summary(self, days: int = 30) -> dict[str, Any]:
        params: tuple[Any, ...] = (f"-{int(days)} days",) if days > 0 else ()
        where_time = "WHERE status != 'expired' AND discovered_at >= DATE('now', ?)" if days > 0 else "WHERE status != 'expired'"

        with self._conn() as conn:
            total = conn.execute(f"SELECT COUNT(*) FROM jobs {where_time}", params).fetchone()[0]
            if total == 0:
                return {
                    "total_jobs": 0,
                    "top_companies": [],
                    "top_roles": [],
                    "correlation_matrix": [],
                    "timeline": [],
                    "days": days,
                    "active_subscriptions_count": len(self.get_active_subscriptions()),
                }

            comp_rows = conn.execute(
                f"""
                SELECT company, COUNT(*) as c
                FROM jobs
                {where_time} AND company IS NOT NULL AND company != '' AND company != 'Unknown'
                GROUP BY company ORDER BY c DESC LIMIT 10
                """,
                params,
            ).fetchall()
            top_companies = [
                {"company": r["company"], "count": r["c"], "percentage": round((r["c"] / total) * 100, 1)}
                for r in comp_rows
            ]

            all_jobs = conn.execute(f"SELECT title, company FROM jobs {where_time}", params).fetchall()
            role_counts = {role_name: 0 for role_name in ROLE_BUCKETS}
            company_role_counts: dict[tuple[str, str], int] = {}
            top_comp_names = {c["company"].lower() for c in top_companies}

            for row in all_jobs:
                title = row["title"] or ""
                company = row["company"] or "Other"
                matched_roles = []
                for role_name, pat in ROLE_BUCKETS.items():
                    if re.search(pat, title, re.IGNORECASE):
                        role_counts[role_name] += 1
                        matched_roles.append(role_name)
                if company.lower() in top_comp_names and matched_roles:
                    for r_name in matched_roles:
                        key = (company, r_name)
                        company_role_counts[key] = company_role_counts.get(key, 0) + 1

            sorted_roles = sorted(
                [
                    {"role": k, "count": v, "percentage": round((v / total) * 100, 1)}
                    for k, v in role_counts.items()
                    if v > 0
                ],
                key=lambda x: -x["count"],
            )
            correlation_matrix = [
                {"company": comp, "role": role, "count": cnt, "percentage": round((cnt / total) * 100, 1)}
                for (comp, role), cnt in sorted(company_role_counts.items(), key=lambda x: -x[1])
            ][:20]

            timeline_rows = conn.execute(
                f"SELECT DATE(discovered_at) as day, COUNT(*) as count FROM jobs {where_time} GROUP BY DATE(discovered_at) ORDER BY day ASC",
                params,
            ).fetchall()
            timeline = [{"day": r["day"], "count": r["count"]} for r in timeline_rows]

            return {
                "total_jobs": total,
                "top_companies": top_companies,
                "top_roles": sorted_roles[:10],
                "correlation_matrix": correlation_matrix,
                "timeline": timeline,
                "days": days,
                "active_subscriptions_count": len(self.get_active_subscriptions()),
            }

    def get_jobs_filtered(
        self,
        search: str = "",
        job_type: str = "",
        domain: str = "",
        remote: bool | None = None,
        source: str = "",
        seniority: str = "",
        company_category: str = "",
        min_salary_lpa: float | None = None,
        sort_by: str = "newest",
        location_scope: str = "all",
        target_only: bool = False,
        page: int = 1,
        page_size: int = 24,
        freshness: str = "",
        max_exp: float | None = None,
        in_office_india: bool | None = None,
        cursor: str | None = None,
        user_skills: list[str] | None = None,
        include_expired: bool = False,
    ) -> dict[str, Any]:
        conditions: list[str] = []
        params: list[Any] = []

        if not include_expired:
            conditions.append("COALESCE(status, 'active') != 'expired'")

        if in_office_india is True:
            conditions.append("is_in_office_india = 1")
        elif in_office_india is False:
            conditions.append("is_in_office_india = 0")

        if search:
            # Parameterized LIKE fallback + FTS5 match when clean alphanumeric query
            clean_q = re.sub(r"[^\w\s\-]", " ", search.strip()).strip()
            fts_tokens = [f'"{tok}"*' for tok in clean_q.split() if tok]
            if fts_tokens:
                fts_expr = " AND ".join(fts_tokens)
                conditions.append("rowid IN (SELECT rowid FROM jobs_fts WHERE jobs_fts MATCH ?)")
                params.append(fts_expr)
            else:
                conditions.append("(title LIKE ? OR company LIKE ? OR location LIKE ? OR description LIKE ?)")
                sp = f"%{search.strip()}%"
                params.extend([sp, sp, sp, sp])

        if job_type and job_type != "all":
            conditions.append("job_type = ?")
            params.append(job_type)

        if seniority and seniority != "all":
            conditions.append("seniority_level = ?")
            params.append(seniority)

        if company_category and company_category != "all":
            conditions.append("company_category = ?")
            params.append(company_category)

        if min_salary_lpa is not None and min_salary_lpa > 0:
            conditions.append("COALESCE(salary_inr_lpa_max, normalized_monthly_inr * 12.0 / 100000.0) >= ?")
            params.append(min_salary_lpa)

        if max_exp is not None:
            conditions.append("(min_exp_years IS NULL OR min_exp_years <= ?)")
            params.append(max_exp)

        if freshness:
            now_dt = datetime.now(timezone.utc)
            delta_map = {"1h": timedelta(hours=1), "24h": timedelta(hours=24), "week": timedelta(days=7)}
            if freshness in delta_map:
                cutoff = (now_dt - delta_map[freshness]).isoformat()
                conditions.append("(discovered_at >= ? OR posted_date >= ?)")
                params.extend([cutoff, cutoff])

        if domain and domain != "all":
            conditions.append("domain_tags LIKE ?")
            params.append(f"%{domain.strip()}%")

        if remote is not None:
            conditions.append("remote = ?")
            params.append(1 if remote else 0)

        if source and source != "all":
            s_clean = source.strip()
            if s_clean.lower() in {"internshala", "wellfound", "linkedin", "remotive"}:
                conditions.append("LOWER(source) LIKE ?")
                params.append(f"%{s_clean.lower()}%")
            else:
                conditions.append("source = ?")
                params.append(s_clean)

        india_sql, india_params = _india_location_predicate()
        if location_scope == "india":
            conditions.append(india_sql)
            params.extend(india_params)
        elif location_scope == "global":
            conditions.append(f"NOT {india_sql}")
            params.extend(india_params)
        elif location_scope == "remote":
            conditions.append("(remote = 1 OR location LIKE '%Remote%' OR location LIKE '%Online%')")
        elif location_scope == "internship":
            conditions.append("(job_type = 'internship' OR seniority_level = 'internship')")
        elif location_scope == "india_in_office_internship":
            conditions.append("(is_in_office_india = 1 AND (job_type = 'internship' OR seniority_level = 'internship'))")
        elif location_scope == "fresher":
            conditions.append("(job_type != 'internship' AND seniority_level != 'internship')")
        elif location_scope == "subscriptions":
            active_subs = self.get_active_subscriptions()
            if not active_subs:
                conditions.append("1 = 0")
            else:
                sub_sqls = []
                for s in active_subs:
                    sc = (s.get("company") or "").strip()
                    sr = (s.get("role") or "").strip()
                    sub_parts = []
                    if sc and sc != "*":
                        sub_parts.append("company LIKE ?")
                        params.append(f"%{sc}%")
                    if sr and sr != "*":
                        sub_parts.append("title LIKE ?")
                        params.append(f"%{sr}%")
                    sub_sqls.append(f"({' AND '.join(sub_parts)})" if sub_parts else "1 = 1")
                conditions.append(f"({' OR '.join(sub_sqls)})")

        # Count total matching base filter before keyset cursor slicing
        base_where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        base_params = tuple(params)

        decoded_cursor = _decode_cursor(cursor) if sort_by in {"newest", "oldest"} else None
        if decoded_cursor:
            c_ts, c_id = decoded_cursor
            op = "<" if sort_by == "newest" else ">"
            conditions.append(f"(discovered_at {op} ? OR (discovered_at = ? AND id {op} ?))")
            params.extend([c_ts, c_ts, c_id])

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        sort_map = {
            "newest": "discovered_at DESC, id DESC",
            "oldest": "discovered_at ASC, id ASC",
            "title": "title ASC, id ASC",
            "company": "company ASC, id ASC",
            "salary_high": "COALESCE(normalized_monthly_inr, stipend_inr_monthly, salary_inr_lpa_max * 100000.0 / 12.0, -1) DESC, discovered_at DESC",
        }

        with self._conn() as conn:
            active_subs = self.get_active_subscriptions()
            applied_ids = {r[0] for r in conn.execute("SELECT job_id FROM applications").fetchall()}
            total = conn.execute(f"SELECT COUNT(*) FROM jobs {base_where}", base_params).fetchone()[0]

            if sort_by == "match_score" and user_skills:
                # Server-side match scoring across all matching rows (capped at 1500 for predictable latency)
                rows = conn.execute(
                    f"SELECT * FROM jobs {base_where} ORDER BY discovered_at DESC LIMIT 1500",
                    base_params,
                ).fetchall()
                scored_items = [
                    self._hydrate_job_row(r, applied_ids, active_subs, user_skills=user_skills) for r in rows
                ]
                scored_items.sort(key=lambda x: (-(x.get("match_score") or 0), x.get("discovered_at", "")), reverse=False)
                offset = max(0, (page - 1) * page_size)
                items = scored_items[offset : offset + page_size]
                next_cursor = None
            else:
                order_clause = f"ORDER BY {sort_map.get(sort_by, 'discovered_at DESC, id DESC')}"
                offset = 0 if decoded_cursor else max(0, (page - 1) * page_size)
                rows = conn.execute(
                    f"SELECT * FROM jobs {where_clause} {order_clause} LIMIT ? OFFSET ?",
                    tuple(params) + (page_size, offset),
                ).fetchall()
                items = [
                    self._hydrate_job_row(r, applied_ids, active_subs, user_skills=user_skills) for r in rows
                ]
                next_cursor = (
                    _encode_cursor(items[-1]["discovered_at"], items[-1]["id"])
                    if len(items) == page_size and sort_by in {"newest", "oldest"}
                    else None
                )

            total_pages = (total + page_size - 1) // page_size if total > 0 else 1
            return {
                "items": items,
                "total": total,
                "page": page,
                "page_size": page_size,
                "total_pages": total_pages,
                "next_cursor": next_cursor,
            }

    def get_detailed_stats(self) -> dict[str, Any]:
        with self._conn() as conn:
            total = conn.execute("SELECT COUNT(*) FROM jobs WHERE status != 'expired'").fetchone()[0]
            if total == 0:
                return {
                    "total": 0,
                    "internships": 0,
                    "in_office_india_internships": 0,
                    "freshers_count": 0,
                    "remote": 0,
                    "remote_pct": 0,
                    "target_count": 0,
                    "india_count": 0,
                    "global_count": 0,
                    "global_remote_intern_count": 0,
                    "by_type": {},
                    "by_source": {},
                    "top_companies": [],
                    "top_domains": {},
                    "last_scraped": None,
                    "by_seniority": {},
                    "by_company_category": {},
                    "salary_jobs_count": 0,
                    "applied_count": 0,
                }

            internships = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE status != 'expired' AND job_type = 'internship'"
            ).fetchone()[0]
            remote_count = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE status != 'expired' AND remote = 1"
            ).fetchone()[0]

            india_sql, india_params = _india_location_predicate()
            india_count = conn.execute(
                f"SELECT COUNT(*) FROM jobs WHERE status != 'expired' AND {india_sql}", india_params
            ).fetchone()[0]
            remote_intern_sql = "((job_type = 'internship' OR title LIKE '%intern%') AND (remote = 1 OR location LIKE '%Remote%' OR location LIKE '%Online%'))"
            global_remote_intern_count = conn.execute(
                f"SELECT COUNT(*) FROM jobs WHERE status != 'expired' AND NOT {india_sql} AND {remote_intern_sql}",
                india_params,
            ).fetchone()[0]

            by_type = {
                r["job_type"]: r["c"]
                for r in conn.execute(
                    "SELECT job_type, COUNT(*) as c FROM jobs WHERE status != 'expired' GROUP BY job_type ORDER BY c DESC"
                ).fetchall()
            }
            by_seniority = {
                r["seniority_level"]: r["c"]
                for r in conn.execute(
                    "SELECT seniority_level, COUNT(*) as c FROM jobs WHERE status != 'expired' GROUP BY seniority_level ORDER BY c DESC"
                ).fetchall()
            }
            by_company_category = {
                r["company_category"]: r["c"]
                for r in conn.execute(
                    "SELECT company_category, COUNT(*) as c FROM jobs WHERE status != 'expired' GROUP BY company_category ORDER BY c DESC"
                ).fetchall()
            }
            salary_jobs_count = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE status != 'expired' AND salary_display IS NOT NULL AND salary_display != ''"
            ).fetchone()[0]
            by_source = {
                r["source"]: r["c"]
                for r in conn.execute(
                    "SELECT source, COUNT(*) as c FROM jobs WHERE status != 'expired' GROUP BY source ORDER BY c DESC LIMIT 10"
                ).fetchall()
            }
            top_companies = [
                {"company": r["company"], "count": r["c"]}
                for r in conn.execute(
                    "SELECT company, COUNT(*) as c FROM jobs WHERE status != 'expired' AND company != 'Unknown' GROUP BY company ORDER BY c DESC LIMIT 10"
                ).fetchall()
            ]
            last_row = conn.execute(
                "SELECT discovered_at FROM jobs WHERE status != 'expired' ORDER BY discovered_at DESC LIMIT 1"
            ).fetchone()
            last_scraped = last_row[0] if last_row else None
            applied_count = conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0]

            domain_counts = self.get_domain_counts()
            top_domains = {d["tag"]: d["count"] for d in domain_counts[:8]}
            global_count = total - india_count
            freshers_count = total - internships
            in_office_india_internships = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE status != 'expired' AND is_in_office_india = 1 AND (job_type = 'internship' OR seniority_level = 'internship')"
            ).fetchone()[0]

            return {
                "total": total,
                "internships": internships,
                "in_office_india_internships": in_office_india_internships,
                "freshers_count": freshers_count,
                "remote": remote_count,
                "remote_pct": round((remote_count / total) * 100, 1) if total > 0 else 0,
                "target_count": total,
                "india_count": india_count,
                "global_count": global_count,
                "global_remote_intern_count": global_remote_intern_count,
                "by_type": by_type,
                "by_seniority": by_seniority,
                "by_company_category": by_company_category,
                "salary_jobs_count": salary_jobs_count,
                "by_source": by_source,
                "top_companies": top_companies,
                "top_domains": top_domains,
                "last_scraped": last_scraped,
                "applied_count": applied_count,
            }

    def get_domain_counts(self) -> list[dict[str, Any]]:
        tag_counts: dict[str, int] = {}
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT domain_tags FROM jobs WHERE status != 'expired' AND domain_tags IS NOT NULL AND domain_tags != '[]'"
            ).fetchall()
            for row in rows:
                try:
                    for t in json.loads(row[0]):
                        if t and len(t) > 1:
                            tag_counts[t] = tag_counts.get(t, 0) + 1
                except Exception:
                    continue
        sorted_tags = sorted(tag_counts.items(), key=lambda x: x[1], reverse=True)
        return [{"tag": k, "count": v} for k, v in sorted_tags]

    def backfill_enrichment(self) -> dict[str, int]:
        updated = 0
        with self._write_conn() as conn:
            rows = conn.execute(
                "SELECT id, title, company, description, job_type, salary_display, company_category FROM jobs"
            ).fetchall()
            for r in rows:
                jid = r["id"]
                desc = r["description"] or ""
                new_cat = classify_company(r["company"])
                comp = extract_compensation(desc, job_type=r["job_type"] or "")
                updates: list[str] = []
                params: list[Any] = []
                if new_cat != (r["company_category"] or "other"):
                    updates.append("company_category = ?")
                    params.append(new_cat)
                if comp.annual_inr_lpa_max is not None and not (r["salary_display"] or ""):
                    updates.extend([
                        "salary_display = ?",
                        "salary_inr_lpa_min = ?",
                        "salary_inr_lpa_max = ?",
                        "normalized_monthly_inr = ?",
                    ])
                    params.extend([
                        comp.salary_display,
                        comp.annual_inr_lpa_min,
                        comp.annual_inr_lpa_max,
                        comp.normalized_monthly_inr,
                    ])
                if updates:
                    params.append(jid)
                    conn.execute(f"UPDATE jobs SET {', '.join(updates)} WHERE id = ?", tuple(params))
                    updated += 1
        return {"updated": updated, "total": len(rows)}

    async def verify_and_purge_broken_links(self, limit: int = 50) -> dict[str, Any]:
        """
        Incrementally verify prioritized job links with SSRF guardrails.
        Marks only definitively 404/410/closed jobs as 'expired' (preserving applications FK history).
        Treats 403/405/429/999 anti-bot blocks as 'inconclusive' instead of falsely expiring.
        """
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT j.id, j.title, j.company, j.apply_url
                FROM jobs j
                LEFT JOIN applications a ON a.job_id = j.id
                WHERE j.status != 'expired'
                ORDER BY
                    CASE WHEN a.job_id IS NOT NULL THEN 0 ELSE 1 END,
                    COALESCE(j.last_verified_at, '') ASC,
                    j.discovered_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

        if not rows:
            return {"total": 0, "verified": 0, "expired": 0, "inconclusive": 0, "purged": 0}

        verifier = SmartLinkVerifier(concurrency=8, timeout_seconds=8.0)
        results = await verifier.verify_batch([dict(r) for r in rows])

        now_iso = datetime.now(timezone.utc).isoformat()
        expired_count = 0
        inconclusive_count = 0
        live_count = 0

        with self._write_conn() as conn:
            for res in results:
                if res.outcome == "expired":
                    expired_count += 1
                    conn.execute(
                        "UPDATE jobs SET status = 'expired', link_status = 'expired', last_verified_at = ? WHERE id = ?",
                        (now_iso, res.job_id),
                    )
                elif res.outcome == "inconclusive":
                    inconclusive_count += 1
                    conn.execute(
                        "UPDATE jobs SET link_status = 'inconclusive', last_verified_at = ? WHERE id = ?",
                        (now_iso, res.job_id),
                    )
                else:
                    live_count += 1
                    conn.execute(
                        "UPDATE jobs SET link_status = 'live', last_verified_at = ? WHERE id = ?",
                        (now_iso, res.job_id),
                    )

        return {
            "total": len(rows),
            "verified": live_count,
            "expired": expired_count,
            "inconclusive": inconclusive_count,
            "purged": expired_count,
        }

    def purge_expired_and_experienced_jobs(self, max_days: int = 14) -> dict[str, int]:
        """Transition expired/non-matching jobs safely; never delete rows linked in applications."""
        purged = 0
        archived = 0
        with self._write_conn() as conn:
            applied_ids = {r[0] for r in conn.execute("SELECT job_id FROM applications").fetchall()}
            rows = conn.execute(
                "SELECT id, title, description, job_type, posted_date, discovered_at, status FROM jobs WHERE status != 'expired'"
            ).fetchall()
            to_delete: list[str] = []
            to_archive: list[str] = []

            for r in rows:
                tit = r["title"] or ""
                desc = r["description"] or ""
                jt = (r["job_type"] or "").lower()
                is_intern = (jt == "internship") or ("intern" in tit.lower())
                invalid = (
                    not is_strictly_cyber_job(tit, desc)
                    or (is_intern and not is_fresher_or_intern(tit, desc, jt))
                    or not is_within_max_age(r["posted_date"], r["discovered_at"], max_days=max_days)
                )
                if invalid:
                    if r["id"] in applied_ids:
                        to_archive.append(r["id"])
                    else:
                        to_delete.append(r["id"])

            if to_archive:
                placeholders = ",".join("?" * len(to_archive))
                conn.execute(f"UPDATE jobs SET status = 'expired' WHERE id IN ({placeholders})", tuple(to_archive))
                archived = len(to_archive)

            if to_delete:
                chunk_size = 400
                for i in range(0, len(to_delete), chunk_size):
                    chunk = to_delete[i : i + chunk_size]
                    placeholders = ",".join("?" * len(chunk))
                    conn.execute(f"DELETE FROM jobs WHERE id IN ({placeholders})", tuple(chunk))
                purged = len(to_delete)
                rebuild_fts(conn)

        self.vacuum()
        return {"purged": purged, "archived": archived, "remaining": len(rows) - purged - archived}

    def vacuum(self) -> None:
        with self._write_conn() as conn:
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
        if self.total_runs == 0:
            return 1.0
        return self.successful_runs / self.total_runs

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

    def record_run(
        self, source_name: str, success: bool, jobs_found: int, new_jobs: int, latency_ms: float, error: str = ""
    ) -> None:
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
