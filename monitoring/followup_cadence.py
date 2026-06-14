"""
monitoring/followup_cadence.py
===============================
Follow-up cadence tracker for the Job Application Tracker pipeline.

Tracks when to follow up on active applications and surfaces overdue entries.
Ported and adapted from career-ops/followup-cadence.mjs (MIT license).

Public API:
    get_followup_status(db_path)  → list of application entries with urgency
    add_followup(db_path, ...)    → record a follow-up action
    get_urgency_summary(db_path)  → {urgent, overdue, waiting, cold} counts
"""

import sqlite3
from datetime import date, timedelta
from pathlib import Path

# ---------------------------------------------------------------------------
# Cadence configuration (days)
# ---------------------------------------------------------------------------
CADENCE = {
    "applied_first":          7,   # first follow-up X days after applying
    "applied_subsequent":     7,   # subsequent follow-ups every X days
    "applied_max_followups":  2,   # stop following up after N attempts
    "responded_initial":      1,   # reply within 1 day of hearing back
    "responded_subsequent":   3,   # follow up every 3 days if no response
    "interview_thankyou":     1,   # thank-you note within 1 day of interview
}

# Statuses that are actively trackable
ACTIONABLE_STATUSES = {"EMAILED", "APPLIED", "ASSESSMENT_SENT", "INTERVIEW_SCHEDULED"}


# ---------------------------------------------------------------------------
# Date helpers
# ---------------------------------------------------------------------------
def _today() -> date:
    return date.today()


def _days_since(date_str: str | None) -> int | None:
    if not date_str:
        return None
    try:
        d = date.fromisoformat(date_str[:10])
        return (_today() - d).days
    except Exception:
        return None


def _add_days(date_str: str, days: int) -> str:
    try:
        d = date.fromisoformat(date_str[:10])
        return (d + timedelta(days=days)).isoformat()
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Urgency computation
# ---------------------------------------------------------------------------
def compute_urgency(status: str, days_since_app: int | None,
                    days_since_last_followup: int | None,
                    followup_count: int) -> str:
    """Returns: 'urgent', 'overdue', 'waiting', or 'cold'."""
    if days_since_app is None:
        return "waiting"

    norm = status.upper()

    if norm in ("EMAILED", "APPLIED"):
        if followup_count >= CADENCE["applied_max_followups"]:
            return "cold"
        if followup_count == 0 and days_since_app >= CADENCE["applied_first"]:
            return "overdue"
        if followup_count > 0 and days_since_last_followup is not None:
            if days_since_last_followup >= CADENCE["applied_subsequent"]:
                return "overdue"
        return "waiting"

    if norm == "ASSESSMENT_SENT":
        if days_since_app < CADENCE["responded_initial"]:
            return "urgent"
        if days_since_app >= CADENCE["responded_subsequent"]:
            return "overdue"
        return "waiting"

    if norm == "INTERVIEW_SCHEDULED":
        if days_since_app >= CADENCE["interview_thankyou"]:
            return "overdue"
        return "waiting"

    return "waiting"


def compute_next_followup_date(status: str, app_date: str,
                                last_followup_date: str | None,
                                followup_count: int) -> str | None:
    """Returns ISO date of recommended next follow-up, or None if cold/not applicable."""
    norm = status.upper()

    if norm in ("EMAILED", "APPLIED"):
        if followup_count >= CADENCE["applied_max_followups"]:
            return None  # cold
        if followup_count == 0:
            return _add_days(app_date, CADENCE["applied_first"]) or None
        if last_followup_date:
            return _add_days(last_followup_date, CADENCE["applied_subsequent"]) or None
        return _add_days(app_date, CADENCE["applied_first"]) or None

    if norm == "ASSESSMENT_SENT":
        base = last_followup_date or app_date
        return _add_days(base, CADENCE["responded_subsequent"]) or None

    if norm == "INTERVIEW_SCHEDULED":
        return _add_days(app_date, CADENCE["interview_thankyou"]) or None

    return None


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------
def _default_db() -> str:
    return str(Path(__file__).parent.parent / "database" / "tracker.db")


def _load_followups(conn: sqlite3.Connection) -> dict[str, list[dict]]:
    """Load all followup records grouped by job_id."""
    grouped: dict[str, list[dict]] = {}
    try:
        rows = conn.execute(
            "SELECT job_id, followup_date, channel, contact, notes "
            "FROM followups ORDER BY followup_date ASC"
        ).fetchall()
        for row in rows:
            jid = row[0]
            grouped.setdefault(jid, []).append({
                "date":    row[1],
                "channel": row[2],
                "contact": row[3],
                "notes":   row[4],
            })
    except sqlite3.Error:
        pass
    return grouped


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def get_followup_status(db_path: str = "") -> list[dict]:
    """
    Return a list of active applications with urgency + next follow-up date.
    Sorted by urgency: urgent → overdue → waiting → cold.

    Each entry contains:
        job_id, company_name, title, status, applied_date (= posted_date fallback),
        days_since_app, followup_count, last_followup_date, days_since_last_followup,
        urgency, next_followup_date, days_until_next
    """
    db_path = db_path or _default_db()
    results = []

    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row

        # We use the rowid creation order as a proxy for applied date when
        # no explicit date is stored. Best-effort — app added date is
        # not formally persisted, so we use posted_date as the applied date.
        rows = conn.execute(
            "SELECT job_id, company_name, title, status, posted_date, job_url "
            "FROM jobs WHERE status IN ('EMAILED','APPLIED','ASSESSMENT_SENT','INTERVIEW_SCHEDULED')"
        ).fetchall()

        followups_by_job = _load_followups(conn)
        conn.close()
        today = _today().isoformat()

        for row in rows:
            jid        = row["job_id"]
            status     = row["status"] or ""
            app_date   = row["posted_date"] or today  # best proxy

            job_followups = followups_by_job.get(jid, [])
            followup_count = len(job_followups)

            last_fu_date = None
            if job_followups:
                last_fu_date = max(f["date"] for f in job_followups if f.get("date"))

            days_since_app  = _days_since(app_date)
            days_since_last = _days_since(last_fu_date)

            urgency  = compute_urgency(status, days_since_app, days_since_last, followup_count)
            next_due = compute_next_followup_date(status, app_date, last_fu_date, followup_count)

            days_until_next = None
            if next_due:
                try:
                    days_until_next = (date.fromisoformat(next_due) - _today()).days
                except Exception:
                    pass

            results.append({
                "job_id":                  jid,
                "company_name":            row["company_name"] or "",
                "title":                   row["title"] or "",
                "status":                  status,
                "job_url":                 row["job_url"] or "",
                "app_date":                app_date,
                "days_since_app":          days_since_app,
                "followup_count":          followup_count,
                "last_followup_date":      last_fu_date,
                "days_since_last_followup": days_since_last,
                "urgency":                 urgency,
                "next_followup_date":      next_due,
                "days_until_next":         days_until_next,
                "followups":               job_followups,
            })

    except sqlite3.Error as exc:
        print(f"[followup] ✗ DB error: {exc}")
        return []

    urgency_order = {"urgent": 0, "overdue": 1, "waiting": 2, "cold": 3}
    results.sort(key=lambda x: urgency_order.get(x["urgency"], 9))
    return results


def get_urgency_summary(db_path: str = "") -> dict[str, int]:
    """Returns counts: {urgent, overdue, waiting, cold, total}."""
    entries = get_followup_status(db_path)
    summary: dict[str, int] = {"urgent": 0, "overdue": 0, "waiting": 0, "cold": 0, "total": len(entries)}
    for e in entries:
        u = e.get("urgency", "waiting")
        if u in summary:
            summary[u] += 1
    return summary


def add_followup(db_path: str = "", job_id: str = "",
                 channel: str = "email", contact: str = "",
                 notes: str = "") -> bool:
    """Record a follow-up action for a job. Returns True on success."""
    db_path = db_path or _default_db()
    if not job_id:
        return False
    try:
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO followups (job_id, followup_date, channel, contact, notes) "
            "VALUES (?, ?, ?, ?, ?)",
            (job_id, _today().isoformat(), channel, contact, notes),
        )
        conn.commit()
        conn.close()
        return True
    except sqlite3.Error as exc:
        print(f"[followup] ✗ Failed to add follow-up: {exc}")
        return False


def delete_followup(db_path: str = "", followup_id: int = 0) -> bool:
    """Delete a followup record by its ID."""
    db_path = db_path or _default_db()
    try:
        conn = sqlite3.connect(db_path)
        conn.execute("DELETE FROM followups WHERE id=?", (followup_id,))
        conn.commit()
        conn.close()
        return True
    except sqlite3.Error as exc:
        print(f"[followup] ✗ Failed to delete follow-up: {exc}")
        return False


# ---------------------------------------------------------------------------
# CLI test
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    summary = get_urgency_summary()
    print(f"\nFollow-up summary: {summary}")
    entries = get_followup_status()
    urgency_icon = {"urgent": "🔴 URGENT", "overdue": "🟠 OVERDUE",
                    "waiting": "🟡 waiting", "cold": "❄️  cold"}
    print(f"\n{'#':<5} {'Company':<20} {'Status':<22} {'Days':<6} {'F/Us':<5} {'Next':<12} Urgency")
    print("-" * 80)
    for e in entries:
        icon = urgency_icon.get(e["urgency"], e["urgency"])
        print(f"{str(e['job_id'][:6]):<5} {e['company_name'][:19]:<20} {e['status']:<22} "
              f"{str(e['days_since_app'] or '-'):<6} {e['followup_count']:<5} "
              f"{(e['next_followup_date'] or '-'):<12} {icon}")
