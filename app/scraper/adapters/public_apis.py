"""Public JSON job API adapters (Remotive, RemoteOK, ArbeitNow, etc.)."""
from __future__ import annotations

import json
import re
from typing import Any

from bs4 import BeautifulSoup

from app.scraper.base import AdapterMetadata, BaseAdapter, FetchCallable, SourceConfig
from database import JobEntry, is_strictly_cyber_job


class JsonApiAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="json_api", authoritative=False, supports_conditional_http=True)

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        return await fetch_fn(src.url)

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
                job_data.get(
                    "name",
                    job_data.get("position", job_data.get("MatchedObjectDescriptor", {}).get("PositionTitle", "")),
                ),
            )
            if isinstance(title, dict):
                title = str(title)
            company = job_data.get(
                "company",
                job_data.get(
                    "company_name",
                    job_data.get(
                        "companyName",
                        job_data.get("MatchedObjectDescriptor", {}).get("OrganizationName", src.name),
                    ),
                ),
            )
            loc_raw = job_data.get(
                "location",
                job_data.get(
                    "location_name",
                    job_data.get(
                        "locationRestrictions",
                        job_data.get("MatchedObjectDescriptor", {}).get("PositionLocationDisplay", "Remote"),
                    ),
                ),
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
                job_data.get(
                    "content",
                    job_data.get(
                        "excerpt",
                        job_data.get("MatchedObjectDescriptor", {}).get("UserArea", {}).get("Details", {}).get("JobSummary", ""),
                    ),
                ),
            )
            description = BeautifulSoup(str(desc_raw or ""), "html.parser").get_text()[:5000] if desc_raw else ""

            remote = job_data.get("remote", False)
            if isinstance(remote, str):
                remote = "remote" in remote.lower()
            elif not remote and ("remote" in location.lower() or "anywhere" in location.lower()):
                remote = True

            posted = job_data.get(
                "created_at",
                job_data.get(
                    "updated_at",
                    job_data.get(
                        "date",
                        job_data.get("pubDate", job_data.get("MatchedObjectDescriptor", {}).get("PublicationStartDate", "")),
                    ),
                ),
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


class RemotiveAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="remotive", authoritative=False, supports_conditional_http=True)

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        return await fetch_fn(src.url)

    def parse(self, raw_payload: Any, src: SourceConfig) -> tuple[list[JobEntry], int]:
        if not raw_payload:
            return [], 0
        try:
            data = json.loads(raw_payload)
            jobs_list = data.get("jobs", [])
        except Exception:
            return [], 0

        total = 0
        entries: list[JobEntry] = []
        for j in jobs_list:
            title = j.get("title", "")
            raw_tags = j.get("tags", []) or []
            desc = j.get("description", "") or ""
            company = j.get("company_name", "Unknown")
            if not is_strictly_cyber_job(title, f"{title} {' '.join(raw_tags)} {desc}"):
                continue

            total += 1
            fallback_url = j.get("url", "")
            if not fallback_url:
                continue

            location = j.get("candidate_required_location") or "Worldwide (Remote)"
            logo_url = j.get("company_logo", "") or ""
            pub_date = j.get("publication_date", "")
            posted_date = pub_date.split("T")[0] if "T" in pub_date else pub_date

            soup = BeautifulSoup(desc[:5000], "html.parser")
            clean_desc = soup.get_text()

            direct_apply_url = None
            ats_provider = ""
            for a in soup.find_all("a", href=True):
                href = a["href"]
                if "remotive.com" not in href and href.startswith(("http://", "https://")):
                    h_low = href.lower()
                    if any(ats in h_low for ats in ("greenhouse.io", "lever.co", "ashbyhq.com", "workable.com", "smartrecruiters.com", "bamboohr.com")):
                        direct_apply_url = href
                        break
                    elif not direct_apply_url and any(w in a.get_text().lower() for w in ("apply", "careers", "job", "position")):
                        direct_apply_url = href

            if not direct_apply_url:
                m_apply = re.search(r"Apply\s+(?:at|here|via|to)?\s*:?\s*(https?://[^\s<\"\'\)\]]+)", desc, re.IGNORECASE)
                if m_apply:
                    direct_apply_url = m_apply.group(1)

            if direct_apply_url:
                hl = direct_apply_url.lower()
                for key, label in (
                    ("greenhouse", "Greenhouse"),
                    ("lever", "Lever"),
                    ("ashby", "Ashby"),
                    ("workable", "Workable"),
                    ("smartrecruiters", "SmartRecruiters"),
                    ("bamboohr", "BambooHR"),
                ):
                    if key in hl:
                        ats_provider = label
                        break

            raw_salary = (j.get("salary") or "").strip()
            job_type_raw = (j.get("job_type") or "full-time").lower()
            job_type = (
                "internship"
                if "intern" in title.lower() or "intern" in job_type_raw
                else ("contract" if "contract" in job_type_raw else "full-time")
            )

            entries.append(
                JobEntry(
                    id=f"remotive_{j.get('id', abs(hash(direct_apply_url or fallback_url)))}",
                    source=src.name,
                    source_url=src.url,
                    title=title,
                    company=company,
                    location=location,
                    remote=True,
                    job_type=job_type,
                    domain_tags=[],
                    description=clean_desc,
                    apply_url=direct_apply_url or fallback_url,
                    posted_date=posted_date,
                    logo_url=logo_url,
                    salary_display=raw_salary,
                    min_exp_years=0.0 if job_type == "internship" else None,
                    is_in_office_india=False,
                    credibility_score=1.15,
                    ats_provider=ats_provider,
                    skills_required=json.dumps(raw_tags[:8]) if raw_tags else "[]",
                )
            )
        return entries, total


class RemoteOKAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="remoteok", authoritative=False, supports_conditional_http=True)

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        return await fetch_fn(src.url)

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
