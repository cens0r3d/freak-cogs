"""Restart Autoplay when Red's Audio cog kills a player after playback errors.

Red's Audio cog shuts a player down for good after five consecutive track
errors (https://github.com/Cog-Creators/Red-DiscordBot, `audio/core/events/
lavalink.py`). On a 24/7 autoplay channel the queue is empty at that moment,
so nothing ever starts playback again. This cog watches for that specific
shutdown, rejoins the voice channel and asks Audio's own autoplay API for a
new track, which restarts the whole autoplay chain.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import Dict, List, Optional, Tuple

import discord
import lavalink
from discord.ext import tasks
from red_commons.logging import getLogger
from redbot.core import Config, commands
from redbot.core.bot import Red

log = getLogger("red.freak_cogs.autoplayguard")

# Give Lavalink/Discord a moment before rejoining; right after a shutdown the
# node still has the old guild state for a few hundred ms.
RESTART_DELAY = 5
# Backoff between the retry attempts of one restart. A YouTube bot check /
# IP block usually lasts hours (reports range from ~12 to 24 h, and every new
# failed request can extend it), so retrying within seconds is pointless:
# 10, 15 and 30 minutes spread one restart cycle over ~55 minutes.
RETRY_DELAYS = (600, 900, 1800)
# After a cycle where every attempt failed, wait this long before a new cycle
# may start (watchdog included) - otherwise it would hammer YouTube again in
# the very next minute while the block is still active.
FAIL_COOLDOWN = 1800
# How long an "increase_error_counter returned True" stays valid. The dispatch
# we listen to happens in the same tick, so this only guards against stragglers.
ERROR_WINDOW = 180
# Watchdog cadence (only runs for guilds that enabled it).
WATCHDOG_MINUTES = 2
# How often the last voice/notify channel is cached from running players.
CACHE_SECONDS = 30


class AutoplayGuard(commands.Cog):
    """Keeps 24/7 autoplay alive by restarting players Audio gave up on."""

    __version__ = "1.1.0"
    __author__ = "cens0r3d"

    def __init__(self, bot: Red, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.bot = bot
        self.config = Config.get_conf(
            self, identifier=867530941, force_registration=True
        )
        self.config.register_guild(
            enabled=False,
            notify=True,
            watchdog=False,
            max_restarts=6,
            vc_id=None,
            notify_channel=None,
        )
        # guild_id -> time.monotonic-style wall clock of the last error shutdown
        self._error_exit: Dict[int, float] = {}
        # guild_id -> list of restart timestamps (rate limit)
        self._restarts: Dict[int, List[float]] = {}
        self._locks: Dict[int, asyncio.Lock] = {}
        self._tasks: Dict[int, asyncio.Task] = {}
        # list of (audio_cog, original bound method) so reloads stay idempotent
        self._patched: List[Tuple[object, object]] = []
        self._last_result: Dict[int, str] = {}
        # guild_id -> last "rate limit reached" notice, so it is not repeated
        self._limit_notified: Dict[int, float] = {}
        # guild_id -> time.time() until which no new restart cycle may start
        self._cooldown_until: Dict[int, float] = {}
        self._vc_cache: Dict[int, int] = {}
        self._notify_cache: Dict[int, int] = {}

    # ------------------------------------------------------------------ setup

    async def cog_load(self) -> None:
        self._install_hook()
        self._cache_loop.start()
        self._watchdog_loop.start()

    async def cog_unload(self) -> None:
        for loop in (self._cache_loop, self._watchdog_loop):
            with contextlib.suppress(Exception):
                loop.cancel()
        for task in list(self._tasks.values()):
            with contextlib.suppress(Exception):
                task.cancel()
        for audio, original in list(self._patched):
            with contextlib.suppress(Exception):
                audio.increase_error_counter = original
        self._patched.clear()

    def _install_hook(self) -> bool:
        """Wrap Audio's error counter so we know *why* a player was closed.

        `Audio.increase_error_counter(player)` returns True exactly when the
        fifth consecutive error triggers the shutdown, and its return value is
        the only reliable signal that separates an error shutdown from a user
        running `[p]stop`.
        """
        audio = self.bot.get_cog("Audio")
        if audio is None:
            return False
        if self._hook_active(audio):
            return True
        original = getattr(audio, "increase_error_counter", None)
        if not callable(original):
            log.debug("Audio cog has no increase_error_counter(); using fallback checks")
            return False
        cog = self

        async def increase_error_counter(player):
            early_exit = await original(player)
            if early_exit:
                channel = getattr(player, "channel", None)
                guild = getattr(channel, "guild", None)
                if guild is not None:
                    cog._error_exit[guild.id] = time.time()
            return early_exit

        try:
            audio.increase_error_counter = increase_error_counter
        except Exception:  # pragma: no cover - only if Audio ever uses __slots__
            log.debug("Could not hook Audio.increase_error_counter", exc_info=True)
            return False
        self._patched.append((audio, original))
        log.verbose("Hooked Audio.increase_error_counter")
        return True

    def _hook_active(self, audio: object) -> bool:
        """True when *this* Audio instance (not just its id) is already wrapped."""
        return any(audio is hooked for hooked, _ in self._patched)

    @commands.Cog.listener()
    async def on_cog_add(self, cog: commands.Cog) -> None:
        """Hook Audio when it gets loaded after this cog."""
        if cog.qualified_name == "Audio":
            self._install_hook()

    # -------------------------------------------------------------- detection

    def _is_error_exit(self, guild_id: int) -> bool:
        """True when Audio just closed the player because of repeated errors."""
        audio = self.bot.get_cog("Audio")
        if audio is None:
            return False
        stamp = self._error_exit.pop(guild_id, None)
        if stamp is not None and time.time() - stamp <= ERROR_WINDOW:
            return True
        if self._hook_active(audio):
            # Hooked: an error shutdown either set the stamp above or it was
            # not an error shutdown at all.
            return False
        # Fallback for the case where the hook could not be installed.
        marker = getattr(audio, "_disconnected_players", None)
        if isinstance(marker, dict) and marker.pop(guild_id, False):
            return True
        counter = getattr(audio, "_error_counter", None)
        try:
            return counter is not None and counter.get(guild_id, 0) >= 5
        except Exception:
            return False

    @commands.Cog.listener()
    async def on_red_audio_audio_disconnect(self, guild: discord.Guild) -> None:
        """Fired by Audio right after it stops and disconnects a player."""
        await self._maybe_handle(guild, reason="error")

    # ---------------------------------------------------------------- restart

    async def _maybe_handle(
        self,
        guild: Optional[discord.Guild],
        *,
        force: bool = False,
        reason: str = "error",
        record: bool = True,
    ) -> Tuple[bool, str]:
        """Decide whether to restart and, if so, schedule the background task."""
        if guild is None:
            return False, "no guild"
        # Consume the error marker once per shutdown, also when the guild is
        # not enabled - otherwise a stale stamp could fire later.
        is_error_exit = self._is_error_exit(guild.id) if reason == "error" else False
        audio = self.bot.get_cog("Audio")
        if audio is None:
            return False, "the Audio cog is not loaded"
        if not force:
            if not await self.config.guild(guild).enabled():
                return False, "not enabled on this server"
            if await self.bot.cog_disabled_in_guild(self, guild):
                return False, "this cog is disabled in this guild"
            if reason == "error" and not is_error_exit:
                return False, "not an error shutdown"
        running = self._tasks.get(guild.id)
        if running is not None and not running.done():
            return False, "a restart is already running"
        if not force:
            cooldown = self._cooldown_until.get(guild.id, 0.0) - time.time()
            if cooldown > 0:
                return (
                    False,
                    f"cooling down after a failed restart ({int(cooldown)}s left)",
                )
        limit = await self.config.guild(guild).max_restarts()
        if not self._rate_ok(guild.id, limit):
            # One alert per half hour, otherwise every error would repeat it.
            if time.time() - self._limit_notified.get(guild.id, 0) > 1800:
                self._limit_notified[guild.id] = time.time()
                await self._notice(
                    guild,
                    "⚠️ Autoplay guard stopped: "
                    f"{limit} restarts within the last hour. "
                    "The audio source is probably broken for longer than this cog can fix. "
                    "Join the voice channel and start playback manually, or check the Lavalink log.",
                )
            return False, f"rate limit reached ({limit}/h)"
        # Count the cycle when it starts, not when it ends: with retries spread
        # over ~55 minutes the hourly limit would otherwise never see it.
        if record:
            self._restarts.setdefault(guild.id, []).append(time.time())
        self._tasks[guild.id] = asyncio.create_task(self._restart(guild))
        return True, "restart scheduled"

    def _rate_ok(self, guild_id: int, limit: int) -> bool:
        now = time.time()
        history = [stamp for stamp in self._restarts.get(guild_id, []) if now - stamp < 3600]
        self._restarts[guild_id] = history
        return len(history) < max(1, int(limit))

    def _lock(self, guild_id: int) -> asyncio.Lock:
        lock = self._locks.get(guild_id)
        if lock is None:
            lock = self._locks[guild_id] = asyncio.Lock()
        return lock

    async def _restart(self, guild: discord.Guild) -> None:
        try:
            async with self._lock(guild.id):
                await self._do_restart(guild)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Autoplay guard crashed while restarting %s", guild.id)
            self._last_result[guild.id] = "internal error, see log"
            self._cooldown_until[guild.id] = time.time() + FAIL_COOLDOWN
            await self._notice(
                guild, "⚠️ Autoplay guard hit an internal error – check the bot log."
            )

    async def _do_restart(self, guild: discord.Guild) -> bool:
        audio = self.bot.get_cog("Audio")
        await asyncio.sleep(RESTART_DELAY)
        notify_id = await self.config.guild(guild).notify_channel()
        vc = await self._target_vc(guild)
        self_deaf = await self._auto_deafen(audio, guild)
        last_error = "unknown"
        attempts = len(RETRY_DELAYS) + 1

        for attempt in range(attempts):
            if attempt:
                await asyncio.sleep(RETRY_DELAYS[attempt - 1])
            try:
                player = self._get_player(guild)
                if player is None or not self._player_healthy(player):
                    if vc is None or guild.get_channel(vc.id) is None:
                        vc = await self._target_vc(guild)
                    if vc is None:
                        raise RuntimeError(
                            "no voice channel known (was the bot ever connected?)"
                        )
                    player = await lavalink.connect(vc, self_deaf=self_deaf)

                if notify_id:
                    player.store("notify_channel", notify_id)
                if player.current is None:
                    if (
                        audio is None
                        or audio.api_interface is None
                        or audio.playlist_api is None
                    ):
                        raise RuntimeError("Audio's interfaces are not ready yet")
                    await audio.api_interface.autoplay(player, audio.playlist_api)
                if player.current is None and not player.queue:
                    raise RuntimeError("autoplay returned no track")
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                log.warning(
                    "Autoplay guard attempt %s/%s failed for guild %s: %s",
                    attempt + 1,
                    attempts,
                    guild.id,
                    last_error,
                )
                continue

            self._reset_error_state(guild.id)
            track = player.current
            title = getattr(track, "title", "unknown track")
            self._last_result[guild.id] = f"restarted on: {title}"
            log.info(
                "Autoplay guard restarted playback in guild %s (channel %s): %s",
                guild.id,
                getattr(getattr(player, "channel", None), "id", None),
                title,
            )
            await self._notice(
                guild, f"✅ Autoplay was restarted after a playback error: **{title}**"
            )
            return True

        self._last_result[guild.id] = f"failed after {attempts} attempts: {last_error}"
        self._cooldown_until[guild.id] = time.time() + FAIL_COOLDOWN
        log.error(
            "Autoplay guard could not restart playback in guild %s after %s attempts: %s",
            guild.id,
            attempts,
            last_error,
        )
        await self._notice(
            guild,
            "⚠️ Autoplay guard failed to restart playback after "
            f"{attempts} attempts over ~1 hour.\n`{last_error}`\n"
            "Trying again in 30 minutes. If YouTube keeps refusing every client, "
            "the Lavalink youtube plugin needs OAuth or a PoToken – restarting "
            "will not fix that.",
        )
        return False

    # ---------------------------------------------------------------- helpers

    def _get_player(self, guild: discord.Guild) -> Optional[lavalink.Player]:
        try:
            return lavalink.get_player(guild.id)
        except Exception:
            return None

    def _player_healthy(self, player: lavalink.Player) -> bool:
        channel = getattr(player, "channel", None)
        node = getattr(player, "node", None)
        return channel is not None and node is not None and bool(getattr(node, "ready", True))

    async def _target_vc(self, guild: discord.Guild) -> Optional[discord.abc.GuildChannel]:
        channel = None
        vc_id = await self.config.guild(guild).vc_id()
        if vc_id:
            channel = guild.get_channel(int(vc_id))
        if channel is None:
            player = self._get_player(guild)
            channel = getattr(player, "channel", None)
        if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
            return None
        me = guild.me
        if me is None:
            return None
        perms = channel.permissions_for(me)
        if not perms.connect or not perms.speak:
            log.warning(
                "Missing connect/speak permission in %s (%s)", channel.id, guild.id
            )
            return None
        return channel

    async def _auto_deafen(self, audio: Optional[commands.Cog], guild: discord.Guild) -> bool:
        if audio is not None:
            with contextlib.suppress(Exception):
                return bool(await audio.config.guild(guild).auto_deafen())
        return True

    def _reset_error_state(self, guild_id: int) -> None:
        """Clear Audio's error counter so the next single error is not fatal.

        Without this the counter is still >= 5, so the very next track error
        would close the player again immediately.
        """
        audio = self.bot.get_cog("Audio")
        self._error_exit.pop(guild_id, None)
        if audio is None:
            return
        for attr in ("_error_counter", "_error_timer"):
            counter = getattr(audio, attr, None)
            if isinstance(counter, dict):
                with contextlib.suppress(Exception):
                    counter[guild_id] = 0
        marker = getattr(audio, "_disconnected_players", None)
        if isinstance(marker, dict):
            with contextlib.suppress(Exception):
                marker.pop(guild_id, None)

    async def _notice(self, guild: discord.Guild, text: str) -> None:
        if not await self.config.guild(guild).notify():
            return
        channel_id = await self.config.guild(guild).notify_channel()
        channel = guild.get_channel_or_thread(int(channel_id)) if channel_id else None
        if channel is None:
            channel = guild.system_channel
        if channel is None or guild.me is None:
            return
        perms = channel.permissions_for(guild.me)
        if not perms.send_messages:
            return
        with contextlib.suppress(discord.HTTPException):
            await channel.send(text, allowed_mentions=discord.AllowedMentions.none())

    # -------------------------------------------------------------- watchdogs

    @tasks.loop(seconds=CACHE_SECONDS)
    async def _cache_loop(self) -> None:
        self._install_hook()
        if not self.bot.is_ready():
            return
        for player in list(lavalink.all_players()):
            guild = getattr(player, "guild", None)
            if guild is None:
                continue
            guild_conf = self.config.guild(guild)
            if not (
                await guild_conf.enabled() or await guild_conf.watchdog()
            ):
                continue
            channel = getattr(player, "channel", None)
            notify_id = None
            with contextlib.suppress(Exception):
                notify_id = player.fetch("notify_channel")
            if channel is not None and channel.id != self._vc_cache.get(guild.id):
                self._vc_cache[guild.id] = channel.id
                await guild_conf.vc_id.set(channel.id)
            if notify_id and notify_id != self._notify_cache.get(guild.id):
                self._notify_cache[guild.id] = notify_id
                await guild_conf.notify_channel.set(notify_id)

    @_cache_loop.before_loop
    async def _before_cache_loop(self) -> None:
        await self.bot.wait_until_red_ready()

    @tasks.loop(minutes=WATCHDOG_MINUTES)
    async def _watchdog_loop(self) -> None:
        if not self.bot.is_ready():
            return
        for guild in list(self.bot.guilds):
            try:
                if not await self.config.guild(guild).enabled():
                    continue
                if not await self.config.guild(guild).watchdog():
                    continue
                if await self.bot.cog_disabled_in_guild(self, guild):
                    continue
                await self._watchdog_guild(guild)
            except Exception:
                log.exception("Autoplay guard watchdog failed for guild %s", guild.id)

    @_watchdog_loop.before_loop
    async def _before_watchdog_loop(self) -> None:
        await self.bot.wait_until_red_ready()

    async def _watchdog_guild(self, guild: discord.Guild) -> None:
        """Nudge autoplay when the guild silently ended up without a track."""
        running = self._tasks.get(guild.id)
        if running is not None and not running.done():
            return
        player = self._get_player(guild)
        if player is None or not self._player_healthy(player):
            # Bot is not in a voice channel at all - only rebuild it when we
            # know where it used to be.
            if not await self.config.guild(guild).vc_id():
                return
            if guild.voice_client is not None:
                return
        else:
            if player.paused:
                return
            if player.current is not None or player.queue:
                return
        ok, why = await self._maybe_handle(guild, reason="watchdog")
        if ok:
            log.info("Watchdog: no playback in guild %s, nudging autoplay", guild.id)
        else:
            log.verbose(
                "Watchdog: no playback in guild %s, not nudging: %s", guild.id, why
            )

    # -------------------------------------------------------------- listeners

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if self.bot.user is None or member.id != self.bot.user.id:
            return
        guild = member.guild
        if after.channel is None:
            # Deliberately keep the last known channel: the error shutdown
            # disconnects first and notifies us afterwards.
            return
        guild_conf = self.config.guild(guild)
        if not (await guild_conf.enabled() or await guild_conf.watchdog()):
            return
        if after.channel.id == self._vc_cache.get(guild.id):
            return
        self._vc_cache[guild.id] = after.channel.id
        await guild_conf.vc_id.set(after.channel.id)

    # --------------------------------------------------------------- commands

    @commands.group(name="autoplayguard", aliases=["apg"], invoke_without_command=True)
    @commands.guild_only()
    async def autoplayguard(self, ctx: commands.Context) -> None:
        """Show the autoplay guard state of this server."""
        await ctx.send(embed=await self._status_embed(ctx.guild))

    @autoplayguard.command(name="enable")
    @commands.admin_or_permissions(manage_guild=True)
    async def autoplayguard_enable(self, ctx: commands.Context) -> None:
        """Enable automatic autoplay restarts on this server."""
        await self.config.guild(ctx.guild).enabled.set(True)
        self._install_hook()
        await ctx.send(
            "Autoplay guard enabled. "
            "Play something with autoplay once so the voice channel gets remembered."
        )

    @autoplayguard.command(name="disable")
    @commands.admin_or_permissions(manage_guild=True)
    async def autoplayguard_disable(self, ctx: commands.Context) -> None:
        """Disable automatic autoplay restarts on this server."""
        await self.config.guild(ctx.guild).enabled.set(False)
        await ctx.send("Autoplay guard disabled. Audio behaves like before.")

    @autoplayguard.command(name="notify")
    @commands.admin_or_permissions(manage_guild=True)
    async def autoplayguard_notify(self, ctx: commands.Context) -> None:
        """Toggle the short message posted after a restart."""
        current = await self.config.guild(ctx.guild).notify()
        await self.config.guild(ctx.guild).notify.set(not current)
        await ctx.send(
            f"Restart messages {'disabled' if current else 'enabled'}."
        )

    @autoplayguard.command(name="watchdog")
    @commands.admin_or_permissions(manage_guild=True)
    async def autoplayguard_watchdog(self, ctx: commands.Context) -> None:
        """Toggle the silent-dead-air watchdog (checks every 2 minutes)."""
        current = await self.config.guild(ctx.guild).watchdog()
        await self.config.guild(ctx.guild).watchdog.set(not current)
        if current:
            await ctx.send("Watchdog disabled.")
        else:
            await ctx.send(
                "Watchdog enabled: every 2 minutes the cog checks whether the bot "
                "sits in a voice channel with nothing playing and restarts autoplay."
            )

    @autoplayguard.command(name="maxrestarts")
    @commands.admin_or_permissions(manage_guild=True)
    async def autoplayguard_maxrestarts(
        self, ctx: commands.Context, per_hour: commands.Range[int, 1, 50]
    ) -> None:
        """Set how many restarts are allowed per hour (default 6)."""
        await self.config.guild(ctx.guild).max_restarts.set(per_hour)
        await ctx.send(f"Restart limit set to {per_hour} per hour.")

    @autoplayguard.command(name="test", aliases=["restart"])
    @commands.admin_or_permissions(manage_guild=True)
    async def autoplayguard_test(self, ctx: commands.Context) -> None:
        """Trigger a restart now, without waiting for the next error."""
        ok, reason = await self._maybe_handle(ctx.guild, force=True, record=False)
        if ok:
            await ctx.send(
                "Restart triggered – reconnecting to the voice channel and asking "
                "Audio for the next autoplay track."
            )
        else:
            await ctx.send(f"Not started: {reason}")

    async def _status_embed(self, guild: discord.Guild) -> discord.Embed:
        guild_conf = self.config.guild(guild)
        enabled = await guild_conf.enabled()
        watchdog = await guild_conf.watchdog()
        notify = await guild_conf.notify()
        limit = await guild_conf.max_restarts()
        vc_id = await guild_conf.vc_id()
        notify_id = await guild_conf.notify_channel()
        vc = guild.get_channel(int(vc_id)) if vc_id else None
        notify_channel = guild.get_channel_or_thread(int(notify_id)) if notify_id else None

        player = self._get_player(guild)
        if player is not None and self._player_healthy(player):
            current = getattr(player, "current", None)
            playback = f"playing **{getattr(current, 'title', '?')}**" if current else "idle"
        else:
            playback = "not connected"

        now = time.time()
        recent = len([s for s in self._restarts.get(guild.id, []) if now - s < 3600])

        embed = discord.Embed(
            title="Autoplay guard",
            colour=await self.bot.get_embed_colour(guild),
        )
        embed.add_field(name="Enabled", value="yes" if enabled else "no")
        embed.add_field(name="Watchdog", value="on" if watchdog else "off")
        embed.add_field(name="Messages", value="on" if notify else "off")
        embed.add_field(name="Voice channel", value=vc.mention if vc else "unknown")
        embed.add_field(
            name="Report channel",
            value=notify_channel.mention if notify_channel else "channel of last track",
        )
        embed.add_field(name="Restarts last hour", value=f"{recent}/{limit}")
        cooldown = self._cooldown_until.get(guild.id, 0.0) - now
        if cooldown > 0:
            embed.add_field(
                name="Cooldown",
                value=f"next try in {int(cooldown // 60) + 1} min",
            )
        embed.add_field(name="Player", value=playback, inline=False)
        last = self._last_result.get(guild.id)
        if last:
            embed.add_field(name="Last restart", value=last, inline=False)
        embed.set_footer(
            text="Autoplay itself has to be enabled in Audio ([p]audioset autoplay toggle)."
        )
        return embed
