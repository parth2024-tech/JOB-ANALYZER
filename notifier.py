"""Hardened Telegram alerting engine with HTML escaping, digest batching, and rate pacing."""
from __future__ import annotations

import asyncio
import hashlib
import os
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any

import aiohttp
from loguru import logger

from app.core.escaping import escape_telegram_html, sanitize_href
from app.domain.eligibility import is_company_muted
from app.domain.normalization import is_india_location, is_target_opportunity


@dataclass
class TelegramConfig:
    bot_token: str
    chat_id: str


class TelegramNotifier:
    MAX_MSG_LEN = 4000
    DIGEST_THRESHOLD = 5
    MAX_CYCLE_ALERTS = 10
    COLD_START_THRESHOLD = 100

    TIER1_COMPANIES = {
        "crowdstrike", "palo alto networks", "cloudflare", "fortinet", "zscaler",
        "sentinelone", "mandiant", "snyk", "wiz", "rapid7", "tenable", "qualys",
        "huntress", "checkpoint", "sophos", "elastic", "datadog", "okta", "cyberark",
    }

    def __init__(self, config: TelegramConfig, min_interval_seconds: float = 1.0):
        self.config = config
        self.base_url = f"https://api.telegram.org/bot{config.bot_token}"
        self._min_interval = min_interval_seconds
        self._last_sent_at = 0.0
        self._send_lock = asyncio.Lock()

    async def send_message(self, text: str, parse_mode: str = "HTML") -> bool:
        if not self.config.bot_token or not self.config.chat_id:
            logger.warning("Telegram bot_token or chat_id not configured. Skipping notification.")
            return False

        chunks = self._chunk_message(text)
        success = True
        async with self._send_lock:
            for chunk in chunks:
                elapsed = time.monotonic() - self._last_sent_at
                if elapsed < self._min_interval:
                    await asyncio.sleep(self._min_interval - elapsed)
                ok = await self._send_chunk(chunk, parse_mode)
                self._last_sent_at = time.monotonic()
                if not ok:
                    success = False
        return success

    def _chunk_message(self, text: str) -> list[str]:
        if len(text) <= self.MAX_MSG_LEN:
            return [text]
        chunks = []
        while text:
            if len(text) <= self.MAX_MSG_LEN:
                chunks.append(text)
                break
            split_pos = text.rfind("\n", 0, self.MAX_MSG_LEN)
            if split_pos == -1:
                split_pos = self.MAX_MSG_LEN
            chunks.append(text[:split_pos])
            text = text[split_pos:].lstrip("\n")
        return chunks

    async def _send_chunk(self, text: str, parse_mode: str) -> bool:
        url = f"{self.base_url}/sendMessage"
        payload = {
            "chat_id": self.config.chat_id,
            "text": text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
        }
        for attempt in range(3):
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                        if resp.status == 200:
                            return True
                        if resp.status == 429:
                            retry_after = min(int(resp.headers.get("Retry-After", 10)), 60)
                            logger.warning(f"Telegram rate limited. Waiting {retry_after}s...")
                            await asyncio.sleep(retry_after)
                        else:
                            error = await resp.text()
                            logger.error(f"Telegram API error: {resp.status} - {error}")
                            return False
            except Exception as e:
                logger.error(f"Telegram send failed (attempt {attempt + 1}): {e}")
                if attempt < 2:
                    await asyncio.sleep(2**attempt)
        return False

    def _fingerprint(self, jobs: list[dict[str, Any]]) -> str:
        ids = sorted(str(j.get("id", "")) for j in jobs)
        return hashlib.sha1("|".join(ids).encode()).hexdigest()[:16]

    def _recruiter_url(self, company: str) -> str:
        query = f'{company} ("technical recruiter" OR "cybersecurity recruiter" OR "talent acquisition")'
        return f"https://www.linkedin.com/search/results/people/?keywords={urllib.parse.quote(query)}"

    def _safe_links(self, job: dict[str, Any]) -> tuple[str, str]:
        routes = job.get("application_routes", {})
        raw_direct = routes.get("direct_url") or job.get("apply_url", "")
        direct = sanitize_href(raw_direct)
        recruiter = sanitize_href(self._recruiter_url(str(job.get("company", "Security"))))
        return direct or "https://www.google.com/search", recruiter

    def format_india_alert(self, jobs: list[dict[str, Any]]) -> str:
        lines = ["🇮🇳 <b>India Cybersecurity Opportunities (Fresher / Intern)</b>", ""]
        cap = self.DIGEST_THRESHOLD if len(jobs) > self.DIGEST_THRESHOLD else 8
        for i, job in enumerate(jobs[:cap], 1):
            title = escape_telegram_html(job.get("title", "Unknown"))
            company = escape_telegram_html(job.get("company", "Unknown"))
            location = escape_telegram_html(job.get("location", "India"))
            job_type = job.get("job_type", "full-time")
            direct, recruiter = self._safe_links(job)

            is_t1 = any(t in str(job.get("company", "")).lower() for t in self.TIER1_COMPANIES)
            t1_badge = " ⭐<b>[Tier-1 Cyber]</b>" if is_t1 else ""
            sub_badge = " 🎯<b>[WATCHLIST MATCH]</b>" if job.get("is_subscribed_match") else ""
            type_emoji = "🎓" if job_type == "internship" else "💼"

            lines.append(
                f"{i}. {type_emoji} <b>{title}</b>{sub_badge}{t1_badge}\n"
                f"   🏢 {company} • 📍 {location}\n"
                f"   🔗 <a href='{direct}'>Apply Now</a> | <a href='{recruiter}'>👥 Find Recruiters</a>"
            )
        if len(jobs) > cap:
            lines.append(f"\n📦 Digest summary: +{len(jobs) - cap} additional India matches indexed on dashboard.")
        return "\n".join(lines)

    def format_global_intern_alert(self, jobs: list[dict[str, Any]]) -> str:
        lines = ["🌐 <b>Global Cybersecurity Internships (Remote / Online)</b>", ""]
        cap = self.DIGEST_THRESHOLD if len(jobs) > self.DIGEST_THRESHOLD else 8
        for i, job in enumerate(jobs[:cap], 1):
            title = escape_telegram_html(job.get("title", "Unknown"))
            company = escape_telegram_html(job.get("company", "Unknown"))
            location = escape_telegram_html(job.get("location", "Remote"))
            direct, recruiter = self._safe_links(job)

            is_t1 = any(t in str(job.get("company", "")).lower() for t in self.TIER1_COMPANIES)
            t1_badge = " ⭐<b>[Tier-1 Cyber]</b>" if is_t1 else ""
            sub_badge = " 🎯<b>[WATCHLIST MATCH]</b>" if job.get("is_subscribed_match") else ""

            lines.append(
                f"{i}. 🎓 <b>{title}</b>{sub_badge}{t1_badge}\n"
                f"   🌍 {company} • {location}\n"
                f"   🔗 <a href='{direct}'>Apply Now</a> | <a href='{recruiter}'>👥 Find Recruiters</a>"
            )
        if len(jobs) > cap:
            lines.append(f"\n📦 Digest summary: +{len(jobs) - cap} additional global internships indexed on dashboard.")
        return "\n".join(lines)

    def format_job_alert(self, jobs: list[dict[str, Any]]) -> str:
        if not jobs:
            return ""
        lines = ["🔐 <b>New CyberSecurity Opportunities Found</b>", ""]
        cap = min(self.MAX_CYCLE_ALERTS, self.DIGEST_THRESHOLD if len(jobs) > self.DIGEST_THRESHOLD else 10)

        for i, job in enumerate(jobs[:cap], 1):
            title = escape_telegram_html(job.get("title", "Unknown"))
            company = escape_telegram_html(job.get("company", "Unknown"))
            location = escape_telegram_html(job.get("location", "Remote"))
            source = escape_telegram_html(job.get("source", ""))
            job_type = job.get("job_type", "full-time")
            tags = job.get("domain_tags", [])
            seniority = job.get("seniority_level", "mid")
            direct, _ = self._safe_links(job)

            type_emoji = "🎓" if job_type == "internship" else "💼"
            remote_emoji = "🌍" if job.get("remote") else "🏢"
            seniority_badge = {
                "junior": "🟢 Junior", "mid": "🔵 Mid", "senior": "🟡 Senior",
                "lead": "🟠 Lead", "manager": "🔴 Manager",
            }.get(seniority, "🔵")
            tag_str = " ".join(escape_telegram_html(f"#{t.replace(' ', '')}") for t in tags[:3])
            sub_badge = " 🎯<b>[WATCHLIST MATCH]</b>" if job.get("is_subscribed_match") else ""

            if is_india_location(job.get("location")):
                scope_tag = "🇮🇳 <b>[India • Office/WFH]</b>\n   "
            elif is_target_opportunity(job.get("location"), job.get("remote"), job_type, str(job.get("title", ""))):
                scope_tag = "🌐 <b>[Global • Online Internship]</b>\n   "
            else:
                scope_tag = ""

            lines.append(
                f"{i}. {type_emoji} <b>{title}</b>{sub_badge}\n"
                f"   {scope_tag}{remote_emoji} {company} • {location}\n"
                f"   {seniority_badge} {tag_str}\n"
                f"   🔗 <a href='{direct}'>Apply Here</a> | {source}"
            )

        if len(jobs) > cap:
            lines.append(f"\n📦 Digest summary: +{len(jobs) - cap} additional roles on dashboard.")
        lines.append(f"\n📊 Total new: {len(jobs)}")
        return "\n".join(lines)

    async def send_job_alert(self, jobs: list[dict[str, Any]], db=None, *, cold_start: bool = False) -> bool:
        if not jobs:
            return True
        if cold_start or len(jobs) >= self.COLD_START_THRESHOLD:
            logger.info(f"Cold-start / spike suppression active for {len(jobs)} jobs; suppressing per-job Telegram flood.")
            return True

        # Filter muted companies & dismissed jobs prior to dispatch
        if db and hasattr(db, "get_user_profile"):
            try:
                muted = set(db.get_user_profile().get("muted_companies", []))
                if muted:
                    jobs = [j for j in jobs if not is_company_muted(j.get("company", ""), muted)]
            except Exception as e:
                logger.error(f"Error checking muted companies during alert: {e}")

        if not jobs:
            return True

        if db and hasattr(db, "get_active_subscriptions"):
            try:
                from app.domain.normalization import match_subscription

                active_subs = db.get_active_subscriptions()
                if active_subs:
                    for j in jobs:
                        matched = match_subscription(j.get("title", ""), j.get("company", ""), active_subs)
                        if matched:
                            j["is_subscribed_match"] = True
                            j["matched_subscription"] = matched
            except Exception as e:
                logger.error(f"Error checking subscriptions during alert: {e}")

        # Enforce hard per-cycle digest cap prioritizing watchlist matches & highest match scores
        ordered = sorted(
            jobs,
            key=lambda j: (bool(j.get("is_subscribed_match")), j.get("match_score") or 0, is_india_location(j.get("location"))),
            reverse=True,
        )[: self.MAX_CYCLE_ALERTS]

        fingerprint = self._fingerprint(ordered)
        if db and db.is_alert_sent(fingerprint):
            logger.info("Alert already sent for this job batch — skipping dedup.")
            return True

        india_jobs = [j for j in ordered if is_india_location(j.get("location"))]
        global_intern_jobs = [
            j
            for j in ordered
            if not is_india_location(j.get("location"))
            and is_target_opportunity(j.get("location"), j.get("remote"), j.get("job_type"), str(j.get("title", "")))
        ]
        other_jobs = [
            j
            for j in ordered
            if not is_india_location(j.get("location"))
            and not is_target_opportunity(j.get("location"), j.get("remote"), j.get("job_type"), str(j.get("title", "")))
        ]

        success = True
        if india_jobs:
            success = success and await self.send_message(self.format_india_alert(india_jobs))
        if global_intern_jobs:
            success = success and await self.send_message(self.format_global_intern_alert(global_intern_jobs))
        if other_jobs and (not india_jobs and not global_intern_jobs):
            success = success and await self.send_message(self.format_job_alert(other_jobs))

        if db and success:
            db.mark_alert_sent(fingerprint)
        return success

    async def send_summary(self, stats: dict[str, Any], source_counts: dict[str, int]) -> bool:
        total = stats.get("total", 0)
        target = stats.get("target_count", 0)
        india = stats.get("india_count", 0)
        glob = stats.get("global_remote_intern_count", 0)

        lines = [
            "📈 <b>CyberSec Job Scraper — Run Summary</b>",
            f"🗄️ Total Jobs: <b>{total}</b>",
            f"🎯 Target Matches: <b>{target}</b> (🇮🇳 India: {india} | 🌐 Global Online Internships: {glob})",
            f"🎓 Internships: {stats.get('internships', 0)}",
            "",
            "<b>New This Run:</b>",
        ]
        new_total = 0
        for source, count in sorted(source_counts.items(), key=lambda x: -x[1]):
            if count > 0:
                lines.append(f"  • {escape_telegram_html(source)}: +{count}")
                new_total += count
        if new_total == 0:
            lines.append("  (No new jobs this run)")
        lines.append(f"\n📊 Total new: {new_total}")

        return await self.send_message("\n".join(lines))

    async def send_operational_anomaly(self, anomalies: list[dict[str, Any]]) -> bool:
        if not anomalies:
            return True
        lines = ["🚨 <b>Scraper Canary Alert — Anomaly Detected</b>", ""]
        for a in anomalies[:10]:
            src = escape_telegram_html(a.get("source", "unknown"))
            kind = escape_telegram_html(a.get("kind", "anomaly"))
            detail = escape_telegram_html(a.get("last_error") or f"baseline max={a.get('baseline_max', 0)}")
            lines.append(f"• <b>{src}</b> [{kind}]: {detail}")
        return await self.send_message("\n".join(lines))


def load_config(config_path: str = "config.yaml") -> TelegramConfig:
    import yaml

    if not os.path.exists(config_path):
        return TelegramConfig(
            bot_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
            chat_id=str(os.getenv("TELEGRAM_CHAT_ID", "") or ""),
        )
    with open(config_path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    tg = cfg.get("telegram", {})
    token = os.getenv("TELEGRAM_BOT_TOKEN") or tg.get("bot_token", "")
    chat_id = os.getenv("TELEGRAM_CHAT_ID") or tg.get("chat_id", "")
    return TelegramConfig(bot_token=str(token or ""), chat_id=str(chat_id or ""))


def validate_telegram_config(config: TelegramConfig, *, strict: bool = False) -> list[str]:
    """Check Telegram credentials for silent half-configured states and fail loudly if requested."""
    issues: list[str] = []
    has_token = bool(config.bot_token.strip())
    has_chat = bool(config.chat_id.strip())
    if has_token != has_chat:
        issues.append("Partial Telegram config: both bot_token and chat_id must be set together.")
    if has_token and (":" not in config.bot_token or "YOUR_" in config.bot_token.upper()):
        issues.append("Telegram bot_token looks malformed or placeholder.")
    if has_chat and ("YOUR_" in config.chat_id.upper()):
        issues.append("Telegram chat_id looks like a placeholder.")

    for issue in issues:
        logger.error(f"[TELEGRAM CONFIG ERROR] {issue}")
    if strict and issues:
        raise ValueError("; ".join(issues))
    return issues


async def test_notifier() -> None:
    config = load_config()
    if not config.bot_token:
        print("No Telegram bot token configured. Set TELEGRAM_BOT_TOKEN env var.")
        return
    notifier = TelegramNotifier(config)
    await notifier.send_message("🧪 CyberSec Job Scraper test message — System online!")


if __name__ == "__main__":
    asyncio.run(test_notifier())
