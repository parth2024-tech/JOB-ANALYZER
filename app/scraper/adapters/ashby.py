"""Ashby ATS public posting API adapter supporting live jobs[] and legacy jobPostings[] schemas."""
from __future__ import annotations

import json
from typing import Any

from app.domain.models import JobEntry
from app.domain.normalization import is_strictly_cyber_job
from app.scraper.base import AdapterMetadata, BaseAdapter, FetchCallable, SourceConfig


class AshbyAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="ashby", authoritative=True, supports_conditional_http=True, lane="fast")

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        return await fetch_fn(f"https://api.ashbyhq.com/posting-api/job-board/{src.url}", use_conditional=True)

    def parse(self, raw_payload: Any, src: SourceConfig) -> tuple[list[JobEntry], int]:
        if not raw_payload:
            return [], 0
        try:
            data = json.loads(raw_payload)
        except json.JSONDecodeError:
            return [], 0
        postings = data.get("jobs") if isinstance(data, dict) and "jobs" in data else (data.get("jobPostings", []) if isinstance(data, dict) else [])
        if not isinstance(postings, list):
            return [], 0

        entries: list[JobEntry] = []
        for posting in postings:
            if not isinstance(posting, dict):
                continue
            title = str(posting.get("title") or "").strip()
            desc = str(posting.get("descriptionPlain") or "")[:4500]
            if not is_strictly_cyber_job(title, desc):
                continue
            loc = str(posting.get("location") or posting.get("locationName") or "")
            team = str(posting.get("team") or posting.get("teamName") or posting.get("department") or "")
            comp = str(posting.get("compensationTierSummary") or "")
            if comp:
                desc = f"Compensation: {comp}\n\n{desc}"
            jt_raw = str(posting.get("employmentType") or "").lower()
            if "intern" in jt_raw or "intern" in title.lower():
                job_type = "internship"
            elif "contract" in jt_raw:
                job_type = "contract"
            elif "part" in jt_raw:
                job_type = "part-time"
            else:
                job_type = "full-time"
            apply_url = str(posting.get("applyUrl") or posting.get("applyLink") or posting.get("jobUrl") or "")
            published = str(posting.get("publishedAt") or posting.get("publishedDate") or "")
            entries.append(
                JobEntry(
                    id=f"ashby_{src.name}_{posting.get('id', abs(hash(title + loc)))}",
                    source=src.name,
                    source_url=f"https://jobs.ashbyhq.com/{src.url}",
                    title=title,
                    company=src.name,
                    location=loc or "Remote",
                    remote=bool(posting.get("isRemote", False)) or "remote" in loc.lower(),
                    job_type=job_type,
                    domain_tags=[team] if team else [],
                    description=desc[:5000],
                    apply_url=apply_url,
                    posted_date=published,
                    ats_provider="Ashby",
                )
            )
        return entries, len(postings)
