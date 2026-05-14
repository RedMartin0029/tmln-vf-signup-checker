"""
Signup-page prober and verifier.

The TM/LN signup pages are Next.js SPAs — a plain requests fetch gives us
the shell HTML, not the JS-rendered "Presale sign up has closed" banner.
We therefore use three strategies in order:

  1.  __NEXT_DATA__  — Next.js embeds page props as JSON in every initial HTML
                       response. Campaign status and dates live here.
  2.  Campaign API   — Try common Next.js API-route patterns for a JSON payload.
  3.  Text search    — Fallback for any static text that survives before JS hydration.

For open presales  → page must be confirmed open (or status unknown & 200 OK).
For history        → page just needs to exist; closed pages are shown as missed.
"""

import json as _json
import re
import logging
import requests
from datetime import datetime, timezone
from bs4 import BeautifulSoup

from utils import SIGNUP_DOMAINS, HEADERS, signup_url_candidates

logger = logging.getLogger(__name__)


# ── Low-level fetch ───────────────────────────────────────────────────────────

def _fetch(url: str) -> requests.Response | None:
    try:
        return requests.get(url, headers=HEADERS, timeout=10, allow_redirects=True)
    except requests.RequestException as e:
        logger.debug("Fetch failed %s: %s", url, e)
        return None


def _page_exists(resp: requests.Response | None) -> bool:
    if resp is None or resp.status_code != 200:
        return False
    final = resp.url.lower()
    return not any(x in final for x in ("error", "404", "notfound"))


# ── __NEXT_DATA__ helpers ─────────────────────────────────────────────────────

def _parse_nextjs_data(raw_html: str) -> dict | None:
    """Return the __NEXT_DATA__ JSON object if present in the page source."""
    m = re.search(
        r'<script[^>]*id=["\']__NEXT_DATA__["\'][^>]*>([\s\S]+?)</script>',
        raw_html, re.I,
    )
    if not m:
        return None
    try:
        return _json.loads(m.group(1))
    except (_json.JSONDecodeError, ValueError):
        return None


def _status_from_json(data: dict) -> str:
    """
    Walk a nested JSON dict looking for open/closed signals.
    Returns 'open', 'closed', or 'unknown'.
    """
    flat = _json.dumps(data).lower()

    closed_signals = (
        '"status":"closed"',        '"status": "closed"',
        '"registrationstatus":"closed"',
        '"is_active":false',        '"isactive":false',
        '"isopen":false',           '"is_open":false',
        '"closed":true',
        "sign up has closed",       "signup has closed",
        "registration is closed",   "registration has ended",
        "no longer accepting",
    )
    open_signals = (
        '"status":"open"',          '"status": "open"',
        '"registrationstatus":"open"',
        '"is_active":true',         '"isactive":true',
        '"isopen":true',            '"is_open":true',
        '"closed":false',
    )

    if any(s in flat for s in closed_signals):
        return "closed"
    if any(s in flat for s in open_signals):
        return "open"
    return "unknown"


def _date_from_json(data: dict) -> datetime | None:
    """Search a JSON structure for a registration end / close date."""
    flat = _json.dumps(data)
    pattern = (
        r'"(?:registrationEndDate|registrationEnd|signupEndDate|'
        r'endDate|closeDate|end_date|close_date|deadline)"\s*:\s*"([^"]+)"'
    )
    for m in re.finditer(pattern, flat, re.I):
        try:
            return datetime.fromisoformat(m.group(1).replace("Z", "+00:00"))
        except ValueError:
            continue
    return None


# ── Campaign API probe ────────────────────────────────────────────────────────

def _try_campaign_api(page_url: str) -> dict | None:
    """
    Attempt to call the site's own JSON API for campaign data.
    Tries common Next.js API-route patterns.
    """
    m = re.match(r"(https://signup\.[^/]+)/([^/?#]+)", page_url)
    if not m:
        return None
    base, slug = m.group(1), m.group(2)

    for endpoint in (
        f"{base}/api/campaign/{slug}",
        f"{base}/api/campaigns/{slug}",
        f"{base}/api/{slug}",
    ):
        try:
            resp = requests.get(endpoint, headers=HEADERS, timeout=5)
            if resp.status_code == 200:
                return resp.json()
        except Exception:
            pass
    return None


# ── Status + date resolution ──────────────────────────────────────────────────

def _resolve_status_and_date(resp: requests.Response) -> tuple[str, datetime | None]:
    """
    Returns (status, end_date) where status is 'open', 'closed', or 'unknown'.

    Tries in order:
      1. __NEXT_DATA__ JSON embedded in page source
      2. Campaign JSON API call
      3. Plain-text search (works when text isn't JS-injected)
    """
    html = resp.text

    # 1. __NEXT_DATA__
    nd = _parse_nextjs_data(html)
    if nd:
        status = _status_from_json(nd)
        date   = _date_from_json(nd)
        if status != "unknown":
            logger.debug("Status from __NEXT_DATA__: %s  date=%s", status, date)
            return status, date

    # 2. Campaign API
    api_data = _try_campaign_api(resp.url)
    if api_data:
        status = _status_from_json(api_data)
        date   = _date_from_json(api_data)
        if status != "unknown":
            logger.debug("Status from campaign API: %s  date=%s", status, date)
            return status, date

    # 3. Text search (fallback — may not see JS-rendered content)
    text = html.lower()
    closed_phrases = (
        "presale sign up has closed",
        "presale signup has closed",
        "sign up has closed",
        "registration is closed",
        "signup is closed",
        "registration has ended",
        "no longer accepting",
        "this event has passed",
    )
    if any(p in text for p in closed_phrases):
        return "closed", None

    return "unknown", None


def _is_open(resp: requests.Response) -> bool:
    """
    Returns True if the page is confirmed open, or if we cannot determine
    status (conservative — don't hide a valid signup).
    Returns False only when we have a positive closed signal.
    """
    status, _ = _resolve_status_and_date(resp)
    if status == "closed":
        return False
    if status == "unknown":
        logger.warning(
            "Cannot determine open/closed for %s — page is likely fully "
            "JS-rendered; treating as open.", resp.url
        )
    return True  # 'open' or 'unknown' → include


def _is_closed(resp: requests.Response) -> bool:
    """Explicit closed check used by enrich_history."""
    status, _ = _resolve_status_and_date(resp)
    return status == "closed"


# ── End-date extraction ───────────────────────────────────────────────────────

def _extract_end_date(soup: BeautifulSoup, raw_html: str) -> datetime | None:
    """
    Try to pull the real registration close date from the page.
    Checks __NEXT_DATA__ first (most accurate), then HTML patterns.
    """
    nd = _parse_nextjs_data(raw_html)
    if nd:
        dt = _date_from_json(nd)
        if dt:
            return dt

    iso_pat = (
        r'"(?:endDate|closeDate|registrationEnd|end_date|close_date|deadline)"'
        r'\s*:\s*"([^"]+)"'
    )
    for m in re.findall(iso_pat, raw_html, re.I):
        try:
            return datetime.fromisoformat(m.replace("Z", "+00:00"))
        except ValueError:
            continue

    text = soup.get_text(" ", strip=True)
    m = re.search(
        r"(?:ends?|closes?|deadline|register by)[:\s]+([A-Z][a-z]+ \d{1,2},?\s+\d{4})",
        text, re.I,
    )
    if m:
        try:
            return datetime.strptime(m.group(1).strip(","), "%B %d %Y").replace(
                tzinfo=timezone.utc
            )
        except ValueError:
            pass
    return None


# ── Artist extraction ─────────────────────────────────────────────────────────

def _extract_artist(soup: BeautifulSoup) -> str | None:
    og = soup.find("meta", property="og:title")
    if og and og.get("content"):
        title = og["content"]
        for s in (" | Ticketmaster", " | Live Nation", " Verified Fan", " Presale"):
            title = title.replace(s, "").strip()
        return title or None

    title_tag = soup.find("title")
    if title_tag:
        title = title_tag.get_text(strip=True)
        for s in (" | Ticketmaster", " | Live Nation", " Verified Fan", " Presale"):
            title = title.replace(s, "").strip()
        return title or None

    h1 = soup.find("h1")
    return h1.get_text(strip=True) if h1 else None


def _source_from_url(url: str) -> str:
    return "livenation" if "livenation" in url.lower() else "ticketmaster"


# ── Signup URL resolution ─────────────────────────────────────────────────────

def probe_signup_url(presale: dict) -> str | None:
    """
    Find the actual signup URL for a presale.
    Uses the API URL if it's already a signup domain, otherwise probes both domains.
    Returns the first URL that gives a real 200 response.
    """
    existing = presale.get("url", "")
    if any(d in existing for d in SIGNUP_DOMAINS):
        return existing

    artist = presale.get("artist", "")
    if not artist:
        return None

    for url in signup_url_candidates(artist):
        resp = _fetch(url)
        if _page_exists(resp):
            logger.debug("Found signup page: %s", url)
            return url
    return None


# ── Public enrichment functions ───────────────────────────────────────────────

def verify_and_enrich(presale: dict) -> dict | None:
    """
    OPEN presales: confirm the signup is currently active and enrich metadata.
    Returns None if page is unreachable, closed, or confirmed finished.
    """
    slug = presale.get("slug", presale.get("artist", "?"))

    url = probe_signup_url(presale)
    if not url:
        logger.info("  %-30s  no signup page found", slug)
        return None

    resp = _fetch(url)
    if not _page_exists(resp):
        logger.info("  %-30s  page does not exist", slug)
        return None

    if not _is_open(resp):
        logger.info("  %-30s  confirmed CLOSED — skipping for open list", slug)
        return None

    soup   = BeautifulSoup(resp.text, "html.parser")
    end_dt = _extract_end_date(soup, resp.text)
    artist = _extract_artist(soup)

    presale["url"]    = url
    presale["source"] = _source_from_url(url)
    if artist:
        presale["artist"] = artist
    # Prefer the date scraped from the actual page over the TM API date
    if end_dt:
        presale["signup_end"] = end_dt

    logger.info("  %-30s  OPEN ✓  ends %s", slug,
                presale["signup_end"].strftime("%Y-%m-%d %H:%M UTC")
                if presale.get("signup_end") else "unknown")
    return presale


def enrich_history(presale: dict) -> dict | None:
    """
    HISTORY presales: page just needs to exist and be closed.
    Returns None only if the page is gone entirely or is still open.
    """
    slug = presale.get("slug", presale.get("artist", "?"))

    url = probe_signup_url(presale)
    if not url:
        logger.info("  %-30s  no signup page found — skipping", slug)
        return None

    resp = _fetch(url)
    if not _page_exists(resp):
        logger.info("  %-30s  page does not exist (404/redirect) — skipping", slug)
        return None

    if _is_open(resp):
        logger.info("  %-30s  page is still OPEN — not a history entry", slug)
        return None

    logger.info("  %-30s  confirmed CLOSED ✓  %s", slug, url)

    presale["url"]    = url
    presale["source"] = _source_from_url(url)

    try:
        soup   = BeautifulSoup(resp.text, "html.parser")
        artist = _extract_artist(soup)
        if artist:
            presale["artist"] = artist
        # Try to get the real close date from the page
        end_dt = _extract_end_date(soup, resp.text)
        if end_dt and not presale.get("signup_end"):
            presale["signup_end"] = end_dt
    except Exception:
        pass

    return presale
