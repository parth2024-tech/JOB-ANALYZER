"""Read-only jobs query repository: FTS5 search, SQL cursor pagination, hydration, and suggestions."""
from __future__ import annotations

import base64
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from app.db.connection import DBConnectionManager
from app.db.telemetry_repo import india_location_predicate
from app.domain.normalization import (
    compute_freshness_bucket,
    generate_application_routes,
    is_india_location,
    is_target_opportunity,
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


class JobsQueryRepository:
    def __init__(self, cm: DBConnectionManager):
        self.cm = cm

    @staticmethod
    def hydrate_row(
        row: Any,
        app_map: dict[str, str],
        active_subs: list[dict[str, Any]],
    ) -> dict[str, Any]:
        d = dict(row)
        d["domain_tags"] = json.loads(d.get("domain_tags") or "[]")
        d["skills_required"] = json.loads(d.get("skills_required") or "[]")
        d["matched_skills"] = json.loads(d.get("matched_skills") or "[]")
        d["missing_skills"] = json.loads(d.get("missing_skills") or "[]")
        d["remote"] = bool(d.get("remote"))
        d["is_in_office_india"] = bool(d.get("is_in_office_india"))
        d["eligibility_passed"] = bool(d.get("eligibility_passed", 1))
        d["applied"] = d["id"] in app_map
        d["app_status"] = app_map.get(d["id"], "")
        d["freshness_bucket"] = compute_freshness_bucket(d.get("posted_date"), d.get("discovered_at"))
        d["is_india"] = is_india_location(d.get("location"))
        d["is_target_match"] = is_target_opportunity(d.get("location"), d.get("remote"), d.get("job_type"), d.get("title", ""))
        d["target_badge"] = "India (Office/WFH)" if d["is_india"] else ("Global Online Internship" if d["is_target_match"] else "")
        d["application_routes"] = generate_application_routes(d.get("title", ""), d.get("company", ""), d.get("apply_url", ""))
        matched_sub = match_subscription(d.get("title", ""), d.get("company", ""), active_subs)
        d["is_subscribed_match"] = bool(matched_sub)
        d["matched_subscription"] = matched_sub
        return d

    def get_new_jobs(self, since: str, limit: int = 100) -> list[dict[str, Any]]:
        with self.cm.read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE discovered_at > ? AND COALESCE(status, 'active') != 'expired' AND COALESCE(eligibility_passed, 1) = 1 AND COALESCE(triage_status, 'inbox') != 'dismissed' ORDER BY discovered_at DESC LIMIT ?",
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
            return {
                "titles": [r[0] for r in titles if r[0]],
                "companies": [r[0] for r in companies if r[0]],
            }

    def get_job_by_id(self, job_id: str) -> dict[str, Any] | None:
        with self.cm.read_conn() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not row:
                return None
            active_subs = [dict(r) for r in conn.execute("SELECT * FROM subscriptions WHERE active = 1 ORDER BY id ASC").fetchall()]
            app_row = conn.execute("SELECT job_id, status FROM applications WHERE job_id = ?", (job_id,)).fetchone()
            app_map = {app_row["job_id"]: app_row["status"]} if app_row else {}
            data = self.hydrate_row(row, app_map, active_subs)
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
            conditions.append("triage_status = 'snoozed' AND (snoozed_until = '' OR snoozed_until > ?)")
            params.append(now_iso)
        elif triage_view == "all":
            conditions.append("COALESCE(triage_status, 'inbox') != 'dismissed'")
        else:
            conditions.append("(COALESCE(triage_status, 'inbox') = 'inbox' OR (triage_status = 'snoozed' AND snoozed_until != '' AND snoozed_until <= ?))")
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
            app_map = {r["job_id"]: r["status"] for r in conn.execute("SELECT job_id, status FROM applications").fetchall()}
            total = conn.execute(f"SELECT COUNT(*) FROM jobs {base_where}", base_params).fetchone()[0]
            rows = conn.execute(
                f"SELECT * FROM jobs {where_clause} {order_clause} LIMIT ? OFFSET ?",
                tuple(params) + (page_size, offset),
            ).fetchall()
            items = [self.hydrate_row(r, app_map, active_subs) for r in rows]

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
