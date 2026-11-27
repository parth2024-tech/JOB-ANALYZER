"""Internshala AJAX endpoint adapter (Chrome TLS via TieredHttpClient)."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from bs4 import BeautifulSoup

from app.core.telemetry import log_structured
from app.domain.models import JobEntry
from app.domain.normalization import (
    extract_stipend_inr,
    is_in_office_india_opportunity,
    is_strictly_cyber_job,
)
from app.scraper.base import AdapterMetadata, BaseAdapter, FetchCallable, SourceConfig


class InternshalaAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="internshala_ajax", authoritative=False, supports_conditional_http=False, lane="slow")

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        hdrs = {
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Referer": "https://internshala.com/internships/cyber-security-internship/",
        }
        return await fetch_fn(src.url, extra_headers=hdrs)

    def parse(self, raw_payload: Any, src: SourceConfig) -> tuple[list[JobEntry], int]:
        if not raw_payload:
            return [], 0
        try:
            data = json.loads(raw_payload)
        except Exception:
            log_structured("warning", "schema_drift_detected", source=src.name, detail="Invalid Internshala JSON")
            return [], 0

        html_chunk = data.get("internship_list_html", "") or data.get("job_list_html", "")
        if not html_chunk:
            return [], 0

        soup = BeautifulSoup(html_chunk, "html.parser")
        cards = soup.find_all("div", class_="individual_internship")
        total = len(cards)
        today_dt = datetime.now(timezone.utc)
        today_str = today_dt.strftime("%Y-%m-%d")

        entries: list[JobEntry] = []
        for c in cards:
            title_elem = c.find(class_="job-title-href")
            comp_elem = c.find(class_="company-name")
            loc_elem = c.find(class_="locations")
            stipend_elem = c.find(class_="stipend") or c.find(class_="desktop") or c.find(class_="salary")

            title = title_elem.get_text(strip=True) if title_elem else ""
            company = comp_elem.get_text(strip=True) if comp_elem else ""
            if not title or not company:
                continue

            loc = loc_elem.get_text(strip=True) if loc_elem else "India"
            href = c.get("data-href") or (title_elem.get("href") if title_elem else "")
            if not href:
                continue
            apply_url = f"https://internshala.com{href}" if href.startswith("/") else href

            card_text = c.get_text(separator=" ", strip=True)
            if not is_strictly_cyber_job(title, card_text):
                continue

            internship_id = c.get("internshipid") or abs(hash(apply_url))
            stipend_raw = stipend_elem.get_text(strip=True) if stipend_elem else ""
            stipend_val, stipend_disp = extract_stipend_inr(stipend_raw)

            remote = "work from home" in loc.lower() or "remote" in loc.lower()
            is_in_office = is_in_office_india_opportunity(loc, remote)

            posted_date = today_str
            days_match = re.search(r"(\d+)\s+day[s]?\s+ago", card_text, re.IGNORECASE)
            week_match = re.search(r"(\d+)\s+week[s]?\s+ago", card_text, re.IGNORECASE)
            if days_match:
                posted_date = (today_dt - timedelta(days=int(days_match.group(1)))).strftime("%Y-%m-%d")
            elif week_match:
                posted_date = (today_dt - timedelta(days=int(week_match.group(1)) * 7)).strftime("%Y-%m-%d")
            elif "yesterday" in card_text.lower():
                posted_date = (today_dt - timedelta(days=1)).strftime("%Y-%m-%d")

            emp_type = (c.get("employment_type") or "").lower()
            is_intern = "intern" in emp_type or "intern" in title.lower() or "internship" in src.url
            job_type = "internship" if is_intern else "full-time"
            logo_elem = c.find("img")
            logo_url = logo_elem.get("src") if logo_elem else ""

            entries.append(
                JobEntry(
                    id=f"internshala_{internship_id}",
                    source=src.name,
                    source_url=src.url,
                    title=title,
                    company=company,
                    location=loc,
                    remote=remote,
                    job_type=job_type,
                    domain_tags=[],
                    description=card_text[:4000],
                    apply_url=apply_url,
                    posted_date=posted_date,
                    logo_url=logo_url or "",
                    salary_display=stipend_disp,
                    min_exp_years=0.0 if is_intern else None,
                    is_in_office_india=is_in_office,
                    stipend_inr_monthly=stipend_val,
                    credibility_score=1.0,
                    ats_provider="Internshala",
                )
            )
        return entries, total
