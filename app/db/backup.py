"""Consistent SQLite online backup, integrity check, retention hygiene, and off-host sync."""
from __future__ import annotations

import argparse
import gzip
import os
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp
from loguru import logger


def create_online_backup(
    source_db: str | Path,
    target_path: str | Path,
    *,
    verify: bool = True,
    gzip_compress: bool = False,
) -> Path:
    """Use SQLite's online backup API for crash-consistent point-in-time snapshots."""
    src = Path(source_db)
    dst = Path(target_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_db = dst.with_suffix(".tmp.db") if gzip_compress else dst

    with sqlite3.connect(src, timeout=30) as src_conn, sqlite3.connect(tmp_db) as dst_conn:
        src_conn.backup(dst_conn)
        if verify:
            row = dst_conn.execute("PRAGMA integrity_check").fetchone()
            if not row or row[0] != "ok":
                raise RuntimeError(f"Backup integrity check failed: {row}")

    if gzip_compress:
        gz_path = dst if str(dst).endswith(".gz") else Path(f"{dst}.gz")
        with tmp_db.open("rb") as f_in, gzip.open(gz_path, "wb", compresslevel=6) as f_out:
            shutil.copyfileobj(f_in, f_out)
        tmp_db.unlink(missing_ok=True)
        return gz_path
    return dst


def create_verified_snapshot(
    source_db: str | Path,
    backup_dir: str | Path = "backups",
    sync_dir: str | Path | None = None,
    keep_rolling: int = 7,
) -> Path:
    """Create a timestamped, integrity-verified gzipped backup and mirror to external mount if configured."""
    bdir = Path(backup_dir)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    snap_path = create_online_backup(
        source_db,
        bdir / f"jobs_{stamp}.db.gz",
        verify=True,
        gzip_compress=True,
    )

    existing = sorted(bdir.glob("jobs_*.db.gz"), key=lambda p: p.stat().st_mtime, reverse=True)
    for stale in existing[keep_rolling:]:
        stale.unlink(missing_ok=True)

    target_sync = sync_dir or os.getenv("BACKUP_SYNC_DIR", "").strip()
    if target_sync:
        sdir = Path(target_sync)
        sdir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(snap_path, sdir / snap_path.name)

    return snap_path


async def push_offhost_telegram_backup(
    snap_path: str | Path,
    *,
    bot_token: str | None = None,
    chat_id: str | None = None,
) -> bool:
    """Upload compressed SQLite snapshot to dedicated Telegram backup channel/chat (zero extra infra)."""
    token = (bot_token or os.getenv("TELEGRAM_BOT_TOKEN", "")).strip()
    target_chat = (chat_id or os.getenv("TELEGRAM_BACKUP_CHAT_ID", "")).strip()
    if not (token and target_chat):
        return False

    path = Path(snap_path)
    if not path.exists() or path.stat().st_size > 48 * 1024 * 1024:
        return False

    url = f"https://api.telegram.org/bot{token}/sendDocument"
    data = aiohttp.FormData()
    data.add_field("chat_id", target_chat)
    data.add_field("caption", f"CyberSec Intel Grid verified SQLite backup: {path.name}")
    data.add_field("document", path.read_bytes(), filename=path.name, content_type="application/gzip")

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, data=data, timeout=aiohttp.ClientTimeout(total=30)) as resp:
                if resp.status == 200:
                    logger.info(f"Off-host Telegram backup uploaded: {path.name}")
                    return True
                logger.warning(f"Telegram backup upload failed ({resp.status})")
                return False
    except Exception as exc:
        logger.warning(f"Telegram backup upload error: {exc}")
        return False


def prune_retention(db_path: str | Path, keep_runs_days: int = 90, keep_raw_days: int = 14) -> dict[str, int]:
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
    parser.add_argument("--db", default=os.getenv("DB_PATH", "jobs.db"))
    parser.add_argument("--dir", default="backups")
    parser.add_argument("--sync-dir", default="")
    args = parser.parse_args()
    out = create_verified_snapshot(args.db, backup_dir=args.dir, sync_dir=args.sync_dir or None)
    print(f"Verified gzipped snapshot written to {out}")


if __name__ == "__main__":
    main()
