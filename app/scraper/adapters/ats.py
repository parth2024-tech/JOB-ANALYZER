"""Authoritative ATS board ingestion adapters."""
from __future__ import annotations

import asyncio
import json
from typing import Any

import aiohttp

from app.scraper.base import AdapterMetadata, BaseAdapter, FetchCallable, SourceConfig
from database import JobEntry, is_strictly_cyber_job


class GreenhouseAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="greenhouse", authoritative=True, supports_conditional_http=True)

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        return await fetch_fn(src.url)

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


class LeverAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="lever", authoritative=True, supports_conditional_http=True)

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        return await fetch_fn(f"https://api.lever.co/v0/postings/{src.url}?mode=json")

    def parse_posting(self, posting: dict[str, Any], src: SourceConfig) -> JobEntry | None:
        try:
            title = posting.get("text", "").strip()
            if not is_strictly_cyber_job(title):
                return None
            cats = posting.get("categories", {})
            location = cats.get("location", "Remote") or "Remote"
            jt_lower = (cats.get("commitment", "full-time") or "full-time").lower()
            if "intern" in jt_lower or "intern" in title.lower():
                job_type = "internship"
            elif "contract" in jt_lower or "freelance" in jt_lower:
                job_type = "contract"
            elif "part" in jt_lower:
                job_type = "part-time"
            else:
                job_type = "full-time"
            remote = (
                posting.get("workplaceType", "") == "remote"
                or "remote" in location.lower()
                or "anywhere" in location.lower()
            )
            description = (posting.get("descriptionPlain", "") or posting.get("descriptionBodyPlain", "") or "")[:5000]
            return JobEntry(
                id=f"lever_{src.name}_{posting.get('id', abs(hash(title + location)))}",
                source=src.name,
                source_url=f"https://jobs.lever.co/{src.url}",
                title=title,
                company=src.name,
                location=location,
                remote=remote,
                job_type=job_type,
                domain_tags=[],
                description=description,
                apply_url=posting.get("applyUrl", posting.get("hostedUrl", "")),
                posted_date=str(posting.get("createdAt", "")),
                ats_provider="Lever",
            )
        except Exception:
            return None

    def parse(self, raw_payload: Any, src: SourceConfig) -> tuple[list[JobEntry], int]:
        if not raw_payload:
            return [], 0
        try:
            postings = json.loads(raw_payload)
        except json.JSONDecodeError:
            return [], 0
        if not isinstance(postings, list):
            return [], 0
        entries = [j for p in postings if isinstance(p, dict) and (j := self.parse_posting(p, src)) is not None]
        return entries, len(postings)


class AshbyAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="ashby", authoritative=True, supports_conditional_http=True)

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        return await fetch_fn(f"https://api.ashbyhq.com/posting-api/job-board/{src.url}")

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


class SmartRecruitersAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="smartrecruiters", authoritative=True, supports_conditional_http=True)

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        return await fetch_fn(f"https://api.smartrecruiters.com/v1/companies/{src.url}/postings?status=PUBLIC&limit=100")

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


class BambooHRAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="bamboohr", authoritative=True, supports_conditional_http=True)

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        return await fetch_fn(f"https://{src.url}.bamboohr.com/careers/list")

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
            location = loc_data.get("label", f"{loc_data.get('city', '')}, {loc_data.get('state', '')}, {loc_data.get('country', '')}".strip(", ")) or "Remote"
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


class WorkableAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="workable", authoritative=True, supports_conditional_http=True)

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        return await fetch_fn(f"https://apply.workable.com/api/v3/accounts/{src.url}/jobs?state=published&limit=50")

    def parse(self, raw_payload: Any, src: SourceConfig) -> tuple[list[JobEntry], int]:
        if not raw_payload:
            return [], 0
        try:
            postings = json.loads(raw_payload).get("results", [])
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
            location = f"{p.get('city', '')}, {p.get('country', '')}".strip(", ") or "Remote"
            emp = (p.get("employment_type", "") or "").lower()
            job_type = (
                "internship" if "intern" in emp or "intern" in title.lower()
                else ("part-time" if "part" in emp else ("contract" if "contract" in emp else "full-time"))
            )
            shortcode = p.get("shortcode", p.get("id", ""))
            entries.append(
                JobEntry(
                    id=f"workable_{src.name}_{p.get('id', abs(hash(title + location)))}",
                    source=src.name,
                    source_url=f"https://apply.workable.com/{src.url}/",
                    title=title,
                    company=src.name,
                    location=location,
                    remote=bool(p.get("telecommuting", False)) or "remote" in location.lower(),
                    job_type=job_type,
                    domain_tags=[],
                    description="",
                    apply_url=p.get("url", f"https://apply.workable.com/{src.url}/j/{shortcode}/"),
                    posted_date=p.get("published_on", ""),
                    ats_provider="Workable",
                )
            )
        return entries, len(postings)


class RecruiteeAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="recruitee", authoritative=True, supports_conditional_http=True)

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        return await fetch_fn(f"https://{src.url}.recruitee.com/api/offers/")

    def parse(self, raw_payload: Any, src: SourceConfig) -> tuple[list[JobEntry], int]:
        if not raw_payload:
            return [], 0
        try:
            offers = json.loads(raw_payload).get("offers", [])
        except json.JSONDecodeError:
            return [], 0
        if not isinstance(offers, list):
            return [], 0
        entries: list[JobEntry] = []
        for offer in offers:
            if not isinstance(offer, dict):
                continue
            title = (offer.get("title") or "").strip()
            if not is_strictly_cyber_job(title):
                continue
            location = f"{offer.get('city', '')}, {offer.get('country', '')}".strip(", ") or "Remote"
            kind = (offer.get("kind_of_day", "") or "").lower()
            job_type = (
                "internship" if "intern" in kind or "intern" in title.lower()
                else ("part-time" if "part" in kind else ("contract" if "contract" in kind or "freelance" in kind else "full-time"))
            )
            entries.append(
                JobEntry(
                    id=f"recruitee_{src.name}_{offer.get('id', abs(hash(title + location)))}",
                    source=src.name,
                    source_url=f"https://{src.url}.recruitee.com/",
                    title=title,
                    company=src.name,
                    location=location,
                    remote=bool(offer.get("remote", False)) or "remote" in location.lower(),
                    job_type=job_type,
                    domain_tags=[],
                    description="",
                    apply_url=offer.get("careers_url", f"https://{src.url}.recruitee.com/o/{offer.get('slug', '')}"),
                    posted_date=offer.get("starts_at", "") or "",
                    ats_provider="Recruitee",
                )
            )
        return entries, len(offers)
