"""Tests for personal-first CyberSecWebServer REST API, triage, profile rescoring, and optional Basic Auth."""
import asyncio
import base64

import pytest
from aiohttp.test_utils import TestClient, TestServer

from app.domain.models import JobEntry
from web_server import CyberSecWebServer


@pytest.mark.asyncio
async def test_personal_endpoints_profile_and_triage(temp_db):
    """Test zero-login personal endpoints, profile rescoring, triage, CSV export, and subscriptions."""
    entry = JobEntry(
        id="ws_job_1",
        source="Greenhouse",
        source_url="https://boards.greenhouse.io/cloudflare",
        title="Security Engineer Intern",
        company="Cloudflare",
        location="Bengaluru, India",
        remote=False,
        job_type="internship",
        domain_tags=["appsec"],
        description="Looking for Python, SIEM, OWASP skills. 0-1 years experience.",
        apply_url="https://boards.greenhouse.io/cloudflare/jobs/101",
    )
    temp_db.insert_job(entry, ["appsec", "siem"])

    server = CyberSecWebServer(
        db_path=str(temp_db.db_path),
        config_path="/home/thor/Desktop/linkedin/config.yaml",
    )
    client = TestClient(TestServer(server.app))
    await client.start_server()
    try:
        # 1. Profile read & update (triggers materialized rescore)
        resp = await client.get("/api/profile")
        assert resp.status == 200
        prof = await resp.json()
        assert isinstance(prof["skills"], list)

        resp = await client.put("/api/profile", json={"skills": ["python", "siem", "owasp"], "prefer_internship": True})
        assert resp.status == 200
        upd = await resp.json()
        assert upd["rescore"] == "queued"
        await asyncio.sleep(0.15)

        # 2. Match score cursor pagination
        resp = await client.get("/api/jobs?sort=match_score&freshness=24h")
        assert resp.status == 200
        jobs_res = await resp.json()
        assert jobs_res["total"] == 1
        assert jobs_res["items"][0]["match_score"] > 0

        # 3. Triage Dismiss + Restore
        resp = await client.post("/api/jobs/ws_job_1/triage", json={"action": "dismiss"})
        assert resp.status == 200
        assert (await (await client.get("/api/jobs?triage_view=inbox")).json())["total"] == 0
        assert (await (await client.get("/api/jobs?triage_view=dismissed")).json())["total"] == 1

        resp = await client.post("/api/jobs/ws_job_1/triage", json={"action": "restore"})
        assert resp.status == 200
        assert (await (await client.get("/api/jobs?triage_view=inbox")).json())["total"] == 1

        # 4. Subscriptions CRUD
        resp = await client.post("/api/subscriptions", json={"company": "Cloudflare", "role": "Intern"})
        assert resp.status == 201
        sub_id = (await resp.json())["subscription"]["id"]
        assert (await (await client.patch(f"/api/subscriptions/{sub_id}/toggle")).json())["status"] == "toggled"
        assert (await (await client.delete(f"/api/subscriptions/{sub_id}")).json())["status"] == "deleted"

        # 5. Trends & External search
        trends = await (await client.get("/api/trends/summary?days=30")).json()
        assert "top_companies" in trends
        ext = await (await client.get("/api/search/external?company=Cloudflare&role=Intern")).json()
        assert "google_jobs_url" in ext

        # 6. CSV export (zero-login locally, sanitized headers present)
        csv_resp = await client.get("/api/export/csv")
        assert csv_resp.status == 200
        csv_text = await csv_resp.text()
        assert "Match Score" in csv_text
        assert "Min Exp Years" in csv_text
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_optional_basic_auth_when_configured(temp_db, monkeypatch):
    """When BASIC_AUTH_USER & BASIC_AUTH_PASS are set, endpoints require HTTP Basic Auth."""
    monkeypatch.setenv("BASIC_AUTH_USER", "admin")
    monkeypatch.setenv("BASIC_AUTH_PASS", "secretpass")

    server = CyberSecWebServer(
        db_path=str(temp_db.db_path),
        config_path="/home/thor/Desktop/linkedin/config.yaml",
    )
    client = TestClient(TestServer(server.app))
    await client.start_server()
    try:
        r_unauth = await client.get("/api/status")
        assert r_unauth.status == 401

        creds = base64.b64encode(b"admin:secretpass").decode("ascii")
        r_auth = await client.get("/api/status", headers={"Authorization": f"Basic {creds}"})
        assert r_auth.status == 200
    finally:
        await client.close()
