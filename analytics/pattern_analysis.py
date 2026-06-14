"""
analytics/pattern_analysis.py
==============================
Rejection pattern detector and conversion funnel analysis.
Ported and adapted from career-ops/analyze-patterns.mjs (MIT license).

Public API:
    analyze_patterns(db_path)  → full analysis dict
    print_summary(result)      → human-readable output
"""

import sqlite3
from datetime import date
from pathlib import Path

DB_DEFAULT = str(Path(__file__).parent.parent / "database" / "tracker.db")
MIN_THRESHOLD = 5  # minimum applications beyond READY_TO_TAILOR to run analysis

# Status → outcome mapping
OUTCOME_MAP = {
    "EMAILED":             "positive",
    "APPLIED":             "positive",
    "INTERVIEW_SCHEDULED": "positive",
    "OFFER_RECEIVED":      "positive",
    "ASSESSMENT_SENT":     "positive",
    "REJECTED":            "negative",
    "MANUAL_INTERVENTION": "negative",
    "READY_TO_TAILOR":     "pending",
    "READY_TO_APPLY":      "pending",
}

# Sponsorship / visa blocker keywords in raw descriptions
SPONSORSHIP_BLOCKERS = [
    "no sponsorship", "us citizens only", "no visa", "green card only",
    "not eligible for sponsorship", "permanent resident only", "must be authorized",
]

STACK_KEYWORDS = [
    "javascript", "typescript", "ruby", "php", "go ", "golang", "rust",
    "react", "angular", "vue", "django", "flask", "rails", ".net", "c#",
    "swift", "kotlin", "node.js", "nodejs",
]


def _classify_outcome(status: str) -> str:
    return OUTCOME_MAP.get(status.upper(), "pending")


def _score_stats(scores: list[float]) -> dict:
    if not scores:
        return {"avg": 0.0, "min": 0.0, "max": 0.0, "count": 0}
    avg = sum(scores) / len(scores)
    return {
        "avg":   round(avg, 2),
        "min":   min(scores),
        "max":   max(scores),
        "count": len(scores),
    }


def _detect_blockers(description: str) -> list[str]:
    """Return list of blocker types found in a job description."""
    blockers = []
    desc_lower = (description or "").lower()

    if any(kw in desc_lower for kw in SPONSORSHIP_BLOCKERS):
        blockers.append("no-sponsorship")

    if any(kw in desc_lower for kw in STACK_KEYWORDS):
        blockers.append("stack-mismatch")

    return blockers


def analyze_patterns(db_path: str = "") -> dict:
    """
    Analyze all jobs in tracker.db and return a structured insights dict.

    Returns keys:
        metadata, funnel, score_comparison, source_breakdown,
        blockers, score_threshold, recommendations, top_companies
    """
    db_path = db_path or DB_DEFAULT
    if not Path(db_path).exists():
        return {"error": "tracker.db not found."}

    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM jobs").fetchall()
        conn.close()
        jobs = [dict(r) for r in rows]
    except sqlite3.Error as exc:
        return {"error": f"DB read error: {exc}"}

    if not jobs:
        return {"error": "No jobs in database yet."}

    # Count jobs beyond READY_TO_TAILOR
    actionable = [j for j in jobs if j.get("status", "") not in
                  ("READY_TO_TAILOR", "READY_TO_APPLY", "")]
    if len(actionable) < MIN_THRESHOLD:
        return {
            "error": (f"Not enough data: {len(actionable)}/{MIN_THRESHOLD} applications "
                      f"have progressed beyond evaluation. Keep applying and come back."),
            "current": len(actionable),
            "threshold": MIN_THRESHOLD,
        }

    today_str = date.today().isoformat()

    # Enrich with outcome + score
    for j in jobs:
        j["outcome"] = _classify_outcome(j.get("status", ""))
        # Prefer ai_score, fall back to 0
        raw_score = j.get("ai_score") or 0
        j["score_num"] = int(raw_score) if raw_score else 0

    # ── Funnel ──────────────────────────────────────────────────────────────
    funnel: dict[str, int] = {}
    for j in jobs:
        s = j.get("status", "UNKNOWN")
        funnel[s] = funnel.get(s, 0) + 1

    # ── Score by outcome ────────────────────────────────────────────────────
    scores_by_outcome: dict[str, list[float]] = {
        "positive": [], "negative": [], "pending": []
    }
    for j in jobs:
        sc = j["score_num"]
        if sc > 0:
            scores_by_outcome[j["outcome"]].append(sc)

    score_comparison = {
        k: _score_stats(v) for k, v in scores_by_outcome.items()
    }

    # ── Source breakdown ────────────────────────────────────────────────────
    source_map: dict[str, dict] = {}
    for j in jobs:
        src = j.get("source_app") or "UNKNOWN"
        if src not in source_map:
            source_map[src] = {"total": 0, "positive": 0, "negative": 0, "pending": 0}
        source_map[src]["total"] += 1
        source_map[src][j["outcome"]] += 1

    source_breakdown = [
        {
            "source": src,
            **data,
            "conversion_rate": round(data["positive"] / data["total"] * 100)
            if data["total"] else 0,
        }
        for src, data in source_map.items()
    ]
    source_breakdown.sort(key=lambda x: -x["total"])

    # ── Blocker analysis (on negative outcomes) ─────────────────────────────
    blocker_counts: dict[str, int] = {}
    for j in jobs:
        if j["outcome"] == "negative":
            for b in _detect_blockers(j.get("raw_description", "")):
                blocker_counts[b] = blocker_counts.get(b, 0) + 1

    blockers = [
        {
            "blocker":    b,
            "frequency":  cnt,
            "percentage": round(cnt / len(jobs) * 100),
        }
        for b, cnt in sorted(blocker_counts.items(), key=lambda x: -x[1])
    ]

    # ── Legitimacy analysis ─────────────────────────────────────────────────
    legit_scores = [j.get("legitimacy_score") or 100 for j in jobs if j.get("legitimacy_score")]
    avg_legit = round(sum(legit_scores) / len(legit_scores)) if legit_scores else 100
    low_legit = [j for j in jobs if (j.get("legitimacy_score") or 100) < 60]

    # ── Score threshold ─────────────────────────────────────────────────────
    positive_scores = scores_by_outcome["positive"]
    min_pos = min(positive_scores) if positive_scores else 0
    score_threshold = {
        "recommended": min_pos if min_pos > 0 else 75,
        "reasoning": (
            f"Lowest score among positive outcomes is {min_pos}."
            if positive_scores
            else "Not enough positive outcomes to determine threshold."
        ),
    }

    # ── Top companies (most applications) ───────────────────────────────────
    company_map: dict[str, dict] = {}
    for j in jobs:
        co = j.get("company_name") or "Unknown"
        if co not in company_map:
            company_map[co] = {"total": 0, "positive": 0, "negative": 0}
        company_map[co]["total"] += 1
        company_map[co][j["outcome"]] += 1

    top_companies = sorted(
        [{"company": co, **data} for co, data in company_map.items()],
        key=lambda x: -x["total"]
    )[:10]

    # ── Recommendations ──────────────────────────────────────────────────────
    recommendations = []

    no_spon = blocker_counts.get("no-sponsorship", 0)
    if no_spon and no_spon / len(jobs) >= 0.15:
        recommendations.append({
            "action": "Tighten sponsorship filter — many descriptions contain 'no sponsorship' language",
            "reasoning": f"{no_spon} of {len(jobs)} jobs hit a sponsorship blocker.",
            "impact": "high",
        })

    stack = blocker_counts.get("stack-mismatch", 0)
    if stack and stack / len(jobs) >= 0.20:
        recommendations.append({
            "action": "Filter roles requiring JavaScript/TypeScript/Ruby as PRIMARY stack",
            "reasoning": f"{stack} of {len(jobs)} negative outcomes had stack mismatches.",
            "impact": "medium",
        })

    if low_legit:
        recommendations.append({
            "action": f"Review {len(low_legit)} low-legitimacy job(s) — possible ghost/scam postings",
            "reasoning": "Legitimacy score < 60 — these may be fake or recycled postings.",
            "impact": "medium",
        })

    neg = scores_by_outcome["negative"]
    pos = scores_by_outcome["positive"]
    if neg and pos and _score_stats(neg)["avg"] >= _score_stats(pos)["avg"] - 5:
        recommendations.append({
            "action": f"Consider raising score threshold to {score_threshold['recommended'] + 5}",
            "reasoning": "Positive and negative outcomes have similar average scores — raise the bar.",
            "impact": "low",
        })

    # ── Date range ───────────────────────────────────────────────────────────
    dates = sorted([j.get("posted_date") or "" for j in jobs if j.get("posted_date")])

    return {
        "metadata": {
            "total":          len(jobs),
            "analysis_date":  today_str,
            "date_range":     {"from": dates[0] if dates else "", "to": dates[-1] if dates else ""},
            "by_outcome": {
                "positive": sum(1 for j in jobs if j["outcome"] == "positive"),
                "negative": sum(1 for j in jobs if j["outcome"] == "negative"),
                "pending":  sum(1 for j in jobs if j["outcome"] == "pending"),
            },
            "avg_legitimacy_score": avg_legit,
            "low_legit_count":      len(low_legit),
        },
        "funnel":           funnel,
        "score_comparison": score_comparison,
        "source_breakdown": source_breakdown,
        "blockers":         blockers,
        "score_threshold":  score_threshold,
        "top_companies":    top_companies,
        "recommendations":  recommendations,
    }


def print_summary(result: dict) -> None:
    if "error" in result:
        print(f"\n{result['error']}\n")
        return

    meta = result["metadata"]
    print(f"\n{'='*60}")
    print(f"  Pattern Analysis — {meta['analysis_date']}")
    print(f"  {meta['total']} total jobs | positive={meta['by_outcome']['positive']} "
          f"negative={meta['by_outcome']['negative']} pending={meta['by_outcome']['pending']}")
    print(f"{'='*60}\n")

    print("CONVERSION FUNNEL")
    print("-" * 40)
    for status, count in sorted(result["funnel"].items(), key=lambda x: -x[1]):
        pct = round(count / meta["total"] * 100)
        print(f"  {status:<28} {count:>3} ({pct}%)")

    print("\nSCORE BY OUTCOME")
    print("-" * 40)
    for outcome, stats in result["score_comparison"].items():
        if stats["count"] > 0:
            print(f"  {outcome:<15} avg={stats['avg']} min={stats['min']} "
                  f"max={stats['max']} n={stats['count']}")

    if result["blockers"]:
        print("\nTOP BLOCKERS (negative outcomes)")
        print("-" * 40)
        for b in result["blockers"]:
            print(f"  {b['blocker']:<25} {b['frequency']}x ({b['percentage']}%)")

    print(f"\nSCORE THRESHOLD: {result['score_threshold']['recommended']}/100")
    print(f"  {result['score_threshold']['reasoning']}")

    if result["recommendations"]:
        print("\nRECOMMENDATIONS")
        print("=" * 60)
        for i, r in enumerate(result["recommendations"], 1):
            print(f"  {i}. [{r['impact'].upper()}] {r['action']}")
            print(f"     {r['reasoning']}")
    print()


if __name__ == "__main__":
    result = analyze_patterns()
    print_summary(result)
