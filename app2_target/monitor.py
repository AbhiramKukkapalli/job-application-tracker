"""
app2_target/monitor.py
======================
Direct ATS monitor for the Job Application Tracker pipeline — Target edition.

Flow:
  1. Load companies from portals.yml  (Greenhouse / Lever / Ashby / SerpApi)
  2. fetch_ats_jobs()                 – Poll each company's ATS endpoint
  3. Age filter                       – Skip postings older than max_age_days
                                        (no date = always include, per policy)
  4. Liveness check                   – HTTP HEAD on job URL; skip dead links
  5. title_matches_profile()          – Fast keyword pre-filter
  6. job_exists_in_db()               – Idempotency guard
  7. evaluate_target_role()           – DeepSeek V4 scoring + scam detection
  8. persist_job()                    – Commit qualifying jobs to tracker.db
"""

import os
import re
import json
import sqlite3
import hashlib
import requests
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")

DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
DEEPSEEK_API_URL = "https://api.deepseek.com/v1/chat/completions"
DEEPSEEK_MODEL   = "deepseek-chat"
SERPAPI_KEY      = os.getenv("SERPAPI_KEY", "")

DB_PATH = os.path.join(os.path.dirname(__file__), "..", "database", "tracker.db")

AI_SCORE_THRESHOLD = 75
PORTALS_FILE       = Path(__file__).parent.parent / "portals.yml"

# ---------------------------------------------------------------------------
# Load portals.yml config
# ---------------------------------------------------------------------------
def _load_portals() -> tuple[list[dict], int]:
    """
    Load portals.yml and return (companies_list, max_age_days).
    Falls back to empty list + 30 days if file is missing or unparseable.
    """
    if not PORTALS_FILE.exists():
        print(f"[portals] ⚠  portals.yml not found at {PORTALS_FILE} — using empty company list.")
        return [], 30

    try:
        import yaml
        with open(PORTALS_FILE) as f:
            cfg = yaml.safe_load(f)
        settings = cfg.get("settings", {}) or {}
        max_age  = int(settings.get("max_age_days", 30))
        companies = cfg.get("companies", []) or []
        print(f"[portals] ✔ Loaded {len(companies)} companies from portals.yml "
              f"(max_age_days={max_age})")
        return companies, max_age
    except Exception as exc:
        print(f"[portals] ✗ Failed to parse portals.yml: {exc} — using empty list.")
        return [], 30

# Loaded at module level so run() sees up-to-date values
_COMPANIES, MAX_AGE_DAYS = _load_portals()

# ---------------------------------------------------------------------------
# ATS endpoint templates
# ---------------------------------------------------------------------------
GREENHOUSE_URL = "https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true"
LEVER_URL      = "https://api.lever.co/v0/postings/{token}?mode=json"
ASHBY_URL      = "https://boards-api.ashbyhq.com/posting-api/job-board/{token}"

# ---------------------------------------------------------------------------
# Keyword pre-filter
# ---------------------------------------------------------------------------
TITLE_KEYWORDS = [
    "site reliability", "sre", "reliability engineer",
    "devops", "dev ops", "platform engineer",
    "infrastructure engineer", "cloud engineer", "cloud infrastructure",
    "production support", "production engineer", "l2 support", "l3 support",
    "l2 engineer", "l3 engineer",
    "backend engineer", "backend developer",
    "software engineer", "software developer",
    "java engineer", "java developer",
    "systems engineer", "observability engineer",
    "automation engineer", "release engineer", "devsecops",
    "staff engineer", "principal engineer",
    "staff software", "principal software",
]

_US_LOCATION_SIGNALS = [
    "united states", "usa", "u.s.a.", "u.s.", "remote",
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "georgia", "hawaii", "idaho",
    "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana",
    "maine", "maryland", "massachusetts", "michigan", "minnesota",
    "mississippi", "missouri", "montana", "nebraska", "nevada",
    "new hampshire", "new jersey", "new mexico", "new york",
    "north carolina", "north dakota", "ohio", "oklahoma", "oregon",
    "pennsylvania", "rhode island", "south carolina", "south dakota",
    "tennessee", "texas", "utah", "vermont", "virginia", "washington",
    "west virginia", "wisconsin", "wyoming",
    "san francisco", "new york city", "nyc", "los angeles", "seattle",
    "austin", "boston", "chicago", "denver", "atlanta", "miami", "phoenix",
    "dallas", "houston", "portland", "san jose", "san diego",
    "washington dc", "washington, d.c", "bellevue", "redmond",
    "menlo park", "palo alto", "mountain view", "sunnyvale", "santa clara",
    "raleigh", "nashville", "salt lake city", "minneapolis", "pittsburgh",
    "detroit", "indianapolis", "columbus", "charlotte", "san antonio",
    "las vegas", "baltimore", "louisville", "memphis", "richmond",
]

# ---------------------------------------------------------------------------
# DeepSeek system prompt – scoring + scam detection
# ---------------------------------------------------------------------------
SYSTEM_PROMPT = """You are a resume-to-job-description matching engine for HIGH-PRIORITY target companies.
Also perform a ghost-job / scam detection check.

Candidate profile:
- 3.5 years of total professional experience
- Core skills: Java (backend systems), Python (automation/scripting)
- Observability: Splunk, Dynatrace
- Configuration management: Ansible
- Roles: SRE, DevOps, Production Support, Platform Engineering, Observability Engineering
- Visa status: H1B holder — requires H1B TRANSFER sponsorship (not cap-subject)

Matching philosophy: Apply a LENIENT standard. A role qualifies if the candidate's background
is ADJACENT and transferable.

CRITICAL — immediately score 0 if:
  "no sponsorship", "us citizens only", "no visa", "green card only",
  "must be authorized", "not eligible for sponsorship", "permanent resident only"

LEGITIMACY CHECK — score 0-100 for posting authenticity:
  - 90-100: Real company, specific JD, reasonable comp, no red flags
  - 60-89:  Mostly legitimate
  - 30-59:  Suspicious (boilerplate JD, vague company, unrealistic pay)
  - 0-29:   Likely scam / ghost job (score match = 0 automatically)

Respond with ONLY a valid JSON object:
{
  "score": <integer 0-100>,
  "reason": "<one or two sentence summary>",
  "legitimacy_score": <integer 0-100>
}

Scoring for match quality:
- 75-100: Good-to-strong match
- 50-74:  Partial match
- 0-49:   Poor match or sponsorship not available
"""


# ---------------------------------------------------------------------------
# Posting age helpers
# ---------------------------------------------------------------------------
def _parse_relative_date(text: str) -> int | None:
    if not text:
        return None
    t = text.lower().strip()
    if re.search(r"just now|today|an? hour|hours? ago", t):
        return 0
    if "yesterday" in t:
        return 1
    m = re.search(r"(\d+)\s+day", t)
    if m:
        return int(m.group(1))
    m = re.search(r"(\d+)\s+week", t)
    if m:
        return int(m.group(1)) * 7
    m = re.search(r"(\d+)\s+month", t)
    if m:
        return int(m.group(1)) * 30
    m = re.search(r"(\d+)\s+year", t)
    if m:
        return int(m.group(1)) * 365
    return None


def _age_from_iso(iso_str: str) -> int | None:
    """Parse ISO-8601 datetime string → age in days."""
    if not iso_str:
        return None
    try:
        # Handle both date and datetime, with or without timezone
        iso_str = iso_str.strip()
        if "T" in iso_str:
            dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
            if dt.tzinfo:
                now = datetime.now(timezone.utc)
            else:
                now = datetime.now()
            return max(0, (now - dt).days)
        else:
            d = date.fromisoformat(iso_str[:10])
            return (date.today() - d).days
    except Exception:
        return None


def _age_from_epoch_ms(epoch_ms: int | None) -> int | None:
    """Convert Lever's createdAt (epoch ms) → age in days."""
    if not epoch_ms:
        return None
    try:
        posted = datetime.fromtimestamp(epoch_ms / 1000, tz=timezone.utc)
        return max(0, (datetime.now(timezone.utc) - posted).days)
    except Exception:
        return None


def _is_too_old(age_days: int | None) -> bool:
    """Returns True only if we have a date AND it's older than MAX_AGE_DAYS."""
    if MAX_AGE_DAYS <= 0 or age_days is None:
        return False
    return age_days > MAX_AGE_DAYS


def _posted_date_iso(age_days: int | None) -> str | None:
    if age_days is None:
        return None
    return (date.today() - timedelta(days=age_days)).isoformat()


# ---------------------------------------------------------------------------
# USA + location filter
# ---------------------------------------------------------------------------
def is_usa_job(job: dict) -> bool:
    location = (job.get("location") or "").strip().lower()
    if not location:
        return True
    return any(sig in location for sig in _US_LOCATION_SIGNALS)


# ---------------------------------------------------------------------------
# Liveness check
# ---------------------------------------------------------------------------
def _is_url_live(url: str, timeout: int = 5) -> bool:
    if not url or "example.com" in url or url.startswith("https://www.google.com"):
        return True
    try:
        resp = requests.head(
            url, allow_redirects=True, timeout=timeout,
            headers={"User-Agent": "Mozilla/5.0 (compatible; JobBot/1.0)"},
        )
        return resp.status_code not in (404, 410, 400)
    except Exception:
        return True


# ---------------------------------------------------------------------------
# Idempotency guard
# ---------------------------------------------------------------------------
def job_exists_in_db(job_id: str) -> bool:
    try:
        conn = sqlite3.connect(os.path.abspath(DB_PATH))
        row  = conn.execute("SELECT 1 FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        conn.close()
        return row is not None
    except sqlite3.Error:
        return False


# ---------------------------------------------------------------------------
# Keyword pre-filter
# ---------------------------------------------------------------------------
def title_matches_profile(title: str) -> bool:
    title_lower = title.lower()
    return any(kw in title_lower for kw in TITLE_KEYWORDS)


# ---------------------------------------------------------------------------
# Mock payloads
# ---------------------------------------------------------------------------
def _mock_greenhouse_jobs(company: str) -> list[dict]:
    return [{
        "job_id":       f"gh_mock_{company[:4].lower()}_001",
        "title":        "Site Reliability Engineer",
        "company_name": company,
        "job_url":      f"https://boards.greenhouse.io/{company.lower()}/jobs/1",
        "description":  f"{company} seeks an SRE with Java, Python, Splunk, and Ansible.",
        "location":     "Remote",
        "age_days":     5,
        "posted_date":  _posted_date_iso(5),
    }]

def _mock_lever_jobs(company: str) -> list[dict]:
    return [{
        "job_id":       f"lv_mock_{company[:4].lower()}_001",
        "title":        "Platform Engineer – Observability",
        "company_name": company,
        "job_url":      f"https://jobs.lever.co/{company.lower()}/1",
        "description":  f"{company} needs a platform engineer who knows Dynatrace, Splunk, Python, Ansible.",
        "location":     "Remote",
        "age_days":     10,
        "posted_date":  _posted_date_iso(10),
    }]

def _mock_ashby_jobs(company: str) -> list[dict]:
    return [{
        "job_id":       f"as_mock_{company[:4].lower()}_001",
        "title":        "Backend Software Engineer",
        "company_name": company,
        "job_url":      f"https://jobs.ashbyhq.com/{company.lower()}/1",
        "description":  f"{company} is hiring a backend engineer with Java and Python experience.",
        "location":     "Remote",
        "age_days":     3,
        "posted_date":  _posted_date_iso(3),
    }]


# ---------------------------------------------------------------------------
# 1. ATS ingestion layer
# ---------------------------------------------------------------------------
def _fetch_greenhouse(company: str, token: str) -> list[dict]:
    url  = GREENHOUSE_URL.format(token=token)
    resp = requests.get(url, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    jobs = []
    for item in data.get("jobs", []):
        raw_id = str(item.get("id", "")) or (item.get("title", "") + company)
        job_id = hashlib.md5(raw_id.encode()).hexdigest()[:16]

        loc_raw  = item.get("location", {})
        location = (loc_raw.get("name", "") if isinstance(loc_raw, dict)
                    else str(loc_raw or ""))

        # Age from updated_at (ISO format)
        age  = _age_from_iso(item.get("updated_at") or item.get("first_published_at", ""))

        jobs.append({
            "job_id":       job_id,
            "title":        item.get("title", ""),
            "company_name": company,
            "job_url":      item.get("absolute_url", ""),
            "description":  item.get("content", ""),
            "location":     location,
            "age_days":     age,
            "posted_date":  _posted_date_iso(age),
        })
    return jobs


def _fetch_lever(company: str, token: str) -> list[dict]:
    url  = LEVER_URL.format(token=token)
    resp = requests.get(url, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    jobs = []
    for item in data:
        raw_id = item.get("id", "") or (item.get("text", "") + company)
        job_id = hashlib.md5(raw_id.encode()).hexdigest()[:16]

        description = (item.get("descriptionPlain")
                       or item.get("description")
                       or item.get("additionalPlain", ""))
        cats     = item.get("categories", {}) or {}
        location = cats.get("location", "") if isinstance(cats, dict) else ""

        # Age from createdAt (epoch ms)
        age = _age_from_epoch_ms(item.get("createdAt"))

        jobs.append({
            "job_id":       job_id,
            "title":        item.get("text", ""),
            "company_name": company,
            "job_url":      item.get("hostedUrl", item.get("applyUrl", "")),
            "description":  description,
            "location":     location,
            "age_days":     age,
            "posted_date":  _posted_date_iso(age),
        })
    return jobs


def _fetch_ashby(company: str, token: str) -> list[dict]:
    """
    Fetch jobs from Ashby's public posting API.
    Response: {"jobPostings": [{id, title, locationName, publishedDate, jobUrl,
                                 descriptionHtml, descriptionPlain, ...}]}
    """
    url  = ASHBY_URL.format(token=token)
    resp = requests.get(url, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    jobs = []
    for item in data.get("jobPostings", []):
        raw_id = item.get("id", "") or (item.get("title", "") + company)
        job_id = hashlib.md5(raw_id.encode()).hexdigest()[:16]

        # Ashby provides publishedDate in ISO format
        age = _age_from_iso(item.get("publishedDate") or item.get("updatedAt", ""))

        # Prefer plain text description; fall back to HTML
        description = (item.get("descriptionPlain")
                       or item.get("descriptionHtml", "")
                       or item.get("description", ""))
        # Strip basic HTML tags if we got HTML
        if description and "<" in description:
            description = re.sub(r"<[^>]+>", " ", description)
            description = re.sub(r"\s{2,}", " ", description).strip()

        jobs.append({
            "job_id":       job_id,
            "title":        item.get("title", ""),
            "company_name": company,
            "job_url":      item.get("jobUrl", ""),
            "description":  description,
            "location":     item.get("locationName", ""),
            "age_days":     age,
            "posted_date":  _posted_date_iso(age),
        })
    return jobs


def _fetch_via_serpapi(company: str) -> list[dict]:
    """SerpApi Google Jobs fallback for companies without a public ATS API."""
    if not SERPAPI_KEY:
        print(f"[ats]     ⚠  No SERPAPI_KEY — cannot search {company} via SerpApi.")
        return []

    role_terms = ('SRE OR "Site Reliability" OR DevOps OR "Platform Engineer" '
                  'OR "Production Support" OR "Backend Engineer"')
    query      = f'"{company}" ({role_terms})'

    params = {
        "engine":   "google_jobs",
        "q":        query,
        "location": "United States",
        "gl":       "us",
        "hl":       "en",
        "api_key":  SERPAPI_KEY,
        "num":      10,
    }
    try:
        resp = requests.get("https://serpapi.com/search", params=params, timeout=15)
        resp.raise_for_status()
        results = resp.json().get("jobs_results", [])

        jobs = []
        for listing in results:
            raw_id = listing.get("job_id") or listing.get("title", "") + company
            job_id = hashlib.md5(raw_id.encode()).hexdigest()[:16]

            apply_options = listing.get("apply_options", [])
            job_url = (apply_options[0].get("link", "") if apply_options
                       else listing.get("share_link", ""))

            ext = listing.get("detected_extensions", {}) or {}
            age = _parse_relative_date(ext.get("posted_at", ""))

            jobs.append({
                "job_id":       job_id,
                "title":        listing.get("title", ""),
                "company_name": company,
                "job_url":      job_url,
                "description":  listing.get("description", ""),
                "location":     listing.get("location", ""),
                "age_days":     age,
                "posted_date":  _posted_date_iso(age),
            })
        return jobs
    except requests.exceptions.HTTPError as exc:
        print(f"[ats]     ✗ SerpApi error for {company}: {exc}")
    except Exception as exc:
        print(f"[ats]     ✗ SerpApi fallback failed for {company}: {exc}")
    return []


def fetch_ats_jobs(use_mock: bool = False) -> list[dict]:
    """Fetch listings from all companies in portals.yml."""
    all_jobs: list[dict] = []

    for entry in _COMPANIES:
        company  = entry.get("name", "")
        ats_type = entry.get("type", "serpapi")
        token    = entry.get("token", "")

        if ats_type == "serpapi":
            print(f"[ats]     🔍 SerpApi search for: {company}")
            jobs = _mock_greenhouse_jobs(company) if use_mock else _fetch_via_serpapi(company)
            print(f"[ats]     ✔ {len(jobs)} listing(s) for {company}.")
            all_jobs.extend(jobs)
            continue

        print(f"[ats]     🔍 Fetching {ats_type.capitalize()} board: {company} (token={token})")

        if use_mock:
            if   ats_type == "greenhouse": jobs = _mock_greenhouse_jobs(company)
            elif ats_type == "lever":      jobs = _mock_lever_jobs(company)
            elif ats_type == "ashby":      jobs = _mock_ashby_jobs(company)
            else:                          jobs = _mock_greenhouse_jobs(company)
            print(f"[ats]     ℹ  Mock: {len(jobs)} listing(s).")
            all_jobs.extend(jobs)
            continue

        fetched_ok = False
        try:
            if   ats_type == "greenhouse": jobs = _fetch_greenhouse(company, token)
            elif ats_type == "lever":      jobs = _fetch_lever(company, token)
            elif ats_type == "ashby":      jobs = _fetch_ashby(company, token)
            else:
                print(f"[ats]     ⚠  Unknown ATS type '{ats_type}' for {company} — skipping.")
                continue

            print(f"[ats]     ✔ {len(jobs)} listing(s) at {company}.")
            all_jobs.extend(jobs)
            fetched_ok = True

        except requests.exceptions.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else "?"
            print(f"[ats]     ✗ HTTP {status} from {company} — falling back to SerpApi.")
        except requests.exceptions.Timeout:
            print(f"[ats]     ✗ Timeout for {company} — falling back to SerpApi.")
        except Exception as exc:
            print(f"[ats]     ✗ Error for {company}: {exc} — falling back to SerpApi.")

        if not fetched_ok:
            fallback = _fetch_via_serpapi(company)
            if fallback:
                print(f"[ats]     ↩ SerpApi fallback: {len(fallback)} listing(s) for {company}.")
                all_jobs.extend(fallback)

    print(f"\n[ats]     ✔ Total listings fetched (pre-filter): {len(all_jobs)}")
    return all_jobs


# ---------------------------------------------------------------------------
# 2. AI evaluation via DeepSeek
# ---------------------------------------------------------------------------
def evaluate_target_role(job: dict) -> dict | None:
    if not DEEPSEEK_API_KEY:
        return {"score": 82, "reason": "Mock: adjacent cloud/infra role.", "legitimacy_score": 95}

    description = job.get("description", "").strip()
    if not description:
        return None

    payload = {
        "model": DEEPSEEK_MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user",   "content": (
                f"Company: {job.get('company_name', 'N/A')}\n"
                f"Job Title: {job.get('title', 'N/A')}\n\n"
                f"Job Description:\n{description}"
            )},
        ],
        "temperature": 0.1,
        "max_tokens":  256,
    }
    headers = {
        "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
        "Content-Type":  "application/json",
    }
    try:
        resp = requests.post(DEEPSEEK_API_URL, headers=headers, json=payload, timeout=30)
        resp.raise_for_status()
        raw = resp.json()["choices"][0]["message"]["content"].strip()
        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"):
                raw = raw[4:]
        result = json.loads(raw)
        if not isinstance(result.get("score"), int) or "reason" not in result:
            raise ValueError(f"Unexpected structure: {result}")
        result.setdefault("legitimacy_score", 80)
        return result
    except requests.exceptions.Timeout:
        print(f"[deepseek] ✗ Timeout for job_id={job['job_id']}.")
    except requests.exceptions.HTTPError as exc:
        print(f"[deepseek] ✗ HTTP error: {exc}")
    except (json.JSONDecodeError, KeyError, ValueError) as exc:
        print(f"[deepseek] ✗ Parse error: {exc}")
    return None


# ---------------------------------------------------------------------------
# 3. Database insertion
# ---------------------------------------------------------------------------
def persist_job(job: dict, score: int, reason: str, legitimacy_score: int = 80) -> bool:
    try:
        conn   = sqlite3.connect(os.path.abspath(DB_PATH))
        cursor = conn.cursor()
        cursor.execute(
            "INSERT OR IGNORE INTO jobs "
            "(job_id, source_app, company_name, title, job_url, raw_description, "
            " status, posted_date, ai_score, legitimacy_score, is_live) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                job["job_id"], "TARGET_50",
                job.get("company_name", ""), job.get("title", ""),
                job.get("job_url", ""),      job.get("description", ""),
                "READY_TO_TAILOR",
                job.get("posted_date"),
                score,
                legitimacy_score,
                1,
            ),
        )
        conn.commit()
        rows = cursor.rowcount
        conn.close()
        if rows:
            print(f"[db]      ✅ {job.get('company_name')} | {job.get('title')} "
                  f"| score={score} legit={legitimacy_score} — {reason}")
        else:
            print(f"[db]      ℹ  Duplicate: {job.get('company_name')} / {job.get('title')}")
        return True
    except sqlite3.Error as exc:
        print(f"[db]      ✗ DB error: {exc}")
        return False


# ---------------------------------------------------------------------------
# 4. Main orchestration
# ---------------------------------------------------------------------------
def run(use_mock: bool = False):
    print("=" * 60)
    print("  app2_target/monitor.py  –  Target ATS Monitor")
    print("=" * 60)

    # Step 1 – Fetch
    all_jobs = fetch_ats_jobs(use_mock=use_mock)
    if not all_jobs:
        print("[main]    ⚠  No listings retrieved. Exiting.")
        return

    # Step 2 – USA location filter
    usa_jobs    = [j for j in all_jobs if is_usa_job(j)]
    skipped_loc = len(all_jobs) - len(usa_jobs)
    if skipped_loc:
        print(f"\n[filter]  ✔ Location: {skipped_loc} non-US job(s) discarded.")

    # Step 3 – Age filter (free)
    age_ok    = [j for j in usa_jobs if not _is_too_old(j.get("age_days"))]
    skipped_age = len(usa_jobs) - len(age_ok)
    if skipped_age:
        print(f"[filter]  ✔ Age filter: {skipped_age} old posting(s) discarded "
              f"(>{MAX_AGE_DAYS}d).")

    # Step 4 – Liveness check
    live_jobs   = []
    dead_count  = 0
    for j in age_ok:
        if _is_url_live(j.get("job_url", "")):
            live_jobs.append(j)
        else:
            print(f"[filter]  💀 Dead link: '{j.get('title')}' @ {j.get('company_name')}")
            dead_count += 1
    if dead_count:
        print(f"[filter]  ✔ Liveness: {dead_count} dead link(s) removed.")

    # Step 5 – Keyword pre-filter
    kw_matched  = [j for j in live_jobs if title_matches_profile(j.get("title", ""))]
    skipped_kw  = len(live_jobs) - len(kw_matched)
    print(f"[filter]  ✔ Title keyword: {len(kw_matched)} matched / {skipped_kw} discarded")

    if not kw_matched:
        print("[main]    ℹ  No jobs matched profile keywords. Exiting.")
        return

    # Step 6 – Idempotency filter
    new_jobs    = [j for j in kw_matched if not job_exists_in_db(j["job_id"])]
    skipped_dup = len(kw_matched) - len(new_jobs)
    if skipped_dup:
        print(f"[filter]  ✔ Idempotency: {skipped_dup} already in DB.")

    if not new_jobs:
        print("[main]    ℹ  All matched jobs already in DB. Nothing new.")
        return

    print(f"\n[main]    Sending {len(new_jobs)} new job(s) to DeepSeek …")

    # Step 7 – DeepSeek evaluation + persist
    persisted = 0
    for job in new_jobs:
        print(f"\n[main]    → '{job.get('title')}' @ {job.get('company_name')} "
              f"(posted: {job.get('posted_date') or 'unknown'})")
        evaluation = evaluate_target_role(job)

        if evaluation is None:
            print("[main]      ⚠  Evaluation failed — skipping.")
            continue

        score            = evaluation["score"]
        reason           = evaluation["reason"]
        legitimacy_score = evaluation.get("legitimacy_score", 80)
        print(f"[main]      Score: {score}/100 | Legit: {legitimacy_score}/100 | {reason}")

        if score >= AI_SCORE_THRESHOLD:
            persist_job(job, score, reason, legitimacy_score)
            persisted += 1
        else:
            print(f"[main]      ↷ Below threshold ({AI_SCORE_THRESHOLD}) — discarded.")

    print("\n" + "=" * 60)
    print(f"  Pipeline complete.")
    print(f"  Fetched: {len(all_jobs)}  US: {len(usa_jobs)}  "
          f"Age-ok: {len(age_ok)}  Live: {len(live_jobs)}  "
          f"KW-matched: {len(kw_matched)}  New: {len(new_jobs)}  Persisted: {persisted}")
    print("=" * 60)


if __name__ == "__main__":
    run(use_mock=not bool(os.getenv("LIVE_ATS", "")))
