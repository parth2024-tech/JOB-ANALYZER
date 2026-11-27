"""Hardened async web server, authenticated control plane, WebSocket hub, and REST API."""
from __future__ import annotations

import asyncio
import csv
import io
import json
import os
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import WSMsgType, web
from cachetools import TTLCache
from loguru import logger

from app.core.config import SecuritySettings, resolve_auth_token
from app.core.events import EventBus
from app.core.security import (
    AuthManager,
    SlidingWindowRateLimiter,
    SSRFError,
    safe_http_probe,
    sanitize_csv_cell,
    validate_external_url,
)
from app.core.telemetry import detect_scrape_anomalies, new_run_id
from app.db.writer import AsyncDBWriter
from app.services.outbox import OutboxRelay
from database import JobDatabase, generate_application_routes
from scheduler import JobScheduler
from scraper import ScraperEngine

BASE_DIR = Path(__file__).parent.resolve()

_stats_cache: TTLCache = TTLCache(maxsize=1, ttl=30)
_domains_cache: TTLCache = TTLCache(maxsize=1, ttl=60)
_sources_cache: TTLCache = TTLCache(maxsize=1, ttl=60)
_history_cache: TTLCache = TTLCache(maxsize=1, ttl=30)


class CyberSecWebServer:
    def __init__(
        self,
        db_path: str = "jobs.db",
        config_path: str = "config.yaml",
        host: str = "127.0.0.1",
        port: int = 8080,
        auth_token: str | None = None,
    ):
        self.settings = SecuritySettings()
        self.settings.host = host
        self.settings.port = port
        self.db = JobDatabase(db_path)
        self.writer = AsyncDBWriter()
        self.config_path = config_path
        self.host = host
        self.port = port

        resolved_token = resolve_auth_token(auth_token, self.settings.api_auth_token)
        self.auth = AuthManager(resolved_token)
        self._read_limiter = SlidingWindowRateLimiter(max_requests=self.settings.rate_limit_rpm, window_seconds=60)
        self._mutate_limiter = SlidingWindowRateLimiter(max_requests=self.settings.mutate_rate_limit_rpm, window_seconds=60)

        self.event_bus = EventBus()
        self.outbox_relay = OutboxRelay(self.db, self.event_bus, notifier=None, writer=self.writer)

        self.app = web.Application(
            middlewares=[
                self._rate_limit_middleware,
                self._cors_middleware,
                self._auth_middleware,
                self._cache_control_middleware,
            ]
        )

        # Execution mutexes preventing overlapping scrapes or link-verification storms
        self._scrape_lock = asyncio.Lock()
        self._verify_lock = asyncio.Lock()
        self.is_scraping = False
        self.is_verifying = False
        self.active_scrape_run_id: str | None = None
        self.last_scrape_stats: dict[str, Any] = {}
        self.last_scrape_at: str | None = None

        # Bounded queues per WebSocket client to prevent slow-consumer memory leaks
        self._ws_queues: dict[web.WebSocketResponse, asyncio.Queue[str]] = {}
        self.scheduler = JobScheduler(self)
        self._setup_routes()

    def _setup_routes(self) -> None:
        self.app.router.add_get("/", self.handle_index)
        self.app.router.add_get("/ws", self.handle_ws)

        static_dir = BASE_DIR / "static"
        static_dir.mkdir(exist_ok=True)
        self.app.router.add_static("/static/", path=str(static_dir), name="static")

        # Auth control plane
        self.app.router.add_get("/api/auth/status", self.handle_auth_status)
        self.app.router.add_post("/api/auth/login", self.handle_auth_login)
        self.app.router.add_post("/api/auth/logout", self.handle_auth_logout)

        # Core job endpoints
        self.app.router.add_get("/api/jobs", self.handle_api_jobs)
        self.app.router.add_get("/api/jobs/new", self.handle_api_jobs_new)
        self.app.router.add_get("/api/jobs/{id}", self.handle_api_job_detail)

        # Stats & metadata
        self.app.router.add_get("/api/stats", self.handle_api_stats)
        self.app.router.add_get("/api/domains", self.handle_api_domains)
        self.app.router.add_get("/api/sources", self.handle_api_sources)
        self.app.router.add_get("/api/status", self.handle_api_status)
        self.app.router.add_get("/api/telemetry/anomalies", self.handle_api_anomalies)

        # Search autocomplete
        self.app.router.add_get("/api/company-categories", self.handle_api_company_categories)
        self.app.router.add_get("/api/search/suggestions", self.handle_api_suggestions)

        # History
        self.app.router.add_get("/api/scrape/history", self.handle_api_scrape_history)

        # Applications tracker (authenticated)
        self.app.router.add_get("/api/applications", self.handle_api_applications)
        self.app.router.add_post("/api/applications/{id}/apply", self.handle_api_apply)
        self.app.router.add_delete("/api/applications/{id}", self.handle_api_unapply)

        # Export (authenticated + CSV formula neutralization)
        self.app.router.add_get("/api/export/csv", self.handle_api_export_csv)

        # Link validation (authenticated + SSRF guardrails + mutex)
        self.app.router.add_post("/api/links/verify-all", self.handle_api_verify_all_links)
        self.app.router.add_post("/api/links/validate", self.handle_api_validate_link)

        # Scrape trigger (authenticated + mutex)
        self.app.router.add_post("/api/scrape", self.handle_api_scrape)

        # Subscriptions & Trends
        self.app.router.add_get("/api/subscriptions", self.handle_api_subscriptions)
        self.app.router.add_post("/api/subscriptions", self.handle_api_create_subscription)
        self.app.router.add_delete("/api/subscriptions/{id}", self.handle_api_delete_subscription)
        self.app.router.add_patch("/api/subscriptions/{id}/toggle", self.handle_api_toggle_subscription)
        self.app.router.add_get("/api/trends/summary", self.handle_api_trends_summary)
        self.app.router.add_get("/api/search/external", self.handle_api_external_search)

        self.event_bus.subscribe_all(self._on_bus_event)
        self.app.on_startup.append(self._on_startup)
        self.app.on_shutdown.append(self._on_shutdown)

    async def _on_bus_event(self, event_type: str, payload: dict[str, Any]) -> None:
        await self._broadcast_ws(event_type, payload)

    async def _on_startup(self, app: web.Application) -> None:
        self.writer.start()
        logger.info("Running non-destructive startup freshness check...")
        purge_res = await self.writer.execute(lambda: self.db.purge_expired_and_experienced_jobs(max_days=14))
        logger.info(f"Startup lifecycle maintenance complete: {purge_res}")
        self.scheduler.start(interval_hours=4)

    async def _on_shutdown(self, app: web.Application) -> None:
        logger.info("Shutting down scheduler, WebSocket clients, and DB writer...")
        self.scheduler.stop()
        for ws in list(self._ws_queues):
            await ws.close()
        self.writer.stop()

    @web.middleware
    async def _rate_limit_middleware(self, request: web.Request, handler):
        ip = request.remote or "unknown"
        is_mutating = request.method in {"POST", "PUT", "PATCH", "DELETE"}
        limiter = self._mutate_limiter if is_mutating else self._read_limiter
        allowed, retry_after = limiter.allow(f"{ip}:{is_mutating}")
        if not allowed:
            return web.json_response(
                {"error": "Rate limit exceeded", "retry_after": retry_after},
                status=429,
                headers={"Retry-After": str(retry_after)},
            )
        return await handler(request)

    @web.middleware
    async def _cors_middleware(self, request: web.Request, handler):
        origin = (request.headers.get("Origin") or "").rstrip("/")
        allowed = self.settings.allowed_origins()
        cors_headers: dict[str, str] = {}
        if origin and origin in allowed:
            cors_headers["Access-Control-Allow-Origin"] = origin
            cors_headers["Vary"] = "Origin"
            cors_headers["Access-Control-Allow-Credentials"] = "true"
            cors_headers["Access-Control-Allow-Methods"] = "GET, POST, PATCH, DELETE, OPTIONS"
            cors_headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-CSRF-Token"

        if request.method == "OPTIONS":
            return web.Response(status=204, headers=cors_headers)

        response = await handler(request)
        for k, v in cors_headers.items():
            response.headers[k] = v
        return response

    @web.middleware
    async def _auth_middleware(self, request: web.Request, handler):
        path = request.path
        method = request.method
        if path in {"/", "/api/auth/login", "/api/auth/status"} or path.startswith("/static/"):
            return await handler(request)

        requires_auth = (
            method in {"POST", "PUT", "PATCH", "DELETE"}
            or path in {"/api/export/csv", "/api/applications", "/ws"}
        )
        if requires_auth:
            require_csrf = method != "GET" and path != "/ws"
            if not self.auth.is_authorized(request, require_csrf_for_cookie=require_csrf):
                return web.json_response(
                    {"error": "Unauthorized: valid Bearer token or authenticated session required"},
                    status=401,
                )
        return await handler(request)

    @web.middleware
    async def _cache_control_middleware(self, request: web.Request, handler):
        response = await handler(request)
        if request.path.startswith("/static/"):
            response.headers["Cache-Control"] = "public, max-age=3600"
        elif request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    # ========== Auth Control Plane ==========
    async def handle_auth_status(self, request: web.Request) -> web.Response:
        authed = self.auth.is_authorized(request, require_csrf_for_cookie=False)
        return web.json_response({"authenticated": authed})

    async def handle_auth_login(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            token = str(body.get("token", "")).strip()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)

        if not self.auth.verify_bearer(f"Bearer {token}"):
            return web.json_response({"error": "Invalid API token"}, status=401)

        cookie_val, csrf = self.auth.create_session_cookie()
        resp = web.json_response({"authenticated": True, "csrf_token": csrf})
        resp.set_cookie(
            self.auth.COOKIE_NAME,
            cookie_val,
            httponly=True,
            samesite="Strict",
            max_age=86400,
            path="/",
        )
        return resp

    async def handle_auth_logout(self, request: web.Request) -> web.Response:
        resp = web.json_response({"authenticated": False})
        resp.del_cookie(self.auth.COOKIE_NAME, path="/")
        return resp

    async def handle_index(self, request: web.Request) -> web.Response:
        index_path = BASE_DIR / "static" / "index.html"
        if not index_path.exists():
            return web.Response(text="Dashboard index.html not found.", status=404)
        return web.FileResponse(index_path)

    # ========== WebSocket (Bounded Queues + Heartbeat) ==========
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
                # Disconnect saturated slow consumers rather than buffering unbounded memory
                dead.append(ws)
        for ws in dead:
            self._ws_queues.pop(ws, None)
            await ws.close(code=1008, message=b"Slow consumer")

    # ========== Core Jobs API ==========
    async def handle_api_jobs(self, request: web.Request) -> web.Response:
        params = request.query
        search = params.get("search", "").strip()
        job_type = params.get("type", "").strip()
        domain = params.get("domain", "").strip()
        source = params.get("source", "").strip()
        seniority = params.get("seniority", "").strip()
        company_category = params.get("company_category", "").strip()
        sort_by = params.get("sort", "newest").strip()
        location_scope = params.get("location_scope", "all").strip()
        target_only = params.get("target_only", "").lower() == "true"
        freshness = params.get("freshness", "").strip()
        cursor = params.get("cursor", "").strip() or None
        skills_raw = params.get("skills", "").strip()
        user_skills = [s.strip() for s in skills_raw.split(",") if s.strip()] if skills_raw else None

        in_office_india_str = params.get("in_office_india", "").strip().lower()
        in_office_india: bool | None = True if in_office_india_str in {"1", "true"} else (False if in_office_india_str in {"0", "false"} else None)

        max_exp: float | None = None
        try:
            exp_val = params.get("max_exp", "").strip()
            if exp_val:
                max_exp = float(exp_val)
        except ValueError:
            pass

        min_salary_lpa: float | None = None
        try:
            sal_val = params.get("min_salary_lpa", "").strip()
            if sal_val:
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
            search=search,
            job_type=job_type,
            domain=domain,
            remote=remote,
            source=source,
            seniority=seniority,
            company_category=company_category,
            min_salary_lpa=min_salary_lpa,
            sort_by=sort_by,
            location_scope=location_scope,
            target_only=target_only,
            page=page,
            page_size=page_size,
            freshness=freshness,
            max_exp=max_exp,
            in_office_india=in_office_india,
            cursor=cursor,
            user_skills=user_skills,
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

    # ========== Stats & Metadata ==========
    async def handle_api_stats(self, request: web.Request) -> web.Response:
        if "stats" in _stats_cache:
            data = dict(_stats_cache["stats"])
        else:
            stats = await asyncio.to_thread(self.db.get_detailed_stats)
            history = await asyncio.to_thread(self.db.get_jobs_history_by_day, 30)
            data = {
                **stats,
                "is_scraping": self.is_scraping,
                "last_scrape_summary": self.last_scrape_stats,
                "scheduler": self.scheduler.get_status(),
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
            "active_scrape_run_id": self.active_scrape_run_id,
            "last_scrape_at": self.last_scrape_at,
            "scheduler": self.scheduler.get_status(),
            "ws_clients": len(self._ws_queues),
        })

    async def handle_api_anomalies(self, request: web.Request) -> web.Response:
        runs = await asyncio.to_thread(self.db.get_scrape_history, 200)
        anomalies = detect_scrape_anomalies(runs)
        return web.json_response({"anomalies": anomalies, "count": len(anomalies)})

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

    # ========== Applications Tracker (Single-Writer Serialized) ==========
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

    # ========== Subscriptions & Trends ==========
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

    # ========== CSV Export (Formula Injection Neutralized) ==========
    async def handle_api_export_csv(self, request: web.Request) -> web.Response:
        params = request.query
        freshness = params.get("freshness", "").strip()
        max_exp: float | None = None
        try:
            exp_val = params.get("max_exp", "").strip()
            if exp_val:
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
            freshness=freshness,
            max_exp=max_exp,
            page=1,
            page_size=5000,
        )
        items = result.get("items", [])

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "Title", "Company", "Company Category", "Location", "Job Type", "Seniority",
            "Min Exp Years", "Freshness Bucket", "Salary", "Salary Min LPA", "Salary Max LPA", "Remote",
            "Domain Tags", "Skills", "Direct Apply URL", "Google Jobs URL",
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

    # ========== SSRF-Safe Link Validation + Execution Mutex ==========
    async def handle_api_verify_all_links(self, request: web.Request) -> web.Response:
        if self._verify_lock.locked() or self.is_verifying:
            return web.json_response({"status": "busy", "message": "Link verification already in progress"}, status=409)
        async with self._verify_lock:
            self.is_verifying = True
            try:
                res = await self.db.verify_and_purge_broken_links(limit=50)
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

        try:
            await validate_external_url(target_url)
        except SSRFError as exc:
            return web.json_response({"error": f"Blocked by SSRF policy: {exc}", "ssrf_blocked": True}, status=400)

        is_live = False
        status_code = 0
        try:
            headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
            async with aiohttp.ClientSession(headers=headers) as session:
                status_code, _, _ = await safe_http_probe(session, target_url, method="HEAD", timeout_seconds=5.0)
                is_live = status_code < 400
        except SSRFError as exc:
            return web.json_response({"error": f"Redirect blocked by SSRF policy: {exc}", "ssrf_blocked": True}, status=400)
        except Exception:
            is_live = False

        return web.json_response({
            "url": target_url,
            "is_live": is_live,
            "status_code": status_code,
            "routes": routes,
        })

    # ========== Scrape Trigger + Mutex + Outbox Relay ==========
    async def handle_api_scrape(self, request: web.Request) -> web.Response:
        if self._scrape_lock.locked() or self.is_scraping:
            return web.json_response(
                {
                    "status": "busy",
                    "run_id": self.active_scrape_run_id,
                    "message": "A scrape cycle is already active.",
                },
                status=409,
            )
        run_id = new_run_id()
        asyncio.create_task(self._execute_scrape(run_id=run_id))
        return web.json_response({
            "status": "initiated",
            "run_id": run_id,
            "message": "Scrape cycle started asynchronously.",
        })

    async def _execute_scrape(self, run_id: str | None = None) -> None:
        if self._scrape_lock.locked():
            return
        async with self._scrape_lock:
            self.is_scraping = True
            self.active_scrape_run_id = run_id or new_run_id()
            _stats_cache.clear()
            _sources_cache.clear()
            _history_cache.clear()

            jobs_before = (await asyncio.to_thread(self.db.get_stats)).get("total", 0)
            await self._broadcast_ws("scrape_started", {"message": "Scrape cycle started", "run_id": self.active_scrape_run_id})

            try:
                async with ScraperEngine(self.config_path, self.db, writer=self.writer) as scraper:
                    counts = await scraper.scrape_all()
                    self.last_scrape_stats = counts
                    self.last_scrape_at = datetime.now(timezone.utc).isoformat()
            except Exception as e:
                logger.error(f"Error during scrape: {e}")
                self.last_scrape_stats = {"error": str(e)}
            finally:
                try:
                    await self.writer.execute(lambda: self.db.purge_expired_and_experienced_jobs(max_days=14))
                except Exception as e:
                    logger.error(f"Post-scrape lifecycle error: {e}")
                await self.outbox_relay.drain_once(batch_size=100)
                self.is_scraping = False
                self.active_scrape_run_id = None
                _stats_cache.clear()
                _sources_cache.clear()
                _history_cache.clear()
                _domains_cache.clear()

            jobs_after = (await asyncio.to_thread(self.db.get_stats)).get("total", 0)
            new_count = max(0, jobs_after - jobs_before)
            await self._broadcast_ws("scrape_complete", {
                "new_jobs": new_count,
                "total": jobs_after,
                "sources": self.last_scrape_stats,
            })

    def run(self) -> None:
        print(f"\n{'=' * 60}")
        print("CyberSec Intel Grid — Hardened Web Server")
        print(f"URL:       http://{self.host}:{self.port}")
        print(f"WebSocket: ws://{self.host}:{self.port}/ws")
        print(f"Auth Key:  {self.auth.api_token}")
        print(f"{'=' * 60}\n")
        web.run_app(self.app, host=self.host, port=self.port, access_log=None)


def start_server(
    host: str = "127.0.0.1",
    port: int = 8080,
    db_path: str = "jobs.db",
    config_path: str = "config.yaml",
    auth_token: str | None = None,
) -> None:
    server = CyberSecWebServer(db_path=db_path, config_path=config_path, host=host, port=port, auth_token=auth_token)
    server.run()


if __name__ == "__main__":
    import argparse

    env_port = int(os.environ.get("PORT", "8080"))
    env_host = os.environ.get("HOST", "127.0.0.1")
    parser = argparse.ArgumentParser(description="CyberSec Tactical Job Dashboard")
    parser.add_argument("--host", default=env_host)
    parser.add_argument("--port", type=int, default=env_port)
    parser.add_argument("--db", default="jobs.db")
    parser.add_argument("--config", default="config.yaml")
    args = parser.parse_args()
    start_server(host=args.host, port=args.port, db_path=args.db, config_path=args.config)
