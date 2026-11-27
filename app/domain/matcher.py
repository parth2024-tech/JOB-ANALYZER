"""Weighted cybersecurity taxonomy and synonym graph job-to-candidate matcher."""
from __future__ import annotations

import json
import re
from typing import Any

# Canonical concept -> recognized aliases / synonyms
CYBER_TAXONOMY: dict[str, set[str]] = {
    "vapt": {"vapt", "penetration testing", "pentesting", "pentest", "offensive security", "ethical hacking", "vulnerability assessment"},
    "appsec": {"appsec", "application security", "burp suite", "burp", "dast", "sast", "owasp", "owasp top 10", "api security"},
    "soc": {"soc", "security operations", "blue team", "siem", "splunk", "elastic", "elk", "soar", "qradar", "sentinel", "log analysis"},
    "dfir": {"dfir", "incident response", "forensics", "digital forensics", "threat hunting", "malware analysis", "reverse engineering", "edr", "xdr"},
    "cloud_sec": {"cloud security", "aws", "azure", "gcp", "kubernetes", "k8s", "docker", "terraform", "devsecops", "cnapp"},
    "network_sec": {"network security", "wireshark", "nmap", "tcp/ip", "firewall", "ids", "ips", "packet analysis", "kali linux"},
    "iam": {"iam", "identity", "access management", "oauth", "saml", "ldap", "active directory", "okta", "pam", "zero trust"},
    "grc": {"grc", "compliance", "iso 27001", "soc 2", "risk assessment", "audit", "nist", "gdpr"},
    "scripting": {"python", "bash", "powershell", "go", "golang", "rust", "git", "linux"},
    "crypto": {"cryptography", "cryptanalysis", "pki", "tls", "ssl", "post-quantum"},
}

# Build reverse lookup: alias -> canonical concept
_ALIAS_TO_CONCEPT: dict[str, str] = {}
for _concept, _aliases in CYBER_TAXONOMY.items():
    for _alias in _aliases:
        _ALIAS_TO_CONCEPT[_alias.lower()] = _concept


def canonicalize_skill_set(skills: list[str]) -> tuple[set[str], set[str]]:
    """Return (raw_lowercase_skills, canonical_concepts) for a skill list."""
    raw: set[str] = set()
    concepts: set[str] = set()
    for sk in skills:
        s = (sk or "").strip().lower()
        if not s:
            continue
        raw.add(s)
        if s in _ALIAS_TO_CONCEPT:
            concepts.add(_ALIAS_TO_CONCEPT[s])
        else:
            for alias, concept in _ALIAS_TO_CONCEPT.items():
                if alias in s or s in alias:
                    concepts.add(concept)
    return raw, concepts


def extract_job_concepts(job: dict[str, Any]) -> tuple[set[str], set[str]]:
    """Extract required skills and canonical security concepts from a job dict."""
    skills_raw = job.get("skills_required") or []
    if isinstance(skills_raw, str):
        try:
            skills_raw = json.loads(skills_raw)
        except Exception:
            skills_raw = []
    tags = job.get("domain_tags") or []
    if isinstance(tags, str):
        try:
            tags = json.loads(tags)
        except Exception:
            tags = []

    text = f"{job.get('title', '')} {job.get('description', '')}".lower()
    detected = list(skills_raw) + list(tags)
    for alias in _ALIAS_TO_CONCEPT:
        if re.search(rf"\b{re.escape(alias)}\b", text):
            detected.append(alias)

    return canonicalize_skill_set(detected)


def score_job_match(
    job: dict[str, Any],
    user_skills: list[str],
    prefer_india: bool = False,
    prefer_internship: bool = True,
) -> dict[str, Any]:
    """
    Score job fit using Requirement Coverage + Concept Graph + Seniority/Geo boost (0-100).
    Avoids Jaccard length penalty on detailed job descriptions.
    """
    user_raw, user_concepts = canonicalize_skill_set(user_skills)
    job_raw, job_concepts = extract_job_concepts(job)

    if not user_raw:
        return {"score": 50, "matched_skills": [], "missing_skills": sorted(job_raw)[:6]}

    matched_direct = sorted(job_raw & user_raw)
    matched_concepts = job_concepts & user_concepts

    # Requirement coverage ratio across canonical security concepts + direct skills
    denom = max(len(job_concepts), len(job_raw), 1)
    concept_coverage = min(1.0, (len(matched_concepts) + 0.5 * len(matched_direct)) / denom)

    # Base score: 35 to 85 from technical requirement coverage
    score = 35.0 + (concept_coverage * 50.0)

    # Seniority / experience bonus for student/beginner profiles
    min_exp = job.get("min_exp_years")
    seniority = (job.get("seniority_level") or "").lower()
    if prefer_internship and (job.get("job_type") == "internship" or seniority == "internship"):
        score += 10.0
    elif min_exp is not None and min_exp <= 1.0:
        score += 7.0
    elif min_exp is not None and min_exp > 2.0:
        score -= 15.0

    # Geographic / stipend bonus
    if prefer_india and job.get("is_india"):
        score += 5.0
    if job.get("stipend_inr_monthly") or job.get("salary_inr_lpa_max"):
        score += 3.0

    final_score = max(10, min(99, int(round(score))))
    missing = sorted(s for s in job_raw if s not in user_raw and _ALIAS_TO_CONCEPT.get(s) not in matched_concepts)

    # Include concept-matched skills in readable matched output
    display_matched = list(matched_direct)
    for s in sorted(job_raw):
        if s not in matched_direct and _ALIAS_TO_CONCEPT.get(s) in matched_concepts:
            display_matched.append(s)

    return {
        "score": final_score,
        "matched_skills": display_matched[:8],
        "missing_skills": missing[:6],
    }
