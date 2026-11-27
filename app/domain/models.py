"""Pure domain models free of SQLite or HTTP coupling."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class JobEntry:
    id: str
    source: str
    source_url: str
    title: str
    company: str
    location: str
    remote: bool
    job_type: str
    domain_tags: list[str]
    salary_min: int | None = None
    salary_max: int | None = None
    salary_currency: str = "USD"
    description: str = ""
    apply_url: str = ""
    posted_date: str | None = None
    discovered_at: str = ""
    hash: str = ""
    seniority_level: str = ""
    skills_required: str = "[]"
    logo_url: str = ""
    min_exp_years: float | None = None
    is_in_office_india: bool = False
    stipend_inr_monthly: float | None = None
    credibility_score: float = 1.0
    ats_provider: str = ""
    salary_display: str = ""
