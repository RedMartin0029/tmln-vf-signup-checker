"""
Shared constants and helpers used by both tm_discovery.py and scraper.py.
Kept in a separate module to avoid circular imports.
"""

import re

SIGNUP_DOMAINS = ("signup.ticketmaster.com", "signup.livenation.com")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


def artist_to_slug(name: str) -> str:
    """
    Convert an artist/tour name to its likely signup-page slug.

      "The R&B Tour"  → "therandbtour"
      "Karol G"       → "karolg"
      "The Strokes"   → "thestrokes"
      "LISA"          → "lisa"
      "Shakira"       → "shakira"
    """
    slug = name.lower()
    slug = slug.replace("&", "and")
    slug = slug.replace("+", "and")
    slug = re.sub(r"[^a-z0-9]", "", slug)
    return slug


def signup_url_candidates(artist: str) -> list[str]:
    """Return both possible signup URLs for an artist (TM first, then LN)."""
    slug = artist_to_slug(artist)
    return [
        f"https://signup.ticketmaster.com/{slug}",
        f"https://signup.livenation.com/{slug}",
    ]
