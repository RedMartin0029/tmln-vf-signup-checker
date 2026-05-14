"""
Verified Fan Presale Checker — Discord Bot
-------------------------------------------
Slash commands:
  /firstrun          Scan & post all currently open Verified Fan presales
  /watch start|stop  Start or stop the background polling (every N minutes)
  /history           Show Verified Fan presales from the past 60 days

Run with:
  python bot.py
"""

import asyncio
import logging
import os

import discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv

import discord_notify
import scraper
import tm_discovery
import tracker
import webserver

load_dotenv()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("presale-bot")

# ── Config ──────────────────────────────────────────────────────────────────

TM_API_KEY      = os.getenv("TM_API_KEY", "")
BOT_TOKEN       = os.getenv("DISCORD_BOT_TOKEN", "")
WEBHOOK_URL     = os.getenv("DISCORD_WEBHOOK", "")
GUILD_ID        = int(os.getenv("DISCORD_GUILD_ID", "0"))
POLL_INTERVAL   = int(os.getenv("POLL_INTERVAL_MINUTES", "30"))
VERIFY_PAGES    = os.getenv("VERIFY_PAGES", "true").lower() == "true"

if not TM_API_KEY:
    raise SystemExit("TM_API_KEY not set in .env")
if not BOT_TOKEN:
    raise SystemExit("DISCORD_BOT_TOKEN not set in .env")

# ── Bot setup ────────────────────────────────────────────────────────────────

intents = discord.Intents.default()
client  = discord.Client(intents=intents)
tree    = app_commands.CommandTree(client)
guild   = discord.Object(id=GUILD_ID) if GUILD_ID else None   # None = global commands


# ── Helpers ──────────────────────────────────────────────────────────────────

async def _run_open_scan() -> list[dict]:
    """Run the full open-presale pipeline in a thread (non-blocking)."""
    presales = await asyncio.to_thread(tm_discovery.find_open_presales, TM_API_KEY)
    if VERIFY_PAGES:
        verified = []
        for p in presales:
            result = await asyncio.to_thread(scraper.verify_and_enrich, p)
            if result:
                verified.append(result)
        presales = verified
    return presales


async def _run_history_scan(days_back: int = 60) -> list[dict]:
    """
    Run the history pipeline in a thread (non-blocking).
    Uses enrich_history so closed/expired pages still appear — we just need
    the page to exist, not to still be accepting signups.
    """
    presales = await asyncio.to_thread(tm_discovery.find_past_presales, TM_API_KEY, days_back)
    enriched = []
    for p in presales:
        result = await asyncio.to_thread(scraper.enrich_history, p)
        if result:
            enriched.append(result)
    return enriched


def _to_discord_embeds(embed_dicts: list[dict]) -> list[discord.Embed]:
    """Convert plain-dict embeds (from discord_notify) into discord.Embed objects."""
    return [discord.Embed.from_dict(e) for e in embed_dicts]


async def _send_in_batches(target, embeds: list[discord.Embed], batch_size: int = 10):
    """
    Send embeds in batches of up to 10 (Discord's per-message limit).
    `target` can be an Interaction.followup or a TextChannel.
    """
    for i in range(0, len(embeds), batch_size):
        batch = embeds[i:i + batch_size]
        await target.send(embeds=batch)
        if i + batch_size < len(embeds):
            await asyncio.sleep(0.5)   # small pause between messages


# ── Background watch task ────────────────────────────────────────────────────

@tasks.loop(minutes=POLL_INTERVAL)
async def watch_task():
    logger.info("Watch tick — scanning for new presales...")
    try:
        presales     = await _run_open_scan()
        new_presales = tracker.filter_new(presales)

        for p in new_presales:
            success = discord_notify.send_presale(WEBHOOK_URL, p)
            if success:
                tracker.mark_sent(p["slug"], p)
            await asyncio.sleep(1)

        if new_presales:
            logger.info("Sent %d new presale notification(s).", len(new_presales))
        else:
            logger.info("No new presales this tick.")
    except Exception as e:
        logger.error("Watch task error: %s", e, exc_info=True)


@watch_task.before_loop
async def before_watch():
    await client.wait_until_ready()


# ── Events ───────────────────────────────────────────────────────────────────

@client.event
async def on_ready():
    try:
        synced = await tree.sync(guild=guild)
        logger.info("Synced %d slash command(s) to %s", len(synced),
                    f"guild {GUILD_ID}" if GUILD_ID else "global")
    except Exception as e:
        logger.error("Failed to sync commands: %s", e)
    logger.info("Bot online as %s (ID %s)", client.user, client.user.id)


# ── Slash commands ────────────────────────────────────────────────────────────

# /firstrun — scan and post everything open right now
@tree.command(
    name="firstrun",
    description="Scan and post all currently open Verified Fan presales",
    guild=guild,
)
async def firstrun_cmd(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)
    try:
        presales = await _run_open_scan()

        if not presales:
            await interaction.followup.send(
                embed=discord.Embed.from_dict(discord_notify.build_open_summary_embed([]))
            )
            return

        # Send summary first, then individual embeds
        summary = _to_discord_embeds([discord_notify.build_open_summary_embed(presales)])
        await interaction.followup.send(embeds=summary)

        individual = _to_discord_embeds([discord_notify.build_embed(p) for p in presales])
        await _send_in_batches(interaction.followup, individual)

        # Mark all as sent so watch mode doesn't re-notify them
        for p in presales:
            tracker.mark_sent(p["slug"], p)

        logger.info("/firstrun sent %d presale(s)", len(presales))

    except Exception as e:
        logger.error("/firstrun error: %s", e, exc_info=True)
        await interaction.followup.send(f"❌ Error running scan: `{e}`")


# /watch start|stop — control the background polling task
@tree.command(
    name="watch",
    description="Start or stop the background Verified Fan presale watcher",
    guild=guild,
)
@app_commands.describe(action="start or stop the watcher")
@app_commands.choices(action=[
    app_commands.Choice(name="start", value="start"),
    app_commands.Choice(name="stop",  value="stop"),
])
async def watch_cmd(interaction: discord.Interaction, action: str):
    if action == "start":
        if watch_task.is_running():
            await interaction.response.send_message(
                f"⚠️ Watch is already running — checking every **{POLL_INTERVAL} minutes**.",
                ephemeral=True,
            )
        else:
            watch_task.start()
            await interaction.response.send_message(
                f"✅ Watch **started**! I'll check for new Verified Fan presales every "
                f"**{POLL_INTERVAL} minutes** and post here when I find one.",
            )
            logger.info("Watch started by %s", interaction.user)

    elif action == "stop":
        if not watch_task.is_running():
            await interaction.response.send_message(
                "⚠️ Watch isn't running right now.", ephemeral=True
            )
        else:
            watch_task.cancel()
            await interaction.response.send_message("🛑 Watch **stopped**.")
            logger.info("Watch stopped by %s", interaction.user)


# /history — show what opened/closed in the past 60 days
@tree.command(
    name="history",
    description="Show Verified Fan presales that were open in the past 60 days",
    guild=guild,
)
async def history_cmd(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)
    try:
        presales = await _run_history_scan(days_back=60)
        embeds   = _to_discord_embeds(discord_notify.build_history_embeds(presales))

        # Send first embed as the followup, rest as additional messages
        await interaction.followup.send(embed=embeds[0])
        if len(embeds) > 1:
            await _send_in_batches(interaction.followup, embeds[1:])

        logger.info("/history returned %d past presale(s)", len(presales))

    except Exception as e:
        logger.error("/history error: %s", e, exc_info=True)
        await interaction.followup.send(f"❌ Error fetching history: `{e}`")


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    webserver.keep_alive()   # bind PORT so Render marks the service as healthy
    client.run(BOT_TOKEN, log_handler=None)
