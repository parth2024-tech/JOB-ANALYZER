"""Recruitee ATS offers API adapter."""
from __future__ import annotations

import json
from typing import Any

from app.domain.models import JobEntry
from app.domain.normalization import is_strictly_cyber_job
from app.scraper.base import AdapterMetadata, BaseAdapter, FetchCallable, SourceConfig


class RecruiteeAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="recruitee", authoritative=True, supports_conditional_http=True)

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        return await fetch_fn(f"https://{src.url}.recruitee.com/api/offers/", use_conditional=True)

    def parse(self, raw_payload: Any, src: SourceConfig) -> tuple[list[JobEntry], int]:
        if not raw_payload:
            return [], 0
        try:
            offers = json.loads(raw_payload).get("offers", [])
        except json.JSONDecodeError:
            return [], 0
        if not isinstance(offers, list):
            return [], 0
        entries: list[JobEntry] = []
        for offer in offers:
            if not isinstance(offer, dict):
                continue
            title = (offer.get("title") or "").strip()
            if not is_strictly_cyber_job(title):
                continue
            location = f"{offer.get('city', '')}, {offer.get('country', '')}".strip(", ") or "Remote"
            kind = (offer.get("kind_of_day", "") or "").lower()
            job_type = (
                "internship" if "intern" in kind or "intern" in title.lower()
                else ("part-time" if "part" in kind else ("contract" if "contract" in kind or "freelance" in kind else "full-time"))
            )
            entries.append(
                JobEntry(
                    id=f"recruitee_{src.name}_{offer.get('id', abs(hash(title + location)))}",
                    source=src.name,
                    source_url=f"https://{src.url}.recruitee.com/",
                    title=title,
                    company=src.name,
                    location=location,
                    remote=bool(offer.get("remote", False)) or "remote" in location.lower(),
                    job_type=job_type,
                    domain_tags=[],
                    description="",
                    apply_url=offer.get("careers_url", f"https://{src.url}.recruitee.com/o/{offer.get('slug', '')}"),
                    posted_date=offer.get("starts_at", "") or "",
                    ats_provider="Recruitee",
                )
            )
        return entries, len(offers)
