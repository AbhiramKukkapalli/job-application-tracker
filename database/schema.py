import sqlite3
import os

# Ensure the database directory exists
db_path = os.path.join(os.path.dirname(__file__), "tracker.db")

conn = sqlite3.connect(db_path)
cursor = conn.cursor()

# ---------------------------------------------------------------------------
# Table 1 – jobs
# ---------------------------------------------------------------------------
cursor.execute("""
    CREATE TABLE IF NOT EXISTS jobs (
        job_id              TEXT PRIMARY KEY,
        source_app          TEXT,
        company_name        TEXT,
        title               TEXT,
        job_url             TEXT,
        raw_description     TEXT,
        status              TEXT,
        tokens_used         INTEGER DEFAULT 0,
        cost_usd            REAL    DEFAULT 0.0,
        cover_letter        TEXT,
        proposed_form_data  TEXT,
        workday_email       TEXT,
        workday_password    TEXT,
        posted_date         TEXT,
        report_md           TEXT,
        comp_research       TEXT,
        ai_score            INTEGER DEFAULT 0,
        legitimacy_score    INTEGER DEFAULT 100,
        is_live             INTEGER DEFAULT 1
    )
""")

# ---------------------------------------------------------------------------
# Table 2 – knowledge_base
# ---------------------------------------------------------------------------
cursor.execute("""
    CREATE TABLE IF NOT EXISTS knowledge_base (
        question_signature  TEXT UNIQUE,
        human_answer        TEXT
    )
""")

# ---------------------------------------------------------------------------
# Table 3 – followups  (tracks outreach after applying)
# ---------------------------------------------------------------------------
cursor.execute("""
    CREATE TABLE IF NOT EXISTS followups (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        job_id          TEXT NOT NULL,
        followup_date   TEXT NOT NULL,
        channel         TEXT DEFAULT 'email',
        contact         TEXT DEFAULT '',
        notes           TEXT DEFAULT ''
    )
""")

# ---------------------------------------------------------------------------
# Lightweight migration: add any columns missing from pre-existing databases
# ---------------------------------------------------------------------------
existing_cols = {row[1] for row in cursor.execute("PRAGMA table_info(jobs)").fetchall()}

jobs_migrations = {
    "title":             "ALTER TABLE jobs ADD COLUMN title TEXT",
    "tokens_used":       "ALTER TABLE jobs ADD COLUMN tokens_used INTEGER DEFAULT 0",
    "cost_usd":          "ALTER TABLE jobs ADD COLUMN cost_usd REAL DEFAULT 0.0",
    "cover_letter":      "ALTER TABLE jobs ADD COLUMN cover_letter TEXT",
    "proposed_form_data":"ALTER TABLE jobs ADD COLUMN proposed_form_data TEXT",
    "workday_email":     "ALTER TABLE jobs ADD COLUMN workday_email TEXT",
    "workday_password":  "ALTER TABLE jobs ADD COLUMN workday_password TEXT",
    "posted_date":       "ALTER TABLE jobs ADD COLUMN posted_date TEXT",
    "report_md":         "ALTER TABLE jobs ADD COLUMN report_md TEXT",
    "comp_research":     "ALTER TABLE jobs ADD COLUMN comp_research TEXT",
    "ai_score":          "ALTER TABLE jobs ADD COLUMN ai_score INTEGER DEFAULT 0",
    "legitimacy_score":  "ALTER TABLE jobs ADD COLUMN legitimacy_score INTEGER DEFAULT 100",
    "is_live":           "ALTER TABLE jobs ADD COLUMN is_live INTEGER DEFAULT 1",
}

for col, ddl in jobs_migrations.items():
    if col not in existing_cols:
        cursor.execute(ddl)
        print(f"[schema]  ➕ Added missing column to jobs: {col}")

conn.commit()
conn.close()

print(f"Database initialised successfully at: {db_path}")
