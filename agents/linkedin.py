"""LinkedIn Jobs — Tier 1 Playwright + BeautifulSoup (no LLM)."""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from collections.abc import Callable
from typing import Any

from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from agents.browser_mgr import playwright_browser_session
from agents.base import EmitFn
from db_jobs import linkedin_url_for_title_company, url_exists
from db_paths import DEFAULT_CONFIG, normalize_linkedin_employment_types
from parsers.job_description import clip_plain_description
from parsers.linkedin_parser import discover_selectors, parse_linkedin_jobs

logger = logging.getLogger(__name__)


def _linkedin_cfg(app_cfg: dict[str, Any] | None) -> dict[str, Any]:
    """Defaults + saved config so filters (Easy Apply, reposts, TPR) work when ``app_cfg`` is None."""
    return {**DEFAULT_CONFIG, **(app_cfg or {})}


def _linkedin_playwright_disconnect(exc: BaseException) -> bool:
    """True when the browser/CDP session died (shutdown, Chrome closed, etc.)."""
    if type(exc).__name__ == "TargetClosedError":
        return True
    msg = str(exc).lower()
    if "target page" in msg and "closed" in msg:
        return True
    if "connection closed" in msg:
        return True
    if "browser has been closed" in msg:
        return True
    return False


LINKEDIN_TARGET_JOBS = 2000
LINKEDIN_MAX_PAGES = 50
# LinkedIn ``search-results`` offset step between pages (typical page size).
LINKEDIN_SEARCH_RESULTS_PAGE_STRIDE = 25
CONSECUTIVE_STALE_PAGES = 3
# Legacy ``/jobs/search/`` lazy list: many scrolls + stall stop. Ignored for
# ``/jobs/search-results/`` (single parse, no scroll — see ``scroll_and_parse_page``).
_SCROLL_CYCLES_PER_PAGE = 24
_SCROLL_STALL_BEFORE_STOP = 4
_SCROLL_CYCLES_GUEST = 24
_POST_PAGE_NAV_SLEEP_SEC = 1.2

# ``/jobs/search-results/`` (2025+): cards are ``div[data-display-contents]`` with a Dismiss
# control; no per-card ``/jobs/view/`` links. ``:has(button...)`` narrows to real job rows
# (many unrelated nodes also use data-display-contents).
JOB_CARD_SELECTOR = (
    'div[data-display-contents="true"]:has(button[aria-label^="Dismiss"])'
)

# Pick the **narrowest** tall scrollable column with several job rows (Dismiss buttons).
# Wider/taller panes can be the detail column — narrowest ~left list on ``/jobs/search-results/``.
_LINKEDIN_JOBS_SCROLL_PICK_JS = """() => {
  const candidates = Array.from(document.querySelectorAll('div')).filter(d => {
    const s = getComputedStyle(d);
    return (s.overflowY === 'auto' || s.overflowY === 'scroll') && d.scrollHeight > 2000;
  });
  let best = null;
  for (const el of candidates) {
    const n = el.querySelectorAll('button[aria-label^="Dismiss"]').length;
    if (n < 3) continue;
    const r = el.getBoundingClientRect();
    if (!best) {
      best = el;
      continue;
    }
    const br = best.getBoundingClientRect();
    if (r.width < br.width) best = el;
  }
  return best || candidates[0] || null;
}"""

# Scoped row click point: same scroller pick + ``JOB_CARD_SELECTOR`` filter + trusted mouse click.
_LINKEDIN_JOB_CARD_CLICK_POINT_JS = (
    "([sel, idx]) => {\n"
    "  const pick = "
    + _LINKEDIN_JOBS_SCROLL_PICK_JS
    + ";\n"
    "  const scroller = pick();\n"
    "  const allCards = document.querySelectorAll(sel);\n"
    "  const cards = scroller\n"
    "    ? Array.from(allCards).filter((c) => scroller.contains(c))\n"
    "    : Array.from(allCards);\n"
    "  if (idx < 0 || idx >= cards.length) return null;\n"
    "  const card = cards[idx];\n"
    "  const inner = card.querySelector(':scope > div');\n"
    "  const el = inner || card.querySelector('p') || card;\n"
    "  try { el.scrollIntoView({ block: 'nearest', behavior: 'instant' }); } catch (e) {}\n"
    "  const r = el.getBoundingClientRect();\n"
    "  if (!(r.width > 0 && r.height > 0)) return null;\n"
    "  return {\n"
    "    x: r.x + r.width / 2,\n"
    "    y: r.y + r.height / 2,\n"
    "    n: cards.length,\n"
    "    totalOnPage: allCards.length,\n"
    "  };\n"
    "}\n"
)

# Legacy ``/jobs/search/`` virtualization: scroll last list row inside the picked scroller.
_LINKEDIN_SCROLL_LAST_JOB_IN_PICKED_SCROLLER_JS = (
    "(sel) => {\n"
    "  const pick = "
    + _LINKEDIN_JOBS_SCROLL_PICK_JS
    + ";\n"
    "  const scroller = pick();\n"
    "  if (!scroller) return false;\n"
    "  const cards = Array.from(document.querySelectorAll(sel)).filter((c) => "
    "scroller.contains(c));\n"
    "  if (cards.length === 0) return false;\n"
    "  try {\n"
    "    cards[cards.length - 1].scrollIntoView({ block: 'end', behavior: 'instant' });\n"
    "  } catch (e) {}\n"
    "  return true;\n"
    "}\n"
)

_SCROLL_JS = f"""
() => {{
  const pick = {_LINKEDIN_JOBS_SCROLL_PICK_JS};
  const el = pick();
  if (el && el.scrollHeight > el.clientHeight + 40) {{
    el.scrollTo(0, el.scrollHeight);
    return 'dynamic';
  }}
  window.scrollTo(0, document.body.scrollHeight);
  return 'window';
}}
"""

# Incremental scroll — virtualized lists often need many small steps, not one jump to bottom.
_SCROLL_JS_STEP = f"""
() => {{
  const step = 520;
  const pick = {_LINKEDIN_JOBS_SCROLL_PICK_JS};
  const el = pick();
  if (el && el.scrollHeight > el.clientHeight + 30) {{
    el.scrollBy({{ top: step, behavior: 'instant' }});
    return 'dynamic-step';
  }}
  window.scrollBy({{ top: step, behavior: 'instant' }});
  return 'window-step';
}}
"""


async def _page_html_safe(page: Any, *, wait_network_idle: bool = False) -> str:
    """Wait for DOM settle, then ``page.content()``; retry if LinkedIn is still navigating."""
    last: BaseException | None = None
    for attempt in range(8):
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=15_000)
        except PlaywrightTimeoutError:
            pass
        if wait_network_idle:
            try:
                await page.wait_for_load_state("networkidle", timeout=35_000)
            except PlaywrightTimeoutError:
                logger.debug("LinkedIn: networkidle timeout before page.content()")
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
    raise RuntimeError("LinkedIn: could not read page HTML")


async def _linkedin_job_cards_locator(page: Any) -> Any:
    """Legacy layouts: display-contents rows for title/Dismiss matching (not used on search-results)."""
    return page.locator(JOB_CARD_SELECTOR)


async def _linkedin_wait_for_job_cards(page: Any, *, timeout: float) -> None:
    await page.wait_for_selector(JOB_CARD_SELECTOR, timeout=timeout)


async def _linkedin_log_job_card_locator(page: Any, context: str) -> None:
    try:
        n = await page.locator(JOB_CARD_SELECTOR).count()
        jid = _linkedin_job_id_from_browser_location(page.url or "")
        head = JOB_CARD_SELECTOR[:220] + ("…" if len(JOB_CARD_SELECTOR) > 220 else "")
        logger.info(
            "LinkedIn [%s] selector_matches=%s currentJobId=%s; (truncated) %s",
            context,
            n,
            jid or "—",
            head,
        )
    except Exception as e:
        logger.debug("LinkedIn job-card locator count failed [%s]: %s", context, e)


async def _linkedin_click_job_card_in_scroller_by_index(
    page: Any,
    idx: int,
    *,
    log_prefix: str = "LinkedIn list click",
    post_click_ms: int = 800,
) -> bool:
    """Open a list row by index inside the narrow left scroller; ``page.mouse.click`` (trusted)."""
    if idx < 0:
        return False
    try:
        box = await page.evaluate(
            _LINKEDIN_JOB_CARD_CLICK_POINT_JS,
            [JOB_CARD_SELECTOR, idx],
        )
    except Exception:
        logger.debug("LinkedIn job card click-point evaluate failed", exc_info=True)
        return False
    if not isinstance(box, dict):
        return False
    x, y = box.get("x"), box.get("y")
    if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
        return False
    logger.info(
        "%s: index=%s scoped=%s totalOnPage=%s at (%s,%s)",
        log_prefix,
        idx,
        box.get("n"),
        box.get("totalOnPage"),
        int(x),
        int(y),
    )
    await page.mouse.click(float(x), float(y))
    await page.wait_for_timeout(post_click_ms)
    return True


_PARSE_DEBUG_HTML_PREFIX = 2000

# Role text suggests internship — align LinkedIn filters even if employment type stayed default (F).
_INTERNSHIP_ROLE_HINT = re.compile(r"\bintern(ship|s)?\b", re.IGNORECASE)

_LOGIN_MARKERS = (
    "sign in to linkedin",
    "join linkedin",
    "authwall",
    "login?fromSignIn",
)
_NO_RESULTS_MARKERS = (
    "no results found",
    "couldn’t find",
    "couldn't find",
    "no jobs found",
    "try expanding your search",
)


def _effective_linkedin_jt_codes(
    role: str, employment_types: list[str] | None
) -> list[str]:
    """
    Dashboard job-type codes plus internship inference from the role string.
    If the role clearly references an internship but settings are still default
    full-time only, search internships (I). If non-default types are set but I is
    missing, prepend I so we omit f_E / experience keywords per LinkedIn rules.
    """
    codes = list(normalize_linkedin_employment_types(employment_types))
    if not _INTERNSHIP_ROLE_HINT.search(role or ""):
        return codes
    if codes == ["F"]:
        return ["I"]
    if "I" not in codes:
        return ["I"] + codes
    return codes


def _experience_prefix(experience: str) -> str:
    e = (experience or "any").strip().lower()
    if e == "entry":
        return "entry-level "
    if e == "mid":
        return "mid-level "
    if e == "senior":
        return "senior "
    if e == "lead":
        return "lead "
    return ""


def combined_linkedin_search_query(
    role: str,
    location: str,
    experience: str,
    employment_types: list[str] | None = None,
    app_cfg: dict[str, Any] | None = None,
) -> str:
    role = (role or "").strip()
    location = (location or "").strip()
    jt = _effective_linkedin_jt_codes(role, employment_types)
    use_prefix = "I" not in jt
    prefix = _experience_prefix(experience) if use_prefix else ""
    window = (
        "past week"
        if bool(_linkedin_cfg(app_cfg).get("linkedin_posted_past_week"))
        else "past 24 hours"
    )
    return f"{prefix}{role} posted in the {window} in {location}".strip()


def _experience_f_e_param(experience: str) -> str | None:
    """LinkedIn f_E: 2=Entry, 4=Mid-Senior, 5=Director; omit for 'any'."""
    e = (experience or "any").strip().lower()
    if e == "any":
        return None
    if e == "entry":
        return "2"
    if e in ("mid", "senior"):
        return "4"
    if e == "lead":
        return "5"
    return None


# LinkedIn ``geoId`` is a stable place filter; free-text ``location=`` is resolved loosely and
# tends to personalize results more than ``geoId``.
_LINKEDIN_GEO_IDS: dict[str, str] = {
    "united states": "103644278",
    "new york": "105080838",
    "san francisco": "102277331",
    "los angeles": "102448103",
    "chicago": "103112676",
    "seattle": "104116203",
    "austin": "104472866",
    "boston": "100743953",
    "remote": "92000000",
}


def _search_url(
    role: str,
    location: str,
    experience: str,
    employment_types: list[str] | None = None,
    app_cfg: dict[str, Any] | None = None,
) -> str:
    from urllib.parse import quote_plus

    jt_codes = _effective_linkedin_jt_codes(role, employment_types)
    exp = (experience or "any").strip().lower()
    use_level_in_keywords = "I" not in jt_codes
    kw = (
        f"{_experience_prefix(exp) if use_level_in_keywords else ''}{(role or '').strip()}"
    ).strip()
    k = quote_plus(kw)
    loc_key = re.sub(r"\s+", " ", (location or "").strip().lower())
    geo_id = _LINKEDIN_GEO_IDS.get(loc_key)
    loc_part = (
        f"geoId={geo_id}" if geo_id else f"location={quote_plus((location or '').strip())}"
    )
    # f_TPR: r86400 = last 24 hours, r604800 = last week (LinkedIn filter)
    tpr = "r604800" if bool(_linkedin_cfg(app_cfg).get("linkedin_posted_past_week")) else "r86400"
    parts = [
        f"keywords={k}",
        loc_part,
        f"f_TPR={tpr}",
        f"f_JT={quote_plus(','.join(jt_codes))}",
    ]
    if "I" not in jt_codes:
        fe = _experience_f_e_param(exp)
        if fe:
            parts.append(f"f_E={fe}")
    parts.append("origin=JOB_SEARCH_PAGE_JOB_FILTER")
    parts.extend(["start=0", "refresh=true"])
    return "https://www.linkedin.com/jobs/search-results/?" + "&".join(parts)


def _linkedin_jobs_search_url_page_one(url: str) -> str:
    """Normalize LinkedIn job search URLs so reused tabs do not keep stale ``start`` / deep links."""
    try:
        from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

        p = urlparse(url)
        if "linkedin.com" not in (p.netloc or "").lower():
            return url
        path_lower = (p.path or "").lower()
        if "/jobs/search" not in path_lower:
            return url
        q = parse_qs(p.query, keep_blank_values=True)
        for key in ("start", "currentJobId", "currentPage"):
            q.pop(key, None)
        q["start"] = ["0"]
        new_query = urlencode(q, doseq=True)
        return urlunparse((p.scheme, p.netloc, p.path, p.params, new_query, p.fragment))
    except Exception:
        return url


def _linkedin_search_results_url_with_start(base_url: str, start: int) -> str:
    """Build ``/jobs/search-results/`` URL with ``start`` offset (no Next-button navigation)."""
    try:
        from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

        p = urlparse(base_url)
        if "linkedin.com" not in (p.netloc or "").lower():
            return base_url
        path_lower = (p.path or "").lower()
        if "search-results" not in path_lower:
            return base_url
        q = parse_qs(p.query, keep_blank_values=True)
        for key in ("currentJobId", "currentPage"):
            q.pop(key, None)
        q["start"] = [str(max(0, int(start)))]
        new_query = urlencode(q, doseq=True)
        return urlunparse((p.scheme, p.netloc, p.path, p.params, new_query, p.fragment))
    except Exception:
        return base_url


def _linkedin_list_merge_key(job: dict[str, Any]) -> str:
    """Dedupe scroll batches: canonical job URL when present, else title+company+location."""
    u = str(job.get("url") or "").strip()
    if u:
        return u
    t = str(job.get("title") or "").strip()
    c = str(job.get("company") or "").strip()
    loc = str(job.get("location") or "").strip()
    return f"\x00list::{t}\x1f{c}\x1f{loc}"


def _linkedin_job_id_from_browser_location(url: str) -> str:
    """``currentJobId`` in query or ``/jobs/view/ID`` after opening a list card."""
    u = url or ""
    m = re.search(r"currentJobId=(\d+)", u, re.I)
    if m:
        return m.group(1)
    m = re.search(r"/jobs/view/(\d+)", u, re.I)
    return m.group(1) if m else ""


def _linkedin_canonical_view_url(job_id: str) -> str:
    jid = (job_id or "").strip()
    if not jid.isdigit():
        return ""
    return f"https://www.linkedin.com/jobs/view/{jid}/"


def _norm_title_click(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def _linkedin_dom_title_matches_list_title(dom_title: str, list_title: str) -> bool:
    a = _norm_title_click(dom_title)
    b = _norm_title_click(list_title)
    if not a or not b:
        return False
    if a == b:
        return True
    if len(b) >= 12 and (b in a or a in b):
        return True
    if len(a) >= 12 and (a in b or b in a):
        return True
    return a[:48] == b[:48]


async def _linkedin_resolve_job_url_after_open(page: Any) -> tuple[str, str]:
    """Poll location bar (or detail panel apply link) for job id after opening a list row."""
    for _ in range(30):
        jid = _linkedin_job_id_from_browser_location(page.url)
        if jid:
            return _linkedin_canonical_view_url(jid), jid
        try:
            href = await page.evaluate(
                """() => {
              const root = document.querySelector(
                '.jobs-details, .jobs-search__job-details, ' +
                '[class*="jobs-details"], section[class*="job-details"]'
              ) || document.body;
              const a = root.querySelector('a[href*="/jobs/view/"]');
              return a ? (a.getAttribute('href') || '') : '';
            }"""
            )
            if isinstance(href, str) and "/jobs/view/" in href:
                m = re.search(r"/jobs/view/(\d+)", href, re.I)
                if m:
                    jid = m.group(1)
                    return _linkedin_canonical_view_url(jid), jid
        except Exception:
            pass
        await page.wait_for_timeout(120)
    return "", ""


def _filter_linkedin_apply_preference(
    jobs: list[dict[str, Any]], app_cfg: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """
    If linkedin_include_easy_apply is false, drop jobs whose apply_type is easy_apply.
    Used twice: (1) before clicking — from list-card badge/footer only (parser);
    (2) after the right panel — from the Apply button.
    """
    if bool(_linkedin_cfg(app_cfg).get("linkedin_include_easy_apply")):
        return jobs
    return [
        j
        for j in jobs
        if str(j.get("apply_type") or "").strip().lower() != "easy_apply"
    ]


def _linkedin_merge_list_and_panel_apply_type(
    list_job: dict[str, Any], panel_apply: str
) -> str:
    """
    If either the list card or the detail panel indicates Easy Apply, use ``easy_apply``.
    Avoids dropping the list signal when the panel mis-detects (common on search-results).
    """
    p = str(panel_apply or "").strip().lower()
    l = str(list_job.get("apply_type") or "").strip().lower()
    if l == "easy_apply" or p == "easy_apply":
        return "easy_apply"
    if p == "external":
        return "external"
    if p == "unknown" and l == "external":
        return "external"
    if p != "unknown":
        return p
    return l if l else "unknown"


def _linkedin_title_company_key(title: str, company: str) -> tuple[str, str] | None:
    t = (title or "").strip().lower()
    c = (company or "").strip().lower()
    if not t or not c:
        return None
    return (t, c)


def _merge_posting_locations(existing: str, extra: str) -> str:
    """Pipe-separate unique posting locations (case-insensitive)."""
    parts = [p.strip() for p in (existing or "").split("|") if p.strip()]
    seen = {p.lower() for p in parts}
    x = (extra or "").strip()
    if x and x.lower() not in seen:
        parts.append(x)
    return " | ".join(parts)


async def _linkedin_try_title_company_dedup(
    out: dict[str, Any],
    registry: dict[tuple[str, str], dict[str, Any]],
    status_callback: Any,
) -> bool:
    """
    If title+company already in this LinkedIn run, merge location into first row and return True.
    Otherwise register out and return False (caller appends).
    """
    key = _linkedin_title_company_key(
        str(out.get("title") or ""),
        str(out.get("company") or ""),
    )
    if key is None:
        return False
    if key not in registry:
        registry[key] = out
        return False
    first = registry[key]
    new_loc = str(out.get("location") or "").strip()
    old_loc = str(first.get("location") or "").strip()
    merged = _merge_posting_locations(old_loc, new_loc)
    title_d = str(out.get("title") or "").strip()
    company_d = str(out.get("company") or "").strip()
    if merged != old_loc:
        first["location"] = merged
        have = old_loc or "first listing"
        add = new_loc or "—"
        msg = (
            f"Skipping duplicate: {title_d} at {company_d} "
            f"(already have {have}; adding {add})"
        )
        logger.info(msg)
        await _notify_status(status_callback, msg)
    else:
        msg = f"Skipping duplicate: {title_d} at {company_d} (same title/company, location already merged)"
        logger.info(msg)
        await _notify_status(status_callback, msg)
    return True


def _parse_hours_ago(low: str) -> int | None:
    m = re.search(r"(\d+)\s*(?:hours?|hrs?)\s*ago", low)
    if m:
        return int(m.group(1))
    m = re.search(r"(\d+)\s*h\b\s*ago", low)
    if m:
        return int(m.group(1))
    if re.search(r"\b1\s*hour\s*ago\b", low) or "an hour ago" in low:
        return 1
    if re.search(r"\ba\s+few\s+hours?\s+ago\b", low):
        return 3
    return None


def _parse_days_ago(low: str) -> int | None:
    m = re.search(r"(\d+)\s*(?:days?)\s*ago", low)
    if m:
        return int(m.group(1))
    m = re.search(r"(\d+)\s*d\b\s*ago", low)
    if m:
        return int(m.group(1))
    if re.search(r"\b1\s*day\s*ago\b", low):
        return 1
    return None


_LINKEDIN_REPOST_FRESHNESS_PREFIX = "Reposted —"


def _linkedin_freshness_is_repost_label(freshness: str) -> bool:
    """True when we surface LinkedIn's repost as the dashboard freshness label."""
    return str(freshness or "").strip().startswith(_LINKEDIN_REPOST_FRESHNESS_PREFIX)


def _classify_linkedin_freshness(
    posted_time: str, *, window: str = "24h"
) -> tuple[bool, str]:
    """
    Returns (keep, freshness_label). posted_time is raw text from the right panel.

    window: "24h" (default) = keep only listings within last ~24 hours by text;
    "week" = allow up to 7 days (matches LinkedIn past-week filter).
    """
    t = (posted_time or "").strip()
    if not t:
        return False, ""
    line = re.sub(r"\s+", " ", t.split("\n")[0].strip())[:120]
    low = t.lower()
    week = str(window).lower() in ("week", "1w", "7d", "168h")

    if "month" in low:
        return False, ""

    mw = re.search(r"(\d+)\s+weeks?", low)
    if mw and int(mw.group(1)) >= 1:
        return False, ""
    mw2 = re.search(r"(\d+)\s*w\b\s*ago", low)
    if mw2 and int(mw2.group(1)) >= 1:
        return False, ""
    if "one week" in low or re.search(r"\b1\s*week\s*ago\b", low):
        return False, ""

    has_reposted = "reposted" in low

    if "just now" in low or "moments ago" in low:
        return True, f"{_LINKEDIN_REPOST_FRESHNESS_PREFIX} {line}" if has_reposted else "Fresh"

    if "minute" in low or re.search(r"\bmins?\b", low):
        return True, f"{_LINKEDIN_REPOST_FRESHNESS_PREFIX} {line}" if has_reposted else "Fresh"

    ho = _parse_hours_ago(low)
    if ho is not None:
        if not week and ho >= 24:
            return False, ""
        if has_reposted:
            return True, f"{_LINKEDIN_REPOST_FRESHNESS_PREFIX} {line}"
        return True, "Fresh" if ho < 3 else line

    if (re.search(r"\bhour", low) or re.search(r"\bhrs?\b", low)) and ho is None:
        if "an hour" in low or re.search(r"\b1\s*hour\b", low):
            if has_reposted:
                return True, f"{_LINKEDIN_REPOST_FRESHNESS_PREFIX} {line}"
            return True, "Fresh"

    do = _parse_days_ago(low)
    if do is not None:
        if not week:
            return False, ""
        if do > 7:
            return False, ""
        if has_reposted:
            return True, f"{_LINKEDIN_REPOST_FRESHNESS_PREFIX} {line}"
        return True, line

    if "yesterday" in low:
        if not week:
            return False, ""
        if has_reposted:
            return True, f"{_LINKEDIN_REPOST_FRESHNESS_PREFIX} {line}"
        return True, line

    if "week" in low:
        return False, ""

    return False, ""


async def _linkedin_keep_and_freshness(
    posted: str,
    *,
    window: str,
    job_url: str,
    title: str,
    company: str,
    dedup_days: int,
) -> tuple[bool, str]:
    """
    Repost branding: use a visible 'Reposted — …' label only when LinkedIn says reposted
    and (no prior row for title+company in the dedup window, or the stored URL differs).
    Otherwise classify as if the post were not a repost (same URL already deduped earlier).
    """
    low = (posted or "").lower()
    if "reposted" not in low:
        return _classify_linkedin_freshness(posted, window=window)

    prev = await linkedin_url_for_title_company(
        title, company, dedup_days=max(1, int(dedup_days))
    )
    cur = (job_url or "").strip()
    qualify_repost_label = prev is None or prev.strip() != cur
    if qualify_repost_label:
        return _classify_linkedin_freshness(posted, window=window)

    plain = re.sub(r"\breposted\b", "Posted", posted, flags=re.I)
    return _classify_linkedin_freshness(plain, window=window)


# LinkedIn applicant insight lines only (not "thank all applicants" / legal text).
_LINKEDIN_APPLICANT_RE = re.compile(
    r"(?:"
    r"over\s+\d+\s+applicants?"
    r"|be\s+among\s+the\s+first\s+[\d,]+\s+applicants?"
    r"|\d+\s*-\s*\d+\s+applicants?"
    r"|\d+\+?\s+applicants?"
    r")",
    re.I,
)


def _extract_linkedin_applicant_count(text: str) -> str:
    """Return only the applicant-stat phrase (e.g. 'Over 100 applicants'), or ''."""
    if not text:
        return ""
    m = _LINKEDIN_APPLICANT_RE.search(text)
    return m.group(0).strip() if m else ""


async def _extract_right_panel_detail(page: Any) -> dict[str, str]:
    """Read posted time, description, applicant line, and apply button from the job detail panel."""
    out: dict[str, str] = {
        "posted_time": "",
        "applicant_count": "",
        "apply_type": "unknown",
        "job_description": "",
    }
    try:
        data = await page.evaluate(
            """
            () => {
              function extractApplicantCount(s) {
                if (!s) return '';
                const patterns = [
                  /over\\s+\\d+\\s+applicants?/gi,
                  /be\\s+among\\s+the\\s+first\\s+[\\d,]+\\s+applicants?/gi,
                  /\\d+\\s*-\\s*\\d+\\s+applicants?/gi,
                  /\\d+\\+?\\s+applicants?/gi
                ];
                for (const re of patterns) {
                  const m = s.match(re);
                  if (m && m[0]) return m[0].trim();
                }
                return '';
              }
              function extractJobDescription() {
                const sels = [
                  '.jobs-description-content__text',
                  '.jobs-description__text',
                  '.jobs-box__html-content',
                  'div[class*="jobs-description-content"]',
                  'div[class*="jobs-description__container"]',
                  'article.jobs-description',
                  '#job-details'
                ];
                for (const sel of sels) {
                  const el = document.querySelector(sel);
                  if (el) {
                    const t = (el.innerText || '').trim();
                    if (t.length > 80) return t.substring(0, 14000);
                  }
                }
                return '';
              }
              function looksLikeRelativePostedLine(s) {
                if (!s || s.length > 130) return false;
                const l = s.toLowerCase();
                if (l.includes('applicant')) return false;
                if (l.includes('easy apply')) return false;
                if (
                  /\\d+\\s*(?:second|seconds|sec|secs)\\s*ago/i.test(s) ||
                  /\\d+\\s*(?:minute|minutes|min|mins)\\s*ago/i.test(s) ||
                  /\\d+\\s*(?:hour|hours|hr|hrs)\\s*ago/i.test(s) ||
                  /\\d+\\s*(?:day|days)\\s*ago/i.test(s) ||
                  /\\d+\\s*(?:week|weeks|wk)\\s*ago/i.test(s) ||
                  /\\d+\\s*(?:month|months)\\s*ago/i.test(s) ||
                  /\\d+\\s*d\\b\\s*ago/i.test(s) ||
                  /\\d+\\s*h\\b\\s*ago/i.test(s) ||
                  /\\d+\\s*m\\b\\s*ago/i.test(s)
                ) return true;
                if (/(?:^|\\b)(posted|reposted)\\b.*(ago|yesterday|today)/i.test(s)) return true;
                if (/\\byesterday\\b/.test(l)) return true;
                if (/\\bjust now\\b/.test(l) || /\\bmoments ago\\b/.test(l)) return true;
                if (
                  /\\breposted\\b/.test(l) &&
                  (l.includes('ago') || l.includes('yesterday'))
                ) return true;
                if (l.includes('ago') && (
                  /\\bhours?\\b/.test(l) || /\\bhrs?\\b/.test(l) || /\\bhr\\b/.test(l) ||
                  /\\bdays?\\b/.test(l) || /\\bd\\b\\s*ago/.test(l) ||
                  /\\bminutes?\\b/.test(l) || /\\bmins?\\b/.test(l) ||
                  /\\bweeks?\\b/.test(l) || /\\bwk\\b/.test(l) ||
                  /\\bmonths?\\b/.test(l)
                )) return true;
                return false;
              }
              function postedFromSelectors(scope) {
                if (!scope) return '';
                const singleSels = [
                  '.jobs-unified-top-card__posted-date',
                  '.jobs-unified-top-card__subtitle-secondary-grouping',
                  '[class*="jobs-unified-top-card__posted"]',
                  '[class*="posted-date"]'
                ];
                for (const sel of singleSels) {
                  let el = null;
                  try { el = scope.querySelector(sel); } catch (e) { el = null; }
                  if (!el) continue;
                  let txt = (el.innerText || el.textContent || '').trim()
                    .replace(/\\s+/g, ' ');
                  if (!txt || txt.length > 160) continue;
                  if (looksLikeRelativePostedLine(txt)) return txt;
                }
                let bestT = '';
                let bestSc = -1;
                function consider(txt) {
                  if (!txt) return;
                  const t = String(txt).trim().replace(/\\s+/g, ' ');
                  if (!t || t.length > 160 || !looksLikeRelativePostedLine(t)) return;
                  const x = t.toLowerCase();
                  let sc = 0;
                  if (/^(posted|reposted)\\s/i.test(t)) sc += 80;
                  if (x.includes('reposted')) sc += 35;
                  if (x.includes('ago')) sc += 25;
                  if (t.length <= 64) sc += 15;
                  if (sc > bestSc) { bestSc = sc; bestT = t; }
                }
                let nodes = [];
                try {
                  nodes = Array.from(scope.querySelectorAll('time[datetime]'));
                } catch (e) { nodes = []; }
                for (const el of nodes) consider(el.innerText || el.textContent);
                try {
                  nodes = Array.from(scope.querySelectorAll(
                    '[class*="job-details-jobs-unified-top-card"] span.tvm__text--low-emphasis, ' +
                    '.jobs-unified-top-card span.tvm__text--low-emphasis'
                  ));
                } catch (e) { nodes = []; }
                for (const el of nodes) consider(el.innerText || el.textContent);
                return bestT;
              }
              const top = document.querySelector(
                '.jobs-unified-top-card, [class*="jobs-details-top-card"], ' +
                'section[class*="job-details-jobs-unified-top-card"]'
              );
              const topAlt = top || document.querySelector(
                '[class*="job-details-jobs-unified-top-card__container"]'
              );
              const topCard = top || topAlt;
              const root = topCard || document.querySelector('.jobs-details__main') ||
                document.querySelector('.jobs-search__job-details') || document.body;
              const blob = (root && root.innerText) ? root.innerText : '';
              const topOnly = (topCard && topCard.innerText) ? topCard.innerText : blob;
              const detailsRoot = document.querySelector(
                '.jobs-details__main, .jobs-search__job-details, ' +
                '[class*="jobs-details-two-pane"]'
              );
              let posted = postedFromSelectors(topCard);
              if (!posted && topCard && topCard.parentElement) {
                posted = postedFromSelectors(topCard.parentElement);
              }
              if (!posted) {
                const lines = topOnly.split(/\\r?\\n/).map(s => s.trim()).filter(Boolean);
                let best = '';
                let bestScore = -1;
                for (const line of lines) {
                  if (!looksLikeRelativePostedLine(line)) continue;
                  const l = line.toLowerCase();
                  let score = 0;
                  if (/^(posted|reposted)\\s/i.test(line)) score += 100;
                  if (l.includes('reposted')) score += 40;
                  if (l.includes('ago')) score += 30;
                  if (line.length <= 72) score += 12;
                  if (l.includes('promoted')) score -= 20;
                  if (score > bestScore) { bestScore = score; best = line; }
                }
                posted = best;
              }
              if (!posted && detailsRoot) {
                posted = postedFromSelectors(detailsRoot);
              }
              if (!posted) {
                const lines = blob.split(/\\r?\\n/).map(s => s.trim()).filter(Boolean);
                for (const line of lines) {
                  if (!looksLikeRelativePostedLine(line)) continue;
                  const l = line.toLowerCase();
                  if (l.includes('applicant')) continue;
                  posted = line;
                  break;
                }
              }
              const applicants = extractApplicantCount(topOnly);
              let applyType = 'unknown';
              const applyRoots = [];
              if (topCard) applyRoots.push(topCard);
              applyRoots.push(document.body);
              const btnSels = [
                'button.jobs-apply-button',
                'button[data-test-id="job-apply-button"]',
                'button.jobs-apply-button--top-card',
                'a.jobs-apply-button',
                '[data-live-test-job-apply-button]',
                'button[class*="jobs-apply"]',
                'a[class*="jobs-apply"]'
              ];
              outerApply:
              for (const root of applyRoots) {
                if (!root) continue;
                for (const sel of btnSels) {
                  for (const btn of root.querySelectorAll(sel)) {
                    const bt = (btn.innerText || '').trim().toLowerCase();
                    const al = (btn.getAttribute('aria-label') || '').toLowerCase();
                    const bag = al + ' ' + bt;
                    if (bag.includes('easy apply')) {
                      applyType = 'easy_apply';
                      break outerApply;
                    }
                  }
                }
              }
              if (applyType === 'unknown') {
                for (const root of applyRoots) {
                  if (!root) continue;
                  for (const sel of btnSels) {
                    const btn = root.querySelector(sel);
                    if (!btn) continue;
                    const bt = (btn.innerText || '').trim().toLowerCase();
                    const al = (btn.getAttribute('aria-label') || '').toLowerCase();
                    if (al.includes('easy apply') || bt.includes('easy apply')) {
                      applyType = 'easy_apply';
                      break;
                    }
                    if (bt.includes('apply') && bt.length < 100) {
                      applyType = 'external';
                      break;
                    }
                  }
                  if (applyType !== 'unknown') break;
                }
              }
              const jobDescription = extractJobDescription();
              return {
                posted_time: posted,
                applicant_count: applicants,
                apply_type: applyType,
                job_description: jobDescription
              };
            }
            """
        )
        if isinstance(data, dict):
            out["posted_time"] = str(data.get("posted_time") or "").strip()
            raw_app = str(data.get("applicant_count") or "").strip()
            out["applicant_count"] = _extract_linkedin_applicant_count(raw_app)
            at = str(data.get("apply_type") or "unknown")
            if at in ("easy_apply", "external"):
                out["apply_type"] = at
            raw_desc = str(data.get("job_description") or "").strip()
            if raw_desc:
                out["job_description"] = clip_plain_description(
                    raw_desc.replace("\r\n", "\n"), 8000
                )
    except Exception:
        logger.debug("LinkedIn right panel extract failed", exc_info=True)
    return out


async def _click_linkedin_display_card_body(page: Any, card: Any) -> bool:
    """Legacy ``/jobs/search/`` display-contents row: click inner wrapper or title ``<p>``."""
    try:
        inner = card.locator(":scope > div").first
        if await inner.count() > 0:
            await inner.scroll_into_view_if_needed(timeout=5000)
            await page.wait_for_timeout(300)
            await inner.click(timeout=15_000)
            await page.wait_for_timeout(800)
            return True
        title_p = card.locator("p").first
        if await title_p.count() > 0:
            await title_p.scroll_into_view_if_needed(timeout=5000)
            await page.wait_for_timeout(300)
            await title_p.click(timeout=15_000)
            await page.wait_for_timeout(800)
            return True
        return False
    except Exception:
        logger.debug("LinkedIn legacy card click failed", exc_info=True)
        return False


async def _click_job_legacy_search_list(
    page: Any,
    job_id: str,
    job_url: str,
    list_title: str = "",
) -> bool:
    """``/jobs/search/`` and similar: open row via ``/jobs/view/`` link or title match."""
    jid = (job_id or "").strip()
    jurl = (job_url or "").strip()
    if jid:
        sel = f'a[href*="/jobs/view/{jid}"]'
        try:
            loc = page.locator(sel).first
            if await loc.count() > 0:
                await loc.click(timeout=15_000)
                return True
        except Exception:
            logger.debug("LinkedIn click job card failed sel=%s", sel, exc_info=True)
    m = re.search(r"/jobs/view/(\d+)", jurl, re.I)
    if m:
        sel = f'a[href*="/jobs/view/{m.group(1)}"]'
        try:
            loc = page.locator(sel).first
            if await loc.count() > 0:
                await loc.click(timeout=15_000)
                return True
        except Exception:
            logger.debug("LinkedIn click job card failed sel=%s", sel, exc_info=True)

    lt = (list_title or "").strip()
    if not lt:
        return False
    try:
        link = page.get_by_role("link", name=re.compile(re.escape(lt[:80]), re.I)).first
        if await link.count() > 0:
            await link.click(timeout=15_000)
            return True
    except Exception:
        logger.debug("LinkedIn get_by_role link click failed", exc_info=True)
    try:
        cards = await _linkedin_job_cards_locator(page)
        n = await cards.count()
        for i in range(n):
            card = cards.nth(i)
            first_p = card.locator("p").first
            if await first_p.count() == 0:
                continue
            try:
                t = (await first_p.inner_text()).strip()
            except Exception:
                continue
            if _linkedin_dom_title_matches_list_title(t, lt):
                return await _click_linkedin_display_card_body(page, card)
        prefix = "Dismiss "
        for i in range(n):
            card = cards.nth(i)
            db = card.locator('button[aria-label^="Dismiss "]').first
            if await db.count() == 0:
                continue
            try:
                aria = (await db.get_attribute("aria-label") or "").strip()
            except Exception:
                continue
            if not aria.startswith(prefix):
                continue
            dismiss_title = aria[len(prefix) :].strip()
            if not _linkedin_dom_title_matches_list_title(dismiss_title, lt):
                continue
            return await _click_linkedin_display_card_body(page, card)
    except Exception:
        logger.debug("LinkedIn legacy title card click failed", exc_info=True)
    return False


async def _click_job_in_results_list(
    page: Any,
    job_id: str,
    job_url: str,
    list_title: str = "",
    *,
    list_dom_index: int | None = None,
) -> bool:
    """
    ``/jobs/search-results/``: scoped ``list_dom_index`` + mouse click on row chrome.
    Legacy: ``/jobs/view/`` links or title/Dismiss match.
    """
    if list_dom_index is not None and list_dom_index >= 0:
        try:
            await page.wait_for_timeout(400)
            if await _linkedin_click_job_card_in_scroller_by_index(
                page,
                list_dom_index,
                log_prefix="LinkedIn search-results row",
            ):
                return True
            logger.debug(
                "LinkedIn list_dom_index=%s scroller click missed (see info log)",
                list_dom_index,
            )
        except Exception:
            logger.debug("LinkedIn scroller index click failed", exc_info=True)
    return await _click_job_legacy_search_list(page, job_id, job_url, list_title)


async def _linkedin_return_to_search_results_list(
    page: Any, list_page_url: str
) -> None:
    """After a row opens full ``/jobs/view/``, restore split search-results URL for the next row."""
    u = page.url or ""
    if "/jobs/view/" not in u.lower():
        return
    if "search-results" in u.lower():
        return
    logger.info("LinkedIn: returning to search-results after full job page")
    try:
        await page.goto(
            list_page_url, wait_until="domcontentloaded", timeout=90_000
        )
        await _wait_after_navigation(page)
    except Exception:
        logger.warning(
            "LinkedIn: goto back to search-results failed", exc_info=True
        )


async def _wait_right_panel_after_click(page: Any, prev_title: str) -> None:
    try:
        ttl = page.locator(
            ".jobs-unified-top-card h1, .jobs-details-top-card h1, "
            "h1[class*='job-details-jobs-unified-top-card__title'], "
            ".jobs-unified-top-card__job-title"
        ).first
        if await ttl.count() > 0:
            for _ in range(25):
                await page.wait_for_timeout(120)
                try:
                    t = (await ttl.inner_text()).strip()
                    if t and t != prev_title:
                        break
                except Exception:
                    break
    except Exception:
        pass
    await page.wait_for_timeout(1500)


async def _read_detail_panel_title(page: Any) -> str:
    try:
        ttl = page.locator(
            ".jobs-unified-top-card h1, .jobs-details-top-card h1, "
            "h1[class*='job-details-jobs-unified-top-card__title']"
        ).first
        if await ttl.count() > 0:
            return (await ttl.inner_text()).strip()
    except Exception:
        pass
    return ""


def _lower_blob(html: str) -> str:
    return html.lower() if html else ""


def _url_suggests_login(url: str) -> bool:
    u = (url or "").lower()
    return any(
        x in u
        for x in (
            "/login",
            "/checkpoint/",
            "/uas/login",
            "authwall",
        )
    )


def _is_login_wall(html: str, url: str) -> bool:
    if _url_suggests_login(url):
        return True
    b = _lower_blob(html)
    return any(m in b for m in _LOGIN_MARKERS)


def _is_no_results(html: str) -> bool:
    b = _lower_blob(html)
    return any(m in b for m in _NO_RESULTS_MARKERS)


def _is_challenge_or_captcha_url(page_url: str) -> bool:
    """True only on LinkedIn security challenge URLs — avoids false positives from page HTML."""
    u = (page_url or "").lower()
    return "/checkpoint" in u or "/challenge" in u


def _log_parse_zero_jobs(html: str, page_url: str, where: str) -> None:
    """When no cards matched: discover_selectors report + HTML prefix for debugging DOM vs login wall."""
    try:
        report = discover_selectors(html)
    except Exception:
        logger.warning(
            "LinkedIn parse 0 jobs [%s] page_url=%s — discover_selectors failed",
            where,
            page_url,
            exc_info=True,
        )
        return
    prefix = (html or "")[:_PARSE_DEBUG_HTML_PREFIX].replace("\n", " ")
    logger.warning(
        "LinkedIn parse 0 jobs [%s] page_url=%s discover_selectors=%s html_prefix=%s",
        where,
        page_url,
        report,
        prefix,
    )


def _linkedin_credentials(app_cfg: dict[str, Any] | None) -> tuple[str, str] | None:
    if not app_cfg:
        return None
    email = str(app_cfg.get("linkedin_email") or "").strip()
    password = str(app_cfg.get("linkedin_password") or "").strip()
    if not email or not password:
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
                await loc.click()
                return True
        except Exception:
            continue
    return False


async def _wait_post_login(page: Any, status_callback: Any, *, phase: str) -> bool:
    """After submit: handle checkpoint/2FA wait (user may need to complete in browser)."""
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=90_000)
    except PlaywrightTimeoutError:
        pass
    await asyncio.sleep(1.5)
    url = (page.url or "").lower()
    if "/checkpoint" in url or "challenge" in url:
        await _notify_status(
            status_callback,
            "LinkedIn: complete verification (2FA, email link, or CAPTCHA) in the browser.",
        )
        for _ in range(90):
            await asyncio.sleep(2.0)
            u = (page.url or "").lower()
            html = await _page_html_safe(page, wait_network_idle=False)
            if "/checkpoint" not in u and "/login" not in u and not _is_login_wall(html, page.url):
                await _notify_status(status_callback, "LinkedIn: verification step cleared.")
                return True
        logger.warning("LinkedIn %s: checkpoint wait timed out", phase)
        return False
    return True


async def _submit_linkedin_login(
    page: Any,
    email: str,
    password: str,
    status_callback: Any,
) -> bool:
    await _notify_status(
        status_callback,
        "Signing in to LinkedIn with your saved credentials from settings…",
    )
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
        logger.warning("LinkedIn login: username/password fields not found")
        await _notify_status(
            status_callback,
            "LinkedIn login form not found — complete sign-in manually in the browser.",
        )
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
        logger.warning("LinkedIn login: submit button not found")
        return False

    ok = await _wait_post_login(page, status_callback, phase="login")
    if not ok:
        return False
    html = await _page_html_safe(page, wait_network_idle=False)
    pu = page.url
    if _is_login_wall(html, pu):
        await _notify_status(
            status_callback,
            "LinkedIn sign-in did not complete — check email/password or finish verification in the browser.",
        )
        return False
    await _notify_status(status_callback, "LinkedIn: signed in.")
    return True


async def _ensure_linkedin_session(
    page: Any,
    app_cfg: dict[str, Any] | None,
    status_callback: Any,
) -> None:
    creds = _linkedin_credentials(app_cfg)
    if not creds:
        return
    email, password = creds
    await page.goto(
        "https://www.linkedin.com/feed/",
        wait_until="domcontentloaded",
        timeout=90_000,
    )
    await asyncio.sleep(0.8)
    html = await _page_html_safe(page, wait_network_idle=False)
    url = page.url
    if not _is_login_wall(html, url):
        await _notify_status(status_callback, "LinkedIn: session already active.")
        return
    await _submit_linkedin_login(page, email, password, status_callback)


async def _notify_status(
    status_callback: Callable[..., Any] | None, msg: str
) -> None:
    if not status_callback:
        return
    try:
        r = status_callback(msg)
        if asyncio.iscoroutine(r):
            await r
    except Exception:
        logger.debug("status_callback failed", exc_info=True)


async def _wait_after_navigation(page: Any) -> None:
    try:
        await page.wait_for_load_state("networkidle", timeout=60_000)
    except PlaywrightTimeoutError:
        logger.debug("networkidle timeout; continuing with DOM state")
    try:
        await _linkedin_wait_for_job_cards(page, timeout=25_000)
    except PlaywrightTimeoutError:
        logger.debug("job card selector wait timeout")


async def _wait_captcha_resolve(page: Any, status_callback: Any) -> bool:
    """Poll up to ~120s while on /checkpoint or /challenge; until jobs UI or clear page."""
    await _notify_status(
        status_callback,
        "LinkedIn security check — complete any challenge in the browser if shown",
    )
    for _ in range(60):
        await asyncio.sleep(2.0)
        html = await _page_html_safe(page, wait_network_idle=False)
        url = page.url
        if _is_challenge_or_captcha_url(url):
            continue
        if _url_suggests_login(url):
            continue
        if _is_login_wall(html, url):
            continue
        if _is_no_results(html):
            return True
        try:
            await _linkedin_wait_for_job_cards(page, timeout=5_000)
            return True
        except PlaywrightTimeoutError:
            continue
    return False


async def _scroll_list_once(page: Any) -> None:
    """
    LinkedIn job lists are virtualized: scroll last card into view + wheel + step + bottom.
    """
    try:
        smart = await page.evaluate(
            f"""() => {{
  const step = 520;
  const pick = {_LINKEDIN_JOBS_SCROLL_PICK_JS};
  const el = pick();
  if (el && el.scrollHeight > el.clientHeight + 35) {{
    el.scrollBy({{ top: step, behavior: 'instant' }});
    return {{
      used: true,
      dismissBtns: el.querySelectorAll('button[aria-label^="Dismiss"]').length,
    }};
  }}
  return {{ used: false, dismissBtns: 0 }};
}}"""
        )
        if isinstance(smart, dict) and smart.get("used"):
            logger.debug(
                "LinkedIn jobs scroll container step: ~%s list rows in scroller",
                smart.get("dismissBtns"),
            )
    except Exception as e:
        logger.debug("LinkedIn smart scroll: %s", e)
    try:
        await page.evaluate(
            _LINKEDIN_SCROLL_LAST_JOB_IN_PICKED_SCROLLER_JS, JOB_CARD_SELECTOR
        )
    except Exception as e:
        logger.debug("scroll_into_view last job in list scroller: %s", e)
    await asyncio.sleep(0.4)
    try:
        rect = await page.evaluate(
            f"""() => {{
  const pick = {_LINKEDIN_JOBS_SCROLL_PICK_JS};
  const el = pick();
  if (!el) return null;
  const r = el.getBoundingClientRect();
  return {{ x: r.x, y: r.y, w: r.width, h: r.height }};
}}"""
        )
        if (
            isinstance(rect, dict)
            and rect.get("w", 0) > 0
            and rect.get("h", 0) > 0
        ):
            await page.mouse.move(
                float(rect["x"]) + float(rect["w"]) / 2,
                float(rect["y"]) + float(rect["h"]) / 2,
            )
            await page.mouse.wheel(0, 700)
    except Exception as e:
        logger.debug("mouse wheel on list: %s", e)
    try:
        await page.evaluate(_SCROLL_JS_STEP)
    except Exception as e:
        logger.debug("scroll step evaluate: %s", e)
    try:
        await page.evaluate(_SCROLL_JS_STEP)
    except Exception as e:
        logger.debug("scroll 2nd step: %s", e)
    try:
        await page.evaluate(_SCROLL_JS)
    except Exception as e:
        logger.debug("scroll evaluate: %s", e)


async def _linkedin_pagination_scope(page: Any) -> Any:
    """Prefer pagination inside nav/ul so ``Page N`` does not match unrelated buttons."""
    sels = (
        "nav.jobs-search-pagination",
        "nav[class*='jobs-search-pagination']",
        "div[class*='jobs-search-pagination']",
        "ul.artdeco-pagination",
        "nav.artdeco-pagination",
    )
    for sel in sels:
        try:
            loc = page.locator(sel).first
            if await loc.count() > 0:
                return loc
        except Exception:
            continue
    return page


async def _pagination_present(page: Any) -> bool:
    """Logged-in jobs search often uses numbered pages instead of infinite scroll."""
    try:
        has_page_buttons = await page.evaluate(
            """() => document.querySelectorAll('button[aria-label*="Page"]').length > 0"""
        )
        if has_page_buttons:
            return True
    except Exception:
        logger.debug("LinkedIn pagination: aria Page button probe failed", exc_info=True)
    sels = (
        ".jobs-search-pagination__indicator-button",
        "button.jobs-search-pagination__button--next",
        "button.artdeco-pagination__button--next",
        "nav.jobs-search-pagination",
        "nav[class*='jobs-search-pagination']",
        "ul.artdeco-pagination",
        "nav.artdeco-pagination",
        "[class*='jobs-search-pagination'] button",
        "button[aria-label^='Page ']",
        "button[aria-label*='Page ']",
    )
    for sel in sels:
        try:
            loc = page.locator(sel).first
            if await loc.count() > 0:
                return True
        except Exception:
            continue
    return False


async def _linkedin_active_page_number(page: Any) -> int | None:
    """Read current page from the active pagination indicator (aria-label like 'Page 2')."""
    try:
        n_js = await page.evaluate(
            """() => {
          const btns = document.querySelectorAll('button[aria-label*="Page"]');
          for (const b of btns) {
            const cur = b.getAttribute('aria-current');
            if (cur === 'true' || cur === 'page') {
              const m = /Page\\s*(\\d+)/i.exec(b.getAttribute('aria-label') || '');
              if (m) return parseInt(m[1], 10);
            }
          }
          return null;
        }"""
        )
        if isinstance(n_js, int) and n_js >= 1:
            return n_js
    except Exception:
        logger.debug("LinkedIn active page (aria-current) probe failed", exc_info=True)
    try:
        loc = page.locator(
            "button.jobs-search-pagination__indicator-button--active"
        ).first
        if await loc.count() > 0:
            aria = (await loc.get_attribute("aria-label")) or ""
            m = re.search(r"Page\s*(\d+)", aria, re.I)
            if m:
                return int(m.group(1))
        loc2 = page.locator(
            "[aria-current='true'].jobs-search-pagination__indicator-button"
        ).first
        if await loc2.count() > 0:
            aria = (await loc2.get_attribute("aria-label")) or ""
            m = re.search(r"Page\s*(\d+)", aria, re.I)
            if m:
                return int(m.group(1))
    except Exception:
        logger.debug("linkedin active page parse failed", exc_info=True)
    return None


async def _linkedin_click_jobs_pagination_next(page: Any) -> bool:
    """
    Advance results by one page using only Next (no numbered ``Page N`` buttons).
    Works when active page is unreadable (common on ``/jobs/search-results/``).
    """
    try:
        for pat in (
            re.compile(r"^Next$", re.I),
            re.compile(r"^Next page$", re.I),
            re.compile(r"^Go to next page$", re.I),
        ):
            loc = page.get_by_role("button", name=pat).first
            if await loc.count() == 0:
                continue
            if await loc.is_disabled():
                return False
            await loc.click(timeout=15_000)
            return True
    except Exception:
        logger.debug("LinkedIn pagination Next (get_by_role) failed", exc_info=True)
    for sel in (
        'button[aria-label="Next"]',
        'button[aria-label="Next page"]',
        'a[aria-label="Next"]',
        'button[aria-label*="Go to next page"]',
    ):
        try:
            loc = page.locator(sel).first
            if await loc.count() == 0:
                continue
            if await loc.is_disabled():
                continue
            await loc.click(timeout=15_000)
            return True
        except Exception:
            continue
    return False


async def _linkedin_click_jobs_pagination_next_in_scope(page: Any) -> bool:
    """Fallback Next inside pagination nav when page-wide role/CSS probes miss."""
    scope = await _linkedin_pagination_scope(page)
    for sel in (
        "button.jobs-search-pagination__button--next",
        "button.artdeco-pagination__button--next",
        'button[aria-label="Next"]',
        'button[aria-label="Next page"]',
        'button[aria-label*="Go to next page"]',
        'button[aria-label*="Next"]',
    ):
        try:
            loc = scope.locator(sel).first
            if await loc.count() == 0:
                continue
            if await loc.is_disabled():
                continue
            await loc.click(timeout=15_000)
            return True
        except Exception:
            continue
    return False


async def _wait_for_pagination_page(
    page: Any, expected_page: int, *, timeout_ms: float = 8_000.0
) -> None:
    """Wait until the active indicator shows expected_page, then stabilize; else sleep fallback."""
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        cur = await _linkedin_active_page_number(page)
        if cur == expected_page:
            await asyncio.sleep(0.4)
            return
        await asyncio.sleep(0.12)
    # Fallback: LinkedIn may update list without changing aria immediately
    await asyncio.sleep(3.0)
    try:
        await _linkedin_wait_for_job_cards(page, timeout=15_000)
    except PlaywrightTimeoutError:
        logger.debug("job cards after pagination wait timeout")


async def _click_next_jobs_page(page: Any, target_page: int) -> bool:
    """
    Go to the given results page (1-based).

    ``/jobs/search-results/``: active page is often unreadable — advance with **Next** only
    (one click per call from the orchestrator). Legacy ``/jobs/search/``: Page ``N`` buttons
    and class-based controls first, then Next.
    """
    if target_page < 1:
        return False
    before = await _linkedin_active_page_number(page)
    if before == target_page:
        return True

    sr = "search-results" in (page.url or "").lower()
    if sr:
        # Do not trust ``before`` for gating: mis-read active page would block Next (e.g. page 3+).
        ok = await _linkedin_click_jobs_pagination_next(page)
        if not ok:
            ok = await _linkedin_click_jobs_pagination_next_in_scope(page)
        if not ok:
            logger.warning(
                "LinkedIn pagination: Next button not found or disabled (want page %s, was %s)",
                target_page,
                before,
            )
            return False
        logger.info(
            "LinkedIn pagination: clicked Next (search-results, want page %s, read active=%s)",
            target_page,
            before,
        )
        await asyncio.sleep(1.0)
        await _wait_after_navigation(page)
        try:
            await _linkedin_wait_for_job_cards(page, timeout=20_000)
        except PlaywrightTimeoutError:
            logger.debug("job cards after search-results Next wait timeout")
        return True

    scope = await _linkedin_pagination_scope(page)

    # 1) Accessible name "Page N" (matches <button aria-label="Page 2" class="...indicator-button">)
    try:
        role_btn = scope.get_by_role(
            "button", name=re.compile(rf"^Page\s+{target_page}\s*$", re.I)
        )
        if await role_btn.count() > 0:
            first = role_btn.first
            if not await first.is_disabled():
                logger.info(
                    "LinkedIn pagination: get_by_role Page %s (active=%s)",
                    target_page,
                    before,
                )
                await first.click(timeout=15_000)
                await _wait_for_pagination_page(page, target_page)
                after = await _linkedin_active_page_number(page)
                await _wait_after_navigation(page)
                if after == target_page or after is None:
                    return True
                logger.warning(
                    "LinkedIn pagination: role click active=%s expected=%s",
                    after,
                    target_page,
                )
    except Exception as e:
        logger.debug("get_by_role Page %s failed: %s", target_page, e)

    # 2) Exact Page N via CSS (double/single quotes for aria-label)
    page_selectors = (
        f'button.jobs-search-pagination__indicator-button[aria-label="Page {target_page}"]',
        f'button[aria-label="Page {target_page}"]',
        f"button.jobs-search-pagination__indicator-button[aria-label='Page {target_page}']",
    )
    for sel in page_selectors:
        try:
            loc = scope.locator(sel).first
            if await loc.count() == 0:
                continue
            if await loc.is_disabled():
                continue
            logger.info(
                "LinkedIn pagination: page.click Page %s (selector=%s, active=%s)",
                target_page,
                sel[:80],
                before,
            )
            await loc.click(timeout=15_000)
            await _wait_for_pagination_page(page, target_page)
            after = await _linkedin_active_page_number(page)
            await _wait_after_navigation(page)
            if after == target_page or after is None:
                return True
            logger.warning(
                "LinkedIn pagination: after Page %s click, active=%s (expected %s)",
                target_page,
                after,
                target_page,
            )
        except Exception as e:
            logger.debug("click Page %s failed: %s", target_page, e)

    # 3) Non-active indicator whose visible text is the page number (ellipsis layout)
    try:
        loc = scope.locator(
            "button.jobs-search-pagination__indicator-button:not("
            ".jobs-search-pagination__indicator-button--active)"
        ).filter(has_text=re.compile(rf"^\s*{target_page}\s*$"))
        if await loc.count() > 0:
            first = loc.first
            if not await first.is_disabled():
                logger.info(
                    "LinkedIn pagination: clicking non-active indicator %s (active=%s)",
                    target_page,
                    before,
                )
                await first.click(timeout=15_000)
                await _wait_for_pagination_page(page, target_page)
                after = await _linkedin_active_page_number(page)
                await _wait_after_navigation(page)
                if after == target_page or after is None:
                    return True
    except Exception as e:
        logger.debug("indicator text click failed: %s", e)

    # 4) Next chevron (single-step only)
    can_use_next = (before is not None and target_page == before + 1) or (
        before is None and target_page >= 2
    )
    if can_use_next:
        next_selectors = (
            "button.jobs-search-pagination__button--next",
            "button.artdeco-pagination__button--next",
            'button[aria-label="Next"]',
            'button[aria-label="Next page"]',
            'button[aria-label*="Next"]',
        )
        for sel in next_selectors:
            try:
                loc = scope.locator(sel).first
                if await loc.count() == 0:
                    continue
                if await loc.is_disabled():
                    continue
                logger.info(
                    "LinkedIn pagination: clicking Next (want page %s, was %s)",
                    target_page,
                    before,
                )
                await loc.click(timeout=15_000)
                await _wait_for_pagination_page(page, target_page)
                after = await _linkedin_active_page_number(page)
                await _wait_after_navigation(page)
                if after == target_page or after is None:
                    return True
            except Exception as e:
                logger.debug("Next click failed: %s", e)
    else:
        logger.debug(
            "LinkedIn pagination: skip Next (want page %s, active=%s)",
            target_page,
            before,
        )

    logger.warning(
        "LinkedIn pagination: could not navigate to page %s (active=%s)",
        target_page,
        before,
    )
    return False


async def _collect_jobs_for_combo(
    page: Any,
    url: str,
    role: str,
    loc: str,
    status_callback: Any,
    app_cfg: dict[str, Any] | None,
    title_company_registry: dict[tuple[str, str], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    cfg = _linkedin_cfg(app_cfg)
    dedup_days = max(1, int(cfg.get("dedup_days") or 7))
    li_window = "week" if bool(cfg.get("linkedin_posted_past_week")) else "24h"
    tc_reg: dict[tuple[str, str], dict[str, Any]] = (
        title_company_registry if title_company_registry is not None else {}
    )

    url = _linkedin_jobs_search_url_page_one(url)
    await page.goto(url, wait_until="domcontentloaded", timeout=90_000)
    await _wait_after_navigation(page)

    html = await _page_html_safe(page, wait_network_idle=True)
    await _linkedin_log_job_card_locator(page, "after initial goto")
    purl = page.url

    if _is_login_wall(html, purl):
        creds = _linkedin_credentials(app_cfg)
        if creds:
            email, password = creds
            await _notify_status(
                status_callback,
                "LinkedIn session required — signing in with saved credentials…",
            )
            if await _submit_linkedin_login(page, email, password, status_callback):
                await page.goto(url, wait_until="domcontentloaded", timeout=90_000)
                await _wait_after_navigation(page)
                html = await _page_html_safe(page, wait_network_idle=True)
                await _linkedin_log_job_card_locator(page, "after login re-goto")
                purl = page.url
        if _is_login_wall(html, purl):
            await _notify_status(
                status_callback,
                "LinkedIn requires login. Add credentials in settings or sign in in the browser window.",
            )
            return []

    if _is_challenge_or_captcha_url(purl):
        ok = await _wait_captcha_resolve(page, status_callback)
        if not ok:
            return []
        html = await _page_html_safe(page, wait_network_idle=True)
        purl = page.url
        if _is_login_wall(html, purl):
            creds = _linkedin_credentials(app_cfg)
            if creds:
                email, password = creds
                if await _submit_linkedin_login(page, email, password, status_callback):
                    await page.goto(url, wait_until="domcontentloaded", timeout=90_000)
                    await _wait_after_navigation(page)
                    html = await _page_html_safe(page, wait_network_idle=True)
                    await _linkedin_log_job_card_locator(page, "after captcha + login re-goto")
                    purl = page.url
            if _is_login_wall(html, purl):
                await _notify_status(
                    status_callback,
                    "LinkedIn requires login. Add credentials in settings or sign in in the browser.",
                )
                return []

    if _is_no_results(html):
        await _notify_status(
            status_callback,
            f"No LinkedIn results for {role} in {loc}.",
        )
        return []

    collected: list[dict[str, Any]] = []
    logged_empty_parse = False
    use_pagination = await _pagination_present(page)
    consecutive_stale_pages = 0

    async def scroll_and_parse_page(
        page_idx: int,
    ) -> dict[str, dict[str, Any]] | None:
        nonlocal logged_empty_parse
        merged: dict[str, dict[str, Any]] = {}
        # ``/jobs/search-results/`` renders the full page of list cards up front — no virtualized
        # lazy list. Skip scroll cycles entirely (saves ~30s+ of useless wheel/step per page).
        sr = "search-results" in (url or "").lower()
        if sr:
            html = await _page_html_safe(page, wait_network_idle=False)
            purl = page.url
            if _is_challenge_or_captcha_url(purl):
                ok = await _wait_captcha_resolve(page, status_callback)
                if not ok:
                    return None
                html = await _page_html_safe(page, wait_network_idle=False)
                purl = page.url

            batch = parse_linkedin_jobs(html)
            if not batch and not logged_empty_parse:
                logged_empty_parse = True
                _log_parse_zero_jobs(html, purl, f"{role} / {loc} p{page_idx} parse")

            for job in batch:
                key = _linkedin_list_merge_key(job)
                if key and key not in merged:
                    merged[key] = dict(job)

            await _notify_status(
                status_callback,
                f"LinkedIn: page {page_idx}: {len(merged)} cards (search-results, no scroll), "
                f"run total {len(collected)} jobs.",
            )
            return merged

        max_cycles = _SCROLL_CYCLES_PER_PAGE if use_pagination else _SCROLL_CYCLES_GUEST
        stall = 0
        for cycle in range(max_cycles):
            html = await _page_html_safe(page, wait_network_idle=False)
            purl = page.url
            if _is_challenge_or_captcha_url(purl):
                ok = await _wait_captcha_resolve(page, status_callback)
                if not ok:
                    return None
                html = await _page_html_safe(page, wait_network_idle=False)
                purl = page.url

            batch = parse_linkedin_jobs(html)
            if not batch and not logged_empty_parse:
                logged_empty_parse = True
                _log_parse_zero_jobs(html, purl, f"{role} / {loc} p{page_idx} b{cycle + 1}")

            before = len(merged)
            for job in batch:
                key = _linkedin_list_merge_key(job)
                if key and key not in merged:
                    merged[key] = dict(job)
            new_cards = len(merged) - before
            await _notify_status(
                status_callback,
                f"LinkedIn: page {page_idx} scroll {cycle + 1}: +{new_cards} new on this page "
                f"(page total {len(merged)}), run total {len(collected)} jobs.",
            )
            if cycle > 0:
                if new_cards == 0:
                    stall += 1
                    if stall >= _SCROLL_STALL_BEFORE_STOP:
                        logger.info(
                            "LinkedIn scroll stall: %d consecutive zero-growth scrolls, stopping",
                            stall,
                        )
                        break
                else:
                    stall = 0
            await _scroll_list_once(page)
            await asyncio.sleep(2.5)
        return merged

    async def process_jobs_on_current_page(page_idx: int) -> tuple[bool, int]:
        nonlocal consecutive_stale_pages
        before_run_total = len(collected)
        page_cards = await scroll_and_parse_page(page_idx)
        if page_cards is None:
            return True, 0
        if not page_cards:
            return False, 0

        urls_new: list[dict[str, Any]] = []
        seen_skip = 0
        for _k, job in page_cards.items():
            jurl0 = str(job.get("url") or "").strip()
            if jurl0:
                if await url_exists(jurl0, dedup_days=dedup_days):
                    seen_skip += 1
                else:
                    urls_new.append(job)
            else:
                prev_u = await linkedin_url_for_title_company(
                    str(job.get("title") or ""),
                    str(job.get("company") or ""),
                    dedup_days=dedup_days,
                )
                if prev_u:
                    seen_skip += 1
                else:
                    urls_new.append(job)

        before_left_filter = len(urls_new)
        urls_new = _filter_linkedin_apply_preference(urls_new, app_cfg)
        skipped_left_easy_apply = before_left_filter - len(urls_new)
        include_ea = bool(cfg.get("linkedin_include_easy_apply"))

        sr_collect = "search-results" in (url or "").lower()
        if sr_collect and urls_new:

            def _dom_idx_sort(j: dict[str, Any]) -> int:
                raw = j.get("list_dom_index")
                try:
                    if raw is None or str(raw).strip() == "":
                        return 10_000
                    return int(raw)
                except ValueError:
                    return 10_000

            urls_new.sort(key=_dom_idx_sort)

        open_via = (
            "scoped list click (search-results) or job link"
            if sr_collect
            else "click list row → right panel"
        )
        parts: list[str] = [
            f"LinkedIn page {page_idx}: {len(page_cards)} cards on page",
            f"{seen_skip} already in DB",
        ]
        if not include_ea:
            parts.append(
                f"{skipped_left_easy_apply} Easy Apply on list card (skipped before open)"
            )
        else:
            parts.append("Include Easy Apply ON (left card not used to skip)")
        parts.append(f"{len(urls_new)} to collect via {open_via}")
        parts.append(f"run total {before_run_total} jobs kept so far")
        await _notify_status(status_callback, " — ".join(parts) + ".")

        include_reposts = bool(cfg.get("linkedin_include_reposts"))
        freshness_pass_count = 0

        list_page_url = (page.url or "").strip()
        prev_title = await _read_detail_panel_title(page)

        for job in urls_new:
            try:
                if len(collected) >= LINKEDIN_TARGET_JOBS:
                    break
                jid = str(job.get("job_id") or "").strip()
                jurl = str(job.get("url") or "").strip()
                list_title = str(job.get("title") or "")
                raw_idx = job.get("list_dom_index")
                list_dom_index: int | None = None
                if raw_idx is not None and str(raw_idx).strip() != "":
                    try:
                        list_dom_index = int(raw_idx)
                    except ValueError:
                        list_dom_index = None

                clicked = await _click_job_in_results_list(
                    page,
                    jid,
                    jurl,
                    list_title,
                    list_dom_index=list_dom_index,
                )
                if not clicked:
                    logger.warning(
                        "LinkedIn: could not open job card %s",
                        (jurl or list_title or "")[:80],
                    )
                    continue

                await _wait_right_panel_after_click(page, prev_title)
                await asyncio.sleep(random.uniform(0.5, 1.5))
                prev_title = await _read_detail_panel_title(page)

                r_url, r_id = await _linkedin_resolve_job_url_after_open(page)
                if r_url:
                    jurl = r_url
                    jid = r_id
                    job["url"] = r_url
                    job["job_id"] = r_id
                if not jurl:
                    logger.warning(
                        "LinkedIn: no job URL after opening card — %s", list_title[:80]
                    )
                    continue
                if await url_exists(jurl, dedup_days=dedup_days):
                    continue

                try:
                    desc_loc = page.locator(
                        ".jobs-description-content__text, .jobs-box__html-content, "
                        "[class*='jobs-description-content']"
                    ).first
                    if await desc_loc.count() > 0:
                        await desc_loc.scroll_into_view_if_needed(timeout=5_000)
                        await page.wait_for_timeout(400)
                except Exception:
                    pass

                detail = await _extract_right_panel_detail(page)
                posted = str(detail.get("posted_time") or "").strip()
                applicant_c = str(detail.get("applicant_count") or "").strip()
                apply_t = str(detail.get("apply_type") or "unknown")
                apply_merged = _linkedin_merge_list_and_panel_apply_type(job, apply_t)

                keep, freshness = await _linkedin_keep_and_freshness(
                    posted,
                    window=li_window,
                    job_url=jurl,
                    title=str(job.get("title") or ""),
                    company=str(job.get("company") or ""),
                    dedup_days=dedup_days,
                )
                row = {
                    **job,
                    "posted_time": posted,
                    "applicant_count": applicant_c,
                    "apply_type": apply_merged,
                    "freshness": freshness,
                    "source": "linkedin",
                    "job_description": str(detail.get("job_description") or "").strip(),
                }
                if not keep:
                    continue
                if not include_reposts and (
                    _linkedin_freshness_is_repost_label(freshness)
                    or "reposted" in (posted or "").lower()
                ):
                    continue

                freshness_pass_count += 1
                filtered = _filter_linkedin_apply_preference([row], app_cfg)
                if not filtered:
                    continue
                out = filtered[0]
                out["freshness"] = freshness
                if await _linkedin_try_title_company_dedup(out, tc_reg, status_callback):
                    continue
                collected.append(out)
            finally:
                if sr_collect:
                    await _linkedin_return_to_search_results_list(page, list_page_url)

        if len(urls_new) > 0 and freshness_pass_count == 0:
            consecutive_stale_pages += 1
        else:
            consecutive_stale_pages = 0

        added_this_page = len(collected) - before_run_total
        await _notify_status(
            status_callback,
            f"LinkedIn page {page_idx} done: +{added_this_page} added this page "
            f"(run total {len(collected)} jobs).",
        )

        return False, freshness_pass_count

    stop_all = False
    try:
        if use_pagination:
            for page_idx in range(1, LINKEDIN_MAX_PAGES + 1):
                if stop_all or len(collected) >= LINKEDIN_TARGET_JOBS:
                    break
                abort, _ = await process_jobs_on_current_page(page_idx)
                if abort:
                    stop_all = True
                    break
                if consecutive_stale_pages >= CONSECUTIVE_STALE_PAGES:
                    await _notify_status(
                        status_callback,
                        f"LinkedIn: stopping — {CONSECUTIVE_STALE_PAGES} consecutive pages "
                        "with no jobs passing freshness.",
                    )
                    break
                if page_idx < LINKEDIN_MAX_PAGES:
                    if "search-results" in (url or "").lower():
                        next_start = page_idx * LINKEDIN_SEARCH_RESULTS_PAGE_STRIDE
                        next_url = _linkedin_search_results_url_with_start(url, next_start)
                        logger.info(
                            "LinkedIn search-results: direct pagination goto start=%s",
                            next_start,
                        )
                        try:
                            await page.goto(
                                next_url,
                                wait_until="domcontentloaded",
                                timeout=90_000,
                            )
                            await _wait_after_navigation(page)
                        except Exception as e:
                            logger.warning(
                                "LinkedIn search-results goto failed start=%s: %s",
                                next_start,
                                e,
                            )
                            await _notify_status(
                                status_callback,
                                f"LinkedIn: could not load results at start={next_start}.",
                            )
                            break
                        await asyncio.sleep(_POST_PAGE_NAV_SLEEP_SEC)
                    else:
                        if not await _click_next_jobs_page(page, page_idx + 1):
                            await _notify_status(
                                status_callback,
                                "LinkedIn: no further pages (or next disabled).",
                            )
                            break
                        await asyncio.sleep(_POST_PAGE_NAV_SLEEP_SEC)
                        try:
                            await _linkedin_wait_for_job_cards(page, timeout=20_000)
                        except PlaywrightTimeoutError:
                            logger.debug("job cards after pagination wait timeout")
        else:
            abort, _ = await process_jobs_on_current_page(1)
            if abort:
                stop_all = True

        await _notify_status(
            status_callback,
            f"LinkedIn: {len(collected)} jobs for {role} / {loc}.",
        )
        return collected
    except Exception as e:
        if collected and _linkedin_playwright_disconnect(e):
            logger.warning(
                "LinkedIn: %s mid-scrape for %s / %s; returning %s jobs already collected",
                type(e).__name__,
                role,
                loc,
                len(collected),
            )
            await _notify_status(
                status_callback,
                f"LinkedIn: browser session ended mid-run — saving {len(collected)} jobs "
                f"collected so far for {role} / {loc}.",
            )
            return collected
        raise


async def scrape_linkedin(
    page: Any,
    roles: list[str],
    locations: list[str],
    status_callback: Callable[..., Any] | None,
    *,
    experience: str = "any",
    employment_types: list[str] | None = None,
    app_cfg: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """
    Navigate each role×location: parse the job list HTML for titles/companies and pre-filters,
    then open each candidate and read the right panel (posted time, applicants, apply type).
    On ``/jobs/search-results/`` rows use scoped ``list_dom_index`` + trusted ``mouse.click``;
    legacy ``/jobs/search/`` uses ``/jobs/view/`` links where present. Filters by freshness afterward.
    Uses linkedin_email / linkedin_password from app_cfg when set (dashboard) to sign in.
    """
    await _ensure_linkedin_session(page, app_cfg, status_callback)
    exp = (experience or "any").strip().lower()
    jt_cfg = (
        employment_types
        if employment_types is not None
        else (app_cfg.get("linkedin_employment_types") if app_cfg else None)
    )
    combos = [(r, l) for r in roles for l in locations]
    collected: list[dict[str, Any]] = []
    linkedin_title_company_registry: dict[tuple[str, str], dict[str, Any]] = {}
    if combos:
        li_age = (
            "past week (7 days)"
            if bool(_linkedin_cfg(app_cfg).get("linkedin_posted_past_week"))
            else "last 24 hours only"
        )
        await _notify_status(
            status_callback,
            f"LinkedIn time filter: {li_age} (change under “Job age on LinkedIn” in settings).",
        )

    for i, (role, loc) in enumerate(combos):
        await _notify_status(
            status_callback,
            f"Searching LinkedIn for {role} in {loc}...",
        )
        url = _search_url(role, loc, exp, jt_cfg, app_cfg)
        try:
            jobs = await _collect_jobs_for_combo(
                page,
                url,
                role,
                loc,
                status_callback,
                app_cfg,
                linkedin_title_company_registry,
            )
            for item in jobs:
                item["search_role"] = role
                item["search_location"] = loc
            collected.extend(jobs)
            logger.info("LinkedIn %s / %s: %s jobs", role, loc, len(jobs))
        except Exception:
            logger.exception("LinkedIn scrape failed for %s / %s", role, loc)
            await _notify_status(
                status_callback,
                f"LinkedIn error for {role} / {loc} — check Chrome CDP and login.",
            )

        if i < len(combos) - 1:
            await asyncio.sleep(random.uniform(3.0, 8.0))

    return collected


async def search_linkedin(
    roles: list[str],
    locations: list[str],
    *,
    experience: str = "any",
    employment_types: list[str] | None = None,
    emit: EmitFn | None = None,
    app_cfg: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    async with playwright_browser_session(app_cfg) as session:
        page = await session.new_page()
        try:
            return await scrape_linkedin(
                page,
                roles,
                locations,
                emit,
                experience=experience,
                employment_types=employment_types,
                app_cfg=app_cfg,
            )
        finally:
            await session.close_own_pages()
