"""Multi-stage entity resolution and URL canonicalization for cross-source deduplication."""
from __future__ import annotations

import hashlib
import re
import urllib.parse
from dataclasses import dataclass

TRACKING_PARAM_PREFIXES = ("utm_", "mc_", "vero_")
TRACKING_PARAMS = {
    "fbclid", "gclid", "dclid", "msclkid", "ref", "referer", "referrer",
    "gh_src", "gh_jid", "lever-source", "lever-via", "trk", "trkinfo",
    "trackingid", "sid", "session_id", "source", "src", "campaign", "medium",
    "from", "shared", "e", "lipi", "refid",
}

COMPANY_SUFFIX_RE = re.compile(
    r"\b(inc\.?|incorporated|corp\.?|corporation|llc|l\.l\.c\.|ltd\.?|limited|"
    r"pvt\.?|private|plc|gmbh|ag|sa|bv|co\.?|technologies|technology|tech|"
    r"solutions|systems|services|labs|security|cybersecurity|group|india)\b",
    re.IGNORECASE,
)

COMPANY_ALIASES: dict[str, str] = {
    "paloalto": "palo alto networks",
    "paloaltonetworks": "palo alto networks",
    "tata consultancy": "tcs",
    "tata consultancy services": "tcs",
    "hcl technologies": "hcltech",
    "ernst & young": "ey",
    "ernst young": "ey",
    "pricewaterhousecoopers": "pwc",
    "lucideus": "safe",
}

TITLE_NOISE_RE = re.compile(
    r"\((?:remote|hybrid|onsite|on-site|wfh|work from home|india|bangalore|bengaluru|urgent|immediate|fresher|freshers|202\d)\)|"
    r"\[(?:remote|winter\s*202\d|summer\s*202\d|fall\s*202\d|india)\]|"
    r"\b(?:immediate\s+joiner|freshers?\s+welcome|entry\s+level\s*\|\s*fresher|actively\s+hiring|remote\s+only)\b",
    re.IGNORECASE,
)

CITY_CANONICAL_MAP: dict[str, str] = {
    "bangalore": "bengaluru",
    "gurgaon": "gurugram",
    "trivandrum": "thiruvananthapuram",
    "cochin": "kochi",
    "bombay": "mumbai",
    "madras": "chennai",
    "calcutta": "kolkata",
    "new delhi": "delhi",
    "delhi ncr": "delhi",
    "ncr": "delhi",
}


@dataclass(frozen=True)
class CanonicalIdentity:
    canonical_key: str
    canonical_hash: str
    canonical_url: str
    external_key: str
    ats_provider: str
    source_rank_priority: int
    company_slug: str
    clean_title: str
    geo_bucket: str


def canonicalize_url(url: str | None) -> str:
    """Strip tracking query parameters, fragments, and standardize scheme/host."""
    if not url or not url.strip() or url.strip() == "#":
        return ""
    raw = url.strip().replace("arbeitnow.co.uk", "arbeitnow.com")
    parsed = urllib.parse.urlparse(raw)
    if not parsed.scheme or not parsed.netloc:
        return raw

    scheme = "https" if parsed.scheme.lower() in {"http", "https"} else parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    path = parsed.path.rstrip("/") or "/"

    kept_params = []
    for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False):
        kl = k.lower()
        if kl in TRACKING_PARAMS or any(kl.startswith(p) for p in TRACKING_PARAM_PREFIXES):
            continue
        kept_params.append((k, v))
    kept_params.sort(key=lambda kv: (kv[0], kv[1]))
    query = urllib.parse.urlencode(kept_params)

    return urllib.parse.urlunparse((scheme, netloc, path, "", query, ""))


def extract_external_key(canonical_url: str) -> tuple[str, str, int]:
    """
    Extract (ats_provider, external_key, rank_priority) from canonical URL.
    Higher rank_priority indicates a higher-quality direct application channel.
    """
    if not canonical_url:
        return "", "", 30
    u_low = canonical_url.lower()
    parsed = urllib.parse.urlparse(u_low)
    host = parsed.netloc
    path = parsed.path

    # Greenhouse: boards.greenhouse.io/<org>/jobs/<id> or job-boards.greenhouse.io/<org>/jobs/<id>
    m = re.search(r"(?:boards|job-boards)\.greenhouse\.io/([^/]+)/jobs/(\d+)", u_low)
    if m:
        return "Greenhouse", f"greenhouse:{m.group(1)}:{m.group(2)}", 100

    # Lever: jobs.lever.co/<org>/<uuid>
    m = re.search(r"jobs\.lever\.co/([^/]+)/([a-f0-9\-]{8,})", u_low)
    if m:
        return "Lever", f"lever:{m.group(1)}:{m.group(2)}", 100

    # Ashby: jobs.ashbyhq.com/<org>/<uuid>
    m = re.search(r"jobs\.ashbyhq\.com/([^/]+)/([a-f0-9\-]{8,})", u_low)
    if m:
        return "Ashby", f"ashby:{m.group(1)}:{m.group(2)}", 100

    # SmartRecruiters: jobs.smartrecruiters.com/<org>/<id>
    m = re.search(r"jobs\.smartrecruiters\.com/([^/]+)/([^/?#]+)", u_low)
    if m:
        return "SmartRecruiters", f"smartrecruiters:{m.group(1)}:{m.group(2)}", 95

    # Workable / BambooHR / Recruitee
    if "workable.com" in host:
        m = re.search(r"/j/([a-z0-9]+)", path)
        if m:
            return "Workable", f"workable:{m.group(1)}", 95
    if "bamboohr.com" in host:
        m = re.search(r"/careers/(\d+)", path)
        if m:
            return "BambooHR", f"bamboohr:{host.split('.')[0]}:{m.group(1)}", 95
    if "recruitee.com" in host:
        m = re.search(r"/o/([^/?#]+)", path)
        if m:
            return "Recruitee", f"recruitee:{host.split('.')[0]}:{m.group(1)}", 95
    if "myworkdayjobs.com" in host or "myworkdaysite.com" in host:
        slug = path.rstrip("/").split("/")[-1]
        return "Workday", f"workday:{host.split('.')[0]}:{slug}", 90

    # Internshala
    if "internshala.com" in host:
        m = re.search(r"(\d{6,})$", path)
        key = f"internshala:{m.group(1)}" if m else f"internshala:{path}"
        return "Internshala", key, 75

    # Wellfound
    if "wellfound.com" in host:
        return "Wellfound", f"wellfound:{path}", 75

    # LinkedIn Guest / Aggregator (lowest rank vs direct ATS)
    if "linkedin.com" in host:
        m = re.search(r"(\d{7,})(?:/)?$", path)
        key = f"linkedin:{m.group(1)}" if m else f"linkedin:{path}"
        return "LinkedIn", key, 40

    if "github.com" in host:
        return "GitHub", f"github:{path}", 60

    return "", "", 55


def normalize_company_slug(company: str | None) -> str:
    if not company:
        return "unknown"
    text = company.lower().strip()
    text = COMPANY_SUFFIX_RE.sub(" ", text)
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    tokens = [t for t in text.split() if t]
    slug = " ".join(tokens).strip()
    if not slug:
        slug = re.sub(r"[^a-z0-9]", "", company.lower())
    return COMPANY_ALIASES.get(slug, slug) or "unknown"


def normalize_title_tokens(title: str | None) -> str:
    if not title:
        return "unknown"
    text = title.lower().strip()
    text = TITLE_NOISE_RE.sub(" ", text)
    # Strip trailing "at <Company>" suffixes sometimes added by aggregators
    text = re.sub(r"\s+at\s+[a-z0-9\s.&\-]+$", "", text)
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    tokens = [t for t in text.split() if t not in {"the", "a", "an", "for", "and", "or", "in", "on"}]
    return " ".join(tokens).strip() or "unknown"


def normalize_geo_bucket(location: str | None, remote: bool = False) -> str:
    if not location:
        return "global:remote" if remote else "global:unspecified"
    loc = location.lower().strip()
    for alias, canon in CITY_CANONICAL_MAP.items():
        loc = re.sub(rf"\b{re.escape(alias)}\b", canon, loc)

    is_india = bool(
        re.search(r"\b(india|bengaluru|hyderabad|mumbai|pune|delhi|noida|gurugram|chennai|kolkata|ahmedabad|kochi)\b", loc)
        and "indiana" not in loc
        and "indianapolis" not in loc
    )
    is_rem = remote or any(k in loc for k in ("remote", "work from home", "wfh", "anywhere"))

    for city in ("bengaluru", "hyderabad", "mumbai", "pune", "delhi", "noida", "gurugram", "chennai", "kolkata"):
        if re.search(rf"\b{city}\b", loc):
            return f"india:{city}"
    if is_india:
        return "india:remote" if is_rem else "india:any"
    if is_rem:
        return "global:remote"
    first_part = re.sub(r"[^a-z0-9\s]", " ", loc.split(",")[0]).strip()
    return f"geo:{first_part[:24]}" if first_part else "global:unspecified"


def resolve_canonical_identity(
    company: str,
    title: str,
    location: str,
    remote: bool,
    apply_url: str | None,
    source_rank_override: int | None = None,
) -> CanonicalIdentity:
    """Resolve multi-stage canonical identity across tracking URLs and sources."""
    canon_url = canonicalize_url(apply_url)
    ats_provider, external_key, rank_prio = extract_external_key(canon_url)
    if source_rank_override is not None:
        rank_prio = source_rank_override

    company_slug = normalize_company_slug(company)
    clean_title = normalize_title_tokens(title)
    geo_bucket = normalize_geo_bucket(location, remote)

    # Composite key groups cross-source duplicates (e.g. LinkedIn + SimplifyJobs + Greenhouse)
    canonical_key = f"{company_slug}|{clean_title}|{geo_bucket}"
    canonical_hash = hashlib.sha256(canonical_key.encode("utf-8")).hexdigest()[:16]

    return CanonicalIdentity(
        canonical_key=canonical_key,
        canonical_hash=canonical_hash,
        canonical_url=canon_url,
        external_key=external_key,
        ats_provider=ats_provider,
        source_rank_priority=rank_prio,
        company_slug=company_slug,
        clean_title=clean_title,
        geo_bucket=geo_bucket,
    )
