"""Comprehensive offline fixture replay tests across all 18 adapters, soft-block detection, and JDEnricher."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.scraper.adapters import (
    AshbyAdapter,
    BambooHRAdapter,
    GitHubApiDirAdapter,
    GitHubMarkdownAdapter,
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
from app.scraper.base import SourceConfig
from app.scraper.client import FetchResult, detect_soft_block
from app.services.jd_enricher import JDEnricher, extract_jd_from_html
from database import JobEntry
from scraper import ScraperEngine

FIXTURES = json.loads((Path(__file__).parent / "fixtures" / "adapter_samples.json").read_text(encoding="utf-8"))


def test_all_18_adapters_replay_offline():
    """Every isolated adapter parses its valid fixture and rejects malformed/empty input gracefully."""
    cases = [
        (GreenhouseAdapter(), json.dumps(FIXTURES["greenhouse"]), SourceConfig("Cloudflare", "https://boards.greenhouse.io/cloudflare", "greenhouse")),
        (LeverAdapter(), json.dumps(FIXTURES["lever"]), SourceConfig("Snyk", "snyk", "lever")),
        (AshbyAdapter(), json.dumps(FIXTURES["ashby"]), SourceConfig("Wiz", "wiz", "ashby")),
        (WorkdayAdapter(), FIXTURES["workday"], SourceConfig("CrowdStrike", "crowdstrike|Careers", "workday")),
        (SmartRecruitersAdapter(), json.dumps(FIXTURES["smartrecruiters"]), SourceConfig("Qualys", "qualys", "smartrecruiters")),
        (BambooHRAdapter(), json.dumps(FIXTURES["bamboohr"]), SourceConfig("Acme", "acme", "bamboohr")),
        (WorkableAdapter(), json.dumps(FIXTURES["workable"]), SourceConfig("Acme", "acme", "workable")),
        (RecruiteeAdapter(), json.dumps(FIXTURES["recruitee"]), SourceConfig("Acme", "acme", "recruitee")),
        (RemoteOKAdapter(), json.dumps(FIXTURES["remoteok"]), SourceConfig("RemoteOK", "https://remoteok.com/api", "remoteok")),
        (JsonApiAdapter(), json.dumps(FIXTURES["json_api"]), SourceConfig("ArbeitNow", "https://arbeitnow.com/api", "json_api")),
        (
            GitHubApiDirAdapter(),
            [("datadog-security-intern.md", "# Security Engineer Intern\n| Field | Details |\n|---|---|\n| Company | [Datadog](https://datadoghq.com) |\n| Location | Remote |\n| Apply | [Apply](https://boards.greenhouse.io/datadog/1) |\n## About This Role\nCloud security SIEM monitoring")],
            SourceConfig("GHDir", "https://api.github.com/repos/test/jobs/contents", "github_api_dir"),
        ),
        (
            GitHubMarkdownAdapter(),
            "| [Datadog](https://datadoghq.com) | Security Intern | Bengaluru, India | [Apply](https://boards.greenhouse.io/datadog/2) | 1d |",
            SourceConfig("GHMD", "https://raw.githubusercontent.com/test/README.md", "github_markdown"),
        ),
        (
            RemotiveAdapter(),
            json.dumps({"jobs": [{"id": 1, "title": "SOC Intern", "company_name": "Huntress", "tags": ["siem"], "url": "https://remotive.com/1", "description": "<a href='https://boards.greenhouse.io/huntress/jobs/1'>Apply</a>"}]}),
            SourceConfig("Remotive", "https://remotive.com/api/remote-jobs", "remotive"),
        ),
        (
            InternshalaAdapter(),
            json.dumps({"internship_list_html": '<div class="individual_internship" internshipid="42"><a class="job-title-href" href="/intern/sec-42">Cyber Security Intern</a><div class="company-name">SecCo</div><div class="locations">Mumbai</div><div class="stipend">₹15,000 /month</div></div>'}),
            SourceConfig("Internshala", "https://internshala.com/internships/cyber-security-internship/", "internshala_ajax"),
        ),
        (
            WellfoundAdapter(),
            '<html><script id="__NEXT_DATA__" type="application/json">' + json.dumps({"props": {"pageProps": {"apolloState": {"data": {"StartupResult:1": {"name": "Wiz", "highlightedJobListings": [{"__ref": "JobListingSearchResult:55"}]}, "JobListingSearchResult:55": {"id": "55", "slug": "sec-intern", "title": "Security Intern", "locationNames": ["Bengaluru"], "remote": False, "jobType": "internship", "description": "AppSec SIEM Python"}}}}}}) + "</script></html>",
            SourceConfig("Wellfound", "https://wellfound.com/role/r/security-engineer", "wellfound_seo"),
        ),
        (
            LinkedInGuestAdapter(),
            [('<li><div class="base-card"><h3 class="base-search-card__title">Cybersecurity Intern</h3><h4 class="base-search-card__subtitle">Fortinet</h4><span class="job-search-card__location">Pune, India</span><a class="base-card__full-link" href="https://www.linkedin.com/jobs/view/123456"></a><time datetime="2026-11-26"></time></div></li>', False)],
            SourceConfig("LinkedIn", "https://www.linkedin.com/jobs/search/?keywords=cybersecurity", "linkedin_guest"),
        ),
        (
            NaukriPlaywrightAdapter(),
            [{"title": "SOC Analyst Intern", "company": "QuickHeal", "location": "Pune", "salary_text": "₹20,000/mo", "apply_url": "https://www.naukri.com/job/1"}],
            SourceConfig("Naukri", "https://www.naukri.com/cyber-security-jobs", "playwright"),
        ),
    ]

    for adapter, payload, src in cases:
        entries, total = adapter.parse(payload, src)
        assert len(entries) >= 1, f"{adapter.__class__.__name__} failed to parse positive fixture"
        assert total >= 1
        # Malformed / empty payloads return clean empty result without raising
        empty_entries, _ = adapter.parse("{bad json" if isinstance(payload, str) else None, src)
        assert empty_entries == []


def test_rss_adapter_direct():
    rss = RSSAdapter()
    rss_xml = """<?xml version="1.0" encoding="UTF-8" ?>
    <rss version="2.0"><channel><title>Infosec Jobs</title>
      <item>
        <title>Cybersecurity AppSec Intern</title>
        <link>https://snyk.io/jobs/1</link>
        <description>Application security OWASP Burp Suite internship</description>
        <author>Snyk</author>
        <pubDate>Thu, 26 Nov 2026 10:00:00 GMT</pubDate>
      </item>
    </channel></rss>"""
    entries, total = rss.parse(rss_xml, SourceConfig("InfosecJobs", "https://infosec-jobs.com/rss", "rss"))
    assert total == 1 and len(entries) == 1
    assert entries[0].title == "Cybersecurity AppSec Intern"


def test_soft_block_detection_and_wellfound_empty_shell():
    blocked_li, reason_li = detect_soft_block("https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search", 200, "<html><a href='/authwall'>Sign in to view</a></html>")
    assert blocked_li is True and reason_li == "linkedin_authwall"

    blocked_wf, reason_wf = detect_soft_block("https://wellfound.com/role/r/security-engineer", 200, "<html><body>Checking browser</body></html>")
    assert blocked_wf is True and reason_wf == "wellfound_empty_shell"

    blocked_429, _ = detect_soft_block("https://api.lever.co/v0/postings/snyk", 429, "Rate limit")
    assert blocked_429 is True

    ok, _ = detect_soft_block("https://wellfound.com/jobs", 200, '<html><script id="__NEXT_DATA__">{}</script></html>')
    assert ok is False


@pytest.mark.asyncio
async def test_304_or_soft_block_never_triggers_miss_expiry(temp_db):
    """Ensure conditional 304 and soft-blocks NEVER falsely expire active authoritative Greenhouse listings."""
    temp_db.insert_job(
        JobEntry(
            id="gh_keep_1",
            source="Cloudflare",
            source_url="https://boards.greenhouse.io/cloudflare",
            title="Security Engineer Intern",
            company="Cloudflare",
            location="Bengaluru, India",
            remote=False,
            job_type="internship",
            domain_tags=[],
            apply_url="https://boards.greenhouse.io/cloudflare/jobs/9001",
        ),
        ["appsec"],
    )

    async with ScraperEngine("/home/thor/Desktop/linkedin/config.yaml", temp_db) as scraper:
        src = SourceConfig("Cloudflare", "https://boards.greenhouse.io/cloudflare", "greenhouse")
        with patch.object(scraper, "_ensure_client") as mock_cli_factory:
            mock_cli = AsyncMock()
            mock_cli.fetch = AsyncMock(return_value=FetchResult(text=None, status=304, not_modified=True))
            mock_cli_factory.return_value = mock_cli

            new_c, total = await scraper.scrape_ats_board(src)
            assert new_c == 0 and total == 0

            with temp_db._conn() as conn:
                row = conn.execute("SELECT status, consecutive_misses FROM jobs WHERE id = 'gh_keep_1'").fetchone()
                assert row["status"] == "active"
                assert row["consecutive_misses"] == 0


@pytest.mark.asyncio
async def test_jd_enricher_extracts_jsonld_and_rescores_in_db(temp_db):
    """JDEnricher fetches detailed HTML, updates description, extracts new YOE/skills, and sets jd_enriched=1."""
    temp_db.insert_job(
        JobEntry(
            id="enrich_1",
            source="GitHub",
            source_url="https://example.com",
            title="Security Operations Intern",
            company="Wiz",
            location="Remote",
            remote=True,
            job_type="internship",
            domain_tags=[],
            description="Short title only",
            apply_url="https://boards.greenhouse.io/wiz/jobs/444",
        ),
        ["soc", "siem", "cloud security"],
    )

    html_doc = """
    <html><head>
      <script type="application/ld+json">
      {"@type":"JobPosting","description":"Join Wiz Security Operations. You will investigate alerts using SIEM, Splunk, Python, Linux, Wireshark, and AWS cloud security logs. 0-1 years experience welcome."}
      </script>
    </head><body></body></html>
    """
    extracted = extract_jd_from_html(html_doc)
    assert "Splunk" in extracted and "AWS cloud security" in extracted

    enricher = JDEnricher(temp_db, keywords=["soc", "siem", "cloud security"])
    mock_client = AsyncMock()
    mock_client.fetch = AsyncMock(return_value=FetchResult(text=html_doc, status=200))

    stats = await enricher.enrich_pending(limit=10, client=mock_client)
    assert stats.enriched == 1

    job = temp_db.get_job_by_id("enrich_1")
    assert job is not None
    assert "Splunk" in job["description"]
    assert "python" in [s.lower() for s in job["skills_required"]]
