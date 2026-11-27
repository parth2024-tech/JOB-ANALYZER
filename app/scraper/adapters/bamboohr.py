"""BambooHR ATS careers adapter."""
from __future__ import annotations

import json
from typing import Any

from app.domain.models import JobEntry
from app.domain.normalization import is_strictly_cyber_job
from app.scraper.base import AdapterMetadata, BaseAdapter, FetchCallable, SourceConfig


class BambooHRAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="bamboohr", authoritative=True, supports_conditional_http=True)

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        return await fetch_fn(f"https://{src.url}.bamboohr.com/careers/list", use_conditional=True)

    def parse(self, raw_payload: Any, src: SourceConfig) -> tuple[list[JobEntry], int]:
        if not raw_payload:
            return [], 0
        try:
            postings = json.loads(raw_payload).get("result", [])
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
            loc_data = p.get("location", {}) or {}
            location = loc_data.get(
                "label",
                f"{loc_data.get('city', '')}, {loc_data.get('state', '')}, {loc_data.get('country', '')}".strip(", "),
            ) or "Remote"
            emp = (p.get("employmentType", "") or "").lower()
            job_type = (
                "internship" if "intern" in emp or "intern" in title.lower()
                else ("part-time" if "part" in emp else ("contract" if "contract" in emp else "full-time"))
            )
            entries.append(
                JobEntry(
                    id=f"bamboohr_{src.name}_{p.get('id', abs(hash(title + location)))}",
                    source=src.name,
                    source_url=f"https://{src.url}.bamboohr.com/careers",
                    title=title,
                    company=src.name,
                    location=location,
                    remote="remote" in location.lower(),
                    job_type=job_type,
                    domain_tags=[],
                    description="",
                    apply_url=p.get("jobUrl", f"https://{src.url}.bamboohr.com/careers/view.php?id={p.get('id', '')}"),
                    posted_date=p.get("datePosted", ""),
                    ats_provider="BambooHR",
                )
            )
        return entries, len(postings)
