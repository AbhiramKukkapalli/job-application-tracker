# 💼 Job Application Tracker

An end-to-end automated job application system that scrapes job boards, tailors your resume with AI (DeepSeek), compiles a LaTeX PDF, emails it, and tracks every application through a Streamlit dashboard.

---

## Architecture

```
┌─────────────────────────────────────────────────────┐
│                   Streamlit Dashboard                │
│  Overview │ Details │ Pipelines │ KB │ Analytics │ Follow-ups │
└─────────────┬───────────────────────────────────────┘
              │ triggers
    ┌─────────┴──────────┐
    │                    │
┌───▼────────┐   ┌───────▼──────┐
│ pipeline_  │   │ pipeline_    │
│ app1.py    │   │ app2.py      │
│ (SerpApi / │   │ (Greenhouse/ │
│  Google    │   │  Lever /     │
│  Jobs)     │   │  SerpApi)    │
└─────┬──────┘   └──────┬───────┘
      └────────┬─────────┘
               │ READY_TO_TAILOR jobs
          ┌────▼──────┐
          │  main.py  │  ← apply_engine.py / DeepSeek
          │  Tailor   │    LaTeX → PDF → Email
          └─────┬─────┘
                │
         ┌──────▼──────┐
         │  SQLite DB  │  database/tracker.db
         └─────────────┘
```

---

## Quick Start (Local)

### Prerequisites
- Python 3.11+
- `pdflatex` (TeX Live) — for PDF compilation
- Accounts: DeepSeek API, SerpApi, Gmail (App Password)

```bash
# 1. Clone & set up venv
git clone https://github.com/<you>/job-tracker.git
cd job-tracker
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

# 2. Configure secrets
cp .env.example .env
nano .env          # fill in all API keys

# 3. Initialise database
python database/schema.py

# 4. Launch dashboard
venv/bin/streamlit run dashboard.py --server.port 8501
```

Open **http://localhost:8501** — go to **🤖 Pipelines** → Run App1/App2, then Tailor.

---

## Docker / TrueNAS Deployment

```bash
# 1. Copy env template
cp .env.example .env
nano .env

# 2. Build & start
docker compose up -d --build

# Dashboard at http://<host>:8501
# Logs:  docker compose logs -f job-tracker
# Shell: docker compose exec job-tracker bash
```

### TrueNAS-specific: bind-mount to a dataset

Edit `docker-compose.yml` volumes section to point at your pool:

```yaml
volumes:
  tracker-db:
    driver: local
    driver_opts:
      type: none
      o: bind
      device: /mnt/tank/job-tracker/database

  tracker-pdfs:
    driver: local
    driver_opts:
      type: none
      o: bind
      device: /mnt/tank/job-tracker/tailored_resumes

  tracker-logs:
    driver: local
    driver_opts:
      type: none
      o: bind
      device: /mnt/tank/job-tracker/logs
```

---

## Environment Variables

| Variable | Required | Description |
|---|---|---|
| `DEEPSEEK_API_KEY` | ✅ | DeepSeek (or OpenAI-compatible) API key |
| `DEEPSEEK_BASE_URL` | — | Default: `https://api.deepseek.com/v1` |
| `DEEPSEEK_MODEL` | — | Default: `deepseek-chat` |
| `SERPAPI_KEY` | ✅ | SerpApi key for Google Jobs / company ATS |
| `SMTP_HOST` | ✅ | e.g. `smtp.gmail.com` |
| `SMTP_PORT` | — | Default: `587` |
| `SMTP_USER` | ✅ | Your Gmail address |
| `SMTP_PASS` | ✅ | Gmail App Password (16 chars) |
| `EMAIL_FROM` | ✅ | Sender address |
| `EMAIL_TO` | ✅ | Your personal email (receives tailored resumes) |
| `IMAP_HOST` | — | Default: `imap.gmail.com` |
| `IMAP_USER` | — | IMAP login (usually same as SMTP_USER) |
| `IMAP_PASS` | — | IMAP password |
| `DASHBOARD_PORT` | — | Host port for dashboard (default: `8501`) |
| `TZ` | — | Timezone (default: `America/New_York`) |

---

## Project Structure

```
job-tracker/
├── dashboard.py              # Streamlit UI (6 tabs)
├── main.py                   # Tailor engine entry point
├── apply_engine.py           # Resume tailoring + email dispatch
├── pipeline_app1.py          # App1: SerpApi / Google Jobs scraper
├── pipeline_app2.py          # App2: Target company ATS monitor
├── portals.yml               # Target company list (51 companies)
│
├── app1_macro/
│   └── scraper.py            # SerpApi job search logic
├── app2_target/
│   └── monitor.py            # Greenhouse / Lever / SerpApi polling
│
├── analytics/
│   ├── __init__.py
│   └── pattern_analysis.py   # Conversion funnel + AI recommendations
│
├── monitoring/
│   ├── email_sender.py       # SMTP email with PDF attachment
│   ├── mail_listener.py      # IMAP reply / status detection
│   └── followup_cadence.py   # Urgency-sorted follow-up tracker
│
├── database/
│   └── schema.py             # SQLite schema + migrations
│
├── shared_assets/
│   └── resume_template.tex   # LaTeX resume base template
│
├── tailored_resumes/         # Generated PDFs (git-ignored)
├── logs/                     # Pipeline run logs (git-ignored)
│
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── .env.example
└── .gitignore
```

---

## Dashboard Tabs

| Tab | Purpose |
|---|---|
| 🏠 Overview | KPI metrics + searchable/filterable job table |
| 🔍 Job Details | Full job view, status edit, cover letter, report, PDF download |
| 🤖 Pipelines | Run App1 / App2 / Tailor with real-time log streaming |
| 🗄 Knowledge Base | Pre-approved Q&A for application forms (editable) |
| 📊 Analytics | Conversion funnel, AI pattern analysis, cost tracker |
| 📅 Follow-ups | Urgency-sorted applications with follow-up logging |

---

## Application Flow

```
App1/App2 scrapes jobs
       ↓
  AI scoring + legitimacy check (DeepSeek)
       ↓  score ≥ threshold?
  status = READY_TO_TAILOR
       ↓
  Tailor Engine (main.py)
       ↓
  DeepSeek tailors LaTeX resume + writes cover letter + comp research
       ↓
  pdflatex compiles → PDF saved to tailored_resumes/
       ↓
  Email sent (PDF + AI summary)   status = EMAILED
       ↓
  Mail listener detects replies   status = APPLIED / INTERVIEW_SCHEDULED / …
       ↓
  Follow-up cadence reminds you to ping recruiters
```

---

## GitHub Push (first time)

```bash
git init
git add .
git commit -m "feat: initial job tracker commit"
git remote add origin https://github.com/<you>/job-tracker.git
git push -u origin main
```

> ⚠️ `.env` and `database/tracker.db` are in `.gitignore` — secrets never leave your machine.
