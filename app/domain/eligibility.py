"""Two-axis upstream CyberSec relevance and personal eligibility gate."""
from __future__ import annotations

import re
from dataclasses import dataclass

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


def evaluate_eligibility(
    title: str,
    company: str,
    description: str = "",
    min_exp_years: float | None = None,
    muted_companies: set[str] | None = None,
) -> EligibilityResult:
    """
    Evaluate whether a cyber listing passes personal eligibility rules:
    - Not a muted company
    - Does not require US federal clearance / citizenship lock
    - Does not require > 2.5 YOE or Senior/Director title
    """
    comp_low = (company or "").lower().strip()
    if muted_companies and any(m in comp_low for m in muted_companies if m):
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

    if min_exp_years is not None and min_exp_years > 2.5:
        return EligibilityResult(False, f"Requires {min_exp_years:g}+ YOE")

    return EligibilityResult(True, "")
