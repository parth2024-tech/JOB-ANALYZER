"""Stateless job parsing, compensation normalization, experience extraction, and taxonomy rules."""
from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import dateutil.parser

USD_TO_INR = 84.0
EUR_TO_INR = 91.0
GBP_TO_INR = 106.0
INR_LPA_DIVISOR = 100_000

_LPA_RANGE_PAT = re.compile(
    r"(\d{1,3}(?:\.\d+)?)\s*[-–to]+\s*(\d{1,3}(?:\.\d+)?)\s*(?:L|lakh|lakhs?|LPA|lpa|lac)\b",
    re.IGNORECASE,
)
_LPA_SINGLE_PAT = re.compile(
    r"(\d{1,3}(?:\.\d+)?)\s*(?:LPA|lpa)\b|"
    r"(\d{1,3}(?:\.\d+)?)\s*(?:L|lakh|lakhs?|lac)\b(?:\s*(?:per\s+annum|p\.?a\.?|CTC))",
    re.IGNORECASE,
)
_INR_MONTHLY_RANGE_PAT = re.compile(
    r"(?:₹|INR|Rs\.?)\s*(\d{1,3}(?:,\d{3})*|\d+)\s*[-–to]+\s*(?:₹|INR|Rs\.?)?\s*(\d{1,3}(?:,\d{3})*|\d+)\s*"
    r"(?:/\s*month|per\s*month|/\s*mo|p\.?m\.?|monthly)",
    re.IGNORECASE,
)
_INR_MONTHLY_SINGLE_PAT = re.compile(
    r"(?:₹|INR|Rs\.?)\s*(\d{1,6}(?:,\d{3})*(?:\.\d+)?)\s*(?:per\s+month|/\s*month|/\s*mo|p\.?m\.?|monthly|lump\s*sum)",
    re.IGNORECASE,
)
_USD_HOURLY_PAT = re.compile(
    r"(?:\$|USD\s*)(\d{1,3}(?:\.\d+)?)\s*(?:[-–to]+\s*(?:\$|USD\s*)?(\d{1,3}(?:\.\d+)?))?\s*"
    r"(?:/\s*hr\b|/\s*hour\b|per\s+hour\b|\bhourly\b)",
    re.IGNORECASE,
)
_USD_RANGE_PAT = re.compile(
    r"(?:\$|USD\s*)(\d{1,3}(?:,\d{3})*(?:\.\d+)?)\s*([kK]?)\s*[-–to]+\s*"
    r"(?:\$|USD\s*)?(\d{1,3}(?:,\d{3})*(?:\.\d+)?)\s*([kK]?)\s*"
    r"(?:per\s+(?:year|yr|annum)|/\s*yr|annual|USD|usd)?",
    re.IGNORECASE,
)
_USD_SINGLE_PAT = re.compile(
    r"(?:USD|usd|\$)\s*(\d{1,3}(?:,\d{3})*(?:\.\d+)?)\s*([kK]?)\s*"
    r"(?:per\s+(?:year|yr|annum)|/\s*yr|annual)?",
    re.IGNORECASE,
)


def _clean_num(s: str) -> float:
    return float(s.replace(",", "").strip())


@dataclass
class CompensationResult:
    comp_raw_min: float | None = None
    comp_raw_max: float | None = None
    comp_currency: str = ""
    comp_period: str = ""
    fx_rate_used: float | None = None
    fx_timestamp: str = ""
    annual_inr_lpa_min: float | None = None
    annual_inr_lpa_max: float | None = None
    monthly_inr_stipend: float | None = None
    normalized_monthly_inr: float | None = None
    salary_display: str = ""


def extract_compensation(text: str, job_type: str = "") -> CompensationResult:
    """Extract immutable raw compensation facts and derived unified monthly/annual INR metrics."""
    if not text:
        return CompensationResult()
    s = str(text)
    now_iso = datetime.now(timezone.utc).isoformat()

    if re.search(r"\bunpaid\b", s, re.IGNORECASE):
        return CompensationResult(comp_currency="INR", comp_period="monthly", salary_display="Unpaid")

    # 1. INR Monthly Range (e.g., Internshala ₹10,000 - ₹20,000 /month)
    m = _INR_MONTHLY_RANGE_PAT.search(s)
    if m:
        lo, hi = _clean_num(m.group(1)), _clean_num(m.group(2))
        if hi < lo:
            lo, hi = hi, lo
        avg = (lo + hi) / 2.0
        lpa_lo = round((lo * 12.0) / INR_LPA_DIVISOR, 2)
        lpa_hi = round((hi * 12.0) / INR_LPA_DIVISOR, 2)
        return CompensationResult(
            comp_raw_min=lo,
            comp_raw_max=hi,
            comp_currency="INR",
            comp_period="monthly",
            fx_rate_used=1.0,
            fx_timestamp=now_iso,
            annual_inr_lpa_min=lpa_lo,
            annual_inr_lpa_max=lpa_hi,
            monthly_inr_stipend=round(avg, 2),
            normalized_monthly_inr=round(hi, 2),
            salary_display=f"₹{int(lo):,}–₹{int(hi):,}/mo",
        )

    # 2. INR Monthly Single
    m = _INR_MONTHLY_SINGLE_PAT.search(s)
    if m:
        val = _clean_num(m.group(1))
        lpa = round((val * 12.0) / INR_LPA_DIVISOR, 2)
        is_lump = bool(re.search(r"lump\s*sum", s, re.IGNORECASE))
        return CompensationResult(
            comp_raw_min=val,
            comp_raw_max=val,
            comp_currency="INR",
            comp_period="lump_sum" if is_lump else "monthly",
            fx_rate_used=1.0,
            fx_timestamp=now_iso,
            annual_inr_lpa_min=lpa,
            annual_inr_lpa_max=lpa,
            monthly_inr_stipend=val,
            normalized_monthly_inr=val,
            salary_display=f"₹{int(val):,}{' lump sum' if is_lump else '/mo'}",
        )

    # 3. INR LPA Range
    m = _LPA_RANGE_PAT.search(s)
    if m:
        lo, hi = _clean_num(m.group(1)), _clean_num(m.group(2))
        if hi < lo:
            lo, hi = hi, lo
        norm_mo = round((hi * INR_LPA_DIVISOR) / 12.0, 2)
        return CompensationResult(
            comp_raw_min=lo,
            comp_raw_max=hi,
            comp_currency="INR",
            comp_period="annual_lpa",
            fx_rate_used=1.0,
            fx_timestamp=now_iso,
            annual_inr_lpa_min=lo,
            annual_inr_lpa_max=hi,
            normalized_monthly_inr=norm_mo,
            salary_display=f"₹{lo:.0f}L–₹{hi:.0f}L/yr",
        )

    # 4. INR LPA Single
    m = _LPA_SINGLE_PAT.search(s)
    if m:
        val = _clean_num(next(g for g in m.groups() if g is not None))
        norm_mo = round((val * INR_LPA_DIVISOR) / 12.0, 2)
        return CompensationResult(
            comp_raw_min=val,
            comp_raw_max=val,
            comp_currency="INR",
            comp_period="annual_lpa",
            fx_rate_used=1.0,
            fx_timestamp=now_iso,
            annual_inr_lpa_min=val,
            annual_inr_lpa_max=val,
            normalized_monthly_inr=norm_mo,
            salary_display=f"₹{val:.0f}L/yr",
        )

    # 5. USD Hourly
    m = _USD_HOURLY_PAT.search(s)
    if m:
        lo = _clean_num(m.group(1))
        hi = _clean_num(m.group(2)) if m.group(2) else lo
        if hi < lo:
            lo, hi = hi, lo
        lo_lpa = round((lo * 2080 * USD_TO_INR) / INR_LPA_DIVISOR, 1)
        hi_lpa = round((hi * 2080 * USD_TO_INR) / INR_LPA_DIVISOR, 1)
        norm_mo = round((hi * 2080 * USD_TO_INR) / 12.0, 2)
        disp = f"${lo:.0f}–${hi:.0f}/hr" if lo != hi else f"${lo:.0f}/hr"
        return CompensationResult(
            comp_raw_min=lo,
            comp_raw_max=hi,
            comp_currency="USD",
            comp_period="hourly",
            fx_rate_used=USD_TO_INR,
            fx_timestamp=now_iso,
            annual_inr_lpa_min=lo_lpa,
            annual_inr_lpa_max=hi_lpa,
            normalized_monthly_inr=norm_mo,
            salary_display=f"{disp} (~₹{lo_lpa:.0f}L–₹{hi_lpa:.0f}L/yr)",
        )

    # 6. USD Annual Range
    m = _USD_RANGE_PAT.search(s)
    if m:
        lo = _clean_num(m.group(1))
        hi = _clean_num(m.group(3))
        if m.group(2) or lo < 500:
            lo *= 1000
        if m.group(4) or hi < 500:
            hi *= 1000
        if hi < lo:
            lo, hi = hi, lo
        lo_lpa = round((lo * USD_TO_INR) / INR_LPA_DIVISOR, 1)
        hi_lpa = round((hi * USD_TO_INR) / INR_LPA_DIVISOR, 1)
        norm_mo = round((hi * USD_TO_INR) / 12.0, 2)
        return CompensationResult(
            comp_raw_min=lo,
            comp_raw_max=hi,
            comp_currency="USD",
            comp_period="annual",
            fx_rate_used=USD_TO_INR,
            fx_timestamp=now_iso,
            annual_inr_lpa_min=lo_lpa,
            annual_inr_lpa_max=hi_lpa,
            normalized_monthly_inr=norm_mo,
            salary_display=f"${int(lo/1000)}k–${int(hi/1000)}k (~₹{lo_lpa:.0f}L–₹{hi_lpa:.0f}L)",
        )

    # 7. USD Annual Single
    m = _USD_SINGLE_PAT.search(s)
    if m:
        val = _clean_num(m.group(1))
        if m.group(2) or val < 500:
            val *= 1000
        val_lpa = round((val * USD_TO_INR) / INR_LPA_DIVISOR, 1)
        norm_mo = round((val * USD_TO_INR) / 12.0, 2)
        return CompensationResult(
            comp_raw_min=val,
            comp_raw_max=val,
            comp_currency="USD",
            comp_period="annual",
            fx_rate_used=USD_TO_INR,
            fx_timestamp=now_iso,
            annual_inr_lpa_min=val_lpa,
            annual_inr_lpa_max=val_lpa,
            normalized_monthly_inr=norm_mo,
            salary_display=f"${int(val/1000)}k (~₹{val_lpa:.0f}L/yr)",
        )

    return CompensationResult()


def extract_salary(text: str) -> dict[str, Any]:
    """Legacy-compatible dict wrapper over extract_compensation."""
    comp = extract_compensation(text)
    if not comp.salary_display and comp.annual_inr_lpa_max is None:
        return {}
    return {
        "salary_inr_lpa_min": comp.annual_inr_lpa_min,
        "salary_inr_lpa_max": comp.annual_inr_lpa_max,
        "salary_display": comp.salary_display,
        "currency": comp.comp_currency or "USD",
    }


def extract_stipend_inr(text: str) -> tuple[float | None, str]:
    """Extract monthly stipend in INR from text."""
    comp = extract_compensation(text, job_type="internship")
    if comp.salary_display == "Unpaid":
        return None, "Unpaid"
    if comp.monthly_inr_stipend is not None:
        return comp.monthly_inr_stipend, comp.salary_display
    return None, ""


# =========================================================================
# CONTEXT-WINDOWED EXPERIENCE EXTRACTION
# =========================================================================

YEARS_RANGE_RE = re.compile(
    r"(\d{1,2})\s*(?:\+|-|\u2013|to|\u2014)?\s*(\d{1,2})?\s*\+?\s*(?:years?|yrs?|yr|yoe)\b",
    re.IGNORECASE,
)

COMPANY_TENURE_NOISE_RE = re.compile(
    r"(?:over|for|more\s+than|nearly|celebrating|founded|established|protecting|serving|leader\s+for|"
    r"in\s+(?:business|cybersecurity|industry|operation)\s+for)\s+\d{1,2}\+?\s*(?:years?|yrs?)|"
    r"\d{1,2}\+?\s*(?:years?|yrs?)\s+(?:in\s+business|of\s+(?:heritage|history|leadership|innovation|excellence|protecting))",
    re.IGNORECASE,
)

FRESHER_OVERRIDE_RE = re.compile(
    r"\b(?:freshers?\s*(?:welcome|can\s*apply|are\s*welcome|encouraged)|no\s*(?:prior\s*)?experience\s*(?:required|needed)|"
    r"entry[\s-]level\s*welcome|0[\s\-–]+(?:1|2)\s*(?:years?|yrs?))\b",
    re.IGNORECASE,
)

REQ_SECTION_RE = re.compile(
    r"(?:requirements?|qualifications?|what\s+you\s+bring|skills?\s+required|eligibility|who\s+you\s+are)[:\s]+(.{0,900})",
    re.IGNORECASE | re.DOTALL,
)


@dataclass
class ExperienceResult:
    min_exp_years: float | None = None
    max_exp_years: float | None = None
    confidence: float = 0.5


def parse_year_ranges(text: str) -> list[tuple[int, int]]:
    """Extract (min_yrs, max_yrs) experience tuples after stripping company-tenure noise."""
    if not text:
        return []
    cleaned = COMPANY_TENURE_NOISE_RE.sub(" ", str(text))
    ranges: list[tuple[int, int]] = []
    for m in YEARS_RANGE_RE.finditer(cleaned):
        lo = int(m.group(1))
        hi = int(m.group(2)) if m.group(2) else lo
        if lo > 15:
            # 20+ years is almost always company age or irrelevant metric in cyber postings
            continue
        if hi < lo:
            hi = lo
        ranges.append((lo, hi))
    return ranges


def extract_experience(title: str, description: str = "", job_type: str = "") -> ExperienceResult:
    """Context-windowed YOE extractor isolating qualifications and freshers-welcome signals."""
    t = (title or "").lower()
    d = (description or "").lower()

    if (job_type or "").lower() == "internship" or any(k in t for k in ("intern", "apprentice", "trainee", "werkstudent")):
        return ExperienceResult(min_exp_years=0.0, max_exp_years=1.0, confidence=0.95)

    full_text = f"{t} {d}"
    if FRESHER_OVERRIDE_RE.search(full_text) or any(
        k in full_text for k in ("no experience", "0 years", "0 yrs", "0 yoe", "fresher", "freshers", "new grad")
    ):
        return ExperienceResult(min_exp_years=0.0, max_exp_years=1.0, confidence=0.90)

    # Prefer explicit requirements section when extracting ranges
    req_match = REQ_SECTION_RE.search(description or "")
    target_block = req_match.group(1) if req_match else f"{t} {d}"
    ranges = parse_year_ranges(target_block)
    if ranges:
        lo = min(r[0] for r in ranges)
        hi = max(r[1] for r in ranges)
        conf = 0.85 if req_match else 0.65
        return ExperienceResult(min_exp_years=float(lo), max_exp_years=float(hi), confidence=conf)

    if any(k in t for k in ("graduate", "junior", "associate", "entry level", "entry-level")):
        return ExperienceResult(min_exp_years=0.0, max_exp_years=2.0, confidence=0.80)

    return ExperienceResult(min_exp_years=None, max_exp_years=None, confidence=0.30)


def extract_min_exp_years(title: str, description: str = "", job_type: str = "") -> float | None:
    return extract_experience(title, description, job_type).min_exp_years


# =========================================================================
# TAXONOMY, COMPANY & FILTERING RULES
# =========================================================================

_VENDOR_COMPANIES = {
    "crowdstrike", "sentinelone", "palo alto networks", "paloaltonetworks",
    "zscaler", "cloudflare", "sophos", "qualys", "tenable", "rapid7",
    "snyk", "lacework", "wiz", "vectra", "vectra ai", "abnormal security",
    "axonius", "orca security", "darktrace", "cyberark", "beyondtrust",
    "sailpoint", "saviynt", "imperva", "proofpoint", "mimecast", "forcepoint",
    "fortinet", "checkpoint", "cisco", "f5", "barracuda", "trellix", "mcafee",
    "symantec", "broadcom security", "bitdefender", "kaspersky", "eset",
    "cybereason", "nozomi networks", "claroty", "dragos", "armis",
    "pentera", "recorded future", "drata", "vanta", "secureframe", "sprinto",
    "threatlocker", "hackerone", "bugcrowd", "netspi", "intigriti",
    "synack", "cobalt", "cobalt.io", "detectify", "bishop fox", "bishopfox",
    "offensive security", "offsec", "exabeam", "securonix", "logrhythm",
    "sumo logic", "splunk", "ibm qradar", "microsoft sentinel",
    "elastic security", "datadog security", "huntress", "corelight",
    "stairwell", "expel", "red canary", "blumira", "cloudsek", "appknox", "getastra", "astra",
}

_MSSP_COMPANIES = {
    "secureworks", "arctic wolf", "herjavec", "optiv", "ntt security",
    "trustwave", "verizon business", "orange cyberdefense", "atos security",
    "ciphertechs", "coalfire", "kudelski security", "herjavec group", "vigilant",
    "seconize", "sequretek", "lucideus", "safe security", "indusface",
    "sisa", "instasafe", "kratikal", "aujas", "appviewx",
    "briskinfosec", "iarmor", "fidelis cybersecurity", "cipher",
}

_CONSULTING_BIG4 = {
    "deloitte", "pwc", "pricewaterhousecoopers", "kpmg", "ey",
    "ernst & young", "ernst young", "accenture", "capgemini",
    "ibm", "ibm consulting", "ibm global services", "bcg",
    "booz allen hamilton", "booz allen", "leidos", "saic",
    "mantech", "cognizant", "mindtree", "mphasis", "hexaware",
}

_INDIAN_IT = {
    "tata consultancy", "tcs", "wipro", "infosys", "hcl", "hcltech",
    "hcl technologies", "ltimindtree", "lti", "tech mahindra", "techmahindra",
    "persistent systems", "cyient", "sonata software", "zensar", "birlasoft",
    "tata elxsi", "nagarro", "sasken",
}

_GOVERNMENT = {
    "cert-in", "cert in", "drdo", "nic", "ncsc", "cisa", "nsa", "dod",
    "isro", "bel", "hal", "defence research", "department of defence",
    "ministry of defence", "government of india", "indian navy",
    "indian army", "indian air force", "national informatics", "cdac", "c-dac",
    "iit", "nit", "dsci", "nasscom", "nciipc", "i4c",
}


def classify_company(company_name: str) -> str:
    if not company_name:
        return "other"
    name_lower = company_name.lower().strip()
    if any(v in name_lower or name_lower in v for v in _VENDOR_COMPANIES):
        return "vendor"
    if any(m in name_lower or name_lower in m for m in _MSSP_COMPANIES):
        return "mssp"
    if any(c in name_lower or name_lower in c for c in _INDIAN_IT):
        return "indian_it"
    if any(c in name_lower or name_lower in c for c in _CONSULTING_BIG4):
        return "consulting"
    if any(g in name_lower or name_lower in g for g in _GOVERNMENT):
        return "government"
    return "other"


INDIA_LOCATIONS = [
    "india", "bengaluru", "bangalore", "hyderabad", "mumbai", "pune",
    "delhi", "noida", "gurgaon", "gurugram", "chennai", "kolkata",
    "ahmedabad", "jaipur", "kochi", "cochin", "indore", "chandigarh",
    "trivandrum", "thiruvananthapuram", "bhubaneswar", "coimbatore",
    "lucknow", "surat", "nagpur", "patna", "bhopal", "visakhapatnam",
    "vadodara", "nashik", "faridabad", "rajkot", "thane", "navi mumbai",
]

CYBER_TITLE_PATTERNS = [
    r"\b(cyber|cybersecurity|infosec|appsec|devsecops|secops)\b",
    r"\b(information security|it security|cloud security|network security|systems? security)\b",
    r"\b(product security|application security|software security|data security)\b",
    r"\b(security engineer|security analyst|security architect|security consultant|security specialist)\b",
    r"\b(security researcher|security operations|security manager|security director|security lead)\b",
    r"\b(security intern|security trainee|cyber intern|infosec intern)\b",
    r"\b(soc|siem|soar)\b",
    r"\b(pentest|pentester|penetration test\w*)\b",
    r"\b(red team|blue team|purple team)\b",
    r"\b(threat\s*(intel|hunt|research|detect|analyst))\b",
    r"\b(malware|reverse engineer\w*)\b",
    r"\b(vulnerability|vulnerabilities|vapt)\b",
    r"\b(incident\s*(response|responder|handler))\b",
    r"\b(forensic|forensics|dfir)\b",
    r"\b(cryptograph\w*)\b",
    r"\b(identity\s*(&|and)?\s*access|iam\s*engineer|iam\s*analyst)\b",
    r"\b(grc\s*(analyst|engineer|specialist|consultant)?)\b",
    r"\b(ciso|chief information security officer|iso\s*27001|soc\s*2\s*compliance)\b",
    r"\b(bug bounty|ethical hack\w*)\b",
    r"\b(zero trust|cnapp|edr|xdr)\b",
    r"\bsecurity\b",
]

PHYSICAL_SECURITY_EXCLUSIONS = [
    r"^(security officer|security guard|patrol officer|armed security)$",
    r"\b(security guard|patrol officer|loss prevention)\b",
]

NON_CYBER_TITLE_EXCLUSIONS = [
    r"\b(accountant|accounting|buchhalt\w*)\b",
    r"\b(social media|copywriter)\b",
    r"\b(sales manager|account executive|vertrieb|sales rep\w*)\b",
    r"\b(marketing manager|seo specialist|growth marketer)\b",
    r"\b(recruiter|recruiting|talent acquisition|personalberat\w*)\b",
    r"\b(nurse|physio|arzt|krankenpflege|bauphysi\w*)\b",
    r"\b(civil engineer|mechanical engineer|maschinenbau|bauleiter)\b",
    r"\b(real estate|immobilien)\b",
    r"\b(warehouse|driver|koch|gastronomie|hotel)\b",
]

SKILLS_KEYWORDS = [
    "python", "go", "golang", "rust", "java", "c\\+\\+", "kubernetes", "docker",
    "terraform", "aws", "azure", "gcp", "splunk", "elastic", "sigma", "yara",
    "burp suite", "metasploit", "nessus", "nmap", "wireshark", "ida pro",
    "ghidra", "radare2", "nuclei", "oscp", "ceh", "cissp", "cism", "cisa",
    "comptia security\\+", "comptia", "penetration testing", "vapt", "owasp",
    "siem", "soar", "edr", "xdr", "threat hunting", "malware analysis",
    "reverse engineering", "incident response", "forensics", "dfir",
    "threat intelligence", "vulnerability management", "cloud security",
    "zero trust", "iam", "oauth", "saml", "active directory", "ldap",
    "linux", "windows server", "powershell", "bash", "api security",
    "devsecops", "ci/cd security", "supply chain security", "iso 27001", "soc 2",
]

FRESHER_INTERN_INCLUSIONS = [
    r"\b(intern|internship|interns|internships)\b",
    r"\b(fresher|freshers)\b",
    r"\b(trainee|trainees)\b",
    r"\b(entry[\s-]level)\b",
    r"\b(junior|jr\.?)\b",
    r"\b(associate)\b",
    r"\b(graduate|graduates|new\s*grad|new\s*grads)\b",
    r"\b(co[\s-]?op)\b",
    r"\b(apprentice|apprenticeship)\b",
    r"\b(campus|early\s*career)\b",
    r"\b(level[\s-]1|l1|tier[\s-]1|t1|analyst\s*i\b|engineer\s*i\b)\b",
    r"\b(werkstudent\w*)\b",
]

EXCLUDE_EXPERIENCED_PATTERNS = [
    r"\b(senior|sr\.?)\b",
    r"\b(lead|principal|staff)\b",
    r"\b(manager|director|head\s*of|vp|vice\s*president|chief|ciso)\b",
    r"\b(architect)\b",
    r"\b(level\s*[2-9]|tier\s*[2-9]|ii|iii|iv|v|l2|l3)\b",
    r"\b([3-9]\+|\d{2}\+)\s*(?:years?|yrs?)\b",
    r"\b(?:minimum|at\s*least)\s*[3-9]\s*(?:years?|yrs?)\b",
]


def is_within_max_age(posted_date: str | None, discovered_at: str | None, max_days: int = 14) -> bool:
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=max_days)
    if discovered_at:
        try:
            dt = dateutil.parser.parse(str(discovered_at).strip())
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if dt >= cutoff:
                return True
        except Exception:
            pass
    if posted_date:
        val_str = str(posted_date).strip()
        if val_str:
            try:
                if val_str.isdigit():
                    dt = datetime.fromtimestamp(int(val_str), tz=timezone.utc)
                else:
                    dt = dateutil.parser.parse(val_str)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                return dt >= cutoff
            except Exception:
                pass
    return True


def compute_freshness_bucket(posted_date: str | None, discovered_at: str | None) -> str:
    now = datetime.now(timezone.utc)
    target_dt: datetime | None = None
    for val in (posted_date, discovered_at):
        if val:
            try:
                dt = dateutil.parser.parse(str(val).strip())
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                target_dt = dt
                break
            except Exception:
                continue
    if not target_dt:
        return "24h"
    age = now - target_dt
    if age <= timedelta(hours=1):
        return "1h"
    if age <= timedelta(hours=24):
        return "24h"
    if age <= timedelta(days=7):
        return "week"
    return "older"


def is_fresher_or_intern(title: str, description: str = "", job_type: str = "") -> bool:
    if not title:
        return False
    t = title.lower().strip()
    d = (description or "").lower()

    for exc in EXCLUDE_EXPERIENCED_PATTERNS:
        if re.search(exc, t):
            return False

    # Honor explicit freshers-welcome overrides even if description mentions "3+ years preferred"
    if FRESHER_OVERRIDE_RE.search(f"{t} {d}"):
        return True

    exp = extract_experience(title, description, job_type)
    if exp.min_exp_years is not None and exp.min_exp_years > 2:
        return False

    if (job_type or "").lower() == "internship":
        return True
    for inc in FRESHER_INTERN_INCLUSIONS:
        if re.search(inc, t):
            return True
    desc_fresher = [
        r"\b(fresher|freshers)\b",
        r"\b0[\s-]1\s*(?:years?|yrs?)\b",
        r"\b0[\s-]2\s*(?:years?|yrs?)\b",
        r"\bno\s*experience\s*required\b",
        r"\bentry[\s-]level\b",
        r"\brecent\s*graduates?\b",
        r"\bgraduates?\s*(?:can\s*apply|welcome)\b",
        r"\bcollege\s*students?\b",
    ]
    return any(re.search(df, d) for df in desc_fresher)


def is_strictly_cyber_job(title: str, description: str = "") -> bool:
    if not title:
        return False
    t = title.lower().strip()
    if any(re.search(exc, t) for exc in PHYSICAL_SECURITY_EXCLUSIONS):
        return False
    if any(re.search(exc, t) for exc in NON_CYBER_TITLE_EXCLUSIONS):
        return False
    return any(re.search(p, t) for p in CYBER_TITLE_PATTERNS)


def is_tech_or_cyber_job(title: str, description: str = "") -> bool:
    return is_strictly_cyber_job(title, description)


def is_india_location(location: str | None) -> bool:
    if not location:
        return False
    loc = location.lower().strip()
    if re.search(r"\b(india|ind)\b", loc):
        if "indiana" not in loc and "indianapolis" not in loc:
            return True
    return any(re.search(rf"\b{re.escape(c)}\b", loc) for c in INDIA_LOCATIONS)


def is_in_office_india_opportunity(location: str | None, remote: bool, job_type: str = "") -> bool:
    if remote or not location:
        return False
    loc = location.lower().strip()
    if any(k in loc for k in ("work from home", "remote", "wfh", "anywhere", "online")):
        return False
    return is_india_location(location)


def is_target_opportunity(location: str | None, remote: Any, job_type: str | None, title: str = "", description: str = "") -> bool:
    return is_tech_or_cyber_job(title, description) and is_fresher_or_intern(title, description, job_type or "")


def detect_seniority(title: str, job_type: str = "") -> str:
    t = (title or "").lower()
    if (job_type or "").lower() == "internship" or re.search(r"\b(intern|internship|werkstudent\w*|co[\s-]?op|apprentice)\b", t):
        return "internship"
    if re.search(r"\b(fresher|entry[\s-]level|trainee|graduate|campus|new\s*grad)\b", t):
        return "fresher"
    if re.search(r"\b(junior|jr\.?)\b", t):
        return "junior"
    if re.search(r"\b(lead|principal|staff|tech\s*lead|team\s*lead)\b", t):
        return "lead"
    if re.search(r"\b(manager|director|head\s*of|vp|vice\s*president|chief|ciso)\b", t):
        return "manager"
    if re.search(r"\b(senior|sr\.?|iii|3|experienced)\b", t):
        return "senior"
    if re.search(r"\b(associate|analyst\s*i\b|engineer\s*i\b|level[\s-]1|l1|t1)\b", t):
        return "associate"
    return "mid"


def extract_skills(description: str) -> list[str]:
    if not description:
        return []
    text = description.lower()
    found: list[str] = []
    for skill in SKILLS_KEYWORDS:
        clean_name = skill.replace("\\+", "+").replace("\\", "")
        if re.search(rf"\b{skill}\b", text) and clean_name not in found:
            found.append(clean_name)
    return found[:15]


def sanitize_apply_url(url: str | None, title: str = "", company: str = "") -> str:
    if not url or not url.strip() or url.strip() == "#":
        q = urllib.parse.quote_plus(f"{company} {title} careers security".strip())
        return f"https://www.google.com/search?q={q}"
    clean_url = url.strip().replace("arbeitnow.co.uk", "arbeitnow.com")
    if "?" in clean_url:
        base, qs = clean_url.split("?", 1)
        try:
            params = urllib.parse.parse_qsl(qs, keep_blank_values=True)
            seen = set()
            unique_params = []
            for k, v in params:
                if (k, v) not in seen:
                    seen.add((k, v))
                    unique_params.append((k, v))
            clean_url = base + ("?" + urllib.parse.urlencode(unique_params) if unique_params else "")
        except Exception:
            pass
    return clean_url


def generate_application_routes(title: str, company: str, apply_url: str | None) -> dict[str, str]:
    direct = sanitize_apply_url(apply_url, title, company)
    t_clean = re.sub(r"\(.*?\)", "", title or "").replace("at " + company, "").strip()
    c_clean = company if company and company != "Unknown" else ""
    google_q = urllib.parse.quote_plus(f"{c_clean} {t_clean} careers security".strip())
    linkedin_q = urllib.parse.quote_plus(f"{t_clean} {c_clean}".strip())
    company_q = urllib.parse.quote_plus(f"{c_clean} cybersecurity careers jobs".strip())
    return {
        "direct_url": direct,
        "google_jobs_url": f"https://www.google.com/search?q={google_q}",
        "linkedin_jobs_url": f"https://www.linkedin.com/jobs/search/?keywords={linkedin_q}",
        "company_careers_url": f"https://www.google.com/search?q={company_q}",
    }


JOBSCOOP_STOP_WORDS = {
    "and", "or", "the", "for", "in", "at", "of", "to", "a", "an", "&", "with",
    "is", "on", "by", "as", "from", "into",
}

ROLE_BUCKETS = {
    "Security Intern": r"\b(intern|internship|trainee|co[\s-]?op|apprentice|werkstudent\w*)\b",
    "SOC & SIEM Analyst": r"\b(soc|siem|soar|incident\s*(?:response|responder|handler)|dfir)\b",
    "Security Engineer": r"\b(security engineer|infosec engineer|cyber\s*security engineer|systems?\s*security)\b",
    "Penetration Tester / Red Team": r"\b(pentest\w*|red\s*team|ethical\s*hack\w*|vulnerability|offensive\s*security|vapt)\b",
    "Cloud Security": r"\b(cloud\s*security|aws\s*security|azure\s*security|gcp\s*security|cnapp)\b",
    "AppSec & DevSecOps": r"\b(appsec|application\s*security|devsecops|software\s*security|product\s*security)\b",
    "GRC & Compliance": r"\b(grc|compliance|risk|audit|iso\s*27001|soc\s*2)\b",
    "Threat Intel & Research": r"\b(threat\s*(?:intel|hunt|research)|malware|reverse\s*engineer\w*)\b",
    "IAM / Identity Access": r"\b(iam|identity|access\s*management|pam|okta|sailpoint)\b",
    "Cyber Defense / Blue Team": r"\b(blue\s*team|detection|edr|xdr|threat\s*detection)\b",
}


def match_subscription(job_title: str, company: str, subscriptions: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not subscriptions:
        return None
    jt_lower = (job_title or "").lower().strip()
    c_lower = (company or "").lower().strip()
    for sub in subscriptions:
        if not sub.get("active", True):
            continue
        sub_c = (sub.get("company") or "").lower().strip()
        sub_r = (sub.get("role") or "").lower().strip()

        c_match = (not sub_c or sub_c in ("*", "all")) or (sub_c in c_lower or c_lower in sub_c)
        if not c_match:
            continue

        r_match = False
        if not sub_r or sub_r in ("*", "all") or sub_r in jt_lower:
            r_match = True
        else:
            tokens = [w for w in re.findall(r"\b\w+\b", sub_r) if w not in JOBSCOOP_STOP_WORDS]
            if tokens and all(t in jt_lower for t in tokens):
                r_match = True
        if c_match and r_match:
            return sub
    return None
