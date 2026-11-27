"""Greenhouse ATS JSON board adapter."""
from __future__ import annotations

import json
from typing import Any

from app.scraper.base import AdapterMetadata, BaseAdapter, FetchCallable, SourceConfig
from database import JobEntry, is_strictly_cyber_job


class GreenhouseAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="greenhouse", authoritative=True, supports_conditional_http=True)

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        return await fetch_fn(src.url, use_conditional=True)

    def parse(self, raw_payload: Any, src: SourceConfig) -> tuple[list[JobEntry], int]:
        if not raw_payload:
            return [], 0
        try:
            data = json.loads(raw_payload)
        except json.JSONDecodeError:
            return [], 0
        jobs = data.get("jobs", []) if isinstance(data, dict) else data
        if not isinstance(jobs, list):
            return [], 0

        entries: list[JobEntry] = []
        company_name = src.name.replace(" Greenhouse", "").replace(" ATS", "").strip()
        for jd in jobs:
            if not isinstance(jd, dict):
                continue
            title = jd.get("title", "")
            if not is_strictly_cyber_job(title):
                continue
            loc_data = jd.get("location")
            location = loc_data.get("name", "Remote") if isinstance(loc_data, dict) else (loc_data or "Remote")
            remote = any(
                isinstance(m, dict) and isinstance(m.get("value"), str) and m["value"].lower() == "remote"
                for m in (jd.get("metadata") or [])
            ) or ("remote" in str(location or "").lower())
            entries.append(
                JobEntry(
                    id=f"ats_{src.name}_{jd.get('id', abs(hash(title)))}",
                    source=src.name,
                    source_url=src.url,
                    title=title,
                    company=company_name,
                    location=location,
                    remote=remote,
                    job_type="",
                    domain_tags=[],
                    description=str(jd.get("content", jd.get("description", "")))[:5000],
                    apply_url=jd.get("absolute_url", jd.get("apply_url", "")),
                    posted_date=jd.get("updated_at", jd.get("created_at", "")),
                    ats_provider="Greenhouse",
                )
            )
        return entries, len(jobs)
