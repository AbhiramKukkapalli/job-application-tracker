"""
pipeline_app2.py
================
Full App2 pipeline: monitor target companies → tailor resume → email candidate.

Run with:
    venv/bin/python3 pipeline_app2.py

Steps (fully automated, no human approval needed):
  1. app2_target/monitor.py::run()  – target-company direct monitoring → DB insert
  2. main.py::run()                 – DeepSeek tailoring → PDF → email → status=EMAILED
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from app2_target.monitor import run as monitor
from main import run as tailor_and_email


def run():
    print("\n" + "=" * 60)
    print("  PIPELINE APP2  –  Monitor → Tailor → Email")
    print("=" * 60 + "\n")

    print(">>> Step 1: Monitoring target companies …\n")
    monitor()

    print("\n>>> Step 2: Tailoring resumes & emailing …\n")
    tailor_and_email()

    print("\n" + "=" * 60)
    print("  App2 pipeline complete.")
    print("=" * 60)


if __name__ == "__main__":
    run()
