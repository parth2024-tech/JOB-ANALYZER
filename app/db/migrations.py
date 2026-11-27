"""Versioned, idempotent SQLite schema migrations."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Callable


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _column_exists(conn: sqlite3.Connection, table: str, col: str) -> bool:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(r[1] == col for r in rows)


def _add_column_if_missing(conn: sqlite3.Connection, table: str, col: str, col_def: str) -> None:
    if not _column_exists(conn, table, col):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_def}")


def _migration_001_baseline(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            source_url TEXT NOT NULL,
            title TEXT NOT NULL,
            company TEXT NOT NULL,
            location TEXT,
            remote INTEGER DEFAULT 0,
            job_type TEXT,
            domain_tags TEXT,
            salary_min INTEGER,
            salary_max INTEGER,
            salary_currency TEXT DEFAULT 'USD',
            description TEXT,
            apply_url TEXT,
            posted_date TEXT,
            discovered_at TEXT NOT NULL,
            hash TEXT NOT NULL UNIQUE,
            seniority_level TEXT DEFAULT 'mid',
            skills_required TEXT DEFAULT '[]',
            salary_display TEXT DEFAULT '',
            salary_inr_lpa_min REAL DEFAULT NULL,
            salary_inr_lpa_max REAL DEFAULT NULL,
            company_category TEXT DEFAULT 'other',
            logo_url TEXT DEFAULT '',
            min_exp_years REAL DEFAULT NULL,
            is_in_office_india INTEGER DEFAULT 0,
            stipend_inr_monthly REAL DEFAULT NULL,
            credibility_score REAL DEFAULT 1.0,
            ats_provider TEXT DEFAULT ''
        )
    """)
    for col, col_def in [
        ("seniority_level", "TEXT DEFAULT 'mid'"),
        ("skills_required", "TEXT DEFAULT '[]'"),
        ("salary_display", "TEXT DEFAULT ''"),
        ("salary_inr_lpa_min", "REAL DEFAULT NULL"),
        ("salary_inr_lpa_max", "REAL DEFAULT NULL"),
        ("company_category", "TEXT DEFAULT 'other'"),
        ("logo_url", "TEXT DEFAULT ''"),
        ("min_exp_years", "REAL DEFAULT NULL"),
        ("is_in_office_india", "INTEGER DEFAULT 0"),
        ("stipend_inr_monthly", "REAL DEFAULT NULL"),
        ("credibility_score", "REAL DEFAULT 1.0"),
        ("ats_provider", "TEXT DEFAULT ''"),
    ]:
        _add_column_if_missing(conn, "jobs", col, col_def)

    conn.execute("CREATE INDEX IF NOT EXISTS idx_hash ON jobs(hash)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_discovered ON jobs(discovered_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_company ON jobs(company)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_job_type ON jobs(job_type)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_seniority ON jobs(seniority_level)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_location_type_remote ON jobs(location, job_type, remote)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_company_category ON jobs(company_category)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_salary_lpa ON jobs(salary_inr_lpa_max)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_in_office_india ON jobs(is_in_office_india)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS scrape_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,
            run_at TEXT NOT NULL,
            new_jobs INTEGER DEFAULT 0,
            total_fetched INTEGER DEFAULT 0,
            status TEXT DEFAULT 'ok',
            error TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS applications (
            job_id TEXT PRIMARY KEY,
            applied_at TEXT NOT NULL,
            notes TEXT DEFAULT '',
            status TEXT DEFAULT 'applied'
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sent_alerts (
            fingerprint TEXT PRIMARY KEY,
            sent_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS subscriptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            company TEXT NOT NULL,
            role TEXT NOT NULL,
            active INTEGER DEFAULT 1,
            notify_telegram INTEGER DEFAULT 1,
            created_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_subscriptions_active ON subscriptions(active)")
    conn.execute("""
        CREATE VIRTUAL TABLE IF NOT EXISTS jobs_fts USING fts5(
            title, company, description, location,
            content=jobs, content_rowid=rowid
        )
    """)


def _migration_002_canonical_lifecycle(conn: sqlite3.Connection) -> None:
    for col, col_def in [
        ("canonical_id", "TEXT DEFAULT ''"),
        ("canonical_key", "TEXT DEFAULT ''"),
        ("comp_raw_min", "REAL DEFAULT NULL"),
        ("comp_raw_max", "REAL DEFAULT NULL"),
        ("comp_currency", "TEXT DEFAULT ''"),
        ("comp_period", "TEXT DEFAULT ''"),
        ("fx_rate_used", "REAL DEFAULT NULL"),
        ("fx_timestamp", "TEXT DEFAULT ''"),
        ("normalized_monthly_inr", "REAL DEFAULT NULL"),
        ("max_exp_years", "REAL DEFAULT NULL"),
        ("exp_confidence", "REAL DEFAULT 0.5"),
        ("first_seen_at", "TEXT DEFAULT ''"),
        ("last_seen_at", "TEXT DEFAULT ''"),
        ("last_verified_at", "TEXT DEFAULT ''"),
        ("status", "TEXT DEFAULT 'active'"),
        ("consecutive_misses", "INTEGER DEFAULT 0"),
        ("link_status", "TEXT DEFAULT 'unverified'"),
    ]:
        _add_column_if_missing(conn, "jobs", col, col_def)

    # Backfill lifecycle fields for pre-existing rows
    conn.execute("""
        UPDATE jobs
        SET first_seen_at = COALESCE(NULLIF(first_seen_at, ''), discovered_at),
            last_seen_at = COALESCE(NULLIF(last_seen_at, ''), discovered_at),
            canonical_id = COALESCE(NULLIF(canonical_id, ''), id),
            status = COALESCE(NULLIF(status, ''), 'active'),
            normalized_monthly_inr = COALESCE(
                normalized_monthly_inr,
                stipend_inr_monthly,
                CASE WHEN salary_inr_lpa_max IS NOT NULL THEN (salary_inr_lpa_max * 100000.0) / 12.0 ELSE NULL END
            )
        WHERE first_seen_at = '' OR first_seen_at IS NULL
           OR canonical_id = '' OR canonical_id IS NULL
           OR status = '' OR status IS NULL
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS job_sources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            canonical_job_id TEXT NOT NULL,
            source_name TEXT NOT NULL,
            source_url TEXT NOT NULL,
            apply_url TEXT NOT NULL,
            canonical_url TEXT NOT NULL,
            external_key TEXT DEFAULT '',
            rank_priority INTEGER DEFAULT 50,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            UNIQUE(canonical_job_id, canonical_url),
            FOREIGN KEY(canonical_job_id) REFERENCES jobs(id) ON DELETE CASCADE
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_job_sources_canonical ON job_sources(canonical_job_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_job_sources_ext ON job_sources(external_key)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS raw_job_snapshots (
            job_id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            captured_at TEXT NOT NULL,
            FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS http_cache_state (
            url TEXT PRIMARY KEY,
            etag TEXT DEFAULT '',
            last_modified TEXT DEFAULT '',
            git_sha TEXT DEFAULT '',
            updated_at TEXT NOT NULL
        )
    """)

    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_canonical_key ON jobs(canonical_key)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_norm_monthly ON jobs(normalized_monthly_inr)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_filter_combo ON jobs(status, job_type, seniority_level, discovered_at DESC)")


def _migration_003_outbox_and_fts_decoupling(conn: sqlite3.Connection) -> None:
    # Remove per-row FTS triggers so bulk ingestion updates FTS in a single post-batch pass
    conn.execute("DROP TRIGGER IF EXISTS jobs_ai")
    conn.execute("DROP TRIGGER IF EXISTS jobs_ad")
    conn.execute("DROP TRIGGER IF EXISTS jobs_au")

    for col, col_def in [
        ("run_id", "TEXT DEFAULT ''"),
        ("latency_ms", "REAL DEFAULT 0.0"),
        ("http_status", "INTEGER DEFAULT 200"),
        ("parse_errors", "INTEGER DEFAULT 0"),
    ]:
        _add_column_if_missing(conn, "scrape_runs", col, col_def)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS outbox_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT NOT NULL,
            aggregate_id TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            next_retry_at TEXT NOT NULL,
            created_at TEXT NOT NULL,
            processed_at TEXT DEFAULT '',
            last_error TEXT DEFAULT ''
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_outbox_pending ON outbox_events(status, next_retry_at)")

    # Ensure FTS index matches existing rows on migration
    conn.execute("INSERT INTO jobs_fts(jobs_fts) VALUES('rebuild')")


def _migration_004_profile_materialized_match_and_triage(conn: sqlite3.Connection) -> None:
    import json

    default_skills = json.dumps([
        "linux", "python", "wireshark", "nmap", "burp suite", "splunk", "owasp",
        "tcp/ip", "siem", "soc", "kali linux", "iso 27001", "incident response", "git",
    ])
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_profile (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            skills_json TEXT NOT NULL,
            target_locations_json TEXT NOT NULL DEFAULT '["india", "remote"]',
            min_stipend_inr REAL DEFAULT 0,
            prefer_internship INTEGER DEFAULT 1,
            include_global_remote INTEGER DEFAULT 1,
            muted_companies_json TEXT NOT NULL DEFAULT '[]',
            updated_at TEXT NOT NULL
        )
    """)
    conn.execute(
        """
        INSERT OR IGNORE INTO user_profile (id, skills_json, updated_at)
        VALUES (1, ?, ?)
        """,
        (default_skills, _now_iso()),
    )

    conn.execute("""
        CREATE TABLE IF NOT EXISTS canary_alert_log (
            source TEXT PRIMARY KEY,
            alerted_at TEXT NOT NULL
        )
    """)

    for col, col_def in [
        ("match_score", "INTEGER DEFAULT 50"),
        ("matched_skills", "TEXT DEFAULT '[]'"),
        ("missing_skills", "TEXT DEFAULT '[]'"),
        ("triage_status", "TEXT DEFAULT 'inbox'"),
        ("snoozed_until", "TEXT DEFAULT ''"),
        ("eligibility_passed", "INTEGER DEFAULT 1"),
        ("eligibility_reason", "TEXT DEFAULT ''"),
        ("jd_enriched", "INTEGER DEFAULT 0"),
    ]:
        _add_column_if_missing(conn, "jobs", col, col_def)

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_match_sort ON jobs(status, triage_status, eligibility_passed, match_score DESC, id DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_salary_sort ON jobs(status, triage_status, eligibility_passed, normalized_monthly_inr DESC, id DESC)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_triage ON jobs(triage_status, snoozed_until)")


def _migration_005_jd_fsm_and_triage_sync(conn: sqlite3.Connection) -> None:
    """Add JDEnricher finite-state columns, canonical company slug, and profile max_exp_years."""
    _add_column_if_missing(conn, "jobs", "jd_status", "TEXT NOT NULL DEFAULT 'pending'")
    _add_column_if_missing(conn, "jobs", "jd_retry_count", "INTEGER NOT NULL DEFAULT 0")
    _add_column_if_missing(conn, "jobs", "jd_next_retry_at", "TEXT DEFAULT ''")
    _add_column_if_missing(conn, "jobs", "canonical_company", "TEXT DEFAULT ''")
    _add_column_if_missing(conn, "user_profile", "max_exp_years", "REAL NOT NULL DEFAULT 2.5")

    conn.execute(
        "UPDATE jobs SET jd_status = 'native' WHERE jd_status = 'pending' AND (jd_enriched = 1 OR LENGTH(COALESCE(description, '')) >= 300)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_jd_fsm ON jobs(status, eligibility_passed, jd_status, jd_next_retry_at)"
    )


MIGRATIONS: list[tuple[int, str, Callable[[sqlite3.Connection], None]]] = [
    (1, "001_baseline", _migration_001_baseline),
    (2, "002_canonical_lifecycle", _migration_002_canonical_lifecycle),
    (3, "003_outbox_and_fts_decoupling", _migration_003_outbox_and_fts_decoupling),
    (4, "004_profile_materialized_match_and_triage", _migration_004_profile_materialized_match_and_triage),
    (5, "005_jd_fsm_and_triage_sync", _migration_005_jd_fsm_and_triage_sync),
]


def apply_migrations(conn: sqlite3.Connection) -> list[str]:
    """Apply all unapplied schema migrations in ascending order."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TEXT NOT NULL
        )
    """)
    applied = {
        row[0]
        for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
    }
    newly_applied: list[str] = []
    for version, name, fn in MIGRATIONS:
        if version in applied:
            continue
        fn(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
            (version, name, _now_iso()),
        )
        newly_applied.append(name)
    conn.commit()
    return newly_applied


def sync_fts_for_rowids(conn: sqlite3.Connection, rowids: list[int], is_update: bool = False) -> None:
    """Batch-sync jobs_fts for inserted/updated rowids without per-row triggers."""
    if not rowids:
        return
    if is_update:
        conn.execute("INSERT INTO jobs_fts(jobs_fts) VALUES('rebuild')")
        return
    placeholders = ",".join("?" for _ in rowids)
    rows = conn.execute(
        f"SELECT rowid, title, company, description, location FROM jobs WHERE rowid IN ({placeholders})",
        rowids,
    ).fetchall()
    conn.executemany(
        "INSERT INTO jobs_fts(rowid, title, company, description, location) VALUES (?, ?, ?, ?, ?)",
        [(r[0], r[1], r[2], r[3], r[4]) for r in rows],
    )


def fts_delete_row(conn: sqlite3.Connection, rowid: int, title: str, company: str, description: str, location: str) -> None:
    """Remove an existing external-content row from jobs_fts before updating/deleting it."""
    conn.execute(
        "INSERT INTO jobs_fts(jobs_fts, rowid, title, company, description, location) VALUES('delete', ?, ?, ?, ?, ?)",
        (rowid, title, company, description, location),
    )


def fts_insert_row(conn: sqlite3.Connection, rowid: int, title: str, company: str, description: str, location: str) -> None:
    """Insert an external-content row into jobs_fts."""
    conn.execute(
        "INSERT INTO jobs_fts(rowid, title, company, description, location) VALUES (?, ?, ?, ?, ?)",
        (rowid, title, company, description, location),
    )


def rebuild_fts(conn: sqlite3.Connection) -> None:
    """Rebuild FTS5 index in one pass after batch deletions or updates."""
    conn.execute("INSERT INTO jobs_fts(jobs_fts) VALUES('rebuild')")


def check_fts_integrity(conn: sqlite3.Connection) -> bool:
    """Verify FTS5 index row count matches jobs table and run FTS5 integrity-check."""
    try:
        jobs_cnt = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        fts_cnt = conn.execute("SELECT COUNT(*) FROM jobs_fts").fetchone()[0]
        if jobs_cnt != fts_cnt:
            return False
        conn.execute("INSERT INTO jobs_fts(jobs_fts) VALUES('integrity-check')")
        return True
    except sqlite3.DatabaseError:
        return False
