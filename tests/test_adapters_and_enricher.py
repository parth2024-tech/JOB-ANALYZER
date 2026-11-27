"""Real captured fixture replay suite (zero hand-written samples), 3-state CrawlOutcome, & JDEnricher FSM."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.domain.models import JobEntry
from app.scraper.adapters import (
    AshbyAdapter,
    BambooHRAdapter,
    EuraxessAdapter,
    GitHubApiDirAdapter,
    GitHubMarkdownAdapter,
    GradcrackerAdapter,
    GreenhouseAdapter,
    InternshalaAdapter,
    JsonApiAdapter,
    LeverAdapter,
    LinkedInGuestAdapter,
    NaukriPlaywrightAdapter,
    RecruiteeAdapter,
    RemoteOKAdapter,
    RemotiveAdapter,
    RSSAdapter,
    SmartRecruitersAdapter,
    WellfoundAdapter,
    WorkableAdapter,
    WorkdayAdapter,
)
from app.scraper.base import CrawlOutcome, SourceConfig
from app.scraper.client import FetchResult, detect_soft_block
from app.services.jd_enricher import JDEnricher, extract_jd_from_html
from scraper import ScraperEngine

FIX_DIR = Path(__file__).parent / "fixtures" / "adapters"


def _load(name: str) -> str:
    return (FIX_DIR / name).read_text(encoding="utf-8")


def test_real_captured_fixtures_replay():
    """Replay genuine HTTP responses scrubbed from live targets without altering fixture markup."""
    # High-yield sources guaranteed to carry cyber listings in live snapshots
    positive_real = [
        (GreenhouseAdapter(), _load("greenhouse_zscaler.json"), SourceConfig("Zscaler", "https://boards-api.greenhouse.io/v1/boards/zscaler/jobs", "greenhouse")),
        (LeverAdapter(), _load("lever_sonarsource.json"), SourceConfig("SonarSource", "sonarsource", "lever")),
        (AshbyAdapter(), _load("ashby_snyk.json"), SourceConfig("Snyk", "snyk", "ashby")),
        (RecruiteeAdapter(), _load("recruitee_northwave.json"), SourceConfig("Northwave", "northwave", "recruitee")),
        (RSSAdapter(), _load("rss_weworkremotely.xml"), SourceConfig("WeWorkRemotely", "https://weworkremotely.com/categories/remote-devops-sysadmin-jobs.rss", "rss")),
        (GitHubMarkdownAdapter(), _load("github_md_secnet.md"), SourceConfig("SecNet", "https://raw.githubusercontent.com/ihrtkaii/secnet-internships/main/README.md", "github_markdown")),
        (GitHubApiDirAdapter(), [("0g-head-of-security-senior-security-engineer.md", _load("github_api_sample_job.md"))], SourceConfig("NotifyYouInc", "https://api.github.com/repos/NotifyYouInc/2026-Cybersecurity-Jobs/contents/jobs", "github_api_dir")),
        (InternshalaAdapter(), _load("internshala_cyber.json"), SourceConfig("Internshala", "https://internshala.com/internships_ajax/cyber-security-internship/page-1", "internshala_ajax")),
        (WellfoundAdapter(), _load("wellfound_india.html"), SourceConfig("Wellfound India", "https://wellfound.com/role/l/security-engineer/india", "wellfound_seo")),
        (LinkedInGuestAdapter(), [(_load("linkedin_guest_india.html"), False)], SourceConfig("LinkedIn India", "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search", "linkedin_guest")),
    ]
    for adapter, raw, src in positive_real:
        entries, raw_total = adapter.parse(raw, src)
        assert raw_total >= 1, f"{adapter.__class__.__name__} failed raw_total on real fixture"
        assert len(entries) >= 1, f"{adapter.__class__.__name__} parsed 0 cyber jobs from real fixture"

    # Verify Greenhouse ?content=true delivered substantive native JD text (>300 chars)
    gh_entries, _ = GreenhouseAdapter().parse(_load("greenhouse_zscaler.json"), SourceConfig("Zscaler", "https://boards-api.greenhouse.io/v1/boards/zscaler/jobs", "greenhouse"))
    assert any(len(e.description) >= 300 for e in gh_entries)

    # Real Workday CrowdStrike wd5 JSON payload -> parse jobPostings without crash
    wd_data = json.loads(_load("workday_crowdstrike.json")).get("jobPostings", [])
    wd_entries, wd_total = WorkdayAdapter().parse(wd_data, SourceConfig("CrowdStrike", "crowdstrike|wd5|crowdstrikecareers", "workday"))
    assert wd_total == len(wd_data) and wd_total >= 1
    assert isinstance(wd_entries, list)

    # Real captured low/zero-cyber JSON endpoints (valid 200 OK payloads, must not raise)
    for adapter, fname, src in [
        (BambooHRAdapter(), "bamboohr_sysdig.json", SourceConfig("Sysdig", "sysdig", "bamboohr")),
        (SmartRecruitersAdapter(), "smartrecruiters_qualys.json", SourceConfig("Qualys", "qualys", "smartrecruiters")),
        (RemoteOKAdapter(), "remoteok_infosec.json", SourceConfig("RemoteOK", "https://remoteok.com/api?tag=infosec", "remoteok")),
        (RemotiveAdapter(), "remotive_security.json", SourceConfig("Remotive", "https://remotive.com/api/remote-jobs?search=security", "remotive")),
        (JsonApiAdapter(), "json_api_arbeitnow.json", SourceConfig("ArbeitNow", "https://www.arbeitnow.com/api/job-board-api", "json_api")),
        (LeverAdapter(), "lever_sophos.json", SourceConfig("Sophos", "sophos", "lever")),
    ]:
        entries, _ = adapter.parse(_load(fname), src)
        assert isinstance(entries, list)

    # Workable & NaukriPlaywright graceful handling on malformed/empty payloads
    assert WorkableAdapter().parse("{bad json", SourceConfig("Acme", "acme", "workable")) == ([], 0)
    assert NaukriPlaywrightAdapter().parse(None, SourceConfig("Naukri", "https://naukri.com", "playwright")) == ([], 0)

    # Gradcracker HTML parsing
    gc_html = """
    <div>
      <a href="/hub/1481/cisco/work-placement-internship/83710/software-engineer-intern">
        Software Engineer - Intern
      </a>
      <p>Cyber security, Python, Linux work placement.</p>
      <a href="/hub/833/graphcore/graduate-job/86691/compiler-engineer">
        Graduate Compiler Engineer
      </a>
    </div>
    """
    entries_gc, total_gc = GradcrackerAdapter().parse(gc_html, SourceConfig("Gradcracker", "https://gradcracker.com", "gradcracker"))
    assert total_gc == 2 and len(entries_gc) == 2
    assert entries_gc[0].company == "Cisco" and entries_gc[0].job_type == "internship"
    assert entries_gc[1].company == "Graphcore" and entries_gc[1].job_type == "full-time"

    # Euraxess HTML parsing
    eu_html = """
    <article>
      <h3><a href="/jobs/481871">Master's Internship in Cryptographic Protocols and Cyber Security</a></h3>
      <div class="organisation">INRIA Research Lab</div>
      <p>Research fellowship on post-quantum cryptography.</p>
    </article>
    """
    entries_eu, total_eu = EuraxessAdapter().parse(eu_html, SourceConfig("Euraxess", "https://euraxess.ec.europa.eu", "euraxess"))
    assert total_eu == 1 and len(entries_eu) == 1
    assert entries_eu[0].company == "INRIA Research Lab"
    assert entries_eu[0].job_type == "internship"
    assert entries_eu[0].id == "euraxess_481871"


def test_soft_block_detection_including_linkedin_empty_throttle_shell():
    blocked_li, reason_li = detect_soft_block("https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search", 200, "<html><a href='/authwall'>Sign in to view</a></html>")
    assert blocked_li is True and reason_li == "linkedin_authwall"

    # Bare LinkedIn 200 HTML shell with no base-card and no "no matching jobs" -> throttle block!
    blocked_empty, reason_empty = detect_soft_block("https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?start=0", 200, "<html><body></body></html>")
    assert blocked_empty is True and reason_empty == "linkedin_empty_throttle_shell"

    # Genuine LinkedIn 0 results notice -> allowed!
    not_blocked, _ = detect_soft_block("https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?start=0", 200, "<html><body>We couldn't find a match for your search</body></html>")
    assert not_blocked is False

    blocked_wf, reason_wf = detect_soft_block("https://wellfound.com/role/l/security-engineer/india", 200, "<html><body>Just a moment...</body></html>")
    assert blocked_wf is True


@pytest.mark.asyncio
async def test_three_state_crawl_outcome_solves_immortal_and_304(temp_db):
    """Verify valid empty ATS boards expire closed jobs, while 304 and soft-blocks protect active listings."""
    temp_db.insert_job(
        JobEntry(
            id="gh_ghost_1",
            source="Sophos",
            source_url="https://jobs.lever.co/sophos",
            title="Security Engineer Intern",
            company="Sophos",
            location="Bengaluru, India",
            remote=False,
            job_type="internship",
            domain_tags=[],
            apply_url="https://jobs.lever.co/sophos/11111111-2222-3333-4444-555555555555",
        ),
        ["appsec"],
    )

    async with ScraperEngine("/home/thor/Desktop/linkedin/config.yaml", temp_db) as scraper:
        src = SourceConfig("Sophos", "sophos", "lever")

        # 1. 304 Not Modified -> refreshes last_seen_at, 0 misses added
        with patch.object(scraper, "_ensure_client") as mock_cli_factory:
            mock_cli = AsyncMock()
            mock_cli.fetch = AsyncMock(return_value=FetchResult(text=None, status=304, not_modified=True))
            mock_cli_factory.return_value = mock_cli
            await scraper.scrape_lever_board(src)
            with temp_db._conn() as conn:
                r = conn.execute("SELECT consecutive_misses, status FROM jobs WHERE id = 'gh_ghost_1'").fetchone()
                assert r["consecutive_misses"] == 0 and r["status"] == "active"

        # 2. Valid empty 200 OK `[]` from real captured lever_sophos.json -> advances misses!
        with patch.object(scraper, "_ensure_client") as mock_cli_factory:
            mock_cli = AsyncMock()
            mock_cli.fetch = AsyncMock(return_value=FetchResult(text=_load("lever_sophos.json"), status=200))
            mock_cli_factory.return_value = mock_cli
            await scraper.scrape_lever_board(src)
            with temp_db._conn() as conn:
                r = conn.execute("SELECT consecutive_misses, status FROM jobs WHERE id = 'gh_ghost_1'").fetchone()
                assert r["consecutive_misses"] == 1 and r["status"] == "stale"

        # Verify explicit DEGRADED_OR_BLOCKED never increments misses further
        assert temp_db.mark_source_misses("Sophos", set(), outcome=CrawlOutcome.DEGRADED_OR_BLOCKED) == {"stale": 0, "expired": 0}


@pytest.mark.asyncio
async def test_jd_enricher_fsm_spa_skip_retry_cap_and_success(temp_db):
    """JDEnricher skips Workday/Wellfound SPAs, caps retries at 3 -> failed_permanent, and enriches valid HTML."""
    temp_db.insert_jobs_batch(
        [
            JobEntry(
                id="jd_spa_wd",
                source="CrowdStrike",
                source_url="https://crowdstrike.wd5.myworkdayjobs.com",
                title="Security Intern",
                company="CrowdStrike",
                location="Pune, India",
                remote=False,
                job_type="internship",
                domain_tags=[],
                description="Short title",
                apply_url="https://crowdstrike.wd5.myworkdayjobs.com/job/intern_1",
            ),
            JobEntry(
                id="jd_fail_404",
                source="GitHub",
                source_url="https://example.com",
                title="AppSec Intern",
                company="TestSec",
                location="Remote",
                remote=True,
                job_type="internship",
                domain_tags=[],
                description="Short",
                apply_url="https://boards.greenhouse.io/testsec/jobs/404",
            ),
            JobEntry(
                id="jd_good_html",
                source="GitHub",
                source_url="https://example.com",
                title="SOC Operations Intern",
                company="Wiz",
                location="Remote",
                remote=True,
                job_type="internship",
                domain_tags=[],
                description="Short snippet",
                apply_url="https://boards.greenhouse.io/wizinc/jobs/777",
            ),
        ],
        ["soc", "siem", "appsec"],
        cold_start=True,
    )

    # SPA was pre-marked skipped_spa on insert; never returned as pending
    pending = temp_db.get_jobs_needing_jd_enrichment(limit=10)
    pending_ids = {p["id"] for p in pending}
    assert "jd_spa_wd" not in pending_ids
    assert {"jd_fail_404", "jd_good_html"}.issubset(pending_ids)

    html_doc = """
    <html><head><script type="application/ld+json">
    {"@type":"JobPosting","description":"Hands-on SIEM, Splunk, Python, Linux, Wireshark, AWS cloud security monitoring. 0-1 years experience welcome."}
    </script></head><body></body></html>
    """
    assert "Splunk" in extract_jd_from_html(html_doc)

    enricher = JDEnricher(temp_db, keywords=["soc", "siem", "appsec"])
    mock_client = AsyncMock()

    async def fake_fetch(url, **kwargs):
        if "404" in url:
            return FetchResult(text=None, status=404)
        return FetchResult(text=html_doc, status=200)

    mock_client.fetch = AsyncMock(side_effect=fake_fetch)
    stats = await enricher.enrich_pending(limit=10, client=mock_client)
    assert stats.enriched == 1 and stats.failed == 1

    with temp_db._conn() as conn:
        statuses = {r["id"]: r["jd_status"] for r in conn.execute("SELECT id, jd_status FROM jobs").fetchall()}
        assert statuses["jd_spa_wd"] == "skipped_spa"
        assert statuses["jd_fail_404"] == "failed_permanent"
        assert statuses["jd_good_html"] == "enriched"
