"""SQLite connection management, migrations, FTS5 integrity verification, and single-writer guard."""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

from app.db.migrations import apply_migrations, check_fts_integrity, rebuild_fts


class DBConnectionManager:
    """Manages SQLite WAL connections, migrations, write lock, and FTS integrity."""

    def __init__(self, db_path: str | Path = "jobs.db"):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()
        self._init_db()

    def _init_db(self) -> None:
        with self._write_lock:
            conn = sqlite3.connect(self.db_path, timeout=15)
            try:
                conn.execute("PRAGMA busy_timeout=10000")
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
                conn.execute("PRAGMA cache_size=10000")
                conn.execute("PRAGMA foreign_keys=ON")
                apply_migrations(conn)
                if not check_fts_integrity(conn):
                    rebuild_fts(conn)
                    conn.commit()
            finally:
                conn.close()

    @contextmanager
    def read_conn(self):
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 10000")
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    @contextmanager
    def write_conn(self):
        with self._write_lock:
            conn = sqlite3.connect(self.db_path, timeout=15, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 10000")
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def verify_or_rebuild_fts(self) -> bool:
        """Check FTS parity and rebuild only if out of sync; returns True if healthy or rebuilt."""
        with self.write_conn() as conn:
            if not check_fts_integrity(conn):
                rebuild_fts(conn)
            return True
