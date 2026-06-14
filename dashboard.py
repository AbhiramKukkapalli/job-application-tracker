"""
dashboard.py  –  Job Application Tracker
=========================================
Tabs:
  1  🏠 Overview       – KPI metrics + full job table
  2  🔍 Job Details    – Selected job details, cover letter, report, PDF download
  3  🤖 Pipelines      – Run App1 / App2 / Tailor with live log streaming
  4  🗄 Knowledge Base – Q&A pre-fills for application forms
  5  📊 Analytics      – Pattern analysis + cost summary
  6  📅 Follow-ups     – Urgency-sorted active applications
"""

import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from datetime import date

import streamlit as st

BASE_DIR = Path(__file__).parent
DB_PATH  = str(BASE_DIR / "database" / "tracker.db")
PDF_DIR  = BASE_DIR / "tailored_resumes"
LOGS_DIR = BASE_DIR / "logs"

# ── Status config ──────────────────────────────────────────────────────────
ALL_STATUSES = [
    "READY_TO_TAILOR", "EMAILED", "APPLIED",
    "ASSESSMENT_SENT", "INTERVIEW_SCHEDULED", "OFFER_RECEIVED",
    "REJECTED", "MANUAL_INTERVENTION",
]
STATUS_COLOR = {
    "READY_TO_TAILOR":    "#f39c12",
    "EMAILED":            "#2980b9",
    "APPLIED":            "#27ae60",
    "ASSESSMENT_SENT":    "#8e44ad",
    "INTERVIEW_SCHEDULED":"#1abc9c",
    "OFFER_RECEIVED":     "#2ecc71",
    "REJECTED":           "#e74c3c",
    "MANUAL_INTERVENTION":"#95a5a6",
}
STATUS_EMOJI = {
    "READY_TO_TAILOR":    "📋",
    "EMAILED":            "📧",
    "APPLIED":            "✅",
    "ASSESSMENT_SENT":    "📝",
    "INTERVIEW_SCHEDULED":"🗓",
    "OFFER_RECEIVED":     "🎉",
    "REJECTED":           "❌",
    "MANUAL_INTERVENTION":"⚠️",
}

# ── DB helpers ─────────────────────────────────────────────────────────────
def _conn():
    return sqlite3.connect(DB_PATH)

def query(sql, params=()):
    try:
        c = _conn(); c.row_factory = sqlite3.Row
        rows = c.execute(sql, params).fetchall()
        c.close()
        return [dict(r) for r in rows]
    except Exception as e:
        st.error(f"DB error: {e}")
        return []

def write(sql, params=()):
    try:
        c = _conn(); c.execute(sql, params); c.commit(); c.close()
        return True
    except Exception as e:
        st.error(f"DB write error: {e}")
        return False

def all_jobs():
    return query("SELECT * FROM jobs ORDER BY rowid DESC")

def _find_pdf(company, job_id):
    safe = re.sub(r"[^\w\-]", "_", company).strip("_")
    p = PDF_DIR / f"{safe}_{job_id}.pdf"
    if p.exists(): return p
    if PDF_DIR.exists():
        matches = list(PDF_DIR.glob(f"*{job_id}*.pdf"))
        if matches: return matches[0]
    return None

# ── Page config ─────────────────────────────────────────────────────────────
st.set_page_config(
    page_title="Job Tracker",
    page_icon="💼",
    layout="wide",
    initial_sidebar_state="collapsed",
)

st.markdown("""
<style>
div[data-testid="stMetricValue"] { font-size: 1.4rem; font-weight: 700; }
.status-badge {
    display: inline-block; padding: 2px 10px; border-radius: 12px;
    font-size: 0.78em; font-weight: 600; color: white;
}
</style>
""", unsafe_allow_html=True)

st.title("💼 Job Application Tracker")

tab1, tab2, tab3, tab4, tab5, tab6, tab7 = st.tabs([
    "🏠 Overview", "🔍 Job Details", "🤖 Pipelines",
    "🗄 Knowledge Base", "📊 Analytics", "📅 Follow-ups", "🔗 LinkedIn Outreach",
])


# ============================================================================
# Tab 1 — Overview
# ============================================================================
with tab1:
    c_title, c_refresh = st.columns([10, 1])
    with c_title:
        st.subheader("All Jobs")
    with c_refresh:
        if st.button("🔄", key="ref1", help="Refresh"):
            st.rerun()

    jobs = all_jobs()
    total = len(jobs)
    counts = {}
    for j in jobs:
        s = j.get("status", "")
        counts[s] = counts.get(s, 0) + 1

    m1, m2, m3, m4, m5, m6 = st.columns(6)
    m1.metric("📋 Total",    total)
    m2.metric("📧 Emailed",  counts.get("EMAILED", 0))
    m3.metric("✅ Applied",  counts.get("APPLIED", 0))
    m4.metric("🗓 Interview",counts.get("INTERVIEW_SCHEDULED", 0))
    m5.metric("🎉 Offers",   counts.get("OFFER_RECEIVED", 0))
    m6.metric("❌ Rejected", counts.get("REJECTED", 0))

    st.markdown("---")

    if not jobs:
        st.info("📭 No jobs yet. Go to **🤖 Pipelines** and run App1 or App2.")
    else:
        fc1, fc2, fc3 = st.columns([2, 1, 2])
        with fc1:
            search = st.text_input("🔍 Search company / title", key="ov_search",
                                   placeholder="e.g. Capital One, SRE…")
        with fc2:
            src_filter = st.selectbox("Source", ["All", "MACRO_API", "TARGET_50"], key="ov_src")
        with fc3:
            stat_filter = st.multiselect("Status", ALL_STATUSES, key="ov_stat")

        filtered = jobs
        if search:
            q = search.lower()
            filtered = [j for j in filtered
                        if q in (j.get("company_name") or "").lower()
                        or q in (j.get("title") or "").lower()]
        if src_filter != "All":
            filtered = [j for j in filtered if j.get("source_app") == src_filter]
        if stat_filter:
            filtered = [j for j in filtered if j.get("status") in stat_filter]

        st.caption(f"Showing {len(filtered)} of {total} job(s)")

        rows = []
        for j in filtered:
            s = j.get("status", "")
            sc = j.get("ai_score") or 0
            lg = j.get("legitimacy_score") or 0
            rows.append({
                "": STATUS_EMOJI.get(s, "•"),
                "Company": j.get("company_name", ""),
                "Title":   (j.get("title") or "")[:45],
                "Status":  s,
                "Score":   f"{sc}/100" if sc else "—",
                "Legit":   ("🟢" if lg >= 80 else "🟡" if lg >= 60 else "🔴") + f" {lg}" if lg else "—",
                "Posted":  j.get("posted_date") or "—",
                "Source":  j.get("source_app") or "—",
            })
        st.dataframe(rows, width="stretch", hide_index=True,
                     column_config={"": st.column_config.TextColumn("", width=30)})
        st.caption("👆 Select a job in **🔍 Job Details** to view, edit, or download its PDF.")


# ============================================================================
# Tab 2 — Job Details
# ============================================================================
with tab2:
    c_title2, c_refresh2 = st.columns([10, 1])
    with c_title2:
        st.subheader("Job Details")
    with c_refresh2:
        if st.button("🔄", key="ref2", help="Refresh"):
            st.rerun()

    jobs2 = all_jobs()
    if not jobs2:
        st.info("No jobs yet — run the pipelines first.")
    else:
        options = {
            f"{STATUS_EMOJI.get(j.get('status',''), '•')}  "
            f"{j.get('company_name','')} — {(j.get('title') or '')[:40]}  "
            f"[{j.get('status','')}]": j
            for j in jobs2
        }
        sel = st.selectbox("Select job", list(options.keys()), key="det_sel")
        job = options[sel]
        job_id  = job["job_id"]
        company = job.get("company_name", "")
        title   = job.get("title", "")
        status  = job.get("status", "")
        url     = job.get("job_url", "")
        score   = job.get("ai_score") or 0
        legit   = job.get("legitimacy_score") or 0

        st.markdown("---")

        h1, h2, h3, h4, h5 = st.columns([3, 1, 1, 1, 1])
        with h1:
            color = STATUS_COLOR.get(status, "#888")
            st.markdown(
                f"### {company}\n**{title}**  "
                f'<span class="status-badge" style="background:{color}">{status}</span>',
                unsafe_allow_html=True,
            )
            if url and "example.com" not in url:
                st.markdown(f"🔗 [Open Job Posting]({url})")
            st.caption(f"Posted: {job.get('posted_date') or '—'}  |  Source: {job.get('source_app') or '—'}")
        with h2:
            st.metric("Match Score", f"{score}/100" if score else "—")
        with h3:
            li = "🟢" if legit >= 80 else ("🟡" if legit >= 60 else "🔴")
            st.metric("Legitimacy", f"{li} {legit}" if legit else "—")
        with h4:
            new_status = st.selectbox(
                "Status", ALL_STATUSES,
                index=ALL_STATUSES.index(status) if status in ALL_STATUSES else 0,
                key="det_status",
            )
            if st.button("💾 Save", key="det_save"):
                if write("UPDATE jobs SET status=? WHERE job_id=?", (new_status, job_id)):
                    st.success(f"→ {new_status}"); st.rerun()
        with h5:
            pdf_path = _find_pdf(company, job_id)
            if pdf_path:
                with open(pdf_path, "rb") as fh:
                    st.download_button(
                        "⬇ PDF", data=fh, file_name=pdf_path.name,
                        mime="application/pdf", key="det_pdf",
                    )
            else:
                st.caption("No PDF yet")

        st.markdown("---")
        ln_url = (f"https://www.linkedin.com/search/results/people/"
                  f"?keywords={company.replace(' ','%20')}%20recruiter%20engineering")
        st.link_button("🔗 Find Recruiter on LinkedIn", ln_url)
        st.markdown("---")

        section = st.radio(
            "View section",
            ["📝 Job Description", "📄 Cover Letter", "📊 Evaluation Report", "💰 Comp Research"],
            horizontal=True, key="det_section",
        )

        if section == "📝 Job Description":
            desc = job.get("raw_description") or ""
            if desc:
                st.text_area("Job Description", desc[:3000], height=350,
                             disabled=True, key="det_desc", label_visibility="collapsed")
            else:
                st.info("No description stored.")
        elif section == "📄 Cover Letter":
            cl = job.get("cover_letter") or ""
            if cl:
                st.text_area("Cover Letter", cl, height=350,
                             disabled=True, key="det_cl", label_visibility="collapsed")
            else:
                st.info("No cover letter yet — run Tailor first.")
        elif section == "📊 Evaluation Report":
            rep = job.get("report_md") or ""
            if rep:
                st.markdown(rep)
            else:
                st.info("No report yet — run Tailor first.")
        elif section == "💰 Comp Research":
            comp = job.get("comp_research") or ""
            if comp:
                st.markdown(comp)
            else:
                st.info("No comp research yet — run Tailor first.")

        st.markdown("---")
        with st.expander("⚠️ Danger zone"):
            if st.button("🗑 Delete this job permanently", key="det_del", type="secondary"):
                write("DELETE FROM jobs WHERE job_id=?", (job_id,))
                st.success("Deleted."); st.rerun()


# ============================================================================
# Tab 3 — Pipelines
# ============================================================================
with tab3:
    c_title3, c_refresh3 = st.columns([10, 1])
    with c_title3:
        st.subheader("Run Pipeline Stages")
    with c_refresh3:
        if st.button("🔄", key="ref3", help="Refresh"):
            st.rerun()

    st.caption("Run in order: App1/App2 → Tailor. Live logs appear as the pipeline runs.")

    def _run(cmd, label):
        """Run a command with real-time log streaming + file logging."""
        import re as _re
        from datetime import datetime as _dt
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        ts_str   = _dt.now().strftime("%Y%m%d_%H%M%S")
        safe_lbl = _re.sub(r"[^\w]", "_", label)
        log_file = LOGS_DIR / f"{safe_lbl}_{ts_str}.log"

        st.info(f"▶ Running **{label}** …  📁 `logs/{log_file.name}`")
        log_box = st.empty()
        lines   = []

        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1, cwd=str(BASE_DIR),
            )
            with open(log_file, "w") as lf:
                lf.write(f"=== {label} started at {_dt.now()} ===\n")
                for raw in proc.stdout:
                    line = raw.rstrip()
                    ts   = _dt.now().strftime("%H:%M:%S")
                    tl   = f"[{ts}] {line}"
                    lines.append(tl); lf.write(tl + "\n"); lf.flush()
                    log_box.code("\n".join(lines[-30:]), language=None)
                proc.wait(timeout=300)
                lf.write(f"\n=== finished rc={proc.returncode} at {_dt.now()} ===\n")
            if proc.returncode == 0:
                st.success(f"✅ {label} completed.")
            else:
                st.error(f"❌ {label} exited with code {proc.returncode}.")
            with st.expander("📋 Full log"):
                st.code("\n".join(lines) or "(no output)", language=None)
        except subprocess.TimeoutExpired:
            proc.kill(); st.error(f"⏱ {label} timed out after 300s.")
        except Exception as exc:
            st.error(f"Error: {exc}")

    st.markdown("#### Step 1 — Fetch Jobs")
    p1, p2 = st.columns(2)
    with p1:
        st.markdown("**App1 — SerpApi Job Board**  \nSearches Google Jobs for SRE/DevOps roles across the US.")
        if st.button("▶ Run App1 (SerpApi)", width="stretch", key="run_app1"):
            _run([sys.executable, "pipeline_app1.py"], "App1_Macro_Scraper")
    with p2:
        st.markdown("**App2 — Target Company ATS**  \nPolls Greenhouse/Lever/SerpApi for 51 target companies.")
        if st.button("▶ Run App2 (Target ATS)", width="stretch", key="run_app2"):
            _run([sys.executable, "pipeline_app2.py"], "App2_Target_Monitor")

    st.markdown("---")
    st.markdown("#### Step 2 — Tailor Resumes")
    st.markdown(
        "For each `READY_TO_TAILOR` job → DeepSeek tailors your resume → "
        "LaTeX PDF compiled → email sent with PDF + AI reason + added skills."
    )
    if st.button("▶ Run Tailor Engine", width="stretch", key="run_tailor"):
        _run([sys.executable, "main.py"], "Resume_Tailor_Engine")

    st.markdown("---")
    rc = len(query("SELECT job_id FROM jobs WHERE status='READY_TO_TAILOR'"))
    ec = len(query("SELECT job_id FROM jobs WHERE status='EMAILED'"))
    st.info(f"**Queue:** {rc} ready to tailor  |  {ec} already emailed")

    # Log viewer
    st.markdown("---")
    st.markdown("#### 📋 Recent Log Files")
    log_files = sorted(LOGS_DIR.glob("*.log"), reverse=True)[:10] if LOGS_DIR.exists() else []
    if log_files:
        sel_log = st.selectbox("View log file", [f.name for f in log_files], key="log_sel")
        if sel_log:
            with open(LOGS_DIR / sel_log) as lf:
                content = lf.read()
            st.code(content[-5000:] if len(content) > 5000 else content, language=None)
    else:
        st.caption("No log files yet — run a pipeline first.")


# ============================================================================
# Tab 4 — Knowledge Base
# ============================================================================
with tab4:
    c_title4, c_refresh4 = st.columns([10, 1])
    with c_title4:
        st.subheader("Knowledge Base")
    with c_refresh4:
        if st.button("🔄", key="ref4", help="Refresh"):
            st.rerun()

    st.caption("Pre-approved answers to common application questions. DeepSeek uses these when filling forms.")

    kb_rows = query("SELECT rowid, question_signature, human_answer FROM knowledge_base ORDER BY rowid")

    if not kb_rows:
        common_qa = [
            ("Are you legally authorized to work in the United States?", "Yes"),
            ("Do you now or will you in the future require sponsorship for employment visa status (e.g., H-1B)?",
             "Yes, I currently hold H1B status and require H1B transfer sponsorship."),
            ("Desired salary / compensation",
             "Open to discussion based on the role and total compensation package."),
            ("Years of experience in software engineering", "3.5"),
            ("Highest level of education", "Master of Science in Computer Science"),
            ("LinkedIn profile URL", "https://www.linkedin.com/in/akukkapa/"),
            ("GitHub profile URL", "https://github.com/AbhiramKukkapalli"),
            ("Are you willing to relocate?",
             "I prefer remote or hybrid roles in the Gainesville, FL area, but open to discussing."),
            ("How did you hear about this role?", "Online job board"),
            ("Veteran status", "I am not a veteran."),
            ("Gender (voluntary)", "Prefer not to say"),
            ("Race/Ethnicity (voluntary)", "Prefer not to say"),
            ("Disability status (voluntary)", "No disability"),
        ]
        for q, a in common_qa:
            write("INSERT OR IGNORE INTO knowledge_base (question_signature, human_answer) VALUES (?,?)", (q, a))
        st.rerun()

    for row in kb_rows:
        with st.expander(f"Q: {row['question_signature'][:90]}"):
            new_ans = st.text_area(
                "Answer", row["human_answer"] or "", height=80, key=f"kb_{row['rowid']}",
                label_visibility="collapsed",
            )
            ca, cb = st.columns([1, 4])
            with ca:
                if st.button("💾 Save", key=f"kb_s_{row['rowid']}"):
                    write("UPDATE knowledge_base SET human_answer=? WHERE rowid=?",
                          (new_ans, row["rowid"]))
                    st.success("Saved.")
            with cb:
                if st.button("🗑 Delete", key=f"kb_d_{row['rowid']}", type="secondary"):
                    write("DELETE FROM knowledge_base WHERE rowid=?", (row["rowid"],))
                    st.rerun()

    st.markdown("---")
    with st.expander("➕ Add new question"):
        new_q = st.text_input("Question (exact wording from the form)", key="kb_new_q")
        new_a = st.text_area("Your answer", key="kb_new_a", height=80, label_visibility="collapsed")
        if st.button("Add", key="kb_add"):
            if new_q:
                write("INSERT OR IGNORE INTO knowledge_base (question_signature, human_answer) VALUES (?,?)",
                      (new_q, new_a))
                st.success("Added!"); st.rerun()
            else:
                st.warning("Question is required.")


# ============================================================================
# Tab 5 — Analytics
# ============================================================================
with tab5:
    c_title5, c_refresh5 = st.columns([10, 1])
    with c_title5:
        st.subheader("Analytics & Cost")
    with c_refresh5:
        if st.button("🔄", key="ref5", help="Refresh"):
            st.rerun()

    col_l, col_r = st.columns([3, 2])

    with col_l:
        st.markdown("#### Pattern Analysis")
        try:
            sys.path.insert(0, str(BASE_DIR))
            from analytics.pattern_analysis import analyze_patterns
            result = analyze_patterns(DB_PATH)
        except Exception as exc:
            result = {"error": str(exc)}

        if "error" in result:
            st.warning(result["error"])
            if "current" in result:
                pct = result["current"] / max(result["threshold"], 1)
                st.progress(pct, text=f"{result['current']}/{result['threshold']} applications needed")
        else:
            meta = result["metadata"]
            k1, k2, k3, k4 = st.columns(4)
            k1.metric("Total", meta["total"])
            k2.metric("Positive", meta["by_outcome"]["positive"])
            k3.metric("Negative", meta["by_outcome"]["negative"])
            k4.metric("Pending",  meta["by_outcome"]["pending"])

            st.markdown("**Conversion Funnel**")
            total = meta["total"] or 1
            for status, cnt in sorted(result.get("funnel", {}).items(), key=lambda x: -x[1]):
                pct  = round(cnt / total * 100)
                color = STATUS_COLOR.get(status, "#888")
                st.markdown(
                    f'<div style="margin:2px 0">'
                    f'<span style="display:inline-block;width:200px;font-size:0.82em">{status}</span>'
                    f'<span style="display:inline-block;width:{max(2,pct)*2}px;height:12px;'
                    f'background:{color};border-radius:2px;vertical-align:middle"></span>'
                    f' <span style="font-size:0.82em">{cnt} ({pct}%)</span></div>',
                    unsafe_allow_html=True,
                )
            for r in result.get("recommendations", []):
                icon = {"high": "🔴", "medium": "🟡", "low": "🟢"}.get(r["impact"], "⚪")
                st.info(f"{icon} {r['action']}")

    with col_r:
        st.markdown("#### Cost Summary")
        costed = query("SELECT company_name, title, tokens_used, cost_usd FROM jobs WHERE tokens_used > 0 ORDER BY cost_usd DESC")
        if costed:
            st.metric("Total Tokens", f"{sum(j['tokens_used'] for j in costed):,}")
            st.metric("Total Cost",   f"${sum(j['cost_usd'] for j in costed):.4f}")
            st.markdown("---")
            for j in costed[:10]:
                st.caption(f"${j['cost_usd']:.4f} — {j['company_name']} / {(j['title'] or '')[:30]}")
        else:
            st.info("No cost data yet.")


# ============================================================================
# Tab 6 — Follow-ups
# ============================================================================
with tab6:
    c_title6, c_refresh6 = st.columns([10, 1])
    with c_title6:
        st.subheader("Follow-up Cadence")
    with c_refresh6:
        if st.button("🔄", key="ref6", help="Refresh"):
            st.rerun()

    try:
        from monitoring.followup_cadence import (
            get_followup_status, get_urgency_summary, add_followup
        )
        entries = get_followup_status(DB_PATH)
        summary = get_urgency_summary(DB_PATH)
    except Exception as exc:
        st.error(f"Could not load followup module: {exc}")
        entries, summary = [], {}

    if summary and summary.get("total", 0) > 0:
        s1, s2, s3, s4, s5 = st.columns(5)
        s1.metric("Active",     summary["total"])
        s2.metric("🔴 Urgent",  summary["urgent"])
        s3.metric("🟠 Overdue", summary["overdue"])
        s4.metric("🟡 Waiting", summary["waiting"])
        s5.metric("❄️ Cold",    summary["cold"])
        st.markdown("---")

    if not entries:
        st.info("No active applications yet. EMAILED or APPLIED jobs appear here.")
    else:
        urgency_color = {"urgent": "🔴", "overdue": "🟠", "waiting": "🟡", "cold": "❄️"}
        for entry in entries:
            jid  = entry["job_id"]
            icon = urgency_color.get(entry["urgency"], "•")
            lbl  = f"{icon} {entry['company_name']} — {entry['title']}  ({entry['status']})"
            with st.expander(lbl):
                d1, d2, d3 = st.columns(3)
                d1.metric("Days since applied", entry.get("days_since_app") or "—")
                d2.metric("Follow-ups done",    entry.get("followup_count", 0))
                d3.metric("Next follow-up",      entry.get("next_followup_date") or "—")

                fu_url = entry.get("job_url", "")
                if fu_url and "example.com" not in fu_url:
                    st.markdown(f"🔗 [Job Posting]({fu_url})")
                ln = (f"https://www.linkedin.com/search/results/people/"
                      f"?keywords={entry['company_name'].replace(' ','%20')}%20recruiter")
                st.link_button("🔗 Find Recruiter on LinkedIn", ln)

                if entry.get("followups"):
                    st.markdown("**Previous:**")
                    for fu in entry["followups"]:
                        co = f" — {fu['contact']}" if fu.get("contact") else ""
                        no = f" | {fu['notes']}" if fu.get("notes") else ""
                        st.caption(f"`{fu['date']}` via **{fu['channel']}**{co}{no}")

                st.markdown("**Log a follow-up:**")
                lf1, lf2, lf3 = st.columns(3)
                with lf1: ch = st.selectbox("Channel", ["email","linkedin","phone","other"], key=f"ch_{jid}")
                with lf2: ct = st.text_input("Contact", key=f"ct_{jid}", placeholder="name / email")
                with lf3: nt = st.text_input("Notes",   key=f"nt_{jid}", placeholder="optional")
                if st.button("📨 Log", key=f"fu_{jid}"):
                    if add_followup(DB_PATH, jid, ch, ct, nt):
                        st.success("Logged!"); st.rerun()


# ============================================================================
# Tab 7 — LinkedIn Outreach
# ============================================================================
_LN_JS_PATH = BASE_DIR / "linkedin" / "autoconnect.js"

def _build_script(company: str, role: str, note_tpl: str,
                  max_req: int, add_note: bool,
                  scroll_delay: int, action_delay: int, next_delay: int) -> str:
    """Read the base JS and substitute company/role/config values."""
    try:
        base = _LN_JS_PATH.read_text()
    except FileNotFoundError:
        return "// autoconnect.js not found – check linkedin/autoconnect.js"

    note = note_tpl.replace("__COMPANY__", company).replace("__ROLE__", role)
    # patch config values
    import re as _re
    base = _re.sub(r"maxRequests:\s*-?\d+",    f"maxRequests: {max_req}",     base)
    base = _re.sub(r"addNote:\s*(true|false)",  f"addNote: {'true' if add_note else 'false'}", base)
    base = _re.sub(r"scrollDelay:\s*\d+",       f"scrollDelay: {scroll_delay}", base)
    base = _re.sub(r"actionDelay:\s*\d+",       f"actionDelay: {action_delay}", base)
    base = _re.sub(r"nextPageDelay:\s*\d+",     f"nextPageDelay: {next_delay}", base)
    # replace note string
    base = _re.sub(
        r'note:\s*"[^"]*"',
        f'note: "{note}"',
        base,
    )
    return base

with tab7:
    c_t7, c_r7 = st.columns([10, 1])
    with c_t7:
        st.subheader("🔗 LinkedIn Outreach")
    with c_r7:
        if st.button("🔄", key="ref7", help="Refresh"):
            st.rerun()

    st.caption(
        "Generate a personalised LinkedIn auto-connect script for each company "
        "you've applied to. Paste the script into your browser DevTools console "
        "while on a LinkedIn People Search page."
    )

    # ── Global config ──────────────────────────────────────────────────────
    with st.expander("⚙️ Script Configuration", expanded=True):
        cfg1, cfg2, cfg3 = st.columns(3)
        with cfg1:
            max_requests = st.number_input(
                "Max invites per run", min_value=1, max_value=50, value=15,
                help="LinkedIn allows ~100/week. Keep ≤20 per session.", key="ln_max"
            )
            add_note_flag = st.checkbox("Include personalised note", value=True, key="ln_addnote")
        with cfg2:
            scroll_delay_ms = st.slider("Scroll delay (ms)", 1000, 6000, 3000, 500, key="ln_scroll")
            action_delay_ms = st.slider("Action delay (ms)", 2000, 8000, 5000, 500, key="ln_action")
        with cfg3:
            next_delay_ms   = st.slider("Next page delay (ms)", 2000, 8000, 5000, 500, key="ln_next")
            st.caption("⚠️ Faster = higher risk of LinkedIn rate-limiting. Keep delays ≥ 3 s.")

        note_template = st.text_area(
            "Note template  (`{{name}}` = recipient first name, `__COMPANY__` = company, `__ROLE__` = job title)",
            value=(
                "Hi {{name}}, I recently applied for the __ROLE__ position at __COMPANY__ "
                "and would love to connect. I have a strong background in SRE, DevOps, and "
                "cloud infrastructure. Looking forward to connecting!"
            ),
            height=100,
            key="ln_note",
        )
        if len(note_template) > 300:
            st.warning(f"⚠️ LinkedIn note limit is 300 characters. Current: {len(note_template)}")

    st.markdown("---")

    # ── Per-company script generator ───────────────────────────────────────
    st.markdown("#### 📋 Applied Companies — Generate Connect Scripts")
    st.caption(
        "Jobs with status EMAILED / APPLIED / ASSESSMENT_SENT / INTERVIEW_SCHEDULED. "
        "Click a company to generate its personalised recruiter script."
    )

    active_statuses = ("EMAILED", "APPLIED", "ASSESSMENT_SENT", "INTERVIEW_SCHEDULED")
    active_jobs = query(
        f"SELECT company_name, title, job_url, status FROM jobs "
        f"WHERE status IN ({','.join('?'*len(active_statuses))}) "
        f"ORDER BY rowid DESC",
        active_statuses,
    )

    if not active_jobs:
        st.info("No active applications yet — run the pipelines and tailor some resumes first.")
    else:
        # de-duplicate by company
        seen = set()
        unique_companies = []
        for j in active_jobs:
            c = j["company_name"]
            if c not in seen:
                seen.add(c)
                unique_companies.append(j)

        st.caption(f"**{len(unique_companies)}** unique companies · {len(active_jobs)} total active applications")

        for idx, job in enumerate(unique_companies):
            company  = job["company_name"]
            role     = job["title"] or "Software Engineer"
            status   = job["status"]
            color    = STATUS_COLOR.get(status, "#888")
            ln_search = (
                "https://www.linkedin.com/search/results/people/"
                f"?keywords={company.replace(' ', '%20')}+recruiter+engineering"
                f"&network=%5B%22F%22%2C%22S%22%5D"
            )

            with st.expander(
                f"{STATUS_EMOJI.get(status,'•')} **{company}** — {role[:50]}  "
                f"[{status}]",
                expanded=(idx == 0),
            ):
                col_a, col_b = st.columns([1, 1])
                with col_a:
                    st.markdown("**Step 1 — Open recruiter search on LinkedIn:**")
                    st.link_button("🔎 Search Recruiters on LinkedIn", ln_search)
                    st.caption(
                        "Tip: filter by 2nd-degree connections and titles like "
                        "*Recruiter*, *Talent Acquisition*, *Engineering Manager*."
                    )
                with col_b:
                    st.markdown("**Step 2 — Copy script → paste into DevTools console:**")
                    st.caption(
                        "Chrome/Edge: F12 → Console tab → paste → Enter. "
                        "The script will scroll, find Connect buttons, and send invites with your note."
                    )

                script = _build_script(
                    company, role, note_template,
                    max_requests, add_note_flag,
                    scroll_delay_ms, action_delay_ms, next_delay_ms,
                )
                st.code(script, language="javascript")
                # character count + preview of the personalised note
                preview_note = note_template.replace("{{name}}", "Alex") \
                    .replace("__COMPANY__", company).replace("__ROLE__", role)
                with st.expander("👁 Note preview (as recipient sees it)"):
                    st.info(preview_note)
                    chars = len(preview_note)
                    st.caption(f"{chars}/300 characters {'✅' if chars <= 300 else '❌ TOO LONG'}")

    st.markdown("---")

    # ── How to use ────────────────────────────────────────────────────────
    with st.expander("📖 Full instructions"):
        st.markdown("""
**How to use the LinkedIn auto-connect script**

1. **Open the LinkedIn recruiter search** using the button above.
2. Filter results to **2nd-degree connections** and add title keywords:  
   `Recruiter`, `Talent Acquisition`, `HR`, `Engineering Manager`
3. Open **DevTools** → **Console** tab:
   - Chrome/Edge: `F12` or `Ctrl+Shift+J`
   - Firefox: `F12` → **Console**
4. **Paste the entire generated script** and press `Enter`.
5. The script will automatically:
   - Scroll the page to load all results
   - Find all visible `Connect` buttons
   - Click each one, open the note dialog, paste your personalised message
   - Move to the next page and repeat
6. **Watch the console** for `INFO:` messages showing progress.

**Safety tips:**
- LinkedIn **free accounts**: ~100 invites/week hard limit
- Keep **Max invites per run** at 15–20 per search session
- Space sessions out — don't run multiple searches back-to-back
- If LinkedIn shows a "Weekly invitation limit" warning, stop immediately
- Use **2nd/3rd degree** filters to target warmer connections
        """)
