"""Tiered HTTP fetch client: aiohttp for open APIs + curl_cffi TLS impersonation for anti-bot targets."""
from __future__ import annotations

import asyncio
import random
import urllib.parse
from dataclasses import dataclass
from typing import Any

import aiohttp

from app.core.config import get_settings
from app.core.telemetry import log_structured
from app.scraper.traffic import DomainTrafficController

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:132.0) Gecko/20100101 Firefox/132.0",
]

BROWSER_TLS_DOMAINS = {
    "www.linkedin.com": "https://www.linkedin.com/jobs/",
    "linkedin.com": "https://www.linkedin.com/jobs/",
    "in.linkedin.com": "https://www.linkedin.com/jobs/",
    "wellfound.com": "https://wellfound.com/jobs",
    "internshala.com": "https://internshala.com/",
}


@dataclass(frozen=True)
class FetchResult:
    text: str | None
    status: int = 0
    not_modified: bool = False
    soft_blocked: bool = False
    soft_block_reason: str = ""
    etag: str = ""
    last_modified: str = ""


def detect_soft_block(url: str, status: int, body: str) -> tuple[bool, str]:
    """Detect silent HTTP 200 anti-bot blocks (LinkedIn authwall, Cloudflare, empty shells)."""
    if status in (403, 429, 999):
        return True, f"http_{status}"
    if not body:
        return False, ""

    domain = (urllib.parse.urlparse(url).hostname or "").lower()
    lower = body.lower()

    if "attention required! | cloudflare" in lower or "cf-browser-verification" in lower or "cf-turnstile" in lower:
        return True, "cloudflare_challenge"
    if "just a moment..." in lower and len(lower) < 25000:
        return True, "cloudflare_js_challenge"

    if "linkedin.com" in domain:
        if ("/authwall" in lower or "sign in to view" in lower or "join now to see" in lower) and "base-card" not in lower:
            return True, "linkedin_authwall"
        if "/jobs-guest/" in url.lower() and "base-card" not in lower and "job-search-card" not in lower:
            genuine_empty = ("no matching jobs" in lower) or ("couldn't find a match" in lower) or ("0 results" in lower)
            if not genuine_empty and (len(lower.strip()) < 2500 or "<html" in lower):
                return True, "linkedin_empty_throttle_shell"

    if "wellfound.com" in domain and "<html" in lower and "__next_data__" not in lower:
        return True, "wellfound_empty_shell"

    if "internshala.com" in domain and ("verify you are human" in lower or ("captcha" in lower and len(lower) < 15000)):
        return True, "internshala_captcha"

    return False, ""


class TieredHttpClient:
    """Routes standard endpoints through aiohttp and anti-bot hosts through curl_cffi Chrome TLS."""

    def __init__(
        self,
        traffic: DomainTrafficController,
        session: aiohttp.ClientSession | None = None,
        proxy_url: str | None = None,
    ):
        self.traffic = traffic
        self.session = session
        self.proxy_url = proxy_url if proxy_url is not None else (get_settings().proxy_url or None)
        self._cffi_session: Any = None
        self._warmed_hosts: set[str] = set()
        self._warmup_locks: dict[str, asyncio.Lock] = {}

    async def close(self) -> None:
        if self._cffi_session is not None:
            try:
                await self._cffi_session.close()
            except Exception:
                pass
            self._cffi_session = None

    def _ensure_cffi(self) -> Any:
        if self._cffi_session is None:
            from curl_cffi.requests import AsyncSession

            kwargs: dict[str, Any] = {"impersonate": "chrome", "timeout": 22}
            if self.proxy_url:
                kwargs["proxy"] = self.proxy_url
            self._cffi_session = AsyncSession(**kwargs)
        return self._cffi_session

    async def _warmup_if_needed(self, domain: str) -> None:
        warmup_url = BROWSER_TLS_DOMAINS.get(domain)
        if not warmup_url or domain in self._warmed_hosts:
            return
        lock = self._warmup_locks.setdefault(domain, asyncio.Lock())
        async with lock:
            if domain in self._warmed_hosts:
                return
            try:
                sess = self._ensure_cffi()
                await sess.get(warmup_url, headers={"Accept-Language": "en-US,en;q=0.9"})
            except Exception as exc:
                log_structured("debug", "session_warmup_skipped", domain=domain, error=str(exc))
            finally:
                self._warmed_hosts.add(domain)

    async def fetch(
        self,
        url: str,
        *,
        retries: int = 3,
        extra_headers: dict[str, str] | None = None,
        cond_headers: dict[str, str] | None = None,
        force_browser_tls: bool = False,
    ) -> FetchResult:
        domain = (urllib.parse.urlparse(url).hostname or "default").lower()
        use_cffi = force_browser_tls or (domain in BROWSER_TLS_DOMAINS)

        sem, _ = await self.traffic.acquire(url)
        try:
            if use_cffi:
                return await self._fetch_cffi(url, domain, retries=retries, extra_headers=extra_headers)
            return await self._fetch_aiohttp(
                url, retries=retries, extra_headers=extra_headers, cond_headers=cond_headers
            )
        finally:
            sem.release()

    async def _fetch_cffi(
        self, url: str, domain: str, *, retries: int, extra_headers: dict[str, str] | None
    ) -> FetchResult:
        await self._warmup_if_needed(domain)
        sess = self._ensure_cffi()
        hdrs = {
            "Accept-Language": "en-US,en;q=0.9",
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        }
        if extra_headers:
            hdrs.update(extra_headers)

        last_status = 0
        for attempt in range(retries):
            try:
                resp = await sess.get(url, headers=hdrs, allow_redirects=True)
                last_status = int(resp.status_code)
                text = resp.text or ""
                blocked, reason = detect_soft_block(url, last_status, text)
                if blocked:
                    log_structured("warning", "soft_block_detected", url=url[:120], status=last_status, reason=reason)
                    if last_status == 429 and attempt < retries - 1:
                        await asyncio.sleep(min(15, 3 * (attempt + 1)))
                        continue
                    return FetchResult(text=None, status=last_status, soft_blocked=True, soft_block_reason=reason)
                if last_status == 200:
                    return FetchResult(text=text, status=200)
                if last_status in (404, 410):
                    return FetchResult(text=None, status=last_status)
            except Exception as exc:
                log_structured("debug", "cffi_fetch_retry", url=url[:120], attempt=attempt, error=str(exc))
            if attempt < retries - 1:
                await asyncio.sleep(1.5 * (2**attempt))
        return FetchResult(text=None, status=last_status)

    async def _fetch_aiohttp(
        self,
        url: str,
        *,
        retries: int,
        extra_headers: dict[str, str] | None,
        cond_headers: dict[str, str] | None,
    ) -> FetchResult:
        if self.session is None:
            return FetchResult(text=None, status=0)

        last_status = 0
        for attempt in range(retries):
            try:
                hdrs = {"User-Agent": random.choice(USER_AGENTS)}
                if cond_headers:
                    hdrs.update(cond_headers)
                if extra_headers:
                    hdrs.update(extra_headers)

                req_kwargs: dict[str, Any] = {"headers": hdrs, "allow_redirects": True}
                if self.proxy_url:
                    req_kwargs["proxy"] = self.proxy_url

                async with self.session.get(url, **req_kwargs) as resp:
                    last_status = int(resp.status)
                    if last_status == 304:
                        return FetchResult(text=None, status=304, not_modified=True)
                    if last_status == 200:
                        text = await resp.text(errors="replace")
                        blocked, reason = detect_soft_block(url, last_status, text)
                        if blocked:
                            return FetchResult(text=None, status=200, soft_blocked=True, soft_block_reason=reason)
                        etag = resp.headers.get("ETag", "") if hasattr(resp, "headers") and resp.headers else ""
                        lm = resp.headers.get("Last-Modified", "") if hasattr(resp, "headers") and resp.headers else ""
                        return FetchResult(text=text, status=200, etag=etag, last_modified=lm)
                    if last_status == 429:
                        retry_after = int(resp.headers.get("Retry-After", 5))
                        await asyncio.sleep(min(retry_after, 30))
                    elif last_status in (403, 404, 410):
                        blocked = last_status == 403
                        return FetchResult(
                            text=None,
                            status=last_status,
                            soft_blocked=blocked,
                            soft_block_reason=f"http_{last_status}" if blocked else "",
                        )
            except asyncio.TimeoutError:
                pass
            except Exception:
                pass
            if attempt < retries - 1:
                await asyncio.sleep(2**attempt)
        return FetchResult(text=None, status=last_status, soft_blocked=(last_status == 429), soft_block_reason="http_429" if last_status == 429 else "")
