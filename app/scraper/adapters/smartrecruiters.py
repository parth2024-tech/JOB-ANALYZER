"""SmartRecruiters ATS public postings adapter."""
from __future__ import annotations

import json
from typing import Any

from app.domain.models import JobEntry
from app.domain.normalization import is_strictly_cyber_job
from app.scraper.base import AdapterMetadata, BaseAdapter, FetchCallable, SourceConfig


class SmartRecruitersAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="smartrecruiters", authoritative=True, supports_conditional_http=True)

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        return await fetch_fn(
            f"https://api.smartrecruiters.com/v1/companies/{src.url}/postings?status=PUBLIC&limit=100",
            use_conditional=True,
        )

    def parse(self, raw_payload: Any, src: SourceConfig) -> tuple[list[JobEntry], int]:
        if not raw_payload:
            return [], 0
        try:
            postings = json.loads(raw_payload).get("content", [])
        except json.JSONDecodeError:
            return [], 0
        if not isinstance(postings, list):
            return [], 0
        entries: list[JobEntry] = []
        for p in postings:
            if not isinstance(p, dict):
                continue
            title = (p.get("name") or "").strip()
            if not is_strictly_cyber_job(title):
                continue
            loc_data = p.get("location", {}) or {}
            location = f"{loc_data.get('city', '')}, {loc_data.get('country', '')}".strip(", ") or "Remote"
            jt_raw = ((p.get("typeOfEmployment", {}) or {}).get("label", "") or "").lower()
            job_type = (
                "internship" if "intern" in jt_raw or "intern" in title.lower()
                else ("contract" if "contract" in jt_raw else ("part-time" if "part" in jt_raw else "full-time"))
            )
            apply_url = p.get("ref") or f"https://careers.smartrecruiters.com/{src.url}/{p.get('id', '')}"
            entries.append(
                JobEntry(
                    id=f"sr_{src.name}_{p.get('id', abs(hash(title + location)))}",
                    source=src.name,
                    source_url=f"https://careers.smartrecruiters.com/{src.url}",
                    title=title,
                    company=src.name,
                    location=location,
                    remote=bool(loc_data.get("remote", False)) or "remote" in location.lower(),
                    job_type=job_type,
                    domain_tags=[],
                    description="",
                    apply_url=apply_url,
                    posted_date=p.get("releasedDate", "") or "",
                    ats_provider="SmartRecruiters",
                )
            )
        return entries, len(postings)
