"""
Discord webhook sender and embed builder for presale signup notifications.
Used by both main.py (webhook-only) and bot.py (slash command responses).
"""

import logging
import requests
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

EMBED_COLOR_OPEN    = 0x006CDF   # Ticketmaster blue  — open/current presales
EMBED_COLOR_HISTORY = 0x888888   # Grey               — past/closed presales
EMBED_COLOR_NONE    = 0xAA0000   # Red                — nothing found

_EASTERN = ZoneInfo("America/New_York")


def format_end_date(dt: datetime | None) -> str:
    if dt is None:
        return "Unknown"
    eastern = dt.astimezone(_EASTERN)
    # dst() returns a non-zero timedelta when daylight saving is active
    abbr = "EDT" if eastern.dst() else "EST"
    return eastern.strftime(f"%b %d, %Y %I:%M %p") + f" {abbr}"


def format_date_only(dt: datetime | None) -> str:
    if dt is None:
        return "Unknown"
    return dt.astimezone(_EASTERN).strftime("%b %d, %Y")


def source_label(source: str) -> str:
    return "Live Nation" if source == "livenation" else "Ticketmaster"


def source_icon(source: str) -> str:
    if source == "livenation":
        return "https://www.livenation.com/apple-touch-icon.png"
    return "https://www.ticketmaster.com/apple-touch-icon.png"


# ---------------------------------------------------------------------------
# Single presale embed (open signup)
# ---------------------------------------------------------------------------

def build_embed(presale: dict) -> dict:
    """Returns a plain dict embed — compatible with both requests and discord.Embed.from_dict()."""
    artist = presale.get("artist", "Unknown Artist")
    url    = presale.get("url", "")
    end_dt = presale.get("signup_end")
    source = presale.get("source", "ticketmaster")

    return {
        "title":       f"🎟️ {artist} — Verified Fan Presale Open",
        "description": (
            f"**{artist}** has an open Verified Fan presale registration.\n"
            f"Sign up before it closes to access presale tickets!"
        ),
        "url":   url,
        "color": EMBED_COLOR_OPEN,
        "fields": [
            {"name": "Signup Closes", "value": format_end_date(end_dt), "inline": True},
            {"name": "Platform",     "value": source_label(source),    "inline": True},
            {"name": "Signup Link",  "value": f"[Register Here]({url})", "inline": False},
        ],
        "footer":    {"text": source_label(source), "icon_url": source_icon(source)},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


# ---------------------------------------------------------------------------
# Summary embed (list of open presales — used by /firstrun)
# ---------------------------------------------------------------------------

def build_open_summary_embed(presales: list[dict]) -> dict:
    if not presales:
        return {
            "title":       "No Open Verified Fan Presales Found",
            "description": "No active Verified Fan signup pages were detected right now.",
            "color":       EMBED_COLOR_NONE,
            "timestamp":   datetime.now(timezone.utc).isoformat(),
        }

    lines = []
    for p in presales:
        artist  = p.get("artist", "Unknown")
        url     = p.get("url", "")
        end_str = format_end_date(p.get("signup_end"))
        lines.append(f"• **[{artist}]({url})** — Ends {end_str}")

    return {
        "title":       f"🎟️ {len(presales)} Open Verified Fan Presale(s)",
        "description": "\n".join(lines),
        "color":       EMBED_COLOR_OPEN,
        "timestamp":   datetime.now(timezone.utc).isoformat(),
    }


# ---------------------------------------------------------------------------
# History embed (past 60 days — used by /history)
# ---------------------------------------------------------------------------

def build_history_embeds(presales: list[dict]) -> list[dict]:
    """
    Returns a list of embed dicts covering all past presales.
    Splits into multiple embeds if there are more than 15 entries
    (to avoid Discord's 4096-char description limit).
    """
    if not presales:
        return [{
            "title":       "📭 No Past Presales Found",
            "description": "No Verified Fan signup pages were detected in the past 60 days.",
            "color":       EMBED_COLOR_NONE,
            "timestamp":   datetime.now(timezone.utc).isoformat(),
        }]

    CHUNK = 15
    embeds = []
    chunks = [presales[i:i + CHUNK] for i in range(0, len(presales), CHUNK)]

    for idx, chunk in enumerate(chunks):
        lines = []
        for p in chunk:
            artist   = p.get("artist", "Unknown")
            url      = p.get("url", "")
            date_str = format_date_only(p.get("signup_end"))
            src      = "LN" if p.get("source") == "livenation" else "TM"
            lines.append(f"• **[{artist}]({url})** [{src}] — Presale {date_str}")

        title = f"📅 Verified Fan Presales — Past 60 Days"
        if len(chunks) > 1:
            title += f" ({idx + 1}/{len(chunks)})"

        embeds.append({
            "title":       title,
            "description": "\n".join(lines),
            "color":       EMBED_COLOR_HISTORY,
            "footer":      {"text": f"{len(presales)} total presales found in the past 60 days"},
            "timestamp":   datetime.now(timezone.utc).isoformat(),
        })

    return embeds


# ---------------------------------------------------------------------------
# Webhook senders (used by main.py and the watch background task)
# ---------------------------------------------------------------------------

def send_presale(webhook_url: str, presale: dict) -> bool:
    """Send a single open presale notification via webhook. Returns True on success."""
    payload = {"embeds": [build_embed(presale)]}
    try:
        resp = requests.post(webhook_url, json=payload, timeout=10)
        if resp.status_code in (200, 204):
            logger.info("Sent Discord notification for %s", presale.get("artist"))
            return True
        logger.error("Discord webhook %d: %s", resp.status_code, resp.text[:200])
        return False
    except requests.RequestException as e:
        logger.error("Failed to send Discord notification: %s", e)
        return False


def send_open_summary(webhook_url: str, presales: list[dict]) -> bool:
    """Send a summary of all currently open presales via webhook."""
    payload = {"embeds": [build_open_summary_embed(presales)]}
    try:
        resp = requests.post(webhook_url, json=payload, timeout=10)
        return resp.status_code in (200, 204)
    except requests.RequestException as e:
        logger.error("Failed to send summary: %s", e)
        return False


def send_history(webhook_url: str, presales: list[dict]) -> bool:
    """Send history embeds via webhook (multiple messages if needed)."""
    for embed in build_history_embeds(presales):
        try:
            resp = requests.post(webhook_url, json={"embeds": [embed]}, timeout=10)
            if resp.status_code not in (200, 204):
                logger.error("Webhook history send failed: %d", resp.status_code)
                return False
        except requests.RequestException as e:
            logger.error("Failed to send history: %s", e)
            return False
    return True
