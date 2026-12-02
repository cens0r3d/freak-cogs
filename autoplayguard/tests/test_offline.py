"""Offline harness for the autoplayguard cog.

Drives the real cog code against stubbed Red/Audio/lavalink objects:
config, error hook, restart, retries, rate limit, watchdog, permission check.
Run inside the bot's venv:  python autoplayguard/tests/test_offline.py
"""

import asyncio
import sys
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
COG_DIR = HERE.parent
sys.path.insert(0, str(COG_DIR.parent))  # repo root, so `autoplayguard` imports

import discord  # noqa: E402
import lavalink  # noqa: E402

from autoplayguard import autoplayguard as m  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(("PASS  " if cond else "FAIL  ") + name + (f"   [{extra}]" if extra else ""))
    if not cond:
        FAILS.append(name)


# --------------------------------------------------------------------- stubs
class Accessor:
    def __init__(self, store, key):
        self.store, self.key = store, key

    async def __call__(self):
        return self.store[self.key]

    async def set(self, value):
        self.store[self.key] = value


class GuildConf:
    def __init__(self, store):
        self.store = store

    def __getattr__(self, item):
        if item.startswith("_"):
            raise AttributeError(item)
        return Accessor(self.store, item)


class StubConfig:
    defaults = {}
    all_guilds = {}

    def __init__(self):
        pass

    def register_guild(self, **kwargs):
        type(self).defaults = dict(kwargs)

    def guild(self, guild):
        store = type(self).all_guilds.setdefault(guild.id, dict(type(self).defaults))
        return GuildConf(store)

    @classmethod
    def get_conf(cls, *args, **kwargs):
        return cls()


m.Config = StubConfig

SENT = []


class Perms:
    connect = speak = send_messages = True


class Channel(discord.VoiceChannel):
    # Real VoiceChannel subclass so `_target_vc()`'s isinstance check passes.
    def __init__(self, cid, guild, perms=None):
        self.id, self.guild = cid, guild
        self._perms = perms or Perms()

    def permissions_for(self, member):
        return self._perms

    async def send(self, text=None, **kwargs):
        SENT.append((self.id, text))


class Me:
    id = 999
    bot = True
    voice = types.SimpleNamespace(channel=None)


class Guild:
    def __init__(self, gid):
        self.id, self.name, self.me = gid, f"guild-{gid}", Me()
        self.voice_client = None
        self.system_channel = None
        self.channels = {}

    def add(self, channel):
        self.channels[channel.id] = channel
        return channel

    def get_channel(self, cid):
        return self.channels.get(cid)

    def get_channel_or_thread(self, cid):
        return self.channels.get(cid)


class Node:
    ready = True


class Track:
    def __init__(self, title):
        self.title = title
        self.extras = {}


class Player:
    def __init__(self, guild, channel):
        self.guild, self.channel, self.node = guild, channel, Node()
        self.queue, self.current, self.paused = [], None, False
        self._store = {}

    def store(self, key, value):
        self._store[key] = value

    def fetch(self, key, default=None):
        return self._store.get(key, default)

    def add(self, requester, track):
        self.queue.append(track)


PLAYERS = {}


async def fake_connect(channel, *, self_deaf=False):
    if not channel:
        raise RuntimeError("no channel")
    player = Player(channel.guild, channel)
    PLAYERS[channel.guild.id] = player
    return player


def fake_get_player(guild_id):
    if guild_id not in PLAYERS:
        raise lavalink.PlayerNotFound("nope")
    return PLAYERS[guild_id]


lavalink.connect = fake_connect
lavalink.get_player = fake_get_player
lavalink.all_players = lambda: list(PLAYERS.values())


class ApiInterface:
    def __init__(self):
        self.calls = 0
        self.fail_times = 0

    async def autoplay(self, player, playlist_api):
        self.calls += 1
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("TrackEnqueueError: node is being restarted")
        track = Track(f"autoplay-track-{self.calls}")
        player.add(player.guild.me, track)
        if not player.current:
            player.current = player.queue.pop(0) if player.queue else None


class AudioConfig:
    def __init__(self, store):
        self.store = store

    def guild(self, guild):
        return GuildConf(self.store.setdefault(guild.id, {"auto_deafen": True}))


class Audio:
    """Mimics redbot.cogs.audio.core.Audio for the parts we touch."""

    def __init__(self):
        self._error_counter = {}
        self._error_timer = {}
        self._disconnected_players = {}
        self.api_interface = ApiInterface()
        self.playlist_api = object()
        self.config = AudioConfig({})

    async def increase_error_counter(self, player):
        guild_id = player.channel.guild.id
        self._error_counter[guild_id] = self._error_counter.get(guild_id, 0) + 1
        return self._error_counter[guild_id] >= 5


class Bot:
    def __init__(self, audio):
        self._audio = audio
        self.user = types.SimpleNamespace(id=999)
        self.guilds = []

    def get_cog(self, name):
        return self._audio if name == "Audio" else None

    async def cog_disabled_in_guild(self, cog, guild):
        return False

    async def wait_until_red_ready(self):
        return None

    def is_ready(self):
        return True

    async def get_embed_colour(self, guild):
        return 0x2ECC71


# --------------------------------------------------------------------- tests
async def main():
    m.RESTART_DELAY = 0
    m.RETRY_DELAYS = (0, 0, 0)

    audio = Audio()
    bot = Bot(audio)
    guild = Guild(4242)
    bot.guilds.append(guild)
    vc = guild.add(Channel(777, guild))
    text = guild.add(Channel(888, guild))
    guild.system_channel = text

    cog = m.AutoplayGuard(bot)
    await cog.cog_load()
    check("hook installed as a plain function", not hasattr(audio.increase_error_counter, "__self__"))
    check("original method kept for restore", any(a is audio for a, _ in cog._patched))

    # 1. disabled by default -> no restart
    SENT.clear()
    PLAYERS.clear()
    for _ in range(5):
        await audio.increase_error_counter(Player(guild, vc))
    ok, why = await cog._maybe_handle(guild, reason="error")
    check("disabled guild ignores errors", (ok, why) == (False, "not enabled on this server"), why)

    await cog.config.guild(guild).enabled.set(True)
    await cog.config.guild(guild).vc_id.set(vc.id)
    await cog.config.guild(guild).notify_channel.set(text.id)

    # 2. manual stop (no error marker) -> ignored
    ok, why = await cog._maybe_handle(guild, reason="error")
    check("manual [p]stop is ignored", (ok, why) == (False, "not an error shutdown"), why)

    # 3. real error shutdown -> restart
    PLAYERS.clear()
    SENT.clear()
    audio._error_counter.pop(guild.id, None)
    player = Player(guild, vc)
    early = False
    for _ in range(5):
        early = await audio.increase_error_counter(player)
    check("5th error returns True (real trigger)", early is True)
    PLAYERS.pop(guild.id, None)  # Audio disconnected it
    ok, why = await cog._maybe_handle(guild, reason="error")
    check("error exit schedules a restart", ok, why)
    await cog._tasks[guild.id]
    new_player = PLAYERS.get(guild.id)
    check("player was recreated", new_player is not None and new_player.channel is vc)
    check("autoplay was asked for a track", audio.api_interface.calls == 1, audio.api_interface.calls)
    check("track is now current", new_player is not None and getattr(new_player.current, "title", "").startswith("autoplay-track"))
    check("notify channel stored on player", new_player is not None and new_player.fetch("notify_channel") == text.id)
    check("error counter reset for a calm next error", audio._error_counter.get(guild.id, 0) == 0)
    check("one message posted", len(SENT) == 1 and "restarted" in (SENT[0][1] or ""), SENT)
    check("vc remembered in config", await cog.config.guild(guild).vc_id() == vc.id)

    # 4. autoplay failing twice then succeeding -> retry works
    PLAYERS.clear()
    SENT.clear()
    audio.api_interface.calls = 0
    audio.api_interface.fail_times = 2
    ok, why = await cog._maybe_handle(guild, force=True, record=False)
    await cog._tasks[guild.id]
    check("retries after failures", audio.api_interface.calls == 3, audio.api_interface.calls)
    check("retry ended with a playing track", PLAYERS[guild.id].current is not None)

    # 5. autoplay always failing -> 4 attempts, alert, no track
    PLAYERS.clear()
    SENT.clear()
    audio.api_interface.calls = 0
    audio.api_interface.fail_times = 99
    ok, why = await cog._maybe_handle(guild, force=True, record=False)
    await cog._tasks[guild.id]
    check("gives up after 4 attempts", audio.api_interface.calls == 4, audio.api_interface.calls)
    check("failure alert posted", any("failed to restart" in (t or "") for _, t in SENT), SENT)
    audio.api_interface.fail_times = 0
    audio.api_interface.calls = 0

    # 6. rate limit
    await cog.config.guild(guild).max_restarts.set(2)
    cog._restarts[guild.id] = []
    results = []
    for _ in range(3):
        PLAYERS.clear()
        ok, why = await cog._maybe_handle(guild, force=True, record=True)
        await cog._tasks[guild.id]
        results.append((ok, why))
    check("2 restarts allowed", results[0][0] and results[1][0], results[:2])
    check("3rd restart blocked by limit", not results[2][0] and "rate limit" in results[2][1], results[2])
    await cog.config.guild(guild).max_restarts.set(6)
    cog._restarts[guild.id] = []

    # 7. no voice channel known -> clear error, no crash
    PLAYERS.clear()
    await cog.config.guild(guild).vc_id.set(None)
    ok, why = await cog._maybe_handle(guild, force=True, record=False)
    await cog._tasks[guild.id]
    check("no channel known -> reported, not crashed", cog._last_result[guild.id].startswith("failed"), cog._last_result[guild.id])

    # 8. permissions missing -> refuses to join
    await cog.config.guild(guild).vc_id.set(vc.id)
    vc._perms = Perms()
    vc._perms.connect = False
    check("no connect permission -> no channel", await cog._target_vc(guild) is None)
    vc._perms.connect = True

    # 9. watchdog: idle player with empty queue -> nudged
    PLAYERS.clear()
    idle = Player(guild, vc)
    PLAYERS[guild.id] = idle
    audio.api_interface.calls = 0
    await cog.config.guild(guild).watchdog.set(True)
    await cog._watchdog_guild(guild)
    task = cog._tasks.get(guild.id)
    if task:
        await task
    check("watchdog nudged autoplay", audio.api_interface.calls >= 1 and idle.current is not None)

    # 10. watchdog: paused player -> left alone
    idle.paused = True
    audio.api_interface.calls = 0
    await cog._watchdog_guild(guild)
    check("watchdog respects pause", audio.api_interface.calls == 0)

    # 11. watchdog: not enabled -> nothing
    idle.paused = False
    await cog.config.guild(guild).enabled.set(False)
    audio.api_interface.calls = 0
    await cog._watchdog_guild(guild)
    check("watchdog only for enabled guilds", audio.api_interface.calls == 0)

    # 12. voice state tracking
    await cog.config.guild(guild).enabled.set(True)
    await cog.config.guild(guild).vc_id.set(None)
    cog._vc_cache.pop(guild.id, None)
    member = types.SimpleNamespace(id=999, guild=guild)
    await cog.on_voice_state_update(member, types.SimpleNamespace(channel=None), types.SimpleNamespace(channel=vc))
    check("join is remembered", await cog.config.guild(guild).vc_id() == vc.id)
    await cog.on_voice_state_update(member, types.SimpleNamespace(channel=vc), types.SimpleNamespace(channel=None))
    check("leave keeps the last channel (needed after error exit)", await cog.config.guild(guild).vc_id() == vc.id)

    # 13. unload restores Audio's method
    original = audio.increase_error_counter
    await cog.cog_unload()
    check("cog_unload restores Audio.increase_error_counter", audio.increase_error_counter.__func__ is Audio.increase_error_counter)

    print()
    print("FAILURES:", len(FAILS), FAILS if FAILS else "")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
