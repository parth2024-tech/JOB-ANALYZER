"""Structured logging context and zero-yield / scraper anomaly detection."""
from __future__ import annotations

import contextvars
import json
import uuid
from datetime import datetime, timezone
from typing import Any

from loguru import logger

_run_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("run_id", default="")
_adapter_var: contextvars.ContextVar[str] = contextvars.ContextVar("adapter", default="")


def set_correlation_context(run_id: str | None = None, adapter: str | None = None) -> None:
    if run_id is not None:
        _run_id_var.set(run_id)
    if adapter is not None:
        _adapter_var.set(adapter)


def new_run_id() -> str:
    rid = uuid.uuid4().hex[:12]
    _run_id_var.set(rid)
    return rid


def get_correlation_context() -> dict[str, str]:
    return {
        "run_id": _run_id_var.get(),
        "adapter": _adapter_var.get(),
    }


def log_structured(level: str, event: str, **fields: Any) -> None:
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "event": event,
        **{k: v for k, v in get_correlation_context().items() if v},
        **fields,
    }
    msg = json.dumps(record, default=str)
    getattr(logger, level.lower(), logger.info)(msg)


def detect_scrape_anomalies(
    recent_runs: list[dict[str, Any]],
    consecutive_zero_threshold: int = 2,
) -> list[dict[str, Any]]:
    """
    Detect adapters that previously produced jobs but dropped to 0 results
    across >= consecutive_zero_threshold recent runs, or hit consecutive errors.
    """
    by_source: dict[str, list[dict[str, Any]]] = {}
    for row in recent_runs:
        src = row.get("source", "")
        if not src:
            continue
        by_source.setdefault(src, []).append(row)

    anomalies: list[dict[str, Any]] = []
    for src, runs in by_source.items():
        # Assume runs are ordered newest-first; take up to 10
        latest = runs[:10]
        if len(latest) < consecutive_zero_threshold:
            continue
        recent_slice = latest[:consecutive_zero_threshold]
        older_slice = latest[consecutive_zero_threshold:]

        had_baseline = any((r.get("total_fetched") or 0) > 0 for r in older_slice)
        all_zero = all((r.get("total_fetched") or 0) == 0 for r in recent_slice)
        all_errors = all((r.get("status") or "ok") != "ok" for r in recent_slice)

        if all_errors:
            anomalies.append({
                "source": src,
                "kind": "consecutive_errors",
                "consecutive": consecutive_zero_threshold,
                "last_error": recent_slice[0].get("error", ""),
            })
        elif had_baseline and all_zero:
            anomalies.append({
                "source": src,
                "kind": "zero_yield_canary",
                "consecutive": consecutive_zero_threshold,
                "baseline_max": max((r.get("total_fetched") or 0) for r in older_slice),
            })
    return anomalies
