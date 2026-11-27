"""Single-writer jobs ingestion, canonical entity resolution, 3-state lifecycle miss tracking, and JD FSM."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from app.db.connection import DBConnectionManager
from app.db.fts_manager import FTSManager
from app.db.triage_repo import TriageRepository
from app.domain.eligibility import evaluate_eligibility
from app.domain.entity_resolution import extract_external_key, normalize_company_slug, resolve_canonical_identity
from app.domain.matcher import score_job_match
from app.domain.normalization import (
    INR_LPA_DIVISOR,
    classify_company,
    detect_seniority,
    extract_compensation,
    extract_experience,
    extract_skills,
    is_fresher_or_intern,
    is_in_office_india_opportunity,
    is_india_location,
    is_strictly_cyber_job,
    is_within_max_age,
    match_subscription,
)
from app.scraper.base import CrawlOutcome

SPA_ONLY_DOMAINS = ("myworkdayjobs.com", "wellfound.com")


class JobsWriteRepository:
    def __init__(self, cm: DBConnectionManager, triage_repo: TriageRepository | None = None):
        self.cm = cm
        self.triage = triage_repo or TriageRepository(cm)

    @staticmethod
    def _classify_job_type(title: str, description: str) -> str:
        text = (title + " " + description).lower()
        if any(w in text for w in ("intern", "internship", "co-op", "apprentice", "trainee")):
            return "internship"
        if any(w in text for w in ("contract", "freelance", "contractor")):
            return "contract"
        if "part-time" in text or "part time" in text:
            return "part-time"
        return "full-time"

    @staticmethod
    def _extract_domain_tags(text: str, keywords: list[str]) -> list[str]:
        t_low = text.lower()
        return [kw for kw in keywords if kw.lower() in t_low][:8]

    def _prepare_job(
        self,
        job: Any,
        keywords: list[str],
        profile: dict[str, Any],
    ) -> tuple[dict[str, Any], Any] | None:
        if not is_strictly_cyber_job(job.title, job.description):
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

        is_india = is_india_location(job.location)
        match_res = score_job_match(
            {
                "title": job.title,
                "description": job.description,
                "domain_tags": job.domain_tags,
                "skills_required": job.skills_required,
                "job_type": job.job_type,
                "seniority_level": job.seniority_level,
                "min_exp_years": job.min_exp_years,
                "is_india": is_india,
                "stipend_inr_monthly": job.stipend_inr_monthly,
                "salary_inr_lpa_max": comp.annual_inr_lpa_max,
            },
            profile.get("skills", []),
            prefer_india=True,
            prefer_internship=profile.get("prefer_internship", True),
        )
        elig = evaluate_eligibility(
            job.title,
            job.company,
            job.description,
            job.min_exp_years,
            muted_companies=set(profile.get("muted_companies", [])),
            max_exp_years=float(profile.get("max_exp_years", 2.5)),
        )

        has_native_jd = len((job.description or "").strip()) >= 300
        url_low = (clean_apply_url or job.apply_url or "").lower()
        jd_status = "native" if has_native_jd else ("skipped_spa" if any(d in url_low for d in SPA_ONLY_DOMAINS) else "pending")

        record = {
            "id": job.id,
            "source": job.source,
            "source_url": job.source_url,
            "title": job.title,
            "company": job.company,
            "canonical_company": normalize_company_slug(job.company),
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
            "match_score": match_res["score"],
            "matched_skills": json.dumps(match_res["matched_skills"]),
            "missing_skills": json.dumps(match_res["missing_skills"]),
            "triage_status": "inbox",
            "snoozed_until": "",
            "eligibility_passed": int(elig.passed),
            "eligibility_reason": elig.reason,
            "jd_enriched": 1 if has_native_jd else 0,
            "jd_status": jd_status,
            "jd_retry_count": 0,
            "jd_next_retry_at": "",
        }
        return record, ident

    def _upsert_prepared_in_tx(
        self,
        conn: sqlite3.Connection,
        record: dict[str, Any],
        ident: Any,
        active_subs: list[dict[str, Any]],
        *,
        is_cold_start: bool = False,
    ) -> tuple[bool, int | None]:
        now_iso = record["discovered_at"]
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
            _, _, existing_prio = extract_external_key(existing["apply_url"] or "")
            should_upgrade = ident.source_rank_priority > existing_prio and bool(record["apply_url"])

            if should_upgrade:
                conn.execute(
                    """
                    UPDATE jobs SET last_seen_at = ?, consecutive_misses = 0, status = 'active',
                        source = ?, source_url = ?, apply_url = ?, ats_provider = ?
                    WHERE id = ?
                    """,
                    (now_iso, record["source"], record["source_url"], record["apply_url"], record["ats_provider"], canon_id),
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
                id, source, source_url, title, company, canonical_company, location, remote,
                job_type, domain_tags, salary_min, salary_max, salary_currency,
                description, apply_url, posted_date, discovered_at, hash,
                seniority_level, skills_required, salary_display,
                salary_inr_lpa_min, salary_inr_lpa_max, company_category,
                logo_url, min_exp_years, max_exp_years, exp_confidence,
                is_in_office_india, stipend_inr_monthly, credibility_score, ats_provider,
                canonical_id, canonical_key, comp_raw_min, comp_raw_max,
                comp_currency, comp_period, fx_rate_used, fx_timestamp,
                normalized_monthly_inr, first_seen_at, last_seen_at, status,
                consecutive_misses, link_status, match_score, matched_skills,
                missing_skills, triage_status, snoozed_until, eligibility_passed,
                eligibility_reason, jd_enriched, jd_status, jd_retry_count, jd_next_retry_at
            ) VALUES (
                :id, :source, :source_url, :title, :company, :canonical_company, :location, :remote,
                :job_type, :domain_tags, :salary_min, :salary_max, :salary_currency,
                :description, :apply_url, :posted_date, :discovered_at, :hash,
                :seniority_level, :skills_required, :salary_display,
                :salary_inr_lpa_min, :salary_inr_lpa_max, :company_category,
                :logo_url, :min_exp_years, :max_exp_years, :exp_confidence,
                :is_in_office_india, :stipend_inr_monthly, :credibility_score, :ats_provider,
                :canonical_id, :canonical_key, :comp_raw_min, :comp_raw_max,
                :comp_currency, :comp_period, :fx_rate_used, :fx_timestamp,
                :normalized_monthly_inr, :first_seen_at, :last_seen_at, :status,
                :consecutive_misses, :link_status, :match_score, :matched_skills,
                :missing_skills, :triage_status, :snoozed_until, :eligibility_passed,
                :eligibility_reason, :jd_enriched, :jd_status, :jd_retry_count, :jd_next_retry_at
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
                json.dumps({
                    "title": record["title"],
                    "company": record["company"],
                    "location": record["location"],
                    "description": record["description"][:4000],
                    "apply_url": record["apply_url"],
                }),
                now_iso,
            ),
        )

        # Suppress per-job Telegram flood on initial DB/source cold start, still emit WS discovery
        if record["eligibility_passed"]:
            matched_sub = match_subscription(record["title"], record["company"], active_subs)
            event_type = "watchlist_match" if matched_sub else "job_discovered"
            outbox_payload = {
                "id": record["id"],
                "title": record["title"],
                "company": record["company"],
                "canonical_company": record["canonical_company"],
                "location": record["location"],
                "remote": bool(record["remote"]),
                "job_type": record["job_type"],
                "apply_url": record["apply_url"],
                "source": record["source"],
                "seniority_level": record["seniority_level"],
                "stipend_inr_monthly": record["stipend_inr_monthly"],
                "match_score": record["match_score"],
                "matched_subscription": matched_sub,
                "suppress_telegram": is_cold_start,
            }
            conn.execute(
                """
                INSERT INTO outbox_events (event_type, aggregate_id, payload_json, status, attempts, next_retry_at, created_at)
                VALUES (?, ?, ?, 'pending', 0, ?, ?)
                """,
                (event_type, record["id"], json.dumps(outbox_payload), now_iso, now_iso),
            )
        return True, new_rowid

    def insert_job(self, job: Any, keywords: list[str]) -> bool:
        profile = self.triage.get_user_profile()
        prepared = self._prepare_job(job, keywords, profile)
        if prepared is None:
            return False
        record, ident = prepared
        with self.cm.write_conn() as conn:
            active_subs = [
                dict(r)
                for r in conn.execute("SELECT * FROM subscriptions WHERE active = 1 ORDER BY id ASC").fetchall()
            ]
            inserted, new_rowid = self._upsert_prepared_in_tx(conn, record, ident, active_subs, is_cold_start=False)
            if inserted and new_rowid is not None:
                FTSManager.sync_inserted(conn, [new_rowid])
            return inserted

    def insert_jobs_batch(self, jobs: list[Any], keywords: list[str], *, cold_start: bool | None = None) -> int:
        profile = self.triage.get_user_profile()
        prepared_list = []
        for j in jobs:
            prep = self._prepare_job(j, keywords, profile)
            if prep is not None:
                prepared_list.append(prep)
        if not prepared_list:
            return 0

        new_count = 0
        new_rowids: list[int] = []
        with self.cm.write_conn() as conn:
            if cold_start is None:
                existing_total = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
                is_cold = existing_total == 0 or len(prepared_list) >= 150
            else:
                is_cold = cold_start

            active_subs = [
                dict(r)
                for r in conn.execute("SELECT * FROM subscriptions WHERE active = 1 ORDER BY id ASC").fetchall()
            ]
            for record, ident in prepared_list:
                ins, rid = self._upsert_prepared_in_tx(conn, record, ident, active_subs, is_cold_start=is_cold)
                if ins:
                    new_count += 1
                    if rid is not None:
                        new_rowids.append(rid)
            FTSManager.sync_inserted(conn, new_rowids)
        return new_count

    def mark_source_misses(
        self,
        source_name: str,
        seen_job_ids: set[str],
        expire_after: int = 3,
        outcome: CrawlOutcome | None = None,
        healthy_full_crawl: bool = True,
    ) -> dict[str, int]:
        """
        Exact three-state miss tracking:
        - COMPLETE_VALID: increments misses on absent rows EVEN if valid response returned []
        - UNCHANGED_304: touches last_seen_at for active jobs without advancing misses
        - DEGRADED_OR_BLOCKED: preserves all active listings untouched
        """
        resolved_outcome = outcome
        if resolved_outcome is None:
            resolved_outcome = CrawlOutcome.COMPLETE_VALID if healthy_full_crawl else CrawlOutcome.DEGRADED_OR_BLOCKED

        if resolved_outcome == CrawlOutcome.DEGRADED_OR_BLOCKED:
            return {"stale": 0, "expired": 0}

        now_iso = datetime.now(timezone.utc).isoformat()
        with self.cm.write_conn() as conn:
            if resolved_outcome == CrawlOutcome.UNCHANGED_304:
                conn.execute(
                    "UPDATE jobs SET last_seen_at = ? WHERE source = ? AND status IN ('active', 'stale')",
                    (now_iso, source_name),
                )
                return {"stale": 0, "expired": 0}

            transitioned_stale = 0
            transitioned_expired = 0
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

    def get_jobs_needing_jd_enrichment(self, limit: int = 25) -> list[dict[str, Any]]:
        """Return only eligible pending jobs due for Stage 2 detail enrichment."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self.cm.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT id, title, company, apply_url, description, job_type, jd_retry_count
                FROM jobs
                WHERE COALESCE(status, 'active') IN ('active', 'stale')
                  AND COALESCE(eligibility_passed, 1) = 1
                  AND jd_status = 'pending'
                  AND (jd_next_retry_at = '' OR jd_next_retry_at <= ?)
                  AND apply_url LIKE 'http%'
                ORDER BY discovered_at DESC
                LIMIT ?
                """,
                (now_iso, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_jd_attempt_result(self, job_id: str, new_status: str, *, backoff_hours: int = 0) -> None:
        """Advance JD FSM state for non-enriched outcomes (skipped_spa, retry backoff, failed_permanent)."""
        now = datetime.now(timezone.utc)
        with self.cm.write_conn() as conn:
            if new_status == "skipped_spa":
                conn.execute("UPDATE jobs SET jd_status = 'skipped_spa' WHERE id = ?", (job_id,))
                return
            row = conn.execute("SELECT jd_retry_count FROM jobs WHERE id = ?", (job_id,)).fetchone()
            retries = ((row["jd_retry_count"] or 0) + 1) if row else 1
            if retries >= 3 or new_status == "failed_permanent":
                conn.execute(
                    "UPDATE jobs SET jd_status = 'failed_permanent', jd_retry_count = ? WHERE id = ?",
                    (retries, job_id),
                )
            else:
                next_at = (now + timedelta(hours=backoff_hours or (2**retries))).isoformat()
                conn.execute(
                    "UPDATE jobs SET jd_retry_count = ?, jd_next_retry_at = ? WHERE id = ?",
                    (retries, next_at, job_id),
                )

    def apply_jd_enrichment(self, job_id: str, full_description: str, keywords: list[str]) -> bool:
        """Persist Stage 2 full JD, re-run YOE/comp/skills/match/eligibility, and sync FTS atomically."""
        if not full_description or len(full_description.strip()) < 100:
            return False
        profile = self.triage.get_user_profile()
        clean_desc = full_description.strip()[:5000]

        with self.cm.write_conn() as conn:
            row = conn.execute("SELECT rowid, * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not row:
                return False
            rid = row["rowid"]
            old_title, old_company, old_desc, old_loc = row["title"], row["company"], row["description"] or "", row["location"] or ""

            FTSManager.delete_row(conn, rid, old_title, old_company, old_desc, old_loc)

            comp = extract_compensation(f"{old_title} {clean_desc}", job_type=row["job_type"] or "")
            exp = extract_experience(old_title, clean_desc, row["job_type"] or "")
            skills = extract_skills(clean_desc)
            domain_tags = self._extract_domain_tags(f"{old_title} {clean_desc}", keywords)
            elig = evaluate_eligibility(
                old_title,
                old_company,
                clean_desc,
                exp.min_exp_years,
                muted_companies=set(profile.get("muted_companies", [])),
                max_exp_years=float(profile.get("max_exp_years", 2.5)),
            )
            match_res = score_job_match(
                {
                    "title": old_title,
                    "description": clean_desc,
                    "domain_tags": domain_tags,
                    "skills_required": skills,
                    "job_type": row["job_type"],
                    "seniority_level": row["seniority_level"],
                    "min_exp_years": exp.min_exp_years,
                    "is_india": is_india_location(old_loc),
                    "stipend_inr_monthly": comp.monthly_inr_stipend or row["stipend_inr_monthly"],
                    "salary_inr_lpa_max": comp.annual_inr_lpa_max or row["salary_inr_lpa_max"],
                },
                profile["skills"],
                prefer_india=True,
                prefer_internship=profile["prefer_internship"],
            )

            conn.execute(
                """
                UPDATE jobs SET
                    description = ?,
                    jd_enriched = 1,
                    jd_status = 'enriched',
                    skills_required = CASE WHEN ? != '[]' THEN ? ELSE skills_required END,
                    domain_tags = CASE WHEN ? != '[]' THEN ? ELSE domain_tags END,
                    min_exp_years = COALESCE(?, min_exp_years),
                    max_exp_years = COALESCE(?, max_exp_years),
                    exp_confidence = ?,
                    salary_display = CASE WHEN salary_display = '' AND ? != '' THEN ? ELSE salary_display END,
                    salary_inr_lpa_min = COALESCE(salary_inr_lpa_min, ?),
                    salary_inr_lpa_max = COALESCE(salary_inr_lpa_max, ?),
                    normalized_monthly_inr = COALESCE(normalized_monthly_inr, ?),
                    match_score = ?,
                    matched_skills = ?,
                    missing_skills = ?,
                    eligibility_passed = ?,
                    eligibility_reason = ?
                WHERE id = ?
                """,
                (
                    clean_desc,
                    json.dumps(skills),
                    json.dumps(skills),
                    json.dumps(domain_tags),
                    json.dumps(domain_tags),
                    exp.min_exp_years,
                    exp.max_exp_years,
                    exp.confidence,
                    comp.salary_display,
                    comp.salary_display,
                    comp.annual_inr_lpa_min,
                    comp.annual_inr_lpa_max,
                    comp.normalized_monthly_inr,
                    match_res["score"],
                    json.dumps(match_res["matched_skills"]),
                    json.dumps(match_res["missing_skills"]),
                    int(elig.passed),
                    elig.reason,
                    job_id,
                ),
            )
            FTSManager.insert_row(conn, rid, old_title, old_company, clean_desc, old_loc)
            return True

    def get_stale_links_for_verification(self, limit: int = 40) -> list[dict[str, Any]]:
        cutoff_24h = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        with self.cm.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT j.id, j.apply_url, j.title, j.company,
                       CASE WHEN a.job_id IS NOT NULL THEN 0 ELSE 1 END AS priority
                FROM jobs j
                LEFT JOIN applications a ON a.job_id = j.id
                WHERE j.status = 'active'
                  AND j.apply_url LIKE 'http%'
                  AND (COALESCE(j.last_verified_at, '') = '' OR j.last_verified_at < ?)
                ORDER BY priority ASC, j.last_verified_at ASC, j.discovered_at DESC
                LIMIT ?
                """,
                (cutoff_24h, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def apply_link_verification_results(self, results: list[Any]) -> dict[str, int]:
        now_iso = datetime.now(timezone.utc).isoformat()
        expired_count = inconclusive_count = live_count = 0
        with self.cm.write_conn() as conn:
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
            "total": len(results),
            "verified": live_count,
            "expired": expired_count,
            "inconclusive": inconclusive_count,
            "purged": expired_count,
        }

    def purge_expired_and_experienced_jobs(self, max_days: int = 14) -> dict[str, int]:
        purged = archived = 0
        with self.cm.write_conn() as conn:
            applied_ids = {r[0] for r in conn.execute("SELECT job_id FROM applications").fetchall()}
            rows = conn.execute(
                "SELECT id, title, description, job_type, posted_date, discovered_at FROM jobs WHERE COALESCE(status, 'active') != 'expired'"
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
                for i in range(0, len(to_delete), 400):
                    chunk = to_delete[i : i + 400]
                    placeholders = ",".join("?" * len(chunk))
                    conn.execute(f"DELETE FROM jobs WHERE id IN ({placeholders})", tuple(chunk))
                purged = len(to_delete)
                FTSManager.rebuild(conn)
        return {"purged": purged, "archived": archived, "remaining": len(rows) - purged - archived}
