"""Ashby ATS public posting API adapter."""
from __future__ import annotations

import json
from typing import Any

from app.scraper.base import AdapterMetadata, BaseAdapter, FetchCallable, SourceConfig
from database import JobEntry, is_strictly_cyber_job


class AshbyAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="ashby", authoritative=True, supports_conditional_http=True)

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        return await fetch_fn(f"https://api.ashbyhq.com/posting-api/job-board/{src.url}", use_conditional=True)

    def parse(self, raw_payload: Any, src: SourceConfig) -> tuple[list[JobEntry], int]:
        if not raw_payload:
            return [], 0
        try:
            data = json.loads(raw_payload)
        except json.JSONDecodeError:
            return [], 0
        postings = data.get("jobPostings", [])
        if not isinstance(postings, list):
            return [], 0

        entries: list[JobEntry] = []
        for posting in postings:
            if not isinstance(posting, dict):
                continue
            title = posting.get("title", "").strip()
            if not is_strictly_cyber_job(title):
                continue
            loc = posting.get("locationName", "") or ""
            team = posting.get("teamName", "") or ""
            comp = posting.get("compensationTierSummary", "") or ""
            desc = (posting.get("descriptionPlain", "") or "")[:3000]
            if comp:
                desc = f"Compensation: {comp}\n\n{desc}"
            jt_raw = (posting.get("employmentType", "") or "").lower()
            if "intern" in jt_raw or "intern" in title.lower():
                job_type = "internship"
            elif "contract" in jt_raw:
                job_type = "contract"
            elif "part" in jt_raw:
                job_type = "part-time"
            else:
                job_type = "full-time"
            entries.append(
                JobEntry(
                    id=f"ashby_{src.name}_{posting.get('id', abs(hash(title + loc)))}",
                    source=src.name,
                    source_url=f"https://jobs.ashbyhq.com/{src.url}",
                    title=title,
                    company=src.name,
                    location=loc or "Remote",
                    remote=bool(posting.get("isRemote", False)) or "remote" in str(loc).lower(),
                    job_type=job_type,
                    domain_tags=[team] if team else [],
                    description=desc[:5000],
                    apply_url=posting.get("applyLink", posting.get("jobUrl", "")),
                    posted_date=posting.get("publishedDate", ""),
                    ats_provider="Ashby",
                )
            )
        return entries, len(postings)
