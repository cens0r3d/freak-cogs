"""Tests for the StealSticker cog.

Run from the repository root with the bot's interpreter:

    ~/redenv/bin/python -m pytest stealsticker/tests -q
"""

from __future__ import annotations

import asyncio
import io
import random
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from stealsticker import media  # noqa: E402
from stealsticker import stealsticker as cog_module  # noqa: E402

StealSticker = cog_module.StealSticker


# --------------------------------------------------------------- fixtures
def png_bytes(size=(64, 64), colour=(255, 0, 0, 255), mode="RGBA") -> bytes:
    img = Image.new(mode, size, colour)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def gif_bytes(frames=3, size=(200, 200), duration=100) -> bytes:
    images = [
        Image.new("RGBA", size, ((index * 40) % 256, 100, 200, 255))
        for index in range(frames)
    ]
    buf = io.BytesIO()
    images[0].save(
        buf,
        format="GIF",
        save_all=True,
        append_images=images[1:],
        duration=duration,
        loop=0,
    )
    return buf.getvalue()


def noisy_gif(frames=6, size=(320, 320), duration=100) -> bytes:
    rnd = random.Random(7)
    images = []
    for _ in range(frames):
        img = Image.new("RGB", size)
        img.putdata(
            [
                (rnd.randrange(256), rnd.randrange(256), rnd.randrange(256))
                for _ in range(size[0] * size[1])
            ]
        )
        images.append(img)
    buf = io.BytesIO()
    images[0].save(
        buf,
        format="GIF",
        save_all=True,
        append_images=images[1:],
        duration=duration,
        loop=0,
    )
    return buf.getvalue()


def apng_bytes() -> bytes:
    first = Image.new("RGBA", (64, 64), (255, 0, 0, 255))
    second = Image.new("RGBA", (64, 64), (0, 0, 255, 255))
    buf = io.BytesIO()
    first.save(
        buf, format="PNG", save_all=True, append_images=[second], duration=100, loop=0
    )
    return buf.getvalue()


class FakeEmoji:
    def __init__(self, name: str, animated: bool = False, ident: int = 1) -> None:
        self.name = name
        self.animated = animated
        self.id = ident
        self.url = f"https://cdn.discordapp.com/emojis/{ident}.png"

    def __str__(self) -> str:
        return f"<{self.name}:{self.id}>"


class FakeGuild:
    def __init__(self, stickers=(), emojis=(), tier=0, features=(), allow=True):
        self.stickers = list(stickers)
        self.emojis = list(emojis)
        self.premium_tier = tier
        self.features = set(features)
        self.me = SimpleNamespace(
            guild_permissions=SimpleNamespace(
                create_expressions=allow,
                manage_expressions=False,
                manage_emojis_and_stickers=False,
            )
        )
        self.created_stickers = []
        self.created_emojis = []

    async def create_sticker(self, *, name, description, emoji, file, reason):
        self.created_stickers.append(
            {
                "name": name,
                "description": description,
                "emoji": emoji,
                "file": file,
                "reason": reason,
            }
        )
        return SimpleNamespace(
            name=name,
            url=f"https://media.discordapp.net/stickers/{len(self.created_stickers)}.png",
        )

    async def create_custom_emoji(self, *, name, image, reason):
        self.created_emojis.append({"name": name, "image": image, "reason": reason})
        return FakeEmoji(name, ident=100 + len(self.created_emojis))


class FakeHTTP:
    def __init__(self, payload: bytes):
        self.payload = payload

    async def get_from_cdn(self, url: str) -> bytes:
        return self.payload


def make_cog(payload: bytes = b"") -> cog_module.StealSticker:
    cog = StealSticker.__new__(StealSticker)
    cog.bot = SimpleNamespace(http=FakeHTTP(payload))
    return cog


# ------------------------------------------------------------------ media
class TestPrepareSticker:
    def test_png_becomes_320_square(self):
        prepared = media.prepare_sticker(png_bytes())
        assert prepared.extension == "png"
        assert not prepared.animated
        assert len(prepared.data) <= media.STICKER_BYTES
        img = Image.open(io.BytesIO(prepared.data))
        assert img.format == "PNG"
        assert img.size == (320, 320)
        assert img.mode == "RGBA"

    def test_wide_image_is_letterboxed(self):
        wide = png_bytes(size=(2000, 500))
        prepared = media.prepare_sticker(wide)
        img = Image.open(io.BytesIO(prepared.data))
        assert img.size == (320, 320)
        top, bottom = img.getbbox()[1], img.getbbox()[3]
        assert bottom - top == 80
        assert top == 120 and bottom == 200

    def test_small_image_is_scaled_up(self):
        prepared = media.prepare_sticker(png_bytes(size=(32, 32)))
        img = Image.open(io.BytesIO(prepared.data))
        assert img.getbbox() == (0, 0, 320, 320)

    def test_fitting_gif_passes_through(self):
        data = gif_bytes(frames=3, size=(120, 120), duration=100)
        prepared = media.prepare_sticker(data)
        assert prepared.animated
        assert prepared.extension == "gif"
        assert prepared.data == data

    def test_long_gif_is_trimmed_to_five_seconds(self):
        data = gif_bytes(frames=60, size=(120, 120), duration=100)
        assert media.animation_ms(data) >= 5000
        prepared = media.prepare_sticker(data)
        assert prepared.animated and prepared.extension == "gif"
        assert media.animation_ms(prepared.data) <= media.STICKER_ANIMATED_MS
        assert media.animation_ms(prepared.data) >= 4000

    def test_oversized_gif_shrinks_or_falls_back_to_still(self):
        data = noisy_gif()
        assert len(data) > media.STICKER_BYTES
        prepared = media.prepare_sticker(data)
        assert len(prepared.data) <= media.STICKER_BYTES
        img = Image.open(io.BytesIO(prepared.data))
        assert img.size == (320, 320)

    def test_fitting_apng_passes_through(self):
        data = apng_bytes()
        assert media.is_apng(data)
        prepared = media.prepare_sticker(data)
        assert prepared.animated
        assert prepared.data == data

    def test_garbage_raises(self):
        with pytest.raises(media.MediaError):
            media.prepare_sticker(b"definitely not an image")

    def test_empty_raises(self):
        with pytest.raises(media.MediaError):
            media.prepare_sticker(b"")


class TestPrepareEmoji:
    def test_large_png_becomes_128(self):
        prepared = media.prepare_emoji(png_bytes(size=(500, 300)))
        assert prepared.extension == "png" and not prepared.animated
        assert len(prepared.data) <= media.EMOJI_BYTES
        img = Image.open(io.BytesIO(prepared.data))
        assert img.size == (128, 128)

    def test_fitting_gif_stays_animated(self):
        data = gif_bytes(frames=4, size=(128, 128))
        prepared = media.prepare_emoji(data)
        assert prepared.animated and prepared.extension == "gif"
        assert prepared.data == data

    def test_noisy_gif_respects_limit(self):
        data = noisy_gif(frames=5, size=(200, 200))
        prepared = media.prepare_emoji(data)
        assert len(prepared.data) <= media.EMOJI_BYTES
        assert prepared.extension in ("gif", "png")


class TestNames:
    @pytest.mark.parametrize(
        "raw, expected",
        [
            ("cat.png", "cat"),
            ("  My Cool Sticker  ", "My Cool Sticker"),
            ("a/b\\c:d", "a b c d"),
            ("x", "sticker"),
            ("", "sticker"),
            (None, "sticker"),
        ],
    )
    def test_sticker_names(self, raw, expected):
        assert media.sanitize_sticker_name(raw) == expected

    def test_sticker_name_is_truncated(self):
        assert len(media.sanitize_sticker_name("a" * 80)) == 30

    @pytest.mark.parametrize(
        "raw, expected",
        [
            ("Pepe Hands!.PNG", "pepe_hands"),
            ("my-emoji", "my_emoji"),
            ("x", "emoji"),
            ("___", "emoji"),
        ],
    )
    def test_emoji_names(self, raw, expected):
        assert media.sanitize_emoji_name(raw) == expected

    def test_emoji_name_is_truncated(self):
        assert len(media.sanitize_emoji_name("a" * 80)) == 32


# ---------------------------------------------------------------- parsing
class TestParseSource:
    def test_empty(self):
        assert cog_module.parse_source(None) == (None, None)
        assert cog_module.parse_source("   ") == (None, None)

    def test_plain_text_is_a_name_for_the_reply(self):
        assert cog_module.parse_source("  kuscheln ") == (None, "kuscheln")

    def test_link_with_name(self):
        ref, name = cog_module.parse_source(
            "https://discord.com/channels/111111111111111111/222222222222222222/333333333333333333 hug"
        )
        assert ref == (
            "link",
            111111111111111111,
            222222222222222222,
            333333333333333333,
        )
        assert name == "hug"

    def test_canary_and_ptb_links(self):
        ref, _ = cog_module.parse_source(
            "https://canary.discord.com/channels/@me/222222222222222222/333333333333333333"
        )
        assert ref == ("link", None, 222222222222222222, 333333333333333333)

    def test_message_id(self):
        ref, name = cog_module.parse_source("123456789012345678")
        assert ref == ("id", 123456789012345678) and name is None

    def test_emoji_markup(self):
        ref, name = cog_module.parse_source(
            "<:pepe:123456789012345678> <a:cat:987654321098765432> dickerchen"
        )
        assert ref[0] == "emoji"
        assert [(m.group(2), bool(m.group(1))) for m in ref[1]] == [
            ("pepe", False),
            ("cat", True),
        ]
        assert name == "dickerchen"

    def test_emoji_markup_alone_has_no_name(self):
        ref, name = cog_module.parse_source("<:pepe:123456789012345678>")
        assert ref[0] == "emoji" and name is None


class TestCollectCandidates:
    def fake_message(self, **overrides):
        defaults = dict(
            stickers=[],
            content="",
            attachments=[],
        )
        defaults.update(overrides)
        return SimpleNamespace(**defaults)

    def test_all_three_kinds(self):
        sticker = SimpleNamespace(
            name="wave",
            url="https://cdn/stickers/1.png",
            format=SimpleNamespace(name="png"),
        )
        attachment = SimpleNamespace(
            filename="cat.gif",
            url="https://cdn/attachments/cat.gif",
            content_type="image/gif",
            size=2048,
        )
        text = SimpleNamespace(
            filename="notes.txt",
            url="https://cdn/notes.txt",
            content_type="text/plain",
            size=10,
        )
        message = self.fake_message(
            stickers=[sticker],
            content="look <:pepe:123456789012345678> and <:pepe:123456789012345678> again",
            attachments=[attachment, text],
        )
        found, skipped = cog_module.collect_candidates(message)
        assert [c.kind for c in found] == ["sticker", "emoji", "image"]
        assert skipped == []
        assert found[2].animated
        assert found[2].label == "cat.gif"

    def test_oversized_attachment_is_skipped_with_a_reason(self):
        huge = SimpleNamespace(
            filename="big.png",
            url="https://cdn/big.png",
            content_type="image/png",
            size=media.MAX_SOURCE_BYTES + 1,
        )
        found, skipped = cog_module.collect_candidates(
            self.fake_message(attachments=[huge])
        )
        assert found == []
        assert skipped and "8 MiB" in skipped[0]

    def test_repeated_emoji_is_deduped(self):
        message = self.fake_message(content="<:ab:123456789012345678>" * 5)
        found, _ = cog_module.collect_candidates(message)
        assert len(found) == 1


class TestLimits:
    @pytest.mark.parametrize("tier, expected", [(0, 5), (1, 15), (2, 30), (3, 60)])
    def test_sticker_limits(self, tier, expected):
        guild = SimpleNamespace(premium_tier=tier, features=())
        assert cog_module.sticker_limit(guild) == expected

    def test_sticker_feature(self):
        guild = SimpleNamespace(premium_tier=0, features={"MORE_STICKERS"})
        assert cog_module.sticker_limit(guild) == 60

    @pytest.mark.parametrize("tier, expected", [(0, 50), (1, 100), (2, 150), (3, 250)])
    def test_emoji_limits(self, tier, expected):
        guild = SimpleNamespace(premium_tier=tier, features=())
        assert cog_module.emoji_limit(guild) == expected

    def test_more_emoji_feature(self):
        guild = SimpleNamespace(premium_tier=1, features={"MORE_EMOJI"})
        assert cog_module.emoji_limit(guild) == 200


class TestFormatNames:
    def test_empty(self):
        assert cog_module.format_names([]) == "none"

    def test_truncates_with_counter(self):
        text = cog_module.format_names(
            [f"name{index}" for index in range(200)], limit=40
        )
        assert text.endswith("more")
        assert len(text) < 80


# --------------------------------------------------------------- cog bits
class TestCommandSurface:
    def test_command_names(self):
        names = sorted(
            command.qualified_name for command in StealSticker.__cog_commands__
        )
        assert names == [
            "stealsticker",
            "stealsticker emoji",
            "stealsticker list",
            "stealsticker settings",
            "stealsticker settings access",
            "stealsticker sticker",
        ]

    def test_group_alias(self):
        group = next(
            c
            for c in StealSticker.__cog_commands__
            if c.qualified_name == "stealsticker"
        )
        assert group.aliases == ["ss"]


class TestDeliver:
    def test_image_becomes_sticker(self):
        cog = make_cog(png_bytes())
        guild = FakeGuild(stickers=[object(), object()])
        candidate = cog_module.Candidate(
            "image", "cat.png", "https://cdn/cat.png", note="2.0 KiB"
        )
        result = asyncio.run(cog._deliver(guild, "tester", candidate, None, None))
        assert result.kind == "sticker"
        assert result.name == "cat"
        assert (result.used, result.limit) == (3, 5)
        created = guild.created_stickers[0]
        assert created["file"].filename == "cat.png"
        assert created["emoji"] == "cat"
        assert created["description"] == ""

    def test_emoji_markup_becomes_emoji(self):
        cog = make_cog(png_bytes())
        guild = FakeGuild()
        candidate = cog_module.emoji_candidate(False, "pepe", 123456789012345678)
        result = asyncio.run(
            cog._deliver(guild, "tester", candidate, None, "Grüne Hand")
        )
        assert result.kind == "emoji"
        assert result.name == "gr_ne_hand"
        assert result.markup == "<gr_ne_hand:101>"
        assert result.url.startswith("https://cdn.discordapp.com/emojis/")
        assert guild.created_emojis[0]["image"].startswith(b"\x89PNG")
        assert (result.used, result.limit) == (1, 50)

    def test_sticker_name_override_is_used(self):
        cog = make_cog(png_bytes())
        guild = FakeGuild()
        candidate = cog_module.Candidate("image", "IMG_0042.png", "https://cdn/x.png")
        result = asyncio.run(
            cog._deliver(guild, "tester", candidate, "sticker", "  Kuschel-Katze  ")
        )
        assert result.name == "Kuschel-Katze"

    def test_forced_emoji_scales_a_sticker_down(self):
        cog = make_cog(png_bytes(size=(320, 320)))
        guild = FakeGuild()
        candidate = cog_module.Candidate(
            "sticker", "wave", "https://cdn/stickers/1.png", sticker_format="png"
        )
        result = asyncio.run(cog._deliver(guild, "tester", candidate, "emoji", None))
        assert result.kind == "emoji"
        img = Image.open(io.BytesIO(guild.created_emojis[0]["image"]))
        assert img.size == (128, 128)

    def test_lottie_is_refused(self):
        cog = make_cog(b"{}")
        guild = FakeGuild()
        candidate = cog_module.Candidate(
            "sticker", "wave", "https://cdn/stickers/1.json", sticker_format="lottie"
        )
        with pytest.raises(cog_module.StealError, match="Lottie"):
            asyncio.run(cog._deliver(guild, "tester", candidate, None, None))

    def test_full_slots_are_reported(self):
        cog = make_cog(png_bytes())
        guild = FakeGuild(stickers=[object()] * 5)
        candidate = cog_module.Candidate("image", "cat.png", "https://cdn/cat.png")
        with pytest.raises(cog_module.StealError, match=r"5/5"):
            asyncio.run(cog._deliver(guild, "tester", candidate, None, None))
        assert guild.created_stickers == []

    def test_animated_emoji_slots_are_counted_separately(self):
        cog = make_cog(gif_bytes())
        animated = [FakeEmoji(f"a{index}", animated=True) for index in range(50)]
        static = [FakeEmoji(f"s{index}", animated=False) for index in range(3)]
        guild = FakeGuild(emojis=animated + static)
        candidate = cog_module.emoji_candidate(True, "pepe", 123456789012345678)
        with pytest.raises(
            cog_module.StealError, match=r"animated emoji slots are full \(50/50\)"
        ):
            asyncio.run(cog._deliver(guild, "tester", candidate, None, None))
        # a static emoji still fits
        cog_static = make_cog(png_bytes())
        candidate_static = cog_module.emoji_candidate(False, "pepe", 123456789012345678)
        result = asyncio.run(
            cog_static._deliver(guild, "tester", candidate_static, None, None)
        )
        assert result.kind == "emoji" and result.used == 4

    def test_missing_permission_is_reported(self):
        cog = make_cog(png_bytes())
        guild = FakeGuild(allow=False)
        candidate = cog_module.Candidate("image", "cat.png", "https://cdn/cat.png")
        with pytest.raises(cog_module.StealError, match="Create Expressions"):
            asyncio.run(cog._deliver(guild, "tester", candidate, None, None))

    def test_animation_fallback_is_mentioned(self):
        data = noisy_gif()
        cog = make_cog(data)
        guild = FakeGuild()
        candidate = cog_module.Candidate(
            "image", "loop.gif", "https://cdn/loop.gif", animated=True
        )
        result = asyncio.run(cog._deliver(guild, "tester", candidate, None, None))
        prepared_animated = media.prepare_sticker(data).animated
        assert (result.hint != "") == (not prepared_animated)


class TestAllowed:
    def bind_config(self, cog, access):
        class Group:
            async def access(self):
                return access

        cog.config = SimpleNamespace(guild=lambda guild: Group())
        return cog

    def make_ctx(self, administrator=False, manage_guild=False):
        return SimpleNamespace(
            guild=SimpleNamespace(id=1),
            author=SimpleNamespace(
                guild_permissions=SimpleNamespace(
                    administrator=administrator,
                    manage_guild=manage_guild,
                    create_expressions=False,
                    manage_expressions=False,
                    manage_emojis_and_stickers=False,
                )
            ),
            clean_prefix="!",
            embed_color=self.embed_color,
            send=self.noop_send,
        )

    @staticmethod
    async def embed_color():
        return None

    async def noop_send(self, *args, **kwargs):
        return None

    def test_everyone_mode_allows_plain_member(self):
        cog = self.bind_config(make_cog(), "everyone")
        assert asyncio.run(cog._allowed(self.make_ctx())) is True

    def test_manage_mode_blocks_plain_member(self):
        cog = self.bind_config(make_cog(), "manage")
        assert asyncio.run(cog._allowed(self.make_ctx())) is False

    def test_manage_mode_allows_manage_guild(self):
        cog = self.bind_config(make_cog(), "manage")
        assert asyncio.run(cog._allowed(self.make_ctx(manage_guild=True))) is True

    def test_manage_mode_allows_administrator(self):
        cog = self.bind_config(make_cog(), "manage")
        assert asyncio.run(cog._allowed(self.make_ctx(administrator=True))) is True


# -------------------------------------------------------------- full flow
class _Typing:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeMessage:
    def __init__(self, message_id=999, **fields):
        self.id = message_id
        self.stickers = fields.get("stickers", [])
        self.content = fields.get("content", "")
        self.attachments = fields.get("attachments", [])
        self.edits = []

    async def edit(self, **kwargs):
        self.edits.append(kwargs)


class FakeChannel:
    def __init__(self, message=None):
        self.message = message
        self.sent = []

    async def fetch_message(self, message_id):
        if self.message is None or self.message.id != message_id:
            raise cog_module.discord.NotFound(
                SimpleNamespace(status=404, reason="Not Found"), "Unknown Message"
            )
        return self.message

    async def send(self, content=None, *, embed=None, view=None, **kwargs):
        self.sent.append({"content": content, "embed": embed, "view": view})
        return FakeMessage(message_id=1000 + len(self.sent))


class FakeInteraction:
    def __init__(self):
        self.deferred = False
        self.replies = []
        self.sent = []
        self.response = SimpleNamespace(defer=self._defer, send_message=self._reply)
        self.followup = SimpleNamespace(send=self._followup)
        self.client = SimpleNamespace(get_embed_color=self._colour)
        self.user = SimpleNamespace(id=42)
        self.channel = None
        self.guild = None

    async def _defer(self):
        self.deferred = True

    async def _reply(self, *args, **kwargs):
        self.replies.append((args, kwargs))

    async def _followup(self, *, embed=None, **kwargs):
        self.sent.append(embed)

    @staticmethod
    async def _colour(channel):
        return None


class TestStealFlow:
    def make_ctx(self, cog, reply_to):
        guild = SimpleNamespace(id=1)
        channel = FakeChannel(reply_to)

        async def embed_color():
            return None

        ctx = SimpleNamespace(
            guild=guild,
            channel=channel,
            author=SimpleNamespace(
                id=42,
                guild_permissions=SimpleNamespace(
                    administrator=True,
                    manage_guild=True,
                    create_expressions=False,
                    manage_expressions=False,
                    manage_emojis_and_stickers=False,
                ),
            ),
            message=SimpleNamespace(
                id=555,
                reference=SimpleNamespace(resolved=reply_to, message_id=reply_to.id),
            ),
            clean_prefix="!",
            embed_color=embed_color,
            typing=_Typing,
        )
        ctx.send = channel.send
        return ctx, channel

    def bind_config(self, cog):
        class Group:
            async def access(self):
                return "everyone"

        cog.config = SimpleNamespace(guild=lambda guild: Group())
        return cog

    def test_reply_with_one_sticker_uploads_it(self):
        cog = self.bind_config(make_cog(png_bytes()))
        sticker = SimpleNamespace(
            name="wave",
            url="https://cdn/stickers/1.png",
            format=SimpleNamespace(name="png"),
        )
        message = FakeMessage(stickers=[sticker])
        ctx, channel = self.make_ctx(cog, message)
        guild = FakeGuild()
        guild.create_sticker = self._record_sticker(guild)
        ctx.guild = guild
        asyncio.run(cog._steal(ctx, None, None))
        assert len(channel.sent) == 1
        embed = channel.sent[0]["embed"]
        assert embed.title == "Sticker stolen"
        assert "1 / 5" in embed.description
        assert guild.created_stickers[0]["name"] == "wave"

    def test_multiple_candidates_open_a_picker(self):
        cog = self.bind_config(make_cog(png_bytes()))
        sticker = SimpleNamespace(
            name="wave",
            url="https://cdn/stickers/1.png",
            format=SimpleNamespace(name="png"),
        )
        attachment = SimpleNamespace(
            filename="cat.png",
            url="https://cdn/cat.png",
            content_type="image/png",
            size=2048,
        )
        message = FakeMessage(stickers=[sticker], attachments=[attachment])
        ctx, channel = self.make_ctx(cog, message)
        asyncio.run(cog._steal(ctx, None, None))
        sent = channel.sent[0]
        assert sent["embed"].title == "Which one?"
        picker = sent["view"]
        assert len(picker.candidates) == 2
        assert len(picker.children) == 1
        assert [option.label for option in picker.children[0].options] == [
            "Sticker · wave",
            "cat.png",
        ]

        # picking the second one uploads the image
        guild = FakeGuild()
        guild.create_sticker = self._record_sticker(guild)
        interaction = FakeInteraction()
        interaction.guild = guild
        select = picker.children[0]
        select._values = ["1"]
        asyncio.run(select.callback(interaction))
        assert interaction.deferred
        assert picker.message is not None
        assert picker.message.edits and picker.message.edits[0]["view"] is None
        assert interaction.sent and interaction.sent[0].title == "Sticker stolen"

    def test_no_reply_explains_what_to_do(self):
        cog = self.bind_config(make_cog())
        message = FakeMessage()
        ctx, channel = self.make_ctx(cog, message)
        ctx.message.reference = None
        asyncio.run(cog._steal(ctx, None, None))
        assert "Reply to a message" in channel.sent[0]["embed"].description

    def test_message_id_from_another_channel_is_explained(self):
        cog = self.bind_config(make_cog())
        message = FakeMessage(message_id=777)
        ctx, channel = self.make_ctx(cog, message)
        asyncio.run(cog._steal(ctx, "888888888888888888", None))
        assert (
            "No message with that id in this channel"
            in channel.sent[0]["embed"].description
        )

    def test_foreign_guild_link_is_refused(self):
        cog = self.bind_config(make_cog())
        message = FakeMessage()
        ctx, channel = self.make_ctx(cog, message)
        asyncio.run(cog._steal(ctx, "https://discord.com/channels/222/333/444", None))
        assert "another server" in channel.sent[0]["embed"].description

    @staticmethod
    def _record_sticker(guild):
        created = guild.created_stickers

        async def create_sticker(*, name, description, emoji, file, reason):
            created.append({"name": name, "file": file})
            return SimpleNamespace(
                name=name, url="https://media.discordapp.net/stickers/9.png"
            )

        return create_sticker
