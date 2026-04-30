"""
LinkedIn Contact Finder (standalone script).

- Reads an Excel sheet company-by-company.
- For each company, opens a LinkedIn people search URL in a logged-in Chrome via CDP.
- Scrapes all people on the first page, scores titles for DevRel relevance, and writes back
  the best match.
- Saves after every row (with retries) so progress is never lost.

How to run:
1) Open Chrome with CDP:
   chrome.exe --remote-debugging-port=9222 --user-data-dir="C:\\chrome_debug"
2) Log into LinkedIn in that Chrome window.
3) Run:
   python contact_finder.py
"""

from __future__ import annotations

import asyncio
import random
import re
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import quote, urlparse, urlunparse

from bs4 import BeautifulSoup
from openpyxl import load_workbook
from openpyxl.worksheet.worksheet import Worksheet
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright

# ----------------------------
# Page/tab helpers
# ----------------------------


async def _new_page(context: Any) -> Any:
    """Always open a fresh tab (matches JobHunter behavior)."""
    return await context.new_page()


async def _goto_with_crash_retry(
    context: Any,
    page: Any,
    url: str,
    *,
    wait_until: str = "domcontentloaded",
    timeout_ms: int = 90_000,
) -> Any:
    """
    Workaround for rare CDP tab failures on some Chrome profiles/extensions.
    If the current tab crashes or navigation aborts (frame detached), open a fresh one and retry once.
    """
    try:
        await page.goto(url, wait_until=wait_until, timeout=timeout_ms)
        try:
            await page.bring_to_front()
        except Exception:
            pass
        try:
            await page.evaluate("() => { try { window.focus(); } catch(e) {} }")
        except Exception:
            pass
        return page
    except Exception as e:
        msg = str(e).lower()
        retryable = (
            ("page crashed" in msg)
            or ("err_aborted" in msg)
            or ("frame was detached" in msg)
            or ("target closed" in msg)
        )
        if not retryable:
            raise
        try:
            await page.close()
        except Exception:
            pass
        fresh = await context.new_page()
        await fresh.goto(url, wait_until=wait_until, timeout=timeout_ms)
        try:
            await fresh.bring_to_front()
        except Exception:
            pass
        try:
            await fresh.evaluate("() => { try { window.focus(); } catch(e) {} }")
        except Exception:
            pass
        return fresh


async def _debug_screenshot(page: Any, label: str) -> None:
    # Intentionally disabled by default; set DEBUG_SCREENSHOTS=True to enable.
    if not DEBUG_SCREENSHOTS:
        return
    try:
        d = Path(DEBUG_SCREENSHOT_DIR)
        d.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", (label or "shot"))[:60]
        ts = time.strftime("%Y%m%d_%H%M%S")
        p = d / f"{ts}_{safe}.png"
        await page.screenshot(path=str(p), full_page=True)
        print(f"Debug screenshot: {p}")
    except Exception as e:
        print(f"Debug screenshot failed: {str(e)[:160]}")

# ----------------------------
# Cookie / consent helpers (ported from JobHunter browser_mgr)
# ----------------------------


async def dismiss_cookie_popup(page: Any, *, budget_sec: float = 3.0) -> None:
    """
    Best-effort click on common cookie-consent controls.
    Non-blocking: returns quickly if nothing matches.
    """
    deadline = time.monotonic() + max(0.5, float(budget_sec))
    selectors = (
        "#onetrust-accept-btn-handler",
        "button[id*='accept']",
        "button[id*='cookie']",
        "button[class*='cookie']",
        "button[id*='consent']",
        "[class*='cookie-banner'] button",
        "[class*='CookieConsent'] button",
        ".cc-btn",
        "[data-testid*='cookie']",
    )
    for sel in selectors:
        if time.monotonic() >= deadline:
            return
        try:
            loc = page.locator(sel).first
            if await loc.count() == 0:
                continue
            ms = max(300, int((deadline - time.monotonic()) * 1000))
            if ms < 400:
                return
            await loc.click(timeout=min(2000, ms))
            await asyncio.sleep(1.2)
            return
        except Exception:
            continue
    # Role-based fallback
    for label in (
        "Accept All",
        "Accept Cookies",
        "Accept",
        "I Agree",
        "OK",
        "Got it",
        "Allow All",
    ):
        if time.monotonic() >= deadline:
            return
        try:
            btn = page.get_by_role("button", name=re.compile(re.escape(label), re.I))
            if await btn.count() == 0:
                continue
            ms = max(300, int((deadline - time.monotonic()) * 1000))
            if ms < 400:
                return
            await btn.first.click(timeout=min(2000, ms))
            await asyncio.sleep(1.2)
            return
        except Exception:
            continue

# ----------------------------
# User config (edit these)
# ----------------------------

EXCEL_PATH = r"C:\Users\bharg\Downloads\target Companies.xlsx"
CDP_URL = "http://127.0.0.1:9222"
SHEET_NAME = "Sheet1"
# Data row index: 1 = first company row under headers (Excel row 2 if headers are on row 1).
START_ROW = 1

# Optional: auto-launch Chrome with CDP if not already running.
AUTO_LAUNCH_CHROME = True
# Optional: override Chrome path; otherwise common locations will be tried.
CHROME_EXE = ""
# Optional: override user-data dir for the launched Chrome profile.
CHROME_USER_DATA_DIR = r"C:\chrome_debug"

# LinkedIn login (optional): prefer env vars so credentials are not stored in code.
# Set these in PowerShell (recommended):
#   $env:LINKEDIN_EMAIL="weeklyweights@gmail.com"
#   $env:LINKEDIN_PASSWORD="..."
LINKEDIN_EMAIL = "weeklyweights@gmail.com"
# Leave blank to prompt securely at runtime (recommended).
LINKEDIN_PASSWORD = ""

# Debug mode (for parsing issues)
DEBUG = True

# Debug screenshots disabled (kept for optional future debugging).
DEBUG_SCREENSHOTS = False
DEBUG_SCREENSHOT_DIR = r"D:\JobAgent\output_contact_finder"

# ----------------------------
# Constants
# ----------------------------

HEADER_ROW = 1
CDP_PROBE_PATH = "/json/version"
_LAUNCH_POLL_SEC = 0.5
_LAUNCH_POLL_TIMEOUT_SEC = 45.0

COL_COMPANY = "Company"
COL_EXISTING_LINKEDIN = "linkedin"

COL_CONTACT_NAME = "Contact Name"
COL_CONTACT_TITLE = "Contact Title"
COL_CONTACT_URL = "LinkedIn URL"
COL_CONTACT_MOBILE = "Contact Mobile"

NOT_FOUND = "NOT FOUND"


# ----------------------------
# Data model
# ----------------------------


@dataclass(frozen=True)
class Person:
    name: str
    title: str
    url: str
    current_snippet: str
    score: int
    seniority: int


# ----------------------------
# CDP probe + helper utilities
# ----------------------------


def _cdp_reachable(base_url: str) -> bool:
    url = f"{(base_url or '').strip().rstrip('/')}{CDP_PROBE_PATH}"
    try:
        with urllib.request.urlopen(url, timeout=2) as r:  # nosec - local CDP only
            status = getattr(r, "status", 200)
            return 200 <= int(status) < 300
    except (urllib.error.URLError, OSError, TimeoutError, ValueError):
        return False


def _find_chrome_executable() -> str | None:
    if CHROME_EXE and Path(CHROME_EXE).is_file():
        return CHROME_EXE
    if sys.platform == "win32":
        paths = [
            Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
            Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
        ]
        for p in paths:
            if p.is_file():
                return str(p)
        return None
    if sys.platform == "darwin":
        p = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        return str(p) if p.is_file() else None
    for name in ("google-chrome", "google-chrome-stable", "chromium-browser", "chromium"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _launch_chrome_for_cdp(chrome_exe: str, *, port: int = 9222) -> subprocess.Popen[Any] | None:
    args = [
        chrome_exe,
        f"--remote-debugging-port={port}",
        f'--user-data-dir={CHROME_USER_DATA_DIR}',
        "--no-first-run",
        "--no-default-browser-check",
    ]
    try:
        if sys.platform == "win32":
            detach = getattr(subprocess, "DETACHED_PROCESS", 0)
            newgrp = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            return subprocess.Popen(
                args,
                close_fds=True,
                creationflags=detach | newgrp,
            )
        return subprocess.Popen(args, start_new_session=True)
    except OSError:
        return None


async def _wait_for_cdp(base_url: str, timeout_sec: float) -> bool:
    deadline = time.monotonic() + max(1.0, float(timeout_sec))
    while time.monotonic() < deadline:
        if _cdp_reachable(base_url):
            return True
        await asyncio.sleep(_LAUNCH_POLL_SEC)
    return False


def is_challenge_url(page_url: str) -> bool:
    u = (page_url or "").lower()
    return "/checkpoint" in u or "/challenge" in u


async def wait_for_captcha(page: Any, timeout_sec: float = 120.0) -> bool:
    print("Please solve captcha")
    deadline = time.monotonic() + max(1.0, float(timeout_sec))
    while time.monotonic() < deadline:
        await asyncio.sleep(2.0)
        if is_challenge_url(page.url):
            continue
        return True
    return False


def _url_suggests_login(url: str) -> bool:
    u = (url or "").lower()
    return any(x in u for x in ("/login", "/uas/login", "authwall", "/checkpoint/"))


def _is_login_wall(html: str, url: str) -> bool:
    if _url_suggests_login(url):
        return True
    b = (html or "").lower()
    return any(
        m in b
        for m in (
            "sign in to linkedin",
            "join linkedin",
            "authwall",
            "login?fromsignIn",
        )
    )


def _linkedin_creds() -> tuple[str, str] | None:
    email = (os.getenv("LINKEDIN_EMAIL") or LINKEDIN_EMAIL or "").strip()
    password = (os.getenv("LINKEDIN_PASSWORD") or LINKEDIN_PASSWORD or "").strip()
    if not email:
        return None
    if not password:
        # Prompt so the password isn't stored on disk.
        try:
            import getpass

            password = getpass.getpass("LinkedIn password (will not echo): ").strip()
        except Exception:
            password = ""
    if not password:
        return None
    return email, password


async def _fill_first_matching(page: Any, selectors: list[str], value: str) -> bool:
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if await loc.count() > 0:
                await loc.fill(value)
                return True
        except Exception:
            continue
    return False


async def _click_first_matching(page: Any, selectors: list[str]) -> bool:
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if await loc.count() > 0:
                await loc.click(timeout=15_000)
                return True
        except Exception:
            continue
    return False


async def _submit_linkedin_login(page: Any, email: str, password: str) -> bool:
    """
    Ported from JobHunter `agents/linkedin.py`:
    - goto /login
    - fill username/password
    - click submit
    - let `_wait_post_login` handle checkpoints.
    """
    await page.goto(
        "https://www.linkedin.com/login",
        wait_until="domcontentloaded",
        timeout=90_000,
    )
    await asyncio.sleep(0.6)

    user_ok = await _fill_first_matching(
        page,
        ["#username", 'input[name="session_key"]', 'input[id="username"]'],
        email,
    )
    pass_ok = await _fill_first_matching(
        page,
        ["#password", 'input[name="session_password"]', 'input[id="password"]'],
        password,
    )
    if not user_ok or not pass_ok:
        print("LinkedIn login: username/password fields not found")
        return False

    clicked = await _click_first_matching(
        page,
        [
            'button[type="submit"]',
            "button.btn__primary--large",
            'button[data-litms-control-urn="login-submit"]',
        ],
    )
    if not clicked:
        print("LinkedIn login: submit button not found")
        return False

    return True


async def _wait_post_login(page: Any, *, timeout_sec: float = 180.0) -> bool:
    """
    Mirror JobHunter behavior: after submit, wait for checkpoint/2FA/CAPTCHA to clear.
    """
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=90_000)
    except PlaywrightTimeoutError:
        pass
    await asyncio.sleep(1.5)
    deadline = time.monotonic() + max(5.0, float(timeout_sec))
    while time.monotonic() < deadline:
        url = (page.url or "").lower()
        if is_challenge_url(url) or _url_suggests_login(url):
            print("LinkedIn: complete verification (2FA/CAPTCHA) in the Chrome window…")
            await asyncio.sleep(2.0)
            continue
        html = await page_html_safe(page)
        if not _is_login_wall(html, page.url):
            return True
        await asyncio.sleep(2.0)
    return False


async def ensure_linkedin_session(context: Any, page: Any) -> Any:
    creds = _linkedin_creds()
    if not creds:
        print("LinkedIn login: no credentials provided (skipping auto-login).")
        return page
    email, password = creds
    print(f"LinkedIn login: checking session for {email}…")
    page = await _goto_with_crash_retry(
        context,
        page,
        "https://www.linkedin.com/feed/",
        wait_until="domcontentloaded",
        timeout_ms=90_000,
    )
    print(f"LinkedIn login: at {page.url}")
    await dismiss_cookie_popup(page)
    await asyncio.sleep(0.8)
    html = await page_html_safe(page)
    if not _is_login_wall(html, page.url):
        print("LinkedIn login: session already active.")
        return page
    print("LinkedIn login: session required; signing in…")
    ok = await _submit_linkedin_login(page, email, password)
    if not ok:
        print("LinkedIn login: could not submit login form — finish login manually in Chrome.")
        return page

    cleared = await _wait_post_login(page, timeout_sec=180.0)
    if not cleared:
        print("LinkedIn sign-in did not complete — finish login/CAPTCHA manually in the Chrome window.")
        return page

    html2 = await page_html_safe(page)
    if _is_login_wall(html2, page.url):
        print("LinkedIn sign-in still shows login wall — finish manually in Chrome.")
        return page

    print("LinkedIn login: signed in.")
    return page


async def page_html_safe(page: Any) -> str:
    """
    Like JobHunter's LinkedIn scraper: LinkedIn often throws if content is read mid-navigation.
    Retry `page.content()` if errors look like a navigation race.
    """
    last: BaseException | None = None
    for attempt in range(8):
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=15_000)
        except PlaywrightTimeoutError:
            pass
        try:
            return await page.content()
        except Exception as e:
            last = e
            em = str(e).lower()
            if "navigating" in em or "changing the content" in em:
                await asyncio.sleep(0.25 + attempt * 0.25)
                continue
            raise
    if last:
        raise last
    raise RuntimeError("Could not read page HTML")


def build_people_search_url(company: str) -> str:
    """
    https://www.linkedin.com/search/results/people/?keywords={COMPANY}%20developer%20relations
    &origin=GLOBAL_SEARCH_HEADER&geoUrn=%5B%22103644278%22%5D
    """
    c = re.sub(r"\s+", " ", (company or "").strip())
    k = quote(f"{c} developer relations")
    return (
        "https://www.linkedin.com/search/results/people/"
        f"?keywords={k}&origin=GLOBAL_SEARCH_HEADER&geoUrn=%5B%22103644278%22%5D"
    )


# ----------------------------
# Excel helpers (openpyxl)
# ----------------------------


def _norm_header(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip()).lower()


def header_map(ws: Worksheet) -> dict[str, int]:
    out: dict[str, int] = {}
    for col in range(1, ws.max_column + 1):
        v = ws.cell(row=HEADER_ROW, column=col).value
        if v is None:
            continue
        key = _norm_header(str(v))
        if key and key not in out:
            out[key] = col
    return out


def ensure_columns(ws: Worksheet, required_headers: Iterable[str]) -> dict[str, int]:
    hm = header_map(ws)
    next_col = ws.max_column + 1
    for h in required_headers:
        k = _norm_header(h)
        if k in hm:
            continue
        ws.cell(row=HEADER_ROW, column=next_col).value = h
        hm[k] = next_col
        next_col += 1
    return hm


def _cell_text(ws: Worksheet, row: int, col: int) -> str:
    v = ws.cell(row=row, column=col).value
    return str(v).strip() if v is not None else ""


async def save_with_retries(wb: Any, path: str, retries: int = 3, delay_sec: float = 1.0) -> None:
    last: BaseException | None = None
    for attempt in range(max(1, int(retries))):
        try:
            wb.save(path)
            return
        except OSError as e:
            last = e
            if attempt < retries - 1:
                await asyncio.sleep(float(delay_sec))
                continue
            raise
    if last:
        raise last


def iter_company_rows(
    ws: Worksheet,
    *,
    company_col: int,
    start_data_index: int,
) -> Iterable[tuple[int, int, str]]:
    """
    Yields (data_index, excel_row, company_name).
    data_index=1 corresponds to excel_row=2 (since headers are in row 1).
    """
    start_data_index = max(1, int(start_data_index))
    start_excel_row = HEADER_ROW + start_data_index
    for excel_row in range(start_excel_row, ws.max_row + 1):
        company = _cell_text(ws, excel_row, company_col)
        if not company:
            continue
        data_index = excel_row - HEADER_ROW
        yield data_index, excel_row, company


# ----------------------------
# People parsing + scoring
# ----------------------------


def _clean_linkedin_profile_url(href: str) -> str:
    h = (href or "").strip()
    if not h:
        return ""
    if h.startswith("/"):
        h = "https://www.linkedin.com" + h
    p = urlparse(h)
    # keep scheme/netloc/path only
    clean = urlunparse((p.scheme, p.netloc, p.path, "", "", ""))
    return clean.rstrip("/")


def _norm_company_match(s: str) -> str:
    # Normalize for loose substring matching (case/spacing/punctuation-insensitive).
    return re.sub(r"[^a-z0-9]+", "", (s or "").strip().lower())


def _current_segment_from_snippet(snippet: str) -> str | None:
    """
    Extract text after 'Current:' from a snippet like:
      'Current: Developer Advocate at Vercel · Past: ...'
    Returns the post-'Current:' segment (trimmed), or None when no Current label.
    """
    if not snippet:
        return None
    m = re.search(r"\bcurrent\s*:\s*(.+)$", snippet, flags=re.I)
    if not m:
        return None
    seg = m.group(1).strip()
    # Stop at obvious separators / next sections.
    for stop in ("·", "|", "Past:", "Previous:", "Former:"):
        i = seg.lower().find(stop.lower())
        if i > 0:
            seg = seg[:i].strip()
    return seg.strip() if seg else None


def parse_people_results(html: str) -> list[dict[str, str]]:
    """
    Return list of {name, title, url, snippet} for every person card on first page.
    """
    soup = BeautifulSoup(html or "", "lxml")
    results: list[dict[str, str]] = []

    ul = soup.select_one("ul.reusable-search__entity-result-list")
    cards = ul.select("li") if ul else []
    if not cards:
        # fallback: sometimes results are nested under generic containers
        cards = soup.select("li.reusable-search__result-container, li.search-result")

    for card in cards:
        a = card.select_one('a[href*="/in/"]')
        if not a:
            continue
        href = a.get("href") or ""
        url = _clean_linkedin_profile_url(href)
        if not url or "/in/" not in url:
            continue

        name = ""
        sp = a.select_one('span[aria-hidden="true"]')
        if sp:
            name = re.sub(r"\s+", " ", sp.get_text(" ", strip=True)).strip()

        title = ""
        t = card.select_one(".entity-result__primary-subtitle")
        if t:
            title = re.sub(r"\s+", " ", t.get_text(" ", strip=True)).strip()

        snippet = ""
        s1 = card.select_one(".entity-result__summary")
        s2 = card.select_one(".entity-result__secondary-subtitle")
        if s1:
            snippet = re.sub(r"\s+", " ", s1.get_text(" ", strip=True)).strip()
        elif s2:
            snippet = re.sub(r"\s+", " ", s2.get_text(" ", strip=True)).strip()

        if not name:
            continue
        results.append({"name": name, "title": title, "url": url, "snippet": snippet})

    return results


async def extract_people_via_dom(page: Any) -> list[dict[str, str]]:
    """
    Extract people from the *rendered DOM* (LinkedIn results are often JS-rendered after load).
    Returns list of dicts: {name, title, url, snippet}.
    """
    # STEP 1 — Wait for results to actually render
    try:
        await page.wait_for_load_state("networkidle", timeout=15_000)
    except PlaywrightTimeoutError:
        pass
    await asyncio.sleep(3)

    # Scroll down slightly to trigger lazy loading
    try:
        await page.evaluate("window.scrollTo(0, 500)")
    except Exception:
        pass
    await asyncio.sleep(2)
    try:
        await page.evaluate("window.scrollTo(0, 0)")
    except Exception:
        pass
    await asyncio.sleep(1)

    # STEP 2 — Extract via JS
    results = await page.evaluate(
        """
() => {
    const people = [];

    // Find all profile links on the page
    const allLinks = document.querySelectorAll('a[href*="/in/"]');
    const seenUrls = new Set();

    for (const link of allLinks) {
        const href = link.getAttribute('href');
        if (!href || href.includes('miniProfile')) continue;

        // Clean URL
        let profileUrl = href.split('?')[0];
        if (profileUrl.startsWith('/')) profileUrl = 'https://www.linkedin.com' + profileUrl;
        if (seenUrls.has(profileUrl)) continue;
        seenUrls.add(profileUrl);

        // Get the name from the link text
        const nameEl = link.querySelector('span[aria-hidden="true"]');
        const name = nameEl ? nameEl.textContent.trim() : (link.textContent || '').trim();

        if (!name || name.length < 2 || name === 'LinkedIn') continue;

        // Walk up to find the card container (up to 10 levels)
        let card = link;
        for (let i = 0; i < 10; i++) {
            card = card.parentElement;
            if (!card) break;
            if (card.tagName === 'LI' || card.getAttribute('data-view-name')) break;
        }

        if (!card) continue;

        // Get ALL text from the card
        const cardText = card.innerText || '';
        const lines = cardText.split('\\n').map(l => l.trim()).filter(l => l.length > 0);

        // Title is usually the line right after the name
        let title = '';
        let currentInfo = '';

        for (let i = 0; i < lines.length; i++) {
            const line = lines[i];

            // Skip connection degree indicators
            if (line.match(/^(1st|2nd|3rd)\\+?$/)) continue;

            // Find title — first meaningful line after name that isn't location
            if (!title && i > 0 && line !== name && !line.includes('followers') &&
                !line.includes('Follow') && !line.includes('Connect') &&
                !line.match(/^(.*\\,\\s*(United States|Area|Metropolitan))$/)) {
                title = line;
            }

            // Find "Current:" line
            if (line.startsWith('Current:') || line.startsWith('Current ')) {
                currentInfo = line;
            }
        }

        people.push({
            name: name,
            title: title,
            currentInfo: currentInfo,
            profileUrl: profileUrl,
            cardText: cardText.substring(0, 300)
        });
    }

    return people;
}
"""
    )
    out: list[dict[str, str]] = []
    if isinstance(results, list):
        for it in results:
            if not isinstance(it, dict):
                continue
            name = str(it.get("name") or "").strip()
            title = str(it.get("title") or "").strip()
            cur = str(it.get("currentInfo") or "").strip()
            url = str(it.get("profileUrl") or "").strip()
            if not name or not url:
                continue
            out.append({"name": name, "title": title, "url": url, "snippet": cur})

    # STEP 3 — Print debug info
    print(f"  Found {len(out)} people on page")
    for p in out[:10]:
        print(f"    \u2192 {p.get('name','')} | {p.get('title','')} | Current: {p.get('snippet','')}")

    return out


def score_title(title: str) -> int:
    t = (title or "").strip().lower()
    if not t:
        return 0

    score = 0

    # Positive scores
    if "developer relations" in t or "devrel" in t or "dev rel" in t:
        score += 10
    if "developer advocate" in t:
        score += 9
    if "community manager" in t or "head of community" in t or "community lead" in t:
        score += 8
    if "partnership" in t or "api partnership" in t or "ecosystem" in t:
        score += 7
    if "head of growth" in t or "developer experience" in t or "developer evangelist" in t:
        score += 6
    # Founder bonus: spec says only for small-company feel. We don't have employee count, so
    # apply this only when the title also suggests dev/community/growth/partnership work.
    if "founder" in t or "co-founder" in t or "cofounder" in t:
        if (
            "developer" in t
            or "community" in t
            or "growth" in t
            or "partnership" in t
            or "ecosystem" in t
        ):
            score += 5
    if "community" in t:
        score += 3

    # Negative scores (rejectors) — updated per spec
    if "gtm" in t or "go to market" in t:
        score -= 10
    if "sales" in t or "account" in t or "revenue" in t:
        score -= 10
    if "recruiting" in t or "talent" in t or re.search(r"\bhr\b", t) or "people ops" in t:
        score -= 10
    if "engineering" in t or "engineer" in t or "software" in t:
        score -= 10
    if "finance" in t or "legal" in t or "operations" in t:
        score -= 10
    if "designer" in t or "design" in t:
        score -= 10

    if "marketing" in t:
        # allow marketing only if it also contains community or developer
        if "community" not in t and "developer" not in t:
            score -= 5

    return score


def seniority_rank(title: str) -> int:
    """
    Tie-break when scores are equal.
    Prefer more senior: Head > Director > Manager > Lead > Advocate.
    """
    t = (title or "").strip().lower()
    if not t:
        return 0
    if "head of" in t or t.startswith("head "):
        return 50
    if "vp" in t or "vice president" in t:
        return 48
    if "director" in t:
        return 40
    if "manager" in t:
        return 30
    if "lead" in t:
        return 20
    if "advocate" in t:
        return 10
    return 1


def pick_best_contact(company: str, rows: list[dict[str, str]]) -> Person | None:
    """
    Apply Current-company filter first, then title scoring.
    Prints PASS/REJECT with reasons for each evaluated person.
    """
    want = _norm_company_match(company)
    people: list[Person] = []
    for it in rows:
        name = str(it.get("name") or "").strip()
        title = str(it.get("title") or "").strip()
        url = str(it.get("url") or "").strip()
        snippet = str(it.get("snippet") or "").strip()

        cur_seg = _current_segment_from_snippet(snippet)
        if not cur_seg:
            print(f"  \u2192 REJECT {name} | {title} | no Current: snippet")
            continue
        # STEP 4 — Current company check: allow match in currentInfo OR title.
        if want and (want not in _norm_company_match(cur_seg)) and (want not in _norm_company_match(title)):
            print(
                f"  \u2192 REJECT {name} | {title} | current company mismatch ({cur_seg})"
            )
            continue

        sc = score_title(title)
        if sc <= 0:
            print(f"  \u2192 REJECT {name} | {title} | score<=0 ({sc})")
            continue

        person = Person(
            name=name,
            title=title,
            url=url,
            current_snippet=cur_seg,
            score=sc,
            seniority=seniority_rank(title),
        )
        people.append(person)
        print(f"  \u2192 PASS {name} | {title} | score={sc}")

    if not people:
        return None
    people.sort(key=lambda p: (-p.score, -p.seniority, p.name.lower()))
    return people[0]


# ----------------------------
# Main loop
# ----------------------------


async def _wait_for_results_ready(page: Any) -> bool:
    """
    Wait for either of the two target containers.
    """
    sel1 = ".search-results-container"
    sel2 = "ul.reusable-search__entity-result-list"
    try:
        await page.wait_for_selector(sel1, timeout=25_000)
        return True
    except PlaywrightTimeoutError:
        pass
    try:
        await page.wait_for_selector(sel2, timeout=25_000)
        return True
    except PlaywrightTimeoutError:
        return False


async def main() -> int:
    global DEBUG
    if not EXCEL_PATH or "path/to/your/file" in EXCEL_PATH.replace("\\", "/").lower():
        print("Set EXCEL_PATH at top of contact_finder.py before running.")
        return 2

    print("Contact Finder: starting…")
    print(f"Excel: {EXCEL_PATH}")
    print(f"Sheet: {SHEET_NAME}")

    # Excel
    wb = load_workbook(EXCEL_PATH)
    if SHEET_NAME not in wb.sheetnames:
        print(f'Sheet "{SHEET_NAME}" not found. Available: {wb.sheetnames}')
        return 2
    ws: Worksheet = wb[SHEET_NAME]

    hm = ensure_columns(
        ws,
        [
            COL_CONTACT_NAME,
            COL_CONTACT_TITLE,
            COL_CONTACT_URL,
            COL_CONTACT_MOBILE,
        ],
    )

    company_col = hm.get(_norm_header(COL_COMPANY))
    if not company_col:
        print(f'Column "{COL_COMPANY}" not found in header row {HEADER_ROW}.')
        return 2
    existing_li_col = hm.get(_norm_header(COL_EXISTING_LINKEDIN))
    if not existing_li_col:
        print(f'Column "{COL_EXISTING_LINKEDIN}" not found in header row {HEADER_ROW}.')
        return 2

    out_name_col = hm[_norm_header(COL_CONTACT_NAME)]
    out_title_col = hm[_norm_header(COL_CONTACT_TITLE)]
    out_url_col = hm[_norm_header(COL_CONTACT_URL)]
    out_mobile_col = hm[_norm_header(COL_CONTACT_MOBILE)]

    # Save once if we had to add headers.
    await save_with_retries(wb, EXCEL_PATH, retries=3, delay_sec=1.0)

    # CDP (auto-launch optional)
    if not _cdp_reachable(CDP_URL):
        if AUTO_LAUNCH_CHROME:
            print("Chrome CDP: not reachable; launching Chrome with --remote-debugging-port=9222…")
            chrome_exe = _find_chrome_executable()
            if not chrome_exe:
                print("Please open Chrome with --remote-debugging-port=9222")
                return 2
            proc = _launch_chrome_for_cdp(chrome_exe, port=9222)
            if not proc:
                print("Please open Chrome with --remote-debugging-port=9222")
                return 2
            ok = await _wait_for_cdp(CDP_URL, _LAUNCH_POLL_TIMEOUT_SEC)
            if not ok:
                print("Please open Chrome with --remote-debugging-port=9222")
                return 2
        else:
            print("Please open Chrome with --remote-debugging-port=9222")
            return 2
    else:
        print(f"Chrome CDP: reachable at {CDP_URL}")

    pw = await async_playwright().start()
    browser = None
    context = None
    page = None
    try:
        print("Playwright: connecting over CDP…")
        browser = await pw.chromium.connect_over_cdp(CDP_URL)
        contexts = browser.contexts
        context = contexts[0] if contexts else await browser.new_context()
        page = await _new_page(context)
        page = await ensure_linkedin_session(context, page)
        # Hard gate: don't burn rows if we aren't actually logged in.
        try:
            html_gate = await page_html_safe(page)
        except Exception:
            html_gate = ""
        if _is_login_wall(html_gate, page.url) or _url_suggests_login(page.url):
            print(
                "Login required. Complete LinkedIn sign-in/verification in the Chrome window, then re-run."
            )
            return 2

        # Precompute total rows for nicer progress output.
        companies = list(
            iter_company_rows(ws, company_col=company_col, start_data_index=START_ROW)
        )
        total = len(companies)
        print(f"Rows: {total} company row(s) found (START_ROW={START_ROW}).")
        if total == 0:
            print(
                'Nothing to do. Check that the sheet has a "Company" column and non-empty values.'
            )
            return 0

        for idx, (data_index, excel_row, company) in enumerate(companies, start=1):
            existing_li = _cell_text(ws, excel_row, existing_li_col)
            if existing_li:
                # Resume-safe skip: don't touch row.
                print(f"[{idx}/{total}] {company} \u2192 SKIP (linkedin already filled)")
                continue

            try:
                url = build_people_search_url(company)
                print(f"[{idx}/{total}] {company} \u2192 searching…")
                page = await _goto_with_crash_retry(
                    context,
                    page,
                    url,
                    wait_until="domcontentloaded",
                    timeout_ms=90_000,
                )
                print(f"[{idx}/{total}] {company} \u2192 at {page.url}")
                await dismiss_cookie_popup(page)

                # If LinkedIn redirected to login, try to re-establish session once, then retry this company.
                if _url_suggests_login(page.url):
                    print(f"[{idx}/{total}] {company} \u2192 redirected to login; re-authenticating…")
                    page = await ensure_linkedin_session(context, page)
                    if _url_suggests_login(page.url):
                        ws.cell(row=excel_row, column=out_name_col).value = NOT_FOUND
                        ws.cell(row=excel_row, column=out_title_col).value = ""
                        ws.cell(row=excel_row, column=out_url_col).value = ""
                        ws.cell(row=excel_row, column=out_mobile_col).value = ""
                        await save_with_retries(wb, EXCEL_PATH, retries=3, delay_sec=1.0)
                        print(f"[{idx}/{total}] {company} \u2192 {NOT_FOUND} (login required)")
                        continue
                    page = await _goto_with_crash_retry(
                        context,
                        page,
                        url,
                        wait_until="domcontentloaded",
                        timeout_ms=90_000,
                    )
                    print(f"[{idx}/{total}] {company} \u2192 at {page.url}")
                    await dismiss_cookie_popup(page)

                if is_challenge_url(page.url):
                    ok = await wait_for_captcha(page, timeout_sec=120.0)
                    if not ok:
                        ws.cell(row=excel_row, column=out_name_col).value = NOT_FOUND
                        ws.cell(row=excel_row, column=out_title_col).value = ""
                        ws.cell(row=excel_row, column=out_url_col).value = ""
                        ws.cell(row=excel_row, column=out_mobile_col).value = ""
                        await save_with_retries(wb, EXCEL_PATH, retries=3, delay_sec=1.0)
                        print(f"[{idx}/{total}] {company} \u2192 {NOT_FOUND}")
                        continue

                ready = await _wait_for_results_ready(page)
                if not ready:
                    ws.cell(row=excel_row, column=out_name_col).value = NOT_FOUND
                    ws.cell(row=excel_row, column=out_title_col).value = ""
                    ws.cell(row=excel_row, column=out_url_col).value = ""
                    ws.cell(row=excel_row, column=out_mobile_col).value = ""
                    await save_with_retries(wb, EXCEL_PATH, retries=3, delay_sec=1.0)
                    print(f"[{idx}/{total}] {company} \u2192 {NOT_FOUND}")
                    continue

                # Rare case: LinkedIn redirects to a challenge after the initial DOM appears.
                if is_challenge_url(page.url):
                    ok = await wait_for_captcha(page, timeout_sec=120.0)
                    if not ok:
                        ws.cell(row=excel_row, column=out_name_col).value = NOT_FOUND
                        ws.cell(row=excel_row, column=out_title_col).value = ""
                        ws.cell(row=excel_row, column=out_url_col).value = ""
                        ws.cell(row=excel_row, column=out_mobile_col).value = ""
                        await save_with_retries(wb, EXCEL_PATH, retries=3, delay_sec=1.0)
                        print(f"[{idx}/{total}] {company} \u2192 {NOT_FOUND}")
                        continue

                await asyncio.sleep(random.uniform(1.5, 3.0))
                # DOM extraction (rendered results)
                rows = await extract_people_via_dom(page)
                best = pick_best_contact(company, rows)

                if best is None:
                    ws.cell(row=excel_row, column=out_name_col).value = NOT_FOUND
                    ws.cell(row=excel_row, column=out_title_col).value = ""
                    ws.cell(row=excel_row, column=out_url_col).value = ""
                    ws.cell(row=excel_row, column=out_mobile_col).value = ""
                    await save_with_retries(wb, EXCEL_PATH, retries=3, delay_sec=1.0)
                    print(f"[{idx}/{total}] {company} \u2192 {NOT_FOUND}")
                else:
                    ws.cell(row=excel_row, column=out_name_col).value = best.name
                    ws.cell(row=excel_row, column=out_title_col).value = best.title
                    ws.cell(row=excel_row, column=out_url_col).value = best.url
                    ws.cell(row=excel_row, column=out_mobile_col).value = ""
                    await save_with_retries(wb, EXCEL_PATH, retries=3, delay_sec=1.0)
                    # Print without scheme per example (linkedin.com/in/...)
                    shown = best.url.replace("https://", "").replace("http://", "")
                    print(f"[{idx}/{total}] {company} \u2192 {best.name} | {best.title} | {shown}")

            except PlaywrightTimeoutError:
                ws.cell(row=excel_row, column=out_name_col).value = NOT_FOUND
                ws.cell(row=excel_row, column=out_title_col).value = ""
                ws.cell(row=excel_row, column=out_url_col).value = ""
                ws.cell(row=excel_row, column=out_mobile_col).value = ""
                await save_with_retries(wb, EXCEL_PATH, retries=3, delay_sec=1.0)
                print(f"[{idx}/{total}] {company} \u2192 {NOT_FOUND}")
            except Exception as e:
                ws.cell(row=excel_row, column=out_name_col).value = NOT_FOUND
                ws.cell(row=excel_row, column=out_title_col).value = ""
                ws.cell(row=excel_row, column=out_url_col).value = ""
                ws.cell(row=excel_row, column=out_mobile_col).value = ""
                await save_with_retries(wb, EXCEL_PATH, retries=3, delay_sec=1.0)
                msg = str(e).replace("\n", " ")
                print(f"[{idx}/{total}] {company} \u2192 {NOT_FOUND} (error: {msg[:200]})")

            if idx < total:
                wait_s = random.uniform(4.0, 9.0)
                print(f"\u23f3 Waiting {wait_s:.1f}s...")
                await asyncio.sleep(wait_s)

        return 0
    finally:
        # Close only what we opened; do not try to manage the user's Chrome.
        try:
            if page is not None:
                await page.close()
        except Exception:
            pass
        try:
            if browser is not None:
                await browser.close()
        except Exception:
            pass
        try:
            await pw.stop()
        except Exception:
            pass


if __name__ == "__main__":
    if sys.platform == "win32":
        # Mirrors run.py's Windows Playwright guidance.
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    raise SystemExit(asyncio.run(main()))

