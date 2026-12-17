"""
SpotBot — the Discord bot.

Paste an Instagram reel anywhere the bot can read and it becomes a votable
"spot card" (no command needed). Votes reach a quorum → the bot offers to lock
the outing in as a Discord Scheduled Event. /plan reads the recent chat and
pitches saved spots that match the vibe.

The bot is deliberately thin: capture, cards, and votes are HTTP calls to the
admin app (:8010); recommendations come from the recommend service (:8003).
"""

import asyncio
import logging
import os
import ssl

# MUST run before importing discord/aiohttp — aiohttp builds a verified SSL context
# at import time, so the default context has to be overridden first. On TLS-
# intercepting networks the proxy CA fails OpenSSL; BOT_INSECURE_SSL=1 skips it.
if os.getenv("BOT_INSECURE_SSL") == "1":
    _orig_ssl_ctx = ssl.create_default_context

    def _insecure_ssl_ctx(*args, **kwargs):
        ctx = _orig_ssl_ctx(*args, **kwargs)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx

    ssl.create_default_context = _insecure_ssl_ctx
    ssl._create_default_https_context = _insecure_ssl_ctx

import json
import re
import time
from datetime import datetime
from datetime import time as clock_time
from pathlib import Path
from typing import Literal, Optional
from zoneinfo import ZoneInfo

import discord
import httpx
from discord import app_commands
from discord.ext import tasks

import cards
import feedback
import privacy
import setup_wizard
from tenant_auth import ENV_VAR as SIGNING_KEY_VAR
from tenant_auth import SCOPE_GUEST, SCOPE_READ, mint_token, tenant_headers

# Cards show distance from /setup's home city (#36). Looked up at call time, so
# the cache (and a test's stand-in) is always the current one.
cards.HOME_LOOKUP = lambda guild: setup_wizard.settings_for(guild)

# ── Logging setup ──────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
log = logging.getLogger("discord-bot")

logging.getLogger("discord.client").setLevel(logging.WARNING)
logging.getLogger("discord.gateway").setLevel(logging.WARNING)
logging.getLogger("discord.http").setLevel(logging.WARNING)

# ── Config ─────────────────────────────────────────────────────────────────
RECOMMEND_URL = os.getenv("RECOMMEND_URL", "http://recommend:8003")
# Reel capture → the host admin app (ingest + shared votes). In Docker the bot
# reaches the host via host.docker.internal; use localhost when run directly.
INGEST_URL = os.getenv("INGEST_URL", "http://host.docker.internal:8010")
ADMIN_URL = os.getenv("ADMIN_URL", INGEST_URL)

if os.getenv("BOT_INSECURE_SSL") == "1":
    log.warning("[ssl] cert verification disabled for the intercepting proxy (BOT_INSECURE_SSL=1)")

# ── Discord client setup ───────────────────────────────────────────────────
intents = discord.Intents.default()
intents.message_content = True   # required to read pasted links

# Never ping from message content. Venue names come from scraped captions and
# from the Add-manually / Edit modals, and they reach plain-content sends
# (/catalog, the went-there prompt, recommendation markdown) — so "@everyone"
# as a venue would ping the whole server. This default applies to every send,
# including interaction follow-ups. See docs/THREAT_MODEL.md T1.
bot = discord.Client(intents=intents, allowed_mentions=discord.AllowedMentions.none())
tree = app_commands.CommandTree(bot)

# Capture works EVERYWHERE the bot can read, by default. Config is opt-out:
#   muted        — channels where link capture is turned off
#   suggestions  — channels opted into ambient chat-context suggestions
#   tipped       — guilds that already saw the one-time first-card tip
#   weekly_digest — channels opted into the once-a-week catalog digest
CONFIG_FILE = Path(os.getenv("BOT_CONFIG_FILE", "channels.json"))   # staging: on a volume
MUTED_CHANNELS: set[int] = set()
SUGGESTION_CHANNELS: set[int] = set()
TIPPED_GUILDS: set[int] = set()
WEEKLY_DIGEST_CHANNELS: set[int] = set()

# The weekly digest posts once a week: Friday 10:00 in BOT_TZ (same zone the cards use),
# so the group sees its top spots before the weekend. The loop wakes daily at that time
# and only posts on Fridays, so a restart never double-posts.
DIGEST_WEEKDAY = 4   # Monday = 0 … Friday = 4
DIGEST_TIME = clock_time(hour=10, tzinfo=ZoneInfo(cards.BOT_TZ))


# ── Events ─────────────────────────────────────────────────────────────────

@bot.event
async def on_ready():
    log.info(f"=== Bot online: {bot.user} (ID: {bot.user.id}) ===")
    if not os.getenv(SIGNING_KEY_VAR):
        log.error(
            f"{SIGNING_KEY_VAR} is not set — every catalog call for a server or DM "
            "will be refused. Run: python scripts/ensure_signing_key.py, then restart "
            "the admin app, the recommend service and the bot."
        )

    load_config()
    cards.register_dynamic_items(bot)   # keep spot buttons alive across restarts
    # Load capture-channel settings on startup so bad pastes need no lookup.
    await asyncio.gather(*(setup_wizard.settings_for(str(guild.id)) for guild in bot.guilds))

    try:
        synced = await tree.sync()
        log.info(f"[slash] Synced {len(synced)} slash commands")
    except Exception as exc:
        log.exception(f"[slash] Failed to sync commands: {exc}")

    log.info(
        f"Capture: everywhere except {len(MUTED_CHANNELS)} muted channel(s) · "
        f"suggestions in {len(SUGGESTION_CHANNELS)} channel(s)"
    )

    if not followup_loop.is_running():
        followup_loop.start()
    if not weekly_digest_loop.is_running():
        weekly_digest_loop.start()


@tasks.loop(hours=1)
async def followup_loop():
    """The went-there loop: the morning after a locked-in event, ask the channel
    whether it happened. Two 🎉 confirmations = one official night out."""
    for guild in bot.guilds:
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(
                    f"{INGEST_URL}/api/followups",
                    params={"guild_id": str(guild.id)},
                    headers=tenant_headers(str(guild.id)),
                )
                resp.raise_for_status()
                due = resp.json().get("due", [])
        except Exception as exc:
            log.debug(f"[went] followup check skipped for {guild.id}: {exc}")
            continue
        for item in due:
            channel = bot.get_channel(int(item["channel_id"])) if item.get("channel_id") else None
            if channel is None:
                continue
            try:
                await channel.send(
                    f"🌟 So… did **{item.get('venue', 'it')}** happen? "
                    "Two of you saying yes makes it official.",
                    view=cards.build_went_view(item["id"]),
                )
                log.info(f"[went] followup asked for {item.get('venue')!r} in #{channel}")
            except Exception as exc:
                log.debug(f"[went] couldn't post followup: {exc}")


@followup_loop.before_loop
async def _wait_ready():
    await bot.wait_until_ready()


@tasks.loop(time=DIGEST_TIME)
async def weekly_digest_loop():
    """Once a week, post the catalog digest in every channel that ran
    `/weekly-digest on`. Wakes daily at DIGEST_TIME and returns unless it's Friday."""
    if datetime.now(ZoneInfo(cards.BOT_TZ)).weekday() != DIGEST_WEEKDAY:
        return
    await post_weekly_digests()


@weekly_digest_loop.before_loop
async def _wait_ready_digest():
    await bot.wait_until_ready()


async def post_weekly_digests() -> int:
    """Post the digest to each opted-in channel; returns how many were posted.
    Skips channels the bot can't see and servers with an empty catalog (no spam)."""
    posted = 0
    for channel_id in sorted(WEEKLY_DIGEST_CHANNELS):
        channel = bot.get_channel(channel_id)
        guild = getattr(channel, "guild", None)
        if channel is None or guild is None:
            continue
        try:
            text = await build_digest(str(guild.id), weekly=True)
        except Exception as exc:
            log.warning(f"[digest] weekly fetch failed for {guild.id}: {exc}")
            continue
        if text is None:
            continue
        try:
            await channel.send(text)
            posted += 1
            log.info(f"[digest] weekly digest posted in #{channel}")
        except Exception as exc:
            log.debug(f"[digest] couldn't post weekly digest: {exc}")
    return posted


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return

    content = message.content or ""
    urls = cards.extract_capture_urls(content)
    unsupported = cards.unsupported_capture_links(content)

    # ── Capture: any IG/TikTok link, anywhere we can read — unless muted here,
    # or the server picked one reels channel in /setup and this isn't it.
    if urls:
        if message.channel.id in MUTED_CHANNELS:
            return
        if not await setup_wizard.captures_here(message):
            return
        if unsupported:
            await _reply_unsupported_link(message, content)
        await handle_reel_capture(message, urls)
        return

    if unsupported:
        if message.channel.id in MUTED_CHANNELS:
            return
        # A refusal must not cause an API lookup for the channel's settings.
        if message.guild is not None:
            cached = setup_wizard._CACHE.get(str(message.guild.id))
            if cached is None:
                return
            drop = cached[1].get("drop_channel_id")
            if drop and drop not in {str(message.channel.id), str(getattr(message.channel, "parent_id", None))}:
                return
        await _reply_unsupported_link(message, content)
        return

    # A DM with no link → gentle onboarding so the user knows what to do.
    if message.guild is None:
        await message.channel.send(embed=_welcome_embed())
        return

    # Ambient suggestions (opt-in per channel): when the chat sounds like a
    # request ("we want tacos"), pitch matching saved spots in a thread.
    if message.channel.id in SUGGESTION_CHANNELS:
        try:
            data = await call_recommend(
                message.channel.id, message.content, "auto", cards.guild_key(message)
            )
            if not data.get("suppressed") and data.get("recommendations"):
                thread = await message.create_thread(name="Spot suggestions")
                await thread.send(data["markdown"])
        except Exception as exc:
            log.debug(f"[recommend] auto-suggest skipped: {exc}")


async def _reply_unsupported_link(message: discord.Message, content: str) -> None:
    reply = cards.SHORT_LINK_REPLY if cards.shortened_links(content) else cards.UNSUPPORTED_LINK_REPLY
    await message.reply(reply, mention_author=False)


# ── Reel capture ─────────────────────────────────────────────────────────────

async def handle_reel_capture(message: discord.Message, urls: list[str]):
    """Paste-and-go with visible progress: a status reply that updates through
    the capture, cards on success, and Retry / Add-manually on failure.

    Timed from the moment the bot sees the paste to the moment the card (or the
    failure message) is up, and reported afterwards — time-to-card (#18)."""
    started = time.monotonic()
    outcome = "error"
    try:
        outcome = await _capture(message, urls)
    finally:
        await cards.report_time_to_card(
            cards.guild_key(message), time.monotonic() - started, outcome, len(urls)
        )


async def _capture(message: discord.Message, urls: list[str]) -> str:
    """Run one paste; returns "card", "no_card" or "error" for the timing."""
    await _add_reaction(message, "⏳")
    noun = "that reel" if len(urls) == 1 else f"those {len(urls)} links"
    status = await message.reply(
        f"🔎 Reading {noun} — caption, audio, and location. Takes ~30s…",
        mention_author=False,
    )

    async def progress(text: str) -> None:
        # Stage updates from the job queue (INGEST_ASYNC=1); a failed edit is
        # cosmetic, the capture itself is unaffected.
        try:
            await status.edit(content=text)
        except Exception:
            pass

    try:
        data = await cards.capture_urls(
            urls,
            cards.guild_key(message),
            str(message.author.id),
            progress=progress,
        )
    except (
        cards.CaptureQueueFull,
        cards.CaptureRateLimited,
        cards.CaptureLost,
        cards.CapturePollingFailed,
    ) as exc:
        if isinstance(exc, cards.CaptureLost):
            log.warning(
                "[capture] job missing after restart; enable JOB_STORE=sqlite "
                "to preserve capture jobs"
            )
        else:
            log.warning(f"[capture] job unavailable: {exc}")
        await _swap_reaction(message, "⏳", "⚠️")
        await status.edit(
            content=f"⚠️ {exc}",
            view=cards.build_failure_view(urls[0] if len(urls) == 1 else None),
        )
        return "error"
    except cards.CaptureFailed as exc:
        log.warning(f"[capture] job failed: {exc}")      # the detail is for the operator
        await _swap_reaction(message, "⏳", "⚠️")
        await status.edit(
            content=("😵 That capture broke on our side. "
                     + ("Tap Retry — if" if len(urls) == 1 else "Paste it again later — if")
                     + " it keeps happening, tell us with `/feedback bug`."),
            view=cards.build_failure_view(urls[0] if len(urls) == 1 else None),
        )
        return "error"
    except Exception as exc:
        log.warning(f"[capture] ingest failed (is the admin app running?): {exc}")
        await _swap_reaction(message, "⏳", "⚠️")
        await status.edit(
            content="⚠️ SpotBot's catalog isn't answering right now — try again in a minute.",
            view=cards.build_failure_view(urls[0] if len(urls) == 1 else None),
        )
        return "error"

    await _render_capture(message, status, urls, data)
    return "card" if data.get("events") else "no_card"


async def _render_capture(message: discord.Message, status: discord.Message, urls: list[str], data: dict):
    """Turn a capture result into cards (or the failure view). The result shape is
    the same whether it came back from /api/ingest or a finished /api/jobs job."""
    events = data.get("events", [])
    gists, missed = cards.split_gists(data.get("failures") or [])
    await _swap_reaction(message, "⏳", "✅" if events else (cards.NOT_A_PLACE if gists else "⚠️"))

    if not events and gists:
        # Read fine, just not a place: say what each reel is about instead of "it failed".
        sharer = message.author.display_name
        first, rest = gists[0], gists[1:]
        await status.edit(content=None, embed=cards.build_gist_embed(first["gist"], first["url"], sharer=sharer),
                          view=cards.build_gist_view(first["gist"]))
        for found in rest:
            await message.reply(embed=cards.build_gist_embed(found["gist"], found["url"], sharer=sharer),
                                view=cards.build_gist_view(found["gist"]), mention_author=False)
        if missed:
            # Same way out as an all-failed paste: Retry / Add manually.
            await message.reply(f"⚠️ {len(missed)} of {len(urls)} links didn't work:\n"
                                + cards.failure_lines(missed)
                                + "\n-# Paste those again later, or add them yourself.",
                                view=cards.build_failure_view(missed[0]["url"] if len(missed) == 1 else None),
                                mention_author=False)
        return

    if not events:
        await status.edit(
            content=cards.failure_message(data, single=len(urls) == 1),
            view=cards.build_failure_view(urls[0] if len(urls) == 1 else None),
        )
        return

    sharer = message.author.display_name
    if len(events) > 3:   # a big paste → one tidy summary instead of N cards
        await status.edit(content=None, embed=_summary_embed(events, sharer))
    else:
        home = await cards.home_for(cards.guild_key(message))    # distance on the card (#36)
        first, rest = events[0], events[1:]
        first["sharer"] = sharer
        first["already"] = not first.get("new", True)
        # The status message *becomes* the first card — progress turns into payoff.
        await status.edit(
            content=None,
            embed=cards.build_spot_embed(first, home),
            view=cards.build_spot_view(first["id"], int(first.get("votes", 0))),
        )
        for event in rest:
            event["sharer"] = sharer
            event["already"] = not event.get("new", True)
            await message.reply(
                embed=cards.build_spot_embed(event, home),
                view=cards.build_spot_view(event["id"], int(event.get("votes", 0))),
                mention_author=False,
            )

    # Some links worked and some didn't: say which, rather than nothing (#19). Not-a-place
    # reels are listed by title; they're under 💭 in /catalog.
    if gists or missed:
        try:
            await message.reply(
                f"⚠️ {len(gists) + len(missed)} of {len(urls)} links didn't make a spot:\n"
                + cards.failure_lines(gists + missed)
                + ("\n-# Paste those again later, or add them yourself." if missed else ""),
                mention_author=False,
            )
        except Exception:
            pass

    await _maybe_first_card_tip(message)


async def _maybe_first_card_tip(message: discord.Message):
    """One sentence, once per server, right when it's most relevant."""
    guild = message.guild
    if guild is None or guild.id in TIPPED_GUILDS:
        return
    TIPPED_GUILDS.add(guild.id)
    save_config()
    try:
        await message.channel.send(
            f"💡 **First spot saved!** Anyone can tap 👍 — at {cards.QUORUM} the bot offers to "
            f"put it on the server calendar. When you've saved a few, try `/plan`."
        )
    except Exception:
        pass


async def _add_reaction(message: discord.Message, emoji: str):
    try:
        await message.add_reaction(emoji)
    except Exception:
        pass


async def _swap_reaction(message: discord.Message, old: str, new: str):
    try:
        await message.remove_reaction(old, bot.user)
    except Exception:
        pass
    await _add_reaction(message, new)


def _summary_embed(events: list[dict], sharer: str) -> discord.Embed:
    embed = discord.Embed(title=f"✅ Added {len(events)} spots", color=0x3FB950)
    lines = []
    for event in events[:10]:
        tag = "" if event.get("new", True) else " · already saved"
        lines.append(f"{cards.emoji_for(event.get('category'))} **{event.get('venue')}**{tag}")
    embed.description = "\n".join(lines)
    embed.set_footer(text=f"shared by {sharer} · vote on each with /catalog")
    return embed


def _welcome_embed() -> discord.Embed:
    return discord.Embed(
        title="👋 Drop a reel, get a spot",
        description=(
            "Paste any Instagram reel or post link — here or in any server channel "
            "I can read. No commands needed.\n"
            "I'll catalog the venue and post a card your friends can 👍 to vote up."
        ),
        color=0x6EA8FE,
    )


# ── Slash Commands ─────────────────────────────────────────────────────────

@tree.command(name="setup", description="Pick the reels channel and home city, or see how SpotBot works")
async def setup_command(interaction: discord.Interaction):
    """Everyone sees how it works and the current settings; someone with Manage
    Server also gets the wizard (Track C #8)."""
    if interaction.guild is None:
        await interaction.response.send_message(
            "In DMs there's nothing to set up — just paste a reel link here.", ephemeral=True
        )
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    gid = str(interaction.guild.id)
    settings = await setup_wizard.settings_for(gid, fresh=True)
    can_manage = bool(getattr(interaction.permissions, "manage_guild", False))
    here = ("🔇 capture muted" if interaction.channel_id in MUTED_CHANNELS else "🎬 capturing links") + (
        " · 💬 ambient suggestions on" if interaction.channel_id in SUGGESTION_CHANNELS else ""
    )
    if not can_manage or settings is None:
        await interaction.followup.send(
            embed=setup_wizard.overview_embed(settings, can_manage=can_manage, here=here),
            ephemeral=True,
        )
        return
    wizard = setup_wizard.SetupWizard(gid, settings)
    wizard.message = await interaction.followup.send(
        embed=wizard.embed(), view=wizard, ephemeral=True, wait=True
    )


@tree.command(name="privacy", description="What SpotBot keeps about this server — and deleting it")
async def privacy_command(interaction: discord.Interaction):
    """Everyone sees what's kept; Manage Server (or you, for your DM stash) can delete it (#21)."""
    guild = interaction.guild
    can_delete = guild is None or bool(getattr(interaction.permissions, "manage_guild", False))
    embed = privacy.privacy_embed(in_server=guild is not None, can_delete=can_delete)
    if not can_delete:
        await interaction.response.send_message(embed=embed, ephemeral=True)
        return

    gid = cards.guild_key(interaction)

    async def forget_locally() -> None:
        _forget_local_config(guild)
        setup_wizard._CACHE.pop(gid, None)
        _AREA_CACHE.pop(gid, None)

    view = privacy.PrivacyView(
        gid, guild.name if guild is not None else privacy.DM_CONFIRM_WORD, forget_locally
    )
    await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
    try:
        view.message = await interaction.original_response()
    except Exception:
        pass


def _forget_local_config(guild) -> None:
    """The bot's own file names this server's channels (mute / suggestions /
    weekly digest) and
    whether it saw the first-card tip; drop those too."""
    if guild is None:
        return
    channel_ids = {c.id for c in getattr(guild, "channels", [])} | {
        t.id for t in getattr(guild, "threads", [])
    }
    MUTED_CHANNELS.difference_update(channel_ids)
    SUGGESTION_CHANNELS.difference_update(channel_ids)
    WEEKLY_DIGEST_CHANNELS.difference_update(channel_ids)
    TIPPED_GUILDS.discard(guild.id)
    save_config()
    log.info(f"[privacy] forgot local settings for server {guild.id}")


@tree.command(name="feedback", description="Report a bug or share an idea with the SpotBot team")
@app_commands.describe(kind="A bug, or an idea?")
async def feedback_command(interaction: discord.Interaction, kind: Literal["bug", "idea"]):
    await interaction.response.send_modal(feedback.FeedbackModal(cards.guild_key(interaction), kind))


@tree.command(name="survey", description="The 2-minute usability survey (for study participants)")
@app_commands.describe(participant="The code the researcher gave you, e.g. P3 (optional)")
async def survey_command(interaction: discord.Interaction, participant: Optional[str] = None):
    code = (participant or "").strip()
    if code and not re.fullmatch(r"[A-Za-z0-9_-]{1,16}", code):   # the API's own rule
        await interaction.response.send_message(
            "That participant code doesn't look right — use the short code you were given, "
            "like `P3`.", ephemeral=True
        )
        return
    view = feedback.SurveyView(cards.guild_key(interaction), code)
    await interaction.response.send_message(embed=view.embed(), view=view, ephemeral=True)
    try:
        view.message = await interaction.original_response()
    except Exception:
        pass


@bot.event
async def on_guild_join(guild: discord.Guild):
    """One welcome in the server's system channel, pointing at paste-and-go and /setup."""
    await setup_wizard.settings_for(str(guild.id))
    channel = guild.system_channel
    if channel is None or not channel.permissions_for(guild.me).send_messages:
        return
    try:
        await channel.send(embed=setup_wizard.join_embed())
    except Exception as exc:
        log.debug(f"[setup] couldn't post the welcome in {guild.id}: {exc}")


@tree.command(name="mute", description="Toggle reel capture in this channel")
@app_commands.default_permissions(manage_channels=True)
async def mute_command(interaction: discord.Interaction):
    channel_id = interaction.channel_id
    if channel_id in MUTED_CHANNELS:
        MUTED_CHANNELS.discard(channel_id)
        msg = "🎬 Capture is back on — pasted reels become cards here again."
    else:
        MUTED_CHANNELS.add(channel_id)
        msg = "🔇 Capture muted here — I'll ignore pasted links in this channel."
    save_config()
    log.info(f"[config] mute toggled for channel {channel_id}")
    await interaction.response.send_message(msg)


@tree.command(name="suggestions", description="Toggle automatic spot suggestions in this channel")
@app_commands.default_permissions(manage_channels=True)
async def suggestions_command(interaction: discord.Interaction, state: Literal["on", "off"]):
    if state == "on":
        SUGGESTION_CHANNELS.add(interaction.channel_id)
        msg = "✅ I'll suggest saved spots in a thread when the chat sounds like a plan."
    else:
        SUGGESTION_CHANNELS.discard(interaction.channel_id)
        msg = "🛑 Automatic suggestions off in this channel."
    save_config()
    log.info(f"[config] suggestions {state!r} for channel {interaction.channel_id}")
    await interaction.response.send_message(msg)


@tree.command(
    name="events",
    description="Find saved spots matching a vibe (e.g. 'late night tacos')",
)
@app_commands.describe(vibe="What are you in the mood for?")
async def events_command(interaction: discord.Interaction, vibe: str):
    await interaction.response.defer(thinking=True)
    try:
        data = await call_recommend(
            interaction.channel_id, vibe, "command", cards.guild_key(interaction)
        )
        await interaction.followup.send(data.get("markdown") or "No matches found.")
    except Exception as exc:
        log.warning(f"[recommend] /events failed: {exc}")
        await interaction.followup.send(
            "⚠️ Couldn't reach the recommendation service right now."
        )


@tree.command(name="help", description="How to save spots with the bot")
async def help_command(interaction: discord.Interaction):
    await interaction.response.send_message(embed=_welcome_embed(), ephemeral=True)


@tree.command(name="catalog", description="Show the top-voted spots in the catalog")
async def catalog_command(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                f"{INGEST_URL}/api/events",
                params={"guild_id": cards.guild_key(interaction)},
                headers=tenant_headers(cards.guild_key(interaction)),
            )
            resp.raise_for_status()
            events = resp.json().get("events", [])
    except Exception as exc:
        log.warning(f"[catalog] fetch failed: {exc}")
        await interaction.followup.send("⚠️ Couldn't reach the catalog right now.")
        return
    gists = await _fetch_gists(cards.guild_key(interaction))
    if not events and not gists:
        await interaction.followup.send("The catalog is empty — paste a reel to start it!")
        return
    await interaction.followup.send(cards.catalog_text(events, gists))


_BROWSE_CHOICES = [
    app_commands.Choice(name="🍽️ food & drink", value="food_drink"),
    app_commands.Choice(name="🍰 cafés & dessert", value="cafe_dessert"),
    app_commands.Choice(name="🍸 nightlife", value="nightlife"),
    app_commands.Choice(name="🎶 live music", value="live_music"),
    app_commands.Choice(name="🛍️ markets & pop-ups", value="market_popup"),
    app_commands.Choice(name="🏞️ outdoors", value="outdoors"),
    app_commands.Choice(name="🤝 community", value="community"),
    app_commands.Choice(name="📍 everything", value="all"),
    app_commands.Choice(name="💭 not a place", value="not_a_place"),
]


_WHEN_CHOICES = [
    app_commands.Choice(name="📅 has a date", value="dated"),
    app_commands.Choice(name="🗓️ no date yet", value="undated"),
]

# The area autocomplete fires on every keystroke; one catalog fetch a minute is plenty.
_AREA_CACHE_S = 60.0
_AREA_CACHE: dict[str, tuple[float, list[dict]]] = {}


async def _fetch_events(gid: str) -> list[dict]:
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(
            f"{INGEST_URL}/api/events", params={"guild_id": gid}, headers=tenant_headers(gid)
        )
        resp.raise_for_status()
        return resp.json().get("events", [])


async def _fetch_gists(gid: str) -> list[dict]:
    """The server's not-a-place reels; an empty list if the admin app can't say (a list
    that won't load should never break /catalog)."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                f"{INGEST_URL}/api/gists", params={"guild_id": gid}, headers=tenant_headers(gid)
            )
            resp.raise_for_status()
            return resp.json().get("gists", [])
    except Exception as exc:
        log.warning(f"[gists] fetch failed: {exc}")
        return []


def _browse_label(category, area: Optional[str], when) -> Optional[str]:
    bits = []
    if category is not None and category.value != "all":
        bits.append(category.name)
    if area and area.strip():
        bits.append(f"📍 {' '.join(area.split())[:40]}")
    if when is not None:
        bits.append(when.name)
    return " · ".join(bits) or None


@tree.command(name="browse", description="Flip through the saved spots — filter by kind, area or date")
@app_commands.describe(
    category="What kind of spots?",
    area="Only spots in this area — start typing to see this server's areas",
    when="Only spots with a date set, or only ones without",
)
@app_commands.choices(category=_BROWSE_CHOICES, when=_WHEN_CHOICES)
async def browse_command(
    interaction: discord.Interaction,
    category: app_commands.Choice[str] = None,
    area: Optional[str] = None,
    when: app_commands.Choice[str] = None,
):
    await interaction.response.defer(thinking=True)
    gid = cards.guild_key(interaction)
    if category is not None and category.value == "not_a_place":
        # Not-a-place reels have no area or date, so those filters don't apply here.
        gists = await _fetch_gists(gid)
        if not gists:
            await interaction.followup.send("No not-a-place reels saved — they show up here when "
                                            "someone pastes a reel that isn't somewhere to go.")
            return
        view = cards.GistBrowseView(gists)
        if len(gists) == 1:
            await interaction.followup.send(embed=view.embed(), view=cards.build_gist_view(gists[0]))
        else:
            view.message = await interaction.followup.send(embed=view.embed(), view=view, wait=True)
        return
    try:
        events = await _fetch_events(gid)
    except Exception as exc:
        log.warning(f"[browse] fetch failed: {exc}")
        await interaction.followup.send("⚠️ Couldn't reach the catalog right now.")
        return
    _AREA_CACHE[gid] = (time.monotonic(), events)

    shown = cards.filter_spots(
        events,
        category=category.value if category else None,
        area=area,
        dated=None if when is None else when.value == "dated",
    )
    label = _browse_label(category, area, when)
    if not shown:
        if not events:
            await interaction.followup.send("The catalog is empty — paste a reel to start it!")
        else:
            await interaction.followup.send(
                f"Nothing matches {discord.utils.escape_markdown(label or 'that')} yet — "
                "try fewer filters, or `/browse` on its own for everything."
            )
        return

    shown.sort(key=lambda e: -int(e.get("votes", 0)))
    view = cards.BrowseView(shown, label=label, of_total=len(events) if label else None)
    if view.pages == 1:
        await interaction.followup.send(embed=view.embed())
    else:
        view.message = await interaction.followup.send(
            embed=view.embed(), view=view, wait=True
        )


@browse_command.autocomplete("area")
async def _browse_area_autocomplete(interaction: discord.Interaction, current: str):
    """This server's own areas, most spots first — so nobody guesses a spelling."""
    gid = cards.guild_key(interaction)
    hit = _AREA_CACHE.get(gid)
    if hit is None or time.monotonic() - hit[0] > _AREA_CACHE_S:
        try:
            events = await _fetch_events(gid)
        except Exception:
            return []
        _AREA_CACHE[gid] = (time.monotonic(), events)
    else:
        events = hit[1]
    return [app_commands.Choice(name=a, value=a) for a in cards.area_suggestions(events, current)]


@tree.command(name="share", description="Get the link to this server's spot catalog page")
async def share_command(interaction: discord.Interaction):
    base = os.getenv("SHARE_BASE_URL", ADMIN_URL).rstrip("/")
    gid = cards.guild_key(interaction)
    try:
        # Read-only: the link can show this catalog, never change or delete it.
        token = mint_token(gid, scope=SCOPE_READ)
    except RuntimeError as exc:
        log.error(f"[share] {exc}")
        await interaction.response.send_message(
            "⚠️ Share links aren't set up on this bot yet (missing signing key).", ephemeral=True
        )
        return
    await interaction.response.send_message(
        f"🔗 This catalog, as a web page anyone can view:\n{base}/share?guild_id={gid}&t={token}\n"
        "-# Send it to friends who aren't in the server — it's read-only. Localhost "
        "links only work on the machine running SpotBot."
    )


@tree.command(name="app", description="Open SpotBot on your phone: your spots, RSVPs and polls")
async def app_command(interaction: discord.Interaction):
    """A personal link to the phone app (ADR-0008). Only you see it: it carries a guest
    token and one signed for you, so the app can add spots and vote as you, and nothing
    that needs a moderator (delete, /privacy, /setup)."""
    base = os.getenv("SHARE_BASE_URL", ADMIN_URL)
    gid = cards.guild_key(interaction)
    uid = str(interaction.user.id)
    try:
        guest, mine = mint_token(gid, scope=SCOPE_GUEST), mint_token(gid, user_id=uid)   # both links (30/14 days)
    except RuntimeError as exc:
        log.error(f"[app] {exc}")
        await interaction.response.send_message(
            "⚠️ The app isn't set up on this bot yet (missing signing key).", ephemeral=True
        )
        return
    name = getattr(interaction.user, "display_name", "") or interaction.user.name
    await interaction.response.send_message(
        f"📱 Your SpotBot app: {cards.app_link(base, gid, guest, mine, uid, name)}\n"
        "-# This link is yours — it can add spots and vote as you, so don't share it. "
        "Use \"Invite friends\" in the app to send a link anyone can RSVP from. "
        "On Android, install it from the browser menu to get SpotBot in your share sheet.",
        ephemeral=True,
    )


async def build_digest(gid: str, *, weekly: bool = False) -> Optional[str]:
    """The digest text for one catalog, or None when it's empty. Raises if the
    catalog can't be reached. Shared by /digest and the weekly loop."""
    headers = tenant_headers(gid)
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(
            f"{INGEST_URL}/api/events", params={"guild_id": gid}, headers=headers
        )
        resp.raise_for_status()
        events = resp.json().get("events", [])
        resp = await client.get(
            f"{INGEST_URL}/api/nights", params={"guild_id": gid}, headers=headers
        )
        resp.raise_for_status()
        nights = resp.json().get("nights", 0)
    if not events:
        return None

    top = sorted(events, key=lambda e: -int(e.get("votes", 0)))[:3]
    unplanned = sum(1 for e in events if e.get("schedule") != "scheduled")
    title = "Weekly digest" if weekly else "Catalog digest"
    lines = [f"🗞️ **{title}** — {len(events)} spots · 🌃 {nights} nights out"]
    for ev in top:
        lines.append(
            f"{cards.emoji_for(ev.get('category'))} **{ev.get('venue')}** · {int(ev.get('votes', 0))} 👍"
        )
    if unplanned:
        lines.append(f"-# {unplanned} spot{'s' if unplanned != 1 else ''} still waiting for a plan — `/plan` when ready")
    return "\n".join(lines)


@tree.command(name="digest", description="A quick summary of this server's catalog")
async def digest_command(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)
    try:
        text = await build_digest(cards.guild_key(interaction))
    except Exception as exc:
        log.warning(f"[digest] fetch failed: {exc}")
        await interaction.followup.send("⚠️ Couldn't reach the catalog right now.")
        return
    await interaction.followup.send(text or "The catalog is empty — paste a reel to start it!")


@tree.command(
    name="weekly-digest",
    description="Post the catalog digest in this channel once a week (Fridays)",
)
@app_commands.default_permissions(manage_channels=True)
async def weekly_digest_command(interaction: discord.Interaction, state: Literal["on", "off"]):
    if interaction.guild is None:
        await interaction.response.send_message(
            "The weekly digest works in server channels, not DMs.", ephemeral=True
        )
        return
    if state == "on":
        WEEKLY_DIGEST_CHANNELS.add(interaction.channel_id)
        msg = "🗞️ I'll post this server's top spots here every Friday morning."
    else:
        WEEKLY_DIGEST_CHANNELS.discard(interaction.channel_id)
        msg = "🛑 Weekly digest off in this channel."
    save_config()
    log.info(f"[config] weekly digest {state!r} for channel {interaction.channel_id}")
    await interaction.response.send_message(msg)


# ── Planning ─────────────────────────────────────────────────────────────────

@tree.command(
    name="plan",
    description="Read the recent chat and plan an outing together",
)
async def plan_command(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)

    # Gather the recent multi-person chat (skip the bot's own messages).
    lines: list[str] = []
    async for m in interaction.channel.history(limit=25):
        if m.author.bot or not m.content.strip():
            continue
        lines.append(f"{m.author.display_name}: {m.content.strip()}")
    lines.reverse()
    transcript = "\n".join(lines)[:4000]
    if not transcript:
        await interaction.followup.send(
            "There's not much to go on yet — chat about what you're feeling, then `/plan` again."
        )
        return

    try:
        data = await call_plan(
            interaction.channel_id,
            transcript,
            cards.guild_key(interaction),
            user_id=str(interaction.user.id),   # ML: personalise by requester's vote history
        )
    except Exception as exc:
        log.warning(f"[plan] failed: {exc}")
        await interaction.followup.send("⚠️ Couldn't reach the planner right now.")
        return

    request = data.get("request", {})
    recs = data.get("recommendations", [])

    thread = await _open_plan_thread(interaction, request)
    target = thread or interaction.channel
    await target.send(embed=_what_i_heard_embed(request))
    if not recs:
        await target.send("I couldn't find a match yet — add a vibe or widen the area, then `/plan` again.")
    else:
        home = await cards.home_for(cards.guild_key(interaction))
        for rec in recs:
            event = {
                "id": rec.get("content_hash"),
                "venue": rec.get("venue_name"),
                "category": rec.get("category"),
                "theme": rec.get("core_theme"),
                "source_url": rec.get("source_url"),
                "start_epoch": rec.get("start_epoch"),
                "end_epoch": rec.get("end_epoch"),
                "lat": rec.get("lat"),
                "lng": rec.get("lng"),
                "votes": 0,
            }
            note = None
            if rec.get("pinned"):
                note = "📌 *You mentioned this one:*"
            elif rec.get("attended"):
                note = "🌃 *You've been — and went through with it:*"
            if note:
                await target.send(note)
            await target.send(
                embed=cards.build_spot_embed(event, home),
                view=cards.build_spot_view(event["id"], 0),
            )
    if thread is not None:
        await interaction.followup.send(f"📋 I put a plan together in {thread.mention} — vote on the picks!")
    else:
        await interaction.followup.send("📋 Here's a plan — vote on the picks above!")


# ── Helpers ────────────────────────────────────────────────────────────────

async def call_recommend(channel_id: int, message: str, mode: str, guild_id: str = "") -> dict:
    """Query the recommendation service (mirrors the capture HTTP pattern)."""
    payload = {
        "channel_id": str(channel_id),
        "message": message,
        "mode": mode,
        "guild_id": guild_id,
        **await _home_fields(guild_id),
    }
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            f"{RECOMMEND_URL}/recommend", json=payload, headers=tenant_headers(guild_id)
        )
        resp.raise_for_status()
        return resp.json()


async def _home_fields(guild_id: str) -> dict:
    """The server's home city from /setup, so suggestions rank and show distance from
    it (use case 35). Empty when it isn't set or the lookup fails: ranking then uses
    relevance and votes only."""
    if not guild_id:
        return {}
    try:
        settings = await setup_wizard.settings_for(guild_id) or {}
    except Exception as exc:
        log.debug(f"[recommend] no home city for ranking: {exc}")
        return {}
    lat, lng = settings.get("home_lat"), settings.get("home_lng")
    if lat is None or lng is None:
        return {}
    return {"home_lat": lat, "home_lng": lng, "home_city": settings.get("home_city") or ""}


async def call_plan(channel_id: int, transcript: str, guild_id: str = "", user_id: str = "") -> dict:
    """Ask the recommend service to synthesize the group's request + a shortlist."""
    payload = {
        "channel_id": str(channel_id),
        "transcript": transcript,
        "guild_id": guild_id,
        "user_id": user_id,   # ML: personalise results by requester's vote history
        **await _home_fields(guild_id),
    }
    async with httpx.AsyncClient(timeout=120.0) as client:
        resp = await client.post(
            f"{RECOMMEND_URL}/plan", json=payload, headers=tenant_headers(guild_id)
        )
        resp.raise_for_status()
        return resp.json()


def _what_i_heard_embed(request: dict) -> discord.Embed:
    """The 'here's what I heard' confirmation card for /plan."""
    embed = discord.Embed(
        title="📋 Here's what I heard",
        description="Vote on the picks below — or keep chatting and `/plan` again to refine.",
        color=0x6EA8FE,
    )
    fields = [
        ("🍽️ vibe", request.get("vibe")),
        ("📍 area", request.get("area")),
        ("🧭 midpoint of", request.get("midpoint_of")),
        ("📍 near", request.get("near")),
        ("💸 budget", request.get("budget")),
        ("🕗 when", request.get("time")),
    ]
    shown = False
    for name, val in fields:
        if val:
            embed.add_field(name=name, value=str(val), inline=True)
            shown = True
    if not shown:
        embed.add_field(name="🍽️ vibe", value="something fun", inline=True)
    return embed


async def _open_plan_thread(interaction: discord.Interaction, request: dict):
    """Plans live in a thread so the main channel stays clean. Best-effort."""
    channel = interaction.channel
    if not isinstance(channel, discord.TextChannel):
        return None
    vibe = request.get("vibe") or "outing"
    name = f"Plan: {vibe}"
    try:
        return await channel.create_thread(name=name[:90], type=discord.ChannelType.public_thread)
    except Exception as exc:
        log.debug(f"[plan] thread creation skipped: {exc}")
        return None


# ── Config persistence ──────────────────────────────────────────────────────

def load_config():
    global MUTED_CHANNELS, SUGGESTION_CHANNELS, TIPPED_GUILDS, WEEKLY_DIGEST_CHANNELS

    if not CONFIG_FILE.exists():
        return
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            MUTED_CHANNELS = set(int(x) for x in data.get("muted", []))
            SUGGESTION_CHANNELS = set(int(x) for x in data.get("suggestions", []))
            TIPPED_GUILDS = set(int(x) for x in data.get("tipped", []))
            WEEKLY_DIGEST_CHANNELS = set(int(x) for x in data.get("weekly_digest", []))
        # Legacy formats (a bare list, or {"enabled": [...], "drop": [...]})
        # described channel *enabling* — obsolete now that capture is opt-out,
        # so they migrate to a clean slate on the first save.
        log.info(
            f"[config] Loaded {len(MUTED_CHANNELS)} muted, "
            f"{len(SUGGESTION_CHANNELS)} suggestion channel(s)"
        )
    except Exception as exc:
        log.warning(f"[config] Failed to load channels.json: {exc}")


def save_config():
    try:
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_FILE.write_text(
            json.dumps(
                {
                    "muted": list(MUTED_CHANNELS),
                    "suggestions": list(SUGGESTION_CHANNELS),
                    "tipped": list(TIPPED_GUILDS),
                    "weekly_digest": list(WEEKLY_DIGEST_CHANNELS),
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    except Exception as exc:
        log.warning(f"[config] Failed to save channels.json: {exc}")


# ── Run ────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise RuntimeError("DISCORD_TOKEN env var is not set!")

    log.info("Starting Discord bot …")
    bot.run(token, log_handler=None)   # log_handler=None lets our config own the output
