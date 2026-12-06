"""Bundesliga live ticker for Red-DiscordBot.

Data comes from OpenLigaDB (``api.openligadb.de``), the only keyless public
source for Bundesliga scores. A background ticker polls the active matchday
while a match is running and posts kick-off, every goal, half-time and
full-time into every channel that subscribed to a team or to the whole league.

Commands live under ``[p]bundesliga`` (alias ``[p]buli``).
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import aiohttp
import discord
from redbot.core import Config, commands
from redbot.core.bot import Red
from redbot.core.data_manager import cog_data_path
from redbot.core.utils.chat_formatting import box, humanize_list

from . import espn as espn_lib
from . import football
from .api import LEAGUES, OpenLigaDB, OpenLigaError

log = logging.getLogger("red.freak_cogs.bundesliga")

USER_AGENT = (
    "Red-DiscordBot freak-cogs bundesliga " "(+https://github.com/cens0r3d/freak-cogs)"
)

#: Ticker bounds, seconds.
MIN_INTERVAL = 30
MAX_INTERVAL = 600
IDLE_DELAY = 900
MIN_DELAY = 15
#: Pre-kick-off alert window, minutes.
MAX_PRE_MINUTES = 120
#: Tracked match states are dropped this long after kick-off.
STATE_RETENTION = timedelta(days=4)
MAX_STATE_ENTRIES = 800

ALL_TARGETS = ("all", "alle", "everything", "alles")

EVENT_COLOURS = {
    "pre": 0x5865F2,
    "kickoff": 0x2ECC71,
    "goal": 0xF1C40F,
    "half": 0x95A5A6,
    "full": 0xE74C3C,
}
EVENT_ICONS = {
    "comment": "📝",
    "pre": "⏰",
    "kickoff": "🟢",
    "goal": "⚽",
    "half": "⏸",
    "full": "🏁",
}

#: Colours and icons for the extra cards the ESPN feed adds.
CARD_COLOURS = {
    "yellow": 0xF1C40F,
    "red": 0xE74C3C,
    "yellow_red": 0xE67E22,
    "substitution": 0x3498DB,
    "penalty_missed": 0x95A5A6,
    "var": 0x9B59B6,
}
COMMENT_COLOUR = 0x7F8C8D
#: Commentary lines per message; a 90 minute match produces about 150 of them.
COMMENT_BATCH = 5
#: How long a failed ESPN lookup is remembered before it is tried again.
ESPN_RETRY = 300
#: Seen ESPN event keys kept per match (cards, subs, commentary lines).
MAX_SEEN_EVENTS = 400


def _clamp(value: Any, low: int, high: int, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _switch(value: Any, current: bool) -> Optional[bool]:
    """Parse an on/off argument; an empty argument flips the current value."""
    text = (value or "").strip().lower()
    if not text:
        return not current
    if text in ("on", "an", "true", "yes", "ja", "1"):
        return True
    if text in ("off", "aus", "false", "no", "nein", "0"):
        return False
    return None


def _unique_teams(matches: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    teams: Dict[Any, Dict[str, Any]] = {}
    for match in matches:
        for side in ("home", "away"):
            team = match[side]
            if team.get("id") is not None:
                teams.setdefault(team["id"], team)
    return sorted(teams.values(), key=lambda team: football.fold(team["name"]))


class Bundesliga(commands.Cog):
    """Live Bundesliga feed: kick-off, goals, half-time, full-time."""

    __version__ = "1.1.0"

    def __init__(self, bot: Red) -> None:
        self.bot = bot
        self.config = Config.get_conf(
            self, identifier="bundesliga", force_registration=True
        )
        self.config.register_guild(
            league="bl1",
            channels={},
            pre_minutes=10,
            interval=60,
            role_id=None,
            cards=True,
            commentary=False,
        )
        self.config.register_global(match_state={})
        self.session: Optional[aiohttp.ClientSession] = None
        self.api: Optional[OpenLigaDB] = None
        self.espn: Optional[espn_lib.Espn] = None
        self._espn_events: Dict[str, Tuple[float, Optional[Dict[str, Any]]]] = {}
        self._ticker: Optional[asyncio.Task] = None
        self._wake = asyncio.Event()
        self._state: Dict[str, Dict[str, Any]] = {}
        self._delay = 60
        self._last_post = 0
        self._last_poll: Optional[float] = None

    # ------------------------------------------------------------------ lifecycle

    async def cog_load(self) -> None:
        self.session = aiohttp.ClientSession(headers={"User-Agent": USER_AGENT})
        self.api = OpenLigaDB(self.session, cog_data_path(self))
        self.espn = espn_lib.Espn(self.session)
        self._state = dict(await self.config.match_state() or {})
        self._ticker = asyncio.create_task(self._ticker_loop())

    def cog_unload(self) -> None:
        if self._ticker is not None:
            self._ticker.cancel()
            self._ticker = None
        if self.session is not None:
            session = self.session
            self.session = None
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                loop.create_task(session.close())

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        """Drop a subscription whose channel is gone."""
        guild = getattr(channel, "guild", None)
        if guild is None:
            return
        try:
            channels = await self.config.guild(guild).channels()
        except Exception:  # pragma: no cover - config read guard
            return
        if str(channel.id) in channels:
            async with self.config.guild(guild).channels() as stored:
                stored.pop(str(channel.id), None)
            log.info(
                "Bundesliga: dropped the feed of deleted channel %s in guild %s",
                channel.id,
                guild.id,
            )

    # ------------------------------------------------------------------ ticker

    async def _ticker_loop(self) -> None:
        await self.bot.wait_until_ready()
        while True:
            try:
                await self._poll()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Bundesliga tick failed")
                self._delay = 300
            self._wake.clear()
            try:
                await asyncio.wait_for(
                    self._wake.wait(), timeout=max(MIN_DELAY, int(self._delay))
                )
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                raise

    async def _subscriptions(
        self,
    ) -> List[Tuple[str, int, Dict[str, Any], Optional[int], int, int, bool, bool]]:
        """Every watching channel as ``(league, channel, sub, role, pre, interval, cards, commentary)``."""
        result = []
        for guild_id, settings in (await self.config.all_guilds()).items():
            channels = settings.get("channels") or {}
            if not channels:
                continue
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                continue
            try:
                if await self.bot.cog_disabled_in_guild(self, guild):
                    continue
            except Exception:  # pragma: no cover - never let the guard stop a tick
                log.debug("Bundesliga: cog_disabled_in_guild failed", exc_info=True)
            league = settings.get("league") or "bl1"
            role_id = settings.get("role_id")
            pre_minutes = _clamp(settings.get("pre_minutes"), 0, MAX_PRE_MINUTES, 10)
            interval = _clamp(settings.get("interval"), MIN_INTERVAL, MAX_INTERVAL, 60)
            cards = bool(settings.get("cards"))
            commentary = bool(settings.get("commentary"))
            for channel_id, sub in channels.items():
                sub = sub or {}
                if not sub.get("teams") and not sub.get("all"):
                    continue
                result.append(
                    (
                        league,
                        int(channel_id),
                        sub,
                        int(role_id) if role_id else None,
                        pre_minutes,
                        interval,
                        cards,
                        commentary,
                    )
                )
        return result

    async def _poll(self, *, force: bool = False) -> int:
        """One pass over every league somebody watches. Returns messages posted."""
        if self.api is None:
            return 0
        now = football.now_utc()
        subscriptions = await self._subscriptions()
        if not subscriptions:
            self._delay = IDLE_DELAY
            return 0

        grouped: Dict[
            str, List[Tuple[int, Dict[str, Any], Optional[int], int, int, bool, bool]]
        ] = {}
        for (
            league,
            channel_id,
            sub,
            role_id,
            pre_minutes,
            interval,
            cards,
            commentary,
        ) in subscriptions:
            grouped.setdefault(league, []).append(
                (channel_id, sub, role_id, pre_minutes, interval, cards, commentary)
            )

        posted = 0
        delays: List[int] = []
        for league, watchers in grouped.items():
            team_ids = set()
            watch_all = False
            pre_minutes = 0
            interval = MAX_INTERVAL
            cards_wanted = False
            commentary_wanted = False
            for (
                _,
                sub,
                _,
                pre,
                channel_interval,
                channel_cards,
                channel_commentary,
            ) in watchers:
                cards_wanted = cards_wanted or channel_cards
                commentary_wanted = commentary_wanted or channel_commentary
                if sub.get("all"):
                    watch_all = True
                for team_id in sub.get("teams") or {}:
                    try:
                        team_ids.add(int(team_id))
                    except (TypeError, ValueError):
                        continue
                pre_minutes = max(pre_minutes, pre)
                interval = min(interval, channel_interval)
            interval = _clamp(interval, MIN_INTERVAL, MAX_INTERVAL, 60)
            pre_minutes = max(pre_minutes, 0)

            try:
                season, raw = await self.api.season(league, now=now, fresh=force)
            except OpenLigaError as error:
                log.warning("Bundesliga: fixtures for %s failed: %s", league, error)
                delays.append(300)
                continue

            fixtures = [football.parse_match(entry) for entry in raw]
            group = football.pick_matchday(fixtures, now)
            if group is None:
                group = football.latest_matchday(fixtures)
            if group is None:
                delays.append(IDLE_DELAY)
                continue

            try:
                live_raw = await self.api.matchday(league, season, group, fresh=force)
            except OpenLigaError as error:
                log.warning(
                    "Bundesliga: matchday %s of %s failed: %s", group, league, error
                )
                delays.append(120)
                continue
            if not live_raw:
                live_raw = [
                    m
                    for m in raw
                    if (m.get("group") or {}).get("groupOrderID") == group
                ]
            matches = [football.parse_match(entry) for entry in live_raw]
            if not matches:
                delays.append(IDLE_DELAY)
                continue

            events: List[Dict[str, Any]] = []
            dirty = False
            for match in matches:
                if not watch_all and not any(
                    football.has_team(match, team_id) for team_id in team_ids
                ):
                    continue
                key = str(match["id"])
                previous = self._state.get(key)
                new_events, state = football.apply_state(
                    previous, match, now, pre_minutes
                )
                # ``apply_state`` owns the goal/phase keys only; the ESPN
                # fingerprints have to survive it or every poll reposts them.
                if previous and previous.get("espn"):
                    state["espn"] = list(previous["espn"])
                if cards_wanted or commentary_wanted:
                    cards, comments = await self._espn_extras(
                        league,
                        match,
                        state,
                        now,
                        commentary=commentary_wanted,
                        first_sight=previous is None,
                    )
                    if cards:
                        new_events.extend(cards)
                    if comments:
                        new_events.append(comments)
                if new_events:
                    events.extend(new_events)
                if state != previous:
                    self._state[key] = state
                    dirty = True

            if events:
                posted += await self._dispatch(events, watchers)
            if dirty:
                await self._save_state()
            delays.append(football.next_poll_delay(matches, now, interval))

        self._delay = min(delays) if delays else IDLE_DELAY
        self._last_poll = now.timestamp()
        return posted

    async def _dispatch(
        self,
        events: Sequence[Dict[str, Any]],
        watchers: Sequence[
            Tuple[int, Dict[str, Any], Optional[int], int, int, bool, bool]
        ],
    ) -> int:
        posted = 0
        for event in events:
            match = event["match"]
            kind = event["type"]
            for (
                channel_id,
                sub,
                role_id,
                _,
                _,
                channel_cards,
                channel_commentary,
            ) in watchers:
                if kind == "espn" and not channel_cards:
                    continue
                if kind == "comment" and not channel_commentary:
                    continue
                if not sub.get("all"):
                    teams = set()
                    for team_id in sub.get("teams") or {}:
                        try:
                            teams.add(int(team_id))
                        except (TypeError, ValueError):
                            continue
                    if not any(football.has_team(match, team_id) for team_id in teams):
                        continue
                channel = self.bot.get_channel(channel_id)
                if channel is None:
                    continue
                mention = None
                if role_id and event["type"] in ("kickoff", "goal"):
                    role = getattr(channel.guild, "get_role", lambda _id: None)(role_id)
                    if role is not None:
                        mention = role.mention
                embed = self._event_embed(event)
                try:
                    await channel.send(
                        content=mention,
                        embed=embed,
                        allowed_mentions=discord.AllowedMentions(roles=True),
                    )
                except discord.Forbidden:
                    log.info(
                        "Bundesliga: missing permissions to post in channel %s",
                        channel_id,
                    )
                    continue
                except discord.HTTPException as error:
                    log.warning(
                        "Bundesliga: posting in %s failed: %s", channel_id, error
                    )
                    continue
                posted += 1
                self._last_post = datetime.now(timezone.utc).timestamp()
                await asyncio.sleep(0.2)
        return posted

    async def _espn_extras(
        self,
        league: str,
        match: Dict[str, Any],
        state: Dict[str, Any],
        now: datetime,
        *,
        commentary: bool = False,
        first_sight: bool = False,
    ) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """Cards and substitutions for one match - the events OpenLigaDB lacks.

        Everything is keyed by its own fingerprint and remembered in the match
        state, so a reload, a second channel or a shared poll never repeats it.
        """
        seen = list(state.get("espn") or [])
        if self.espn is None or self.espn.slug(league) is None:
            return [], None
        if football.phase_of(match, now) == football.PHASE_PRE or not match.get(
            "kickoff"
        ):
            return [], None

        key = str(match["id"])
        cached = self._espn_events.get(key)
        event = cached[1] if cached else None
        if cached is None or (
            event is None and time.monotonic() - cached[0] > ESPN_RETRY
        ):
            try:
                event = await self.espn.find_event(
                    league,
                    match["kickoff"],
                    match["home"]["name"],
                    match["away"]["name"],
                )
            except Exception:  # pragma: no cover - the lookup must never stop a poll
                log.debug("Bundesliga: ESPN lookup failed", exc_info=True)
                event = None
            self._espn_events[key] = (time.monotonic(), event)
        if not event:
            return [], None

        summary = await self.espn.summary(league, event["id"])
        if not summary:
            return [], None

        events: List[Dict[str, Any]] = []
        for entry in espn_lib.normalise(
            summary, event.get("home", ""), event.get("away", "")
        ):
            if entry["key"] in seen:
                continue
            seen.append(entry["key"])
            # A channel that starts watching mid-match gets the current score in
            # the confirmation, not the twenty cards it missed.
            if not first_sight:
                events.append({"type": "espn", "entry": entry, "match": match})

        batch = None
        if commentary:
            lines = [
                line
                for line in espn_lib.commentary_entries(summary)
                if line["key"] not in seen
            ]
            if lines:
                seen.extend(line["key"] for line in lines)
                if not first_sight:
                    batch = {
                        "type": "comment",
                        "lines": lines[-COMMENT_BATCH:],
                        "match": match,
                    }

        state["espn"] = seen[-MAX_SEEN_EVENTS:]
        return events, batch

    async def _save_state(self) -> None:
        self._prune_state()
        await self.config.match_state.set(self._state)

    def _prune_state(self) -> None:
        now = football.now_utc()
        cutoff = now - STATE_RETENTION
        for key in list(self._state):
            kickoff = football.parse_datetime(self._state[key].get("kickoff"))
            if kickoff is None or kickoff < cutoff:
                self._state.pop(key, None)
        while len(self._state) > MAX_STATE_ENTRIES:
            oldest = min(
                self._state,
                key=lambda key: football.parse_datetime(self._state[key].get("kickoff"))
                or now,
            )
            self._state.pop(oldest, None)

    # ------------------------------------------------------------------ data

    async def _colour(self, location: Any = None) -> discord.Colour:
        """Red's embed colour for a channel or context, with a fallback."""
        if location is None:
            return discord.Colour.default()
        try:
            return await self.bot.get_embed_colour(location)
        except Exception:  # pragma: no cover - stub bots and DM contexts
            return discord.Colour.default()

    async def _league(self, guild: discord.Guild) -> str:
        league = await self.config.guild(guild).league()
        return league if league in LEAGUES else "bl1"

    async def _fixtures(
        self, guild: discord.Guild, *, fresh: bool = False
    ) -> Tuple[str, int, List[Dict[str, Any]]]:
        """The guild's league, its current season and the parsed fixtures."""
        if self.api is None:
            raise OpenLigaError("The API client is not running.")
        league = await self._league(guild)
        season, raw = await self.api.season(league, fresh=fresh)
        return league, season, [football.parse_match(entry) for entry in raw]

    async def _matchday_matches(
        self,
        league: str,
        season: int,
        group: int,
        fixtures: Sequence[Dict[str, Any]],
        *,
        fresh: bool = False,
    ) -> List[Dict[str, Any]]:
        if self.api is None:
            raise OpenLigaError("The API client is not running.")
        raw = await self.api.matchday(league, season, group, fresh=fresh)
        parsed = [football.parse_match(entry) for entry in raw]
        if parsed:
            return parsed
        return [match for match in fixtures if match["matchday"] == group]

    async def _reply_error(self, ctx: commands.Context, message: str) -> None:
        await ctx.send(
            embed=discord.Embed(colour=discord.Colour.red(), description=message)
        )

    # ------------------------------------------------------------------ embeds

    def _footer(self, match: Dict[str, Any]) -> str:
        league = LEAGUES.get(match.get("league") or "", "Bundesliga")
        matchday = f"Matchday {match['matchday']}" if match.get("matchday") else "Live"
        stamp = (
            f"<t:{int(match['kickoff'].timestamp())}:f>" if match.get("kickoff") else ""
        )
        return f"{league} · {matchday} · {stamp}".strip(" ·")

    def _goal_lines(self, match: Dict[str, Any], limit: int = 12) -> str:
        home_id = match["home"]["id"]
        lines = []
        for goal in match["goals"][:limit]:
            side = "H" if goal.get("team_id") == home_id else "A"
            name = goal["scorer"] or "Unknown"
            tags = []
            if goal.get("penalty"):
                tags.append("pen")
            if goal.get("own_goal"):
                tags.append("og")
            suffix = f" ({', '.join(tags)})" if tags else ""
            score = goal.get("score") or (0, 0)
            lines.append(
                f"`{goal.get('minute') or '?'}'` {name}{suffix} · {score[0]}:{score[1]} · {side}"
            )
        return "\n".join(lines)

    def _event_embed(self, event: Dict[str, Any]) -> discord.Embed:
        match = event["match"]
        home = match["home"]["name"]
        away = match["away"]["name"]
        kind = event["type"]
        colour = EVENT_COLOURS.get(kind)
        if kind == "espn":
            colour = CARD_COLOURS.get(event["entry"]["kind"])
        elif kind == "comment":
            colour = COMMENT_COLOUR
        embed = discord.Embed(colour=discord.Colour(colour or 0x5865F2))
        icon = EVENT_ICONS.get(kind, "•")
        kickoff = match.get("kickoff")
        stamp = int(kickoff.timestamp()) if kickoff else None

        if kind == "goal":
            goal = event["goal"]
            score = goal.get("score") or football.score_of(match) or (0, 0)
            embed.title = f"{icon} {home} {score[0]}:{score[1]} {away}"
            minute = f"{goal['minute']}'" if goal.get("minute") else "Goal"
            tags = []
            if goal.get("penalty"):
                tags.append("penalty")
            if goal.get("own_goal"):
                tags.append("own goal")
            suffix = f" ({', '.join(tags)})" if tags else ""
            scorer = goal["scorer"] or "Scorer unknown"
            embed.description = f"**{scorer}**{suffix} — {minute}"
        elif kind == "pre":
            embed.title = f"{icon} Starting soon — {home} vs {away}"
            relative = f"<t:{stamp}:R>" if stamp else "shortly"
            embed.description = f"Kick-off {relative}."
        elif kind == "kickoff":
            embed.title = f"{icon} Kick-off — {home} vs {away}"
            clock = f"<t:{stamp}:t>" if stamp else ""
            embed.description = f"The match has started. {clock}".strip()
        elif kind == "half":
            embed.title = (
                f"{icon} Half-time — {home} {football.format_score(match)} {away}"
            )
            embed.description = "Second half coming up."
        elif kind == "espn":
            entry = event["entry"]
            minute = f" · {entry['minute']}" if entry.get("minute") else ""
            embed.title = f"{entry['icon']} {entry['label']}{minute}"
            players = entry.get("players") or []
            if entry["kind"] == "substitution" and len(players) >= 2:
                embed.description = f"**{players[0]}** on for {players[1]}"
            elif entry["kind"] == "var" and entry.get("text"):
                embed.description = entry["text"]
            elif players:
                embed.description = f"**{players[0]}**"
            else:
                embed.description = entry.get("text") or entry["label"]
        elif kind == "comment":
            lines = [
                f"`{line['minute'] or '·'}` {line['text']}" for line in event["lines"]
            ]
            embed.title = f"{icon} Live commentary"
            embed.description = "\n".join(lines)
        else:
            embed.title = (
                f"{icon} Full-time — {home} {football.format_score(match)} {away}"
            )
            lines = self._goal_lines(match)
            embed.description = lines or "Match finished."

        embed.set_footer(text=self._footer(match))
        return embed

    # ------------------------------------------------------------------ commands

    @commands.group(name="bundesliga", aliases=["buli"], invoke_without_command=True)
    @commands.guild_only()
    async def bundesliga(self, ctx: commands.Context) -> None:
        """Bundesliga live scores, fixtures, table and a live feed per channel."""
        await ctx.send_help()

    @bundesliga.command(name="live")
    @commands.guild_only()
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def bundesliga_live(self, ctx: commands.Context) -> None:
        """Show the matches that are running right now."""
        async with ctx.typing():
            try:
                league, season, fixtures = await self._fixtures(ctx.guild)
            except OpenLigaError as error:
                return await self._reply_error(
                    ctx, f"OpenLigaDB is not answering: {error}"
                )
            now = football.now_utc()
            group = football.pick_matchday(fixtures, now) or football.latest_matchday(
                fixtures
            )
            matches = []
            if group:
                try:
                    matches = await self._matchday_matches(
                        league, season, group, fixtures
                    )
                except OpenLigaError as error:
                    return await self._reply_error(
                        ctx, f"OpenLigaDB is not answering: {error}"
                    )

        running = [
            match
            for match in matches
            if football.phase_of(match, now) in football.RUNNING_PHASES
        ]
        embed = discord.Embed(
            colour=await self._colour(ctx),
            title=f"{LEAGUES[league]} — live",
        )
        if running:
            for match in running:
                value = (
                    f"{football.clock_label(match, now)} · Matchday {match['matchday']}"
                )
                if match["goals"]:
                    last = match["goals"][-1]
                    value += f" · last: {last['scorer'] or 'goal'} {last['minute']}'"
                embed.add_field(
                    name=football.score_line(match), value=value, inline=False
                )
            embed.set_footer(text="Scores update about once a minute")
        else:
            upcoming = sorted(
                (
                    match
                    for match in fixtures
                    if match["kickoff"] is not None
                    and match["kickoff"] > now
                    and not match["finished"]
                ),
                key=lambda match: match["kickoff"],
            )[:3]
            embed.description = "Nothing is running right now."
            for match in upcoming:
                stamp = int(match["kickoff"].timestamp())
                embed.add_field(
                    name=f"{match['home']['name']} vs {match['away']['name']}",
                    value=f"<t:{stamp}:f> · Matchday {match['matchday']}",
                    inline=False,
                )
            if not upcoming:
                embed.description += " The next fixtures are not scheduled yet."
        await ctx.send(embed=embed)

    @bundesliga.command(name="fixtures", aliases=["matchday", "spieltag", "md"])
    @commands.guild_only()
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def bundesliga_fixtures(
        self, ctx: commands.Context, group: Optional[int] = None
    ) -> None:
        """List a matchday: `[p]bundesliga fixtures [1-34]`."""
        async with ctx.typing():
            try:
                league, season, fixtures = await self._fixtures(ctx.guild)
            except OpenLigaError as error:
                return await self._reply_error(
                    ctx, f"OpenLigaDB is not answering: {error}"
                )
            now = football.now_utc()
            if group is None:
                group = football.pick_matchday(
                    fixtures, now
                ) or football.latest_matchday(fixtures)
            if not group:
                return await self._reply_error(
                    ctx, "There are no fixtures for this season yet."
                )
            try:
                matches = await self._matchday_matches(league, season, group, fixtures)
            except OpenLigaError as error:
                return await self._reply_error(
                    ctx, f"OpenLigaDB is not answering: {error}"
                )

        if not matches:
            return await self._reply_error(ctx, f"Matchday {group} has no fixtures.")

        lines = []
        for match in sorted(
            matches, key=lambda item: item["kickoff"] or datetime.now(timezone.utc)
        ):
            phase = football.phase_of(match, now)
            if match["finished"] or phase in football.RUNNING_PHASES:
                middle = football.format_score(match)
            else:
                middle = "vs"
            when = (
                f"`<t:{int(match['kickoff'].timestamp())}:d>` <t:{int(match['kickoff'].timestamp())}:t>"
                if match["kickoff"]
                else "`no date`"
            )
            suffix = (
                "" if match["finished"] else f" · {football.clock_label(match, now)}"
            )
            lines.append(
                f"{when} **{match['home']['name']} {middle} {match['away']['name']}**{suffix}"
            )

        embed = discord.Embed(
            colour=await self._colour(ctx),
            title=f"{LEAGUES[league]} — matchday {group}",
            description="\n".join(lines),
        )
        embed.set_footer(text=f"Season {season}/{str(season + 1)[-2:]}")
        await ctx.send(embed=embed)

    @bundesliga.command(name="table", aliases=["tabelle", "standings"])
    @commands.guild_only()
    @commands.cooldown(1, 10, commands.BucketType.user)
    async def bundesliga_table(self, ctx: commands.Context) -> None:
        """The current league table, computed from the finished matches."""
        async with ctx.typing():
            try:
                league, season, fixtures = await self._fixtures(ctx.guild)
            except OpenLigaError as error:
                return await self._reply_error(
                    ctx, f"OpenLigaDB is not answering: {error}"
                )
        rows = football.standings(fixtures)
        if not rows:
            return await self._reply_error(
                ctx, "This season has no finished matches yet."
            )

        header = f"{'#':>2}  {'Team':<28}{'Sp':>3}{'S':>3}{'U':>3}{'N':>3}   {'Tore':<8}{'Diff':>5}{'Pkt':>4}"
        body = [header, "-" * len(header)]
        for entry in rows:
            goals = f"{entry['goals_for']}:{entry['goals_against']}"
            body.append(
                f"{entry['position']:>2}  {entry['team'][:27]:<28}"
                f"{entry['played']:>3}{entry['won']:>3}{entry['drawn']:>3}{entry['lost']:>3}"
                f"   {goals:<8}{entry['diff']:>+5}{entry['points']:>4}"
            )
        embed = discord.Embed(
            colour=await self._colour(ctx),
            title=f"{LEAGUES[league]} — table",
            description=box("\n".join(body), lang=""),
        )
        played = max(
            (match["matchday"] for match in fixtures if match["finished"]), default=0
        )
        embed.set_footer(
            text=f"Season {season}/{str(season + 1)[-2:]} · after matchday {played}"
        )
        await ctx.send(embed=embed)

    @bundesliga.command(name="teams")
    @commands.guild_only()
    @commands.cooldown(1, 10, commands.BucketType.user)
    async def bundesliga_teams(self, ctx: commands.Context) -> None:
        """List the teams you can subscribe to."""
        async with ctx.typing():
            try:
                league, _, fixtures = await self._fixtures(ctx.guild)
            except OpenLigaError as error:
                return await self._reply_error(
                    ctx, f"OpenLigaDB is not answering: {error}"
                )
        teams = _unique_teams(fixtures)
        if not teams:
            return await self._reply_error(
                ctx, "No teams are published for this season yet."
            )
        embed = discord.Embed(
            colour=await self._colour(ctx),
            title=f"{LEAGUES[league]} — teams",
            description="\n".join(f"• {team['name']}" for team in teams),
        )
        embed.set_footer(text=f"{ctx.clean_prefix}bundesliga subscribe <team>")
        await ctx.send(embed=embed)

    @bundesliga.command(name="subscribe", aliases=["abo"])
    @commands.guild_only()
    @commands.admin_or_permissions(manage_channels=True)
    @commands.bot_has_permissions(embed_links=True)
    async def bundesliga_subscribe(
        self, ctx: commands.Context, *, target: str = ""
    ) -> None:
        """Get a live feed in this channel: a team name, or `all` for every match."""
        target = (target or "").strip()
        if not target:
            return await self._reply_error(
                ctx,
                f"Give me a team or `all`, for example "
                f"`{ctx.clean_prefix}bundesliga subscribe Borussia Dortmund`. "
                f"Team names: `{ctx.clean_prefix}bundesliga teams`.",
            )
        async with ctx.typing():
            try:
                league, _, fixtures = await self._fixtures(ctx.guild)
            except OpenLigaError as error:
                return await self._reply_error(
                    ctx, f"OpenLigaDB is not answering: {error}"
                )

        if target.lower() in ALL_TARGETS:
            async with self.config.guild(ctx.guild).channels() as channels:
                sub = dict(channels.get(str(ctx.channel.id)) or {})
                sub["all"] = True
                sub.setdefault("teams", {})
                channels[str(ctx.channel.id)] = sub
            self._wake.set()
            embed = discord.Embed(
                colour=await self._colour(ctx),
                title="Live feed added",
                description=(
                    f"{ctx.channel.mention} now gets every {LEAGUES[league]} match: "
                    "kick-off, goals, half-time and full-time."
                ),
            )
            return await ctx.send(embed=embed)

        matches = football.resolve_teams(target, _unique_teams(fixtures))
        if not matches:
            return await self._reply_error(
                ctx,
                f"No team matched `{target}`. "
                f"Try `{ctx.clean_prefix}bundesliga teams` for the full list.",
            )
        if len(matches) > 1:
            names = humanize_list([f"`{team['name']}`" for team in matches])
            return await self._reply_error(
                ctx, f"That matched more than one team: {names}. Use the full name."
            )
        team = matches[0]
        async with self.config.guild(ctx.guild).channels() as channels:
            sub: Dict[str, Any] = dict(channels.get(str(ctx.channel.id)) or {})
            teams: Dict[str, str] = dict(sub.get("teams") or {})
            teams[str(team["id"])] = team["name"]
            sub["teams"] = teams
            sub.setdefault("all", False)
            channels[str(ctx.channel.id)] = sub
        self._wake.set()

        now = football.now_utc()
        group = football.pick_matchday(fixtures, now)
        live = None
        if group:
            for match in fixtures:
                if match["matchday"] == group and football.has_team(match, team["id"]):
                    live = match
                    break
        embed = discord.Embed(
            colour=await self._colour(ctx),
            title="Live feed added",
            description=(
                f"{ctx.channel.mention} now follows **{team['name']}** — kick-off, "
                "every goal, half-time and full-time."
            ),
        )
        if live is not None:
            phase = football.phase_of(live, now)
            if phase in football.RUNNING_PHASES:
                embed.add_field(
                    name="Right now",
                    value=f"{football.score_line(live)} · {football.clock_label(live, now)}",
                    inline=False,
                )
            elif phase == football.PHASE_PRE and live["kickoff"]:
                embed.add_field(
                    name="Next match",
                    value=(
                        f"{live['home']['name']} vs {live['away']['name']} · "
                        f"<t:{int(live['kickoff'].timestamp())}:f>"
                    ),
                    inline=False,
                )
        await ctx.send(embed=embed)

    @bundesliga.command(name="unsubscribe", aliases=["unsub"])
    @commands.guild_only()
    @commands.admin_or_permissions(manage_channels=True)
    async def bundesliga_unsubscribe(
        self, ctx: commands.Context, *, target: str = ""
    ) -> None:
        """Stop the feed here: a team name, `all`, or `everything`."""
        target = (target or "").strip()
        if not target:
            return await self._reply_error(
                ctx,
                f"Say what to remove, for example "
                f"`{ctx.clean_prefix}bundesliga unsubscribe all`, or "
                f"`{ctx.clean_prefix}bundesliga subs` to see this server's feeds.",
            )
        channels = await self.config.guild(ctx.guild).channels()
        sub = dict(channels.get(str(ctx.channel.id)) or {})
        if not sub:
            return await self._reply_error(ctx, "This channel has no live feed.")

        if target.lower() in ALL_TARGETS:
            async with self.config.guild(ctx.guild).channels() as stored:
                stored.pop(str(ctx.channel.id), None)
            return await ctx.send(
                embed=discord.Embed(
                    colour=await self._colour(ctx),
                    description=f"Removed every live feed from {ctx.channel.mention}.",
                )
            )

        teams: Dict[str, str] = dict(sub.get("teams") or {})
        wanted = football.fold(target)
        matched = {
            key: name for key, name in teams.items() if football.fold(name) == wanted
        }
        if not matched:
            candidates = football.resolve_teams(
                target,
                [
                    {"id": key, "name": name, "short": name}
                    for key, name in teams.items()
                ],
            )
            if len(candidates) == 1:
                matched = {
                    key: name
                    for key, name in teams.items()
                    if key == candidates[0]["id"]
                }
        if not matched:
            names = humanize_list([f"`{name}`" for name in teams.values()]) or "nothing"
            return await self._reply_error(
                ctx, f"No such subscription here. This channel follows {names}."
            )
        for key in matched:
            teams.pop(key, None)
        async with self.config.guild(ctx.guild).channels() as stored:
            if teams or sub.get("all"):
                sub["teams"] = teams
                stored[str(ctx.channel.id)] = sub
            else:
                stored.pop(str(ctx.channel.id), None)
        await ctx.send(
            embed=discord.Embed(
                colour=await self._colour(ctx),
                description=(
                    f"Removed {humanize_list(list(matched.values()))} "
                    f"from {ctx.channel.mention}."
                ),
            )
        )

    @bundesliga.command(name="subs", aliases=["subscriptions", "abos"])
    @commands.guild_only()
    async def bundesliga_subs(self, ctx: commands.Context) -> None:
        """Show the live feeds of this server."""
        channels = await self.config.guild(ctx.guild).channels()
        if not channels:
            return await ctx.send(
                embed=discord.Embed(
                    colour=await self._colour(ctx),
                    description=(
                        "No live feed yet. Add one with "
                        f"`{ctx.clean_prefix}bundesliga subscribe <team>`."
                    ),
                )
            )
        lines = []
        for channel_id, sub in channels.items():
            channel = self.bot.get_channel(int(channel_id))
            name = (
                channel.mention
                if channel is not None
                else f"deleted channel {channel_id}"
            )
            parts = []
            if sub.get("all"):
                parts.append("every match")
            parts.extend(sorted((sub.get("teams") or {}).values()))
            lines.append(f"{name} — {humanize_list(parts) or 'nothing'}")
        embed = discord.Embed(
            colour=await self._colour(ctx),
            title="Live feeds",
            description="\n".join(lines),
        )
        await ctx.send(embed=embed)

    @bundesliga.command(name="status")
    @commands.guild_only()
    async def bundesliga_status(self, ctx: commands.Context) -> None:
        """Show what the ticker is doing."""
        settings = await self.config.guild(ctx.guild).all()
        league = settings.get("league") or "bl1"
        channels = settings.get("channels") or {}
        delay = self._delay
        last = f"<t:{int(self._last_poll)}:R>" if self._last_poll else "not yet"
        posted = f"<t:{int(self._last_post)}:R>" if self._last_post else "not yet"
        error = getattr(self.api, "last_error", None) if self.api else None
        espn_error = getattr(self.espn, "last_error", None) if self.espn else None
        embed = discord.Embed(colour=await self._colour(ctx), title="Bundesliga status")
        embed.add_field(name="League", value=LEAGUES.get(league, league), inline=True)
        embed.add_field(name="Feeds here", value=str(len(channels)), inline=True)
        embed.add_field(
            name="Tracked matches", value=str(len(self._state)), inline=True
        )
        embed.add_field(name="Next poll", value=f"in {delay}s", inline=True)
        embed.add_field(name="Last poll", value=last, inline=True)
        embed.add_field(name="Last post", value=posted, inline=True)
        embed.add_field(
            name="Cards & subs",
            value="on (ESPN)" if settings.get("cards") else "off",
            inline=True,
        )
        embed.add_field(
            name="Commentary",
            value="on (English)" if settings.get("commentary") else "off",
            inline=True,
        )
        if error:
            embed.add_field(name="Last error", value=error[:1000], inline=False)
        if espn_error:
            embed.add_field(
                name="Last ESPN error", value=str(espn_error)[:1000], inline=False
            )
        await ctx.send(embed=embed)

    @bundesliga.command(name="refresh")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_channels=True)
    async def bundesliga_refresh(self, ctx: commands.Context) -> None:
        """Throw the cached fixtures away and fetch them again."""
        if self.api is None:
            return await self._reply_error(ctx, "The API client is not running.")
        self.api.clear()
        async with ctx.typing():
            try:
                league, season, fixtures = await self._fixtures(ctx.guild, fresh=True)
            except OpenLigaError as error:
                return await self._reply_error(
                    ctx, f"OpenLigaDB is not answering: {error}"
                )
        await ctx.send(
            embed=discord.Embed(
                colour=await self._colour(ctx),
                description=(
                    f"Reloaded {len(fixtures)} fixtures of {LEAGUES.get(league, league)} "
                    f"{season}/{str(season + 1)[-2:]}."
                ),
            )
        )

    # ------------------------------------------------------------------ settings

    @bundesliga.group(name="set", invoke_without_command=True)
    @commands.guild_only()
    @commands.admin_or_permissions(manage_channels=True)
    async def bundesliga_set(self, ctx: commands.Context) -> None:
        """Show or change this server's settings."""
        settings = await self.config.guild(ctx.guild).all()
        role = ctx.guild.get_role(settings.get("role_id") or 0)
        embed = discord.Embed(
            colour=await self._colour(ctx), title="Bundesliga settings"
        )
        embed.add_field(
            name="League", value=LEAGUES.get(settings.get("league"), "bl1"), inline=True
        )
        embed.add_field(
            name="Poll interval", value=f"{settings.get('interval')}s", inline=True
        )
        embed.add_field(
            name="Pre-match alert",
            value=f"{settings.get('pre_minutes')} min",
            inline=True,
        )
        embed.add_field(
            name="Goal role", value=role.mention if role else "none", inline=True
        )
        embed.add_field(
            name="Cards & subs",
            value="on" if settings.get("cards") else "off",
            inline=True,
        )
        embed.add_field(
            name="Commentary",
            value="on" if settings.get("commentary") else "off",
            inline=True,
        )
        embed.set_footer(
            text=f"{ctx.clean_prefix}bundesliga set league|interval|prealert|role"
        )
        await ctx.send(embed=embed)

    @bundesliga_set.command(name="league")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_channels=True)
    async def bundesliga_set_league(
        self, ctx: commands.Context, *, league: str = ""
    ) -> None:
        """Pick the league: `bl1`, `bl2` or `bl3`."""
        wanted = football.fold(league)
        picked = None
        for key, label in LEAGUES.items():
            if wanted in (football.fold(key), football.fold(label)):
                picked = key
                break
        if picked is None:
            options = humanize_list(
                [f"`{key}` ({label})" for key, label in LEAGUES.items()]
            )
            return await self._reply_error(ctx, f"Pick one of {options}.")
        await self.config.guild(ctx.guild).league.set(picked)
        async with self.config.guild(ctx.guild).channels() as channels:
            dropped = len(channels)
            channels.clear()
        note = (
            f" Cleared {dropped} existing feed(s), they were tied to the old league."
            if dropped
            else ""
        )
        await ctx.send(
            embed=discord.Embed(
                colour=await self._colour(ctx),
                description=f"League set to {LEAGUES[picked]}.{note}",
            )
        )

    @bundesliga_set.command(name="interval")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_channels=True)
    async def bundesliga_set_interval(
        self, ctx: commands.Context, seconds: int
    ) -> None:
        """Seconds between live polls while a match runs (30-600)."""
        if not MIN_INTERVAL <= seconds <= MAX_INTERVAL:
            return await self._reply_error(
                ctx, f"Use a value between {MIN_INTERVAL} and {MAX_INTERVAL} seconds."
            )
        await self.config.guild(ctx.guild).interval.set(seconds)
        self._wake.set()
        await ctx.send(
            embed=discord.Embed(
                colour=await self._colour(ctx),
                description=f"Live poll interval set to {seconds}s.",
            )
        )

    @bundesliga_set.command(name="prealert")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_channels=True)
    async def bundesliga_set_prealert(
        self, ctx: commands.Context, minutes: int
    ) -> None:
        """Announce a match this many minutes before kick-off (0 disables it)."""
        if not 0 <= minutes <= MAX_PRE_MINUTES:
            return await self._reply_error(
                ctx, f"Use a value between 0 and {MAX_PRE_MINUTES} minutes."
            )
        await self.config.guild(ctx.guild).pre_minutes.set(minutes)
        await ctx.send(
            embed=discord.Embed(
                colour=await self._colour(ctx),
                description=(
                    f"Pre-match alert set to {minutes} min."
                    if minutes
                    else "Pre-match alert disabled."
                ),
            )
        )

    @bundesliga_set.command(name="cards")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_channels=True)
    async def bundesliga_set_cards(
        self, ctx: commands.Context, state: str = ""
    ) -> None:
        """Yellow/red cards and substitutions from ESPN (on/off)."""
        current = bool(await self.config.guild(ctx.guild).cards())
        wanted = _switch(state, current)
        if wanted is None:
            return await self._reply_error(ctx, "Use `on` or `off`.")
        await self.config.guild(ctx.guild).cards.set(wanted)
        self._wake.set()
        await ctx.send(
            embed=discord.Embed(
                colour=await self._colour(ctx),
                description=(
                    "Cards and substitutions are on."
                    if wanted
                    else "Cards and substitutions are off."
                ),
            )
        )

    @bundesliga_set.command(name="commentary")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_channels=True)
    async def bundesliga_set_commentary(
        self, ctx: commands.Context, state: str = ""
    ) -> None:
        """Post play-by-play commentary lines (English, from ESPN) (on/off)."""
        current = bool(await self.config.guild(ctx.guild).commentary())
        wanted = _switch(state, current)
        if wanted is None:
            return await self._reply_error(ctx, "Use `on` or `off`.")
        await self.config.guild(ctx.guild).commentary.set(wanted)
        self._wake.set()
        await ctx.send(
            embed=discord.Embed(
                colour=await self._colour(ctx),
                description=(
                    "Live commentary is on - up to "
                    f"{COMMENT_BATCH} lines per minute, in English."
                    if wanted
                    else "Live commentary is off."
                ),
            )
        )

    @bundesliga_set.command(name="role")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_channels=True)
    async def bundesliga_set_role(
        self, ctx: commands.Context, *, role: str = ""
    ) -> None:
        """Role to ping on kick-off and goals: a role, or `off`."""
        cleaned = role.strip()
        if not cleaned or cleaned.lower() in ("off", "none", "clear", "aus"):
            await self.config.guild(ctx.guild).role_id.set(None)
            return await ctx.send(
                embed=discord.Embed(
                    colour=await self._colour(ctx), description="Goal ping removed."
                )
            )
        try:
            resolved = await commands.RoleConverter().convert(ctx, cleaned)
        except commands.BadArgument:
            return await self._reply_error(ctx, f"No role matched `{cleaned}`.")
        await self.config.guild(ctx.guild).role_id.set(resolved.id)
        await ctx.send(
            embed=discord.Embed(
                colour=await self._colour(ctx),
                description=f"Kick-offs and goals now ping {resolved.mention}.",
            )
        )
