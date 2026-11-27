"""Consistent SQLite online backup and rolling retention maintenance."""
from __future__ import annotations

import argparse
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path


def create_online_backup(source_db: str | Path, target_path: str | Path) -> Path:
    """Use SQLite's online backup API for crash-consistent point-in-time snapshots."""
    src = Path(source_db)
    dst = Path(target_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(src, timeout=30) as src_conn, sqlite3.connect(dst) as dst_conn:
        src_conn.backup(dst_conn)
    return dst


def prune_retention(db_path: str | Path, keep_runs_days: int = 30, keep_raw_days: int = 14) -> dict[str, int]:
    """Prune old scrape telemetry and raw staging payloads while keeping applications intact."""
    now = datetime.now(timezone.utc)
    runs_cutoff = (now - timedelta(days=keep_runs_days)).isoformat()
    raw_cutoff = (now - timedelta(days=keep_raw_days)).isoformat()
    outbox_cutoff = (now - timedelta(days=7)).isoformat()

    with sqlite3.connect(db_path, timeout=20) as conn:
        conn.execute("BEGIN IMMEDIATE")
        c1 = conn.execute("DELETE FROM scrape_runs WHERE run_at < ?", (runs_cutoff,)).rowcount
        c2 = conn.execute(
            """
            DELETE FROM raw_job_snapshots
            WHERE captured_at < ?
              AND job_id NOT IN (SELECT job_id FROM applications)
            """,
            (raw_cutoff,),
        ).rowcount
        c3 = conn.execute(
            "DELETE FROM outbox_events WHERE status = 'sent' AND processed_at != '' AND processed_at < ?",
            (outbox_cutoff,),
        ).rowcount
        conn.commit()
    return {"pruned_runs": c1, "pruned_snapshots": c2, "pruned_outbox": c3}


def main() -> None:
    parser = argparse.ArgumentParser(description="SQLite online backup utility")
    parser.add_argument("--db", default="jobs.db")
    parser.add_argument("--out", default="backups/jobs_backup.db")
    args = parser.parse_args()
    out = create_online_backup(args.db, args.out)
    print(f"Online backup written to {out}")


if __name__ == "__main__":
    main()
