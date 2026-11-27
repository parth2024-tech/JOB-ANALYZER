"""Smart, low-false-positive ATS-aware link verification service."""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Any

import aiohttp

CLOSED_PHRASES = (
    "job is no longer available",
    "position has been filled",
    "job has expired",
    "this job has been closed",
    "page not found",
    "job no longer exists",
    "no longer accepting applications",
    "we cannot find the page",
    "this position is closed",
)

INCONCLUSIVE_STATUSES = {401, 403, 405, 406, 429, 500, 502, 503, 504, 999}
EXPIRED_STATUSES = {404, 410}


@dataclass
class LinkCheckResult:
    job_id: str
    url: str
    outcome: str  # "live" | "expired" | "inconclusive"
    status_code: int
    reason: str


class SmartLinkVerifier:
    """Verifies apply URLs without false-positive expirations on anti-bot protected ATS hosts."""

    DEFAULT_HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
    }

    def __init__(self, concurrency: int = 8, timeout_seconds: float = 8.0):
        self.semaphore = asyncio.Semaphore(concurrency)
        self.timeout_seconds = timeout_seconds

    async def verify_single(self, session: aiohttp.ClientSession, job_id: str, url: str) -> LinkCheckResult:
        if not url or not url.startswith(("http://", "https://")):
            return LinkCheckResult(job_id, url or "", "expired", 0, "Missing or invalid HTTP URL")

        async with self.semaphore:
            if "myworkdayjobs.com" in url.lower():
                return await self._check_workday(session, job_id, url)
            return await self._check_generic(session, job_id, url)

    async def _check_workday(self, session: aiohttp.ClientSession, job_id: str, url: str) -> LinkCheckResult:
        try:
            m_tenant = re.match(r"https://([^.]+)\.(wd\d+)\.myworkdayjobs\.com/([^/]+)", url)
            if not m_tenant:
                return LinkCheckResult(job_id, url, "inconclusive", 0, "Unknown Workday URL format")
            tenant, cluster, site = m_tenant.group(1), m_tenant.group(2), m_tenant.group(3)
            m_jobid = re.search(r"_([A-Za-z0-9\-]+)(?:\?|$)", url)
            if not m_jobid:
                return LinkCheckResult(job_id, url, "inconclusive", 0, "Workday job ID not found")
            job_key = m_jobid.group(1)

            cxs_url = f"https://{tenant}.{cluster}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs"
            payload = {"searchText": job_key, "limit": 1, "offset": 0, "appliedFacets": {}}
            async with session.post(
                cxs_url,
                json=payload,
                headers={**self.DEFAULT_HEADERS, "Content-Type": "application/json"},
                timeout=aiohttp.ClientTimeout(total=self.timeout_seconds),
            ) as resp:
                if resp.status != 200:
                    return LinkCheckResult(job_id, url, "inconclusive", resp.status, f"CXS HTTP {resp.status}")
                data = await resp.json(content_type=None)
                if data.get("total", 1) == 0:
                    return LinkCheckResult(job_id, url, "expired", 200, "Workday CXS total=0")
                return LinkCheckResult(job_id, url, "live", 200, "Workday CXS active")
        except Exception as exc:
            return LinkCheckResult(job_id, url, "inconclusive", 0, f"Workday error: {str(exc)[:60]}")

    async def _check_generic(self, session: aiohttp.ClientSession, job_id: str, url: str) -> LinkCheckResult:
        try:
            async with session.get(
                url,
                timeout=aiohttp.ClientTimeout(total=self.timeout_seconds),
                allow_redirects=True,
            ) as resp:
                status = resp.status
                if status in EXPIRED_STATUSES:
                    return LinkCheckResult(job_id, url, "expired", status, f"HTTP {status}")
                if status in INCONCLUSIVE_STATUSES or status >= 400:
                    return LinkCheckResult(job_id, url, "inconclusive", status, f"Protected/transient HTTP {status}")

                final_low = str(resp.url).lower()
                raw = await resp.content.read(8192)
                text_low = raw.decode("utf-8", errors="ignore").lower()

                if "greenhouse.io" in url.lower() and ("error=true" in final_low or "error=true" in text_low):
                    return LinkCheckResult(job_id, url, "expired", status, "Greenhouse error=true redirect")

                for phrase in CLOSED_PHRASES:
                    if phrase in text_low:
                        return LinkCheckResult(job_id, url, "expired", status, f"Closed marker: {phrase}")

                return LinkCheckResult(job_id, url, "live", status, "OK")
        except Exception as exc:
            return LinkCheckResult(job_id, url, "inconclusive", 0, f"Network error: {str(exc)[:60]}")

    async def verify_batch(self, rows: list[dict[str, Any]]) -> list[LinkCheckResult]:
        if not rows:
            return []
        async with aiohttp.ClientSession(headers=self.DEFAULT_HEADERS) as session:
            tasks = [self.verify_single(session, str(r["id"]), str(r.get("apply_url") or "")) for r in rows]
            return list(await asyncio.gather(*tasks))
