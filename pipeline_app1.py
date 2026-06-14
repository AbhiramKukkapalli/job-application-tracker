"""
pipeline_app1.py
================
Full App1 pipeline: scrape macro job boards → tailor resume → email candidate.

Run with:
    venv/bin/python3 pipeline_app1.py

Steps (fully automated, no human approval needed):
  1. app1_macro/scraper.py::run()  – SerpApi search → DeepSeek scoring → DB insert
  2. main.py::run()                – DeepSeek tailoring → PDF → email → status=EMAILED
"""

import sys
from pathlib import Path

# Ensure project root is on the path
sys.path.insert(0, str(Path(__file__).parent))

from app1_macro.scraper import run as scrape
from main import run as tailor_and_email


def run():
    print("\n" + "=" * 60)
    print("  PIPELINE APP1  –  Scrape → Tailor → Email")
    print("=" * 60 + "\n")

    print(">>> Step 1: Scraping macro job boards …\n")
    scrape()

    print("\n>>> Step 2: Tailoring resumes & emailing …\n")
    tailor_and_email()

    print("\n" + "=" * 60)
    print("  App1 pipeline complete.")
    print("=" * 60)


if __name__ == "__main__":
    run()
