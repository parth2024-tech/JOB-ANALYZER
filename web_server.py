"""Personal-first async web server, dual-lane runtime host, WebSocket hub, and non-blocking REST API."""
from __future__ import annotations

import asyncio
import base64
import csv
import hmac
import io
import json
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import WSMsgType, web
from cachetools import TTLCache
from loguru import logger

from app.core.config import AppSettings, resolve_bind_host
from app.core.escaping import sanitize_csv_cell
from app.core.events import EventBus
from app.core.telemetry import detect_scrape_anomalies, new_run_id
from app.db import JobDatabase
from app.db.writer import AsyncDBWriter
from app.domain.normalization import generate_application_routes
from app.services.link_verifier import SmartLinkVerifier
from app.services.outbox import OutboxRelay
from app.services.runtime import UnifiedBackgroundRuntime
from notifier import TelegramNotifier, load_config, validate_telegram_config
from scraper import ScraperEngine

BASE_DIR = Path(__file__).parent.resolve()

_stats_cache: TTLCache = TTLCache(maxsize=1, ttl=30)
_domains_cache: TTLCache = TTLCache(maxsize=1, ttl=60)
_sources_cache: TTLCache = TTLCache(maxsize=1, ttl=60)
_history_cache: TTLCache = TTLCache(maxsize=1, ttl=30)


class CyberSecWebServer:
    def __init__(
        self,
        db_path: str | None = None,
        config_path: str | None = None,
        host: str | None = None,
        port: int | None = None,
    ):
        self.settings = AppSettings()
        self.db_path = db_path or self.settings.db_path
        self.config_path = config_path or self.settings.config_path
        self.host = resolve_bind_host(host)
        self.port = port if port is not None else self.settings.port

        self.db = JobDatabase(self.db_path)
        self.writer = AsyncDBWriter()

        tg_cfg = load_config(self.config_path)
        self._telegram_issues = validate_telegram_config(tg_cfg, strict=False)
        self.notifier = (
            TelegramNotifier(tg_cfg)
            if (tg_cfg.bot_token and tg_cfg.chat_id and not self._telegram_issues)
            else None
        )

        self.event_bus = EventBus()
        self.outbox_relay = OutboxRelay(self.db, self.event_bus, notifier=self.notifier, writer=self.writer)

        self._scrape_lock = asyncio.Lock()
        self._slow_lock = asyncio.Lock()
        self._verify_lock = asyncio.Lock()
        self._rescore_lock = asyncio.Lock()
        self.is_scraping = False
        self.is_verifying = False
        self.is_rescoring = False
        self.active_scrape_run_id: str | None = None
        self.last_scrape_stats: dict[str, Any] = {}
        self.last_scrape_at: str | None = None

        self.runtime = UnifiedBackgroundRuntime(
            self.db,
            self.writer,
            self.outbox_relay,
            config_path=self.config_path,
            notifier=self.notifier,
            fast_scrape_callback=lambda: self._execute_scrape(lane="fast"),
            slow_scrape_callback=lambda: self._execute_scrape(lane="slow"),
            verify_lock=self._verify_lock,
        )

        self._ws_queues: dict[web.WebSocketResponse, asyncio.Queue[str]] = {}
        self.app = web.Application(middlewares=[self._basic_auth_middleware, self._cache_control_middleware])
        self._setup_routes()

    def _setup_routes(self) -> None:
        self.app.router.add_get("/", self.handle_index)
        self.app.router.add_get("/ws", self.handle_ws)

        static_dir = BASE_DIR / "static"
        static_dir.mkdir(exist_ok=True)
        self.app.router.add_static("/static/", path=str(static_dir), name="static")

        self.app.router.add_get("/api/jobs", self.handle_api_jobs)
        self.app.router.add_get("/api/jobs/new", self.handle_api_jobs_new)
        self.app.router.add_get("/api/jobs/{id}", self.handle_api_job_detail)
        self.app.router.add_post("/api/jobs/{id}/triage", self.handle_api_triage_job)

        self.app.router.add_get("/api/profile", self.handle_api_get_profile)
        self.app.router.add_put("/api/profile", self.handle_api_update_profile)
        self.app.router.add_post("/api/companies/mute", self.handle_api_mute_company)

        self.app.router.add_get("/api/stats", self.handle_api_stats)
        self.app.router.add_get("/api/domains", self.handle_api_domains)
        self.app.router.add_get("/api/sources", self.handle_api_sources)
        self.app.router.add_get("/api/status", self.handle_api_status)
        self.app.router.add_get("/api/telemetry/anomalies", self.handle_api_anomalies)
        self.app.router.add_get("/api/telemetry/dead-slugs", self.handle_api_dead_slugs)
        self.app.router.add_get("/api/company-categories", self.handle_api_company_categories)
        self.app.router.add_get("/api/search/suggestions", self.handle_api_suggestions)
        self.app.router.add_get("/api/scrape/history", self.handle_api_scrape_history)

        self.app.router.add_get("/api/applications", self.handle_api_applications)
        self.app.router.add_post("/api/applications/{id}/apply", self.handle_api_apply)
        self.app.router.add_delete("/api/applications/{id}", self.handle_api_unapply)

        self.app.router.add_get("/api/subscriptions", self.handle_api_subscriptions)
        self.app.router.add_post("/api/subscriptions", self.handle_api_create_subscription)
        self.app.router.add_delete("/api/subscriptions/{id}", self.handle_api_delete_subscription)
        self.app.router.add_patch("/api/subscriptions/{id}/toggle", self.handle_api_toggle_subscription)
        self.app.router.add_get("/api/trends/summary", self.handle_api_trends_summary)
        self.app.router.add_get("/api/search/external", self.handle_api_external_search)
        self.app.router.add_get("/api/export/csv", self.handle_api_export_csv)

        self.app.router.add_post("/api/links/verify-all", self.handle_api_verify_all_links)
        self.app.router.add_post("/api/links/validate", self.handle_api_validate_link)
        self.app.router.add_post("/api/scrape", self.handle_api_scrape)

        self.event_bus.subscribe_all(self._on_bus_event)
        self.app.on_startup.append(self._on_startup)
        self.app.on_shutdown.append(self._on_shutdown)

    async def _on_bus_event(self, event_type: str, payload: dict[str, Any]) -> None:
        await self._broadcast_ws(event_type, payload)

    async def _on_startup(self, app: web.Application) -> None:
        self.writer.start()
        ok = await asyncio.to_thread(self.db.verify_or_rebuild_fts)
        logger.info(f"Startup FTS5 integrity check: {'ok' if ok else 'rebuilt'}")
        woken = await self.writer.execute(lambda: self.db.wake_expired_snoozes())
        purge_res = await self.writer.execute(lambda: self.db.purge_expired_and_experienced_jobs(max_days=14))
        logger.info(f"Startup maintenance: woken_snoozes={woken}, lifecycle={purge_res}")
        self.runtime.start(interval_hours=2, slow_interval_hours=4)

    async def _on_shutdown(self, app: web.Application) -> None:
        logger.info("Shutting down runtime, WebSocket clients, and DB writer...")
        await self.runtime.stop()
        for ws in list(self._ws_queues):
            await ws.close()
        self.writer.stop()

    @web.middleware
    async def _basic_auth_middleware(self, request: web.Request, handler):
        user = self.settings.basic_auth_user
        pwd = self.settings.basic_auth_pass
        if not (user and pwd):
            return await handler(request)

        auth_hdr = request.headers.get("Authorization", "")
        if auth_hdr.startswith("Basic "):
            try:
                decoded = base64.b64decode(auth_hdr[6:].strip()).decode("utf-8")
                in_user, _, in_pwd = decoded.partition(":")
                if hmac.compare_digest(in_user, user) and hmac.compare_digest(in_pwd, pwd):
                    return await handler(request)
            except Exception:
                pass
        return web.Response(
            status=401,
            text="Authentication required",
            headers={"WWW-Authenticate": 'Basic realm="CyberSec Intel Grid"'},
        )

    @web.middleware
    async def _cache_control_middleware(self, request: web.Request, handler):
        response = await handler(request)
        if request.path.startswith("/static/"):
            response.headers["Cache-Control"] = "public, max-age=3600"
        elif request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    async def handle_index(self, request: web.Request) -> web.Response:
        index_path = BASE_DIR / "static" / "index.html"
        if not index_path.exists():
            return web.Response(text="Dashboard index.html not found.", status=404)
        return web.FileResponse(index_path)

    async def handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=30.0)
        await ws.prepare(request)
        send_q: asyncio.Queue[str] = asyncio.Queue(maxsize=64)
        self._ws_queues[ws] = send_q

        async def _writer_task() -> None:
            try:
                while True:
                    msg = await send_q.get()
                    await ws.send_str(msg)
            except Exception:
                pass

        writer = asyncio.create_task(_writer_task())
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT and msg.data == "ping":
                    try:
                        send_q.put_nowait(json.dumps({"event": "pong"}))
                    except asyncio.QueueFull:
                        break
                elif msg.type == WSMsgType.ERROR:
                    break
        finally:
            writer.cancel()
            self._ws_queues.pop(ws, None)
        return ws

    async def _broadcast_ws(self, event: str, data: Any) -> None:
        if not self._ws_queues:
            return
        payload = json.dumps({"event": event, "data": data})
        dead: list[web.WebSocketResponse] = []
        for ws, q in list(self._ws_queues.items()):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                dead.append(ws)
        for ws in dead:
            self._ws_queues.pop(ws, None)
            await ws.close(code=1008, message=b"Slow consumer")

    async def _trigger_background_rescore(self) -> None:
        if self._rescore_lock.locked():
            return
        async with self._rescore_lock:
            self.is_rescoring = True
            try:
                rescored = await self.db.rescore_in_background(writer=self.writer, chunk_size=100)
                _stats_cache.clear()
                await self.event_bus.publish("rescore_complete", {"rescored": rescored})
            except Exception as exc:
                logger.error(f"Background rescore error: {exc}")
            finally:
                self.is_rescoring = False

    # ========== Jobs, Profile & Triage ==========
    async def handle_api_jobs(self, request: web.Request) -> web.Response:
        params = request.query
        skills_raw = params.get("skills", "").strip()
        user_skills = [s.strip() for s in skills_raw.split(",") if s.strip()] if skills_raw else None

        in_office_india_str = params.get("in_office_india", "").strip().lower()
        in_office_india: bool | None = (
            True if in_office_india_str in {"1", "true"} else (False if in_office_india_str in {"0", "false"} else None)
        )

        max_exp: float | None = None
        try:
            if exp_val := params.get("max_exp", "").strip():
                max_exp = float(exp_val)
        except ValueError:
            pass

        min_salary_lpa: float | None = None
        try:
            if sal_val := params.get("min_salary_lpa", "").strip():
                min_salary_lpa = float(sal_val)
        except ValueError:
            pass

        remote_str = params.get("remote", "").strip()
        remote = True if remote_str in {"1", "true"} else (False if remote_str in {"0", "false"} else None)

        try:
            page = max(1, int(params.get("page", "1")))
            page_size = min(100, max(1, int(params.get("page_size", "24"))))
        except ValueError:
            page, page_size = 1, 24

        result = await asyncio.to_thread(
            self.db.get_jobs_filtered,
            search=params.get("search", "").strip(),
            job_type=params.get("type", "").strip(),
            domain=params.get("domain", "").strip(),
            remote=remote,
            source=params.get("source", "").strip(),
            seniority=params.get("seniority", "").strip(),
            company_category=params.get("company_category", "").strip(),
            min_salary_lpa=min_salary_lpa,
            sort_by=params.get("sort", "newest").strip(),
            location_scope=params.get("location_scope", "all").strip(),
            target_only=params.get("target_only", "").lower() == "true",
            page=page,
            page_size=page_size,
            freshness=params.get("freshness", "").strip(),
            max_exp=max_exp,
            in_office_india=in_office_india,
            cursor=params.get("cursor", "").strip() or None,
            user_skills=user_skills,
            triage_view=params.get("triage_view", "inbox").strip() or "inbox",
        )
        return web.json_response(result)

    async def handle_api_jobs_new(self, request: web.Request) -> web.Response:
        since = request.query.get("since", "")
        if not since:
            return web.json_response({"items": [], "count": 0})
        items = await asyncio.to_thread(self.db.get_new_jobs, since, 50)
        return web.json_response({"items": items, "count": len(items)})

    async def handle_api_job_detail(self, request: web.Request) -> web.Response:
        job_id = request.match_info.get("id", "")
        job = await asyncio.to_thread(self.db.get_job_by_id, job_id)
        if not job:
            return web.json_response({"error": "Job not found"}, status=404)
        return web.json_response(job)

    async def handle_api_triage_job(self, request: web.Request) -> web.Response:
        job_id = request.match_info.get("id", "")
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        action = str(body.get("action", "")).strip().lower()
        if action not in {"dismiss", "snooze", "restore"}:
            return web.json_response({"error": "action must be dismiss, snooze, or restore"}, status=400)
        snooze_days = max(1, min(90, int(body.get("snooze_days", 7))))
        ok = await self.writer.execute(lambda: self.db.triage_job(job_id, action, snooze_days=snooze_days))
        _stats_cache.clear()
        return web.json_response({"updated": ok, "job_id": job_id, "action": action})

    async def handle_api_get_profile(self, request: web.Request) -> web.Response:
        profile = await asyncio.to_thread(self.db.get_user_profile)
        return web.json_response(profile)

    async def handle_api_update_profile(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)

        skills = body.get("skills")
        muted = body.get("muted_companies")
        prefer_intern = body.get("prefer_internship")
        max_exp = body.get("max_exp_years")

        if isinstance(skills, str):
            skills = [s.strip() for s in skills.split(",") if s.strip()]
        if isinstance(muted, str):
            muted = [m.strip() for m in muted.split(",") if m.strip()]

        prof = await self.writer.execute(
            lambda: self.db.update_user_profile(
                skills=skills,
                muted_companies=muted,
                prefer_internship=prefer_intern,
                max_exp_years=float(max_exp) if max_exp is not None else None,
                rescore=False,
            )
        )
        _stats_cache.clear()
        asyncio.create_task(self._trigger_background_rescore())
        return web.json_response({"profile": prof, "rescore": "queued"})

    async def handle_api_mute_company(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        company = str(body.get("company", "")).strip()
        if not company:
            return web.json_response({"error": "company is required"}, status=400)

        prof = await self.writer.execute(lambda: self.db.mute_company(company, rescore=False))
        _stats_cache.clear()
        asyncio.create_task(self._trigger_background_rescore())
        return web.json_response({"profile": prof, "rescore": "queued", "muted": company})

    # ========== Stats & Telemetry ==========
    async def handle_api_stats(self, request: web.Request) -> web.Response:
        if "stats" in _stats_cache:
            data = dict(_stats_cache["stats"])
        else:
            stats = await asyncio.to_thread(self.db.get_detailed_stats)
            history = await asyncio.to_thread(self.db.get_jobs_history_by_day, 30)
            data = {
                **stats,
                "is_scraping": self.is_scraping,
                "is_rescoring": self.is_rescoring,
                "last_scrape_summary": self.last_scrape_stats,
                "scheduler": self.runtime.get_status(),
                "job_history": history,
            }
            _stats_cache["stats"] = data
        return web.json_response(data)

    async def handle_api_domains(self, request: web.Request) -> web.Response:
        if "domains" not in _domains_cache:
            _domains_cache["domains"] = await asyncio.to_thread(self.db.get_domain_counts)
        return web.json_response({"domains": _domains_cache["domains"]})

    async def handle_api_sources(self, request: web.Request) -> web.Response:
        if "sources" not in _sources_cache:
            _sources_cache["sources"] = await asyncio.to_thread(self.db.get_sources_stats)
        return web.json_response({"sources": _sources_cache["sources"]})

    async def handle_api_status(self, request: web.Request) -> web.Response:
        return web.json_response({
            "status": "operational",
            "is_scraping": self.is_scraping,
            "is_verifying": self.is_verifying,
            "is_rescoring": self.is_rescoring,
            "active_scrape_run_id": self.active_scrape_run_id,
            "last_scrape_at": self.last_scrape_at,
            "scheduler": self.runtime.get_status(),
            "telegram_configured": self.notifier is not None,
            "telegram_issues": self._telegram_issues,
            "ws_clients": len(self._ws_queues),
        })

    async def handle_api_anomalies(self, request: web.Request) -> web.Response:
        runs = await asyncio.to_thread(self.db.get_scrape_history, 250)
        anomalies = detect_scrape_anomalies(runs)
        return web.json_response({"anomalies": anomalies, "count": len(anomalies)})

    async def handle_api_dead_slugs(self, request: web.Request) -> web.Response:
        dead = await asyncio.to_thread(self.db.get_dead_slugs, 3)
        return web.json_response({"dead_slugs": dead, "count": len(dead)})

    async def handle_api_company_categories(self, request: web.Request) -> web.Response:
        stats = await asyncio.to_thread(self.db.get_detailed_stats)
        return web.json_response({"categories": stats.get("by_company_category", {})})

    async def handle_api_suggestions(self, request: web.Request) -> web.Response:
        q = request.query.get("q", "").strip()
        if len(q) < 2:
            return web.json_response({"titles": [], "companies": []})
        return web.json_response(await asyncio.to_thread(self.db.get_search_suggestions, q, 8))

    async def handle_api_scrape_history(self, request: web.Request) -> web.Response:
        if "history" not in _history_cache:
            _history_cache["history"] = await asyncio.to_thread(self.db.get_scrape_history, 100)
        return web.json_response({"history": _history_cache["history"]})

    # ========== Applications Kanban ==========
    async def handle_api_applications(self, request: web.Request) -> web.Response:
        items = await asyncio.to_thread(self.db.get_applications)
        return web.json_response({"items": items, "count": len(items)})

    async def handle_api_apply(self, request: web.Request) -> web.Response:
        job_id = request.match_info.get("id", "")
        notes = ""
        stage = "applied"
        try:
            body = await request.json()
            notes = str(body.get("notes", ""))
            stage = str(body.get("status", "applied"))
        except Exception:
            pass
        ok = await self.writer.execute(lambda: self.db.mark_applied(job_id, notes=notes, status=stage))
        _stats_cache.clear()
        return web.json_response({"applied": ok, "job_id": job_id, "status": stage})

    async def handle_api_unapply(self, request: web.Request) -> web.Response:
        job_id = request.match_info.get("id", "")
        ok = await self.writer.execute(lambda: self.db.unmark_applied(job_id))
        _stats_cache.clear()
        return web.json_response({"applied": not ok, "job_id": job_id})

    # ========== Subscriptions, Trends, Export ==========
    async def handle_api_subscriptions(self, request: web.Request) -> web.Response:
        subs = await asyncio.to_thread(self.db.get_subscriptions)
        return web.json_response({"subscriptions": subs})

    async def handle_api_create_subscription(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        company = str(body.get("company", "*")).strip() or "*"
        role = str(body.get("role", "*")).strip() or "*"
        notify_telegram = bool(body.get("notify_telegram", True))
        if company == "*" and role == "*":
            return web.json_response({"error": "Provide at least a company or role filter"}, status=400)
        sub_id = await self.writer.execute(lambda: self.db.add_subscription(company, role, notify_telegram))
        return web.json_response(
            {
                "status": "created",
                "subscription": {
                    "id": sub_id,
                    "company": company,
                    "role": role,
                    "active": True,
                    "notify_telegram": notify_telegram,
                },
            },
            status=201,
        )

    async def handle_api_delete_subscription(self, request: web.Request) -> web.Response:
        try:
            sub_id = int(request.match_info.get("id", "0"))
        except ValueError:
            return web.json_response({"error": "Invalid subscription ID"}, status=400)
        ok = await self.writer.execute(lambda: self.db.delete_subscription(sub_id))
        return web.json_response({"status": "deleted" if ok else "failed", "id": sub_id})

    async def handle_api_toggle_subscription(self, request: web.Request) -> web.Response:
        try:
            sub_id = int(request.match_info.get("id", "0"))
        except ValueError:
            return web.json_response({"error": "Invalid subscription ID"}, status=400)
        ok = await self.writer.execute(lambda: self.db.toggle_subscription(sub_id))
        return web.json_response({"status": "toggled" if ok else "failed", "id": sub_id})

    async def handle_api_trends_summary(self, request: web.Request) -> web.Response:
        try:
            days = int(request.query.get("days", "30"))
        except ValueError:
            days = 30
        return web.json_response(await asyncio.to_thread(self.db.get_trends_summary, days))

    async def handle_api_external_search(self, request: web.Request) -> web.Response:
        company = request.query.get("company", "").strip()
        role = request.query.get("role", "").strip()
        search_query = f"{company} {role}".strip() or "cybersecurity intern"
        return web.json_response({
            "query": search_query,
            "google_jobs_url": f"https://www.google.com/search?q={urllib.parse.quote_plus(search_query + ' jobs')}",
            "linkedin_jobs_url": f"https://www.linkedin.com/jobs/search/?keywords={urllib.parse.quote_plus(search_query)}",
            "indeed_jobs_url": f"https://www.indeed.com/jobs?q={urllib.parse.quote_plus(search_query)}",
        })

    async def handle_api_export_csv(self, request: web.Request) -> web.Response:
        params = request.query
        max_exp: float | None = None
        try:
            if exp_val := params.get("max_exp", "").strip():
                max_exp = float(exp_val)
        except ValueError:
            pass

        result = await asyncio.to_thread(
            self.db.get_jobs_filtered,
            search=params.get("search", ""),
            job_type=params.get("type", ""),
            domain=params.get("domain", ""),
            seniority=params.get("seniority", ""),
            location_scope=params.get("location_scope", "all"),
            freshness=params.get("freshness", "").strip(),
            max_exp=max_exp,
            triage_view=params.get("triage_view", "inbox").strip() or "inbox",
            page=1,
            page_size=5000,
        )
        items = result.get("items", [])

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "Title", "Company", "Company Category", "Location", "Job Type", "Seniority",
            "Min Exp Years", "Freshness Bucket", "Match Score", "Salary", "Salary Min LPA", "Salary Max LPA",
            "Remote", "Domain Tags", "Skills", "Direct Apply URL", "Google Jobs URL",
            "LinkedIn URL", "Company Logo", "Is India", "Is Target Match", "Source", "Discovered At",
        ])
        for job in items:
            routes = job.get("application_routes", {})
            raw_row = [
                job.get("title", ""),
                job.get("company", ""),
                job.get("company_category", "other"),
                job.get("location", ""),
                job.get("job_type", ""),
                job.get("seniority_level", ""),
                job.get("min_exp_years") if job.get("min_exp_years") is not None else "",
                job.get("freshness_bucket", ""),
                job.get("match_score") if job.get("match_score") is not None else "",
                job.get("salary_display", ""),
                job.get("salary_inr_lpa_min") or "",
                job.get("salary_inr_lpa_max") or "",
                "Yes" if job.get("remote") else "No",
                ", ".join(job.get("domain_tags", [])),
                ", ".join(job.get("skills_required", [])),
                routes.get("direct_url", ""),
                routes.get("google_jobs_url", ""),
                routes.get("linkedin_jobs_url", ""),
                job.get("logo_url", ""),
                "Yes" if job.get("is_india") else "No",
                "Yes" if job.get("is_target_match") else "No",
                job.get("source", ""),
                job.get("discovered_at", ""),
            ]
            writer.writerow([sanitize_csv_cell(c) for c in raw_row])

        return web.Response(
            body=output.getvalue().encode("utf-8"),
            content_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=cybersec_jobs.csv"},
        )

    # ========== Lightweight Link Validation & Dual-Lane Scrape Trigger ==========
    async def handle_api_verify_all_links(self, request: web.Request) -> web.Response:
        if self._verify_lock.locked() or self.is_verifying:
            return web.json_response({"status": "busy", "message": "Link verification already in progress"}, status=409)
        self.is_verifying = True
        try:
            res = await self.runtime.verify_stale_links(limit=40)
            _stats_cache.clear()
            return web.json_response(res)
        except Exception as e:
            return web.json_response({"error": str(e)}, status=500)
        finally:
            self.is_verifying = False

    async def handle_api_validate_link(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            url = str(body.get("url", ""))
            title = str(body.get("title", ""))
            company = str(body.get("company", ""))
        except Exception:
            return web.json_response({"error": "Invalid request body"}, status=400)

        routes = generate_application_routes(title, company, url)
        target_url = routes["direct_url"]

        verifier = SmartLinkVerifier(concurrency=2, timeout_seconds=6.0)
        async with aiohttp.ClientSession() as session:
            res = await verifier.verify_single(session, "adhoc", target_url)
        return web.json_response({
            "url": target_url,
            "is_live": res.outcome != "expired",
            "outcome": res.outcome,
            "status_code": res.status_code,
            "reason": res.reason,
            "routes": routes,
        })

    async def handle_api_scrape(self, request: web.Request) -> web.Response:
        lane = request.query.get("lane", "all").strip()
        if lane not in {"all", "fast", "slow"}:
            lane = "all"
        if self._scrape_lock.locked() or self.is_scraping:
            return web.json_response(
                {"status": "busy", "run_id": self.active_scrape_run_id, "message": "A scrape cycle is already active."},
                status=409,
            )
        run_id = new_run_id()
        asyncio.create_task(self._execute_scrape(run_id=run_id, lane=lane))
        return web.json_response({
            "status": "initiated",
            "lane": lane,
            "run_id": run_id,
            "message": f"Scrape cycle ({lane}) started asynchronously.",
        })

    async def _execute_scrape(self, run_id: str | None = None, lane: str = "all") -> None:
        lock = self._slow_lock if lane == "slow" else self._scrape_lock
        if lock.locked():
            return
        async with lock:
            if lane != "slow":
                self.is_scraping = True
                self.active_scrape_run_id = run_id or new_run_id()
            _stats_cache.clear()
            _sources_cache.clear()
            _history_cache.clear()

            jobs_before = (await asyncio.to_thread(self.db.get_stats)).get("total", 0)
            await self._broadcast_ws("scrape_started", {"message": f"Scrape ({lane}) started", "run_id": self.active_scrape_run_id})

            keywords: list[str] = []
            try:
                async with ScraperEngine(self.config_path, self.db, writer=self.writer) as scraper:
                    keywords = list(scraper.keywords)
                    if lane == "fast":
                        counts = await scraper.scrape_fast_lane()
                    elif lane == "slow":
                        counts = await scraper.scrape_slow_lane()
                    else:
                        counts = await scraper.scrape_all()
                    self.last_scrape_stats = counts
                    self.last_scrape_at = datetime.now(timezone.utc).isoformat()
            except Exception as e:
                logger.error(f"Error during {lane} scrape: {e}")
                self.last_scrape_stats = {"error": str(e)}
            finally:
                await self.runtime.run_post_scrape_pipeline(keywords=keywords)
                if lane != "slow":
                    self.is_scraping = False
                    self.active_scrape_run_id = None
                _stats_cache.clear()
                _sources_cache.clear()
                _history_cache.clear()
                _domains_cache.clear()

            jobs_after = (await asyncio.to_thread(self.db.get_stats)).get("total", 0)
            new_count = max(0, jobs_after - jobs_before)
            await self._broadcast_ws("scrape_complete", {
                "lane": lane,
                "new_jobs": new_count,
                "total": jobs_after,
                "sources": self.last_scrape_stats,
            })

    def run(self) -> None:
        auth_label = "BasicAuth ON" if (self.settings.basic_auth_user and self.settings.basic_auth_pass) else "Local Open (Zero-Login)"
        print(f"\n{'=' * 60}")
        print("CyberSec Intel Grid — Personal Intelligence Control Plane")
        print(f"URL:       http://{self.host}:{self.port}")
        print(f"WebSocket: ws://{self.host}:{self.port}/ws")
        print(f"DB:        {self.db_path}")
        print(f"Auth:      {auth_label}")
        print(f"Telegram:  {'Active' if self.notifier else 'Disabled / Unconfigured'}")
        print(f"{'=' * 60}\n")
        web.run_app(self.app, host=self.host, port=self.port, access_log=None)


def start_server(
    host: str | None = None,
    port: int | None = None,
    db_path: str | None = None,
    config_path: str | None = None,
) -> None:
    server = CyberSecWebServer(db_path=db_path, config_path=config_path, host=host, port=port)
    server.run()


if __name__ == "__main__":
    import argparse

    settings = AppSettings()
    parser = argparse.ArgumentParser(description="CyberSec Tactical Job Dashboard")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=settings.port)
    parser.add_argument("--db", default=settings.db_path)
    parser.add_argument("--config", default=settings.config_path)
    args = parser.parse_args()
    start_server(host=args.host, port=args.port, db_path=args.db, config_path=args.config)
