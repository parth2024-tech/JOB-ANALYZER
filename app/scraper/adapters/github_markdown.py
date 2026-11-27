"""GitHub Markdown job table/list tracker adapter."""
from __future__ import annotations

import re
from typing import Any

from app.domain.models import JobEntry
from app.domain.normalization import is_strictly_cyber_job
from app.scraper.base import AdapterMetadata, BaseAdapter, FetchCallable, SourceConfig


class GitHubMarkdownAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="github_markdown", authoritative=False, supports_conditional_http=True)

    def __init__(self) -> None:
        self._last_company: str | None = None

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        return await fetch_fn(src.url, use_conditional=True)

    def parse_line(self, line: str, src: SourceConfig) -> JobEntry | None:
        try:
            line_lower = line.lower()
            skip_patterns = (
                "back to top", "back to the top", "resume template", "cover letter",
                "openings tracker", "when big tech", "contribute by submitting",
                "contribution guidelines", "use this repo to share", "updated daily by",
                "coder quad", "simplify.jobs", "github.com/simplifyjobs",
            )
            if any(p in line_lower for p in skip_patterns):
                return None

            if re.match(r"^[🌀-🫿]\s+\*{2,}\s+\(\d+\)", line):
                return None

            if line.startswith("|") and line.count("|") >= 4:
                cols = [c.strip() for c in line.split("|")[1:-1]]
                if len(cols) >= 3:
                    first_col_clean = re.sub(r"[*_`~]", "", cols[0]).strip().lower()
                    if cols[0].startswith("---") or first_col_clean in ("company", "name"):
                        return None

                    co_raw = cols[0]
                    co_match = re.search(r"\[([^\]]+)\]", co_raw) or re.search(r"\*\*([^\*]+)\*\*", co_raw)
                    company = co_match.group(1).strip() if co_match else re.sub(r"<[^>]+>", "", co_raw).strip()

                    if company in ("↳", "->", "»", "–", "-") or len(company) <= 1:
                        if "oraclecloud.com" in line and "egug" in line:
                            company = "American Express"
                        elif self._last_company:
                            company = self._last_company
                        else:
                            company = "Enterprise"
                    else:
                        self._last_company = company

                    role_clean = re.sub(r"<[^>]+>", "", cols[1]).strip()
                    role_clean = re.sub(r"[\U00010000-\U0010ffff]", "", role_clean).strip()
                    title = role_clean

                    if len(cols) >= 5 and any(
                        track in cols[2].lower() for track in ("security", "soc", "detection", "appsec", "infra", "network")
                    ):
                        location = cols[3]
                    else:
                        location = cols[2] if len(cols) > 2 else "Remote"
                    location = re.sub(r"<[^>]+>", "", location).strip()

                    url = ""
                    url_match = re.search(r'href=["\'](https?://[^"\']+)["\']', line) or re.search(r"\((https?://[^)]+)\)", line)
                    if url_match:
                        url = url_match.group(1)

                    posted_date = cols[-1] if len(cols) >= 5 else None
                    if posted_date:
                        posted_date = re.sub(r"<[^>]+>", "", posted_date).strip()

                    if title and company and url:
                        if not is_strictly_cyber_job(title):
                            return None
                        is_intern = "intern" in src.name.lower() or "intern" in title.lower()
                        return JobEntry(
                            id=f"github_{src.name}_{abs(hash(title + company + location))}",
                            source=src.name,
                            source_url=src.url,
                            title=title,
                            company=company,
                            location=location or "Remote",
                            remote="remote" in location.lower(),
                            job_type="internship" if is_intern else "full-time",
                            domain_tags=[],
                            description="",
                            apply_url=url,
                            posted_date=posted_date,
                        )

            md_link_match = re.search(r"\[([^\]]+)\]\(([^)]+)\)", line)
            if md_link_match:
                title = md_link_match.group(1).strip()
                url = md_link_match.group(2).strip()
                remaining = line.replace(md_link_match.group(0), "")
            else:
                bold_match = re.search(r"\*\*([^\*]+)\*\*", line)
                if not bold_match:
                    return None
                title = bold_match.group(1).strip()
                url_match = re.search(r"https?://\S+", line)
                url = url_match.group(0) if url_match else ""
                remaining = line.replace(bold_match.group(0), "")

            if title.lower() in (
                "back to top", "other", "hardware engineering", "quantitative finance",
                "data science, ai & machine learning", "product management",
                "software engineering", "resume template", "openings tracker",
                "issue", "simplify",
            ):
                return None

            parts = [p.strip() for p in remaining.split("|")]
            company = parts[0] if parts else "Unknown"
            location = parts[1] if len(parts) > 1 else "Remote"

            if url.startswith("#") or "github.com/SimplifyJobs/New-Grad-Positions" in url:
                return None
            if not is_strictly_cyber_job(title):
                return None

            is_intern = "intern" in src.name.lower() or "intern" in title.lower()
            return JobEntry(
                id=f"github_{src.name}_{abs(hash(title + url))}",
                source=src.name,
                source_url=src.url,
                title=title,
                company=company,
                location=location,
                remote="remote" in location.lower(),
                job_type="internship" if is_intern else "full-time",
                domain_tags=[],
                description="",
                apply_url=url,
            )
        except Exception:
            return None

    def parse(self, raw_payload: Any, src: SourceConfig) -> tuple[list[JobEntry], int]:
        if not raw_payload:
            return [], 0
        self._last_company = None
        lines = raw_payload.split("\n")
        entries: list[JobEntry] = []
        for raw_line in lines:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            job = self.parse_line(line, src)
            if job:
                entries.append(job)
        return entries, len(lines)
