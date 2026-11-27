"""Deep multi-step Playwright Chromium E2E suite testing SPA delegation, cursor pagination, triage persistence, Kanban drag-and-drop, profile rescore, and live /ws events."""
from __future__ import annotations

import pytest
from aiohttp import web
from playwright.async_api import async_playwright

from app.domain.models import JobEntry
from web_server import CyberSecWebServer


@pytest.mark.asyncio
async def test_spa_deep_workflows_in_real_chromium(temp_db):
    """Verify full interactive user journeys in headless Chromium with 0 console or JS errors."""
    # Seed 30 active eligible jobs + 1 filtered-out senior role (for Filtered Out tab)
    seed_jobs = [
        JobEntry(
            id=f"ui_job_{i:02d}",
            source="Greenhouse",
            source_url="https://boards.greenhouse.io/cloudflare",
            title=f"Security Engineer Intern #{i:02d}",
            company="Cloudflare" if i % 2 == 0 else "CrowdStrike",
            location="Bengaluru, India" if i % 2 == 0 else "Remote",
            remote=(i % 2 != 0),
            job_type="internship",
            domain_tags=["appsec", "soc"],
            description="Python SIEM Wireshark OWASP Burp Suite Linux 0-1 years experience.",
            apply_url=f"https://boards.greenhouse.io/cloudflare/jobs/{1000 + i}",
        )
        for i in range(30)
    ]
    seed_jobs.append(
        JobEntry(
            id="ui_filtered_senior",
            source="Greenhouse",
            source_url="https://boards.greenhouse.io/wizinc",
            title="Principal Security Architect",
            company="Wiz",
            location="Remote",
            remote=True,
            job_type="full-time",
            domain_tags=["cloud"],
            description="Requires 10+ years cybersecurity architecture experience.",
            apply_url="https://boards.greenhouse.io/wizinc/jobs/8888",
        )
    )
    temp_db.insert_jobs_batch(seed_jobs, ["appsec", "soc", "siem", "cloud"], cold_start=True)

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
            browser = await pw.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
            context = await browser.new_context(viewport={"width": 1366, "height": 900})
            page = await context.new_page()

            await page.route("https://fonts.googleapis.com/**", lambda r: r.fulfill(status=200, content_type="text/css", body=""))
            await page.route("https://cdn.jsdelivr.net/**", lambda r: r.fulfill(status=200, content_type="application/javascript", body="window.Chart=function(){return {destroy:function(){}}};"))

            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            await page.goto(base_url, wait_until="domcontentloaded")
            await page.wait_for_selector(".job-card", timeout=10000)

            # 1. KPI total = 31 indexed, while Inbox results = 30 eligible
            assert await page.locator(".job-card").count() == 24
            assert await page.locator("#kpi-total").inner_text() == "31"
            assert "of 30 results" in await page.locator("#results-count").inner_text()

            # 2. Sort by match_score + multi-page SQL cursor pagination (disjoint 24 + 6 = 30)
            await page.select_option("#sort-select", "match_score")
            await page.wait_for_function("document.querySelectorAll('.job-card').length === 24")
            p1_ids = set(await page.evaluate("() => [...document.querySelectorAll('.job-card')].map(el => el.dataset.jobId)"))
            await page.click("#next-btn")
            await page.wait_for_function("document.querySelectorAll('.job-card').length === 6")
            p2_ids = set(await page.evaluate("() => [...document.querySelectorAll('.job-card')].map(el => el.dataset.jobId)"))
            assert len(p1_ids) == 24 and len(p2_ids) == 6 and p1_ids.isdisjoint(p2_ids)
            await page.click("#prev-btn")
            await page.wait_for_function("document.querySelectorAll('.job-card').length === 24")

            # 3. Switch to Filtered Out tab -> confirm senior role appears, then return to Inbox
            await page.click("#triage-tabs button[data-val='filtered_out']")
            await page.wait_for_function("document.querySelectorAll('.job-card').length === 1")
            assert await page.locator(".job-card").first.get_attribute("data-job-id") == "ui_filtered_senior"
            await page.click("#triage-tabs button[data-val='inbox']")
            await page.wait_for_function("document.querySelectorAll('.job-card').length === 24")

            # 4. Dismiss + Snooze + Mute Company + Reload persistence
            await page.locator("button[data-action='triage-dismiss']").first.click()
            await page.wait_for_timeout(200)
            await page.locator("button[data-action='triage-snooze']").first.click()
            await page.wait_for_timeout(200)

            await page.reload(wait_until="domcontentloaded")
            await page.wait_for_selector(".job-card", timeout=10000)
            await page.click("#triage-tabs button[data-val='dismissed']")
            await page.wait_for_function("document.querySelectorAll('.job-card').length === 1")
            await page.click("#triage-tabs button[data-val='snoozed']")
            await page.wait_for_function("document.querySelectorAll('.job-card').length === 1")
            await page.click("#triage-tabs button[data-val='inbox']")
            await page.wait_for_function("document.querySelectorAll('.job-card').length === 24")

            # 5. Profile update triggers background rescore + WS rescore_complete event
            await page.click("button[data-action='toggle-profile']")
            assert await page.locator("#profile-modal-overlay").is_visible()
            await page.fill("#user-skills-input", "python, siem, owasp, wireshark")
            await page.click("#profile-modal-overlay button[data-action='save-skills']")
            await page.wait_for_function(
                "() => document.getElementById('toast')?.textContent?.includes('Profile rescored')",
                timeout=5000,
            )
            await page.wait_for_timeout(250)

            # 6. Kanban view + true HTML5 drag-and-drop across columns + reload persistence
            await page.click("#view-kanban-btn")
            await page.wait_for_selector("#kb-col-saved .kanban-card", timeout=10000)
            await page.locator("#kanban-board").scroll_into_view_if_needed()
            await page.wait_for_timeout(200)
            first_card = page.locator("#kb-col-saved .kanban-card").first
            moved_id = await first_card.get_attribute("data-job-id")
            await page.locator(f"#kcard-{moved_id}").drag_to(
                page.locator("#kb-col-interviewing"),
                target_position={"x": 100, "y": 60},
            )
            await page.wait_for_selector(f"#kb-col-interviewing #kcard-{moved_id}", timeout=4000)
            await page.wait_for_timeout(300)

            await page.reload(wait_until="domcontentloaded")
            await page.wait_for_selector(f"#kb-col-interviewing #kcard-{moved_id}", timeout=10000)

            # 7. Live backend EventBus event propagates over /ws and shows banner
            await server.event_bus.publish("scrape_complete", {"new_jobs": 4})
            await page.wait_for_selector("#ws-banner:not(.hidden)", timeout=5000)
            banner_txt = await page.locator("#ws-banner-text").inner_text()
            assert "4 new cybersecurity jobs" in banner_txt

            await browser.close()
    finally:
        await runner.cleanup()

    assert page_errors == [], f"Uncaught page errors: {page_errors}"
    assert console_errors == [], f"Console errors: {console_errors}"
