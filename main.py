"""
Verified Fan Presale Signup Checker
------------------------------------
Finds open Ticketmaster / Live Nation Verified Fan presale signups
and posts new ones to a Discord webhook.

Run modes:
  python main.py          — one-shot check
  python main.py --watch  — check every N minutes (set POLL_INTERVAL_MINUTES in .env)
"""

import os
import sys
import time
import logging
import argparse
from dotenv import load_dotenv

import tm_discovery
import scraper
import discord_notify
import tracker

load_dotenv()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("presale-checker")


def get_config() -> dict:
    cfg = {
        "tm_api_key": os.getenv("TM_API_KEY", ""),
        "discord_webhook": os.getenv(
            "DISCORD_WEBHOOK",
            "https://discord.com/api/webhooks/1497264460073537667/"
            "INfe5wv9-r3Ft9fQo6vL4zGdtFXVdmgRVc-55n6tGUIS9OEvj2WPcBVltwrLv9Eh-PC0",
        ),
        "poll_interval": int(os.getenv("POLL_INTERVAL_MINUTES", "30")),
        "verify_pages": os.getenv("VERIFY_PAGES", "true").lower() == "true",
    }
    if not cfg["tm_api_key"]:
        logger.error(
            "TM_API_KEY not set. Get a free key at https://developer.ticketmaster.com/"
        )
        sys.exit(1)
    return cfg


def run_check(cfg: dict, first_run: bool = False) -> int:
    """
    Runs one full check cycle.
    Returns number of new presales sent to Discord.
    """
    logger.info("Starting presale check...")

    # 1. Discover via Ticketmaster API
    try:
        all_presales = tm_discovery.find_open_presales(cfg["tm_api_key"])
    except Exception as e:
        logger.error("TM API discovery failed: %s", e)
        all_presales = []

    logger.info("Discovered %d open Verified Fan presales via API", len(all_presales))

    # 2. Optionally verify each signup page is actually live
    if cfg["verify_pages"] and all_presales:
        logger.info("Verifying %d signup pages...", len(all_presales))
        verified = []
        for p in all_presales:
            result = scraper.verify_and_enrich(p)
            if result:
                verified.append(result)
        logger.info("%d presales confirmed live after verification", len(verified))
        all_presales = verified

    # 3. Filter to only new ones (not yet sent)
    new_presales = tracker.filter_new(all_presales)

    # 4. Send to Discord
    sent = 0
    if first_run and all_presales:
        # On first run, send a summary of everything currently open
        logger.info("First run — sending summary of %d presales", len(all_presales))
        discord_notify.send_open_summary(cfg["discord_webhook"], all_presales)
        for p in all_presales:
            tracker.mark_sent(p["slug"], p)
        sent = len(all_presales)
    elif new_presales:
        for p in new_presales:
            success = discord_notify.send_presale(cfg["discord_webhook"], p)
            if success:
                tracker.mark_sent(p["slug"], p)
                sent += 1
            time.sleep(1)  # avoid Discord rate limits
    else:
        logger.info("No new presales to report.")

    if not all_presales and not first_run:
        logger.info("No open Verified Fan presales found this cycle.")

    return sent


def main():
    parser = argparse.ArgumentParser(description="Verified Fan Presale Checker")
    parser.add_argument(
        "--watch",
        action="store_true",
        help="Keep running and poll on an interval (POLL_INTERVAL_MINUTES)",
    )
    parser.add_argument(
        "--first-run",
        action="store_true",
        help="Force a summary send of all currently open presales",
    )
    args = parser.parse_args()

    cfg = get_config()

    if args.watch:
        interval = cfg["poll_interval"] * 60
        logger.info(
            "Watch mode: checking every %d minutes. Ctrl+C to stop.",
            cfg["poll_interval"],
        )
        first = True
        while True:
            try:
                run_check(cfg, first_run=first or args.first_run)
                first = False
            except KeyboardInterrupt:
                logger.info("Stopped.")
                break
            except Exception as e:
                logger.error("Unexpected error: %s", e, exc_info=True)
            logger.info("Next check in %d minutes...", cfg["poll_interval"])
            time.sleep(interval)
    else:
        sent = run_check(cfg, first_run=args.first_run)
        logger.info("Done. Sent %d new presale notifications.", sent)


if __name__ == "__main__":
    main()
