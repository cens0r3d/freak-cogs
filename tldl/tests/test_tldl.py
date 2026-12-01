"""Unit tests for the pure helpers of the TLDL cog.

Run from the repository root with the bot's interpreter:

    ~/redenv/bin/python -m pytest tldl/tests -q
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

#: Loaded by path: pytest puts this folder on sys.path, which would otherwise
#: make ``import tldl`` resolve to the module file instead of the package.
MODULE_PATH = Path(__file__).resolve().parents[1] / "tldl.py"
spec = importlib.util.spec_from_file_location("tldl_under_test", MODULE_PATH)
assert spec is not None and spec.loader is not None
tldl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tldl)

AudioClip = tldl.AudioClip
TLDL = tldl.TLDL
emoji_matches = tldl.emoji_matches
humanize_cost = tldl.humanize_cost
humanize_seconds = tldl.humanize_seconds
is_audio_attachment = tldl.is_audio_attachment
is_voice_attachment = tldl.is_voice_attachment
parse_window = tldl.parse_window
trim = tldl.trim


class FakeEmoji:
    def __init__(self, name: str) -> None:
        self.name = name

    def __str__(self) -> str:
        return f"<:{self.name}:1234>"


class FakeAttachment:
    def __init__(self, name="voice-message.ogg", content_type="audio/ogg", voice=True, ident=1):
        self.filename = name
        self.content_type = content_type
        self.url = "https://cdn.discordapp.com/attachments/1/2/" + name
        self.size = 1234
        self.duration = 8.4
        self.id = ident
        self._voice = voice

    def is_voice_message(self) -> bool:
        return self._voice


class FakeSnapshot:
    def __init__(self, attachments, content="", cached_message=None):
        self.attachments = attachments
        self.content = content
        self.cached_message = cached_message


class FakeAuthor:
    def __init__(self, name):
        self.display_name = name


class FakeMessage:
    def __init__(self, attachments=(), snapshots=(), author="drangsal", content=""):
        self.attachments = list(attachments)
        self.message_snapshots = list(snapshots)
        self.author = FakeAuthor(author)
        self.content = content


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(0, "0s"), (8.4, "8s"), (59.6, "1m"), (125, "2m 5s"), (3600, "1h"), (3900, "1h 5m"), (None, "0s")],
)
def test_humanize_seconds(seconds, expected):
    assert humanize_seconds(seconds) == expected


def test_humanize_cost_stays_readable():
    assert humanize_cost(0) == "$0"
    assert humanize_cost(0.0000279) == "$0.0000279"
    assert humanize_cost(0.0005) == "$0.0005"
    assert humanize_cost(1.2345) == "$1.2345"
    assert humanize_cost(1e-9).startswith("<$")


@pytest.mark.parametrize(
    ("value", "hours"),
    [("2", 2.0), ("2h", 2.0), ("90m", 1.5), ("2m", 1 / 30), ("1d", 24.0), ("0,5h", 0.5)],
)
def test_parse_window(value, hours):
    assert parse_window(value) == pytest.approx(hours)


@pytest.mark.parametrize("value", ["", "abc", "2w", "-3h", "0s", "45s", "99d"])
def test_parse_window_rejects_nonsense(value):
    with pytest.raises(ValueError):
        parse_window(value)


def test_voice_and_audio_detection():
    voice = FakeAttachment()
    assert is_voice_attachment(voice)
    assert is_audio_attachment(voice)

    renamed = FakeAttachment(name="voice-message-2024-01-01.ogg", voice=False)
    assert is_voice_attachment(renamed)

    mp3 = FakeAttachment(name="song.mp3", content_type="audio/mpeg", voice=False)
    assert not is_voice_attachment(mp3)
    assert is_audio_attachment(mp3)

    image = FakeAttachment(name="cat.png", content_type="image/png", voice=False)
    assert not is_voice_attachment(image)
    assert not is_audio_attachment(image)


def test_emoji_matches_unicode_and_custom():
    assert emoji_matches("📝", "📝")
    assert not emoji_matches("📝", "🇩🇪")
    assert emoji_matches(FakeEmoji("transcribe"), "transcribe")
    assert emoji_matches(FakeEmoji("transcribe"), ":transcribe:")
    assert not emoji_matches(FakeEmoji("other"), "transcribe")
    assert not emoji_matches("📝", "")


def test_trim_marks_the_cut():
    assert trim("abc", 10) == "abc"
    assert trim("abcdef", 4) == "abc…"


def test_clips_from_message_reads_attachments_and_snapshots():
    normal = FakeMessage(attachments=[FakeAttachment(ident=1)])
    clips = TLDL.clips_from_message(normal)
    assert len(clips) == 1
    assert clips[0].speaker == "drangsal"
    assert clips[0].duration == 8.4

    forwarded = FakeMessage(
        attachments=[],
        snapshots=[FakeSnapshot([FakeAttachment(ident=2)], content="caption")],
        author="forwarder",
    )
    clips = TLDL.clips_from_message(forwarded)
    assert len(clips) == 1
    assert clips[0].speaker == "forwarded"
    assert clips[0].note == "caption"

    cached = FakeSnapshot(
        [FakeAttachment(ident=3)], cached_message=FakeMessage(author="original")
    )
    clips = TLDL.clips_from_message(FakeMessage(snapshots=[cached]))
    assert clips[0].speaker == "original"


def test_clips_from_message_skips_duplicates_and_images():
    duplicate = FakeAttachment(ident=7)
    message = FakeMessage(
        attachments=[duplicate, FakeAttachment(name="cat.png", content_type="image/png", voice=False)],
        snapshots=[FakeSnapshot([duplicate])],
    )
    clips = TLDL.clips_from_message(message)
    assert len(clips) == 1


def test_clips_from_message_can_accept_plain_audio():
    message = FakeMessage(attachments=[FakeAttachment(name="memo.mp3", content_type="audio/mpeg", voice=False)])
    assert TLDL.clips_from_message(message) == []
    clips = TLDL.clips_from_message(message, allow_any_audio=True)
    assert len(clips) == 1
    assert isinstance(clips[0], AudioClip)
