"""Gradcracker STEM & Cybersecurity work placements, internships, and graduate schemes adapter."""
from __future__ import annotations

import re
from typing import Any

from bs4 import BeautifulSoup

from app.domain.models import JobEntry
from app.scraper.base import AdapterMetadata, BaseAdapter, FetchCallable, SourceConfig


class GradcrackerAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="gradcracker", authoritative=False, supports_conditional_http=True, lane="fast")

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        hdrs = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Referer": "https://www.gradcracker.com/",
        }
        return await fetch_fn(src.url, extra_headers=hdrs, use_conditional=True)

    def parse(self, raw_payload: Any, src: SourceConfig) -> tuple[list[JobEntry], int]:
        if not raw_payload or not isinstance(raw_payload, str):
            return [], 0

        soup = BeautifulSoup(raw_payload, "html.parser")
        links = soup.find_all("a", href=re.compile(r"/hub/\d+/([^/]+)/(work-placement-internship|graduate-job)/(\d+)/([^/]+)"))
        entries: list[JobEntry] = []
        seen: set[str] = set()

        for a in links:
            href = a.get("href") or ""
            m = re.search(r"/hub/\d+/([^/]+)/(work-placement-internship|graduate-job)/(\d+)/([^/]+)", href)
            if not m:
                continue

            comp_slug, job_type_slug, job_num, title_slug = m.groups()
            direct_url = href if href.startswith("http") else f"https://www.gradcracker.com{href}"
            if direct_url in seen:
                continue
            seen.add(direct_url)

            raw_title = a.get_text(strip=True)
            if not raw_title or len(raw_title) < 3 or any(w in raw_title.lower() for w in ("view job", "add to", "shortlisted")):
                raw_title = title_slug.replace("-", " ").title()

            company = comp_slug.replace("-", " ").title()
            if company.lower() in ("featured graduate employer", "featured employer"):
                company = "Enterprise Partner"

            container = a.parent
            for _ in range(4):
                if container and container.parent:
                    container = container.parent
            snippet = container.get_text(" ", strip=True)[:450] if container else ""

            is_intern = "intern" in job_type_slug or "placement" in job_type_slug or "intern" in raw_title.lower()
            job_type = "internship" if is_intern else "full-time"

            entry = JobEntry(
                id=f"gradcracker_{job_num}",
                source=src.name or "Gradcracker STEM",
                source_url=src.url,
                title=raw_title,
                company=company,
                location="UK / Global Remote",
                remote=("remote" in snippet.lower() or "remote" in raw_title.lower()),
                job_type=job_type,
                domain_tags=["cybersecurity", "software"],
                description=snippet,
                apply_url=direct_url,
            )
            entries.append(entry)

        return entries, len(entries)
