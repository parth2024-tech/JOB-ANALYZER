"""Jobs CRUD, canonical entity resolution, materialized match scoring, FTS5 sync, and triage."""
from __future__ import annotations

import base64
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from app.db.connection import DBConnectionManager
from app.db.migrations import fts_delete_row, fts_insert_row, rebuild_fts, sync_fts_for_rowids
from app.db.telemetry_repo import india_location_predicate
from app.domain.eligibility import evaluate_eligibility
from app.domain.entity_resolution import extract_external_key, resolve_canonical_identity
from app.domain.matcher import score_job_match
from app.domain.normalization import (
    INR_LPA_DIVISOR,
    classify_company,
    compute_freshness_bucket,
    detect_seniority,
    extract_compensation,
    extract_experience,
    extract_skills,
    generate_application_routes,
    is_fresher_or_intern,
    is_in_office_india_opportunity,
    is_india_location,
    is_strictly_cyber_job,
    is_target_opportunity,
    is_within_max_age,
    match_subscription,
)


def _encode_cursor(sort_val: Any, jid: str) -> str:
    raw = json.dumps({"v": sort_val, "id": jid}).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_cursor(cursor: str | None) -> tuple[Any, str] | None:
    if not cursor:
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8"))
        jid = str(data.get("id", ""))
        return (data.get("v"), jid) if jid else None
    except Exception:
        return None


class JobsRepository:
    def __init__(self, cm: DBConnectionManager):
        self.cm = cm

    def get_user_profile(self) -> dict[str, Any]:
        with self.cm.read_conn() as conn:
            row = conn.execute("SELECT * FROM user_profile WHERE id = 1").fetchone()
            if not row:
                return {
                    "skills": [],
                    "target_locations": ["india", "remote"],
                    "min_stipend_inr": 0,
                    "prefer_internship": True,
                    "include_global_remote": True,
                    "muted_companies": [],
                }
            return {
                "skills": json.loads(row["skills_json"] or "[]"),
                "target_locations": json.loads(row["target_locations_json"] or "[]"),
                "min_stipend_inr": row["min_stipend_inr"] or 0,
                "prefer_internship": bool(row["prefer_internship"]),
                "include_global_remote": bool(row["include_global_remote"]),
                "muted_companies": json.loads(row["muted_companies_json"] or "[]"),
                "updated_at": row["updated_at"],
            }

    def update_user_profile(
        self,
        skills: list[str] | None = None,
        muted_companies: list[str] | None = None,
        prefer_internship: bool | None = None,
    ) -> dict[str, Any]:
        current = self.get_user_profile()
        new_skills = [s.strip().lower() for s in (skills if skills is not None else current["skills"]) if s.strip()]
        new_muted = [c.strip().lower() for c in (muted_companies if muted_companies is not None else current["muted_companies"]) if c.strip()]
        pref_int = prefer_internship if prefer_internship is not None else current["prefer_internship"]
        now_iso = datetime.now(timezone.utc).isoformat()

        with self.cm.write_conn() as conn:
            conn.execute(
                """
                UPDATE user_profile
                SET skills_json = ?, muted_companies_json = ?, prefer_internship = ?, updated_at = ?
                WHERE id = 1
                """,
                (json.dumps(new_skills), json.dumps(new_muted), int(pref_int), now_iso),
            )
        self.rescore_all_jobs(new_skills, set(new_muted), pref_int)
        return self.get_user_profile()

    def mute_company(self, company: str) -> dict[str, Any]:
        c_low = (company or "").strip().lower()
        profile = self.get_user_profile()
        muted = list(profile.get("muted_companies", []))
        if c_low and c_low not in muted:
            muted.append(c_low)
        return self.update_user_profile(muted_companies=muted)

    def rescore_all_jobs(
        self,
        user_skills: list[str] | None = None,
        muted_companies: set[str] | None = None,
        prefer_internship: bool = True,
    ) -> int:
        """Recompute materialized match_score and eligibility across active jobs."""
        if user_skills is None or muted_companies is None:
            prof = self.get_user_profile()
            user_skills = prof["skills"] if user_skills is None else user_skills
            muted_companies = set(prof["muted_companies"]) if muted_companies is None else muted_companies
            prefer_internship = prof["prefer_internship"]

        updated = 0
        with self.cm.write_conn() as conn:
            rows = conn.execute(
                "SELECT id, title, company, location, description, job_type, domain_tags, skills_required, min_exp_years, is_in_office_india, stipend_inr_monthly, salary_inr_lpa_max FROM jobs"
            ).fetchall()
            for r in rows:
                item = dict(r)
                item["is_india"] = is_india_location(item.get("location"))
                match_res = score_job_match(item, user_skills, prefer_india=True, prefer_internship=prefer_internship)
                elig = evaluate_eligibility(
                    item["title"],
                    item["company"],
                    item.get("description") or "",
                    item.get("min_exp_years"),
                    muted_companies=muted_companies,
                )
                conn.execute(
                    """
                    UPDATE jobs
                    SET match_score = ?, matched_skills = ?, missing_skills = ?,
                        eligibility_passed = ?, eligibility_reason = ?
                    WHERE id = ?
                    """,
                    (
                        match_res["score"],
                        json.dumps(match_res["matched_skills"]),
                        json.dumps(match_res["missing_skills"]),
                        int(elig.passed),
                        elig.reason,
                        item["id"],
                    ),
                )
                updated += 1
        return updated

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
        return [kw for kw in keywords if re.search(rf"\b{re.escape(kw.lower())}\b", text_lower)]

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
        temp_dict = {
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
        }
        match_res = score_job_match(
            temp_dict,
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
        )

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
            "match_score": match_res["score"],
            "matched_skills": json.dumps(match_res["matched_skills"]),
            "missing_skills": json.dumps(match_res["missing_skills"]),
            "triage_status": "inbox",
            "snoozed_until": "",
            "eligibility_passed": int(elig.passed),
            "eligibility_reason": elig.reason,
            "jd_enriched": 1 if len(job.description or "") >= 300 else 0,
        }
        return record, ident

    def _upsert_prepared_in_tx(
        self,
        conn: sqlite3.Connection,
        record: dict[str, Any],
        ident: Any,
        active_subs: list[dict[str, Any]],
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
                consecutive_misses, link_status, match_score, matched_skills,
                missing_skills, triage_status, snoozed_until, eligibility_passed,
                eligibility_reason, jd_enriched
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
                :consecutive_misses, :link_status, :match_score, :matched_skills,
                :missing_skills, :triage_status, :snoozed_until, :eligibility_passed,
                :eligibility_reason, :jd_enriched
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

        # Only emit outbox alerts if job passed personal eligibility gate
        if record["eligibility_passed"]:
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

    def insert_job(self, job: Any, keywords: list[str]) -> bool:
        profile = self.get_user_profile()
        prepared = self._prepare_job(job, keywords, profile)
        if prepared is None:
            return False
        record, ident = prepared
        with self.cm.write_conn() as conn:
            active_subs = [
                dict(r)
                for r in conn.execute("SELECT * FROM subscriptions WHERE active = 1 ORDER BY id ASC").fetchall()
            ]
            inserted, new_rowid = self._upsert_prepared_in_tx(conn, record, ident, active_subs)
            if inserted and new_rowid is not None:
                sync_fts_for_rowids(conn, [new_rowid])
            return inserted

    def insert_jobs_batch(self, jobs: list[Any], keywords: list[str]) -> int:
        profile = self.get_user_profile()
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

    def get_jobs_needing_jd_enrichment(self, limit: int = 25) -> list[dict[str, Any]]:
        """Select recently discovered active eligible jobs lacking rich JD text."""
        with self.cm.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT id, title, company, location, job_type, apply_url, description, domain_tags, skills_required
                FROM jobs
                WHERE COALESCE(status, 'active') = 'active'
                  AND COALESCE(jd_enriched, 0) = 0
                  AND COALESCE(eligibility_passed, 1) = 1
                  AND LENGTH(COALESCE(description, '')) < 300
                  AND apply_url LIKE 'http%'
                ORDER BY discovered_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def apply_jd_enrichment(self, job_id: str, full_description: str, keywords: list[str]) -> bool:
        """Persist fetched full JD, re-run YOE/salary/skills/match/eligibility, and sync FTS atomically."""
        if not full_description or len(full_description.strip()) < 100:
            return False
        profile = self.get_user_profile()
        clean_desc = full_description.strip()[:5000]

        with self.cm.write_conn() as conn:
            row = conn.execute("SELECT rowid, * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not row:
                return False
            rid = row["rowid"]
            old_title, old_company, old_desc, old_loc = row["title"], row["company"], row["description"] or "", row["location"] or ""

            # Delete old FTS entry first inside same transaction
            fts_delete_row(conn, rid, old_title, old_company, old_desc, old_loc)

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
            fts_insert_row(conn, rid, old_title, old_company, clean_desc, old_loc)
            return True

    def triage_job(self, job_id: str, action: str, snooze_days: int = 7) -> bool:
        """Apply fast personal triage: dismiss | snooze | restore."""
        if action not in {"dismiss", "snooze", "restore"}:
            return False
        with self.cm.write_conn() as conn:
            if action == "dismiss":
                conn.execute("UPDATE jobs SET triage_status = 'dismissed' WHERE id = ?", (job_id,))
            elif action == "snooze":
                until = (datetime.now(timezone.utc) + timedelta(days=snooze_days)).isoformat()
                conn.execute(
                    "UPDATE jobs SET triage_status = 'snoozed', snoozed_until = ? WHERE id = ?",
                    (until, job_id),
                )
            else:
                conn.execute(
                    "UPDATE jobs SET triage_status = 'inbox', snoozed_until = '' WHERE id = ?",
                    (job_id,),
                )
            return True

    def mark_source_misses(
        self,
        source_name: str,
        seen_job_ids: set[str],
        expire_after: int = 3,
        healthy_full_crawl: bool = True,
    ) -> dict[str, int]:
        """Advance lifecycle only on healthy, non-304, non-empty authoritative crawls."""
        if not healthy_full_crawl or not seen_job_ids:
            return {"stale": 0, "expired": 0}
        transitioned_stale = 0
        transitioned_expired = 0
        with self.cm.write_conn() as conn:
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

    def get_stale_links_for_verification(self, limit: int = 40) -> list[dict[str, Any]]:
        """Prioritize Kanban jobs and older listings (>24h) to avoid wasting checks on brand-new jobs."""
        cutoff_24h = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        with self.cm.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT j.id, j.title, j.company, j.apply_url
                FROM jobs j
                LEFT JOIN applications a ON a.job_id = j.id
                WHERE j.status != 'expired'
                  AND (a.job_id IS NOT NULL OR j.discovered_at < ?)
                ORDER BY
                    CASE WHEN a.job_id IS NOT NULL THEN 0 ELSE 1 END,
                    COALESCE(j.last_verified_at, '') ASC,
                    j.discovered_at ASC
                LIMIT ?
                """,
                (cutoff_24h, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def apply_link_verification_results(self, results: list[Any]) -> dict[str, int]:
        now_iso = datetime.now(timezone.utc).isoformat()
        expired_count = 0
        inconclusive_count = 0
        live_count = 0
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
        purged = 0
        archived = 0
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
                rebuild_fts(conn)
        return {"purged": purged, "archived": archived, "remaining": len(rows) - purged - archived}

    def get_new_jobs(self, since: str, limit: int = 100) -> list[dict[str, Any]]:
        with self.cm.read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE discovered_at > ? AND COALESCE(status, 'active') != 'expired' ORDER BY discovered_at DESC LIMIT ?",
                (since, limit),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_new_jobs_count_since(self, since: str) -> int:
        with self.cm.read_conn() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE discovered_at > ? AND COALESCE(status, 'active') != 'expired'",
                (since,),
            ).fetchone()[0]

    def get_search_suggestions(self, q: str, limit: int = 10) -> dict[str, list[str]]:
        qp = f"%{q}%"
        with self.cm.read_conn() as conn:
            titles = conn.execute(
                "SELECT DISTINCT title FROM jobs WHERE COALESCE(status, 'active') != 'expired' AND title LIKE ? LIMIT ?",
                (qp, limit),
            ).fetchall()
            companies = conn.execute(
                "SELECT DISTINCT company FROM jobs WHERE COALESCE(status, 'active') != 'expired' AND company LIKE ? LIMIT ?",
                (qp, limit),
            ).fetchall()
            return {"titles": [r[0] for r in titles], "companies": [r[0] for r in companies]}

    def _hydrate_row(
        self,
        row: sqlite3.Row | dict[str, Any],
        applied_ids: set[str],
        active_subs: list[dict[str, Any]],
    ) -> dict[str, Any]:
        item = dict(row)
        for key in ("domain_tags", "skills_required", "matched_skills", "missing_skills"):
            try:
                item[key] = json.loads(item.get(key) or "[]")
            except Exception:
                item[key] = []

        loc = item.get("location")
        rem = item.get("remote")
        jt = item.get("job_type")
        tit = item.get("title", "")
        comp = item.get("company", "")
        is_ind = is_india_location(loc)
        matched_sub = match_subscription(tit, comp, active_subs)

        item["is_india"] = is_ind
        item["is_in_office_india"] = bool(item.get("is_in_office_india", 0))
        item["is_target_match"] = is_target_opportunity(loc, rem, jt, tit)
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
        return item

    def get_job_by_id(self, job_id: str) -> dict[str, Any] | None:
        with self.cm.read_conn() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not row:
                return None
            applied_row = conn.execute("SELECT * FROM applications WHERE job_id = ?", (job_id,)).fetchone()
            subs = [dict(r) for r in conn.execute("SELECT * FROM subscriptions WHERE active = 1 ORDER BY id ASC").fetchall()]
            data = self._hydrate_row(row, {job_id} if applied_row else set(), subs)
            data["applied"] = dict(applied_row) if applied_row else None
            sources = conn.execute(
                "SELECT source_name, apply_url, canonical_url, rank_priority, last_seen_at FROM job_sources WHERE canonical_job_id = ? ORDER BY rank_priority DESC",
                (job_id,),
            ).fetchall()
            data["provenance"] = [dict(s) for s in sources]
            return data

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
        triage_view: str = "inbox",
        include_expired: bool = False,
    ) -> dict[str, Any]:
        conditions: list[str] = []
        params: list[Any] = []
        now_iso = datetime.now(timezone.utc).isoformat()

        if not include_expired:
            conditions.append("COALESCE(status, 'active') != 'expired'")

        if triage_view == "filtered_out":
            conditions.append("COALESCE(eligibility_passed, 1) = 0")
            conditions.append("COALESCE(triage_status, 'inbox') != 'dismissed'")
        elif triage_view == "dismissed":
            conditions.append("triage_status = 'dismissed'")
        elif triage_view == "snoozed":
            conditions.append("triage_status = 'snoozed'")
        elif triage_view == "all":
            conditions.append("COALESCE(triage_status, 'inbox') != 'dismissed'")
        else:
            # Default active inbox: exclude dismissed, active snoozes, and optionally filtered-out
            conditions.append("(COALESCE(triage_status, 'inbox') = 'inbox' OR (triage_status = 'snoozed' AND snoozed_until <= ?))")
            params.append(now_iso)
            conditions.append("COALESCE(eligibility_passed, 1) = 1")

        if in_office_india is True:
            conditions.append("is_in_office_india = 1")
        elif in_office_india is False:
            conditions.append("is_in_office_india = 0")

        if search:
            clean_q = re.sub(r"[^\w\s\-]", " ", search.strip()).strip()
            fts_tokens = [f'"{tok}"*' for tok in clean_q.split() if tok]
            if fts_tokens:
                conditions.append("rowid IN (SELECT rowid FROM jobs_fts WHERE jobs_fts MATCH ?)")
                params.append(" AND ".join(fts_tokens))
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
        if freshness in {"1h", "24h", "week"}:
            deltas = {"1h": timedelta(hours=1), "24h": timedelta(hours=24), "week": timedelta(days=7)}
            cutoff = (datetime.now(timezone.utc) - deltas[freshness]).isoformat()
            conditions.append("(discovered_at >= ? OR posted_date >= ?)")
            params.extend([cutoff, cutoff])
        if domain and domain != "all":
            conditions.append("domain_tags LIKE ?")
            params.append(f"%{domain.strip()}%")
        if remote is not None:
            conditions.append("remote = ?")
            params.append(1 if remote else 0)
        if source and source != "all":
            sc = source.strip()
            if sc.lower() in {"internshala", "wellfound", "linkedin", "remotive"}:
                conditions.append("LOWER(source) LIKE ?")
                params.append(f"%{sc.lower()}%")
            else:
                conditions.append("source = ?")
                params.append(sc)

        india_sql, india_params = india_location_predicate()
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
            with self.cm.read_conn() as c_sub:
                active_subs = [dict(r) for r in c_sub.execute("SELECT * FROM subscriptions WHERE active = 1 ORDER BY id ASC").fetchall()]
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

        base_where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        base_params = tuple(params)

        # Deterministic SQL cursor pagination across sort modes
        decoded = _decode_cursor(cursor)
        if decoded is not None:
            cv, cid = decoded
            if sort_by == "newest":
                conditions.append("(discovered_at < ? OR (discovered_at = ? AND id < ?))")
                params.extend([cv, cv, cid])
            elif sort_by == "oldest":
                conditions.append("(discovered_at > ? OR (discovered_at = ? AND id > ?))")
                params.extend([cv, cv, cid])
            elif sort_by == "match_score":
                conditions.append("(COALESCE(match_score, 0) < ? OR (COALESCE(match_score, 0) = ? AND id < ?))")
                params.extend([cv, cv, cid])
            elif sort_by == "salary_high":
                conditions.append(
                    "(COALESCE(normalized_monthly_inr, stipend_inr_monthly, salary_inr_lpa_max * 100000.0 / 12.0, -1) < ? "
                    "OR (COALESCE(normalized_monthly_inr, stipend_inr_monthly, salary_inr_lpa_max * 100000.0 / 12.0, -1) = ? AND id < ?))"
                )
                params.extend([cv, cv, cid])

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        sort_map = {
            "newest": "discovered_at DESC, id DESC",
            "oldest": "discovered_at ASC, id ASC",
            "title": "title ASC, id ASC",
            "company": "company ASC, id ASC",
            "match_score": "COALESCE(match_score, 0) DESC, id DESC",
            "salary_high": "CASE WHEN COALESCE(normalized_monthly_inr, stipend_inr_monthly, salary_inr_lpa_max) IS NULL THEN 1 ELSE 0 END ASC, COALESCE(normalized_monthly_inr, stipend_inr_monthly, salary_inr_lpa_max * 100000.0 / 12.0, -1) DESC, id DESC",
        }
        order_clause = f"ORDER BY {sort_map.get(sort_by, 'discovered_at DESC, id DESC')}"
        offset = 0 if decoded else max(0, (page - 1) * page_size)

        with self.cm.read_conn() as conn:
            active_subs = [dict(r) for r in conn.execute("SELECT * FROM subscriptions WHERE active = 1 ORDER BY id ASC").fetchall()]
            applied_ids = {r[0] for r in conn.execute("SELECT job_id FROM applications").fetchall()}
            total = conn.execute(f"SELECT COUNT(*) FROM jobs {base_where}", base_params).fetchone()[0]
            rows = conn.execute(
                f"SELECT * FROM jobs {where_clause} {order_clause} LIMIT ? OFFSET ?",
                tuple(params) + (page_size, offset),
            ).fetchall()
            items = [self._hydrate_row(r, applied_ids, active_subs) for r in rows]

            next_cursor = None
            if len(items) == page_size:
                last = items[-1]
                if sort_by in {"newest", "oldest"}:
                    next_cursor = _encode_cursor(last["discovered_at"], last["id"])
                elif sort_by == "match_score":
                    next_cursor = _encode_cursor(last.get("match_score") or 0, last["id"])
                elif sort_by == "salary_high":
                    sal_val = last.get("normalized_monthly_inr")
                    if sal_val is None and last.get("salary_inr_lpa_max") is not None:
                        sal_val = (last["salary_inr_lpa_max"] * 100000.0) / 12.0
                    next_cursor = _encode_cursor(sal_val if sal_val is not None else -1, last["id"])

            total_pages = (total + page_size - 1) // page_size if total > 0 else 1
            return {
                "items": items,
                "total": total,
                "page": page,
                "page_size": page_size,
                "total_pages": total_pages,
                "next_cursor": next_cursor,
            }
