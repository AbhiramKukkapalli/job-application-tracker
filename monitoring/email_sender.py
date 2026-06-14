"""
monitoring/email_sender.py
==========================
Gmail SMTP sender for the job application pipeline.

Three email types:
  send_job_email()               – New match found: tailored PDF + AI reason + added skills
  send_manual_apply_email()      – Auto-apply failed: everything to apply in 2 minutes
  send_applied_confirmation_email() – Auto-apply succeeded: what was filled

Required .env keys:
    GMAIL_USER         = yourname@gmail.com
    GMAIL_APP_PASSWORD = xxxx xxxx xxxx xxxx
"""

import os
import smtplib
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")

GMAIL_USER     = os.getenv("GMAIL_USER", "")
GMAIL_APP_PASS = os.getenv("GMAIL_APP_PASSWORD", "")
SMTP_HOST      = "smtp.gmail.com"
SMTP_PORT      = 587
SEP            = "━" * 50


def _send(msg) -> bool:
    if not GMAIL_USER or not GMAIL_APP_PASS:
        print("[email]   ⚠  GMAIL credentials not set — skipping email.")
        return False
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
            server.ehlo(); server.starttls()
            server.login(GMAIL_USER, GMAIL_APP_PASS)
            server.send_message(msg)
        return True
    except smtplib.SMTPAuthenticationError:
        print("[email]   ✗ SMTP auth failed — check GMAIL_APP_PASSWORD in .env")
    except Exception as exc:
        print(f"[email]   ✗ {exc}")
    return False


def _attach_pdf(msg, pdf_path) -> None:
    if pdf_path and Path(pdf_path).exists():
        with open(pdf_path, "rb") as f:
            pdf_bytes = f.read()
        part = MIMEApplication(pdf_bytes, Name=Path(pdf_path).name)
        part["Content-Disposition"] = f'attachment; filename="{Path(pdf_path).name}"'
        msg.attach(part)
        print(f"[email]   📎 Attaching: {Path(pdf_path).name}")


# ---------------------------------------------------------------------------
# 1. New job match  (main.py → after tailoring)
# ---------------------------------------------------------------------------
def send_job_email(
    company: str,
    title: str,
    job_url: str,
    cover_letter: str,
    pdf_path=None,
    ai_score: int = 0,
    match_reason: str = "",
    added_skills: str = "None",
) -> bool:
    """
    Subject: 🎯 New Job Match: {company} — {title}

    Body includes:
    - Why AI selected this job (score + reason)
    - Skills added to the resume that aren't in the original
      (so you can decide whether to actually apply)
    - Cover letter
    - PDF attached
    """
    msg = MIMEMultipart()
    msg["From"]    = GMAIL_USER
    msg["To"]      = GMAIL_USER
    msg["Subject"] = f"🎯 New Job Match: {company} — {title}"

    # Build the "added skills" warning block
    if added_skills and added_skills.strip().lower() not in ("none", ""):
        added_block = (
            f"\n⚠️  SKILLS ADDED TO YOUR RESUME (review before applying!)\n"
            f"The following skills were added because they appear in the job description\n"
            f"and are manageable given your background. Verify you're comfortable with them.\n"
            f"{SEP}\n"
            + "\n".join(f"  • {line}" for line in added_skills.strip().splitlines() if line.strip())
            + f"\n{SEP}\n"
        )
    else:
        added_block = "\n✅ No extra skills were added — resume uses only your existing skills.\n"

    score_line = f"Score: {ai_score}/100" if ai_score else "Score: N/A"
    reason_line = match_reason.strip() if match_reason else "No reason provided."

    body = f"""Hi,

A new job match has been found and your tailored LaTeX resume was generated.

{SEP}
🏢 Company  :  {company}
📋 Role     :  {title}
🔗 Apply at :  {job_url}
{SEP}

🤖 WHY AI SELECTED THIS JOB
{score_line}
{reason_line}
{added_block}
COVER LETTER
{SEP}
{cover_letter or "(No cover letter generated)"}

{SEP}
Your tailored PDF resume is attached.

Steps to apply:
  1. Open the job link above
  2. Upload the attached PDF
  3. Paste the cover letter
  4. Submit

Good luck!
— Your Job Pipeline Bot
"""
    msg.attach(MIMEText(body, "plain", "utf-8"))
    _attach_pdf(msg, pdf_path)

    ok = _send(msg)
    if ok:
        print(f"[email]   ✔ Job match email sent — {company} | {title}")
    return ok


# ---------------------------------------------------------------------------
# 2. Manual-apply needed  (apply_engine → when auto-apply fails)
# ---------------------------------------------------------------------------
def send_manual_apply_email(
    company: str,
    title: str,
    job_url: str,
    cover_letter: str = "",
    form_fields: list[dict] | None = None,
    pdf_path=None,
    reason: str = "Could not auto-apply",
) -> bool:
    """
    Subject: ⚠️ Manual Apply Needed: {company} — {title}
    Includes pre-filled answers for copy-paste.
    """
    msg = MIMEMultipart()
    msg["From"]    = GMAIL_USER
    msg["To"]      = GMAIL_USER
    msg["Subject"] = f"⚠️ Manual Apply Needed: {company} — {title}"

    fields_block = ""
    if form_fields:
        rows = [
            f"  {(f.get('label') or f.get('id') or '?'):<40}  {f.get('proposed', '')}"
            for f in form_fields if f.get("proposed")
        ]
        if rows:
            fields_block = (
                f"\nPRE-FILLED ANSWERS (copy-paste into the form):\n{SEP}\n"
                + "\n".join(rows) + f"\n{SEP}\n"
            )

    body = f"""Hi,

⚠️  The auto-apply pipeline could NOT submit your application.
Reason: {reason}

Please apply manually — all answers are pre-filled below.

{SEP}
🏢 Company  :  {company}
📋 Role     :  {title}
🔗 Apply at :  {job_url}
{SEP}

COVER LETTER
{SEP}
{cover_letter or "(No cover letter — run Tailor pipeline first)"}
{fields_block}
{SEP}
Tailored PDF resume attached.

Steps:
  1. Open the link above
  2. Upload the PDF
  3. Paste the cover letter
  4. Copy answers above into the form
  5. Submit

— Your Job Pipeline Bot
"""
    msg.attach(MIMEText(body, "plain", "utf-8"))
    _attach_pdf(msg, pdf_path)

    ok = _send(msg)
    if ok:
        print(f"[email]   ✔ Manual-apply email sent — {company} | {title}")
    return ok


# ---------------------------------------------------------------------------
# 3. Application confirmed  (apply_engine → after successful auto-submit)
# ---------------------------------------------------------------------------
def send_applied_confirmation_email(
    company: str,
    title: str,
    job_url: str,
    form_fields: list[dict] | None = None,
    pdf_path=None,
) -> bool:
    """
    Subject: ✅ Applied: {company} — {title}
    """
    msg = MIMEMultipart()
    msg["From"]    = GMAIL_USER
    msg["To"]      = GMAIL_USER
    msg["Subject"] = f"✅ Applied: {company} — {title}"

    filled_block = ""
    if form_fields:
        rows = [
            f"  {(f.get('label') or f.get('id') or '?'):<40}  {str(f.get('proposed',''))[:80]}"
            for f in form_fields if f.get("proposed")
        ]
        if rows:
            filled_block = (
                f"\nFIELDS FILLED AUTOMATICALLY:\n{SEP}\n"
                + "\n".join(rows) + f"\n{SEP}\n"
            )

    body = f"""Hi,

✅  Your application was AUTOMATICALLY SUBMITTED.

{SEP}
🏢 Company  :  {company}
📋 Role     :  {title}
🔗 Job URL  :  {job_url}
{SEP}
{filled_block}
Submitted PDF attached.
Update the status in your dashboard when you hear back.

— Your Job Pipeline Bot
"""
    msg.attach(MIMEText(body, "plain", "utf-8"))
    _attach_pdf(msg, pdf_path)

    ok = _send(msg)
    if ok:
        print(f"[email]   ✔ Confirmation email sent — {company} | {title}")
    return ok
