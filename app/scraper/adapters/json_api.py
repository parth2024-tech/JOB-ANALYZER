"""Generic public JSON job feed adapter (ArbeitNow, Himalayas, Jobicy, etc.)."""
from __future__ import annotations

import json
from typing import Any

from bs4 import BeautifulSoup

from app.domain.models import JobEntry
from app.domain.normalization import is_strictly_cyber_job
from app.scraper.base import AdapterMetadata, BaseAdapter, FetchCallable, SourceConfig


class JsonApiAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="json_api", authoritative=False, supports_conditional_http=True)

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        return await fetch_fn(src.url, use_conditional=True)

    def _extract_jobs_list(self, data: Any) -> list[dict[str, Any]]:
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
        for key in ("jobs", "data", "results", "items", "positions", "SearchResult", "search_result"):
            if isinstance(data, dict) and key in data:
                val = data[key]
                if isinstance(val, list):
                    return [x for x in val if isinstance(x, dict)]
                if isinstance(val, dict):
                    for subkey in ("SearchResultItems", "items", "results"):
                        if subkey in val and isinstance(val[subkey], list):
                            return [x for x in val[subkey] if isinstance(x, dict)]
        return [data] if isinstance(data, dict) else []

    def _normalize_item(self, job_data: dict[str, Any], src: SourceConfig) -> JobEntry | None:
        try:
            title = job_data.get(
                "title",
                job_data.get("name", job_data.get("position", job_data.get("MatchedObjectDescriptor", {}).get("PositionTitle", ""))),
            )
            if isinstance(title, dict):
                title = str(title)
            company = job_data.get(
                "company",
                job_data.get("company_name", job_data.get("companyName", job_data.get("MatchedObjectDescriptor", {}).get("OrganizationName", src.name))),
            )
            loc_raw = job_data.get(
                "location",
                job_data.get("location_name", job_data.get("locationRestrictions", job_data.get("MatchedObjectDescriptor", {}).get("PositionLocationDisplay", "Remote"))),
            )
            if isinstance(loc_raw, dict):
                location = loc_raw.get("name", "Remote")
            elif isinstance(loc_raw, list):
                location = ", ".join(str(x) for x in loc_raw) if loc_raw else "Remote"
            else:
                location = str(loc_raw or "Remote")

            apply_uri = job_data.get("MatchedObjectDescriptor", {}).get("ApplyURI", [""])
            fallback_apply = apply_uri[0] if isinstance(apply_uri, list) and apply_uri else ""
            url = job_data.get("apply_url", job_data.get("url", job_data.get("absolute_url", job_data.get("applicationLink", fallback_apply))))

            desc_raw = job_data.get(
                "description",
                job_data.get("content", job_data.get("excerpt", job_data.get("MatchedObjectDescriptor", {}).get("UserArea", {}).get("Details", {}).get("JobSummary", ""))),
            )
            description = BeautifulSoup(str(desc_raw or ""), "html.parser").get_text()[:5000] if desc_raw else ""

            remote = job_data.get("remote", False)
            if isinstance(remote, str):
                remote = "remote" in remote.lower()
            elif not remote and ("remote" in location.lower() or "anywhere" in location.lower()):
                remote = True

            posted = job_data.get(
                "created_at",
                job_data.get("updated_at", job_data.get("date", job_data.get("pubDate", job_data.get("MatchedObjectDescriptor", {}).get("PublicationStartDate", "")))),
            )
            if not is_strictly_cyber_job(str(title), str(description)):
                return None

            return JobEntry(
                id=f"json_{src.name}_{abs(hash(str(job_data.get('id', str(title) + str(company)))))}",
                source=src.name,
                source_url=src.url,
                title=str(title),
                company=str(company),
                location=location,
                remote=bool(remote),
                job_type="",
                domain_tags=[],
                description=description,
                apply_url=str(url),
                posted_date=str(posted),
            )
        except Exception:
            return None

    def parse(self, raw_payload: Any, src: SourceConfig) -> tuple[list[JobEntry], int]:
        if not raw_payload:
            return [], 0
        try:
            data = json.loads(raw_payload)
        except json.JSONDecodeError:
            return [], 0
        items = self._extract_jobs_list(data)
        entries = [j for item in items if (j := self._normalize_item(item, src)) is not None]
        return entries, len(items)
