"""Lightweight output escaping helpers for HTML/Telegram/CSV safety."""
from __future__ import annotations

import html
import urllib.parse
from typing import Any

CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def escape_telegram_html(value: Any) -> str:
    """Strictly escape untrusted strings for Telegram HTML parse_mode."""
    return html.escape(str(value or ""), quote=True)


def sanitize_href(url: str | None) -> str:
    """Ensure anchor URLs use http/https and escape HTML attributes."""
    if not url:
        return ""
    trimmed = url.strip()
    parsed = urllib.parse.urlparse(trimmed)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return ""
    return html.escape(trimmed, quote=True)


def sanitize_csv_cell(value: Any) -> str:
    """Prevent spreadsheet formula execution on untrusted exported strings."""
    if value is None:
        return ""
    text = str(value)
    stripped = text.lstrip()
    if stripped and stripped[0] in CSV_FORMULA_PREFIXES:
        if stripped[0] == "-":
            try:
                float(stripped)
                return text
            except ValueError:
                pass
        return f"'{text}"
    return text
