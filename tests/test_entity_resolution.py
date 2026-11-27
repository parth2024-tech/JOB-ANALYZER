"""Tests for canonical entity resolution, compensation/YOE parsing, and lifecycle state machine."""
from __future__ import annotations

from datetime import datetime, timezone

from app.domain.entity_resolution import canonicalize_url, resolve_canonical_identity
from app.domain.models import JobEntry
from app.domain.normalization import extract_compensation, extract_experience, is_fresher_or_intern
from app.scraper.base import CrawlOutcome


def test_url_canonicalization_strips_tracking_params():
    u1 = "https://boards.greenhouse.io/cloudflare/jobs/12345?utm_source=linkedin&gh_src=abc123&trk=xyz#apply"
    u2 = "https://boards.greenhouse.io/cloudflare/jobs/12345/"
    assert canonicalize_url(u1) == canonicalize_url(u2)
    id1 = resolve_canonical_identity("Cloudflare, Inc.", "Security Intern (Remote)", "Bangalore, India", True, u1)
    id2 = resolve_canonical_identity("Cloudflare", "Security Intern", "Bengaluru, Karnataka", True, u2)
    assert id1.canonical_hash == id2.canonical_hash
    assert id1.canonical_key == id2.canonical_key  # gitleaks:allow
    assert id1.external_key == "greenhouse:cloudflare:12345"


def test_cross_source_dedup_and_ats_upgrade(temp_db):
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # First ingested via LinkedIn Guest (lower rank priority = 40)
    j_linkedin = JobEntry(
        id="li_1",
        source="LinkedIn Guest",
        source_url="https://linkedin.com/jobs",
        title="Cybersecurity Intern (Remote)",
        company="CrowdStrike, Inc.",
        location="Bangalore, India",
        remote=True,
        job_type="internship",
        domain_tags=[],
        description="VAPT and SOC intern",
        apply_url="https://in.linkedin.com/jobs/view/99887766?trk=public_jobs",
        posted_date=now,
    )
    assert temp_db.insert_job(j_linkedin, ["intern", "vapt"]) is True

    # Second ingested via Greenhouse ATS (higher rank priority = 100) for same role
    j_greenhouse = JobEntry(
        id="gh_1",
        source="CrowdStrike Greenhouse",
        source_url="https://boards-api.greenhouse.io/v1/boards/crowdstrike/jobs",
        title="Cybersecurity Intern",
        company="CrowdStrike",
        location="Bengaluru, Karnataka, India",
        remote=True,
        job_type="internship",
        domain_tags=[],
        description="VAPT and SOC intern",
        apply_url="https://boards.greenhouse.io/crowdstrike/jobs/5544332?utm_source=gh",
        posted_date=now,
    )
    # Must resolve to existing canonical job instead of inserting duplicate
    assert temp_db.insert_job(j_greenhouse, ["intern", "vapt"]) is False
    assert temp_db.get_stats()["total"] == 1

    # Primary apply_url upgraded to Greenhouse direct URL, and provenance holds both sources
    stored = temp_db.get_job_by_id("li_1")
    assert stored is not None
    assert "greenhouse.io/crowdstrike/jobs/5544332" in stored["apply_url"]
    assert len(stored["provenance"]) == 2


def test_context_windowed_experience_and_company_tenure():
    # Must ignore "20+ years protecting enterprises" company marketing blurb
    desc = (
        "About Us: Over 20 years protecting enterprise infrastructure across 50 countries.\n"
        "Requirements: 0-1 years experience in Linux and Python. Freshers welcome."
    )
    exp = extract_experience("Junior Security Analyst", desc, "full-time")
    assert exp.min_exp_years == 0.0
    assert is_fresher_or_intern("Junior Security Analyst", desc, "full-time") is True

    # Preferred 3+ years overridden by explicit freshers welcome
    desc_pref = "Qualifications: 3+ years preferred in cloud security, freshers welcome to apply."
    assert is_fresher_or_intern("Cloud Security Associate", desc_pref, "full-time") is True


def test_immutable_compensation_and_unified_monthly_sort():
    c1 = extract_compensation("Stipend: ₹20,000 - ₹30,000 /month", job_type="internship")
    assert c1.comp_raw_min == 20000.0
    assert c1.comp_raw_max == 30000.0
    assert c1.comp_currency == "INR"
    assert c1.comp_period == "monthly"
    assert c1.normalized_monthly_inr == 30000.0

    c2 = extract_compensation("$100,000 - $120,000 per year")
    assert c2.comp_currency == "USD"
    assert c2.comp_period == "annual"
    assert c2.fx_rate_used == 84.0
    assert c2.normalized_monthly_inr > c1.normalized_monthly_inr


def test_lifecycle_miss_transitions_and_application_preservation(temp_db):
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    j = JobEntry(
        id="gh_life_1",
        source="Snyk",
        source_url="https://boards.greenhouse.io/snyk",
        title="AppSec Intern",
        company="Snyk",
        location="Remote",
        remote=True,
        job_type="internship",
        domain_tags=[],
        description="Application security intern",
        apply_url="https://boards.greenhouse.io/snyk/jobs/11111",
        posted_date=now,
    )
    assert temp_db.insert_job(j, ["appsec"]) is True
    assert temp_db.mark_applied("gh_life_1", status="interviewing") is True

    # Degraded/blocked or 304 must NEVER advance misses
    assert temp_db.mark_source_misses("Snyk", set(), expire_after=2, outcome=CrawlOutcome.DEGRADED_OR_BLOCKED) == {"stale": 0, "expired": 0}
    assert temp_db.mark_source_misses("Snyk", set(), expire_after=2, outcome=CrawlOutcome.UNCHANGED_304) == {"stale": 0, "expired": 0}

    # Valid empty authoritative crawl (COMPLETE_VALID with set()) expires ghost jobs (fixes Immortal-Job Paradox)
    res1 = temp_db.mark_source_misses("Snyk", set(), expire_after=2, outcome=CrawlOutcome.COMPLETE_VALID)
    assert res1["stale"] == 1
    # 2nd miss -> expired
    res2 = temp_db.mark_source_misses("Snyk", {"gh_other"}, expire_after=2, outcome=CrawlOutcome.COMPLETE_VALID)
    assert res2["expired"] == 1

    # Purge must preserve job referenced in applications (never orphan Kanban tracking)
    temp_db.purge_expired_and_experienced_jobs(max_days=0)
    apps = temp_db.get_applications()
    assert len(apps) == 1
    assert apps[0]["id"] == "gh_life_1"
    assert apps[0]["app_status"] == "interviewing"
