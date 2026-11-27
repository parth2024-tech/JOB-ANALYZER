"""Centralized FTS5 index maintenance and parity verification."""
from __future__ import annotations

import sqlite3

from app.db.migrations import check_fts_integrity, fts_delete_row, fts_insert_row, rebuild_fts, sync_fts_for_rowids


class FTSManager:
    """Encapsulates atomic external-content FTS5 synchronization and recovery."""

    @staticmethod
    def sync_inserted(conn: sqlite3.Connection, rowids: list[int]) -> None:
        sync_fts_for_rowids(conn, rowids, is_update=False)

    @staticmethod
    def delete_row(conn: sqlite3.Connection, rowid: int, title: str, company: str, description: str, location: str) -> None:
        fts_delete_row(conn, rowid, title, company, description, location)

    @staticmethod
    def insert_row(conn: sqlite3.Connection, rowid: int, title: str, company: str, description: str, location: str) -> None:
        fts_insert_row(conn, rowid, title, company, description, location)

    @staticmethod
    def rebuild(conn: sqlite3.Connection) -> None:
        rebuild_fts(conn)

    @staticmethod
    def verify_or_rebuild(conn: sqlite3.Connection) -> bool:
        """Verify FTS5 row-count parity + integrity; rebuild in-place if drifted."""
        if check_fts_integrity(conn):
            return True
        rebuild_fts(conn)
        return False
