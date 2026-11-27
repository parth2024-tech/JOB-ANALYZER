"""Naukri.com headless Playwright scraper adapter."""
from __future__ import annotations

import asyncio
from typing import Any

from app.domain.models import JobEntry
from app.scraper.base import AdapterMetadata, BaseAdapter, FetchCallable, SourceConfig


class NaukriPlaywrightAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="playwright", authoritative=False, supports_conditional_http=False, lane="slow")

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
                    user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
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
