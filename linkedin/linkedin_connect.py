#!/usr/bin/env python3
"""
linkedin/linkedin_connect.py  –  Headless LinkedIn recruiter auto-connect
=========================================================================
Uses Playwright (Chromium) to automatically send connection requests
to recruiters at a target company, with a personalised note.

Called by dashboard.py as a subprocess — all output goes to stdout
so the dashboard can stream it live.

CLI usage:
  python linkedin/linkedin_connect.py \
    --company "Capital One" \
    --role "Site Reliability Engineer" \
    --note "Hi {{name}}, I applied for the SRE role at Capital One..." \
    --max-invites 15 \
    --li-at "AQEDAQq..." \
    --jsessionid "ajax:12345..."

Cookie setup (one-time):
  1. Log in to LinkedIn in your browser (Chrome/Firefox)
  2. Open DevTools → Application → Storage → Cookies → https://www.linkedin.com
  3. Copy the value of 'li_at'  (and optionally 'JSESSIONID')
  4. Paste into the dashboard's Job Details → LinkedIn Outreach section
"""

import argparse
import sys
import time

MAX_NOTE_LEN = 300
DEFAULT_DELAY = 3   # seconds between actions


def log(msg: str):
    print(msg, flush=True)


def _get_first_name(page, btn) -> str:
    """Best-effort extraction of the recipient's first name from their card."""
    try:
        card = btn.evaluate_handle(
            "el => el.closest('li') || el.closest('[data-view-name]')"
        )
        raw = card.evaluate(
            "el => (el.querySelector('.entity-result__title-line') "
            "        || el.querySelector('[aria-hidden=\"true\"] span')) "
            "       ?.innerText || ''"
        )
        name = raw.strip().split()[0].rstrip(",")
        return name if name else "there"
    except Exception:
        return "there"


def run_connect(company: str, role: str, note_tpl: str,
                max_invites: int, li_at: str, jsessionid: str) -> int:
    """
    Main automation loop.
    Returns 0 on success, 1 on auth failure, 2 on other error.
    """
    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

    note_tpl = note_tpl[:MAX_NOTE_LEN]
    search_url = (
        "https://www.linkedin.com/search/results/people/"
        f"?keywords={company.replace(' ', '%20')}+recruiter+engineering"
        "&network=%5B%22F%22%2C%22S%22%5D"
    )

    log(f"INFO: Starting LinkedIn outreach for '{company}' — '{role}'")
    log(f"INFO: Search URL: {search_url}")
    log(f"INFO: Max invites: {max_invites}")

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
                "--disable-infobars",
                "--window-size=1280,900",
            ],
        )
        ctx = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1280, "height": 900},
            locale="en-US",
        )

        # Inject LinkedIn session cookies
        cookies = [{"name": "li_at", "value": li_at,
                    "domain": ".linkedin.com", "path": "/",
                    "httpOnly": True, "secure": True}]
        if jsessionid:
            cookies.append({"name": "JSESSIONID", "value": jsessionid,
                            "domain": ".linkedin.com", "path": "/"})
        ctx.add_cookies(cookies)

        page = ctx.new_page()
        # Suppress automation detection
        page.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )

        # ── Navigate ──────────────────────────────────────────────────────
        log("INFO: Navigating to LinkedIn search results...")
        try:
            page.goto(search_url, wait_until="domcontentloaded", timeout=30_000)
        except PWTimeout:
            log("ERROR: Page load timed out. Check your internet connection.")
            browser.close()
            return 2

        time.sleep(DEFAULT_DELAY)

        # Check auth
        if any(x in page.url for x in ["authwall", "login", "checkpoint"]):
            log("ERROR: LinkedIn session expired or invalid. Please refresh your li_at cookie.")
            browser.close()
            return 1

        log("INFO: Session verified — logged in successfully.")

        sent       = 0
        page_num   = 1
        skipped    = 0

        while sent < max_invites:
            log(f"INFO: ── Page {page_num} ──────────────────────────")

            try:
                page.wait_for_load_state("networkidle", timeout=15_000)
            except PWTimeout:
                pass
            time.sleep(2)

            # ── Find Connect buttons ──────────────────────────────────────
            connect_btns = []
            # Try aria-label first (most reliable)
            for selector in [
                "button[aria-label*='Invite'][aria-label*='connect']",
                "button[aria-label*='Connect with']",
            ]:
                connect_btns = page.query_selector_all(selector)
                if connect_btns:
                    break

            # Fallback: text content
            if not connect_btns:
                all_btns = page.query_selector_all("button")
                connect_btns = [b for b in all_btns
                                if b.inner_text().strip() == "Connect"]

            if not connect_btns:
                log(f"WARN: No Connect buttons on page {page_num}. "
                    "They may all be 'Follow' or '2nd' connections.")
                skipped += 1
                if skipped >= 3:
                    log("WARN: 3 pages with no Connect buttons — stopping.")
                    break
            else:
                skipped = 0
                log(f"INFO: Found {len(connect_btns)} Connect button(s).")

                for btn in connect_btns:
                    if sent >= max_invites:
                        break

                    first_name = _get_first_name(page, btn)
                    personal_note = note_tpl.replace("{{name}}", first_name)[:MAX_NOTE_LEN]

                    try:
                        btn.scroll_into_view_if_needed()
                        btn.click()
                        time.sleep(2)

                        # ── Add a note ─────────────────────────────────
                        note_sent = False
                        try:
                            add_note = page.wait_for_selector(
                                "button[aria-label='Add a note'], "
                                "button:text-is('Add a note')",
                                timeout=4_000,
                            )
                            add_note.click()
                            time.sleep(1.5)

                            textarea = page.wait_for_selector(
                                "textarea#custom-message, "
                                "textarea[name='message'], "
                                "textarea",
                                timeout=3_000,
                            )
                            textarea.fill(personal_note)
                            time.sleep(1)
                            note_sent = True
                        except PWTimeout:
                            pass  # Modal skipped note (already sent / no note option)

                        # ── Click Send ────────────────────────────────
                        try:
                            send_btn = page.wait_for_selector(
                                "button[aria-label='Send invitation'], "
                                "button[aria-label='Send now'], "
                                "button:text-is('Send')",
                                timeout=5_000,
                            )
                            send_btn.click()
                            sent += 1
                            log(
                                f"INFO: [{sent}/{max_invites}] ✅ Invite sent to "
                                f"{first_name} (note: {'✓' if note_sent else '—'})"
                            )
                            time.sleep(DEFAULT_DELAY)

                        except PWTimeout:
                            log(f"WARN: Send button not found for {first_name}, skipping.")
                            try:
                                page.keyboard.press("Escape")
                                time.sleep(1)
                            except Exception:
                                pass

                    except Exception as exc:
                        log(f"WARN: Error on {first_name}: {exc}")
                        try:
                            page.keyboard.press("Escape")
                            time.sleep(1)
                        except Exception:
                            pass

            if sent >= max_invites:
                break

            # ── Next page ─────────────────────────────────────────────────
            try:
                next_btn = page.query_selector(
                    "button[aria-label='Next'], "
                    "button.artdeco-pagination__button--next"
                )
                if not next_btn or next_btn.is_disabled():
                    log("INFO: No more pages.")
                    break
                next_btn.click()
                page_num += 1
                time.sleep(DEFAULT_DELAY + 1)
            except Exception:
                log("INFO: Could not navigate to next page.")
                break

        browser.close()
        log(f"INFO: ✅ Done. {sent} invite(s) sent to {company} recruiters.")
        return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="LinkedIn headless auto-connect for job seekers"
    )
    parser.add_argument("--company",     required=True,  help="Target company name")
    parser.add_argument("--role",        default="Software Engineer",
                        help="Job role you applied for")
    parser.add_argument("--note",        required=True,
                        help="Connection note ({{name}} = first name, max 300 chars)")
    parser.add_argument("--max-invites", type=int, default=15,
                        help="Maximum invites to send (default 15)")
    parser.add_argument("--li-at",       required=True,
                        help="LinkedIn li_at session cookie value")
    parser.add_argument("--jsessionid",  default="",
                        help="LinkedIn JSESSIONID cookie (optional)")
    args = parser.parse_args()

    sys.exit(run_connect(
        company    = args.company,
        role       = args.role,
        note_tpl   = args.note,
        max_invites= args.max_invites,
        li_at      = args.li_at,
        jsessionid = args.jsessionid,
    ))
