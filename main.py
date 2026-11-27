#!/usr/bin/env python3
"""
CyberSecurity Job & Internship Scraper - Unified Orchestrator CLI

Usage:
    python main.py --web       # Start web dashboard + dual-lane runtime/enricher/outbox/backup
    python main.py --run-once  # Execute single scrape + JD enrichment + alert pass and exit
    python main.py --test      # Single dry scrape without sending Telegram alerts
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from app.core.config import AppSettings
from app.core.telemetry import detect_scrape_anomalies
from app.db import JobDatabase
from app.domain.normalization import is_target_opportunity
from app.services.jd_enricher import JDEnricher
from app.services.runtime import ping_heartbeat
from notifier import TelegramNotifier, load_config, validate_telegram_config
from scraper import ScraperEngine
from web_server import start_server


class CyberSecJobScraper:
    def __init__(self, config_path: str = "config.yaml", test_mode: bool = False, db_path: str | None = None):
        settings = AppSettings()
        self.config_path = config_path
        self.test_mode = test_mode
        self.db = JobDatabase(db_path or settings.db_path)
        self.notifier: TelegramNotifier | None = None
        self.running = True

        if not test_mode:
            tg_config = load_config(config_path)
            issues = validate_telegram_config(tg_config, strict=False)
            if tg_config.bot_token and tg_config.chat_id and not issues:
                self.notifier = TelegramNotifier(tg_config)
            else:
                print("⚠️  Telegram not fully configured — running without Telegram alerts")
                self.test_mode = True

    async def run_once(self, lane: str = "all") -> dict[str, int]:
        """Run one complete scraping + JD FSM enrichment + lifecycle + alert cycle."""
        print(f"\n{'=' * 60}")
        print(f"🔍 CyberSec Job Scraper ({lane}) - {datetime.now(timezone.utc).isoformat()}")
        print(f"{'=' * 60}")

        was_empty_db = self.db.get_stats().get("total", 0) == 0

        async with ScraperEngine(self.config_path, self.db) as scraper:
            keywords = list(scraper.keywords)
            if lane == "fast":
                source_counts = await scraper.scrape_fast_lane()
            elif lane == "slow":
                source_counts = await scraper.scrape_slow_lane()
            else:
                source_counts = await scraper.scrape_all()

        enrich_stats = await JDEnricher(self.db, keywords=keywords).enrich_pending(limit=25, concurrency=4)
        self.db.wake_expired_snoozes()
        self.db.purge_expired_and_experienced_jobs(max_days=14)
        stats = self.db.get_stats()

        print("\n📊 Run Complete - Stats:")
        print(f"   Total Jobs: {stats['total']} (JD Enriched: {enrich_stats.enriched})")
        print(f"   Internships: {stats['internships']}")
        for jtype, count in stats["by_type"].items():
            print(f"   {jtype}: {count}")

        if self.notifier and not self.test_mode:
            since = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
            new_jobs = self.db.get_new_jobs(since, limit=50)
            if new_jobs:
                target_jobs = [
                    j for j in new_jobs if is_target_opportunity(j.get("location"), j.get("remote"), j.get("job_type"))
                ]
                other_jobs = [
                    j
                    for j in new_jobs
                    if not is_target_opportunity(j.get("location"), j.get("remote"), j.get("job_type"))
                ]
                await self.notifier.send_job_alert(target_jobs + other_jobs, db=self.db, cold_start=was_empty_db)

            await self.notifier.send_summary(stats, source_counts)

            anomalies = detect_scrape_anomalies(self.db.get_scrape_history(250))
            if anomalies:
                unthrottled = self.db.filter_unthrottled_anomalies(anomalies, cooldown_hours=24)
                if unthrottled:
                    await self.notifier.send_operational_anomaly(unthrottled)

        await ping_heartbeat()
        return source_counts

    def stop(self) -> None:
        self.running = False


async def async_main() -> None:
    settings = AppSettings()
    parser = argparse.ArgumentParser(description="CyberSec Job Scraper & Unified Control Plane")
    parser.add_argument("--config", default=settings.config_path, help="Path to config.yaml")
    parser.add_argument("--db", default=settings.db_path, help="Path to SQLite DB")
    parser.add_argument("--web", action="store_true", help="Launch unified web dashboard & background runtime")
    parser.add_argument("--run-once", action="store_true", help="Run a single scrape cycle and exit (default)")
    parser.add_argument("--lane", choices=["all", "fast", "slow"], default="all", help="Scrape lane selector")
    parser.add_argument("--host", default=None, help="Bind host override (default: 0.0.0.0 or HOST env)")
    parser.add_argument("--port", type=int, default=settings.port, help="Web server port (default: 8080)")
    parser.add_argument("--test", action="store_true", help="Run without Telegram alerts")
    args = parser.parse_args()

    if args.web:
        start_server(host=args.host, port=args.port, db_path=args.db, config_path=args.config)
        return

    scraper = CyberSecJobScraper(config_path=args.config, test_mode=args.test, db_path=args.db)
    await scraper.run_once(lane=args.lane)


if __name__ == "__main__":
    try:
        asyncio.run(async_main())
    except KeyboardInterrupt:
        print("\n👋 Stopped.")
