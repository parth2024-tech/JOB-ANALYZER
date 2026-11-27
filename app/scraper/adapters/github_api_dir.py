"""GitHub Contents API directory markdown adapter."""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from app.domain.models import JobEntry
from app.domain.normalization import is_strictly_cyber_job
from app.scraper.base import AdapterMetadata, BaseAdapter, FetchCallable, SourceConfig


class GitHubApiDirAdapter(BaseAdapter):
    metadata = AdapterMetadata(family="github_api_dir", authoritative=False, supports_conditional_http=True)

    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> list[tuple[str, str]]:
        content = await fetch_fn(src.url, use_conditional=True)
        if not content:
            return []
        try:
            files = json.loads(content)
        except json.JSONDecodeError:
            return []
        md_files = [f for f in files if isinstance(f, dict) and f.get("name", "").endswith(".md")][:30]
        dl_sem = asyncio.Semaphore(6)

        async def _dl(f_info: dict[str, Any]) -> tuple[str, str] | None:
            dl_url = f_info.get("download_url")
            if not dl_url:
                return None
            async with dl_sem:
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
