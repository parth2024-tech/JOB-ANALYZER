"""Headless Chromium browser end-to-end smoke suite verifying SPA delegation, pagination, Kanban & WS."""
from __future__ import annotations

import pytest
from aiohttp import web
from playwright.async_api import async_playwright

from database import JobEntry
from web_server import CyberSecWebServer


@pytest.mark.asyncio
async def test_spa_end_to_end_in_real_chromium(temp_db):
    """Boot live CyberSecWebServer + Playwright Chromium and assert zero console errors & full UX flows."""
    for i in range(30):
        temp_db.insert_job(
            JobEntry(
                id=f"ui_job_{i}",
                source="Greenhouse",
                source_url="https://boards.greenhouse.io/cloudflare",
                title=f"Security Engineer Intern #{i}",
                company="Cloudflare" if i % 2 == 0 else "CrowdStrike",
                location="Bengaluru, India" if i % 2 == 0 else "Remote",
                remote=(i % 2 != 0),
                job_type="internship",
                domain_tags=["appsec", "soc"],
                description="Python SIEM Wireshark OWASP Burp Suite Linux 0-1 years experience.",
                apply_url=f"https://boards.greenhouse.io/cloudflare/jobs/{1000 + i}",
            ),
            ["appsec", "soc", "siem"],
        )

    server = CyberSecWebServer(
        db_path=str(temp_db.db_path),
        config_path="/home/thor/Desktop/linkedin/config.yaml",
        host="127.0.0.1",
        port=0,
    )
    runner = web.AppRunner(server.app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    actual_port = site._server.sockets[0].getsockname()[1]
    base_url = f"http://127.0.0.1:{actual_port}"

    console_errors: list[str] = []
    page_errors: list[str] = []

    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
            )
            context = await browser.new_context(viewport={"width": 1366, "height": 900})
            page = await context.new_page()

            # Stub external font/CDN requests so offline headless run has clean 200 responses
            await page.route("https://fonts.googleapis.com/**", lambda r: r.fulfill(status=200, content_type="text/css", body=""))
            await page.route("https://cdn.jsdelivr.net/**", lambda r: r.fulfill(status=200, content_type="application/javascript", body="window.Chart=function(){return {destroy:function(){}}};"))

            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            await page.goto(base_url, wait_until="domcontentloaded")
            await page.wait_for_selector(".job-card", timeout=10000)

            assert await page.locator(".job-card").count() == 24
            assert await page.locator("#kpi-total").inner_text() == "30"

            # Verify sort=match_score + cursor pagination Next -> Page 2 (6 remaining) -> Prev
            await page.select_option("#sort-select", "match_score")
            await page.wait_for_function("document.querySelectorAll('.job-card').length === 24")
            await page.click("#next-btn")
            await page.wait_for_function("document.querySelectorAll('.job-card').length === 6")
            await page.click("#prev-btn")
            await page.wait_for_function("document.querySelectorAll('.job-card').length === 24")

            # Verify delegated Table view switch
            await page.click("#view-table-btn")
            assert await page.locator("#job-table-container").is_visible()
            assert await page.locator("#job-table-body tr").count() == 24

            # Verify delegated Kanban view + stage persistence across reload
            await page.click("#view-kanban-btn")
            assert await page.locator("#job-kanban-container").is_visible()
            first_select = page.locator(".kanban-stage-select").first
            job_id_moved = await first_select.get_attribute("data-job-id")
            await first_select.select_option("interviewing")
            await page.wait_for_timeout(300)

            await page.reload(wait_until="domcontentloaded")
            await page.wait_for_selector("#kanban-board", timeout=10000)
            persisted_select = page.locator(f".kanban-stage-select[data-job-id='{job_id_moved}']")
            assert await persisted_select.input_value() == "interviewing"

            # Switch back to Grid and test Triage Dismiss + Dismissed view tab
            await page.click("#view-grid-btn")
            await page.wait_for_selector(".job-card", timeout=10000)
            dismiss_btn = page.locator("button[data-action='triage-dismiss']").first
            await dismiss_btn.click()
            await page.wait_for_timeout(300)

            # Open Dismissed tab via delegated pill click
            await page.click("#triage-tabs button[data-val='dismissed']")
            await page.wait_for_function("document.querySelectorAll('.job-card').length === 1")

            # Open Profile Matcher modal via delegated click (no inline handlers)
            await page.click("button[data-action='toggle-profile']")
            assert await page.locator("#profile-modal-overlay").is_visible()
            await page.click("#profile-modal-overlay button[data-action='save-skills']")
            await page.wait_for_timeout(200)

            # Verify WebSocket is open (wsReady === true)
            ws_ready = await page.evaluate("() => Boolean(document.querySelector('#ws-banner'))")
            assert ws_ready is True

            await browser.close()
    finally:
        await runner.cleanup()

    assert page_errors == [], f"Uncaught page errors: {page_errors}"
    assert console_errors == [], f"Console errors: {console_errors}"
