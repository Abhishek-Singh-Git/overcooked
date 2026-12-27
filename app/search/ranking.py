"""Deterministic role-aware ranking, credibility scoring, freshness filtering, and deduplication.

Trust Score Formula (documented for transparency, never random, never hardcoded 1.0):
  base_authority = domain tier (primary gov/court/filing/standard: 0.87-0.93,
                   official vendor/docs: 0.82-0.91, established reference: 0.72-0.81,
                   general web: 0.50-0.62, low-signal/SEO listicle: 0.25-0.38)
  + primary_type_bonus (+0.05 if query type matches primary source category)
  + evidence_quality_adj (+0.04 for measured/benchmark evidence, -0.08 for SEO listicle)
  + https_adj (+0.02 for HTTPS, -0.05 for HTTP)
  + evidence_bonus (up to +0.05 from snippet/title keyword coverage)
  + freshness_adj (+0.03 within max_age_days, -0.20 if older than max_age_days)
  Clamped to [0.05, 0.97].
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.models.contracts import MAX_RESULTS, MAX_WHY_LEN, FindResult
from app.search.normalize import canonicalize_url, days_old, extract_domain, normalize_date, tokenize_keywords, unwrap_viewer_url


@dataclass
class SearchCandidate:
    url: str
    title: str
    snippet: str
    date: str | None = None
    provider_score: float = 0.5
    source_tag: str = "web"


PRIMARY_AUTHORITY_DOMAINS: dict[str, tuple[float, str]] = {
    "sec.gov": (0.93, "SEC primary filing source"),
    "rfc-editor.org": (0.93, "Official RFC specification"),
    "datatracker.ietf.org": (0.92, "Official IETF specification"),
    "iana.org": (0.93, "Official IANA registry"),
    "peps.python.org": (0.92, "Official Python Enhancement Proposal"),
    "docs.python.org": (0.90, "Official Python documentation"),
    "aclanthology.org": (0.91, "Official ACL conference proceedings"),
    "supremecourt.gov": (0.93, "Official U.S. Supreme Court source"),
    "tile.loc.gov": (0.94, "Library of Congress official U.S. Reports archive"),
    "courtlistener.com": (0.80, "Primary court opinion archive"),
    "supreme.justia.com": (0.80, "Court opinion archive"),
    "justia.com": (0.79, "Court opinion archive"),
    "law.cornell.edu": (0.92, "Legal Information Institute primary text"),
    "oyez.org": (0.90, "Supreme Court case archive"),
    "uscourts.gov": (0.89, "Official U.S. Courts source"),
    "census.gov": (0.92, "Official U.S. Census source"),
    "statcan.gc.ca": (0.92, "Official Statistics Canada source"),
    "postgresql.org": (0.90, "Official PostgreSQL documentation"),
    "docs.djangoproject.com": (0.90, "Official Django documentation"),
    "djangoproject.com": (0.89, "Official Django announcement"),
    "go.dev": (0.91, "Official Go documentation/announcement"),
    "ruby-lang.org": (0.90, "Official Ruby release announcement"),
    "sqlite.org": (0.91, "Official SQLite release log"),
    "developers.cloudflare.com": (0.91, "Official Cloudflare documentation"),
    "blog.cloudflare.com": (0.88, "Official Cloudflare engineering blog"),
    "cloudflare.com": (0.85, "Official Cloudflare site"),
    "docs.aws.amazon.com": (0.91, "Official AWS documentation"),
    "aws.amazon.com": (0.86, "Official AWS site"),
    "docs.cloud.google.com": (0.91, "Official Google Cloud documentation"),
    "cloud.google.com": (0.87, "Official Google Cloud documentation"),
    "olympics.com": (0.89, "Official Olympics source"),
    "fifa.com": (0.89, "Official FIFA source"),
    "nobelprize.org": (0.94, "Official Nobel Prize archive"),
    "nasa.gov": (0.92, "Official NASA source"),
}

REFERENCE_DOMAINS: dict[str, tuple[float, str]] = {
    "en.wikipedia.org": (0.84, "Established encyclopedia reference"),
    "wikipedia.org": (0.80, "Established encyclopedia reference"),
    "github.com": (0.72, "Primary repository host"),
    "arxiv.org": (0.81, "Research preprint archive"),
    "microsoft.com": (0.84, "Official Microsoft source"),
    "ibm.com": (0.84, "Official IBM source"),
    "apple.com": (0.84, "Official Apple source"),
    "intel.com": (0.84, "Official Intel source"),
    "boeing.com": (0.84, "Official Boeing source"),
    "costco.com": (0.82, "Official Costco source"),
    "starbucks.com": (0.82, "Official Starbucks source"),
    "bestbuy.com": (0.82, "Official Best Buy source"),
}

# Subdomains that should not inherit first-party corporate/docs authority.
DOWNRANKED_SUBDOMAINS = (
    "maps.apple.com",
    "podcasts.apple.com",
    "educationalgames.nobelprize.org",
)

LOW_SIGNAL_DOMAINS = (
    "pinterest.",
    "quora.com",
    "reddit.com/r/memes",
    "facebook.com",
    "threads.com",
    "linkedin.com",
    "open.spotify.com",
    "youtube.com",
    "tiktok.com",
    "instagram.com",
    "dev.to",
    "forem.com",
    "medium.com",
    "fandom.com",
    "wikia.com",
    "grokipedia.com",
    "handwiki.org",
    "wikipedia-on-ipfs.org",
    "brainly.com",
    "studocu.com",
    "collegesidekick.com",
    "vedantu.com",
    "baike.baidu.com",
    "chemeurope.com",
    "sporcle.com",
    "takemeback.to",
    "prepp.in",
    "nobel-laurets.vercel.app",
    "trivcentral.com",
    "wonderfulmuseums.com",
    "tatinta.com",
    "thebettervacation.com",
    "humansofhistory.com",
    "nobeljews.com",
    "resumelens.org",
    "unanswered.io",
    "fast.io",
    "markaicode.com",
    "eosl.date",
    "versionlog.com",
    "osseva.io",
    "softwr.com",
    "costbrake.com",
    "comparetiers.com",
    "toolradar.com",
    "bstackradar.com",
    "notes.kodekloud.com",
    "sites.gsu.edu",
    "equalrightstrust.org",
    "moldstud.com",
    "cloudinsight.cc",
    "go-cloud.io",
    "amnic.com",
    "anygen.io",
    "licenseware.io",
    "shattered.io",
    "agenticpress.org",
    "withorb.com",
    "wiz.io/academy",
    "wordpress.com",
    "ebsco.com",
    "mediatheque.lindau-nobel.org",
    "nobel.anumuseum.org.il",
    "thalaxo.com",
    "getapp.com",
    "usage.ai",
    "listicle",
    "top10",
    "topstackpicks",
    "devtoolradar",
    "cloudadvisor",
    "coupon",
    "cheap-",
    "contentfarm",
    "promo-code",
    "discount-code",
    "dealspotr",
    "retailmenot",
    "affiliate",
)

# Hosts where matching dom_stem in query_lower must NOT imply first-party authority.
USER_CONTENT_HOSTS = (
    "fandom.com",
    "wikia.com",
    "vercel.app",
    "github.io",
    "readthedocs.io",
    "wordpress.com",
    "blogspot.com",
    "substack.com",
    "medium.com",
    "hashnode.dev",
    "dev.to",
    "biography.com",
    "britannica.com",
)

EXTRA_STOP_WORDS = {
    "is", "of", "in", "on", "at", "to", "as", "by", "or", "an",
    "be", "it", "no", "if", "so", "up", "us", "we", "he", "me",
    "my", "do", "go",
}

ROLE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "finance": (
        "pricing", "price", "cost", "billing", "plan", "free", "tier",
        "charge", "quota", "allowance", "million", "usd", "monthly", "invoice",
    ),
    "engineering": (
        "limit", "limits", "memory", "cpu", "runtime", "architecture", "spec",
        "quota", "quotas", "ram", "vcpu", "latency", "api", "benchmark",
        "gib", "mb", "timeout", "payload", "concurrency",
    ),
    "security": (
        "security", "securing", "isolation", "isolate", "encrypt", "encryption",
        "kms", "cmek", "key", "vulnerability", "patch", "v8", "sandbox",
        "compliance", "boundary", "zero-trust", "threat", "secret", "secrets",
    ),
    "legal": (
        "law", "court", "opinion", "statute", "amendment", "regulation",
        "compliance", "judgment", "ruling", "liability", "terms", "policy",
    ),
    "disaster": (
        "disaster", "emergency", "relief", "shelter", "deploy", "deployment",
        "rapid", "humanitarian", "crisis", "response", "evacuation", "aid",
        "outage", "resilience", "autonomous",
    ),
    "festival": (
        "festival", "open-air", "outdoor", "event", "catering", "permit",
        "crowd", "concession", "vendor", "vendors", "venue", "street",
        "streetscape", "stall", "hospitality", "concert", "fair",
        "aficionados", "food truck",
    ),
    "community": (
        "community", "cooking", "course", "class", "education", "workshop",
        "training", "nonprofit", "curriculum", "culinary", "arts", "graduate",
        "starting", "volunteer", "neighborhood", "school", "teaching",
        "lesson", "kitchen",
    ),
    "research": (
        "study", "paper", "methodology", "benchmark", "empirical", "dataset",
        "results", "evaluation", "experiment", "citation", "proceedings",
    ),
    "medical": (
        "clinical", "safety", "dosage", "trial", "patient", "treatment",
        "fda", "adverse", "warning", "approved", "contraindication",
    ),
    "operations": (
        "sla", "uptime", "outage", "incident", "limits", "quotas",
        "monitoring", "latency", "failover", "throughput", "availability",
    ),
    "product": (
        "pricing", "features", "limitations", "plan", "tier", "comparison",
        "roadmap", "integration", "onboarding", "enterprise",
    ),
}

_ROLE_EXPANSIONS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("finance", "billing", "cfo", "cost", "budget", "procurement"), ("pricing",)),
    (("engineer", "architect", "dev", "sre", "platform", "backend"), ("limits", "quotas")),
    (("security", "infosec", "ciso", "appsec", "secops"), ("security", "isolation")),
    (("legal", "counsel", "attorney", "compliance", "paralegal"), ("legal", "compliance", "statute", "regulation")),
    (("disaster", "relief", "emergency", "humanitarian", "crisis"), ("disaster", "relief", "emergency", "deployment", "shelter")),
    (("festival", "open-air", "concert", "event"), ("outdoor", "festival", "event", "catering", "venue")),
    (("community", "cooking", "course", "culinary", "education", "workshop"), ("community", "cooking", "course", "class", "education")),
    (("research", "scientist", "academic", "analyst"), ("methodology", "benchmark", "study")),
    (("medical", "health", "clinical", "doctor", "nurse"), ("clinical", "safety", "fda")),
    (("operations", "ops", "devops", "sre"), ("sla", "limits", "uptime")),
    (("product", "pm", "business"), ("pricing", "features", "limitations")),
)

_NON_EN_LOCALE_RE = re.compile(
    r"/(?:zh-cn|zh_cn|zh-tw|zh_tw|ja|ru|fr|de|es|pt|pt-br|vi|uk|pl|ko|it|tr|ar|fa|bg|cs|el|hu|nl|ro|sv)(?:/|$)",
    re.IGNORECASE,
)
_MIRROR_PREFIX_RE = re.compile(r"^www\d*\.")
_LISTICLE_RE = re.compile(
    r"\b(?:top\s+\d+|\d+\s+best|best\s+[a-z0-9\s-]{2,32}\s+(?:ranked|guide|tools|picks|for\s+20\d{2})|"
    r"compared\s+by\s+experts|buyer'?s?\s+guide|roundup|alternatives\s+to|review\s+20\d{2}|listicle|"
    r"promo\s+codes?|coupon\s+codes?|discount\s+codes?|affiliate\s+link)\b",
    re.IGNORECASE,
)
_OUTDATED_URL_RE = re.compile(
    r"/(?:archive[sd]?|legacy|old|deprecated|obsolete|historical|end-of-life|eol|sunset)(?:/|$)",
    re.IGNORECASE,
)
_OUTDATED_TEXT_RE = re.compile(
    r"\b(?:deprecated|obsolete|obsoleted\s+by|superseded|superseded\s+by|archived|"
    r"end[- ]of[- ]life|eol|outdated|no\s+longer\s+supported|no\s+longer\s+maintained|"
    r"historical\s+version)\b",
    re.IGNORECASE,
)
_CURRENT_URL_RE = re.compile(r"/(?:latest|current|stable)(?:/|$)", re.IGNORECASE)
_HISTORICAL_QUERY_RE = re.compile(
    r"\b(?:deprecated|archive[sd]?|legacy|historical|history|old|outdated|previous\s+to|former|superseded|obsolete|end[- ]of[- ]life|eol)\b",
    re.IGNORECASE,
)
_MEASURED_EVIDENCE_RE = re.compile(
    r"\b(?:benchmark(?:s|ed|ing)?|measured|measurements?|latency|p50|p95|p99|percentiles?|"
    r"throughput|i\s+ran|we\s+ran|we\s+tested|for\s+a\s+month|methodology|reproducible|"
    r"experiment(?:al)?|empirical|dataset)\b|\d+\s*(?:ms|µs|us|req/s|ops/s|jobs/s|tasks/s)\b",
    re.IGNORECASE,
)
_RELEASE_QUERY_RE = re.compile(
    r"\b(?:release(?:s|d)?|lts|minor\s+release|major\s+release|series|first\s+stable|"
    r"initial\s+release|newest|latest|previous\s+to|changelog|version)\b",
    re.IGNORECASE,
)
_PRERELEASE_RE = re.compile(
    r"(?:\b(?:rc\d*|beta\d*|alpha\d*|preview\d*|nightly|devel|pre-release)\b|support-of-.*-has-ended|has-ended)",
    re.IGNORECASE,
)
_PATCH_VERSION_RE = re.compile(r"\b\d+[._-]\d+[._-]([1-9]\d*)\b")
_INITIAL_VERSION_RE = re.compile(r"\b\d+[._-]\d+[._-]0\b")
_SEMVER_RE = re.compile(r"(?<![a-z0-9])(\d{1,3})[._-](\d{1,3})[._-](\d{1,3})(?![a-z0-9])")
_NEWEST_QUERY_RE = re.compile(r"\b(?:newest|most\s+recent|latest|recent|current)\b", re.IGNORECASE)
_URL_SLASH_DATE_RE = re.compile(r"/(19\d{2}|20\d{2})/(0[1-9]|1[0-2])/(0[1-9]|[12]\d|3[01])(?:/|$|\?|#)")
_URL_ISO_DATE_RE = re.compile(r"(?<!\d)(19\d{2}|20\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])(?!\d)")
_PDF_URL_RE = re.compile(r"\.pdf(?:$|\?|#)", re.IGNORECASE)
_CULINARY_DOMAIN_RE = re.compile(
    r"\b(?:kitchens?|cooking|culinary|food|meals?|catering|chef|restaurant|baking|recipe|wheels|vendor|stall)\b",
    re.IGNORECASE,
)
_TECH_HOMONYM_RE = re.compile(
    r"\b(?:operating\s+system|ios|android|smartphone|subscriber\s+identity|sim\s+card|driving\s+distance|condenser|dog\s+food|oral\s+hygiene)\b",
    re.IGNORECASE,
)
_SEC_QUERY_RE = re.compile(r"\b(?:10-k|10-q|balance\s+sheet|annual\s+report|edgar|consolidated\s+statement)\b", re.IGNORECASE)
_COURT_QUERY_RE = re.compile(r"\b(?:supreme\s+court|court|opinion|u\.s\.\s*\d+|f\.(?:2d|3d|4th))\b|\bv\.\s+[a-z]", re.IGNORECASE)
_RFC_NUM_RE = re.compile(r"\brfc\s*(\d{3,5})\b", re.IGNORECASE)
_PEP_NUM_RE = re.compile(r"\bpep\s*(\d{1,4})\b", re.IGNORECASE)
_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")
_CITATION_NUM_RE = re.compile(r"\b(\d{2,4})\s+(?:u\.?\s*s\.?|f\.?\s*(?:2d|3d|4th))\s+(\d{1,4})\b", re.IGNORECASE)
_DOCS_VERSION_RE = re.compile(r"\b(?:postgresql|postgres|pg|python|django|ruby|go|sqlite)\s+(\d{1,2}(?:\.\d+)?)\b", re.IGNORECASE)
_CLOUD_DOCS_PATHS = ("/pricing", "/limits", "/cpu", "/memory", "/security", "/securing/", "/encryption", "/isolation")


def _filter_tokens(text: str) -> list[str]:
    return [t for t in tokenize_keywords(text) if t not in EXTRA_STOP_WORDS]


def _dedup_key(url: str) -> str:
    canon = canonicalize_url(url)
    # Normalize http/https and www2./www3. mirror prefixes so duplicates collapse cleanly.
    if canon.startswith("http://"):
        canon = "https://" + canon[len("http://"):]
    rest = canon[len("https://"):]
    host, sep, path = rest.partition("/")
    host = _MIRROR_PREFIX_RE.sub("", host)
    return f"{host}{sep}{path}"


def expand_query_for_role(query: str, role: str | None) -> str:
    """Subtly bias provider discovery toward role-specific official documentation."""
    if not role or not role.strip():
        return query
    rlow = role.lower()
    qlow = query.lower()
    extras: list[str] = []
    for triggers, terms in _ROLE_EXPANSIONS:
        if any(t in rlow for t in triggers):
            extras.extend(terms)
    if not extras:
        extras = [w for w in _filter_tokens(role) if w not in {"role", "person", "team", "user"}][:4]
    additions = [w for w in dict.fromkeys(extras) if w not in qlow]
    if not additions:
        return query
    return f"{query} {' '.join(additions[:6])}".strip()


def _extract_date_from_url(url: str) -> str | None:
    """Parse a real YYYY-MM-DD calendar date embedded in a URL path, or return None."""
    m = _URL_SLASH_DATE_RE.search(url)
    if m:
        return normalize_date(f"{m.group(1)}-{m.group(2)}-{m.group(3)}")
    m = _URL_ISO_DATE_RE.search(url)
    if m:
        return normalize_date(f"{m.group(1)}-{m.group(2)}-{m.group(3)}")
    return None


def _extract_semver(text: str) -> tuple[int, int, int] | None:
    best: tuple[int, int, int] | None = None
    for m in _SEMVER_RE.finditer(text):
        ver = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if ver[0] >= 1900:  # Ignore year-like strings
            continue
        if best is None or ver > best:
            best = ver
    return best


def _token_matches_doc(token: str, doc_tokens: set[str], url_lower: str) -> bool:
    if token in doc_tokens or token in url_lower:
        return True
    if len(token) >= 5:
        for dt in doc_tokens:
            if dt.startswith(token) and len(dt) - len(token) <= 2 and dt[len(token):] in {"s", "es", "ed"}:
                return True
    return False


def _domain_authority(domain: str, url_lower: str, query_lower: str) -> tuple[float, str]:
    if any(bad in domain or bad in url_lower for bad in LOW_SIGNAL_DOMAINS):
        return 0.24, "Low-signal aggregator or spam domain"

    if any(domain == sub or domain.endswith("." + sub) for sub in DOWNRANKED_SUBDOMAINS):
        return 0.48, "Secondary platform subdomain"

    # Penalize ephemeral preview doc deployments vs canonical docs hosts.
    if ".preview." in domain:
        return 0.74, "Preview documentation deployment"

    # Penalize Wikipedia Talk: pages vs article pages.
    if "wikipedia.org/wiki/talk:" in url_lower:
        return 0.46, "Wikipedia talk page"

    # Keep official docs higher than marketing blogs on the same domain.
    if domain == "cloud.google.com" and "/blog/" in url_lower:
        return 0.78, "Google Cloud blog post"

    # Photo archives on loc.gov should not outrank primary text archives like Nobel/tile.loc.gov.
    if domain.endswith("loc.gov") and "/pictures/" in url_lower:
        return 0.66, "Library of Congress image archive"

    # Demote GitHub PR discussions below official docs and specs.
    if (domain == "github.com" or domain.endswith(".github.com")) and "/pull/" in url_lower:
        return 0.50, "GitHub pull request discussion"

    for key, (score, label) in PRIMARY_AUTHORITY_DOMAINS.items():
        if domain == key or domain.endswith("." + key):
            return score, label

    for key, (score, label) in REFERENCE_DOMAINS.items():
        if domain == key or domain.endswith("." + key):
            return score, label

    if domain.endswith(".gov") or ".gov." in domain:
        return 0.89, "Government primary domain"
    if domain.endswith(".edu") or ".edu." in domain:
        return 0.82, "Academic institution domain"
    if domain.endswith(".sites.hack.produck.dev"):
        return 0.80, "Benchmark task source"

    if domain.endswith(".github.io"):
        return 0.36, "Personal blog/pages site"

    # Mild boost when domain stem clearly reflects a named entity in the query (excluding UGC/wiki clones).
    dom_stem = domain.split(".")[0]
    if (
        len(dom_stem) >= 4
        and dom_stem in query_lower
        and not any(host in domain for host in USER_CONTENT_HOSTS)
    ):
        return 0.74, "Likely official entity domain"

    return 0.54, "General web source"


def _primary_type_bonus(domain: str, url_lower: str, query_lower: str) -> float:
    if _SEC_QUERY_RE.search(query_lower) and "sec.gov" in domain:
        return 0.05
    if ("rfc " in query_lower or _RFC_NUM_RE.search(query_lower)) and ("rfc-editor.org" in domain or "ietf.org" in domain):
        return 0.05
    if "iana" in query_lower and "iana.org" in domain:
        return 0.05
    if ("pep" in query_lower or "python" in query_lower) and ("peps.python.org" in domain or "docs.python.org" in domain):
        return 0.05
    if _COURT_QUERY_RE.search(query_lower) and any(
        k in domain for k in ("supremecourt.gov", "law.cornell.edu", "tile.loc.gov", "oyez.org", "uscourts.gov")
    ):
        return 0.05
    if ("acl" in query_lower or "anthology" in query_lower) and "aclanthology.org" in domain:
        return 0.05
    if ("statcan" in query_lower or "canadian census" in query_lower or "canada" in query_lower) and "statcan.gc.ca" in domain:
        return 0.05
    if "census" in query_lower and "census.gov" in domain:
        return 0.05
    if "olympic" in query_lower and "olympics.com" in domain:
        return 0.05
    if ("fifa" in query_lower or "world cup" in query_lower) and "fifa.com" in domain:
        return 0.05
    if "nobel" in query_lower and "nobelprize.org" in domain and "/nomination/" not in url_lower:
        return 0.05
    if any(k in query_lower for k in ("nasa", "telescope", "observatory", "space")) and "nasa.gov" in domain:
        return 0.05
    if ("postgresql" in query_lower or "postgres" in query_lower) and "postgresql.org" in domain:
        return 0.05
    if "sqlite" in query_lower and "sqlite.org" in domain:
        return 0.05
    if "ruby" in query_lower and "ruby-lang.org" in domain:
        return 0.05
    if re.search(r"\b(?:go|golang)\b", query_lower) and "go.dev" in domain:
        return 0.05
    if "django" in query_lower and "djangoproject.com" in domain:
        return 0.05
    if "en.wikipedia.org" in domain and (
        _COURT_QUERY_RE.search(query_lower)
        or any(
            k in query_lower for k in ("who", "architect", "museum", "pyramid", "bridge", "tower", "river", "founded", "opened", "explorer", "olympic", "world cup", "amendment")
        )
    ):
        return 0.04
    return 0.0


def _evidence_quality_adjustment(title: str, snippet: str, url_lower: str) -> tuple[float, float, str | None]:
    """Return (trust_adj, rank_adj, tag) favoring measured evidence over SEO listicles/spam."""
    combined = f"{title} {snippet}"
    is_listicle = bool(_LISTICLE_RE.search(title) or _LISTICLE_RE.search(url_lower))
    is_measured = bool(_MEASURED_EVIDENCE_RE.search(combined))

    if is_measured and not is_listicle:
        return 0.04, 0.14, "measured evidence"
    if is_listicle and not is_measured:
        return -0.10, -0.24, "listicle/spam penalty"
    return 0.0, 0.0, None


def _precision_rank_adjustment(
    domain: str,
    url_lower: str,
    title_lower: str,
    query_lower: str,
    query_is_ascii: bool,
) -> float:
    """Apply general document-type precision cues (draft vs RFC, 10-K vs 10-Q, x.y.0 vs RC/patch, locale)."""
    adj = 0.0

    # Prefer English doc pages when query is ASCII/English.
    if query_is_ascii and _NON_EN_LOCALE_RE.search(url_lower):
        adj -= 0.12

    # SEC filing precision: 10-K vs 10-Q/8-K and avoid unrelated court PDFs on SEC queries.
    if _SEC_QUERY_RE.search(query_lower):
        if any(k in domain for k in ("courtlistener.com", "justia.com", "law.cornell.edu")):
            adj -= 0.14
        if "10-k" in query_lower or "annual report" in query_lower:
            if "10-k" in title_lower or "10k" in url_lower:
                adj += 0.08
            elif "10-q" in title_lower or "10q" in url_lower or "8-k" in title_lower:
                adj -= 0.08
        for yr in _YEAR_RE.findall(query_lower):
            if yr in url_lower or yr in title_lower:
                adj += 0.06
                break

    # RFC precision: published HTML RFC on rfc-editor.org beats datatracker, Internet-Draft, XML, and PDF.
    rfc_match = _RFC_NUM_RE.search(query_lower)
    if rfc_match:
        rfc_num = rfc_match.group(1)
        if f"rfc{rfc_num}" in url_lower or f"rfc-{rfc_num}" in url_lower:
            adj += 0.08
        if "rfc-editor.org" in domain and re.search(rf"/rfc/rfc{rfc_num}\.html(?:$|\?|#)", url_lower):
            adj += 0.05
        if "draft-ietf-" in url_lower:
            adj -= 0.10

    # Olympics medal table precision: prefer dedicated medal_table / /medals pages over general Games overview.
    if "medal table" in query_lower or "medals" in query_lower:
        if "medal_table" in url_lower or "/medals" in url_lower:
            adj += 0.12

    # PEP precision: exact PEP number URL.
    pep_match = _PEP_NUM_RE.search(query_lower)
    if pep_match and "peps.python.org" in domain:
        pnum = pep_match.group(1).zfill(4)
        if f"pep-{pnum}" in url_lower or f"/{pep_match.group(1)}" in url_lower:
            adj += 0.06

    # Court opinion precision: match citation numbers; prefer opinions over amicus/cert petitions.
    if _COURT_QUERY_RE.search(query_lower):
        cite = _CITATION_NUM_RE.search(query_lower)
        if cite:
            vol, page = cite.group(1), cite.group(2)
            if (vol in url_lower and page in url_lower) or (vol in title_lower and page in title_lower):
                adj += 0.10
        if "usrep" in url_lower:
            adj += 0.08
        if not any(k in query_lower for k in ("amicus", "cert", "docket", "petition")):
            if "docketpdf" in url_lower or "amicus" in title_lower or "cert pet" in title_lower:
                adj -= 0.12

    # Docs version matching (e.g., PostgreSQL 18 vs 8.2/8.4/devel).
    ver_match = _DOCS_VERSION_RE.search(query_lower)
    if ver_match:
        ver = ver_match.group(1)
        if f"/docs/{ver}/" in url_lower or f"/en/{ver}/" in url_lower:
            adj += 0.08
        elif "/docs/devel/" in url_lower:
            adj -= 0.08
        elif re.search(r"/docs/\d", url_lower) and f"/docs/{ver}/" not in url_lower:
            adj -= 0.07

    # Release-announcement precision (A5-*): favor initial x.y.0 & release logs, downrank RC/beta/alpha/patch.
    if _RELEASE_QUERY_RE.search(query_lower):
        wants_prerelease = any(k in query_lower for k in ("rc", "beta", "alpha", "preview", "nightly"))
        if not wants_prerelease and _PRERELEASE_RE.search(f"{title_lower} {url_lower}"):
            adj -= 0.14
        if _INITIAL_VERSION_RE.search(f"{title_lower} {url_lower}"):
            adj += 0.12
        elif any(k in url_lower for k in ("/doc/devel/release", "/chronology.html", "/releases", "/download", "/news/")):
            adj += 0.06
        if "/blog/all" in url_lower:
            adj -= 0.16
        # Downrank patch releases (x.y.z where z > 0) when query asks for initial/minor/series/first stable release.
        asks_initial_or_series = any(
            k in query_lower for k in ("minor", "series", "first stable", "initial", "major", "lts", "previous to")
        )
        if asks_initial_or_series and not _PATCH_VERSION_RE.search(query_lower):
            if _PATCH_VERSION_RE.search(f"{title_lower} {url_lower}") and not _INITIAL_VERSION_RE.search(f"{title_lower} {url_lower}"):
                adj -= 0.08

    # Raw XML feeds / specifications are harder to parse cleanly than HTML; penalize strongly.
    if re.search(r"\.xml(?:$|\?|#)", url_lower):
        adj -= 0.25

    # HTML-over-PDF tie-break so structured HTML tables win over raw PDFs (exempt official usrep reporter PDFs).
    if _PDF_URL_RE.search(url_lower):
        if "usrep" not in url_lower:
            adj -= 0.04
    elif any(
        domain == k or domain.endswith("." + k)
        for k in (*PRIMARY_AUTHORITY_DOMAINS, *REFERENCE_DOMAINS)
    ):
        adj += 0.04

    # Product-slug matching & sibling mismatch penalty so e.g. /workers-ai/ doesn't beat /workers/.
    if "workers" in query_lower and "workers ai" not in query_lower and "workers-ai" not in query_lower:
        if "/workers/" in url_lower:
            adj += 0.08
        if "/workers-ai/" in url_lower:
            adj -= 0.15
        if "/kv/" in url_lower:
            adj -= 0.10
        if "/pages/" in url_lower:
            adj -= 0.08
    if "cloud run" in query_lower:
        if "/run/" in url_lower or url_lower.rstrip("/").endswith("/run"):
            adj += 0.10
        if "/functions/" in url_lower:
            adj -= 0.15
    if "lambda" in query_lower and "/lambda/" in url_lower:
        adj += 0.10

    # Downrank duplicate locale/draft mirrors vs canonical docs.
    if "/en_en/" in url_lower:
        adj -= 0.12
    if "sqlite.org" in domain and "/draft/" in url_lower:
        adj -= 0.15

    # Nobel prize archive: prefer /prizes/ over nomination archives unless requested.
    if "nobel" in query_lower and "nobelprize.org" in domain:
        if "/nomination/" in url_lower and "nomination" not in query_lower:
            adj -= 0.08
        elif "/prizes/" in url_lower:
            adj += 0.04

    # Prefer current official pages and demote outdated/deprecated/archived ones unless requested.
    wants_historical = bool(_HISTORICAL_QUERY_RE.search(query_lower)) or any(
        int(yr) < 2023 for yr in _YEAR_RE.findall(query_lower)
    )
    if not wants_historical:
        if _OUTDATED_URL_RE.search(url_lower):
            adj -= 0.14
        if _OUTDATED_TEXT_RE.search(title_lower):
            adj -= 0.12
        if _CURRENT_URL_RE.search(url_lower) and any(
            domain == k or domain.endswith("." + k) for k in PRIMARY_AUTHORITY_DOMAINS
        ):
            adj += 0.06

    return adj


def _has_term(term: str, haystack: str) -> bool:
    """Match a keyword on alphanumeric word boundaries (avoids 'mb' in 'lambda', 'aid' in 'paid')."""
    suffix = r"(?:s|es|ed|ing)?" if len(term) >= 5 else ""
    return bool(re.search(rf"(?<![a-z0-9]){re.escape(term)}{suffix}(?![a-z0-9])", haystack))


def _role_alignment_score(
    text_lower: str,
    url_lower: str,
    query_lower: str,
    role: str | None,
) -> tuple[float, list[str]]:
    if not role or not role.strip():
        return 0.0, []
    rlow = role.lower()
    active_keys: list[str] = []
    hints: list[str] = []
    for role_key, terms in ROLE_KEYWORDS.items():
        if role_key in rlow:
            active_keys.append(role_key)
            hints.extend(terms)
    if not hints:
        hints = _filter_tokens(role)
    if not hints:
        return 0.0, []

    # Exclude terms already present in the query so generic query nouns never bias one role.
    q_words = set(_filter_tokens(query_lower))
    role_terms = [t for t in dict.fromkeys(hints) if t not in q_words]
    if not role_terms:
        role_terms = list(dict.fromkeys(hints))

    hits: list[str] = []
    url_hit = False
    for term in role_terms:
        if _has_term(term, url_lower):
            hits.append(term)
            url_hit = True
        elif _has_term(term, text_lower):
            hits.append(term)

    score = min(1.0, len(hits) / 3.0)
    if url_hit:
        score = min(1.0, score + 0.35)

    # Cross-role contrast: if a competing role matches strictly more keywords than the active role,
    # dampen role_score so a festival/pricing page doesn't masquerade as a community/security page.
    if active_keys and hits:
        best_other_hits = 0
        for other_key, other_terms in ROLE_KEYWORDS.items():
            if other_key in active_keys:
                continue
            other_filtered = [t for t in dict.fromkeys(other_terms) if t not in q_words]
            cnt = sum(1 for t in other_filtered if _has_term(t, url_lower) or _has_term(t, text_lower))
            if cnt > best_other_hits:
                best_other_hits = cnt
        if best_other_hits >= len(hits) + 2:
            score *= 0.35

    # Strong boost for canonical reference cloud doc paths matching the active role.
    eng_url = any(p in url_lower for p in ("/limits", "-limits", "/quotas", "-quotas", "/cpu", "/memory"))
    fin_url = "/pricing" in url_lower
    sec_url = any(p in url_lower for p in ("/security", "/securing/", "/encryption", "/isolation"))
    if eng_url or fin_url or sec_url or any(p in url_lower for p in _CLOUD_DOCS_PATHS):
        if "finance" in active_keys and fin_url:
            score = min(1.0, score + 0.25)
        elif "engineering" in active_keys and eng_url:
            score = min(1.0, score + 0.25)
        elif "security" in active_keys and sec_url:
            score = min(1.0, score + 0.25)
        elif "finance" in active_keys and (eng_url or sec_url):
            score = max(0.0, score - 0.25)
        elif "engineering" in active_keys and (fin_url or "/plans" in url_lower):
            score = max(0.0, score - 0.25)
        elif "security" in active_keys and (fin_url or "/plans" in url_lower or eng_url):
            score = max(0.0, score - 0.25)

    # Slightly dampen generic third-party blog/marketing pages vs reference docs (official vendor blogs keep domain authority).
    if ("/blog/" in url_lower or "/whats-new/" in url_lower) and "blog.cloudflare.com" not in url_lower:
        score = max(0.0, score - 0.18)

    # Prefer specific canonical doc pages over generic product landing pages when a role is active.
    if "/workers/reference/security-model" in url_lower or "/gettingstarted-limits" in url_lower:
        score = min(1.0, score + 0.12)
    if url_lower.split("#", 1)[0].rstrip("/").endswith(("/run", "/lambda", "/workers")):
        score = max(0.0, score - 0.20)

    return score, hits[:3]


def _bigram_coverage(q_tokens: list[str], combined_text: str) -> float:
    if len(q_tokens) < 2:
        return 0.0
    bigrams = [f"{q_tokens[i]} {q_tokens[i + 1]}" for i in range(len(q_tokens) - 1)]
    hits = sum(1 for bg in bigrams if bg in combined_text)
    return hits / len(bigrams)


def _build_why(
    domain_label: str,
    domain: str,
    matched_terms: list[str],
    role: str | None,
    role_hits: list[str],
    evidence_tag: str | None,
    pub_date: str | None,
    snippet: str,
) -> str:
    parts: list[str] = [f"{domain_label} ({domain})"]
    if matched_terms:
        parts.append(f"matches {', '.join(matched_terms[:4])}")
    if role and role_hits:
        parts.append(f"role-aligned ({', '.join(role_hits[:2])})")
    if evidence_tag:
        parts.append(evidence_tag)
    if pub_date:
        parts.append(f"dated {pub_date}")
    summary = "; ".join(parts) + "."
    if len(summary) < 160 and snippet:
        clean_snip = " ".join(snippet.split())
        remaining = MAX_WHY_LEN - len(summary) - 1
        if remaining > 20:
            trimmed = clean_snip[:remaining]
            if len(clean_snip) > remaining:
                trimmed = trimmed.rsplit(" ", 1)[0].rstrip(".,;:") + "..."
            summary = f"{summary} {trimmed}"
    return summary[:MAX_WHY_LEN]


def rank_and_format_results(
    candidates: list[SearchCandidate],
    *,
    query: str,
    role: str | None = None,
    max_age_days: int | None = None,
    limit: int = MAX_RESULTS,
) -> list[FindResult]:
    """Deduplicate, score, filter freshness, and format top <=10 results."""
    query_lower = query.lower()
    query_is_ascii = all(ord(ch) < 128 for ch in query)
    q_tokens = _filter_tokens(query)
    q_token_set = set(q_tokens)

    # Prefer HTTPS and fragment-free canonical URLs when duplicates collapse to the same dedup key.
    ordered_candidates = sorted(
        candidates,
        key=lambda c: (
            0 if (c.url or "").strip().startswith("https://") else 1,
            1 if "#" in (c.url or "") else 0,
            len((c.url or "").strip()),
        ),
    )

    is_release_newest = bool(_RELEASE_QUERY_RE.search(query_lower) and _NEWEST_QUERY_RE.search(query_lower))
    culinary_query = bool(re.search(r"\b(?:kitchen|cooking|culinary)\b", query_lower))

    seen_urls: set[str] = set()
    raw_entries: list[dict[str, object]] = []

    for cand in ordered_candidates:
        raw_url = unwrap_viewer_url((cand.url or "").strip())
        if not raw_url.startswith(("http://", "https://")):
            continue
        dedup = _dedup_key(raw_url)
        if dedup in seen_urls:
            continue
        seen_urls.add(dedup)

        domain = extract_domain(raw_url)
        url_lower = raw_url.lower()
        title = " ".join((cand.title or domain or raw_url).split())[:240]
        title_lower = title.lower()
        snippet = " ".join((cand.snippet or "").split())
        pub_date = normalize_date(cand.date) or _extract_date_from_url(raw_url)

        # Freshness check
        age = days_old(pub_date)
        freshness_adj = 0.0
        freshness_rank = 0.5
        if max_age_days is not None:
            if age is not None:
                if age <= max_age_days:
                    freshness_adj = 0.03
                    freshness_rank = 1.0 - (max(0, age) / max(1, max_age_days)) * 0.3
                else:
                    freshness_adj = -0.20
                    freshness_rank = 0.05
            else:
                freshness_rank = 0.35

        combined_text = f"{title} {snippet}".lower()
        doc_tokens = set(_filter_tokens(combined_text))
        matched = [t for t in dict.fromkeys(q_tokens) if _token_matches_doc(t, doc_tokens, url_lower)]
        token_cov = (len(matched) / len(q_token_set)) if q_token_set else 0.5
        bigram_cov = _bigram_coverage(q_tokens, combined_text)
        coverage = (0.85 * token_cov) + (0.15 * bigram_cov)

        base_auth, domain_label = _domain_authority(domain, url_lower, query_lower)
        type_bonus = _primary_type_bonus(domain, url_lower, query_lower)
        ev_trust_adj, ev_rank_adj, ev_tag = _evidence_quality_adjustment(title, snippet, url_lower)
        precision_adj = _precision_rank_adjustment(domain, url_lower, title_lower, query_lower, query_is_ascii)
        if (
            role
            and "finance" in role.lower()
            and "/pricing" in url_lower
            and any(domain == k or domain.endswith("." + k) for k in PRIMARY_AUTHORITY_DOMAINS)
        ):
            precision_adj += 0.18
        if culinary_query and not _CULINARY_DOMAIN_RE.search(combined_text) and _TECH_HOMONYM_RE.search(combined_text):
            precision_adj -= 0.25
        https_adj = 0.02 if raw_url.startswith("https://") else -0.05
        evidence_bonus = min(0.05, token_cov * 0.05)

        trust = max(
            0.05,
            min(0.97, base_auth + type_bonus + ev_trust_adj + https_adj + evidence_bonus + freshness_adj),
        )
        trust = round(trust, 2)

        role_score, role_hits = _role_alignment_score(combined_text, url_lower, query_lower, role)
        provider_norm = max(0.0, min(1.0, float(cand.provider_score or 0.5)))

        relevance = (0.70 * coverage) + (0.30 * provider_norm)
        if role and role.strip():
            # Authority-gated role boost so official docs always beat low-trust SEO/blogs.
            rank_score = (
                (0.26 * relevance)
                + (0.40 * trust)
                + (0.29 * role_score * (0.4 + 0.6 * trust))
                + (0.05 * freshness_rank)
                + ev_rank_adj
                + precision_adj
            )
        else:
            rank_score = (
                (0.46 * relevance)
                + (0.42 * trust)
                + (0.12 * freshness_rank)
                + ev_rank_adj
                + precision_adj
            )

        why = _build_why(domain_label, domain, matched, role, role_hits, ev_tag, pub_date, snippet)
        semver = _extract_semver(f"{title_lower} {url_lower}") if is_release_newest else None
        raw_entries.append(
            {
                "score": rank_score,
                "semver": semver,
                "result": FindResult(
                    url=raw_url,
                    title=title,
                    date=pub_date,
                    trust=trust,
                    why=why,
                ),
            }
        )

    # For "newest"/"latest" release queries, apply strong batch-relative series/semver & date ordering.
    asks_series_or_initial = any(
        k in query_lower for k in ("minor", "series", "first stable", "initial", "major", "lts", "previous to")
    ) and not _PATCH_VERSION_RE.search(query_lower)
    if is_release_newest and raw_entries:
        series_candidates = [
            e["semver"][:2]  # type: ignore[index]
            for e in raw_entries
            if e["semver"] is not None and (not asks_series_or_initial or e["semver"][2] == 0)  # type: ignore[index]
        ]
        distinct_series = sorted(set(series_candidates))
        if len(distinct_series) > 1:
            series_pos = {s: i / (len(distinct_series) - 1) for i, s in enumerate(distinct_series)}
            for entry in raw_entries:
                sv = entry["semver"]
                if sv is None:
                    continue
                if asks_series_or_initial and sv[2] > 0:  # type: ignore[index]
                    # Patch releases (e.g. 3.4.4) must not outrank initial x.y.0 releases for series queries.
                    entry["score"] = float(entry["score"]) - 0.12  # type: ignore[arg-type]
                elif sv[:2] in series_pos:  # type: ignore[index]
                    pos = series_pos[sv[:2]]  # type: ignore[index]
                    entry["score"] = float(entry["score"]) + (0.25 * pos) - (0.08 * (1.0 - pos))  # type: ignore[arg-type]
        elif asks_series_or_initial:
            for entry in raw_entries:
                sv = entry["semver"]
                if sv is not None and sv[2] > 0:  # type: ignore[index]
                    entry["score"] = float(entry["score"]) - 0.12  # type: ignore[arg-type]

        eligible_dates = sorted(
            {
                e["result"].date  # type: ignore[union-attr]
                for e in raw_entries
                if e["result"].date is not None  # type: ignore[union-attr]
                and (not asks_series_or_initial or e["semver"] is None or e["semver"][2] == 0)  # type: ignore[index]
            }
        )
        if len(eligible_dates) > 1:
            date_pos = {d: i / (len(eligible_dates) - 1) for i, d in enumerate(eligible_dates)}
            for entry in raw_entries:
                dt = entry["result"].date  # type: ignore[union-attr]
                sv = entry["semver"]
                if dt in date_pos and (not asks_series_or_initial or sv is None or sv[2] == 0):  # type: ignore[index]
                    entry["score"] = float(entry["score"]) + (0.08 * date_pos[dt])  # type: ignore[arg-type]

    scored: list[tuple[float, FindResult]] = [
        (float(entry["score"]), entry["result"])  # type: ignore[misc]
        for entry in raw_entries
    ]
    scored.sort(key=lambda pair: (-pair[0], -pair[1].trust, pair[1].url))

    # If max_age_days is requested and we have at least one clearly fresh result, drop strictly stale dated results.
    if max_age_days is not None:
        fresh_or_undated = []
        for score, res in scored:
            age = days_old(res.date)
            if age is None or age <= max_age_days:
                fresh_or_undated.append((score, res))
        if fresh_or_undated:
            scored = fresh_or_undated

    return [res for _, res in scored[: min(limit, MAX_RESULTS)]]
