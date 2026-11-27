"""Security regression tests: Auth/CSRF, SSRF blocking, CSV injection, CORS, Telegram escaping."""
from __future__ import annotations

import pytest
from aiohttp.test_utils import TestClient, TestServer

from app.core.security import (
    SSRFError,
    escape_telegram_html,
    sanitize_csv_cell,
    sanitize_href,
    validate_external_url,
)
from notifier import TelegramConfig, TelegramNotifier
from web_server import CyberSecWebServer


@pytest.mark.asyncio
async def test_unauthenticated_control_plane_rejected(temp_db):
    token = "strong-test-token"
    server = CyberSecWebServer(
        db_path=str(temp_db.db_path),
        config_path="/home/thor/Desktop/linkedin/config.yaml",
        auth_token=token,
    )
    client = TestClient(TestServer(server.app))
    await client.start_server()
    try:
        for method, path in [
            ("POST", "/api/scrape"),
            ("POST", "/api/links/verify-all"),
            ("POST", "/api/links/validate"),
            ("POST", "/api/subscriptions"),
            ("DELETE", "/api/subscriptions/1"),
            ("PATCH", "/api/subscriptions/1/toggle"),
            ("POST", "/api/applications/job1/apply"),
            ("DELETE", "/api/applications/job1"),
            ("GET", "/api/export/csv"),
            ("GET", "/api/applications"),
        ]:
            resp = await client.request(method, path)
            assert resp.status == 401, f"Expected 401 for unauthenticated {method} {path}, got {resp.status}"

        # Unauthenticated WebSocket rejected
        resp_ws = await client.get("/ws")
        assert resp_ws.status == 401

        # Cookie login + CSRF check
        login_resp = await client.post("/api/auth/login", json={"token": token})
        assert login_resp.status == 200
        login_data = await login_resp.json()
        csrf = login_data["csrf_token"]

        # Mutating call with cookie but missing CSRF must fail
        no_csrf = await client.post("/api/subscriptions", json={"company": "Snyk", "role": "Intern"})
        assert no_csrf.status == 401

        # Mutating call with cookie + valid X-CSRF-Token succeeds
        with_csrf = await client.post(
            "/api/subscriptions",
            json={"company": "Snyk", "role": "Intern"},
            headers={"X-CSRF-Token": csrf},
        )
        assert with_csrf.status == 201
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_ssrf_guardrails_block_internal_targets_and_redirects(temp_db):
    for bad_url in [
        "http://127.0.0.1:8080/api/stats",
        "http://localhost:8080/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/admin",
        "http://192.168.1.1/",
        "http://[::1]:8080/",
        "file:///etc/passwd",
        "ftp://example.com/file",
        "http://user:pass@example.com/",
    ]:
        with pytest.raises(SSRFError):
            await validate_external_url(bad_url)

    # Test API endpoint SSRF rejection
    token = "ssrf-test-token"
    server = CyberSecWebServer(
        db_path=str(temp_db.db_path),
        config_path="/home/thor/Desktop/linkedin/config.yaml",
        auth_token=token,
    )
    client = TestClient(TestServer(server.app))
    await client.start_server()
    try:
        resp = await client.post(
            "/api/links/validate",
            json={"url": "http://169.254.169.254/latest/meta-data/", "title": "Intern", "company": "Evil"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status == 400
        data = await resp.json()
        assert data.get("ssrf_blocked") is True
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_cors_blocks_untrusted_origin(temp_db):
    server = CyberSecWebServer(
        db_path=str(temp_db.db_path),
        config_path="/home/thor/Desktop/linkedin/config.yaml",
        auth_token="cors-token",
    )
    client = TestClient(TestServer(server.app))
    await client.start_server()
    try:
        resp = await client.get("/api/stats", headers={"Origin": "https://attacker.evil"})
        assert resp.status == 200
        assert "Access-Control-Allow-Origin" not in resp.headers
    finally:
        await client.close()


def test_csv_formula_injection_neutralization():
    assert sanitize_csv_cell("=CMD|' /C calc'!A0") == "'=CMD|' /C calc'!A0"
    assert sanitize_csv_cell("+1+1") == "'+1+1"
    assert sanitize_csv_cell("-2+3+cmd|'/C calc'!A0") == "'-2+3+cmd|'/C calc'!A0"
    assert sanitize_csv_cell("@SUM(1+1)*cmd|' /C calc'!A0") == "'@SUM(1+1)*cmd|' /C calc'!A0"
    assert sanitize_csv_cell("  =HYPERLINK(\"http://evil\")").startswith("'")
    # Normal text and negative float preserved safely
    assert sanitize_csv_cell("Security Intern") == "Security Intern"
    assert sanitize_csv_cell("-12.5") == "-12.5"


def test_telegram_html_escaping():
    assert "&lt;script&gt;" in escape_telegram_html("<script>alert(1)</script>")
    assert sanitize_href("javascript:alert(1)") == ""
    assert sanitize_href("https://jobs.lever.co/Sprinto/123?a=1&b=2") == "https://jobs.lever.co/Sprinto/123?a=1&amp;b=2"

    notifier = TelegramNotifier(TelegramConfig(bot_token="t", chat_id="c"))
    msg = notifier.format_india_alert([
        {
            "title": "Security Intern <script>alert(1)</script>",
            "company": "Evil & Co",
            "location": "Bengaluru",
            "job_type": "internship",
            "apply_url": "javascript:alert(1)",
            "application_routes": {"direct_url": "javascript:alert(1)"},
        }
    ])
    assert "<script>" not in msg
    assert "javascript:" not in msg
    assert "Evil &amp; Co" in msg
