"""
apply_engine.py  –  Pre-Flight Scout Engine
============================================
Approve-Then-Execute pipeline stage 2: scouts each PENDING_SCOUT job,
scrapes the live application form, uses DeepSeek to map candidate data
to every field, and saves the proposed form JSON for human approval.

Flow (per job):
  1. Poll tracker.db for status = 'PENDING_SCOUT'
  2. Navigate to the job URL (headless Chromium)
  3. Detect Workday / login-gated portals → generate email alias + password
     (TODO: OTP interception via Gmail API)
  4. Scrape all visible form fields → build a blank form schema dict
  5. Pass schema + candidate resume + knowledge_base to DeepSeek V4
  6. DeepSeek returns JSON mapping (blanks for unknown fields)
  7. Save JSON → proposed_form_data column
  8. Update status → 'PENDING_APPROVAL'  (human reviews before execution)

Run with:
    venv/bin/python3 apply_engine.py
"""

import json
import os
import re
import secrets
import sqlite3
import string
import sys
import requests
from pathlib import Path
from dotenv import load_dotenv
from pypdf import PdfReader

# Load .env from the project root
load_dotenv(Path(__file__).parent / ".env")

# OTP interceptor (monitoring/mail_listener.py)
sys.path.insert(0, str(Path(__file__).parent))
try:
    from monitoring.mail_listener import fetch_otp
except ImportError:
    def fetch_otp(timeout: int = 120, **_) -> str | None:
        print("[otp]     ⚠ mail_listener not importable — OTP interception unavailable.")
        return None

try:
    from monitoring.email_sender import (
        send_manual_apply_email, send_applied_confirmation_email
    )
except ImportError:
    def send_manual_apply_email(*_, **__) -> bool:
        print("[email]   ⚠ email_sender not importable.")
        return False
    def send_applied_confirmation_email(*_, **__) -> bool:
        return False

from playwright.sync_api import sync_playwright, Page, BrowserContext, TimeoutError as PWTimeout

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
BASE_DIR   = Path(__file__).parent
DB_PATH    = BASE_DIR / "database" / "tracker.db"
RESUME_PDF = BASE_DIR / "shared_assets" / "master_resume.pdf"

CANDIDATE_EMAIL = os.getenv("CANDIDATE_EMAIL", "kukkapalliabhiram1@gmail.com")
CANDIDATE_PHONE = os.getenv("CANDIDATE_PHONE", "+1-703-609-9429")
CANDIDATE_NAME  = os.getenv("CANDIDATE_FIRST_NAME", "Abhiram") + " " + os.getenv("CANDIDATE_LAST_NAME", "Kukkapalli")

DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
DEEPSEEK_API_URL = "https://api.deepseek.com/v1/chat/completions"
DEEPSEEK_MODEL   = "deepseek-chat"

NTFY_TOPIC       = os.getenv("NTFY_TOPIC", "pipeline_alerts_ak")
NTFY_URL         = f"https://ntfy.sh/{NTFY_TOPIC}"
TWOCAPTCHA_KEY   = os.getenv("TWOCAPTCHA_API_KEY", "")  # optional: auto-solve v2 captchas

NAV_TIMEOUT_MS   = 30_000
FIELD_TIMEOUT_MS = 5_000


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------
def poll_pending_scout() -> list[dict]:
    """Return all jobs with status = 'PENDING_SCOUT'."""
    try:
        conn = sqlite3.connect(str(DB_PATH))
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM jobs WHERE status = 'PENDING_SCOUT'"
        ).fetchall()
        conn.close()
        jobs = [dict(r) for r in rows]
        print(f"[db]      ✔ Found {len(jobs)} job(s) with status=PENDING_SCOUT.")
        return jobs
    except sqlite3.Error as exc:
        print(f"[db]      ✗ Query failed: {exc}")
        return []


def load_knowledge_base() -> list[dict]:
    """Load all rows from the knowledge_base table."""
    try:
        conn = sqlite3.connect(str(DB_PATH))
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM knowledge_base").fetchall()
        conn.close()
        kb = [dict(r) for r in rows]
        print(f"[db]      ✔ Loaded {len(kb)} knowledge_base record(s).")
        return kb
    except sqlite3.Error as exc:
        print(f"[db]      ✗ Failed to load knowledge_base: {exc}")
        return []


def save_scout_results(job_id: str, proposed_form_data: str,
                       workday_email: str = "", workday_password: str = "") -> bool:
    """
    Persist the DeepSeek-generated form mapping and any Workday credentials,
    then advance the job to PENDING_APPROVAL.
    """
    try:
        conn = sqlite3.connect(str(DB_PATH))
        conn.execute(
            """UPDATE jobs
               SET proposed_form_data = ?,
                   workday_email      = ?,
                   workday_password   = ?,
                   status             = 'PENDING_APPROVAL'
               WHERE job_id = ?""",
            (proposed_form_data, workday_email, workday_password, job_id),
        )
        conn.commit()
        conn.close()
        print(f"[db]      ✔ job_id={job_id} → PENDING_APPROVAL "
              f"| form_data={len(proposed_form_data)} chars")
        return True
    except sqlite3.Error as exc:
        print(f"[db]      ✗ Failed to save scout results for {job_id}: {exc}")
        return False


# ---------------------------------------------------------------------------
# Resume text extraction
# ---------------------------------------------------------------------------
def extract_resume_text() -> str:
    """Extract plain text from the master resume PDF."""
    if not RESUME_PDF.exists():
        print(f"[resume]  ⚠ Resume not found at {RESUME_PDF}.")
        return ""
    try:
        reader = PdfReader(str(RESUME_PDF))
        text = "\n\n".join(p.extract_text() or "" for p in reader.pages).strip()
        print(f"[resume]  ✔ Extracted {len(text):,} chars from resume.")
        return text
    except Exception as exc:
        print(f"[resume]  ✗ Failed to read resume: {exc}")
        return ""


# ---------------------------------------------------------------------------
# Workday detection & credential generation
# ---------------------------------------------------------------------------
def is_workday_portal(page: Page, url: str) -> bool:
    """Return True if the current page appears to be a Workday ATS login."""
    workday_signals = [
        "workday.com" in url.lower(),
        "myworkdayjobs.com" in url.lower(),
        page.locator("input[name='username'], input[autocomplete='username']").count() > 0,
        page.locator("[data-automation-id='email']").count() > 0,
    ]
    return any(workday_signals)


# ---------------------------------------------------------------------------
# Iframe application frame detector
# ---------------------------------------------------------------------------
_ATS_FRAME_SIGNALS = [
    "greenhouse.io",
    "job-boards.greenhouse.io",
    "ashbyhq.com",
    "lever.co",
    "workday.com",
    "myworkdayjobs.com",
    "icims.com",
    "smartrecruiters.com",
]

def _find_app_frame(page: Page):
    """
    Detect an embedded ATS iframe (Greenhouse, Ashby, Lever, etc.) and
    return the Frame object that contains the application form.
    Falls back to the main page if no ATS iframe is found.

    Returns a Frame-compatible object (Page or playwright Frame).
    """
    try:
        # Give iframes a moment to load
        page.wait_for_timeout(1500)
        for frame in page.frames:
            furl = frame.url.lower()
            if any(sig in furl for sig in _ATS_FRAME_SIGNALS) and frame != page.main_frame:
                print(f"[iframe]  ✔ ATS iframe detected: {frame.url[:70]}")
                return frame
    except Exception as exc:
        print(f"[iframe]  ⚠ Frame detection error: {exc}")
    # No ATS iframe found – use the main page
    return page


def generate_workday_credentials(company_name: str) -> tuple[str, str]:
    """
    Generate a Gmail alias and a secure password for a Workday account.

    Email format : base+company_slug@gmail.com
    Password     : random 16-char mix of letters, digits, and symbols

    # TODO: OTP interception — once the account is created, intercept the
    #       verification email via the Gmail API (using OAuth2 service account)
    #       to complete account activation without manual intervention.
    """
    # Build email alias
    base, domain = CANDIDATE_EMAIL.split("@", 1)
    slug = re.sub(r"[^a-z0-9]", "", company_name.lower())[:12]
    email = f"{base}+{slug}@{domain}"

    # Secure random password: 16 chars, at least one of each class
    alphabet = string.ascii_letters + string.digits + "!@#$%"
    while True:
        pwd = "".join(secrets.choice(alphabet) for _ in range(16))
        if (any(c.isupper() for c in pwd) and
                any(c.islower() for c in pwd) and
                any(c.isdigit() for c in pwd) and
                any(c in "!@#$%" for c in pwd)):
            break

    print(f"[workday] ✔ Generated credentials for '{company_name}':")
    print(f"          Email    : {email}")
    print(f"          Password : {pwd}")
    print(f"          # TODO   : OTP interception via Gmail API")
    return email, pwd


# ---------------------------------------------------------------------------
# Form scraping  (ctx = Page OR an ATS iframe Frame)
# ---------------------------------------------------------------------------
def scrape_form_schema(ctx) -> list[dict]:
    """
    Inspect the live page/frame and return a list of field descriptors.
    ctx can be a Playwright Page OR a Frame (e.g. a Greenhouse iframe).
    """
    schema: list[dict] = []

    def get_label(el) -> str:
        try:
            el_id = el.get_attribute("id") or ""
            if el_id:
                lbl = ctx.locator(f"label[for='{el_id}']")
                if lbl.count():
                    return lbl.first.inner_text().strip()
            for attr in ("aria-label", "placeholder", "name"):
                val = el.get_attribute(attr) or ""
                if val:
                    return val.strip()
        except Exception:
            pass
        return ""

    for selector in ["input[type='text']", "input[type='email']",
                     "input[type='tel']",  "input[type='number']",
                     "input[type='url']",  "input:not([type])"]:
        try:
            for el in ctx.locator(selector).all():
                if el.get_attribute("hidden") is not None:
                    continue
                schema.append({
                    "label":    get_label(el),
                    "id":       el.get_attribute("id") or el.get_attribute("name") or "",
                    "type":     "text",
                    "required": el.get_attribute("required") is not None,
                    "options":  [],
                    "proposed": "",
                })
        except Exception:
            pass

    try:
        for el in ctx.locator("textarea").all():
            schema.append({
                "label":    get_label(el),
                "id":       el.get_attribute("id") or el.get_attribute("name") or "",
                "type":     "textarea",
                "required": el.get_attribute("required") is not None,
                "options":  [],
                "proposed": "",
            })
    except Exception:
        pass

    try:
        for el in ctx.locator("select").all():
            sel_id = el.get_attribute("id") or ""
            options = [o.inner_text().strip()
                       for o in ctx.locator(f"select#{sel_id} option").all()
                       if o.inner_text().strip()] if sel_id else []
            schema.append({
                "label":    get_label(el),
                "id":       sel_id or el.get_attribute("name") or "",
                "type":     "select",
                "required": el.get_attribute("required") is not None,
                "options":  options,
                "proposed": "",
            })
    except Exception:
        pass

    try:
        radio_groups: dict[str, dict] = {}
        for el in ctx.locator("input[type='radio']").all():
            name = el.get_attribute("name") or el.get_attribute("id") or "radio"
            if name not in radio_groups:
                radio_groups[name] = {
                    "label":    get_label(el) or name,
                    "id":       name,
                    "type":     "radio",
                    "required": el.get_attribute("required") is not None,
                    "options":  [],
                    "proposed": "",
                }
            val = el.get_attribute("value") or ""
            if val:
                radio_groups[name]["options"].append(val)
        schema.extend(radio_groups.values())
    except Exception:
        pass

    seen: set[str] = set()
    unique: list[dict] = []
    for field in schema:
        key = field["id"] or field["label"]
        if key and key not in seen:
            seen.add(key)
            unique.append(field)

    print(f"[scraper] ✔ Scraped {len(unique)} form field(s).")
    return unique


# ---------------------------------------------------------------------------
# DeepSeek form mapping
# ---------------------------------------------------------------------------
DEEPSEEK_SYSTEM = """\
You are a precise job-application form-filling assistant.

Given:
1. A JSON array of form fields (each has "label", "id", "type", "options", "proposed")
2. The candidate's resume text
3. A knowledge_base array of {"question_signature": "...", "human_answer": "..."} pairs

Your task:
- For each field, fill in the "proposed" value using the most relevant data from the resume
  or knowledge_base.
- If a knowledge_base entry matches the field label (case-insensitive), always prefer that answer.
- If you do NOT have enough information to answer a field, leave "proposed" as an empty string "".
- Do NOT invent data. Do NOT guess.
- For select/radio fields, choose only from the provided "options" list.

Return ONLY a valid JSON array — the same structure as the input, with "proposed" filled in.
No markdown fences, no explanation outside the JSON array.
"""


def deepseek_map_form(form_schema: list[dict], resume_text: str,
                      knowledge_base: list[dict]) -> list[dict]:
    """
    Ask DeepSeek to map candidate data to the scraped form schema.
    Returns the schema with 'proposed' values filled in, or the original on failure.
    """
    if not DEEPSEEK_API_KEY:
        print("[deepseek] ⚠ DEEPSEEK_API_KEY not set – returning unmapped schema.")
        return form_schema

    if not form_schema:
        print("[deepseek] ⚠ Empty form schema – skipping mapping.")
        return form_schema

    user_content = json.dumps({
        "form_fields":     form_schema,
        "candidate_resume": resume_text[:6000],   # cap to avoid token overflow
        "knowledge_base":  knowledge_base,
    }, indent=2)

    payload = {
        "model": DEEPSEEK_MODEL,
        "messages": [
            {"role": "system", "content": DEEPSEEK_SYSTEM},
            {"role": "user",   "content": user_content},
        ],
        "temperature": 0.1,
        "max_tokens":  4096,
    }
    headers = {
        "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
        "Content-Type":  "application/json",
    }

    try:
        resp = requests.post(DEEPSEEK_API_URL, headers=headers, json=payload, timeout=60)
        resp.raise_for_status()
        raw = resp.json()["choices"][0]["message"]["content"].strip()

        # Strip markdown fences if model adds them
        if raw.startswith("```"):
            raw = re.sub(r"^```[a-z]*\n?", "", raw).rstrip("`").strip()

        mapped = json.loads(raw)
        filled = sum(1 for f in mapped if f.get("proposed"))
        print(f"[deepseek] ✔ Mapped {filled}/{len(mapped)} field(s).")
        return mapped

    except requests.exceptions.Timeout:
        print("[deepseek] ✗ Request timed out.")
    except requests.exceptions.HTTPError as exc:
        print(f"[deepseek] ✗ HTTP error: {exc}")
    except (json.JSONDecodeError, KeyError) as exc:
        print(f"[deepseek] ✗ Failed to parse response: {exc}")
    except Exception as exc:
        print(f"[deepseek] ✗ Unexpected error: {exc}")

    return form_schema   # Return unmapped schema as fallback


# ---------------------------------------------------------------------------
# reCAPTCHA helpers
# ---------------------------------------------------------------------------
def _solve_recaptcha_v2(page: Page, site_key: str, page_url: str) -> bool:
    """
    Solve a reCAPTCHA v2 checkbox using 2captcha service.

    How it works (completely automated, no window needed):
      1. Send the sitekey + pageurl to 2captcha's workers
      2. A human worker solves it within 30-60 seconds
      3. 2captcha returns a token string
      4. We inject that token into g-recaptcha-response and submit

    Cost: ~$0.002 per solve. Set TWOCAPTCHA_API_KEY in .env to enable.
    """
    if not TWOCAPTCHA_KEY:
        print("[captcha] ⚠ TWOCAPTCHA_API_KEY not set — cannot solve v2 reCAPTCHA automatically.")
        print("[captcha]   Add TWOCAPTCHA_API_KEY=<your_key> to .env  (get key at 2captcha.com)")
        return False

    print(f"[captcha] 🤖 Sending reCAPTCHA v2 to 2captcha for solving …")
    try:
        # Step 1: Submit the CAPTCHA task
        resp = requests.post(
            "http://2captcha.com/in.php",
            data={
                "key":       TWOCAPTCHA_KEY,
                "method":    "userrecaptcha",
                "googlekey": site_key,
                "pageurl":   page_url,
                "json":      "1",
            },
            timeout=15,
        )
        result = resp.json()
        if result.get("status") != 1:
            print(f"[captcha] ✗ 2captcha submission failed: {result}")
            return False
        task_id = result["request"]
        print(f"[captcha] ✔ Task submitted (id={task_id}). Waiting for solver …")

        # Step 2: Poll for the solution (up to 90s)
        import time
        for attempt in range(18):
            time.sleep(5)
            poll = requests.get(
                "http://2captcha.com/res.php",
                params={"key": TWOCAPTCHA_KEY, "action": "get", "id": task_id, "json": "1"},
                timeout=10,
            ).json()
            if poll.get("status") == 1:
                token = poll["request"]
                print(f"[captcha] ✔ reCAPTCHA solved! Token length: {len(token)}")
                # Step 3: Inject the token into g-recaptcha-response
                page.evaluate(f"""
                    document.getElementById('g-recaptcha-response').value = '{token}';
                    document.querySelector('[name="g-recaptcha-response"]') &&
                        (document.querySelector('[name="g-recaptcha-response"]').value = '{token}');
                """)
                return True
            if poll.get("request") != "CAPCHA_NOT_READY":
                print(f"[captcha] ✗ 2captcha error: {poll}")
                return False
            print(f"[captcha] ⏳ Still solving … ({(attempt+1)*5}s)")

        print("[captcha] ✗ Timed out waiting for 2captcha.")
        return False
    except Exception as exc:
        print(f"[captcha] ✗ 2captcha error: {exc}")
        return False


def _handle_recaptcha(page: Page, ctx) -> bool:
    """
    Detect reCAPTCHA type and handle appropriately.
    - v3 (invisible): already auto-scored by JS in the browser → nothing to do → return True
    - v2 (checkbox): use 2captcha if TWOCAPTCHA_API_KEY is set, else warn and continue
    Returns True if safe to proceed with submission.
    """
    # Detect v2 checkbox reCAPTCHA (visible iframe)
    v2_iframe = page.locator("iframe[src*='recaptcha'][src*='anchor']")
    if v2_iframe.count() == 0:
        return True   # No v2 reCAPTCHA — v3 is invisible and auto-handled

    # Extract sitekey from iframe src
    try:
        iframe_src = v2_iframe.first.get_attribute("src") or ""
        m = re.search(r"[?&]k=([^&]+)", iframe_src)
        site_key = m.group(1) if m else ""
    except Exception:
        site_key = ""

    if not site_key:
        print("[captcha] ⚠ v2 reCAPTCHA detected but sitekey not found — trying submission anyway.")
        return True

    print(f"[captcha] 🔒 reCAPTCHA v2 detected (sitekey={site_key[:20]}…)")

    if not TWOCAPTCHA_KEY:
        # No 2captcha key → just attempt the submission anyway.
        # Most modern ATS (Greenhouse, Ashby, Lever) use v3 invisible which never reaches here.
        # If v2 is present and no key is set, submit anyway — worst case the portal rejects it.
        print("[captcha] ℹ  No TWOCAPTCHA_API_KEY set — submitting without solving v2 reCAPTCHA.")
        print("[captcha]    (Most Greenhouse/Ashby/Lever jobs use v3 invisible = no CAPTCHA needed)")
        return True   # proceed with submission attempt

    return _solve_recaptcha_v2(page, site_key, page.url)


# ---------------------------------------------------------------------------
# ntfy.sh helper
# ---------------------------------------------------------------------------
def _ascii(value: str) -> str:
    return value.encode("ascii", errors="replace").decode("ascii")


def notify(company: str, message: str) -> None:
    try:
        requests.post(
            NTFY_URL,
            data=message.encode("utf-8"),
            headers={
                "Title":    _ascii(f"Scout - {company}"),
                "Priority": "default",
                "Tags":     "mag,robot",
            },
            timeout=10,
        )
    except Exception as exc:
        print(f"[ntfy]    ⚠ Alert failed: {exc}")


# ---------------------------------------------------------------------------
# Per-job scout logic
# ---------------------------------------------------------------------------
def scout_job(context: BrowserContext, job: dict,
              resume_text: str, knowledge_base: list[dict]) -> None:
    """
    Open the job URL, detect ATS type, scrape form, map with DeepSeek,
    save results, and advance status to PENDING_APPROVAL.
    """
    job_id  = job["job_id"]
    company = job.get("company_name", "Unknown")
    title   = job.get("title", "Unknown Role")
    url     = job.get("job_url", "")

    print(f"\n{'─' * 60}")
    print(f"[scout]   → {company} | {title}")
    print(f"[scout]     URL: {url}")

    workday_email = workday_password = ""
    page = context.new_page()

    try:
        # ── Guard: skip mock/placeholder URLs ────────────────────────────────
        if not url or "example.com" in url or url.startswith("https://www.google.com/search"):
            print(f"[scout]   ⚠ Placeholder/redirect URL — cannot scrape. Saving empty form data.")
            save_scout_results(job_id, json.dumps([]), "", "")
            return

        # ── Navigate ──────────────────────────────────────────────────────────
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            page.wait_for_load_state("networkidle", timeout=15_000)
        except PWTimeout:
            print(f"[scout]   ⚠ Page load timeout for {company} — saving empty schema.")
            save_scout_results(job_id, json.dumps([]), "", "")
            return

        print(f"[scout]     Page title: {page.title()!r}")

        # ── Workday credential generation ─────────────────────────────────────
        if is_workday_portal(page, page.url):
            print(f"[scout]   🔐 Workday portal detected for {company}.")
            workday_email, workday_password = generate_workday_credentials(company)
            # Save credentials immediately (so they're available even if scraping fails)
            conn = sqlite3.connect(str(DB_PATH))
            conn.execute(
                "UPDATE jobs SET workday_email=?, workday_password=? WHERE job_id=?",
                (workday_email, workday_password, job_id),
            )
            conn.commit()
            conn.close()

        # ── Detect ATS iframe (Greenhouse / Ashby / Lever embedded forms) ──────
        app_frame = _find_app_frame(page)

        # ── Form scraping ─────────────────────────────────────────────────────
        form_schema = scrape_form_schema(app_frame)

        if not form_schema:
            print(f"[scout]   ⚠ No form fields found — trying main page as fallback.")
            if app_frame is not page:
                form_schema = scrape_form_schema(page)
        if not form_schema:
            print(f"[scout]   ⚠ Still no fields — may require login or JS rendering.")
            notify(company, f"Scout: no form fields found at {company} ({title}). Manual check needed.")

        # ── DeepSeek mapping ──────────────────────────────────────────────────
        mapped_schema = deepseek_map_form(form_schema, resume_text, knowledge_base)

        # ── Save results ──────────────────────────────────────────────────────
        save_scout_results(
            job_id,
            proposed_form_data=json.dumps(mapped_schema, indent=2),
            workday_email=workday_email,
            workday_password=workday_password,
        )

        filled_count = sum(1 for f in mapped_schema if f.get("proposed"))
        total_fields = len(mapped_schema)
        print(f"[scout]   ✔ Scouted {company}: {filled_count}/{total_fields} fields mapped → PENDING_APPROVAL")

    except Exception as exc:
        print(f"[scout]   ✗ Unexpected error for {company}: {exc}")
        # Still advance to PENDING_APPROVAL with whatever we have
        save_scout_results(job_id, json.dumps([]), workday_email, workday_password)

    finally:
        try:
            page.close()
        except Exception:
            pass


# ===========================================================================
# EXECUTION ENGINE  –  APPROVED_FOR_AUTO_APPLY → APPLIED
# ===========================================================================

def poll_approved_jobs() -> list[dict]:
    """Return all jobs with status = 'APPROVED_FOR_AUTO_APPLY'."""
    try:
        conn = sqlite3.connect(str(DB_PATH))
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM jobs WHERE status = 'APPROVED_FOR_AUTO_APPLY'"
        ).fetchall()
        conn.close()
        jobs = [dict(r) for r in rows]
        print(f"[db]      ✔ Found {len(jobs)} job(s) with status=APPROVED_FOR_AUTO_APPLY.")
        return jobs
    except sqlite3.Error as exc:
        print(f"[db]      ✗ Query failed: {exc}")
        return []


def mark_applied(job_id: str) -> None:
    """Advance a job to APPLIED."""
    try:
        conn = sqlite3.connect(str(DB_PATH))
        conn.execute("UPDATE jobs SET status='APPLIED' WHERE job_id=?", (job_id,))
        conn.commit()
        conn.close()
        print(f"[db]      ✔ job_id={job_id} → APPLIED")
    except sqlite3.Error as exc:
        print(f"[db]      ✗ Failed to mark applied: {exc}")


def find_resume_pdf(company: str, job_id: str) -> Path | None:
    """Locate the tailored PDF for this job in tailored_resumes/."""
    pdf_dir  = BASE_DIR / "tailored_resumes"
    safe_co  = re.sub(r"[^\w\-]", "_", company).strip("_")
    candidate = pdf_dir / f"{safe_co}_{job_id}.pdf"
    if candidate.exists():
        return candidate
    # Fallback: any PDF containing the job_id
    matches = list(pdf_dir.glob(f"*{job_id}*.pdf")) if pdf_dir.exists() else []
    return matches[0] if matches else None


# ---------------------------------------------------------------------------
# Workday login + OTP interception
# ---------------------------------------------------------------------------
OTP_SELECTORS = [
    "input[name='verificationCode']",
    "input[placeholder*='code' i]",
    "input[placeholder*='otp' i]",
    "input[aria-label*='verification' i]",
    "input[aria-label*='code' i]",
    "[data-automation-id='verificationCode']",
]


def _is_otp_screen(page: Page) -> bool:
    """Return True if any known OTP input is visible on the page."""
    for sel in OTP_SELECTORS:
        try:
            if page.locator(sel).count() > 0:
                return True
        except Exception:
            pass
    return False


def _handle_otp(page: Page) -> bool:
    """
    Detect OTP screen → call mail_listener → inject code.
    Returns True if OTP was successfully injected (or screen not detected).
    """
    if not _is_otp_screen(page):
        return True  # No OTP required

    print("[exec]    🔒 OTP screen detected — polling Gmail …")
    code = fetch_otp(timeout=120, poll_interval=5)
    if not code:
        print("[exec]    ✗ OTP not received — cannot proceed.")
        return False

    for sel in OTP_SELECTORS:
        try:
            loc = page.locator(sel)
            if loc.count() > 0:
                loc.first.fill(code)
                print(f"[exec]    ✔ OTP '{code}' injected into {sel}")
                # Click Verify / Continue button
                for btn_text in ["Verify", "Continue", "Submit", "Confirm"]:
                    btn = page.get_by_role("button", name=re.compile(btn_text, re.IGNORECASE))
                    if btn.count() > 0:
                        btn.first.click()
                        page.wait_for_load_state("networkidle", timeout=15_000)
                        break
                return True
        except Exception:
            pass
    return False


def _workday_login(page: Page, wd_email: str, wd_password: str) -> bool:
    """
    Attempt to log in to a Workday portal using the stored credentials.
    Returns True if login appears successful.
    """
    print(f"[exec]    🔐 Logging in to Workday as {wd_email} …")
    try:
        # Fill email / username
        for email_sel in [
            "[data-automation-id='email']",
            "input[name='username']",
            "input[type='email']",
            "input[autocomplete='username']",
        ]:
            loc = page.locator(email_sel)
            if loc.count() > 0:
                loc.first.fill(wd_email)
                break

        # Click Sign In / Next to proceed to password field
        for btn_text in ["Sign In", "Next", "Continue"]:
            btn = page.get_by_role("button", name=re.compile(btn_text, re.IGNORECASE))
            if btn.count() > 0:
                btn.first.click()
                page.wait_for_timeout(2000)
                break

        # Fill password
        for pw_sel in [
            "input[type='password']",
            "[data-automation-id='password']",
            "input[name='password']",
        ]:
            loc = page.locator(pw_sel)
            if loc.count() > 0:
                loc.first.fill(wd_password)
                break

        # Submit login
        for btn_text in ["Sign In", "Log In", "Submit", "Next"]:
            btn = page.get_by_role("button", name=re.compile(btn_text, re.IGNORECASE))
            if btn.count() > 0:
                btn.first.click()
                page.wait_for_load_state("networkidle", timeout=20_000)
                break

        # Handle OTP if triggered by login
        return _handle_otp(page)

    except Exception as exc:
        print(f"[exec]    ✗ Workday login error: {exc}")
        return False


# ---------------------------------------------------------------------------
# Form injection  (ctx = Page OR ATS iframe Frame)
# ---------------------------------------------------------------------------
def _inject_form_data(ctx, form_fields: list[dict]) -> int:
    """Fill all proposed fields in ctx (Page or Frame). Returns filled count."""
    filled = 0
    for field in form_fields:
        value = field.get("proposed", "").strip()
        fid   = field.get("id", "")
        ftype = field.get("type", "text")
        label = field.get("label", "")

        if not value:
            continue

        locators_to_try = []
        if fid:
            locators_to_try += [f"#{fid}", f"[name='{fid}']"]
        if label:
            locators_to_try += [f"[aria-label='{label}']", f"[placeholder='{label}']"]

        for sel in locators_to_try:
            try:
                loc = ctx.locator(sel)
                if loc.count() == 0:
                    continue
                el = loc.first
                if ftype == "select":
                    el.select_option(label=value)
                elif ftype == "radio":
                    ctx.locator(f"input[name='{fid}'][value='{value}']").check()
                else:
                    el.fill(value)
                print(f"[form]    ✔ '{label or fid}' ← '{value[:40]}'")
                filled += 1
                break
            except Exception as exc:
                print(f"[form]    ⚠ Could not fill '{label or fid}' via {sel}: {exc}")

    total_proposed = len([f for f in form_fields if f.get("proposed")])
    print(f"[form]    ✔ Injected {filled}/{total_proposed} field(s).")
    return filled


def _upload_resume(ctx, pdf_path: Path) -> bool:
    """Upload the PDF resume via a file input in ctx (Page or Frame)."""
    try:
        file_input = ctx.locator("input[type='file']")
        if file_input.count() == 0:
            print("[form]    ⚠ No file input found — skipping resume upload.")
            return False
        file_input.first.set_input_files(str(pdf_path))
        print(f"[form]    ✔ Resume uploaded: {pdf_path.name}")
        return True
    except Exception as exc:
        print(f"[form]    ✗ Resume upload failed: {exc}")
        return False


def _inject_cover_letter(ctx, cover_letter: str) -> bool:
    """Find a cover-letter textarea in ctx and fill it. Returns True if injected."""
    if not cover_letter:
        return False
    for sel in ["textarea[name*='cover' i]", "textarea[id*='cover' i]",
                "textarea[aria-label*='cover' i]", "textarea[placeholder*='cover' i]",
                "textarea[data-automation-id*='cover' i]"]:
        try:
            loc = ctx.locator(sel)
            if loc.count() > 0:
                loc.first.fill(cover_letter)
                print(f"[form]    ✔ Cover letter injected via {sel} ({len(cover_letter)} chars).")
                return True
        except Exception:
            pass
    try:
        textareas = ctx.locator("textarea").all()
        if textareas:
            textareas[-1].fill(cover_letter)
            print(f"[form]    ✔ Cover letter injected into last textarea.")
            return True
    except Exception:
        pass
    print("[form]    ⚠ No cover letter textarea found.")
    return False


def _submit_application(ctx, page: Page) -> bool:
    """
    Click Submit/Apply in ctx (the ATS frame or page).
    Also tries main page as fallback.  Returns True if clicked.
    """
    submit_texts = ["Submit Application", "Apply Now", "Submit", "Apply", "Send Application"]
    for target in ([ctx] if ctx is not page else []) + [page]:
        for text in submit_texts:
            try:
                btn = target.get_by_role("button", name=re.compile(text, re.IGNORECASE))
                if btn.count() > 0:
                    btn.first.click()
                    page.wait_for_load_state("networkidle", timeout=20_000)
                    print(f"[form]    ✔ Clicked submit button: '{text}'")
                    return True
            except Exception:
                pass
        try:
            sub = target.locator("input[type='submit']")
            if sub.count() > 0:
                sub.first.click()
                page.wait_for_load_state("networkidle", timeout=20_000)
                print("[form]    ✔ Clicked input[type=submit].")
                return True
        except Exception:
            pass
    print("[form]    ⚠ No submit button found.")
    return False


# ---------------------------------------------------------------------------
# Per-job execution
# ---------------------------------------------------------------------------
def execute_job(context: BrowserContext, job: dict) -> bool:
    """
    Full execution for one APPROVED_FOR_AUTO_APPLY job:
      navigate → login → OTP → inject form → upload PDF → paste CL → submit → APPLIED

    Returns True on successful submission.
    """
    job_id   = job["job_id"]
    company  = job.get("company_name", "Unknown")
    title    = job.get("title", "Unknown Role")
    url      = job.get("job_url", "")
    wd_email = job.get("workday_email") or ""
    wd_pwd   = job.get("workday_password") or ""
    cl_text  = job.get("cover_letter") or ""

    raw_form = job.get("proposed_form_data") or "[]"
    try:
        form_fields: list[dict] = json.loads(raw_form)
    except (json.JSONDecodeError, TypeError):
        form_fields = []

    pdf_path = find_resume_pdf(company, job_id)

    print(f"\n{'─' * 60}")
    print(f"[exec]    → {company} | {title}")
    print(f"[exec]      URL     : {url}")
    print(f"[exec]      Fields  : {len(form_fields)}")
    print(f"[exec]      Resume  : {pdf_path.name if pdf_path else 'NOT FOUND'}")
    print(f"[exec]      Cover L : {len(cl_text)} chars")

    page = context.new_page()
    try:
        # ── Guard ─────────────────────────────────────────────────────────────
        if not url or "example.com" in url:
            print(f"[exec]    ⚠ Placeholder URL — skipping execution.")
            mark_applied(job_id)   # Still mark applied to clear the queue
            return False

        # ── Navigate ──────────────────────────────────────────────────────────
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            page.wait_for_load_state("networkidle", timeout=15_000)
        except PWTimeout:
            print(f"[exec]    ⚠ Page load timeout for {company}.")
            return False

        print(f"[exec]      Page: {page.title()!r}")

        # ── Workday login ─────────────────────────────────────────────────────
        if is_workday_portal(page, page.url) and wd_email and wd_pwd:
            if not _workday_login(page, wd_email, wd_pwd):
                print(f"[exec]    ✗ Login failed for {company} — aborting.")
                notify(company, f"Execution: login failed at {company} ({title}). Manual intervention needed.")
                return False

        # ── Re-check for standalone OTP screen (post-nav) ─────────────────────
        if not _handle_otp(page):
            print(f"[exec]    ✗ OTP failed for {company} — aborting.")
            return False

        # ── Detect ATS iframe for form filling ────────────────────────────────
        app_frame = _find_app_frame(page)

        # ── Inject form data ──────────────────────────────────────────────────
        if form_fields:
            _inject_form_data(app_frame, form_fields)

        # ── Upload resume ─────────────────────────────────────────────────────
        if pdf_path:
            _upload_resume(app_frame, pdf_path)
        else:
            print(f"[exec]    ⚠ No tailored PDF found — uploading master resume as fallback.")
            if RESUME_PDF.exists():
                _upload_resume(app_frame, RESUME_PDF)

        # ── Inject cover letter ───────────────────────────────────────────────
        _inject_cover_letter(app_frame, cl_text)

        # ── Submit ────────────────────────────────────────────────────────────
        submitted = _submit_application(app_frame, page)

        # ── Mark APPLIED ──────────────────────────────────────────────────────
        mark_applied(job_id)
        if submitted:
            print(f"[exec]    ✅ Application SUBMITTED — {company} | {title}")
            send_applied_confirmation_email(
                company=company, title=title, job_url=url,
                form_fields=form_fields, pdf_path=pdf_path,
            )
        else:
            print(f"[exec]    ⚠ Submit button not found — sending manual-apply email.")
            notify(company, f"No submit button at {company} ({title}). Manual apply needed.")
            send_manual_apply_email(
                company=company, title=title, job_url=url,
                cover_letter=cl_text, form_fields=form_fields,
                pdf_path=pdf_path,
                reason="Submit button not found — please apply using the details below",
            )
        return submitted

    except Exception as exc:
        print(f"[exec]    ✗ Unexpected error for {company}: {exc}")
        notify(company, f"Execution error at {company} ({title}): {exc}")
        send_manual_apply_email(
            company=company, title=title, job_url=url,
            cover_letter=cl_text, form_fields=form_fields,
            pdf_path=pdf_path,
            reason=f"Unexpected error: {exc}",
        )
        return False
    finally:
        try:
            page.close()
        except Exception:
            pass


# ===========================================================================
# Main orchestration — Scout phase + Execution phase
# ===========================================================================
def _make_browser_context(pw):
    """Create a shared headless Chromium browser context."""
    browser = pw.chromium.launch(
        headless=True,
        args=[
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "--disable-dev-shm-usage",
            "--disable-blink-features=AutomationControlled",
        ],
    )
    return browser, browser.new_context(
        viewport={"width": 1280, "height": 900},
        user_agent=(
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
    )


def run_scout():
    """Phase 1: PENDING_SCOUT → PENDING_APPROVAL"""
    print("=" * 60)
    print("  Phase 1 — Pre-Flight Scout  (PENDING_SCOUT → PENDING_APPROVAL)")
    print("=" * 60)

    jobs = poll_pending_scout()
    if not jobs:
        print("[scout]   ℹ  No PENDING_SCOUT jobs.")
        return 0

    resume_text    = extract_resume_text()
    knowledge_base = load_knowledge_base()

    with sync_playwright() as pw:
        browser, context = _make_browser_context(pw)
        for idx, job in enumerate(jobs, start=1):
            print(f"\n[main]    Scout {idx}/{len(jobs)}")
            scout_job(context, job, resume_text, knowledge_base)
        context.close()
        browser.close()

    print(f"\n[scout]   ✔ Scout phase complete. {len(jobs)} job(s) → PENDING_APPROVAL.")
    return len(jobs)


def run_execution():
    """Phase 2: APPROVED_FOR_AUTO_APPLY → APPLIED"""
    print("=" * 60)
    print("  Phase 2 — Execution Engine  (APPROVED_FOR_AUTO_APPLY → APPLIED)")
    print("=" * 60)

    jobs = poll_approved_jobs()
    if not jobs:
        print("[exec]    ℹ  No APPROVED_FOR_AUTO_APPLY jobs.")
        return 0

    applied = 0
    with sync_playwright() as pw:
        browser, context = _make_browser_context(pw)
        for idx, job in enumerate(jobs, start=1):
            print(f"\n[main]    Execute {idx}/{len(jobs)}")
            if execute_job(context, job):
                applied += 1
        context.close()
        browser.close()

    print("\n" + "=" * 60)
    print(f"  Execution complete. {applied}/{len(jobs)} application(s) submitted.")
    print("=" * 60)
    return applied


def run():
    """
    Run both pipeline phases sequentially:
      1. Scout: PENDING_SCOUT → PENDING_APPROVAL
      2. Execute: APPROVED_FOR_AUTO_APPLY → APPLIED

    Pass --scout-only or --execute-only as CLI args to run a single phase.
    """
    mode = sys.argv[1] if len(sys.argv) > 1 else "both"

    if mode in ("--scout-only", "scout"):
        run_scout()
    elif mode in ("--execute-only", "execute", "exec"):
        run_execution()
    else:
        scouted  = run_scout()
        executed = run_execution()
        print(f"\n[done]    Pipeline run complete: {scouted} scouted, {executed} applied.")


if __name__ == "__main__":
    run()
