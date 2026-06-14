"""
main.py
=======
Resume Tailoring Engine — LaTeX edition.

Flow:
  1. Poll DB for READY_TO_TAILOR jobs
  2. extract_resume_text()     – Read master_resume.pdf
  3. tailor_resume_latex()     – DeepSeek: structured output (summary, skills, bullets,
                                  added skills, match reason)
  4. generate_pdf_latex()      – Fill template → pdflatex → PDF
  5. generate_report()         – DeepSeek: A-F eval (comp, gaps, interview, legit)
  6. send_job_email()          – Gmail with PDF + added skills + AI reason
  7. update_job_status()       – DB → EMAILED
"""

import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
from datetime import datetime
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / ".env")

import requests
from pypdf import PdfReader

sys.path.insert(0, str(Path(__file__).parent))
try:
    from monitoring.email_sender import send_job_email
except ImportError:
    def send_job_email(*_, **__) -> bool:
        print("[email]   ⚠ email_sender not importable.")
        return False

# ---------------------------------------------------------------------------
# Paths & configuration
# ---------------------------------------------------------------------------
BASE_DIR      = Path(__file__).parent
DB_PATH       = BASE_DIR / "database" / "tracker.db"
RESUME_PDF    = BASE_DIR / "shared_assets" / "master_resume.pdf"
LATEX_TEMPLATE= BASE_DIR / "shared_assets" / "resume_template.tex"
OUTPUT_DIR    = BASE_DIR / "tailored_resumes"
LOGS_DIR      = BASE_DIR / "logs"

DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
DEEPSEEK_API_URL = "https://api.deepseek.com/v1/chat/completions"
DEEPSEEK_MODEL   = "deepseek-chat"

_COST_IN  = 0.14 / 1_000_000
_COST_OUT = 0.28 / 1_000_000

# ---------------------------------------------------------------------------
# Logging helper
# ---------------------------------------------------------------------------
def _log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    today = datetime.now().strftime("%Y%m%d")
    with open(LOGS_DIR / f"tailor_{today}.log", "a") as f:
        f.write(line + "\n")

# ---------------------------------------------------------------------------
# Resume text extraction
# ---------------------------------------------------------------------------
def extract_resume_text() -> str:
    if not RESUME_PDF.exists():
        _log(f"[resume]  ⚠  Resume PDF not found at {RESUME_PDF}.")
        return ""
    try:
        reader = PdfReader(str(RESUME_PDF))
        text   = "\n\n".join(p.extract_text() or "" for p in reader.pages).strip()
        _log(f"[resume]  ✔ Extracted {len(text):,} chars.")
        return text
    except Exception as exc:
        _log(f"[resume]  ✗ {exc}")
        return ""

# ---------------------------------------------------------------------------
# LaTeX helpers
# ---------------------------------------------------------------------------
_LATEX_ESCAPE = [
    ("\\", "\\textbackslash{}"),
    ("&",  "\\&"),
    ("%",  "\\%"),
    ("$",  "\\$"),
    ("#",  "\\#"),
    ("^",  "\\textasciicircum{}"),
    ("~",  "\\textasciitilde{}"),
    ("{",  "\\{"),
    ("}",  "\\}"),
]

def _escape(text: str) -> str:
    """Escape special LaTeX characters in plain text."""
    for char, replacement in _LATEX_ESCAPE:
        text = text.replace(char, replacement)
    return text


def _bullets_to_resume_items(bullets_text: str) -> str:
    """
    Convert plain text bullet lines to \\resumeItem{...} entries.
    Input lines may start with '- ', '• ', or plain text.
    """
    lines = []
    for line in bullets_text.strip().splitlines():
        line = line.strip()
        if not line:
            continue
        # Strip leading bullet characters
        for prefix in ("- ", "• ", "* ", "– "):
            if line.startswith(prefix):
                line = line[len(prefix):]
                break
        if line:
            lines.append(f"        \\resumeItem{{{_escape(line)}}}")
    return "\n".join(lines)

# ---------------------------------------------------------------------------
# DeepSeek — structured resume tailoring
# ---------------------------------------------------------------------------
TAILOR_SYSTEM = """\
You are an expert technical resume writer. The candidate is Abhiram Kukkapalli —
SRE/L2 Production Support Engineer, 3.5+ years, Java/Python/Splunk/Dynatrace/Ansible.

Given the job description, produce EXACTLY these sections separated by the markers shown.
Output ONLY the sections. No preamble. No explanation.

===MATCH_REASON===
One or two sentences explaining WHY this job is a good match for this candidate's
background. Be specific about skill overlaps.

===PROFESSIONAL_SUMMARY===
One paragraph (3-4 sentences) tailored to this specific role and company.
Plain text — no markdown, no LaTeX.

===SKILLS_LANGUAGES===
Comma-separated list of programming languages. Include all from original resume.
Add any manageable languages mentioned in the JD that overlap with candidate background.
Plain text only.

===SKILLS_SRE===
Comma-separated SRE & Cloud skills. Include original. Add manageable new ones from JD.
Plain text only.

===SKILLS_OBS===
Comma-separated observability tools/skills. Include original. Add manageable new ones.
Plain text only.

===SKILLS_DEV===
Comma-separated development skills. Include original. Add manageable new ones from JD.
Plain text only.

===SKILLS_DATA===
Comma-separated data/database skills. Include original. Add manageable new ones from JD.
Plain text only.

===CENTENE_BULLETS===
5 tailored bullet points for the Centene SRE experience.
Each bullet on its own line, starting with '- '.
Start each bullet with a bold CATEGORY: in plain text (e.g., "Observability: ").
Plain text — no markdown bold, no LaTeX.
Highlight achievements relevant to this specific job.

===ZAFIN_BULLETS===
5 tailored bullet points for the Zafin Software Engineer experience.
Each bullet on its own line, starting with '- '.
Start each bullet with a bold CATEGORY: in plain text.
Plain text — no markdown bold, no LaTeX.

===ADDED_SKILLS===
List ONLY skills that are in the tailored resume but NOT explicitly in the original.
One per line, format: "SKILL_NAME: brief reason why it's manageable (1 sentence)"
If no skills were added, write "None".

===COVER_LETTER===
Professional cover letter, 3-4 paragraphs, plain text.
Addressed "Dear Hiring Manager," — mention company name and role.
Close with a call to action.
"""

_TAILOR_MARKERS = [
    "===MATCH_REASON===", "===PROFESSIONAL_SUMMARY===",
    "===SKILLS_LANGUAGES===", "===SKILLS_SRE===", "===SKILLS_OBS===",
    "===SKILLS_DEV===", "===SKILLS_DATA===",
    "===CENTENE_BULLETS===", "===ZAFIN_BULLETS===",
    "===ADDED_SKILLS===", "===COVER_LETTER===",
]


def _extract_section(text: str, start_marker: str) -> str:
    """Extract content between start_marker and the next marker (or EOF)."""
    if start_marker not in text:
        return ""
    after = text.split(start_marker, 1)[1]
    # Find the next marker
    for marker in _TAILOR_MARKERS:
        if marker != start_marker and marker in after:
            after = after.split(marker, 1)[0]
            break
    return after.strip()


def tailor_resume_latex(job: dict, resume_text: str) -> dict | None:
    """
    Call DeepSeek with the structured prompt.
    Returns a dict with all content sections + tokens + cost, or None on failure.

    Keys: match_reason, summary, skills_*, centene_bullets, zafin_bullets,
          added_skills, cover_letter, tokens, cost
    """
    if not DEEPSEEK_API_KEY:
        _log("[deepseek] ⚠  No API key — returning mock content.")
        return {
            "match_reason":    f"Strong Java/SRE background directly aligns with the {job.get('title')} role at {job['company_name']}.",
            "summary":         f"SRE with 3.5+ years of experience seeks {job.get('title')} at {job['company_name']}.",
            "skills_languages":"Java (8/11/17), Python, SQL, Bash/Shell Scripting, JavaScript (React.js)",
            "skills_sre":      "Site Reliability Engineering, AWS (EC2, S3, EKS), Kubernetes, Docker, Terraform, Ansible, Incident Management, RCA",
            "skills_obs":      "Splunk (SPL, Dashboards), Dynatrace, Prometheus, Grafana, Distributed Tracing, SLOs",
            "skills_dev":      "Spring Boot, Microservices, REST APIs, CI/CD (GitLab, Jenkins), Distributed Systems, Agile/Scrum",
            "skills_data":     "PostgreSQL, OracleDB, MongoDB, Data Pipelines, Power BI",
            "centene_bullets": "- Distributed Systems Support: Ensure reliability for critical healthcare platforms through RCA on Java stack traces.\n- Observability Engineering: Architected Splunk dashboards and Dynatrace alerts to monitor SLIs/SLOs.\n- Python Automation: Developed Ansible automation scripts saving 20+ engineering hours weekly.\n- Java Optimization: Led migration to Java 17, improving throughput by 10%.\n- CI/CD Management: Managed GitLab pipelines implementing canary deployments reducing failures by 40%.",
            "zafin_bullets":   "- Java Development: Built RESTful APIs using Spring Boot for 10,000+ daily financial transactions.\n- Data Performance: Optimized OracleDB queries ensuring consistency across banking ledgers.\n- Process Automation: Engineered 65+ Python/Ansible workflows increasing efficiency by 30%.\n- Data Visualization: Designed Power BI dashboards for financial metrics.\n- Code Quality: Enforced SonarQube quality gates reducing technical debt by 25%.",
            "added_skills":    "None",
            "cover_letter":    f"Dear Hiring Manager,\n\nI am excited to apply for the {job.get('title')} role at {job['company_name']}.\n\n(Mock cover letter — DEEPSEEK_API_KEY not set)\n\nSincerely,\nAbhiram Kukkapalli",
            "tokens": 0,
            "cost":   0.0,
        }

    user_msg = (
        f"Tailor for this job:\n\n"
        f"Company: {job['company_name']}\n"
        f"Title: {job.get('title', 'N/A')}\n\n"
        f"Job Description:\n{job.get('raw_description', '')[:5000]}\n\n"
        f"---\nOriginal Resume Text:\n{resume_text[:4000]}"
    )

    payload = {
        "model": DEEPSEEK_MODEL,
        "messages": [
            {"role": "system", "content": TAILOR_SYSTEM},
            {"role": "user",   "content": user_msg},
        ],
        "temperature": 0.3,
        "max_tokens":  4096,
    }
    headers = {"Authorization": f"Bearer {DEEPSEEK_API_KEY}", "Content-Type": "application/json"}

    try:
        resp = requests.post(DEEPSEEK_API_URL, headers=headers, json=payload, timeout=120)
        resp.raise_for_status()
        data    = resp.json()
        raw     = data["choices"][0]["message"]["content"].strip()
        usage   = data.get("usage", {})
        tok_in  = usage.get("prompt_tokens", 0)
        tok_out = usage.get("completion_tokens", 0)
        tokens  = tok_in + tok_out
        cost    = tok_in * _COST_IN + tok_out * _COST_OUT

        result = {
            "match_reason":    _extract_section(raw, "===MATCH_REASON==="),
            "summary":         _extract_section(raw, "===PROFESSIONAL_SUMMARY==="),
            "skills_languages":_extract_section(raw, "===SKILLS_LANGUAGES==="),
            "skills_sre":      _extract_section(raw, "===SKILLS_SRE==="),
            "skills_obs":      _extract_section(raw, "===SKILLS_OBS==="),
            "skills_dev":      _extract_section(raw, "===SKILLS_DEV==="),
            "skills_data":     _extract_section(raw, "===SKILLS_DATA==="),
            "centene_bullets": _extract_section(raw, "===CENTENE_BULLETS==="),
            "zafin_bullets":   _extract_section(raw, "===ZAFIN_BULLETS==="),
            "added_skills":    _extract_section(raw, "===ADDED_SKILLS==="),
            "cover_letter":    _extract_section(raw, "===COVER_LETTER==="),
            "tokens": tokens,
            "cost":   cost,
        }
        _log(f"[deepseek] ✔ Tailored resume received (tokens={tokens}, cost=${cost:.6f}).")
        return result

    except requests.exceptions.Timeout:
        _log("[deepseek] ✗ Tailor request timed out.")
    except Exception as exc:
        _log(f"[deepseek] ✗ Tailor error: {exc}")
    return None

# ---------------------------------------------------------------------------
# A-F Evaluation Report
# ---------------------------------------------------------------------------
REPORT_SYSTEM = """\
You are a senior career coach. Produce a structured evaluation.
Candidate: Abhiram Kukkapalli — SRE/L2 Production Support, 3.5 yrs, Java/Python/Splunk/Dynatrace/Ansible.

Output EXACTLY these sections separated by markers:

===COMP_RESEARCH===
## Compensation Research
Range: $X – $Y | Median: $Z | Source: estimate
Note any equity/bonus signals from JD.

===GAP_ANALYSIS===
## Gap Analysis
Markdown table: | Requirement | Candidate Match | Gap? | Mitigation |
Top 3-5 requirements only.

===INTERVIEW_PREP===
## Interview Preparation
3 STAR+R stories tailored to this role. Focus on observable engineering achievements.

===LEGITIMACY_CHECK===
## Legitimacy Check
Score: X/100 | Assessment: one sentence
Note red flags (boilerplate, vague company, unrealistic comp, no sponsorship).

Output ONLY the four sections. No preamble.
"""


def generate_report(job: dict) -> tuple[str, str, int, float]:
    """Returns (full_report_md, comp_research_text, tokens, cost)."""
    if not DEEPSEEK_API_KEY:
        comp = "Range: $130k – $165k | Median: $148k | Source: Mock estimate"
        return f"## Evaluation Report\n\n*Mock — DEEPSEEK_API_KEY not set*\n\n{comp}", comp, 0, 0.0

    payload = {
        "model": DEEPSEEK_MODEL,
        "messages": [
            {"role": "system", "content": REPORT_SYSTEM},
            {"role": "user",   "content": (
                f"Company: {job['company_name']}\nTitle: {job.get('title','N/A')}\n\n"
                f"JD:\n{job.get('raw_description','')[:4000]}"
            )},
        ],
        "temperature": 0.2,
        "max_tokens":  2048,
    }
    headers = {"Authorization": f"Bearer {DEEPSEEK_API_KEY}", "Content-Type": "application/json"}
    try:
        resp = requests.post(DEEPSEEK_API_URL, headers=headers, json=payload, timeout=90)
        resp.raise_for_status()
        data    = resp.json()
        raw     = data["choices"][0]["message"]["content"].strip()
        usage   = data.get("usage", {})
        tok_in  = usage.get("prompt_tokens", 0)
        tok_out = usage.get("completion_tokens", 0)
        tokens  = tok_in + tok_out
        cost    = tok_in * _COST_IN + tok_out * _COST_OUT

        comp = ""
        if "===COMP_RESEARCH===" in raw:
            after = raw.split("===COMP_RESEARCH===", 1)[1]
            for m in ["===GAP_ANALYSIS===", "===INTERVIEW_PREP===", "===LEGITIMACY_CHECK==="]:
                if m in after:
                    after = after.split(m, 1)[0]
                    break
            comp = after.strip()

        # Replace markers with section breaks
        report = raw
        for m in ["===COMP_RESEARCH===", "===GAP_ANALYSIS===", "===INTERVIEW_PREP===", "===LEGITIMACY_CHECK==="]:
            report = report.replace(m, "\n---\n")

        _log(f"[report]   ✔ A-F report generated (tokens={tokens}, cost=${cost:.6f}).")
        return report.strip(), comp, tokens, cost
    except Exception as exc:
        _log(f"[report]   ✗ {exc}")
    return "", "", 0, 0.0

# ---------------------------------------------------------------------------
# LaTeX PDF generation
# ---------------------------------------------------------------------------
PDFLATEX = shutil.which("pdflatex") or "pdflatex"


def generate_pdf_latex(content: dict, company: str, job_id: str) -> Path | None:
    """
    Fill the LaTeX template with tailored content, compile with pdflatex,
    and save the PDF to tailored_resumes/{Company}_{job_id}.pdf.
    Returns the PDF Path on success, None on failure.
    """
    if not LATEX_TEMPLATE.exists():
        _log(f"[latex]   ✗ Template not found: {LATEX_TEMPLATE}")
        return None
    if not shutil.which("pdflatex"):
        _log("[latex]   ⚠  pdflatex not found — falling back to WeasyPrint HTML.")
        return _generate_pdf_html(content, company, job_id)

    with open(LATEX_TEMPLATE) as f:
        template = f.read()

    # Substitute placeholders
    filled = template
    filled = filled.replace("PLACEHOLDER_PROFESSIONAL_SUMMARY",
                            _escape(content.get("summary", "")))
    filled = filled.replace("PLACEHOLDER_SKILLS_LANGUAGES",
                            _escape(content.get("skills_languages", "")))
    filled = filled.replace("PLACEHOLDER_SKILLS_SRE",
                            _escape(content.get("skills_sre", "")))
    filled = filled.replace("PLACEHOLDER_SKILLS_OBS",
                            _escape(content.get("skills_obs", "")))
    filled = filled.replace("PLACEHOLDER_SKILLS_DEV",
                            _escape(content.get("skills_dev", "")))
    filled = filled.replace("PLACEHOLDER_SKILLS_DATA",
                            _escape(content.get("skills_data", "")))
    filled = filled.replace("PLACEHOLDER_CENTENE_BULLETS",
                            _bullets_to_resume_items(content.get("centene_bullets", "")))
    filled = filled.replace("PLACEHOLDER_ZAFIN_BULLETS",
                            _bullets_to_resume_items(content.get("zafin_bullets", "")))

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    safe_co  = re.sub(r"[^\w\-]", "_", company).strip("_")
    out_path = OUTPUT_DIR / f"{safe_co}_{job_id}.pdf"

    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            tex_file = Path(tmpdir) / "resume.tex"
            tex_file.write_text(filled, encoding="utf-8")

            for _pass in range(2):   # two passes for hyperref
                r = subprocess.run(
                    [PDFLATEX, "-interaction=nonstopmode", "-output-directory", tmpdir,
                     str(tex_file)],
                    capture_output=True, text=True, timeout=60,
                )

            pdf_src = Path(tmpdir) / "resume.pdf"
            if pdf_src.exists():
                shutil.copy(pdf_src, out_path)
                _log(f"[latex]   ✔ PDF saved → {out_path.relative_to(BASE_DIR)}")
                return out_path
            else:
                _log(f"[latex]   ✗ pdflatex failed — log: {r.stdout[-500:]}")
                return None
    except Exception as exc:
        _log(f"[latex]   ✗ PDF generation error: {exc}")
        return None


def _generate_pdf_html(content: dict, company: str, job_id: str) -> Path | None:
    """Fallback HTML→PDF using WeasyPrint when pdflatex is unavailable."""
    try:
        import markdown as md
        from weasyprint import HTML
    except ImportError:
        _log("[pdf]     ✗ WeasyPrint not available.")
        return None

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    safe_co  = re.sub(r"[^\w\-]", "_", company).strip("_")
    out_path = OUTPUT_DIR / f"{safe_co}_{job_id}.pdf"

    resume_md = f"""# Abhiram Kukkapalli
**Gainesville, FL · Remote-Ready**  
kukkapalliabhiram1@gmail.com | linkedin.com/in/akukkapa

---

## Professional Summary
{content.get('summary', '')}

---

## Technical Skills
- **Languages:** {content.get('skills_languages', '')}
- **SRE & Cloud:** {content.get('skills_sre', '')}
- **Observability:** {content.get('skills_obs', '')}
- **Development:** {content.get('skills_dev', '')}
- **Data & DB:** {content.get('skills_data', '')}

---

## Experience

### Site Reliability Engineer (SDE II) — Centene Corporation *(Aug 2024 – Present)*
{content.get('centene_bullets', '')}

### Software Engineer — Zafin (HDFC Client) *(May 2020 – June 2022)*
{content.get('zafin_bullets', '')}
"""
    css = "@page{margin:2cm 2.5cm;size:Letter}body{font-family:Helvetica,Arial,sans-serif;font-size:10.5pt;line-height:1.5}h1{font-size:18pt}h2{font-size:12pt;border-bottom:1px solid #ccc}h3{font-size:10.5pt}"
    body = md.markdown(resume_md, extensions=["extra"])
    html = f"<!DOCTYPE html><html><head><style>{css}</style></head><body>{body}</body></html>"
    HTML(string=html).write_pdf(str(out_path))
    _log(f"[pdf]     ✔ HTML fallback PDF → {out_path.relative_to(BASE_DIR)}")
    return out_path

# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------
def poll_ready_jobs() -> list[dict]:
    try:
        conn = sqlite3.connect(str(DB_PATH))
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM jobs WHERE status='READY_TO_TAILOR'").fetchall()
        conn.close()
        jobs = [dict(r) for r in rows]
        _log(f"[db]      ✔ Found {len(jobs)} READY_TO_TAILOR job(s).")
        return jobs
    except sqlite3.Error as exc:
        _log(f"[db]      ✗ {exc}")
        return []


def update_job_status(job_id: str, status: str, tokens: int = 0, cost: float = 0.0,
                      cover_letter: str = "", report_md: str = "",
                      comp_research: str = "") -> bool:
    try:
        conn = sqlite3.connect(str(DB_PATH))
        conn.execute(
            "UPDATE jobs SET status=?, tokens_used=?, cost_usd=?, "
            "cover_letter=?, report_md=?, comp_research=? WHERE job_id=?",
            (status, tokens, cost, cover_letter, report_md, comp_research, job_id),
        )
        conn.commit()
        conn.close()
        _log(f"[db]      ✔ {job_id} → {status} (tokens={tokens}, cost=${cost:.6f})")
        return True
    except sqlite3.Error as exc:
        _log(f"[db]      ✗ {exc}")
        return False

# ---------------------------------------------------------------------------
# Main orchestration
# ---------------------------------------------------------------------------
def run():
    _log("=" * 60)
    _log("  main.py  –  Resume Tailoring Engine  (LaTeX + DeepSeek)")
    _log("=" * 60)

    jobs = poll_ready_jobs()
    if not jobs:
        _log("[main]    ℹ  No jobs to tailor.")
        return

    resume_text   = extract_resume_text()
    success_count = 0

    for job in jobs:
        job_id  = job["job_id"]
        company = job["company_name"]
        title   = job.get("title") or job.get("raw_description", "")[:60]

        _log(f"\n[main]    → '{title}' @ {company}")

        # Step 1 — Tailor (structured output: bullets, skills, added skills, reason)
        content = tailor_resume_latex(job, resume_text)
        if not content:
            _log(f"[main]    ⚠  Tailor failed for {job_id}.")
            continue

        tok1  = content.pop("tokens", 0)
        cost1 = content.pop("cost", 0.0)
        cover_letter  = content.pop("cover_letter", "")
        match_reason  = content.pop("match_reason", "")
        added_skills  = content.pop("added_skills", "None")

        # Step 2 — A-F Evaluation report
        report_md, comp_research, tok2, cost2 = generate_report(job)

        total_tok  = tok1 + tok2
        total_cost = cost1 + cost2

        # Step 3 — Generate LaTeX PDF
        pdf_path = generate_pdf_latex(content, company, job_id)
        if pdf_path is None:
            _log(f"[main]    ⚠  PDF generation failed for {job_id}.")
            continue

        # Step 4 — Email
        send_job_email(
            company=company,
            title=title,
            job_url=job.get("job_url", "N/A"),
            cover_letter=cover_letter,
            pdf_path=pdf_path,
            ai_score=job.get("ai_score", 0),
            match_reason=match_reason,
            added_skills=added_skills,
        )

        # Step 5 — Update DB
        if pdf_path.exists():
            update_job_status(
                job_id, "EMAILED",
                tokens=total_tok, cost=total_cost,
                cover_letter=cover_letter,
                report_md=report_md,
                comp_research=comp_research,
            )
            success_count += 1

    _log(f"\n{'='*60}")
    _log(f"  Done. {success_count}/{len(jobs)} resumes emailed.")
    _log(f"{'='*60}")


if __name__ == "__main__":
    run()
