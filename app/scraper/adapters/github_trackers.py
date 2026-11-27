"""GitHub curated repository adapters (Markdown tables & API directories)."""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from app.scraper.base import AdapterMetadata, BaseAdapter, FetchCallable, SourceConfig
from database import JobEntry, is_strictly_cyber_job


class GitHubMarkdownAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="github_markdown", authoritative=False, supports_conditional_http=True)

    def __init__(self) -> None:
        self._last_company: str | None = None

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> str | None:
        return await fetch_fn(src.url)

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


class GitHubApiDirAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="github_api_dir", authoritative=False, supports_conditional_http=True)

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> list[tuple[str, str]]:
        content = await fetch_fn(src.url)
        if not content:
            return []
        try:
            files = json.loads(content)
        except json.JSONDecodeError:
            return []
        md_files = [f for f in files if isinstance(f, dict) and f.get("name", "").endswith(".md")]

        async def _dl(f_info: dict[str, Any]) -> tuple[str, str] | None:
            dl_url = f_info.get("download_url")
            if not dl_url:
                return None
            body = await fetch_fn(dl_url)
            return (f_info.get("name", ""), body) if body else None

        results = await asyncio.gather(*(_dl(f) for f in md_files), return_exceptions=True)
        return [r for r in results if isinstance(r, tuple)]

    def parse_markdown_file(self, content: str, src: SourceConfig, filename: str) -> JobEntry | None:
        try:
            lines = content.strip().split("\n")
            title = company = apply_url = ""
            location = "Remote"
            description = ""
            in_table = False
            posted_date = None

            for line in lines:
                line = line.strip()
                if line.startswith("| Field | Details |"):
                    in_table = True
                    continue
                if in_table and line.startswith("|---"):
                    continue
                if in_table and line.startswith("| "):
                    parts = [p.strip() for p in line.split("|")[1:-1]]
                    if len(parts) >= 2:
                        field, value = parts[0].strip(), parts[1].strip()
                        if field == "Company":
                            m = re.search(r"\[([^\]]+)\]", value)
                            company = m.group(1) if m else value
                        elif field == "Location":
                            location = value
                        elif field == "Apply":
                            m = re.search(r"\((https?://[^)]+)\)", value)
                            apply_url = m.group(1) if m else value
                        elif "date" in field.lower() or "posted" in field.lower():
                            posted_date = value
                elif line.startswith("# "):
                    title = line[2:].strip()

            if not title:
                name = filename.replace(".md", "")
                parts = name.split("-")
                if len(parts) > 1:
                    company = parts[0].replace("-", " ").title()
                    title = " ".join(parts[1:]).replace("-", " ").title()
                else:
                    title = name.replace("-", " ").title()

            for i, line in enumerate(lines):
                if line.startswith("## About This Role") and i + 1 < len(lines):
                    description = lines[i + 1].strip()
                    break

            if not title or not company or not is_strictly_cyber_job(title, description):
                return None

            return JobEntry(
                id=f"github_api_{src.name}_{abs(hash(filename))}",
                source=src.name,
                source_url=src.url,
                title=title,
                company=company,
                location=location,
                remote="remote" in location.lower(),
                job_type="internship" if "intern" in title.lower() else "full-time",
                domain_tags=[],
                description=description[:5000],
                apply_url=apply_url,
                posted_date=posted_date,
            )
        except Exception:
            return None

    def parse(self, raw_payload: Any, src: SourceConfig) -> tuple[list[JobEntry], int]:
        if not raw_payload:
            return [], 0
        entries: list[JobEntry] = []
        for fname, content in raw_payload:
            job = self.parse_markdown_file(content, src, fname)
            if job:
                entries.append(job)
        return entries, len(raw_payload)
