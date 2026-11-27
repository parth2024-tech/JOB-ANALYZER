"""Two-axis upstream CyberSec relevance and personal eligibility gate with canonical company muting."""
from __future__ import annotations

import re
from dataclasses import dataclass

from app.domain.entity_resolution import normalize_company_slug
from app.domain.normalization import is_strictly_cyber_job

US_CLEARANCE_RE = re.compile(
    r"\b(ts/sci|top\s*secret|secret\s*clearance|active\s*clearance|security\s*clearance|"
    r"polygraph|u\.s\.\s*citizen(?:ship)?\s*(?:only|required)|us\s*citizens?\s*only|itar\s*compliant)\b",
    re.IGNORECASE,
)

SENIOR_ROLE_RE = re.compile(
    r"\b(senior|sr\.?|staff|principal|architect|director|vp\b|vice\s*president|ciso|head\s*of)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class EligibilityResult:
    passed: bool
    reason: str = ""


def is_company_muted(company: str | None, muted_companies: set[str] | list[str] | None) -> bool:
    """Match muted companies canonically (e.g. muting 'Infosys' blocks 'Infosys Limited' & 'Infosys BPM')."""
    if not muted_companies or not company:
        return False
    comp_low = company.lower().strip()
    comp_slug = normalize_company_slug(company)
    for raw_m in muted_companies:
        m = (raw_m or "").strip()
        if not m:
            continue
        m_low = m.lower()
        m_slug = normalize_company_slug(m)
        if m_slug != "unknown" and (comp_slug == m_slug or comp_slug.startswith(f"{m_slug} ") or m_slug in comp_slug.split()):
            return True
        if m_low in comp_low:
            return True
    return False


def evaluate_eligibility(
    title: str,
    company: str,
    description: str = "",
    min_exp_years: float | None = None,
    muted_companies: set[str] | list[str] | None = None,
    max_exp_years: float = 2.5,
) -> EligibilityResult:
    """
    Evaluate whether a cyber listing passes personal eligibility rules:
    - Not canonically muted company
    - Strictly within cybersecurity technical scope
    - No US federal clearance / citizenship lock
    - Does not require > max_exp_years or Senior/Director title
    """
    if is_company_muted(company, muted_companies):
        return EligibilityResult(False, f"Muted company: {company}")

    t = title or ""
    if not is_strictly_cyber_job(t, description):
        return EligibilityResult(False, "Outside cybersecurity scope")

    full_text = f"{t}\n{description or ''}"
    m_clear = US_CLEARANCE_RE.search(full_text)
    if m_clear:
        return EligibilityResult(False, f"Clearance/citizenship restricted ({m_clear.group(0)})")

    if SENIOR_ROLE_RE.search(t):
        return EligibilityResult(False, "Senior/Lead/Executive title")

    if min_exp_years is not None and min_exp_years > max_exp_years:
        return EligibilityResult(False, f"Requires {min_exp_years:g}+ YOE")

    return EligibilityResult(True, "")
