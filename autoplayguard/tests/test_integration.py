"""Integration smoke test: load the cog into a real discord.py bot object.

Uses the real `commands.Bot`, real command tree and real discord.Embed.
Only Red's Config and the Audio cog are stubbed.
"""

import asyncio
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
COG_DIR = HERE.parent
sys.path.insert(0, str(COG_DIR.parent))  # repo root
sys.path.insert(0, str(HERE))            # so test_offline is importable

import discord  # noqa: E402
from discord.ext import commands  # noqa: E402

from autoplayguard import autoplayguard as m  # noqa: E402
from test_offline import Channel, Guild, StubConfig, check, FAILS  # noqa: E402
import test_offline as apg_test  # noqa: E402  (installs the lavalink stubs)

m.Config = StubConfig


class TestBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=discord.Intents.none())

    async def get_embed_colour(self, guild):
        return 0x2ECC71

    async def cog_disabled_in_guild(self, cog, guild):
        return False

    async def wait_until_red_ready(self):
        return None


class AudioCog(commands.Cog, name="Audio"):
    def __init__(self, bot):
        self.bot = bot
        self.config = None
        self.api_interface = None
        self.playlist_api = None
        self._error_counter = {}
        self._error_timer = {}
        self._disconnected_players = {}

    async def increase_error_counter(self, player):
        return False


class FakeCtx:
    def __init__(self, guild, channel):
        self.guild, self.channel = guild, channel
        self.sent = []

    async def send(self, content=None, **kwargs):
        self.sent.append((content, kwargs))


async def main():
    bot = TestBot()
    audio_cog = AudioCog(bot)
    await bot.add_cog(audio_cog)
    cog = m.AutoplayGuard(bot)
    await bot.add_cog(cog)  # runs cog_load(): hook + both loop tasks

    names = sorted(c.qualified_name for c in cog.get_commands())
    check("cog registers exactly one top-level command", names == ["autoplayguard"], names)
    check(
        "all six subcommands attached",
        sorted(cog.autoplayguard.all_commands)
        == ["disable", "enable", "maxrestarts", "notify", "restart", "test", "watchdog"],
        sorted(cog.autoplayguard.all_commands),
    )

    listeners = {name for name, _ in cog.__cog_listeners__}
    check("audio disconnect listener registered", "on_red_audio_audio_disconnect" in listeners)
    check("voice state listener registered", "on_voice_state_update" in listeners)
    check("cog_add listener registered", "on_cog_add" in listeners)
    check("loop tasks started", cog._cache_loop.is_running() and cog._watchdog_loop.is_running())
    check("hook installed on the Audio cog", cog._hook_active(audio_cog))
    req = cog.autoplayguard_enable.requires
    check(
        "enable is admin/manage-guild gated",
        int(req.privilege_level) == 3 and req.user_perms.manage_guild,
        (req.privilege_level, req.user_perms),
    )

    # real dispatch path: bot.dispatch -> Cog listener
    guild = Guild(5150)
    vc = guild.add(Channel(1001, guild))
    text = guild.add(Channel(1002, guild))
    guild.system_channel = text
    await cog.config.guild(guild).enabled.set(True)
    await cog.config.guild(guild).vc_id.set(vc.id)
    cog._error_exit[guild.id] = time.time()
    # dispatch needs bot.loop, which only exists once the bot is running
    bot._schedule_event = lambda coro, event, *a, **kw: asyncio.create_task(coro(*a, **kw))
    bot.dispatch("red_audio_audio_disconnect", guild)
    await asyncio.sleep(0.05)
    check("real dispatch starts a restart task", guild.id in cog._tasks)

    # invoke the group through its real callback
    ctx = FakeCtx(guild, text)
    await cog.autoplayguard.callback(cog, ctx)
    check("status command sends one embed", len(ctx.sent) == 1 and "embed" in ctx.sent[0][1], ctx.sent)
    embed = ctx.sent[0][1]["embed"]
    fields = {f.name: f.value for f in embed.fields}
    check(
        "status shows enabled + voice channel",
        fields.get("Enabled") == "yes" and fields.get("Voice channel") == f"<#{vc.id}>",
        fields,
    )
    check("status footer points at audioset autoplay", "audioset autoplay" in embed.footer.text)

    await cog._tasks[guild.id]
    check("dispatched restart actually replayed", apg_test.PLAYERS.get(guild.id) is not None)

    await bot.close()

    # Audio loaded *after* this cog -> on_cog_add must install the hook
    bot2 = TestBot()
    cog2 = m.AutoplayGuard(bot2)
    await bot2.add_cog(cog2)
    check("no hook before Audio exists", cog2._patched == [])
    audio2 = AudioCog(bot2)
    await bot2.add_cog(audio2)
    await asyncio.sleep(0.05)
    check("late-loaded Audio gets hooked", cog2._hook_active(audio2), cog2._patched)
    await bot2.close()

    print()
    print("FAILURES:", len(FAILS), FAILS if FAILS else "")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
