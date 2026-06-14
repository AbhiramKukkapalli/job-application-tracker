"""
monitoring/mail_listener.py
===========================
Gmail IMAP OTP interceptor for the Approve-Then-Execute pipeline.

Connects to Gmail via IMAP-over-SSL, scans recent unread emails from
Workday / ATS senders, extracts a 6-digit verification code, and returns it.

Required .env keys:
    GMAIL_USER         = yourname@gmail.com
    GMAIL_APP_PASSWORD = xxxx xxxx xxxx xxxx   (Gmail App Password, NOT your login pw)

Run standalone to test:
    venv/bin/python3 monitoring/mail_listener.py
"""

import email
import email.header
import email.message
import imaplib
import os
import re
import time
from pathlib import Path
from dotenv import load_dotenv

# Load .env from the project root (parent of monitoring/)
load_dotenv(Path(__file__).parent.parent / ".env")

GMAIL_USER     = os.getenv("GMAIL_USER", "")
GMAIL_APP_PASS = os.getenv("GMAIL_APP_PASSWORD", "")

IMAP_HOST = "imap.gmail.com"
IMAP_PORT = 993

# ── Sender / subject signals that identify ATS verification emails ────────────
ATS_SIGNALS = [
    "workday",
    "myworkday",
    "greenhouse.io",
    "lever.co",
    "jobvite",
    "taleo",
    "icims",
    "smartrecruiters",
    "successfactors",
    "brassring",
    "noreply",
    "no-reply",
    "donotreply",
    "verify",
    "verification",
    "confirm",
]

# Matches a standalone 6-digit code (OTP / verification code)
OTP_PATTERN = re.compile(r"(?<!\d)(\d{6})(?!\d)")


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def fetch_otp(timeout: int = 120, poll_interval: int = 5) -> str | None:
    """
    Poll Gmail inbox until a 6-digit OTP from an ATS sender is found.

    Args:
        timeout:       Maximum seconds to wait before giving up (default 120).
        poll_interval: Seconds between IMAP checks (default 5).

    Returns:
        The 6-digit code as a string, or None if the timeout expires.
    """
    if not GMAIL_USER or not GMAIL_APP_PASS:
        print("[otp]     ⚠  GMAIL_USER or GMAIL_APP_PASSWORD not set — cannot intercept OTP.")
        print("[otp]         Set these in .env:")
        print("[otp]         GMAIL_USER=you@gmail.com")
        print("[otp]         GMAIL_APP_PASSWORD=xxxx xxxx xxxx xxxx")
        return None

    deadline = time.time() + timeout
    print(f"[otp]     🔍 Polling Gmail ({GMAIL_USER}) for OTP (timeout={timeout}s) …")

    while time.time() < deadline:
        try:
            code = _scan_inbox()
            if code:
                print(f"[otp]     ✔ OTP extracted: {code}")
                return code
        except imaplib.IMAP4.error as exc:
            print(f"[otp]     ✗ IMAP authentication / protocol error: {exc}")
            return None          # Credentials wrong → no point retrying
        except OSError as exc:
            print(f"[otp]     ✗ Network error: {exc}")
        except Exception as exc:
            print(f"[otp]     ✗ Unexpected error: {exc}")

        remaining = max(0, int(deadline - time.time()))
        if remaining > 0:
            print(f"[otp]     ⏳ No OTP yet — retrying in {poll_interval}s ({remaining}s left) …")
            time.sleep(poll_interval)

    print("[otp]     ✗ Timeout expired — OTP not received within the window.")
    return None


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------
def _scan_inbox() -> str | None:
    """
    Open one IMAP connection, search UNSEEN messages, and return the first
    6-digit code found in an email that looks like an ATS verification mail.
    """
    with imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT) as mail:
        mail.login(GMAIL_USER, GMAIL_APP_PASS)
        mail.select("INBOX")

        # Fetch all UNSEEN message IDs
        status, data = mail.search(None, "UNSEEN")
        if status != "OK" or not data[0]:
            return None

        msg_ids = data[0].split()
        # Process newest first; cap at 20 to avoid long delays
        for msg_id in reversed(msg_ids[-20:]):
            status, msg_data = mail.fetch(msg_id, "(RFC822)")
            if status != "OK" or not msg_data or not msg_data[0]:
                continue

            raw  = msg_data[0][1]
            msg  = email.message_from_bytes(raw)
            from_hdr = _decode_header_value(msg.get("From", "")).lower()
            subj_hdr = _decode_header_value(msg.get("Subject", "")).lower()

            # Gate: only process emails that look like ATS verification mails
            if not any(sig in from_hdr or sig in subj_hdr for sig in ATS_SIGNALS):
                continue

            body  = _extract_text_body(msg)
            match = OTP_PATTERN.search(body)
            if match:
                otp = match.group(1)
                # Mark as read so we don't re-process it
                mail.store(msg_id, "+FLAGS", r"\Seen")
                print(f"[otp]     📧 From: {from_hdr[:60]}")
                print(f"[otp]     📧 Subject: {subj_hdr[:60]}")
                return otp

    return None


def _decode_header_value(raw_value: str) -> str:
    """Decode a (possibly encoded) email header value to a plain string."""
    try:
        parts = email.header.decode_header(raw_value)
        decoded = []
        for part, charset in parts:
            if isinstance(part, bytes):
                decoded.append(part.decode(charset or "utf-8", errors="replace"))
            else:
                decoded.append(str(part))
        return " ".join(decoded)
    except Exception:
        return raw_value


def _extract_text_body(msg: email.message.Message) -> str:
    """Walk a (potentially multipart) message and return all text/plain parts."""
    parts: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                payload = part.get_payload(decode=True)
                if payload:
                    parts.append(payload.decode("utf-8", errors="replace"))
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            parts.append(payload.decode("utf-8", errors="replace"))
    return "\n".join(parts)


# ===========================================================================
# Application Status Monitor
# ===========================================================================

# Keywords → new job status mappings (checked in order — first match wins)
STATUS_KEYWORDS: list[tuple[str, list[str]]] = [
    ("OFFER_RECEIVED",        ["offer letter", "pleased to offer", "offer of employment",
                               "congratulations on your offer", "extend an offer"]),
    ("INTERVIEW_SCHEDULED",   ["interview", "schedule a call", "let's chat",
                               "phone screen", "technical screen", "hiring manager call",
                               "virtual interview", "onsite interview"]),
    ("ASSESSMENT_SENT",       ["coding challenge", "take-home", "assessment",
                               "hackerrank", "codesignal", "technical assessment",
                               "skills test"]),
    ("REJECTED",              ["unfortunately", "not moving forward", "not selected",
                               "decided to move forward with other", "not a fit",
                               "filled the position", "keep your resume on file",
                               "we regret", "not to offer"]),
]


def scan_application_updates(db_path: str = "") -> dict[str, str]:
    """
    Scan the Gmail inbox for emails that indicate a change in application status.

    Matches emails against company names stored in tracker.db, detects status
    keywords, and updates the DB for any matches found.

    Returns a dict of {job_id: new_status} for every record that was updated.
    """
    import sqlite3
    from pathlib import Path as _Path

    if not db_path:
        db_path = str(_Path(__file__).parent.parent / "database" / "tracker.db")

    if not GMAIL_USER or not GMAIL_APP_PASS:
        print("[status]  ⚠  GMAIL credentials not set — skipping status scan.")
        return {}

    # Load all EMAILED/APPLIED jobs from DB (only ones we actually submitted)
    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT job_id, company_name, title, status FROM jobs "
            "WHERE status IN ('EMAILED','APPLIED','ASSESSMENT_SENT','INTERVIEW_SCHEDULED')"
        ).fetchall()
        conn.close()
        tracked_jobs = [dict(r) for r in rows]
    except sqlite3.Error as exc:
        print(f"[status]  ✗ DB read error: {exc}")
        return {}

    if not tracked_jobs:
        print("[status]  ℹ  No trackable jobs (EMAILED/APPLIED) in DB.")
        return {}

    print(f"[status]  🔍 Scanning Gmail for updates on {len(tracked_jobs)} tracked job(s) …")

    updates: dict[str, str] = {}

    try:
        with imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT) as mail:
            mail.login(GMAIL_USER, GMAIL_APP_PASS)
            mail.select("INBOX")

            # Search last 30 days of emails (both read and unread)
            status_code, data = mail.search(None, "ALL")
            if status_code != "OK" or not data[0]:
                print("[status]  ℹ  Inbox is empty.")
                return {}

            msg_ids = data[0].split()
            # Process newest 50 emails
            recent_ids = list(reversed(msg_ids[-50:]))
            print(f"[status]  Checking {len(recent_ids)} recent message(s) …")

            for msg_id in recent_ids:
                try:
                    s, msg_data = mail.fetch(msg_id, "(RFC822)")
                    if s != "OK" or not msg_data or not msg_data[0]:
                        continue

                    msg        = email.message_from_bytes(msg_data[0][1])
                    from_hdr   = _decode_header_value(msg.get("From",    "")).lower()
                    subj_hdr   = _decode_header_value(msg.get("Subject", "")).lower()
                    body       = _extract_text_body(msg).lower()
                    full_text  = f"{from_hdr} {subj_hdr} {body}"

                    # Try to match this email to a tracked company
                    for job in tracked_jobs:
                        jid     = job["job_id"]
                        company = job["company_name"].lower()
                        if jid in updates:
                            continue   # already updated this run

                        # Company name must appear somewhere in the email
                        company_words = [w for w in re.split(r"\W+", company) if len(w) > 3]
                        if not any(w in full_text for w in company_words):
                            continue

                        # Now check for status keywords
                        for new_status, keywords in STATUS_KEYWORDS:
                            if any(kw in full_text for kw in keywords):
                                updates[jid] = new_status
                                print(f"[status]  ✔ {job['company_name']} → {new_status} "
                                      f"(subject: {subj_hdr[:60]})")
                                break

                except Exception:
                    continue

    except imaplib.IMAP4.error as exc:
        print(f"[status]  ✗ IMAP error: {exc}")
        return {}
    except Exception as exc:
        print(f"[status]  ✗ Unexpected error: {exc}")
        return {}

    # Apply updates to the DB
    if updates:
        try:
            conn = sqlite3.connect(db_path)
            for jid, new_status in updates.items():
                conn.execute(
                    "UPDATE jobs SET status=? WHERE job_id=?",
                    (new_status, jid),
                )
            conn.commit()
            conn.close()
            print(f"[status]  ✔ Updated {len(updates)} job(s) in DB.")
        except sqlite3.Error as exc:
            print(f"[status]  ✗ DB write error: {exc}")
    else:
        print("[status]  ℹ  No status changes detected.")

    return updates


# ---------------------------------------------------------------------------
# Standalone test
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    print("=" * 50)
    print("  mail_listener.py — OTP Interceptor Test")
    print("=" * 50)
    result = fetch_otp(timeout=60, poll_interval=5)
    if result:
        print(f"\n✅ OTP: {result}")
    else:
        print("\n⚠️  No OTP found in the 60-second window.")
