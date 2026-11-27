"""Outbox events, alert deduplication, and watchlist subscriptions repository."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from app.db.connection import DBConnectionManager


class OutboxRepository:
    def __init__(self, cm: DBConnectionManager):
        self.cm = cm

    def fetch_pending_outbox(self, limit: int = 50) -> list[dict[str, Any]]:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self.cm.read_conn() as conn:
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
        with self.cm.write_conn() as conn:
            conn.execute(
                "UPDATE outbox_events SET status = 'sent', processed_at = ? WHERE id = ?",
                (datetime.now(timezone.utc).isoformat(), event_id),
            )

    def mark_outbox_retry(self, event_id: int, error: str, backoff_seconds: int = 60) -> None:
        next_dt = (datetime.now(timezone.utc) + timedelta(seconds=backoff_seconds)).isoformat()
        with self.cm.write_conn() as conn:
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

    def is_alert_sent(self, fingerprint: str) -> bool:
        with self.cm.read_conn() as conn:
            row = conn.execute("SELECT 1 FROM sent_alerts WHERE fingerprint = ?", (fingerprint,)).fetchone()
            return row is not None

    def mark_alert_sent(self, fingerprint: str) -> None:
        with self.cm.write_conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO sent_alerts (fingerprint, sent_at) VALUES (?, ?)",
                (fingerprint, datetime.now(timezone.utc).isoformat()),
            )

    def add_subscription(self, company: str, role: str, notify_telegram: bool = True) -> int:
        with self.cm.write_conn() as conn:
            now = datetime.now(timezone.utc).isoformat()
            cursor = conn.execute(
                "INSERT INTO subscriptions (company, role, active, notify_telegram, created_at) VALUES (?, ?, 1, ?, ?)",
                (company.strip(), role.strip(), 1 if notify_telegram else 0, now),
            )
            return int(cursor.lastrowid)

    def get_subscriptions(self) -> list[dict[str, Any]]:
        with self.cm.read_conn() as conn:
            rows = conn.execute("SELECT * FROM subscriptions ORDER BY created_at DESC").fetchall()
            subs = [dict(r) for r in rows]
            for s in subs:
                s["active"] = bool(s.get("active", 1))
                s["notify_telegram"] = bool(s.get("notify_telegram", 1))
                c = (s.get("company") or "").strip()
                r = (s.get("role") or "").strip()
                params: list[Any] = []
                where_parts = ["COALESCE(status, 'active') != 'expired'"]
                if c and c != "*":
                    where_parts.append("company LIKE ?")
                    params.append(f"%{c}%")
                if r and r != "*":
                    where_parts.append("title LIKE ?")
                    params.append(f"%{r}%")
                where_sql = f"WHERE {' AND '.join(where_parts)}"
                s["match_count"] = conn.execute(
                    f"SELECT COUNT(*) FROM jobs {where_sql}", tuple(params)
                ).fetchone()[0]
            return subs

    def get_active_subscriptions(self) -> list[dict[str, Any]]:
        with self.cm.read_conn() as conn:
            rows = conn.execute("SELECT * FROM subscriptions WHERE active = 1 ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]

    def delete_subscription(self, sub_id: int) -> bool:
        with self.cm.write_conn() as conn:
            conn.execute("DELETE FROM subscriptions WHERE id = ?", (sub_id,))
            return True

    def toggle_subscription(self, sub_id: int) -> bool:
        with self.cm.write_conn() as conn:
            conn.execute(
                "UPDATE subscriptions SET active = CASE WHEN active = 1 THEN 0 ELSE 1 END WHERE id = ?",
                (sub_id,),
            )
            return True
