"""Workday CXS JSON endpoint adapter."""
from __future__ import annotations

import asyncio
from typing import Any

import aiohttp

from app.scraper.base import AdapterMetadata, BaseAdapter, FetchCallable, SourceConfig
from database import JobEntry, is_strictly_cyber_job


class WorkdayAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="workday", authoritative=True, supports_conditional_http=False)

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> list[dict[str, Any]]:
        session: aiohttp.ClientSession | None = kwargs.get("session")
        user_agent: str = kwargs.get("user_agent", "Mozilla/5.0")
        if session is None or "|" not in src.url:
            return []
        tenant, site = src.url.split("|", 1)
        cxs_url = f"https://{tenant}.wd3.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs"
        search_terms = ["intern", "entry level", "junior", "graduate", "fresher", "co-op", "trainee", "associate"]
        seen_urls: set[str] = set()
        collected: list[dict[str, Any]] = []

        for term in search_terms:
            payload = {
                "searchText": term,
                "limit": 20,
                "offset": 0,
                "appliedFacets": {},
                "returnFacets": ["jobFamilyGroup", "locations", "workerSubType"],
            }
            try:
                async with session.post(
                    cxs_url,
                    json=payload,
                    headers={"Content-Type": "application/json", "User-Agent": user_agent},
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    if resp.status != 200:
                        continue
                    data = await resp.json(content_type=None)
                for jp in data.get("jobPostings", []):
                    if not isinstance(jp, dict):
                        continue
                    ext_path = jp.get("externalPath", "")
                    uid = ext_path or jp.get("title", "")
                    if uid and uid not in seen_urls:
                        seen_urls.add(uid)
                        collected.append(jp)
            except Exception:
                continue
            await asyncio.sleep(0.25)
        return collected

    def parse(self, raw_payload: Any, src: SourceConfig) -> tuple[list[JobEntry], int]:
        if not raw_payload or "|" not in src.url:
            return [], 0
        tenant, site = src.url.split("|", 1)
        entries: list[JobEntry] = []
        for jp in raw_payload:
            title = (jp.get("title") or "").strip()
            if not title or not is_strictly_cyber_job(title):
                continue
            ext_path = jp.get("externalPath", "")
            apply_url = f"https://{tenant}.wd3.myworkdayjobs.com{ext_path}" if ext_path else ""
            locations = jp.get("locationsText", "Remote") or "Remote"
            entries.append(
                JobEntry(
                    id=f"workday_{src.name}_{abs(hash(apply_url or title))}",
                    source=src.name,
                    source_url=f"https://{tenant}.wd3.myworkdayjobs.com/{site}",
                    title=title,
                    company=src.name,
                    location=locations,
                    remote="remote" in str(locations).lower(),
                    job_type="internship" if "intern" in title.lower() else "full-time",
                    domain_tags=[],
                    description="",
                    apply_url=apply_url,
                    posted_date=jp.get("postedOn", ""),
                    ats_provider="Workday",
                )
            )
        return entries, len(raw_payload)
