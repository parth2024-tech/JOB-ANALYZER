"""Remotive public API adapter."""
from __future__ import annotations

import json
import re
from typing import Any

from bs4 import BeautifulSoup

from app.domain.models import JobEntry
from app.domain.normalization import is_strictly_cyber_job
from app.scraper.base import AdapterMetadata, BaseAdapter, FetchCallable, SourceConfig


class RemotiveAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="remotive", authoritative=False, supports_conditional_http=True)

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        return await fetch_fn(src.url, use_conditional=True)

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
        return entries, len(jobs_list)
