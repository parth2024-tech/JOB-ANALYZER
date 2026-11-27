"""Domestic India & SSR adapters (Internshala AJAX, Wellfound SSR, LinkedIn Guest, Naukri)."""
from __future__ import annotations

import asyncio
import json
import re
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any

from bs4 import BeautifulSoup

from app.core.telemetry import log_structured
from app.scraper.base import AdapterMetadata, BaseAdapter, FetchCallable, SourceConfig
from database import (
    JobEntry,
    extract_stipend_inr,
    is_in_office_india_opportunity,
    is_strictly_cyber_job,
)


class InternshalaAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="internshala_ajax", authoritative=False, supports_conditional_http=False)

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        hdrs = {
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json, text/javascript, */*; q=0.01",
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


class WellfoundAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="wellfound_seo", authoritative=False, supports_conditional_http=False)

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        hdrs = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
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


class LinkedInGuestAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="linkedin_guest", authoritative=False, supports_conditional_http=False)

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
            if html:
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


class NaukriPlaywrightAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="playwright", authoritative=False, supports_conditional_http=False)

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> list[dict[str, str]]:
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            return []
        jobs_extracted: list[dict[str, str]] = []
        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(
                    headless=True,
                    args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
                )
                context = await browser.new_context(
                    user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
                    viewport={"width": 1366, "height": 768},
                    locale="en-IN",
                )
                page = await context.new_page()
                await page.route("**/*.{png,jpg,gif,svg,woff,woff2}", lambda r: r.abort())
                await page.goto(src.url, wait_until="domcontentloaded", timeout=30000)
                await asyncio.sleep(3)

                job_cards = []
                for sel in ("article.jobTuple", "div.jobTuple", "div[class*='srp-jobtuple']", "div.job-post", "li.sjw__tuple", "article[data-job-id]"):
                    cards = await page.query_selector_all(sel)
                    if cards:
                        job_cards = cards
                        break
                for card in job_cards[:25]:
                    try:
                        title_el = await card.query_selector("a.title, a[data-analytics-label='srp-jobTuple-title'], h2 a, .jobTitle a")
                        title = (await title_el.inner_text()).strip() if title_el else ""
                        company_el = await card.query_selector("a.subTitle, a[data-analytics-label='company'], .companyInfo a, .company-name")
                        company = (await company_el.inner_text()).strip() if company_el else ""
                        loc_el = await card.query_selector("span.location, li.location, .locWdth, .naukri-icon.loc")
                        location = ((await loc_el.inner_text()).strip() if loc_el else "India") or "India"
                        sal_el = await card.query_selector("span.salary, li.salary, .sal, .naukri-icon.salary")
                        salary_text = await sal_el.inner_text() if sal_el else ""
                        link_el = await card.query_selector("a.title, a[data-analytics-label='srp-jobTuple-title'], h2 a")
                        apply_url = (await link_el.get_attribute("href")) if link_el else src.url
                        if apply_url and not apply_url.startswith("http"):
                            apply_url = f"https://www.naukri.com{apply_url}"
                        if title and company:
                            jobs_extracted.append({
                                "title": title,
                                "company": company,
                                "location": location,
                                "salary_text": salary_text,
                                "apply_url": apply_url or src.url,
                            })
                    except Exception:
                        continue
                await browser.close()
        except Exception:
            return []
        return jobs_extracted

    def parse(self, raw_payload: Any, src: SourceConfig) -> tuple[list[JobEntry], int]:
        if not raw_payload:
            return [], 0
        entries = [
            JobEntry(
                id=f"naukri_{abs(hash(jd['title'] + jd['company'] + jd['location']))}",
                source=src.name,
                source_url=src.url,
                title=jd["title"],
                company=jd["company"],
                location=jd["location"],
                remote="remote" in jd["location"].lower() or "work from home" in jd["location"].lower(),
                job_type="internship" if "intern" in jd["title"].lower() else "full-time",
                domain_tags=[],
                description=jd.get("salary_text", ""),
                apply_url=jd["apply_url"],
            )
            for jd in raw_payload
        ]
        return entries, len(raw_payload)
