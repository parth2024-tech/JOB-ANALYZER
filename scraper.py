"""Orchestrator delegating source ingestion to 18 isolated adapter plugins with TieredHttpClient."""
from __future__ import annotations

import asyncio
import contextvars
import time
from dataclasses import dataclass
from typing import Any

import aiohttp
import yaml

from app.core.telemetry import log_structured, new_run_id, set_correlation_context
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
from app.scraper.base import BaseAdapter, SourceConfig
from app.scraper.client import USER_AGENTS, FetchResult, TieredHttpClient
from app.scraper.traffic import CircuitBreakerRegistry, DomainTrafficController
from database import JobDatabase, JobEntry, SourceHealthTracker


@dataclass
class _FetchOutcome:
    not_modified: bool = False
    soft_blocked: bool = False
    soft_block_reason: str = ""
    http_status: int = 200


_OUTCOME_VAR: contextvars.ContextVar[_FetchOutcome | None] = contextvars.ContextVar("scrape_fetch_outcome", default=None)


class ScraperEngine:
    def __init__(self, config_path: str = "config.yaml", db: JobDatabase | None = None, writer: Any = None):
        self.config = self._load_config(config_path)
        self.db = db or JobDatabase()
        self.writer = writer
        self.session: aiohttp.ClientSession | None = None
        self.client: TieredHttpClient | None = None
        self.keywords = self.config.get("keywords", {}).get("domains", [])
        self._sem = asyncio.Semaphore(8)
        self.traffic = DomainTrafficController(default_concurrency=4)
        self.breakers = CircuitBreakerRegistry(failure_threshold=3, base_cooldown_seconds=60.0)
        self._health_tracker = SourceHealthTracker(self.db)

        self._rss = RSSAdapter()
        self._gh_dir = GitHubApiDirAdapter()
        self._gh_md = GitHubMarkdownAdapter()
        self._json = JsonApiAdapter()
        self._greenhouse = GreenhouseAdapter()
        self._lever = LeverAdapter()
        self._ashby = AshbyAdapter()
        self._workday = WorkdayAdapter()
        self._sr = SmartRecruitersAdapter()
        self._bamboohr = BambooHRAdapter()
        self._workable = WorkableAdapter()
        self._recruitee = RecruiteeAdapter()
        self._naukri = NaukriPlaywrightAdapter()
        self._linkedin = LinkedInGuestAdapter()
        self._remotive = RemotiveAdapter()
        self._remoteok = RemoteOKAdapter()
        self._internshala = InternshalaAdapter()
        self._wellfound = WellfoundAdapter()

    def _load_config(self, path: str) -> dict[str, Any]:
        with open(path, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}

    async def __aenter__(self):
        connector = aiohttp.TCPConnector(ssl=True, limit=24, limit_per_host=4)
        timeout = aiohttp.ClientTimeout(total=20)
        self.session = aiohttp.ClientSession(
            connector=connector,
            timeout=timeout,
            headers={"User-Agent": USER_AGENTS[0]},
            max_field_size=65536,
            max_line_size=65536,
        )
        self.client = TieredHttpClient(self.traffic, session=self.session)
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if self.client:
            await self.client.close()
            self.client = None
        if self.session:
            await self.session.close()
            self.session = None

    def _ensure_client(self) -> TieredHttpClient:
        if self.client is None or self.client.session is not self.session:
            self.client = TieredHttpClient(self.traffic, session=self.session)
        return self.client

    async def _db_write(self, fn):
        if self.writer is not None:
            return await self.writer.execute(fn)
        return await asyncio.to_thread(fn)

    async def fetch(
        self,
        url: str,
        retries: int = 3,
        extra_headers: dict[str, str] | None = None,
        use_conditional: bool = False,
    ) -> str | None:
        """Fetch URL using TieredHttpClient with conditional HTTP caching & soft-block detection."""
        cond_headers: dict[str, str] = {}
        if use_conditional:
            cached = await asyncio.to_thread(self.db.get_http_cache, url)
            if cached:
                if cached.get("etag"):
                    cond_headers["If-None-Match"] = cached["etag"]
                if cached.get("last_modified"):
                    cond_headers["If-Modified-Since"] = cached["last_modified"]

        client = self._ensure_client()
        result: FetchResult = await client.fetch(
            url,
            retries=retries,
            extra_headers=extra_headers,
            cond_headers=cond_headers or None,
        )

        outcome = _OUTCOME_VAR.get()
        if outcome is not None:
            if result.status:
                outcome.http_status = result.status
            if result.not_modified:
                outcome.not_modified = True
            if result.soft_blocked:
                outcome.soft_blocked = True
                outcome.soft_block_reason = result.soft_block_reason

        if result.text and use_conditional and (result.etag or result.last_modified):
            await self._db_write(
                lambda: self.db.set_http_cache(url, etag=result.etag, last_modified=result.last_modified)
            )
        return result.text

    async def _execute_adapter(self, adapter: BaseAdapter, src: SourceConfig, **kwargs: Any) -> tuple[int, int]:
        if self.breakers.is_open(src.name):
            log_structured("info", "circuit_breaker_skipped", source=src.name)
            return 0, 0

        outcome = _FetchOutcome()
        token = _OUTCOME_VAR.set(outcome)
        fetch_timeout = 110.0 if adapter.metadata.family in {"linkedin_guest", "playwright"} else 45.0
        try:
            raw = await asyncio.wait_for(adapter.fetch_raw(src, self.fetch, **kwargs), timeout=fetch_timeout)
            if outcome.soft_blocked:
                raise RuntimeError(f"Soft-blocked ({outcome.soft_block_reason})")
            if not raw:
                return 0, 0
            entries, total = adapter.parse(raw, src)
            if not entries:
                return 0, total

            new_count = await self._db_write(lambda: self.db.insert_jobs_batch(entries, self.keywords))
            healthy_full_crawl = not outcome.not_modified and not outcome.soft_blocked and total > 0
            if adapter.metadata.authoritative and healthy_full_crawl:
                seen_ids = {e.id for e in entries}
                await self._db_write(
                    lambda: self.db.mark_source_misses(
                        src.name, seen_ids, healthy_full_crawl=healthy_full_crawl
                    )
                )
            return new_count, total
        finally:
            _OUTCOME_VAR.reset(token)

    async def scrape_all(self) -> dict[str, int]:
        """Run all configured adapter plugins concurrently with fault isolation."""
        run_id = new_run_id()
        set_correlation_context(run_id=run_id)
        sources_cfg = self.config.get("sources", {})
        tasks = []

        for src in sources_cfg.get("rss_feeds", []):
            tasks.append(self._run_source(self.scrape_rss, SourceConfig(**src), run_id=run_id))
        for src in sources_cfg.get("github_repos", []):
            fn = self.scrape_github_api_dir if src.get("type") == "github_api_dir" else self.scrape_github_markdown
            tasks.append(self._run_source(fn, SourceConfig(**src), run_id=run_id))
        for src in sources_cfg.get("json_apis", []):
            tasks.append(self._run_source(self.scrape_json_api, SourceConfig(**src), run_id=run_id))
        for src in sources_cfg.get("ats_boards", []):
            tasks.append(self._run_source(self.scrape_ats_board, SourceConfig(**src), run_id=run_id))
        for src in sources_cfg.get("lever_boards", []):
            tasks.append(self._run_source(self.scrape_lever_board, SourceConfig(name=src["name"], url=src["slug"], type="lever"), run_id=run_id))
        for src in sources_cfg.get("playwright_sources", []):
            tasks.append(self._run_source(self.scrape_naukri_playwright, SourceConfig(**src), run_id=run_id))
        for src in sources_cfg.get("ashby_boards", []):
            tasks.append(self._run_source(self.scrape_ashby_board, SourceConfig(name=src["name"], url=src["slug"], type="ashby"), run_id=run_id))
        for src in sources_cfg.get("workday_boards", []):
            tasks.append(self._run_source(self.scrape_workday_board, SourceConfig(name=src["name"], url=f"{src['tenant']}|{src['site']}", type="workday"), run_id=run_id))
        for src in sources_cfg.get("smartrecruiters_boards", []):
            tasks.append(self._run_source(self.scrape_smartrecruiters_board, SourceConfig(name=src["name"], url=src["slug"], type="smartrecruiters"), run_id=run_id))
        for src in sources_cfg.get("bamboohr_boards", []):
            tasks.append(self._run_source(self.scrape_bamboohr_board, SourceConfig(name=src["name"], url=src["slug"], type="bamboohr"), run_id=run_id))
        for src in sources_cfg.get("workable_boards", []):
            tasks.append(self._run_source(self.scrape_workable_board, SourceConfig(name=src["name"], url=src["slug"], type="workable"), run_id=run_id))
        for src in sources_cfg.get("recruitee_boards", []):
            tasks.append(self._run_source(self.scrape_recruitee_board, SourceConfig(name=src["name"], url=src["slug"], type="recruitee"), run_id=run_id))
        for src in sources_cfg.get("linkedin_guest", []):
            tasks.append(self._run_source(self.scrape_linkedin_guest, SourceConfig(**src), run_id=run_id))
        for src in sources_cfg.get("remotive_sources", []):
            tasks.append(self._run_source(self.scrape_remotive, SourceConfig(**src), run_id=run_id))
        for src in sources_cfg.get("remoteok_sources", []):
            tasks.append(self._run_source(self.scrape_remoteok, SourceConfig(**src), run_id=run_id))
        for src in sources_cfg.get("internshala_sources", []):
            tasks.append(self._run_source(self.scrape_internshala_ajax, SourceConfig(**src), run_id=run_id))
        for src in sources_cfg.get("wellfound_sources", []):
            tasks.append(self._run_source(self.scrape_wellfound_seo, SourceConfig(**src), run_id=run_id))

        results_list = await asyncio.gather(*tasks, return_exceptions=True)
        results: dict[str, int] = {}
        for result in results_list:
            if isinstance(result, dict):
                results.update(result)
        return results

    async def _run_source(self, method, src: SourceConfig, run_id: str = "") -> dict[str, int]:
        start_time = time.time()
        new_jobs = 0
        total_fetched = 0
        status = "ok"
        error = ""
        set_correlation_context(adapter=src.name)
        try:
            result = await asyncio.wait_for(method(src), timeout=120.0)
            if isinstance(result, tuple):
                new_jobs, total_fetched = result
            else:
                new_jobs = result or 0
                total_fetched = new_jobs
            self.breakers.record_success(src.name)
        except Exception as e:
            status = "error"
            error = str(e)
            self.breakers.record_failure(src.name, error)
            log_structured("error", "adapter_run_failed", source=src.name, error=error)
        finally:
            latency_ms = (time.time() - start_time) * 1000
            await self._db_write(
                lambda: self.db.log_scrape_run(
                    src.name, new_jobs, total_fetched, status, error, run_id=run_id, latency_ms=latency_ms
                )
            )
            self._health_tracker.record_run(src.name, status == "ok", total_fetched, new_jobs, latency_ms, error)
        return {src.name: new_jobs}

    # --- Backward-compatible Adapter Delegation Methods ---
    async def scrape_rss(self, src: SourceConfig) -> tuple[int, int]:
        return await self._execute_adapter(self._rss, src)

    def _parse_rss_entry(self, entry: Any, src: SourceConfig) -> JobEntry | None:
        return self._rss.parse_entry(entry, src)

    async def scrape_github_api_dir(self, src: SourceConfig) -> tuple[int, int]:
        return await self._execute_adapter(self._gh_dir, src)

    def _parse_github_job_markdown(self, content: str, src: SourceConfig, filename: str) -> JobEntry | None:
        return self._gh_dir.parse_markdown_file(content, src, filename)

    async def scrape_github_markdown(self, src: SourceConfig) -> tuple[int, int]:
        return await self._execute_adapter(self._gh_md, src)

    def _parse_markdown_line(self, line: str, src: SourceConfig) -> JobEntry | None:
        return self._gh_md.parse_line(line, src)

    async def scrape_json_api(self, src: SourceConfig) -> tuple[int, int]:
        return await self._execute_adapter(self._json, src)

    async def scrape_ats_board(self, src: SourceConfig) -> tuple[int, int]:
        return await self._execute_adapter(self._greenhouse, src)

    async def scrape_lever_board(self, src: SourceConfig) -> tuple[int, int]:
        return await self._execute_adapter(self._lever, src)

    def _parse_lever_posting(self, posting: dict[str, Any], src: SourceConfig) -> JobEntry | None:
        return self._lever.parse_posting(posting, src)

    async def scrape_ashby_board(self, src: SourceConfig) -> tuple[int, int]:
        return await self._execute_adapter(self._ashby, src)

    async def scrape_workday_board(self, src: SourceConfig) -> tuple[int, int]:
        return await self._execute_adapter(self._workday, src, session=self.session, user_agent=USER_AGENTS[0])

    async def scrape_smartrecruiters_board(self, src: SourceConfig) -> tuple[int, int]:
        return await self._execute_adapter(self._sr, src)

    async def scrape_bamboohr_board(self, src: SourceConfig) -> tuple[int, int]:
        return await self._execute_adapter(self._bamboohr, src)

    async def scrape_workable_board(self, src: SourceConfig) -> tuple[int, int]:
        return await self._execute_adapter(self._workable, src)

    async def scrape_recruitee_board(self, src: SourceConfig) -> tuple[int, int]:
        return await self._execute_adapter(self._recruitee, src)

    async def scrape_naukri_playwright(self, src: SourceConfig) -> tuple[int, int]:
        return await self._execute_adapter(self._naukri, src)

    async def scrape_linkedin_guest(self, src: SourceConfig) -> tuple[int, int]:
        return await self._execute_adapter(self._linkedin, src)

    async def scrape_remotive(self, src: SourceConfig) -> tuple[int, int]:
        return await self._execute_adapter(self._remotive, src)

    async def scrape_remoteok(self, src: SourceConfig) -> tuple[int, int]:
        return await self._execute_adapter(self._remoteok, src)

    async def scrape_internshala_ajax(self, src: SourceConfig) -> tuple[int, int]:
        return await self._execute_adapter(self._internshala, src)

    async def scrape_wellfound_seo(self, src: SourceConfig) -> tuple[int, int]:
        return await self._execute_adapter(self._wellfound, src)
