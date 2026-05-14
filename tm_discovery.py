"""
Ticketmaster Discovery API + Signup Sitemap — Verified Fan presale discovery.

Two complementary sources
--------------------------
1. TM Discovery API   — finds events that have a VF presale entry in the API.
                        Filtered by PRESALE date, not event date.
2. Signup sitemaps    — signup.ticketmaster.com/sitemap.xml and
                        signup.livenation.com/sitemap.xml list every active
                        campaign slug.  This catches artists like The Strokes
                        or LISA whose events may not surface via API keyword
                        search.

Both sources are merged and deduplicated before being returned to callers.
"""

import re
import time
import logging
import requests
from datetime import datetime, timezone, timedelta
from xml.etree import ElementTree as ET

from utils import SIGNUP_DOMAINS, HEADERS, artist_to_slug, signup_url_candidates

logger = logging.getLogger(__name__)

TM_API_BASE = "https://app.ticketmaster.com/discovery/v2"
MAX_PAGES   = 5

# Keywords that identify a Verified Fan *registration* presale entry in the API
VF_KEYWORDS = (
    "verified fan",
    "verified fan registration",
    "vf registration",
    "fan presale registration",
    "verified",
)

# Event-date search windows (start_offset_days, end_offset_days) relative to now.
# Smaller 30-day chunks so the 5-page (1 000 event) API cap applies per window
# without cutting off events in crowded date ranges.
EVENT_CHUNKS = [
    (-90, -60),
    (-60, -30),
    (-30,   0),
    (  0,  30),
    ( 30,  60),
    ( 60,  90),
    ( 90, 180),
    (180, 365),
]

# Sitemap paths to check on each signup domain
SITEMAP_URLS = [
    ("https://signup.ticketmaster.com/sitemap.xml", "ticketmaster"),
    ("https://signup.livenation.com/sitemap.xml",   "livenation"),
]

# URL segments that are navigation/static pages, not campaign slugs
_SKIP_SLUGS = {"", "index", "home", "faq", "terms", "privacy", "about",
               "help", "contact", "accessibility"}


# ── Presale keyword matching ──────────────────────────────────────────────────

def is_verified_fan_presale(presale: dict) -> bool:
    name = (presale.get("name") or "").lower()
    desc = (presale.get("description") or "").lower()
    url  = (presale.get("url") or "").lower()
    if any(d in url for d in SIGNUP_DOMAINS):
        return True
    combined = f"{name} {desc}"
    return any(kw in combined for kw in VF_KEYWORDS)


def signup_url_from_api(presale: dict) -> str | None:
    url = (presale.get("url") or "").lower()
    return url if any(d in url for d in SIGNUP_DOMAINS) else None


# ── TM Discovery API ──────────────────────────────────────────────────────────

def _fetch_page(api_key: str, page: int, start_dt: datetime,
                end_dt: datetime, size: int = 200) -> dict:
    params = {
        "apikey":             api_key,
        "size":               size,
        "page":               page,
        "sort":               "date,asc",
        "classificationName": "Music",
        "startDateTime":      start_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "endDateTime":        end_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "countryCode":        "US",
    }
    resp = requests.get(f"{TM_API_BASE}/events.json", params=params, timeout=15)
    resp.raise_for_status()
    return resp.json()


def _scan_chunk(api_key: str, start_dt: datetime, end_dt: datetime) -> list[dict]:
    found: dict[str, dict] = {}
    page = 0
    total_pages = 1

    while page < total_pages:
        try:
            data = _fetch_page(api_key, page, start_dt, end_dt)
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 400:
                logger.info("Pagination cap hit at page %d — stopping chunk.", page)
            else:
                logger.error("TM API error page %d: %s", page, e)
            break

        page_info   = data.get("page", {})
        total_pages = min(page_info.get("totalPages", 1), MAX_PAGES)
        events      = data.get("_embedded", {}).get("events", [])
        logger.debug("Chunk page %d/%d — %d events", page + 1, total_pages, len(events))

        for event in events:
            for presale in (event.get("sales", {}).get("presales") or []):
                if not is_verified_fan_presale(presale):
                    continue

                end_str = presale.get("endDateTime")
                if not end_str:
                    continue
                try:
                    end_dt_p = datetime.fromisoformat(end_str.replace("Z", "+00:00"))
                except ValueError:
                    continue

                start_dt_p = None
                if presale.get("startDateTime"):
                    try:
                        start_dt_p = datetime.fromisoformat(
                            presale["startDateTime"].replace("Z", "+00:00"))
                    except ValueError:
                        pass

                attractions = event.get("_embedded", {}).get("attractions") or []
                artist = (attractions[0].get("name") if attractions
                          else event.get("name", "Unknown Artist"))

                slug       = artist_to_slug(artist)
                api_url    = signup_url_from_api(presale)
                source     = ("livenation" if (api_url and "livenation" in api_url)
                              else "ticketmaster")

                if slug not in found:
                    # presale.startDateTime = when the presale SALE opens
                    #                       = the exact moment signup CLOSES
                    # presale.endDateTime   = when the presale SALE closes
                    #                       (NOT relevant to signup)
                    # We display and filter on start_dt_p so the date shown
                    # is "Signup Ends" (e.g. Apr 24 10 AM), not the sale-end
                    # date (e.g. Apr 28) which the user cannot act on.
                    signup_end = start_dt_p if start_dt_p else end_dt_p
                    found[slug] = {
                        "artist":       artist,
                        "slug":         slug,
                        "url":          api_url or "",
                        "signup_end":   signup_end,
                        "source":       source,
                    }

        page += 1
        if page < total_pages:
            time.sleep(0.25)

    return list(found.values())


# ── Sitemap discovery ─────────────────────────────────────────────────────────

def _fetch_sitemap(sitemap_url: str, source: str) -> list[dict]:
    """
    Download and parse a signup-domain sitemap.
    Returns skeleton presale dicts (no dates — those come from the scraper).
    """
    try:
        resp = requests.get(sitemap_url, headers=HEADERS, timeout=10)
    except requests.RequestException as e:
        logger.debug("Sitemap fetch failed %s: %s", sitemap_url, e)
        return []

    if resp.status_code != 200:
        logger.debug("Sitemap %s returned %d", sitemap_url, resp.status_code)
        return []

    try:
        root = ET.fromstring(resp.text)
    except ET.ParseError as e:
        logger.debug("Sitemap XML parse error %s: %s", sitemap_url, e)
        return []

    ns   = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    locs = [el.text.strip() for el in root.findall(".//sm:loc", ns) if el.text]

    base   = f"https://signup.{'livenation' if source == 'livenation' else 'ticketmaster'}.com/"
    found  = []
    for url in locs:
        slug = url.replace(base, "").strip("/").split("?")[0].split("#")[0]
        if not slug or slug in _SKIP_SLUGS or "/" in slug:
            continue
        found.append({
            "artist":       slug,      # placeholder; scraper enriches from page
            "slug":         slug,
            "url":          url,
            "signup_end":   None,      # filled by scraper
            "signup_start": None,
            "source":       source,
        })

    logger.info("Sitemap %s: %d campaign slugs found", source, len(found))
    return found


def discover_from_sitemaps() -> list[dict]:
    """Combine results from both TM and LN signup sitemaps."""
    results = []
    for url, source in SITEMAP_URLS:
        results.extend(_fetch_sitemap(url, source))
    return results


# ── Combined scanner ──────────────────────────────────────────────────────────

def _scan_all(api_key: str) -> list[dict]:
    """
    Merge TM API (multi-chunk) + sitemap discovery, deduplicated by slug.
    Sitemap entries without dates are included — callers / the scraper fill them in.
    """
    now    = datetime.now(timezone.utc)
    merged: dict[str, dict] = {}

    # 1. TM API chunks
    for start_off, end_off in EVENT_CHUNKS:
        chunk_start = now + timedelta(days=start_off)
        chunk_end   = now + timedelta(days=end_off)
        logger.info("API scan chunk %s → %s",
                    chunk_start.strftime("%Y-%m-%d"),
                    chunk_end.strftime("%Y-%m-%d"))
        for item in _scan_chunk(api_key, chunk_start, chunk_end):
            if item["slug"] not in merged:
                merged[item["slug"]] = item

    # 2. Sitemap campaigns (fills gaps the API keyword search misses)
    for item in discover_from_sitemaps():
        if item["slug"] not in merged:
            merged[item["slug"]] = item

    logger.info("Total unique VF presale candidates: %d", len(merged))
    return list(merged.values())


# ── Public API ────────────────────────────────────────────────────────────────

def find_open_presales(api_key: str) -> list[dict]:
    """
    Presales currently open for signup, or with no known end date yet
    (sitemap-only entries where the scraper will confirm open status).
    """
    now = datetime.now(timezone.utc)
    return [
        p for p in _scan_all(api_key)
        if p["signup_end"] is None or p["signup_end"] > now
    ]


def find_past_presales(api_key: str, days_back: int = 60) -> list[dict]:
    """
    Presales whose signup window closed in the past `days_back` days.
    Filtered by presale endDateTime — event date is irrelevant.

    Sitemap-only entries (signup_end = None) are also included and passed
    through to scraper.enrich_history(), which confirms the page is closed.
    This catches artists like LISA or The Strokes that the TM API doesn't
    expose with VF keyword data — they appear in the sitemap but have no
    API-sourced date.
    """
    now    = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days_back)
    result = []

    for p in _scan_all(api_key):
        slug = p["slug"]
        end  = p["signup_end"]

        if end is None:
            # Sitemap-discovered — no API date; let the scraper verify
            logger.info("  %-30s  [no API date — passing to scraper]", slug)
            result.append(p)

        elif cutoff <= end <= now:
            logger.info("  %-30s  ended %s  ✓ IN WINDOW",
                        slug, end.strftime("%Y-%m-%d %H:%M UTC"))
            result.append(p)

        else:
            logger.info("  %-30s  end=%s  ✗ outside %s→%s window",
                        slug,
                        end.strftime("%Y-%m-%d") if end else "None",
                        cutoff.strftime("%Y-%m-%d"),
                        now.strftime("%Y-%m-%d"))

    return result
