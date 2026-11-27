"""Kanban application tracking repository."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from app.db.connection import DBConnectionManager
from app.domain.normalization import generate_application_routes

ALLOWED_STAGES = {"saved", "wishlist", "applied", "interviewing", "offer", "rejected"}


class ApplicationsRepository:
    def __init__(self, cm: DBConnectionManager):
        self.cm = cm

    def mark_applied(self, job_id: str, notes: str = "", status: str = "applied") -> bool:
        clean_status = status if status in ALLOWED_STAGES else "applied"
        with self.cm.write_conn() as conn:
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
        with self.cm.write_conn() as conn:
            conn.execute("DELETE FROM applications WHERE job_id = ?", (job_id,))
            return True

    def get_applications(self) -> list[dict[str, Any]]:
        with self.cm.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT j.*, a.applied_at, a.notes, a.status as app_status
                FROM applications a
                JOIN jobs j ON j.id = a.job_id
                ORDER BY a.applied_at DESC
                """
            ).fetchall()
            items: list[dict[str, Any]] = []
            for row in rows:
                item = dict(row)
                for key in ("domain_tags", "skills_required", "matched_skills", "missing_skills"):
                    try:
                        item[key] = json.loads(item.get(key) or "[]")
                    except Exception:
                        item[key] = []
                item["application_routes"] = generate_application_routes(
                    item.get("title", ""), item.get("company", ""), item.get("apply_url")
                )
                items.append(item)
            return items
