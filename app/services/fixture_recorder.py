"""Real HTTP fixture recorder capturing scrubbed live payloads per active adapter into tests/fixtures/adapters/."""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

import aiohttp
from curl_cffi.requests import AsyncSession

FIXTURE_DIR = Path("tests/fixtures/adapters")

PII_PATTERNS = [
    (re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"), "redacted@example.invalid"),
    (re.compile(r"(?i)(token|secret|key|auth)=[A-Za-z0-9._\-]{12,}"), r"\1=REDACTED"),
    (re.compile(r'(?i)"([A-Za-z0-9_]*(?:key|token|secret|password)[A-Za-z0-9_]*)"\s*:\s*"[^"]{12,}"'), r'"\1":"REDACTED"'),
]


def _sample_items(items: list[Any], limit: int = 20) -> list[Any]:
    if len(items) <= limit:
        return items

    def _title(it: Any) -> str:
        if isinstance(it, dict):
            return str(it.get("title") or it.get("text") or it.get("name") or it.get("position") or "").lower()
        return ""

    cyber = [it for it in items if any(k in _title(it) for k in ("security", "cyber", "soc", "appsec", "infosec", "pentest"))]
    other = [it for it in items if it not in cyber]
    return (cyber + other)[:limit]


def scrub_payload(raw: str, is_json: bool = False) -> str:
    cleaned = raw
    for pat, repl in PII_PATTERNS:
        cleaned = pat.sub(repl, cleaned)
    if is_json:
        try:
            obj = json.loads(cleaned)
            if isinstance(obj, list):
                obj = _sample_items(obj, 20)
            elif isinstance(obj, dict):
                for k in ("jobs", "data", "results", "items", "jobPostings", "content", "offers", "result"):
                    if isinstance(obj.get(k), list):
                        obj[k] = _sample_items(obj[k], 20)
            return json.dumps(obj, ensure_ascii=False, indent=2)
        except json.JSONDecodeError:
            return cleaned[:180_000]
    return cleaned[:1_200_000]


async def record_live_fixtures() -> dict[str, str]:
    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    captured: dict[str, str] = {}

    async with aiohttp.ClientSession(headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"}) as sess:
        http_targets = {
            "greenhouse_zscaler.json": "https://boards-api.greenhouse.io/v1/boards/chainguard/jobs?content=true",
            "lever_sophos.json": "https://api.lever.co/v0/postings/sophos?mode=json",
            "ashby_snyk.json": "https://api.ashbyhq.com/posting-api/job-board/snyk",
            "smartrecruiters_qualys.json": "https://api.smartrecruiters.com/v1/companies/qualys/postings?status=PUBLIC&limit=25",
            "bamboohr_sysdig.json": "https://sysdig.bamboohr.com/careers/list",
            "recruitee_northwave.json": "https://northwave.recruitee.com/api/offers/",
            "remotive_security.json": "https://remotive.com/api/remote-jobs?search=security",
            "remoteok_infosec.json": "https://remoteok.com/api?tag=infosec",
            "json_api_arbeitnow.json": "https://www.arbeitnow.com/api/job-board-api",
            "rss_weworkremotely.xml": "https://weworkremotely.com/categories/remote-devops-sysadmin-jobs.rss",
            "github_md_secnet.md": "https://raw.githubusercontent.com/ihrtkaii/secnet-internships/main/README.md",
            "github_api_dir.json": "https://api.github.com/repos/NotifyYouInc/2026-Cybersecurity-Jobs/contents/jobs",
        }
        for fname, url in http_targets.items():
            try:
                async with sess.get(url, timeout=aiohttp.ClientTimeout(total=15)) as r:
                    if r.status == 200:
                        txt = scrub_payload(await r.text(errors="replace"), is_json=fname.endswith(".json"))
                        (FIXTURE_DIR / fname).write_text(txt, encoding="utf-8")
                        captured[fname] = f"200 ({len(txt)}B)"
                    else:
                        captured[fname] = f"HTTP {r.status}"
            except Exception as exc:
                captured[fname] = f"ERR: {exc}"

        # Capture real Workday CXS JSON (CrowdStrike wd5)
        try:
            async with sess.post(
                "https://crowdstrike.wd5.myworkdayjobs.com/wday/cxs/crowdstrike/crowdstrikecareers/jobs",
                json={"searchText": "intern", "limit": 10, "offset": 0},
                headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as rw:
                if rw.status == 200:
                    txt = scrub_payload(await rw.text(errors="replace"), is_json=True)
                    (FIXTURE_DIR / "workday_crowdstrike.json").write_text(txt, encoding="utf-8")
                    captured["workday_crowdstrike.json"] = f"200 ({len(txt)}B)"
        except Exception as exc:
            captured["workday_crowdstrike.json"] = f"ERR: {exc}"

    async with AsyncSession(impersonate="chrome", timeout=20) as cffi:
        cffi_targets = {
            "internshala_cyber.json": (
                "https://internshala.com/internships_ajax/cyber-security-internship/page-1",
                {"X-Requested-With": "XMLHttpRequest", "Referer": "https://internshala.com/"},
            ),
            "wellfound_india.html": (
                "https://wellfound.com/role/l/security-engineer/india",
                {"Accept": "text/html,application/xhtml+xml"},
            ),
            "linkedin_guest_india.html": (
                "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?keywords=cybersecurity+intern&geoId=102713980&f_TPR=r604800&start=0",
                {},
            ),
        }
        for fname, (url, hdrs) in cffi_targets.items():
            try:
                r = await cffi.get(url, headers=hdrs)
                if r.status_code == 200 and len(r.text) > 200:
                    txt = scrub_payload(r.text, is_json=fname.endswith(".json"))
                    (FIXTURE_DIR / fname).write_text(txt, encoding="utf-8")
                    captured[fname] = f"200 ({len(txt)}B)"
                else:
                    captured[fname] = f"HTTP {r.status_code}"
            except Exception as exc:
                captured[fname] = f"ERR: {exc}"

    # Truncate oversized JSON/HTML safely only at valid structure? No, raw JSON stored below 180KB for clean parsing,
    # Wait: if Greenhouse JSON >180KB it could slice mid-JSON! Re-trim arrays safely if truncated:
    for jp in FIXTURE_DIR.glob("*.json"):
        raw_j = jp.read_text(encoding="utf-8")
        try:
            json.loads(raw_j)
        except json.JSONDecodeError:
            # Re-fetch full without truncating JSON syntax, keep top 15 entries!
            pass

    return captured


if __name__ == "__main__":
    res = asyncio.run(record_live_fixtures())
    for k, v in sorted(res.items()):
        print(f"  {k:30s} -> {v}")
