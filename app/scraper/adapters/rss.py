"""RSS feed ingestion adapter."""
from __future__ import annotations

from typing import Any

import feedparser
from bs4 import BeautifulSoup

from app.domain.models import JobEntry
from app.domain.normalization import is_strictly_cyber_job
from app.scraper.base import AdapterMetadata, BaseAdapter, FetchCallable, SourceConfig


class RSSAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="rss", authoritative=False, supports_conditional_http=True)

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        return await fetch_fn(src.url)

    def parse_entry(self, entry: Any, src: SourceConfig) -> JobEntry | None:
        try:
            title = entry.get("title", "").strip()
            link = entry.get("link", "")
            description = entry.get("summary", entry.get("description", ""))
            soup = BeautifulSoup(description, "html.parser")
            description = soup.get_text()[:5000]

            if entry.get("author"):
                company = entry.get("author")
            elif entry.get("publisher"):
                company = entry.get("publisher")
            else:
                parts = title.split(" at ")
                company = parts[-1].split(" (")[0].strip() if len(parts) > 1 else "Unknown"

            if not is_strictly_cyber_job(title, description):
                return None

            location = entry.get("location", "Remote")
            remote = "remote" in location.lower() or "anywhere" in location.lower()
            posted = entry.get("published", entry.get("updated", ""))

            return JobEntry(
                id=f"rss_{src.name}_{abs(hash(link))}",
                source=src.name,
                source_url=src.url,
                title=title,
                company=company,
                location=location,
                remote=remote,
                job_type="",
                domain_tags=[],
                description=description,
                apply_url=link,
                posted_date=posted,
            )
        except Exception:
            return None

    def parse(self, raw_payload: Any, src: SourceConfig) -> tuple[list[JobEntry], int]:
        if not raw_payload:
            return [], 0
        feed = feedparser.parse(raw_payload)
        total = len(feed.entries)
        entries: list[JobEntry] = []
        for entry in feed.entries:
            job = self.parse_entry(entry, src)
            if job:
                entries.append(job)
        return entries, total
