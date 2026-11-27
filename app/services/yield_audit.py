"""Live per-adapter 18-source yield, eligibility, JD-depth, and HTTP status scorecard."""
from __future__ import annotations

import asyncio
import tempfile
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.db import JobDatabase
from app.domain.eligibility import evaluate_eligibility
from app.domain.normalization import extract_min_exp_years
from app.scraper.base import BaseAdapter, SourceConfig
from app.scraper.client import USER_AGENTS, FetchResult
from scraper import ScraperEngine


@dataclass
class EndpointAudit:
    family: str
    source: str
    url: str
    statuses: list[int] = field(default_factory=list)
    soft_blocked: bool = False
    soft_block_reason: str = ""
    not_modified: bool = False
    timed_out: bool = False
    error: str = ""
    raw_total: int = 0
    parsed_cyber: int = 0
    inserted: int = 0
    eligible_inbox: int = 0
    filtered_out: int = 0
    native_jd: int = 0
    latency_ms: float = 0.0


def _collect_sources(engine: ScraperEngine) -> list[tuple[str, BaseAdapter, SourceConfig]]:
    cfg = engine.config.get("sources", {})
    items: list[tuple[str, BaseAdapter, SourceConfig]] = []
    for s in cfg.get("rss_feeds", []):
        items.append(("rss", engine._rss, SourceConfig(**s)))
    for s in cfg.get("github_repos", []):
        if s.get("type") == "github_api_dir":
            items.append(("github_api_dir", engine._gh_dir, SourceConfig(**s)))
        else:
            items.append(("github_markdown", engine._gh_md, SourceConfig(**s)))
    for s in cfg.get("json_apis", []):
        items.append(("json_api", engine._json, SourceConfig(**s)))
    for s in cfg.get("ats_boards", []):
        items.append(("greenhouse", engine._greenhouse, SourceConfig(**s)))
    for s in cfg.get("lever_boards", []):
        items.append(("lever", engine._lever, SourceConfig(name=s["name"], url=s["slug"], type="lever")))
    for s in cfg.get("ashby_boards", []):
        items.append(("ashby", engine._ashby, SourceConfig(name=s["name"], url=s["slug"], type="ashby")))
    for s in cfg.get("workday_boards", []):
        items.append(("workday", engine._workday, SourceConfig(name=s["name"], url=f"{s['tenant']}|{s['site']}", type="workday")))
    for s in cfg.get("smartrecruiters_boards", []):
        items.append(("smartrecruiters", engine._sr, SourceConfig(name=s["name"], url=s["slug"], type="smartrecruiters")))
    for s in cfg.get("bamboohr_boards", []):
        items.append(("bamboohr", engine._bamboohr, SourceConfig(name=s["name"], url=s["slug"], type="bamboohr")))
    for s in cfg.get("workable_boards", []):
        items.append(("workable", engine._workable, SourceConfig(name=s["name"], url=s["slug"], type="workable")))
    for s in cfg.get("recruitee_boards", []):
        items.append(("recruitee", engine._recruitee, SourceConfig(name=s["name"], url=s["slug"], type="recruitee")))
    for s in cfg.get("linkedin_guest", []):
        items.append(("linkedin_guest", engine._linkedin, SourceConfig(**s)))
    for s in cfg.get("remotive_sources", []):
        items.append(("remotive", engine._remotive, SourceConfig(**s)))
    for s in cfg.get("remoteok_sources", []):
        items.append(("remoteok", engine._remoteok, SourceConfig(**s)))
    for s in cfg.get("gradcracker_sources", []):
        items.append(("gradcracker", engine._gradcracker, SourceConfig(**s)))
    for s in cfg.get("euraxess_sources", []):
        items.append(("euraxess", engine._euraxess, SourceConfig(**s)))
    for s in cfg.get("internshala_sources", []):
        items.append(("internshala_ajax", engine._internshala, SourceConfig(**s)))
    for s in cfg.get("wellfound_sources", []):
        items.append(("wellfound_seo", engine._wellfound, SourceConfig(**s)))
    for s in cfg.get("playwright_sources", []):
        items.append(("playwright", engine._naukri, SourceConfig(**s)))
    return items


async def run_live_yield_audit(config_path: str = "config.yaml", max_per_family: int = 0) -> list[EndpointAudit]:
    results: list[EndpointAudit] = []
    with tempfile.TemporaryDirectory() as td:
        db = JobDatabase(Path(td) / "yield_audit.db")
        async with ScraperEngine(config_path, db) as engine:
            all_sources = _collect_sources(engine)
            if max_per_family > 0:
                per_fam: dict[str, int] = defaultdict(int)
                trimmed = []
                for fam, ad, src in all_sources:
                    if per_fam[fam] < max_per_family:
                        trimmed.append((fam, ad, src))
                        per_fam[fam] += 1
                all_sources = trimmed

            # Share a TieredHttpClient bound to this session
            client = engine._ensure_client()

            async def _audit_one(fam: str, adapter: BaseAdapter, src: SourceConfig) -> EndpointAudit:
                rec = EndpointAudit(family=fam, source=src.name, url=src.url)
                t0 = time.monotonic()

                async def tracked_fetch(
                    url: str,
                    retries: int = 2,
                    extra_headers: dict[str, str] | None = None,
                    use_conditional: bool = False,
                ) -> str | None:
                    fr: FetchResult = await client.fetch(url, retries=retries, extra_headers=extra_headers)
                    if fr.status:
                        rec.statuses.append(fr.status)
                    if fr.not_modified:
                        rec.not_modified = True
                    if fr.soft_blocked:
                        rec.soft_blocked = True
                        rec.soft_block_reason = fr.soft_block_reason
                    return fr.text

                kwargs: dict[str, Any] = {}
                if fam == "workday":
                    kwargs = {"session": engine.session, "user_agent": USER_AGENTS[0]}

                timeout = 40.0 if fam in {"linkedin_guest", "playwright", "workday"} else 20.0
                try:
                    raw = await asyncio.wait_for(adapter.fetch_raw(src, tracked_fetch, **kwargs), timeout=timeout)
                    if raw:
                        entries, raw_total = adapter.parse(raw, src)
                        rec.raw_total = raw_total
                        rec.parsed_cyber = len(entries)
                        if entries:
                            rec.inserted = await asyncio.to_thread(db.insert_jobs_batch, entries, engine.keywords)
                            for e in entries:
                                exp = e.min_exp_years if e.min_exp_years is not None else extract_min_exp_years(e.title, e.description)
                                elig = evaluate_eligibility(e.title, e.company, e.description, exp)
                                if elig.passed:
                                    rec.eligible_inbox += 1
                                else:
                                    rec.filtered_out += 1
                                if len((e.description or "").strip()) >= 300:
                                    rec.native_jd += 1
                except asyncio.TimeoutError:
                    rec.timed_out = True
                    rec.error = f"timeout>{timeout:.0f}s"
                except Exception as exc:
                    rec.error = str(exc)[:100]
                rec.latency_ms = (time.monotonic() - t0) * 1000
                return rec

            # Run fast APIs concurrently with bounded sem; run anti-bot / serialized sources calmly
            sem = asyncio.Semaphore(16)

            async def _bounded(fam: str, adapter: BaseAdapter, src: SourceConfig) -> EndpointAudit:
                async with sem:
                    return await _audit_one(fam, adapter, src)

            results = list(await asyncio.gather(*(_bounded(f, a, s) for f, a, s in all_sources)))
    return results


def print_scorecard(audits: list[EndpointAudit]) -> None:
    by_fam: dict[str, list[EndpointAudit]] = defaultdict(list)
    for a in audits:
        by_fam[a.family].append(a)

    header = (
        f"{'Adapter Family':18s} | {'Src':>3s} | {'200':>3s} | {'404':>3s} | {'Blk':>3s} | {'T/O':>3s} | "
        f"{'Raw':>5s} | {'Cyber':>5s} | {'Ins':>4s} | {'Inbx':>4s} | {'Filt':>4s} | {'JD%':>4s} | {'AvgMs':>6s}"
    )
    print("\n" + "=" * len(header))
    print("LIVE 18-ADAPTER YIELD SCORECARD")
    print("=" * len(header))
    print(header)
    print("-" * len(header))

    tot_ep = tot_raw = tot_cyb = tot_ins = tot_inbx = tot_filt = tot_jd = 0
    for fam in sorted(by_fam):
        rows = by_fam[fam]
        n = len(rows)
        c200 = sum(1 for r in rows if 200 in r.statuses)
        c404 = sum(1 for r in rows if 404 in r.statuses or 410 in r.statuses)
        cblk = sum(1 for r in rows if r.soft_blocked or 403 in r.statuses or 429 in r.statuses or 999 in r.statuses)
        cto = sum(1 for r in rows if r.timed_out)
        raw = sum(r.raw_total for r in rows)
        cyb = sum(r.parsed_cyber for r in rows)
        ins = sum(r.inserted for r in rows)
        inbx = sum(r.eligible_inbox for r in rows)
        filt = sum(r.filtered_out for r in rows)
        jd = sum(r.native_jd for r in rows)
        jd_pct = f"{(jd * 100 // cyb):3d}%" if cyb else "  0%"
        avg_ms = sum(r.latency_ms for r in rows) / max(1, n)

        tot_ep += n
        tot_raw += raw
        tot_cyb += cyb
        tot_ins += ins
        tot_inbx += inbx
        tot_filt += filt
        tot_jd += jd

        print(
            f"{fam:18s} | {n:3d} | {c200:3d} | {c404:3d} | {cblk:3d} | {cto:3d} | "
            f"{raw:5d} | {cyb:5d} | {ins:4d} | {inbx:4d} | {filt:4d} | {jd_pct:>4s} | {avg_ms:6.0f}"
        )

    print("-" * len(header))
    tot_jd_pct = f"{(tot_jd * 100 // tot_cyb):3d}%" if tot_cyb else "  0%"
    print(
        f"{'TOTAL':18s} | {tot_ep:3d} | {'-':>3s} | {'-':>3s} | {'-':>3s} | {'-':>3s} | "
        f"{tot_raw:5d} | {tot_cyb:5d} | {tot_ins:4d} | {tot_inbx:4d} | {tot_filt:4d} | {tot_jd_pct:>4s} | {'-':>6s}"
    )

    # Dead / blocked / non-200 details
    failures = [r for r in audits if r.soft_blocked or r.timed_out or r.error or (404 in r.statuses) or (410 in r.statuses) or (403 in r.statuses) or (429 in r.statuses)]
    if failures:
        print(f"\nNon-healthy endpoints ({len(failures)}):")
        for f in failures:
            st = ",".join(map(str, f.statuses)) or "-"
            why = f.soft_block_reason or f.error or ("not_found" if 404 in f.statuses else "")
            print(f"  [{f.family:16s}] {f.source:32s} | status={st:8s} | {why}")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Live 18-adapter yield scorecard")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--limit", type=int, default=0, help="Optional cap per adapter family for quick spot-checks")
    args = parser.parse_args()
    out = asyncio.run(run_live_yield_audit(args.config, max_per_family=args.limit))
    print_scorecard(out)
