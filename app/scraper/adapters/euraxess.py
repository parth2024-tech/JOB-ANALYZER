"""Euraxess European Commission Research Internships, Fellowships, and Lab Positions adapter."""
from __future__ import annotations

import re
from typing import Any

from bs4 import BeautifulSoup

from app.domain.models import JobEntry
from app.scraper.base import AdapterMetadata, BaseAdapter, FetchCallable, SourceConfig


class EuraxessAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="euraxess", authoritative=False, supports_conditional_http=True, lane="fast")

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        hdrs = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Referer": "https://euraxess.ec.europa.eu/",
        }
        return await fetch_fn(src.url, extra_headers=hdrs, use_conditional=True)

    def parse(self, raw_payload: Any, src: SourceConfig) -> tuple[list[JobEntry], int]:
        if not raw_payload or not isinstance(raw_payload, str):
            return [], 0

        soup = BeautifulSoup(raw_payload, "html.parser")
        articles = soup.find_all("article")
        entries: list[JobEntry] = []
        seen: set[str] = set()

        for art in articles:
            h3 = art.find("h3")
            if not h3:
                continue
            a = h3.find("a")
            raw_title = a.get_text(strip=True) if a else h3.get_text(strip=True)
            href = a.get("href") if a else ""
            if not href or href in seen:
                continue
            seen.add(href)

            direct_url = f"https://euraxess.ec.europa.eu{href}" if href.startswith("/") else href
            job_id_m = re.search(r"/jobs/(\d+)", href)
            job_id = f"euraxess_{job_id_m.group(1)}" if job_id_m else f"euraxess_{abs(hash(href)) % 1000000}"

            # Organization or Research Institute
            org_el = art.find("div", class_=lambda c: c and ("organisation" in c or "organization" in c))
            if org_el:
                org_name = org_el.get_text(strip=True)
            else:
                first_div = art.find("div")
                org_name = first_div.get_text(strip=True)[:45] if first_div else "European Research Institute"

            if "sectorhigher education" in org_name.lower():
                org_name = "EU Academic & Research Consortium"

            snippet = art.get_text(" ", strip=True)[:450]

            is_intern = any(k in raw_title.lower() or k in snippet.lower() for k in ("intern", "master", "phd", "trainee", "fellowship", "student"))
            job_type = "internship" if is_intern else "full-time"

            entry = JobEntry(
                id=job_id,
                source=src.name or "Euraxess Research",
                source_url=src.url,
                title=raw_title,
                company=org_name,
                location="Europe / Research Fellowship",
                remote=("remote" in snippet.lower() or "remote" in raw_title.lower()),
                job_type=job_type,
                domain_tags=["cybersecurity", "research"],
                description=snippet,
                apply_url=direct_url,
            )
            entries.append(entry)

        return entries, len(entries)
