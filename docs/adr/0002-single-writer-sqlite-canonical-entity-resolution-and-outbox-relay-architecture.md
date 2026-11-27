# 2. Single-Writer SQLite, Canonical Entity Resolution, and Outbox Relay Architecture

Date: 2026-11-27

## Status

Accepted

## Context

The initial single-file prototype (`database.py`, `scraper.py`, `web_server.py`, `static/app.js`) suffered from unauthenticated mutating routes, SSRF vectors during link verification, CSV formula injection, cross-source duplicate explosion due to naive URL hashing, FTS5 per-row trigger write contention under concurrent scheduler/API writes, and split-brain event delivery.

## Decision

1. **Control-Plane Security**: Gate all mutating endpoints, exports, applications, and `/ws` behind Bearer token / signed HMAC `SameSite=Strict` session cookies with `X-CSRF-Token`, enforce explicit CORS allowlists, neutralize CSV formula prefixes, and block private/loopback/metadata IPs (including HTTP redirect hops) prior to outbound probes.
2. **Domain Separation & Entity Resolution**: Decouple parsing/classification into pure domain modules (`app/domain/normalization.py`, `app/domain/entity_resolution.py`, `app/domain/matcher.py`), canonicalize tracking-polluted URLs, resolve cross-source roles via `(company_slug, clean_title, geo_bucket)` and ATS external keys in `job_sources`, store immutable raw compensation bounds alongside derived monthly INR sorting keys, and enforce non-destructive lifecycle transitions (`active` -> `stale` -> `expired`) preserving `applications`.
3. **Single-Writer SQLite & Outbox Relay**: Serialize async writes through `AsyncDBWriter` (`BEGIN IMMEDIATE` + WAL mode), offload reads via `asyncio.to_thread`, batch-sync `jobs_fts` without per-row triggers, and emit atomic `outbox_events` drained by `OutboxRelay` into `EventBus` (`/ws`) and `TelegramNotifier`.
4. **Modular Plugins & Frontend**: Split `scraper.py` into adapter plugins (`app/scraper/adapters/`) with per-domain traffic pacing, circuit breakers, and conditional HTTP (`ETag`/`If-Modified-Since`), and split `static/app.js` into XSS-safe ES modules (`static/js/`).

## Consequences

- Zero `SQLITE_BUSY` write contention between background scraping, link verification, and user Kanban/watchlist actions.
- Authoritative direct ATS URLs automatically supersede aggregator URLs without creating duplicates.
- Deterministic offline test suite validates security guardrails, deduplication, concurrency, and matching without network dependencies.
