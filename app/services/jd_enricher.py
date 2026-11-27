"""Second-stage full job description fetcher and domain re-enrichment service."""
from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from typing import Any

import aiohttp
from bs4 import BeautifulSoup

from app.core.telemetry import log_structured
from app.scraper.client import TieredHttpClient, detect_soft_block
from app.scraper.traffic import DomainTrafficController
from database import JobDatabase


def extract_jd_from_html(html: str) -> str:
    """Extract clean, substantive job description prose from HTML or embedded JSON-LD."""
    if not html:
        return ""

    soup = BeautifulSoup(html, "html.parser")

    # 1. Try schema.org JobPosting JSON-LD first (structured & authoritative)
    for script in soup.find_all("script", type="application/ld+json"):
        raw = (script.string or "").strip()
        if not raw:
            continue
        try:
            payload = json.loads(raw)
        except Exception:
            continue
        candidates = payload if isinstance(payload, list) else [payload]
        for node in candidates:
            if isinstance(node, dict) and node.get("@type") == "JobPosting" and node.get("description"):
                desc_html = str(node["description"])
                text = BeautifulSoup(desc_html, "html.parser").get_text(separator="\n", strip=True)
                if len(text) >= 120:
                    return _clean_whitespace(text)[:6000]

    # 2. Target common ATS & job board description containers
    selectors = [
        "#content",
        ".job__description",
        ".show-more-less-html__markup",
        "section.description",
        ".internship_details",
        ".job-description",
        "[data-automation-id='jobPostingDescription']",
        "article",
        "main",
    ]
    for sel in selectors:
        el = soup.select_one(sel)
        if el:
            txt = _clean_whitespace(el.get_text(separator="\n", strip=True))
            if len(txt) >= 150:
                return txt[:6000]

    body = soup.body.get_text(separator="\n", strip=True) if soup.body else soup.get_text(separator="\n", strip=True)
    cleaned = _clean_whitespace(body)
    return cleaned[:6000] if len(cleaned) >= 150 else ""


def _clean_whitespace(text: str) -> str:
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


@dataclass
class EnrichmentStats:
    attempted: int = 0
    enriched: int = 0
    skipped: int = 0
    failed: int = 0


class JDEnricher:
    """Fetches full job descriptions for short-snippet eligible listings and re-runs YOE/skills/match."""

    def __init__(self, db: JobDatabase, keywords: list[str] | None = None, writer: Any = None):
        self.db = db
        self.keywords = keywords or []
        self.writer = writer

    async def _db_write(self, fn):
        if self.writer is not None:
            return await self.writer.execute(fn)
        return await asyncio.to_thread(fn)

    async def enrich_pending(
        self,
        limit: int = 25,
        concurrency: int = 4,
        client: TieredHttpClient | None = None,
    ) -> EnrichmentStats:
        stats = EnrichmentStats()
        candidates = await asyncio.to_thread(self.db.get_jobs_needing_jd_enrichment, limit)
        if not candidates:
            return stats

        own_session: aiohttp.ClientSession | None = None
        if client is None:
            own_session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(ssl=True, limit=12),
                timeout=aiohttp.ClientTimeout(total=12),
            )
            client = TieredHttpClient(DomainTrafficController(default_concurrency=concurrency), session=own_session)

        sem = asyncio.Semaphore(concurrency)

        async def _process(job: dict[str, Any]) -> None:
            url = (job.get("apply_url") or "").strip()
            if not url.startswith(("http://", "https://")):
                stats.skipped += 1
                return
            stats.attempted += 1
            async with sem:
                try:
                    res = await asyncio.wait_for(client.fetch(url, retries=1), timeout=12.0)
                    if res.soft_blocked or not res.text:
                        stats.skipped += 1
                        return
                    blocked, _ = detect_soft_block(url, res.status, res.text)
                    if blocked:
                        stats.skipped += 1
                        return
                    full_text = extract_jd_from_html(res.text)
                    if len(full_text) <= len(job.get("description") or "") or len(full_text) < 120:
                        stats.skipped += 1
                        return
                    ok = await self._db_write(
                        lambda: self.db.apply_jd_enrichment(job["id"], full_text, self.keywords)
                    )
                    if ok:
                        stats.enriched += 1
                    else:
                        stats.skipped += 1
                except Exception as exc:
                    stats.failed += 1
                    log_structured("debug", "jd_enrich_failed", job_id=job.get("id", ""), error=str(exc))

        try:
            await asyncio.gather(*(_process(c) for c in candidates))
        finally:
            if own_session is not None:
                await client.close()
                await own_session.close()
        return stats
