"""RemoteOK public JSON API adapter."""
from __future__ import annotations

import json
from typing import Any

from bs4 import BeautifulSoup

from app.domain.models import JobEntry
from app.domain.normalization import is_strictly_cyber_job
from app.scraper.base import AdapterMetadata, BaseAdapter, FetchCallable, SourceConfig


class RemoteOKAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="remoteok", authoritative=False, supports_conditional_http=True)

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        return await fetch_fn(src.url, use_conditional=True)

    def parse(self, raw_payload: Any, src: SourceConfig) -> tuple[list[JobEntry], int]:
        if not raw_payload:
            return [], 0
        try:
            jobs_list = json.loads(raw_payload)
            if not isinstance(jobs_list, list):
                return [], 0
        except Exception:
            return [], 0

        total = 0
        entries: list[JobEntry] = []
        for j in jobs_list:
            if not isinstance(j, dict):
                continue
            title = j.get("position", "")
            if not title:
                continue
            tags = " ".join(j.get("tags", []))
            desc = j.get("description", "")
            company = j.get("company", "Unknown")
            if not is_strictly_cyber_job(title, f"{title} {tags} {desc}"):
                continue
            total += 1
            apply_url = j.get("url") or j.get("apply_url", "")
            if not apply_url:
                continue
            clean_desc = BeautifulSoup(desc[:5000], "html.parser").get_text()
            entries.append(
                JobEntry(
                    id=f"remoteok_{j.get('id', abs(hash(apply_url)))}",
                    source=src.name,
                    source_url=src.url,
                    title=title,
                    company=company,
                    location=j.get("location") or "Remote",
                    remote=True,
                    job_type="internship" if "intern" in title.lower() else "full-time",
                    domain_tags=[],
                    description=clean_desc,
                    apply_url=apply_url,
                    posted_date=j.get("date", ""),
                    logo_url=j.get("company_logo", "") or "",
                    min_exp_years=0.0 if "intern" in title.lower() else None,
                )
            )
        return entries, total
