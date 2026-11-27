"""Wellfound SSR __NEXT_DATA__ Apollo state adapter."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from bs4 import BeautifulSoup

from app.core.telemetry import log_structured
from app.domain.models import JobEntry
from app.domain.normalization import (
    is_in_office_india_opportunity,
    is_strictly_cyber_job,
)
from app.scraper.base import AdapterMetadata, BaseAdapter, FetchCallable, SourceConfig


class WellfoundAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="wellfound_seo", authoritative=False, supports_conditional_http=False, lane="slow")

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        hdrs = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Referer": "https://wellfound.com/jobs",
        }
        return await fetch_fn(src.url, extra_headers=hdrs)

    def parse(self, raw_payload: Any, src: SourceConfig) -> tuple[list[JobEntry], int]:
        if not raw_payload:
            return [], 0
        soup = BeautifulSoup(raw_payload, "html.parser")
        script_elem = soup.find("script", id="__NEXT_DATA__")
        if not script_elem or not script_elem.string:
            log_structured("warning", "schema_drift_detected", source=src.name, detail="__NEXT_DATA__ missing")
            return [], 0
        try:
            next_data = json.loads(script_elem.string)
        except Exception:
            log_structured("warning", "schema_drift_detected", source=src.name, detail="__NEXT_DATA__ JSON error")
            return [], 0

        apollo = next_data.get("props", {}).get("pageProps", {}).get("apolloState", {}).get("data", {})
        if not apollo:
            return [], 0

        job_startup_map: dict[str, dict[str, Any]] = {}
        for k, v in apollo.items():
            if k.startswith("StartupResult:") and isinstance(v, dict):
                info = {
                    "name": v.get("name", ""),
                    "logo": v.get("logoUrl", ""),
                    "size": v.get("companySize", ""),
                    "concept": v.get("highConcept", ""),
                }
                for hl in v.get("highlightedJobListings", []):
                    ref = hl.get("__ref") if isinstance(hl, dict) else None
                    if ref:
                        job_startup_map[ref] = info

        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        job_results = [v for k, v in apollo.items() if k.startswith("JobListingSearchResult:") and isinstance(v, dict)]
        entries: list[JobEntry] = []

        for r in job_results:
            jid = str(r.get("id", ""))
            slug = r.get("slug", "")
            title = (r.get("title") or "").strip()
            if not title or not jid:
                continue

            startup_info = job_startup_map.get(f"JobListingSearchResult:{jid}", {})
            company = startup_info.get("name") or "Verified Startup"
            logo_url = startup_info.get("logo") or ""
            loc_names = r.get("locationNames", []) or []
            loc_str = ", ".join(loc_names) if loc_names else "Global"
            remote = bool(r.get("remote"))

            raw_type = (r.get("jobType") or "full-time").lower()
            is_intern = "intern" in raw_type or "intern" in title.lower()
            job_type = "internship" if is_intern else "full-time"
            is_in_office = is_in_office_india_opportunity(loc_str, remote)

            live_start_at = r.get("liveStartAt")
            posted_date = today_str
            if live_start_at and isinstance(live_start_at, (int, float)):
                try:
                    posted_date = datetime.fromtimestamp(live_start_at, tz=timezone.utc).strftime("%Y-%m-%d")
                except Exception:
                    pass

            comp = r.get("compensation", "") or ""
            desc = (r.get("description", "") or startup_info.get("concept", ""))[:4000]
            if not is_strictly_cyber_job(title, f"{title} {desc}"):
                continue

            ats_source = r.get("atsSource", "") or ""
            ats_clean = ""
            for key, label in (("Greenhouse", "Greenhouse"), ("Lever", "Lever"), ("Workday", "Workday")):
                if key in ats_source:
                    ats_clean = label
                    break
            if not ats_clean and ats_source:
                ats_clean = ats_source.split("::")[-1].replace("Listing", "") or "ATS"

            years_min = r.get("yearsExperienceMin")
            if years_min is not None:
                try:
                    years_min = float(years_min)
                except ValueError:
                    years_min = 0.0 if is_intern else None
            elif is_intern:
                years_min = 0.0

            entries.append(
                JobEntry(
                    id=f"wellfound_{jid}",
                    source=src.name,
                    source_url=src.url,
                    title=title,
                    company=company,
                    location=loc_str,
                    remote=remote,
                    job_type=job_type,
                    domain_tags=[],
                    description=desc,
                    apply_url=f"https://wellfound.com/jobs/{jid}-{slug}",
                    posted_date=posted_date,
                    logo_url=logo_url,
                    salary_display=comp,
                    min_exp_years=years_min,
                    is_in_office_india=is_in_office,
                    credibility_score=1.1,
                    ats_provider=ats_clean,
                )
            )
        return entries, len(job_results)
