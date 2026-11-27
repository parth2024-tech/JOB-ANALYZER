"""Scrape telemetry, HTTP cache state, canary throttling, and market trends repository."""
from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from app.db.connection import DBConnectionManager
from app.domain.normalization import INDIA_LOCATIONS, ROLE_BUCKETS


def india_location_predicate() -> tuple[str, tuple[str, ...]]:
    likes = " OR ".join(["LOWER(location) LIKE ?" for _ in INDIA_LOCATIONS])
    sql = f"(({likes}) AND LOWER(COALESCE(location, '')) NOT LIKE ? AND LOWER(COALESCE(location, '')) NOT LIKE ?)"
    params = tuple(f"%{city}%" for city in INDIA_LOCATIONS) + ("%indiana%", "%indianapolis%")
    return sql, params


class TelemetryRepository:
    def __init__(self, cm: DBConnectionManager):
        self.cm = cm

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
        with self.cm.write_conn() as conn:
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
        with self.cm.read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM scrape_runs ORDER BY run_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def get_http_cache(self, url: str) -> dict[str, str] | None:
        with self.cm.read_conn() as conn:
            row = conn.execute(
                "SELECT etag, last_modified, git_sha FROM http_cache_state WHERE url = ?",
                (url,),
            ).fetchone()
            return dict(row) if row else None

    def set_http_cache(self, url: str, etag: str = "", last_modified: str = "", git_sha: str = "") -> None:
        with self.cm.write_conn() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO http_cache_state (url, etag, last_modified, git_sha, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (url, etag, last_modified, git_sha, datetime.now(timezone.utc).isoformat()),
            )

    def filter_unthrottled_anomalies(
        self, anomalies: list[dict[str, Any]], cooldown_hours: int = 24
    ) -> list[dict[str, Any]]:
        """Filter anomalies to those not alerted within cooldown_hours, and stamp alerted_at."""
        if not anomalies:
            return []
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=cooldown_hours)).isoformat()
        now_iso = datetime.now(timezone.utc).isoformat()
        to_send: list[dict[str, Any]] = []
        with self.cm.write_conn() as conn:
            for item in anomalies:
                src = str(item.get("source", ""))
                if not src:
                    continue
                row = conn.execute(
                    "SELECT alerted_at FROM canary_alert_log WHERE source = ?", (src,)
                ).fetchone()
                if row and (row["alerted_at"] or "") > cutoff:
                    continue
                conn.execute(
                    "INSERT OR REPLACE INTO canary_alert_log (source, alerted_at) VALUES (?, ?)",
                    (src, now_iso),
                )
                to_send.append(item)
        return to_send

    def get_sources_stats(self) -> list[dict[str, Any]]:
        with self.cm.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT source, COUNT(*) as count, MAX(discovered_at) as last_seen
                FROM jobs WHERE COALESCE(status, 'active') != 'expired'
                GROUP BY source ORDER BY count DESC
                """
            ).fetchall()
            return [
                {"source": r["source"], "count": r["count"], "last_seen": r["last_seen"], "status": "operational"}
                for r in rows
            ]

    def get_jobs_history_by_day(self, days: int = 30) -> list[dict[str, Any]]:
        with self.cm.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT DATE(discovered_at) as day, COUNT(*) as count
                FROM jobs
                WHERE COALESCE(status, 'active') != 'expired' AND discovered_at >= DATE('now', ?)
                GROUP BY DATE(discovered_at) ORDER BY day ASC
                """,
                (f"-{int(days)} days",),
            ).fetchall()
            return [{"day": r["day"], "count": r["count"]} for r in rows]

    def get_domain_counts(self) -> list[dict[str, Any]]:
        tag_counts: dict[str, int] = {}
        with self.cm.read_conn() as conn:
            rows = conn.execute(
                "SELECT domain_tags FROM jobs WHERE COALESCE(status, 'active') != 'expired' AND domain_tags IS NOT NULL AND domain_tags != '[]'"
            ).fetchall()
            for row in rows:
                try:
                    for t in json.loads(row[0]):
                        if t and len(t) > 1:
                            tag_counts[t] = tag_counts.get(t, 0) + 1
                except Exception:
                    continue
        return [{"tag": k, "count": v} for k, v in sorted(tag_counts.items(), key=lambda x: x[1], reverse=True)]

    def get_stats(self) -> dict[str, Any]:
        with self.cm.read_conn() as conn:
            total = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE COALESCE(status, 'active') != 'expired'"
            ).fetchone()[0]
            internships = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE COALESCE(status, 'active') != 'expired' AND job_type = 'internship'"
            ).fetchone()[0]
            by_type = conn.execute(
                "SELECT job_type, COUNT(*) as c FROM jobs WHERE COALESCE(status, 'active') != 'expired' GROUP BY job_type"
            ).fetchall()
            return {
                "total": total,
                "internships": internships,
                "by_type": {r["job_type"]: r["c"] for r in by_type},
            }

    def get_detailed_stats(self) -> dict[str, Any]:
        with self.cm.read_conn() as conn:
            active_cond = "COALESCE(status, 'active') != 'expired' AND COALESCE(triage_status, 'inbox') != 'dismissed'"
            total = conn.execute(f"SELECT COUNT(*) FROM jobs WHERE {active_cond}").fetchone()[0]
            if total == 0:
                return {
                    "total": 0, "internships": 0, "in_office_india_internships": 0,
                    "freshers_count": 0, "remote": 0, "remote_pct": 0,
                    "target_count": 0, "india_count": 0, "global_count": 0,
                    "global_remote_intern_count": 0, "filtered_out_count": 0,
                    "by_type": {}, "by_source": {}, "top_companies": [],
                    "top_domains": {}, "last_scraped": None,
                    "by_seniority": {}, "by_company_category": {},
                    "salary_jobs_count": 0, "applied_count": 0,
                }

            internships = conn.execute(
                f"SELECT COUNT(*) FROM jobs WHERE {active_cond} AND job_type = 'internship'"
            ).fetchone()[0]
            remote_count = conn.execute(
                f"SELECT COUNT(*) FROM jobs WHERE {active_cond} AND remote = 1"
            ).fetchone()[0]

            india_sql, india_params = india_location_predicate()
            india_count = conn.execute(
                f"SELECT COUNT(*) FROM jobs WHERE {active_cond} AND {india_sql}", india_params
            ).fetchone()[0]
            remote_intern_sql = "((job_type = 'internship' OR title LIKE '%intern%') AND (remote = 1 OR location LIKE '%Remote%' OR location LIKE '%Online%'))"
            global_remote_intern_count = conn.execute(
                f"SELECT COUNT(*) FROM jobs WHERE {active_cond} AND NOT {india_sql} AND {remote_intern_sql}",
                india_params,
            ).fetchone()[0]

            by_type = {
                r["job_type"]: r["c"]
                for r in conn.execute(
                    f"SELECT job_type, COUNT(*) as c FROM jobs WHERE {active_cond} GROUP BY job_type ORDER BY c DESC"
                ).fetchall()
            }
            by_seniority = {
                r["seniority_level"]: r["c"]
                for r in conn.execute(
                    f"SELECT seniority_level, COUNT(*) as c FROM jobs WHERE {active_cond} GROUP BY seniority_level ORDER BY c DESC"
                ).fetchall()
            }
            by_company_category = {
                r["company_category"]: r["c"]
                for r in conn.execute(
                    f"SELECT company_category, COUNT(*) as c FROM jobs WHERE {active_cond} GROUP BY company_category ORDER BY c DESC"
                ).fetchall()
            }
            salary_jobs_count = conn.execute(
                f"SELECT COUNT(*) FROM jobs WHERE {active_cond} AND salary_display IS NOT NULL AND salary_display != ''"
            ).fetchone()[0]
            by_source = {
                r["source"]: r["c"]
                for r in conn.execute(
                    f"SELECT source, COUNT(*) as c FROM jobs WHERE {active_cond} GROUP BY source ORDER BY c DESC LIMIT 10"
                ).fetchall()
            }
            top_companies = [
                {"company": r["company"], "count": r["c"]}
                for r in conn.execute(
                    f"SELECT company, COUNT(*) as c FROM jobs WHERE {active_cond} AND company != 'Unknown' GROUP BY company ORDER BY c DESC LIMIT 10"
                ).fetchall()
            ]
            last_row = conn.execute(
                f"SELECT discovered_at FROM jobs WHERE {active_cond} ORDER BY discovered_at DESC LIMIT 1"
            ).fetchone()
            applied_count = conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0]
            filtered_out_count = conn.execute(
                f"SELECT COUNT(*) FROM jobs WHERE {active_cond} AND COALESCE(eligibility_passed, 1) = 0"
            ).fetchone()[0]
            in_office_india_internships = conn.execute(
                f"SELECT COUNT(*) FROM jobs WHERE {active_cond} AND is_in_office_india = 1 AND (job_type = 'internship' OR seniority_level = 'internship')"
            ).fetchone()[0]

            top_domains = {d["tag"]: d["count"] for d in self.get_domain_counts()[:8]}
            return {
                "total": total,
                "internships": internships,
                "in_office_india_internships": in_office_india_internships,
                "freshers_count": total - internships,
                "remote": remote_count,
                "remote_pct": round((remote_count / total) * 100, 1) if total > 0 else 0,
                "target_count": total,
                "india_count": india_count,
                "global_count": total - india_count,
                "global_remote_intern_count": global_remote_intern_count,
                "filtered_out_count": filtered_out_count,
                "by_type": by_type,
                "by_seniority": by_seniority,
                "by_company_category": by_company_category,
                "salary_jobs_count": salary_jobs_count,
                "by_source": by_source,
                "top_companies": top_companies,
                "top_domains": top_domains,
                "last_scraped": last_row[0] if last_row else None,
                "applied_count": applied_count,
            }

    def get_trends_summary(self, days: int = 30) -> dict[str, Any]:
        params: tuple[Any, ...] = (f"-{int(days)} days",) if days > 0 else ()
        where_time = (
            "WHERE COALESCE(status, 'active') != 'expired' AND discovered_at >= DATE('now', ?)"
            if days > 0
            else "WHERE COALESCE(status, 'active') != 'expired'"
        )
        with self.cm.read_conn() as conn:
            active_subs = conn.execute("SELECT COUNT(*) FROM subscriptions WHERE active = 1").fetchone()[0]
            total = conn.execute(f"SELECT COUNT(*) FROM jobs {where_time}", params).fetchone()[0]
            if total == 0:
                return {
                    "total_jobs": 0, "top_companies": [], "top_roles": [],
                    "correlation_matrix": [], "timeline": [], "days": days,
                    "active_subscriptions_count": active_subs,
                }
            comp_rows = conn.execute(
                f"""
                SELECT company, COUNT(*) as c FROM jobs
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
            return {
                "total_jobs": total,
                "top_companies": top_companies,
                "top_roles": sorted_roles[:10],
                "correlation_matrix": correlation_matrix,
                "timeline": [{"day": r["day"], "count": r["count"]} for r in timeline_rows],
                "days": days,
                "active_subscriptions_count": active_subs,
            }

    def get_dead_slugs(self, min_404_streak: int = 3) -> list[dict[str, Any]]:
        """Identify configured sources with consecutive 404/410 or dead streaks for config.yaml hygiene."""
        with self.cm.read_conn() as conn:
            rows = conn.execute(
                "SELECT source, status, http_status, total_fetched, error, run_at FROM scrape_runs ORDER BY id DESC LIMIT 1500"
            ).fetchall()
        by_src: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in rows:
            by_src[r["source"]].append(dict(r))

        dead: list[dict[str, Any]] = []
        for src, runs in by_src.items():
            streak_404 = 0
            streak_zero = 0
            for r in runs:
                if r.get("http_status") in (404, 410):
                    streak_404 += 1
                else:
                    break
            for r in runs:
                if (r.get("total_fetched") or 0) == 0 and r.get("status") != "304":
                    streak_zero += 1
                else:
                    break
            if streak_404 >= min_404_streak or streak_zero >= (min_404_streak * 2):
                dead.append({
                    "source": src,
                    "streak_404": streak_404,
                    "streak_zero": streak_zero,
                    "last_run_at": runs[0]["run_at"],
                    "last_error": runs[0].get("error", ""),
                })
        return sorted(dead, key=lambda x: (-x["streak_404"], -x["streak_zero"]))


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

    def __init__(self, db: Any):
        self.db = db
        self._health: dict[str, SourceHealth] = {}

    def record_run(self, source_name: str, success: bool, jobs_found: int, new_jobs: int, latency_ms: float, error: str = "") -> None:
        h = self._health.setdefault(source_name, SourceHealth(name=source_name))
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
