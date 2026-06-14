"""
app1_macro/scraper.py
=====================
Macro job-board scraper for the Job Application Tracker pipeline.

Flow:
  1. fetch_macro_jobs()          – Pull listings from SerpApi Google Jobs (US only)
                                   Extracts posting date from detected_extensions
  2. Age filter                  – Skip jobs older than MAX_AGE_DAYS (30 by default)
                                   If no date info → always include (per policy)
  3. Liveness check              – HTTP HEAD on job URL; skip 404/410 dead links
  4. Cross-contamination filter  – Discard listings from Target-50 companies
  5. Title keyword pre-filter    – Discard non-tech roles before DeepSeek
  6. evaluate_job_with_deepseek()– Score each surviving listing (includes scam detection)
  7. persist_job()               – If score >= 75, commit to database/tracker.db
"""

import os
import re
import json
import sqlite3
import hashlib
import requests
from datetime import date, timedelta
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")

SERPAPI_KEY      = os.getenv("SERPAPI_KEY", "")
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
DEEPSEEK_API_URL = "https://api.deepseek.com/v1/chat/completions"
DEEPSEEK_MODEL   = "deepseek-chat"

DB_PATH = os.path.join(os.path.dirname(__file__), "..", "database", "tracker.db")

MAX_AGE_DAYS = 30   # skip jobs older than this; 0 = no limit

SEARCH_KEYWORDS = [
    "Site Reliability Engineer",
    "DevOps Engineer",
    "Production Support Engineer",
    "Backend Software Engineer Java",
    "Platform Engineer observability",
]

AI_SCORE_THRESHOLD = 75

# ---------------------------------------------------------------------------
# USA whitelist
# ---------------------------------------------------------------------------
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

def _is_usa_job(job: dict) -> bool:
    location = (job.get("location") or "").strip().lower()
    if not location:
        return True
    return any(sig in location for sig in _US_LOCATION_SIGNALS)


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


def _title_matches_profile(title: str) -> bool:
    title_lower = title.lower()
    return any(kw in title_lower for kw in TITLE_KEYWORDS)


# ---------------------------------------------------------------------------
# Target-50 cross-contamination guard
# ---------------------------------------------------------------------------
TARGET_50_COMPANIES = [
    "Centene", "Apple", "Google", "Microsoft", "Amazon", "Meta",
    "Netflix", "Salesforce", "Oracle", "IBM", "Accenture", "Deloitte",
    "JPMorgan Chase", "Bank of America", "Wells Fargo", "Citigroup",
    "Goldman Sachs", "Morgan Stanley", "UnitedHealth Group", "Anthem",
    "Humana", "CVS Health", "Aetna", "Cigna", "Kaiser Permanente",
    "Lockheed Martin", "Raytheon", "Northrop Grumman", "Boeing",
    "General Dynamics", "AT&T", "Verizon", "T-Mobile", "Comcast",
    "Charter Communications", "Walt Disney", "Walmart", "Target",
    "Home Depot", "Lowe's", "FedEx", "UPS", "DHL",
    "Johnson & Johnson", "Pfizer", "Merck", "AbbVie", "Bristol-Myers Squibb",
    "ExxonMobil", "Chevron", "Shell",
]
_TARGET_SET = {name.lower() for name in TARGET_50_COMPANIES}


def _is_target_company(company_name: str) -> bool:
    return company_name.strip().lower() in _TARGET_SET


# ---------------------------------------------------------------------------
# Posting age helpers
# ---------------------------------------------------------------------------
def _parse_relative_date(text: str) -> int | None:
    """
    Parse SerpApi 'detected_extensions.posted_at' strings like:
      '5 days ago', '2 weeks ago', '1 month ago', 'just now', 'today'
    Returns age in days, or None if unparseable.
    """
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


def _age_days_from_iso(date_str: str) -> int | None:
    """Parse ISO date string → age in days."""
    try:
        d = date.fromisoformat(date_str[:10])
        return (date.today() - d).days
    except Exception:
        return None


def _is_too_old(age_days: int | None) -> bool:
    """
    Returns True if the job is definitely older than MAX_AGE_DAYS.
    If age_days is None (no date info) → False (always include per policy).
    """
    if MAX_AGE_DAYS <= 0:
        return False
    if age_days is None:
        return False   # no date → include
    return age_days > MAX_AGE_DAYS


def _today_iso() -> str:
    return date.today().isoformat()


def _compute_posted_date(age_days: int | None) -> str | None:
    """Convert age_days back to an approximate ISO posted date."""
    if age_days is None:
        return None
    return (date.today() - timedelta(days=age_days)).isoformat()


# ---------------------------------------------------------------------------
# Liveness check
# ---------------------------------------------------------------------------
def _is_url_live(url: str, timeout: int = 5) -> bool:
    """
    HTTP HEAD the job URL. Returns True if live (< 400), False on 404/410/gone.
    On network error / timeout → True (give benefit of the doubt).
    """
    if not url or "example.com" in url or url.startswith("https://www.google.com"):
        return True   # skip check for mock / redirect URLs
    try:
        resp = requests.head(
            url, allow_redirects=True, timeout=timeout,
            headers={"User-Agent": "Mozilla/5.0 (compatible; JobBot/1.0)"},
        )
        if resp.status_code in (404, 410, 400):
            return False
        return True
    except Exception:
        return True   # network error → assume live


# ---------------------------------------------------------------------------
# Mock payload
# ---------------------------------------------------------------------------
MOCK_JOBS = [
    {
        "job_id":       "mock_001",
        "title":        "Site Reliability Engineer",
        "company_name": "TechCorp Solutions",
        "job_url":      "https://example.com/jobs/mock_001",
        "description":  (
            "We are looking for an SRE with strong Java backend experience, "
            "Python scripting for automation, and hands-on observability skills "
            "using Splunk and Dynatrace. Ansible experience for configuration "
            "management is a plus. 3-5 years of experience preferred. "
            "H1B transfer sponsorship available."
        ),
        "posted_at":    "3 days ago",
        "posted_date":  None,
    },
    {
        "job_id":       "mock_002",
        "title":        "DevOps Engineer",
        "company_name": "Apple",
        "job_url":      "https://example.com/jobs/mock_002",
        "description":  "Apple is hiring a DevOps Engineer.",
        "posted_at":    "45 days ago",   # too old → should be filtered
        "posted_date":  None,
    },
    {
        "job_id":       "mock_003",
        "title":        "Production Support Engineer",
        "company_name": "Innovatech Labs",
        "job_url":      "https://example.com/jobs/mock_003",
        "description":  (
            "Seeking a Production Support Engineer to manage incident response, "
            "build Ansible playbooks, and maintain Dynatrace dashboards. "
            "Java microservices and Python tooling experience required. "
            "We sponsor H1B transfers."
        ),
        "posted_at":    None,   # no date → always include
        "posted_date":  None,
    },
    {
        "job_id":       "mock_004",
        "title":        "People Partner",
        "company_name": "SomeCorp",
        "job_url":      "https://example.com/jobs/mock_004",
        "description":  "HR Business Partner role — filtered by keyword pre-filter.",
        "posted_at":    "1 day ago",
        "posted_date":  None,
    },
]


# ---------------------------------------------------------------------------
# 1. Ingestion
# ---------------------------------------------------------------------------
def fetch_macro_jobs() -> list[dict]:
    """
    Query SerpApi for each keyword. Extracts posting date from
    detected_extensions.posted_at and normalises it to age_days + posted_date.
    Falls back to MOCK_JOBS when SERPAPI_KEY is not set.
    """
    if not SERPAPI_KEY:
        print("[scraper] ⚠  SERPAPI_KEY not set – using mock payload.")
        jobs = []
        for j in MOCK_JOBS:
            j = dict(j)
            age = _parse_relative_date(j.get("posted_at"))
            j["age_days"]    = age
            j["posted_date"] = _compute_posted_date(age)
            jobs.append(j)
        return jobs

    all_jobs: list[dict] = []
    seen_ids: set[str]   = set()

    for keyword in SEARCH_KEYWORDS:
        print(f"[scraper] 🔍 Fetching US listings for: '{keyword}'")
        params = {
            "engine":   "google_jobs",
            "q":        keyword,
            "location": "United States",
            "gl":       "us",
            "hl":       "en",
            "api_key":  SERPAPI_KEY,
            "num":      10,
        }
        try:
            resp = requests.get("https://serpapi.com/search", params=params, timeout=15)
            resp.raise_for_status()
            data = resp.json()

            for listing in data.get("jobs_results", []):
                raw_id = listing.get("job_id") or listing.get("title", "") + listing.get("company_name", "")
                job_id = hashlib.md5(raw_id.encode()).hexdigest()[:16]

                if job_id in seen_ids:
                    continue
                seen_ids.add(job_id)

                apply_options = listing.get("apply_options", [])
                job_url = (apply_options[0].get("link", "")
                           if apply_options and isinstance(apply_options, list)
                           else listing.get("share_link", ""))

                # Extract posting date
                ext      = listing.get("detected_extensions", {}) or {}
                posted_at_str = ext.get("posted_at", "") or ""
                age_days  = _parse_relative_date(posted_at_str)
                posted_date = _compute_posted_date(age_days)

                all_jobs.append({
                    "job_id":       job_id,
                    "title":        listing.get("title", ""),
                    "company_name": listing.get("company_name", ""),
                    "job_url":      job_url,
                    "description":  listing.get("description", ""),
                    "location":     listing.get("location", ""),
                    "age_days":     age_days,
                    "posted_date":  posted_date,
                })

        except requests.exceptions.Timeout:
            print(f"[scraper] ✗ Timeout for '{keyword}' – skipping.")
        except requests.exceptions.HTTPError as exc:
            print(f"[scraper] ✗ HTTP error for '{keyword}': {exc}")
        except requests.exceptions.RequestException as exc:
            print(f"[scraper] ✗ Request error for '{keyword}': {exc}")

    us_jobs     = [j for j in all_jobs if _is_usa_job(j)]
    skipped_loc = len(all_jobs) - len(us_jobs)
    if skipped_loc:
        print(f"[scraper] 🌍 Discarded {skipped_loc} non-US listing(s) post-fetch.")
    print(f"[scraper] ✔ {len(us_jobs)} unique US listings after location filter.")
    return us_jobs


# ---------------------------------------------------------------------------
# 2. Cross-contamination filter
# ---------------------------------------------------------------------------
def filter_jobs(jobs: list[dict]) -> list[dict]:
    filtered = []
    for job in jobs:
        company = job.get("company_name", "")
        if _is_target_company(company):
            print(f"[filter]  ⛔ Target-50 company, skip: '{job['title']}' @ {company}")
        else:
            filtered.append(job)
    print(f"[filter]  ✔ {len(filtered)} listings passed cross-contamination filter.")
    return filtered


# ---------------------------------------------------------------------------
# 3. Age filter  (run BEFORE liveness check to save network calls)
# ---------------------------------------------------------------------------
def filter_old_jobs(jobs: list[dict]) -> list[dict]:
    """Skip jobs older than MAX_AGE_DAYS. Jobs with no date are always kept."""
    kept, skipped = [], 0
    for job in jobs:
        age = job.get("age_days")
        if _is_too_old(age):
            print(f"[filter]  🕐 Too old ({age}d > {MAX_AGE_DAYS}d): '{job.get('title')}' "
                  f"@ {job.get('company_name')}")
            skipped += 1
        else:
            kept.append(job)
    if skipped:
        print(f"[filter]  ✔ Age filter: {skipped} old posting(s) discarded, "
              f"{len(kept)} remaining.")
    return kept


# ---------------------------------------------------------------------------
# 4. Liveness check
# ---------------------------------------------------------------------------
def filter_dead_links(jobs: list[dict]) -> list[dict]:
    """Remove jobs with dead URLs (404/410). Only checks SerpApi URLs (not mock)."""
    live, dead = [], 0
    for job in jobs:
        url = job.get("job_url", "")
        if _is_url_live(url):
            live.append(job)
        else:
            print(f"[filter]  💀 Dead link, skip: '{job.get('title')}' @ {job.get('company_name')} → {url}")
            dead += 1
    if dead:
        print(f"[filter]  ✔ Liveness check: {dead} dead link(s) removed.")
    return live


# ---------------------------------------------------------------------------
# 5. AI evaluation – scoring + scam detection
# ---------------------------------------------------------------------------
SYSTEM_PROMPT = """You are a strict resume-to-job-description matching engine with scam/ghost-job detection.

Candidate profile:
- 3.5 years of total professional experience
- Core skills: Java (backend systems), Python (automation/scripting)
- Observability: Splunk, Dynatrace
- Configuration management: Ansible
- Roles: SRE, DevOps, Production Support
- Visa status: H1B holder — requires H1B TRANSFER sponsorship (not cap-subject)
- Location: USA only (remote or on-site within the United States)

IMMEDIATELY score 0 if any of:
  - "no sponsorship", "us citizens only", "no visa", "green card only",
    "not eligible for sponsorship", "permanent resident only", "must be authorized"
  - Description is pure boilerplate / copied template with no real company info
  - Salary claim is wildly unrealistic (e.g. $500k+ for a standard SWE role)
  - Requests bank account, SSN, or personal financial info in the JD
  - No verifiable company name or domain

LEGITIMACY CHECK — score 0-100 for posting authenticity:
  - 90-100: Real company, specific JD, reasonable comp, no red flags
  - 60-89:  Mostly legitimate, minor vagueness
  - 30-59:  Suspicious (vague company, unrealistic comp, boilerplate JD)
  - 0-29:   Likely scam or ghost job

Respond with ONLY a valid JSON object (no markdown, no explanation):
{
  "score": <integer 0-100>,
  "reason": "<one or two sentence summary>",
  "legitimacy_score": <integer 0-100>
}

Scoring for match quality:
- 75-100: Strong match
- 50-74:  Partial match
- 0-49:   Poor match or no sponsorship
"""


def evaluate_job_with_deepseek(job: dict) -> dict | None:
    """
    Score a job listing. Returns {"score": int, "reason": str, "legitimacy_score": int}
    or None on failure.
    """
    if not DEEPSEEK_API_KEY:
        print("[deepseek] ⚠  DEEPSEEK_API_KEY not set – assigning mock score 90.")
        return {"score": 90, "reason": "Mock evaluation.", "legitimacy_score": 95}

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
        # Provide default legitimacy_score if model omits it
        result.setdefault("legitimacy_score", 80)
        return result

    except requests.exceptions.Timeout:
        print(f"[deepseek] ✗ Timeout for job_id={job['job_id']}.")
    except requests.exceptions.HTTPError as exc:
        print(f"[deepseek] ✗ HTTP error for job_id={job['job_id']}: {exc}")
    except (json.JSONDecodeError, KeyError, ValueError) as exc:
        print(f"[deepseek] ✗ Parse error for job_id={job['job_id']}: {exc}")
    except Exception as exc:
        print(f"[deepseek] ✗ Unexpected error for job_id={job['job_id']}: {exc}")
    return None


# ---------------------------------------------------------------------------
# 6. Idempotency check
# ---------------------------------------------------------------------------
def job_exists_in_db(job_id: str) -> bool:
    db_path = os.path.abspath(DB_PATH)
    try:
        conn = sqlite3.connect(db_path)
        row  = conn.execute("SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        conn.close()
        return row is not None
    except sqlite3.Error:
        return False


# ---------------------------------------------------------------------------
# 7. Database insertion
# ---------------------------------------------------------------------------
def persist_job(job: dict, score: int, reason: str, legitimacy_score: int = 80) -> bool:
    db_path = os.path.abspath(DB_PATH)
    try:
        conn   = sqlite3.connect(db_path)
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT OR IGNORE INTO jobs
                (job_id, source_app, company_name, title, job_url,
                 raw_description, status, posted_date, ai_score,
                 legitimacy_score, is_live)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job["job_id"], "MACRO_API",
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
            print(f"[db]      ℹ  Duplicate: job_id={job['job_id']}")
        return True
    except sqlite3.Error as exc:
        print(f"[db]      ✗ DB error for job_id={job['job_id']}: {exc}")
        return False


# ---------------------------------------------------------------------------
# 8. Main orchestration
# ---------------------------------------------------------------------------
def run():
    """Full pipeline: fetch → age filter → liveness → keyword → evaluate → persist."""
    print("=" * 60)
    print("  app1_macro/scraper.py  –  Macro Job Ingestion Pipeline")
    print("=" * 60)

    # Step 1 – Fetch
    raw_jobs = fetch_macro_jobs()
    if not raw_jobs:
        print("[main]    ⚠  No jobs returned. Exiting.")
        return

    # Step 2 – Cross-contamination
    jobs = filter_jobs(raw_jobs)
    if not jobs:
        print("[main]    ⚠  All listings filtered (Target-50). Exiting.")
        return

    # Step 3 – Age filter (free — no API cost)
    jobs = filter_old_jobs(jobs)
    if not jobs:
        print("[main]    ℹ  All listings were too old. Exiting.")
        return

    # Step 4 – Liveness check (cheap HTTP HEAD)
    jobs = filter_dead_links(jobs)
    if not jobs:
        print("[main]    ℹ  All listings had dead links. Exiting.")
        return

    # Step 5 – Title keyword pre-filter (free)
    kw_matched = [j for j in jobs if _title_matches_profile(j.get("title", ""))]
    skipped_kw = len(jobs) - len(kw_matched)
    if skipped_kw:
        print(f"\n[filter]  ✔ Title keyword filter: {skipped_kw} non-tech role(s) discarded "
              f"({len(kw_matched)} remaining for DeepSeek)")
    jobs = kw_matched

    if not jobs:
        print("[main]    ℹ  No tech-role matches after keyword filter. Exiting.")
        return

    # Steps 6 & 7 – Evaluate and persist
    persisted   = 0
    skipped_dup = 0
    for job in jobs:
        if job_exists_in_db(job["job_id"]):
            print(f"\n[main]    ℹ  Already in DB: {job.get('company_name')} – skipping.")
            skipped_dup += 1
            continue

        print(f"\n[main]    → '{job.get('title')}' @ {job.get('company_name')} "
              f"(posted: {job.get('posted_date') or 'unknown'})")
        evaluation = evaluate_job_with_deepseek(job)

        if evaluation is None:
            print(f"[main]    ⚠  Evaluation failed – skipping.")
            continue

        score             = evaluation["score"]
        reason            = evaluation["reason"]
        legitimacy_score  = evaluation.get("legitimacy_score", 80)
        print(f"[main]      Score: {score}/100 | Legitimacy: {legitimacy_score}/100 | {reason}")

        if score >= AI_SCORE_THRESHOLD:
            persist_job(job, score, reason, legitimacy_score)
            persisted += 1
        else:
            print(f"[main]      ↷ Score {score} below threshold ({AI_SCORE_THRESHOLD}) – discarded.")

    print("\n" + "=" * 60)
    print(f"  Pipeline complete. {persisted}/{len(jobs)} jobs persisted "
          f"({skipped_dup} duplicate(s) skipped)")
    print("=" * 60)


if __name__ == "__main__":
    run()
