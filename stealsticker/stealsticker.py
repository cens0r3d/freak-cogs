"""Steal stickers, images and emojis into this server."""

from __future__ import annotations

import io
import logging
import re
from typing import List, NamedTuple, Optional, Tuple

import discord
from redbot.core import Config, commands
from redbot.core.utils.chat_formatting import escape

from . import media

log = logging.getLogger("red.freak_cogs.stealsticker")

__red_end_user_data_statement__ = (
    "This cog stores no user data. It keeps a single per-guild setting (who may "
    "use the commands) in Red's Config."
)

#: <:name:id> and <a:name:id> in message text
EMOJI_MARKUP = re.compile(r"<(a?):([A-Za-z0-9_]{2,32}):(\d{15,25})>")
#: https://discord.com/channels/<guild|@me>/<channel>/<message>
MESSAGE_LINK = re.compile(
    r"https?://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/channels/(\d+|@me)/(\d+)/(\d+)"
)
SNOWFLAKE = re.compile(r"\d{15,25}")

STICKER_SLOTS = {0: 5, 1: 15, 2: 30, 3: 60}
STICKER_SLOTS_MORE = 60
EMOJI_BASE_SLOTS = 50
EMOJI_SLOTS_MORE = 200
EMOJI_SLOTS_TOP = 250

ACCESS_EVERYONE = "everyone"
ACCESS_MANAGE = "manage"
ACCESS_ALIASES = {
    ACCESS_EVERYONE: ("everyone", "all", "open", "any", "members"),
    ACCESS_MANAGE: ("manage", "mods", "staff", "perms", "permissions"),
}


class StealError(Exception):
    """An expected failure with a sentence for the channel."""


class Candidate:
    """One stealable thing found on a message."""

    __slots__ = ("kind", "name", "url", "animated", "sticker_format", "note")

    def __init__(
        self,
        kind: str,
        name: str,
        url: str,
        *,
        animated: bool = False,
        sticker_format: Optional[str] = None,
        note: str = "",
    ) -> None:
        self.kind = kind
        self.name = name
        self.url = url
        self.animated = animated
        self.sticker_format = sticker_format
        self.note = note

    @property
    def label(self) -> str:
        """Short line for the picker."""
        if self.kind == "sticker":
            return f"Sticker \u00b7 {self.name}"[:100]
        if self.kind == "emoji":
            return f"Emoji \u00b7 {self.name}"[:100]
        return self.name[:100] or "image"

    @property
    def detail(self) -> str:
        """Second line for the picker."""
        if self.kind == "sticker":
            return f"{self.sticker_format.upper()} sticker"[:100]
        if self.kind == "emoji":
            return "animated emoji" if self.animated else "custom emoji"
        return (self.note or "image")[:100]


class Result(NamedTuple):
    """What ended up on the server."""

    kind: str
    name: str
    url: str
    used: int
    limit: int
    markup: str = ""
    hint: str = ""


def human_size(size: int) -> str:
    """Render a byte count the way a file manager would."""
    value = float(size or 0)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GiB"


def can_create_expressions(perms) -> bool:
    """Whether a Permissions object allows uploading stickers and emojis."""
    return bool(
        getattr(perms, "create_expressions", False)
        or getattr(perms, "manage_expressions", False)
        or getattr(perms, "manage_emojis_and_stickers", False)
    )


def sticker_limit(guild) -> int:
    """How many stickers the guild may hold at its boost level."""
    features = getattr(guild, "features", None) or ()
    if "MORE_STICKERS" in features:
        return STICKER_SLOTS_MORE
    tier = int(getattr(guild, "premium_tier", 0) or 0)
    return STICKER_SLOTS.get(tier, STICKER_SLOTS[0])


def emoji_limit(guild) -> int:
    """How many static (and, separately, animated) emojis the guild may hold."""
    tier = int(getattr(guild, "premium_tier", 0) or 0)
    features = getattr(guild, "features", None) or ()
    base = EMOJI_BASE_SLOTS * (tier + 1)
    if "MORE_EMOJI" in features:
        return max(base, EMOJI_SLOTS_MORE)
    if tier >= 3:
        return EMOJI_SLOTS_TOP
    return base


def emoji_candidate(animated: bool, name: str, emoji_id: int) -> Candidate:
    """A custom emoji as a downloadable candidate."""
    extension = "gif" if animated else "png"
    return Candidate(
        "emoji",
        name,
        f"https://cdn.discordapp.com/emojis/{emoji_id}.{extension}?size=128",
        animated=animated,
        note="animated emoji" if animated else "custom emoji",
    )


def parse_source(raw: Optional[str]) -> Tuple[Optional[tuple], Optional[str]]:
    """Split the command argument into a source reference and an optional name.

    The reference is ``None`` (use the replied message), ``("link", guild_id,
    channel_id, message_id)``, ``("id", message_id)`` or ``("emoji", matches)``
    for custom emoji markup pasted straight into the command.
    """
    text = (raw or "").strip()
    if not text:
        return None, None

    matches = list(EMOJI_MARKUP.finditer(text))
    if matches:
        leftover = re.sub(r"\s+", " ", EMOJI_MARKUP.sub(" ", text)).strip()
        return ("emoji", matches), (leftover or None)

    parts = text.split(None, 1)
    first = parts[0]
    rest = parts[1].strip() if len(parts) > 1 else ""
    link = MESSAGE_LINK.match(first)
    if link:
        guild_id = None if link.group(1) == "@me" else int(link.group(1))
        return ("link", guild_id, int(link.group(2)), int(link.group(3))), (
            rest or None
        )
    if SNOWFLAKE.fullmatch(first):
        return ("id", int(first)), (rest or None)
    return None, text


def collect_candidates(message) -> Tuple[List[Candidate], List[str]]:
    """Everything stealable on a message, plus the reasons some items were skipped."""
    found: List[Candidate] = []
    skipped: List[str] = []
    seen_emojis = set()

    for sticker in getattr(message, "stickers", None) or []:
        sticker_format = sticker.format.name
        found.append(
            Candidate(
                "sticker",
                sticker.name,
                sticker.url,
                animated=sticker_format in ("gif", "apng"),
                sticker_format=sticker_format,
            )
        )

    for match in EMOJI_MARKUP.finditer(getattr(message, "content", "") or ""):
        emoji_id = int(match.group(3))
        if emoji_id in seen_emojis:
            continue
        seen_emojis.add(emoji_id)
        found.append(emoji_candidate(bool(match.group(1)), match.group(2), emoji_id))

    for attachment in getattr(message, "attachments", None) or []:
        filename = attachment.filename or "image"
        if not media.is_image_attachment(attachment.content_type, filename):
            continue
        if (attachment.size or 0) > media.MAX_SOURCE_BYTES:
            skipped.append(f"`{filename}` is larger than 8 MiB")
            continue
        found.append(
            Candidate(
                "image",
                filename,
                attachment.url,
                animated=bool(
                    (attachment.content_type or "").endswith("gif")
                    or filename.lower().endswith(".gif")
                ),
                note=f"{human_size(attachment.size)} \u00b7 {attachment.content_type or 'image'}",
            )
        )

    return found, skipped


def format_names(names: List[str], limit: int = 900) -> str:
    """Comma-separated names, truncated with a counter once the embed budget is spent."""
    if not names:
        return "none"
    parts: List[str] = []
    length = 0
    for position, name in enumerate(names):
        piece = escape(name, formatting=True)
        addition = len(piece) + (2 if parts else 0)
        if length + addition > limit:
            return ", ".join(parts) + f" \u2026 +{len(names) - position} more"
        parts.append(piece)
        length += addition
    return ", ".join(parts)


class CandidateSelect(discord.ui.Select):
    """The dropdown of one picker view."""

    def __init__(self, picker: "CandidatePicker") -> None:
        self.picker = picker
        super().__init__(
            placeholder="Pick what to steal",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(
                    label=candidate.label,
                    description=candidate.detail or None,
                    value=str(index),
                )
                for index, candidate in enumerate(picker.candidates)
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        picker = self.picker
        await interaction.response.defer()
        picker.stop()
        if picker.message is not None:
            try:
                await picker.message.edit(view=None)
            except discord.HTTPException:
                pass
        candidate = picker.candidates[int(self.values[0])]
        colour = await interaction.client.get_embed_color(interaction.channel)
        try:
            result = await picker.cog._deliver(
                interaction.guild,
                interaction.user,
                candidate,
                picker.target,
                picker.name_override,
            )
        except StealError as exc:
            await interaction.followup.send(
                embed=picker.cog._error_embed(colour, str(exc))
            )
        else:
            await interaction.followup.send(
                embed=picker.cog._result_embed(colour, result)
            )


class CandidatePicker(discord.ui.View):
    """Select menu shown when a message offers more than one candidate."""

    def __init__(self, cog, ctx, candidates, target, name_override):
        super().__init__(timeout=120)
        self.cog = cog
        self.invoker = ctx.author.id
        self.candidates = candidates[:25]
        self.target = target
        self.name_override = name_override
        self.message: Optional[discord.Message] = None
        self.add_item(CandidateSelect(self))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Only the member who ran the command may use the menu."""
        if interaction.user.id == self.invoker:
            return True
        await interaction.response.send_message(
            "Only the member who ran the command can pick one.", ephemeral=True
        )
        return False

    async def on_timeout(self) -> None:
        """Drop the menu when nobody picked anything."""
        if self.message is not None:
            try:
                await self.message.edit(view=None)
            except discord.HTTPException:
                pass


class StealSticker(commands.Cog):
    """Steal stickers, images and custom emojis from messages into this server."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(
            self, identifier="stealsticker", force_registration=True
        )
        self.config.register_guild(access=ACCESS_EVERYONE)

    # ------------------------------------------------------------- commands
    @commands.group(name="stealsticker", aliases=["ss"], invoke_without_command=True)
    @commands.guild_only()
    @commands.bot_has_permissions(embed_links=True)
    async def stealsticker(
        self, ctx: commands.Context, *, source: Optional[str] = None
    ):
        """Steal a sticker, image or emoji from a message into this server.

        Reply to a message and I pick what fits: a sticker becomes a server
        sticker, an image becomes a server sticker, a custom emoji becomes a
        server emoji. A message with several candidates gets a menu to choose
        from.

        Give a message link or id to reach another message, and text after it
        becomes the name (`[p]ss <link> kuscheln`). Custom emoji markup works
        straight after the command too (`[p]ss <:pepe:123456789012345>`) - if
        the emoji comes from another server where the bot cannot read messages.

        Use `[p]ss sticker` or `[p]ss emoji` to force the result type.
        """
        await self._steal(ctx, source, target=None)

    @stealsticker.command(name="sticker")
    @commands.guild_only()
    @commands.bot_has_permissions(embed_links=True)
    async def ss_sticker(self, ctx: commands.Context, *, source: Optional[str] = None):
        """Force the stolen thing to become a server sticker.

        Works with stickers, images and custom emojis; everything is scaled to
        320x320 and animated sources are kept animated if they fit in 512 KiB
        and five seconds.
        """
        await self._steal(ctx, source, target="sticker")

    @stealsticker.command(name="emoji")
    @commands.guild_only()
    @commands.bot_has_permissions(embed_links=True)
    async def ss_emoji(self, ctx: commands.Context, *, source: Optional[str] = None):
        """Force the stolen thing to become a server emoji.

        Works with custom emojis, images and stickers; everything is scaled to
        128x128 and animated sources stay animated up to 256 KiB.
        """
        await self._steal(ctx, source, target="emoji")

    @stealsticker.command(name="list", aliases=["slots"])
    @commands.guild_only()
    @commands.bot_has_permissions(embed_links=True)
    async def ss_list(self, ctx: commands.Context):
        """Show this server's stickers and emojis with the free slots."""
        guild = ctx.guild
        stickers = list(guild.stickers)
        animated = [emoji for emoji in guild.emojis if emoji.animated]
        static = [emoji for emoji in guild.emojis if not emoji.animated]
        limit = emoji_limit(guild)
        embed = discord.Embed(
            title="Sticker & emoji slots", colour=await ctx.embed_color()
        )
        embed.add_field(
            name="Stickers",
            value=f"**{len(stickers)} / {sticker_limit(guild)}**\n"
            + format_names([sticker.name for sticker in stickers]),
            inline=False,
        )
        embed.add_field(
            name="Emojis (static)",
            value=f"**{len(static)} / {limit}**\n"
            + format_names([emoji.name for emoji in static]),
            inline=False,
        )
        embed.add_field(
            name="Emojis (animated)",
            value=f"**{len(animated)} / {limit}**\n"
            + format_names([emoji.name for emoji in animated]),
            inline=False,
        )
        await ctx.send(embed=embed)

    @stealsticker.group(name="settings", aliases=["set"], invoke_without_command=True)
    @commands.guild_only()
    @commands.bot_has_permissions(embed_links=True)
    async def ss_settings(self, ctx: commands.Context):
        """Show the StealSticker settings of this server."""
        await self._send_settings(ctx)

    @ss_settings.command(name="access", aliases=["who"])
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    @commands.bot_has_permissions(embed_links=True)
    async def ss_settings_access(
        self, ctx: commands.Context, mode: Optional[str] = None
    ):
        """Set who may steal: `everyone` (default) or `manage`.

        `manage` limits the commands to members with Manage Server or the
        Expressions permission.
        """
        if mode is None:
            await self._send_settings(ctx)
            return
        choice = mode.strip().lower()
        value = None
        for key, aliases in ACCESS_ALIASES.items():
            if choice in aliases:
                value = key
                break
        if value is None:
            colour = await ctx.embed_color()
            await ctx.send(
                embed=self._error_embed(colour, "Pick `everyone` or `manage`.")
            )
            return
        await self.config.guild(ctx.guild).access.set(value)
        await self._send_settings(ctx)

    # ------------------------------------------------------------- plumbing
    async def _steal(
        self, ctx: commands.Context, source: Optional[str], target: Optional[str]
    ):
        if not await self._allowed(ctx):
            return
        colour = await ctx.embed_color()
        try:
            ref, name = parse_source(source)
            if ref is not None and ref[0] == "emoji":
                candidates = [
                    emoji_candidate(
                        bool(match.group(1)), match.group(2), int(match.group(3))
                    )
                    for match in ref[1]
                ]
                skipped: List[str] = []
            else:
                message = await self._resolve_message(ctx, ref)
                candidates, skipped = collect_candidates(message)
        except StealError as exc:
            await ctx.send(embed=self._error_embed(colour, str(exc)))
            return

        if not candidates:
            if len(skipped) == 1:
                detail = skipped[0]
            elif skipped:
                detail = "\n".join(f"- {note}" for note in skipped)
            else:
                detail = (
                    "That message has no sticker, image or custom emoji to steal. "
                    f"See `{ctx.clean_prefix}help ss` for what works."
                )
            await ctx.send(embed=self._error_embed(colour, detail))
            return

        if len(candidates) == 1:
            await self._deliver_and_answer(ctx, candidates[0], target, name)
            return

        picker = CandidatePicker(self, ctx, candidates, target, name)
        embed = discord.Embed(
            title="Which one?",
            description=f"That message has **{len(candidates)}** things to steal. Pick one within two minutes.",
            colour=colour,
        )
        picker.message = await ctx.send(embed=embed, view=picker)

    async def _deliver_and_answer(self, ctx, candidate, target, name) -> None:
        colour = await ctx.embed_color()
        async with ctx.typing():
            try:
                result = await self._deliver(
                    ctx.guild, ctx.author, candidate, target, name
                )
            except StealError as exc:
                embed = self._error_embed(colour, str(exc))
            else:
                embed = self._result_embed(colour, result)
        await ctx.send(embed=embed)

    async def _allowed(self, ctx: commands.Context) -> bool:
        mode = await self.config.guild(ctx.guild).access()
        if mode != ACCESS_MANAGE:
            return True
        perms = ctx.author.guild_permissions
        if perms.administrator or perms.manage_guild or can_create_expressions(perms):
            return True
        colour = await ctx.embed_color()
        await ctx.send(
            embed=self._error_embed(
                colour,
                "Only members with **Manage Server** or the **Expressions** permission can steal "
                f"stickers here. An admin can open it up with `{ctx.clean_prefix}ss settings access everyone`.",
            )
        )
        return False

    async def _resolve_message(self, ctx: commands.Context, ref):
        if ref is None:
            reference = ctx.message.reference
            if reference is None:
                raise StealError(
                    "Reply to a message, or give a message link or id after the command."
                )
            resolved = reference.resolved
            if isinstance(resolved, discord.Message):
                return resolved
            try:
                return await ctx.channel.fetch_message(reference.message_id)
            except discord.HTTPException as exc:
                raise StealError("The replied message is no longer available.") from exc

        if ref[0] == "id":
            try:
                return await ctx.channel.fetch_message(ref[1])
            except discord.NotFound as exc:
                raise StealError(
                    "No message with that id in this channel. Paste a message link to reach another channel."
                ) from exc
            except discord.HTTPException as exc:
                raise StealError("I cannot read that message here.") from exc

        _, guild_id, channel_id, message_id = ref
        if guild_id is not None and guild_id != ctx.guild.id:
            raise StealError("That message link points to another server.")
        channel = ctx.guild.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except discord.HTTPException as exc:
                raise StealError("I cannot reach the channel in that link.") from exc
        try:
            return await channel.fetch_message(message_id)
        except discord.NotFound as exc:
            raise StealError("That message no longer exists.") from exc
        except discord.Forbidden as exc:
            raise StealError("I have no permission to read that channel.") from exc
        except discord.HTTPException as exc:
            raise StealError("I could not read that message.") from exc

    async def _deliver(
        self, guild, author, candidate: Candidate, target, name
    ) -> Result:
        kind = target or ("sticker" if candidate.kind != "emoji" else "emoji")
        if candidate.kind == "sticker" and candidate.sticker_format == "lottie":
            raise StealError(
                "Lottie stickers are vector animations that only verified or partnered "
                "servers can upload - this one cannot be converted."
            )
        problem = self._permission_problem(guild)
        if problem is None:
            if kind == "sticker":
                problem = self._sticker_slot_problem(guild)
            else:
                problem = self._emoji_slot_problem(guild, candidate)
        if problem:
            raise StealError(problem)

        try:
            data = await self.bot.http.get_from_cdn(candidate.url)
        except discord.NotFound as exc:
            raise StealError("The source file has expired or was deleted.") from exc
        except discord.HTTPException as exc:
            raise StealError("I could not download the source file.") from exc
        if len(data) > media.MAX_SOURCE_BYTES:
            raise StealError("The source file is larger than 8 MiB.")

        if kind == "sticker":
            return await self._create_sticker(guild, author, candidate, data, name)
        return await self._create_emoji(guild, author, candidate, data, name)

    def _permission_problem(self, guild) -> Optional[str]:
        me = guild.me
        if me is not None and not can_create_expressions(me.guild_permissions):
            return (
                "I need the **Create Expressions** permission (Server Settings \u2192 Roles) "
                "to upload stickers and emojis."
            )
        return None

    def _sticker_slot_problem(self, guild) -> Optional[str]:
        used = len(guild.stickers)
        limit = sticker_limit(guild)
        if used >= limit:
            return (
                f"This server's sticker slots are full ({used}/{limit}). "
                "Boost the server for more slots, or delete one first."
            )
        return None

    def _emoji_slot_problem(self, guild, candidate: Candidate) -> Optional[str]:
        animated = candidate.animated
        limit = emoji_limit(guild)
        used = sum(1 for emoji in guild.emojis if emoji.animated == animated)
        if used >= limit:
            word = "animated " if animated else ""
            return f"This server's {word}emoji slots are full ({used}/{limit})."
        return None

    async def _create_sticker(
        self, guild, author, candidate: Candidate, data: bytes, name
    ) -> Result:
        try:
            prepared = media.prepare_sticker(data)
        except media.MediaError as exc:
            raise StealError(f"I cannot turn that into a sticker: {exc}.") from exc
        used = len(guild.stickers)
        limit = sticker_limit(guild)
        sticker_name = media.sanitize_sticker_name(name or candidate.name)
        try:
            sticker = await guild.create_sticker(
                name=sticker_name,
                description="",
                emoji=sticker_name,
                file=discord.File(
                    io.BytesIO(prepared.data),
                    filename=f"{sticker_name}.{prepared.extension}",
                ),
                reason=f"Sticker stolen by {author} with StealSticker",
            )
        except discord.Forbidden as exc:
            raise StealError(
                "Discord refused the sticker upload - the bot lacks the **Create Expressions** "
                "permission."
            ) from exc
        except discord.HTTPException as exc:
            log.warning("Sticker upload failed", exc_info=exc)
            raise StealError(f"Discord rejected the sticker: {exc}") from exc
        hint = ""
        if candidate.animated and not prepared.animated:
            hint = "The animation was too large or too long, so only the first frame was kept."
        return Result("sticker", sticker.name, sticker.url, used + 1, limit, hint=hint)

    async def _create_emoji(
        self, guild, author, candidate: Candidate, data: bytes, name
    ) -> Result:
        try:
            prepared = media.prepare_emoji(data)
        except media.MediaError as exc:
            raise StealError(f"I cannot turn that into an emoji: {exc}.") from exc
        limit = emoji_limit(guild)
        used = sum(1 for emoji in guild.emojis if emoji.animated == prepared.animated)
        if used >= limit:
            word = "animated " if prepared.animated else ""
            raise StealError(
                f"This server's {word}emoji slots are full ({used}/{limit})."
            )
        emoji_name = media.sanitize_emoji_name(name or candidate.name)
        try:
            emoji = await guild.create_custom_emoji(
                name=emoji_name,
                image=prepared.data,
                reason=f"Emoji stolen by {author} with StealSticker",
            )
        except discord.Forbidden as exc:
            raise StealError(
                "Discord refused the emoji upload - the bot lacks the **Create Expressions** permission."
            ) from exc
        except discord.HTTPException as exc:
            log.warning("Emoji upload failed", exc_info=exc)
            raise StealError(f"Discord rejected the emoji: {exc}") from exc
        hint = ""
        if candidate.animated and not prepared.animated:
            hint = "The animation was too large, so only the first frame was kept."
        return Result("emoji", emoji.name, emoji.url, used + 1, limit, str(emoji), hint)

    async def _send_settings(self, ctx: commands.Context) -> None:
        access = await self.config.guild(ctx.guild).access()
        prefix = ctx.clean_prefix
        value = (
            "everyone - every member may steal"
            if access == ACCESS_EVERYONE
            else "manage - only members with Manage Server or Expressions"
        )
        embed = discord.Embed(
            title="StealSticker settings", colour=await ctx.embed_color()
        )
        embed.add_field(name="Access", value=value, inline=False)
        embed.add_field(
            name="Change it",
            value=f"`{prefix}ss settings access everyone|manage`",
            inline=False,
        )
        embed.add_field(
            name="Commands",
            value=(
                f"`{prefix}ss` - steal from the replied message or a link\n"
                f"`{prefix}ss sticker` / `{prefix}ss emoji` - force the result\n"
                f"`{prefix}ss list` - slots and names"
            ),
            inline=False,
        )
        await ctx.send(embed=embed)

    @staticmethod
    def _error_embed(colour, text: str) -> discord.Embed:
        return discord.Embed(description=text, colour=colour)

    @staticmethod
    def _result_embed(colour, result: Result) -> discord.Embed:
        if result.kind == "sticker":
            embed = discord.Embed(
                title="Sticker stolen",
                description=(
                    f"{escape(result.name, formatting=True)} is now a sticker on this server.\n"
                    f"Slots: **{result.used} / {result.limit}**"
                ),
                colour=colour,
            )
        else:
            embed = discord.Embed(
                title="Emoji stolen",
                description=(
                    f"{result.markup} `:{result.name}:` is now an emoji on this server.\n"
                    f"Slots: **{result.used} / {result.limit}**"
                ),
                colour=colour,
            )
        if result.hint:
            embed.description += f"\n{result.hint}"
        embed.set_thumbnail(url=result.url)
        return embed
