"""User profile, canonical company muting, inbox triage, self-healing snooze, and chunked rescoring."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from typing import Any

from app.db.connection import DBConnectionManager
from app.domain.eligibility import evaluate_eligibility
from app.domain.entity_resolution import normalize_company_slug
from app.domain.matcher import score_job_match
from app.domain.normalization import is_india_location


class TriageRepository:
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
                    "max_exp_years": 2.5,
                    "updated_at": "",
                }
            keys = row.keys()
            return {
                "skills": json.loads(row["skills_json"] or "[]"),
                "target_locations": json.loads(row["target_locations_json"] or "[]"),
                "min_stipend_inr": row["min_stipend_inr"] or 0,
                "prefer_internship": bool(row["prefer_internship"]),
                "include_global_remote": bool(row["include_global_remote"]),
                "muted_companies": json.loads(row["muted_companies_json"] or "[]"),
                "max_exp_years": float(row["max_exp_years"]) if "max_exp_years" in keys and row["max_exp_years"] is not None else 2.5,
                "updated_at": row["updated_at"],
            }

    def update_user_profile(
        self,
        skills: list[str] | None = None,
        muted_companies: list[str] | None = None,
        prefer_internship: bool | None = None,
        max_exp_years: float | None = None,
        *,
        rescore: bool = True,
    ) -> dict[str, Any]:
        current = self.get_user_profile()
        new_skills = [s.strip().lower() for s in (skills if skills is not None else current["skills"]) if s.strip()]

        if muted_companies is not None:
            canon_muted: list[str] = []
            for raw in muted_companies:
                val = raw.strip()
                if not val:
                    continue
                slug = normalize_company_slug(val)
                token = slug if slug != "unknown" else val.lower()
                if token not in canon_muted:
                    canon_muted.append(token)
        else:
            canon_muted = list(current["muted_companies"])

        pref_int = prefer_internship if prefer_internship is not None else current["prefer_internship"]
        max_yoe = float(max_exp_years) if max_exp_years is not None else float(current.get("max_exp_years", 2.5))
        now_iso = datetime.now(timezone.utc).isoformat()

        with self.cm.write_conn() as conn:
            conn.execute(
                """
                UPDATE user_profile
                SET skills_json = ?, muted_companies_json = ?, prefer_internship = ?, max_exp_years = ?, updated_at = ?
                WHERE id = 1
                """,
                (json.dumps(new_skills), json.dumps(canon_muted), int(pref_int), max_yoe, now_iso),
            )
        if rescore:
            self.rescore_all_jobs(new_skills, set(canon_muted), pref_int, max_exp_years=max_yoe)
        return self.get_user_profile()

    def mute_company(self, company: str, *, rescore: bool = True) -> dict[str, Any]:
        slug = normalize_company_slug(company)
        token = slug if slug != "unknown" else (company or "").strip().lower()
        profile = self.get_user_profile()
        muted = list(profile.get("muted_companies", []))
        if token and token not in muted:
            muted.append(token)
        return self.update_user_profile(muted_companies=muted, rescore=rescore)

    def _rescore_ids(
        self,
        job_ids: list[str],
        user_skills: list[str],
        muted_companies: set[str],
        prefer_internship: bool,
        max_exp_years: float,
    ) -> int:
        if not job_ids:
            return 0
        placeholders = ",".join("?" for _ in job_ids)
        updated = 0
        with self.cm.write_conn() as conn:
            rows = conn.execute(
                f"SELECT id, title, company, location, description, job_type, domain_tags, skills_required, min_exp_years, is_in_office_india, stipend_inr_monthly, salary_inr_lpa_max FROM jobs WHERE id IN ({placeholders})",
                tuple(job_ids),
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
                    max_exp_years=max_exp_years,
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

    def rescore_all_jobs(
        self,
        user_skills: list[str] | None = None,
        muted_companies: set[str] | None = None,
        prefer_internship: bool = True,
        max_exp_years: float | None = None,
        chunk_size: int = 100,
    ) -> int:
        """Recompute match_score & eligibility in bounded chunks over non-expired, non-dismissed jobs."""
        prof = self.get_user_profile()
        skills = prof["skills"] if user_skills is None else user_skills
        muted = set(prof["muted_companies"]) if muted_companies is None else muted_companies
        pref = prof["prefer_internship"] if user_skills is None else prefer_internship
        yoe = float(prof.get("max_exp_years", 2.5)) if max_exp_years is None else float(max_exp_years)

        with self.cm.read_conn() as conn:
            ids = [
                r[0]
                for r in conn.execute(
                    "SELECT id FROM jobs WHERE COALESCE(status, 'active') != 'expired' AND COALESCE(triage_status, 'inbox') != 'dismissed'"
                ).fetchall()
            ]
        total = 0
        for i in range(0, len(ids), chunk_size):
            total += self._rescore_ids(ids[i : i + chunk_size], skills, muted, pref, yoe)
        return total

    async def rescore_in_background(self, writer: Any = None, chunk_size: int = 100) -> int:
        """Non-blocking chunked background re-evaluation yielding writer lock between chunks."""
        prof = await asyncio.to_thread(self.get_user_profile)
        skills = prof["skills"]
        muted = set(prof["muted_companies"])
        pref = prof["prefer_internship"]
        yoe = float(prof.get("max_exp_years", 2.5))

        def _fetch_ids() -> list[str]:
            with self.cm.read_conn() as conn:
                return [
                    r[0]
                    for r in conn.execute(
                        "SELECT id FROM jobs WHERE COALESCE(status, 'active') != 'expired' AND COALESCE(triage_status, 'inbox') != 'dismissed'"
                    ).fetchall()
                ]

        ids = await asyncio.to_thread(_fetch_ids)
        total = 0
        for i in range(0, len(ids), chunk_size):
            batch = ids[i : i + chunk_size]
            if writer is not None:
                total += await writer.execute(lambda b=batch: self._rescore_ids(b, skills, muted, pref, yoe))
            else:
                total += await asyncio.to_thread(self._rescore_ids, batch, skills, muted, pref, yoe)
            await asyncio.sleep(0)
        return total

    def triage_job(self, job_id: str, action: str, snooze_days: int = 7) -> bool:
        now = datetime.now(timezone.utc)
        if action == "dismiss":
            status, until = "dismissed", ""
        elif action == "snooze":
            status, until = "snoozed", (now + timedelta(days=snooze_days)).isoformat()
        elif action == "restore":
            status, until = "inbox", ""
        else:
            return False

        with self.cm.write_conn() as conn:
            cur = conn.execute(
                "UPDATE jobs SET triage_status = ?, snoozed_until = ? WHERE id = ?",
                (status, until, job_id),
            )
            return cur.rowcount > 0

    def wake_expired_snoozes(self) -> int:
        """Self-healing sweep restoring snoozed jobs back to inbox once snoozed_until elapses."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self.cm.write_conn() as conn:
            cur = conn.execute(
                """
                UPDATE jobs
                SET triage_status = 'inbox', snoozed_until = ''
                WHERE triage_status = 'snoozed' AND snoozed_until != '' AND snoozed_until <= ?
                  AND COALESCE(status, 'active') != 'expired'
                """,
                (now_iso,),
            )
            return cur.rowcount
