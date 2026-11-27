"""LinkedIn Guest Voyager API adapter with authwall detection."""
from __future__ import annotations

import re
import urllib.parse
from typing import Any

from bs4 import BeautifulSoup

from app.core.telemetry import log_structured
from app.domain.models import JobEntry
from app.scraper.base import AdapterMetadata, BaseAdapter, FetchCallable, SourceConfig


class LinkedInGuestAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="linkedin_guest", authoritative=False, supports_conditional_http=False, lane="slow")

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> list[tuple[str, bool]]:
        base_url = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
        parsed = urllib.parse.urlparse(src.url)
        qparams = urllib.parse.parse_qs(parsed.query)
        keywords = qparams.get("keywords", ["cybersecurity intern"])[0]
        geo_id = qparams.get("geoId", ["102713980"])[0]
        wt = qparams.get("f_WT", [""])[0]
        is_remote = wt == "2" or ("remote" in src.url.lower() and wt != "1")

        pages: list[tuple[str, bool]] = []
        for start_idx in (0, 25):
            params: dict[str, str] = {
                "keywords": keywords,
                "geoId": geo_id,
                "f_TPR": "r604800",
                "start": str(start_idx),
            }
            if wt in {"1", "2", "3"}:
                params["f_WT"] = wt
            elif is_remote:
                params["f_WT"] = "2"

            url = f"{base_url}?{urllib.parse.urlencode(params)}"
            html = await fetch_fn(url)
            if not html:
                break
            lower = html.lower()
            if ("/authwall" in lower or "sign in" in lower) and "base-card" not in lower:
                log_structured("warning", "linkedin_guest_authwall", source=src.name, start=start_idx)
                break
            pages.append((html, is_remote))
        return pages

    def parse(self, raw_payload: Any, src: SourceConfig) -> tuple[list[JobEntry], int]:
        if not raw_payload:
            return [], 0
        entries: list[JobEntry] = []
        total = 0
        for html, is_remote in raw_payload:
            soup = BeautifulSoup(html, "html.parser")
            cards = soup.find_all("li") or soup.find_all("div", class_="base-card")
            total += len(cards)
            for card in cards:
                try:
                    title_elem = card.find("h3", class_="base-search-card__title")
                    title = title_elem.get_text(strip=True) if title_elem else ""
                    if not title:
                        continue
                    comp_elem = card.find("h4", class_="base-search-card__subtitle")
                    company = comp_elem.get_text(strip=True) if comp_elem else "Unknown"
                    loc_elem = card.find("span", class_="job-search-card__location")
                    location = loc_elem.get_text(strip=True) if loc_elem else "India"
                    link_elem = card.find("a", class_="base-card__full-link")
                    apply_url = str(link_elem["href"]) if link_elem and link_elem.has_attr("href") else ""
                    if not apply_url:
                        any_a = card.find("a", href=re.compile(r"/jobs/view/"))
                        apply_url = str(any_a["href"]) if any_a else ""
                    if not apply_url:
                        continue
                    apply_url = apply_url.split("?")[0]
                    time_elem = card.find("time")
                    posted_date = str(time_elem["datetime"]) if time_elem and time_elem.has_attr("datetime") else ""
                    img_elem = card.find("img")
                    logo_url = ""
                    if img_elem:
                        raw_logo = img_elem.get("data-delayed-url") or img_elem.get("src") or ""
                        logo_url = str(raw_logo).replace("&amp;", "&")
                    remote = is_remote or "remote" in location.lower()
                    job_type = "internship" if ("intern" in title.lower() or "internship" in title.lower()) else "full-time"
                    entries.append(
                        JobEntry(
                            id=f"linkedin_guest_{abs(hash(apply_url))}",
                            source=src.name,
                            source_url=src.url,
                            title=title,
                            company=company,
                            location=location,
                            remote=remote,
                            job_type=job_type,
                            domain_tags=[],
                            description=f"{title} at {company} - {location}",
                            apply_url=apply_url,
                            posted_date=posted_date,
                            logo_url=logo_url,
                            min_exp_years=0.0 if "intern" in title.lower() else None,
                            ats_provider="LinkedIn",
                        )
                    )
                except Exception:
                    continue
        return entries, total
