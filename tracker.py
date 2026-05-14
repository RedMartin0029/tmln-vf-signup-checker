"""
Tracks which presale slugs have already been sent to Discord.
Uses a local JSON file so duplicates are avoided across runs.
"""

import json
import logging
from pathlib import Path
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

TRACKER_FILE = Path(__file__).parent / "seen_presales.json"


def _load() -> dict:
    if TRACKER_FILE.exists():
        try:
            return json.loads(TRACKER_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def _save(data: dict) -> None:
    TRACKER_FILE.write_text(
        json.dumps(data, indent=2, default=str), encoding="utf-8"
    )


def is_new(slug: str) -> bool:
    """Return True if this slug hasn't been notified yet."""
    return slug not in _load()


def mark_sent(slug: str, presale: dict) -> None:
    """Record that this slug was sent to Discord."""
    data = _load()
    data[slug] = {
        "artist": presale.get("artist"),
        "url": presale.get("url"),
        "sent_at": datetime.now(timezone.utc).isoformat(),
        "signup_end": str(presale.get("signup_end", "")),
    }
    _save(data)
    logger.debug("Marked %s as sent", slug)


def filter_new(presales: list[dict]) -> list[dict]:
    """Return only presales that haven't been sent yet."""
    seen = _load()
    new = [p for p in presales if p.get("slug") not in seen]
    logger.info("%d new presales out of %d found", len(new), len(presales))
    return new


def prune_expired(presales: list[dict]) -> None:
    """Remove expired slugs from tracker so they can re-alert if they reopen."""
    now = datetime.now(timezone.utc)
    data = _load()
    removed = 0
    for p in presales:
        slug = p.get("slug")
        end = p.get("signup_end")
        if slug and end and isinstance(end, datetime) and end < now:
            data.pop(slug, None)
            removed += 1
    if removed:
        _save(data)
        logger.info("Pruned %d expired presales from tracker", removed)
