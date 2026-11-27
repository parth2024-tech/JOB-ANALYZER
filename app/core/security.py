"""Security guardrails: SSRF protection, CSV formula escaping, auth, CSRF, rate limiting."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import ipaddress
import socket
import time
import urllib.parse
from collections import defaultdict, deque
from typing import Any

import aiohttp

FORBIDDEN_HOSTS = {
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "metadata.google.internal",
    "metadata",
}

CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


class SSRFError(ValueError):
    """Raised when an outbound URL fails SSRF validation."""


def is_forbidden_ip(ip_str: str) -> bool:
    """Return True if IP address is private, loopback, link-local, multicast, or reserved."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return True

    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped

    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def validate_url_syntax(url: str) -> urllib.parse.ParseResult:
    """Validate URL syntax, scheme, and hostname without performing DNS resolution."""
    if not url or not isinstance(url, str):
        raise SSRFError("Empty or non-string URL")
    trimmed = url.strip()
    parsed = urllib.parse.urlparse(trimmed)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise SSRFError(f"Disallowed URL scheme: {parsed.scheme!r}")
    if not parsed.hostname:
        raise SSRFError("URL missing hostname")
    if parsed.username or parsed.password:
        raise SSRFError("Embedded credentials in URL are forbidden")
    host_lower = parsed.hostname.lower().rstrip(".")
    if host_lower in FORBIDDEN_HOSTS or host_lower.endswith(".local") or host_lower.endswith(".internal"):
        raise SSRFError(f"Forbidden internal hostname: {parsed.hostname}")
    return parsed


def validate_external_url_sync(url: str) -> str:
    """Synchronously validate URL and resolve DNS to ensure no internal/private IP target."""
    parsed = validate_url_syntax(url)
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)

    # Direct IP literal check before DNS
    try:
        ipaddress.ip_address(host)
        if is_forbidden_ip(host):
            raise SSRFError(f"Forbidden IP literal: {host}")
        return url.strip()
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise SSRFError(f"DNS resolution failed for {host}: {exc}") from exc

    if not infos:
        raise SSRFError(f"No DNS records resolved for {host}")

    for _, _, _, _, sockaddr in infos:
        resolved_ip = sockaddr[0]
        if is_forbidden_ip(resolved_ip):
            raise SSRFError(f"Hostname {host} resolved to forbidden IP {resolved_ip}")

    return url.strip()


async def validate_external_url(url: str) -> str:
    """Asynchronously validate URL and resolve DNS without blocking the event loop."""
    parsed = validate_url_syntax(url)
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)

    try:
        ipaddress.ip_address(host)
        if is_forbidden_ip(host):
            raise SSRFError(f"Forbidden IP literal: {host}")
        return url.strip()
    except ValueError:
        pass

    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise SSRFError(f"DNS resolution failed for {host}: {exc}") from exc

    if not infos:
        raise SSRFError(f"No DNS records resolved for {host}")

    for _, _, _, _, sockaddr in infos:
        resolved_ip = str(sockaddr[0])
        if is_forbidden_ip(resolved_ip):
            raise SSRFError(f"Hostname {host} resolved to forbidden IP {resolved_ip}")

    return url.strip()


async def safe_http_probe(
    session: aiohttp.ClientSession,
    url: str,
    method: str = "HEAD",
    timeout_seconds: float = 6.0,
    max_redirects: int = 5,
) -> tuple[int, str, str]:
    """
    Perform an SSRF-safe HTTP probe with manual redirect-hop IP verification.
    Returns (status_code, final_url, body_snippet).
    """
    current_url = await validate_external_url(url)
    timeout = aiohttp.ClientTimeout(total=timeout_seconds)

    for _ in range(max_redirects + 1):
        current_url = await validate_external_url(current_url)
        async with session.request(
            method,
            current_url,
            timeout=timeout,
            allow_redirects=False,
        ) as resp:
            if resp.status in {301, 302, 303, 307, 308}:
                loc = resp.headers.get("Location")
                if not loc:
                    return resp.status, current_url, ""
                current_url = urllib.parse.urljoin(current_url, loc)
                continue
            snippet = ""
            if method == "GET":
                raw = await resp.content.read(8192)
                snippet = raw.decode("utf-8", errors="ignore")
            return resp.status, str(resp.url), snippet

    raise SSRFError("Exceeded maximum safe redirect hops")


def sanitize_csv_cell(value: Any) -> str:
    """Neutralize CSV formula injection (OWASP) while preserving plain negative numbers."""
    if value is None:
        return ""
    text = str(value)
    if not text:
        return ""
    stripped = text.lstrip()
    if not stripped:
        return text
    if stripped[0] in CSV_FORMULA_PREFIXES:
        # Allow pure negative numeric values like "-5" or "-12.5"
        if stripped[0] == "-":
            try:
                float(stripped)
                return text
            except ValueError:
                pass
        return f"'{text}"
    return text


def escape_telegram_html(value: Any) -> str:
    """Strictly escape untrusted strings for Telegram HTML parse_mode."""
    return html.escape(str(value or ""), quote=True)


def sanitize_href(url: str | None) -> str:
    """Ensure anchor URLs only use http/https and are HTML-attribute escaped."""
    if not url:
        return ""
    trimmed = url.strip()
    parsed = urllib.parse.urlparse(trimmed)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return ""
    return html.escape(trimmed, quote=True)


class AuthManager:
    """Bearer token + signed HMAC session cookie verification."""

    COOKIE_NAME = "cybersec_session"

    def __init__(self, api_token: str):
        self.api_token = api_token
        self._signing_key = hashlib.sha256(f"session:{api_token}".encode("utf-8")).digest()

    def verify_bearer(self, auth_header: str | None) -> bool:
        if not auth_header:
            return False
        parts = auth_header.strip().split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return False
        return hmac.compare_digest(parts[1].strip(), self.api_token)

    def create_session_cookie(self, ttl_seconds: int = 86400) -> tuple[str, str]:
        """Return (cookie_value, csrf_token) bound together via HMAC."""
        exp = int(time.time()) + ttl_seconds
        csrf = hashlib.sha256(f"{exp}:{self.api_token}".encode("utf-8")).hexdigest()[:24]
        payload = f"{exp}.{csrf}"
        sig = hmac.new(self._signing_key, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{payload}.{sig}", csrf

    def verify_session(self, cookie_val: str | None, csrf_header: str | None, require_csrf: bool = True) -> bool:
        if not cookie_val:
            return False
        parts = cookie_val.split(".")
        if len(parts) != 3:
            return False
        exp_str, csrf, sig = parts
        try:
            if int(exp_str) < int(time.time()):
                return False
        except ValueError:
            return False
        expected_sig = hmac.new(
            self._signing_key,
            f"{exp_str}.{csrf}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return False
        if require_csrf:
            if not csrf_header or not hmac.compare_digest(csrf_header.strip(), csrf):
                return False
        return True

    def is_authorized(self, request: Any, require_csrf_for_cookie: bool = True) -> bool:
        if self.verify_bearer(request.headers.get("Authorization")):
            return True
        query_token = request.query.get("token", "")
        if query_token and request.path == "/ws":
            if hmac.compare_digest(query_token, self.api_token):
                return True
        cookie_val = request.cookies.get(self.COOKIE_NAME)
        csrf_header = request.headers.get("X-CSRF-Token")
        return self.verify_session(cookie_val, csrf_header, require_csrf=require_csrf_for_cookie)


class SlidingWindowRateLimiter:
    """In-memory per-IP sliding window rate limiter."""

    def __init__(self, max_requests: int = 120, window_seconds: int = 60):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._buckets: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str) -> tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - self.window_seconds
        q = self._buckets[key]
        while q and q[0] <= cutoff:
            q.popleft()
        if len(q) >= self.max_requests:
            retry_after = max(1, int(self.window_seconds - (now - q[0])))
            return False, retry_after
        q.append(now)
        return True, 0
