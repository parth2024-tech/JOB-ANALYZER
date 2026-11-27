"""Lever ATS JSON postings adapter."""
from __future__ import annotations

import json
from typing import Any

from app.domain.models import JobEntry
from app.domain.normalization import is_strictly_cyber_job
from app.scraper.base import AdapterMetadata, BaseAdapter, FetchCallable, SourceConfig


class LeverAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="lever", authoritative=True, supports_conditional_http=True)

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        return await fetch_fn(f"https://api.lever.co/v0/postings/{src.url}?mode=json", use_conditional=True)

    def parse_posting(self, posting: dict[str, Any], src: SourceConfig) -> JobEntry | None:
        try:
            title = posting.get("text", "").strip()
            if not is_strictly_cyber_job(title):
                return None
            cats = posting.get("categories", {})
            location = cats.get("location", "Remote") or "Remote"
            jt_lower = (cats.get("commitment", "full-time") or "full-time").lower()
            if "intern" in jt_lower or "intern" in title.lower():
                job_type = "internship"
            elif "contract" in jt_lower or "freelance" in jt_lower:
                job_type = "contract"
            elif "part" in jt_lower:
                job_type = "part-time"
            else:
                job_type = "full-time"
            remote = (
                posting.get("workplaceType", "") == "remote"
                or "remote" in location.lower()
                or "anywhere" in location.lower()
            )
            description = (posting.get("descriptionPlain", "") or posting.get("descriptionBodyPlain", "") or "")[:5000]
            return JobEntry(
                id=f"lever_{src.name}_{posting.get('id', abs(hash(title + location)))}",
                source=src.name,
                source_url=f"https://jobs.lever.co/{src.url}",
                title=title,
                company=src.name,
                location=location,
                remote=remote,
                job_type=job_type,
                domain_tags=[],
                description=description,
                apply_url=posting.get("applyUrl", posting.get("hostedUrl", "")),
                posted_date=str(posting.get("createdAt", "")),
                ats_provider="Lever",
            )
        except Exception:
            return None

    def parse(self, raw_payload: Any, src: SourceConfig) -> tuple[list[JobEntry], int]:
        if not raw_payload:
            return [], 0
        try:
            postings = json.loads(raw_payload)
        except json.JSONDecodeError:
            return [], 0
        if not isinstance(postings, list):
            return [], 0
        entries = [j for p in postings if isinstance(p, dict) and (j := self.parse_posting(p, src)) is not None]
        return entries, len(postings)
