"""Workable ATS public API adapter."""
from __future__ import annotations

import json
from typing import Any

from app.domain.models import JobEntry
from app.domain.normalization import is_strictly_cyber_job
from app.scraper.base import AdapterMetadata, BaseAdapter, FetchCallable, SourceConfig


class WorkableAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="workable", authoritative=True, supports_conditional_http=True)

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        return await fetch_fn(f"https://apply.workable.com/api/v3/accounts/{src.url}/jobs?state=published&limit=50", use_conditional=True)

    def parse(self, raw_payload: Any, src: SourceConfig) -> tuple[list[JobEntry], int]:
        if not raw_payload:
            return [], 0
        try:
            postings = json.loads(raw_payload).get("results", [])
        except json.JSONDecodeError:
            return [], 0
        if not isinstance(postings, list):
            return [], 0
        entries: list[JobEntry] = []
        for p in postings:
            if not isinstance(p, dict):
                continue
            title = (p.get("title") or "").strip()
            if not is_strictly_cyber_job(title):
                continue
            location = f"{p.get('city', '')}, {p.get('country', '')}".strip(", ") or "Remote"
            emp = (p.get("employment_type", "") or "").lower()
            job_type = (
                "internship" if "intern" in emp or "intern" in title.lower()
                else ("part-time" if "part" in emp else ("contract" if "contract" in emp else "full-time"))
            )
            shortcode = p.get("shortcode", p.get("id", ""))
            entries.append(
                JobEntry(
                    id=f"workable_{src.name}_{p.get('id', abs(hash(title + location)))}",
                    source=src.name,
                    source_url=f"https://apply.workable.com/{src.url}/",
                    title=title,
                    company=src.name,
                    location=location,
                    remote=bool(p.get("telecommuting", False)) or "remote" in location.lower(),
                    job_type=job_type,
                    domain_tags=[],
                    description="",
                    apply_url=p.get("url", f"https://apply.workable.com/{src.url}/j/{shortcode}/"),
                    posted_date=p.get("published_on", ""),
                    ats_provider="Workable",
                )
            )
        return entries, len(postings)
