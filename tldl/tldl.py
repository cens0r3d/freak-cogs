"""Transcribe Discord voice messages with OpenRouter's speech-to-text endpoint.

A voice message is an attachment with the "voice message" flag: ``ogg/opus``
audio, a duration and a waveform. That is all this cog needs - the audio bytes
go to ``POST /api/v1/audio/transcriptions`` and the transcript comes back in the
same request, so nothing has to be downloaded to the host, decoded locally or
queued. Discogs' own voice clips are short, which keeps every call inside the
endpoint's 60 second processing budget; anything longer than ten minutes or
20 MiB is re-encoded and split with ffmpeg first.

Three ways in, all optional and independent:

* every voice message in a channel can be transcribed automatically
  (``[p]tldl auto add #channel``),
* a right click context menu entry ("Transcribe voice message", plus a private
  variant that only the invoker sees),
* a reaction with a configurable emoji (``[p]tldlset emoji``) or the
  ``[p]tldl`` command on a reply.

Forwarded voice messages arrive as a message snapshot: Discord hides the
original author, so the snapshot's attachment is transcribed and labelled as
forwarded. Nothing about users is stored - only per-guild channel settings and
a global counter of messages, audio seconds and cost.
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
import shutil
import tempfile
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple, Optional, Sequence

import aiohttp
import discord
from discord import app_commands
from redbot.core import Config, checks, commands
from redbot.core.bot import Red
from redbot.core.data_manager import cog_data_path
from redbot.core.utils import bounded_gather
from redbot.core.utils.chat_formatting import humanize_list, pagify

log = logging.getLogger("red.freak_cogs.tldl")

API_BASE = "https://openrouter.ai/api/v1"
STT_URL = f"{API_BASE}/audio/transcriptions"
CHAT_URL = f"{API_BASE}/chat/completions"
MODELS_URL = f"{API_BASE}/models"

#: OpenRouter rejects a multipart transcription above 25 MiB; keep a margin so
#: an oversized clip gets re-encoded instead of bouncing with a 413.
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
#: The transcription endpoint is bound to a 60 s processing budget, so a long
#: clip is split into pieces of this length before it is sent.
MAX_CLIP_SECONDS = 600
#: Ceiling for a download; a Discord voice message never gets near this.
MAX_DOWNLOAD_BYTES = 64 * 1024 * 1024
#: How many transcriptions run at the same time.
CONCURRENCY = 2

AUDIO_EXTENSIONS = (".ogg", ".opus", ".mp3", ".m4a", ".wav", ".flac", ".webm", ".aac")
MESSAGE_LINK_RE = re.compile(
    r"https?://(?:\w+\.)?discord(?:app)?\.com/channels/(\d+)/(\d+)/(\d+)"
)
URL_RE = re.compile(r"https?://\S+")

DEFAULT_SUMMARY_PROMPT = (
    "You summarize voice messages. The user sends one transcript, sometimes "
    "with a speaker label. Reply with two to four short sentences that keep "
    "every fact, name, number and open question from the message. Stay in the "
    "language of the transcript, do not add anything that is not in it, and do "
    "not use bullet points for a single message."
)

DEFAULT_DIGEST_PROMPT = (
    "You summarize a pile of Discord voice messages. The input is one "
    "transcript per message, prefixed with the speaker and the length. Write a "
    "compact digest in the language of the transcripts: first a one sentence "
    "overview, then the topics as short bullet points, each with the speaker "
    "who raised them. Mention decisions, dates, numbers and open questions "
    "exactly as they were said. Skip small talk and filler words, never invent "
    "content and never attribute a statement to the wrong speaker."
)

MODES = ("transcript", "summary", "both")
CHANNEL_MODES = ("inherit", *MODES, "off")


# --------------------------------------------------------------------------- #
# small helpers (module level so they can be tested without a bot)
# --------------------------------------------------------------------------- #


class TLDLException(Exception):
    """An error whose message can be shown to a Discord user as-is."""


class NoAPIKey(TLDLException):
    """No OpenRouter key configured."""


class AudioTooLarge(TLDLException):
    """The clip cannot be sent even after re-encoding."""


class TranscriptionFailed(TLDLException):
    """The API answered with an error."""


class Transcription(NamedTuple):
    text: str
    seconds: float
    cost: float


class AudioClip(NamedTuple):
    """One piece of audio to transcribe."""

    url: str
    filename: str
    size: int
    duration: Optional[float]
    content_type: Optional[str]
    speaker: str
    note: str = ""


class Report(NamedTuple):
    transcript: str
    summary: Optional[str]
    seconds: float
    cost: float
    clips: int
    model: str
    note: str = ""


def humanize_seconds(seconds: float | int | None) -> str:
    """Render a duration the way a person reads it: ``8s``, ``2m 5s``, ``1h 3m``."""
    if not seconds or seconds < 0:
        return "0s"
    total = int(round(float(seconds)))
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {secs}s" if secs else f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m" if minutes else f"{hours}h"


def humanize_cost(usd: float | None) -> str:
    """Render a dollar amount small enough to stay readable."""
    if not usd or usd <= 0:
        return "$0"
    if usd < 1e-7:
        return "<$0.0000001"
    if usd < 0.0001:
        return f"${usd:.7f}".rstrip("0")
    if usd < 0.01:
        return f"${usd:.5f}".rstrip("0")
    return f"${usd:.4f}"


def parse_window(value: str) -> float:
    """Turn ``2``, ``2h``, ``90m``, ``45s`` or ``1d`` into hours.

    Bare numbers are hours, because a digest is usually asked for in hours.
    """
    text = (value or "").strip().lower().replace(" ", "")
    if not text:
        raise ValueError("give a window like 2h, 90m or 45s")
    match = re.fullmatch(r"(\d+(?:[.,]\d+)?)([smhd]?)", text)
    if not match:
        raise ValueError(f"{value!r} is not a window like 2h, 90m or 45s")
    amount = float(match.group(1).replace(",", "."))
    unit = match.group(2) or "h"
    hours = {"s": amount / 3600, "m": amount / 60, "h": amount, "d": amount * 24}[unit]
    if not 1 / 60 <= hours <= 24 * 7:
        raise ValueError("the window has to be between one minute and seven days")
    return hours


def is_voice_attachment(attachment) -> bool:
    """True for a native Discord voice message attachment."""
    try:
        if attachment.is_voice_message():
            return True
    except Exception:  # pragma: no cover - exotic attachment objects
        pass
    name = (getattr(attachment, "filename", "") or "").lower()
    return name.startswith("voice-message") and name.endswith((".ogg", ".opus"))


def is_audio_attachment(attachment) -> bool:
    """True for anything that might carry speech, not only voice messages."""
    content_type = (getattr(attachment, "content_type", None) or "").lower()
    if content_type.startswith("audio/"):
        return True
    if content_type == "video/ogg":
        return True
    name = (getattr(attachment, "filename", "") or "").lower()
    return name.endswith(AUDIO_EXTENSIONS)


def emoji_matches(emoji, configured: str) -> bool:
    """Compare a reaction emoji with the configured one (unicode or ``:name:``)."""
    wanted = (configured or "").strip()
    if not wanted:
        return False
    if str(emoji) == wanted:
        return True
    name = getattr(emoji, "name", None)
    if name and wanted in (name, f":{name}:"):
        return True
    return False


def trim(text: str, limit: int) -> str:
    """Cut a text to ``limit`` characters, marking the cut."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


# --------------------------------------------------------------------------- #
# the cog
# --------------------------------------------------------------------------- #


class TLDL(commands.Cog):
    """Transcribe voice messages into text, with an optional summary."""

    __version__ = "1.0.0"
    __author__ = "cens0r3d"

    def __init__(self, bot: Red) -> None:
        self.bot = bot
        self.config = Config.get_conf(
            self, identifier=5712300944117, force_registration=True
        )
        self.config.register_global(
            model="openai/whisper-large-v3-turbo",
            summary_model="google/gemini-2.5-flash-lite",
            language="de",
            mode="transcript",
            summary_prompt=DEFAULT_SUMMARY_PROMPT,
            digest_prompt=DEFAULT_DIGEST_PROMPT,
            timeout=120,
            stats={"messages": 0, "seconds": 0.0, "cost": 0.0},
        )
        self.config.register_guild(
            auto={},  # channel id -> {"mode": "inherit" | ...}
            reply_in_thread=False,
            reaction_enabled=True,
            reaction_emoji="📝",
        )

        self._session: Optional[aiohttp.ClientSession] = None
        self._semaphore = asyncio.Semaphore(CONCURRENCY)
        self._seen: OrderedDict[int, None] = OrderedDict()
        self._seen_cap = 512
        self._stt_models: Optional[tuple[float, list[dict]]] = None

        # context menu names must be unique per bot and 1-32 characters long
        self.transcribe_menu = app_commands.ContextMenu(
            name="Transcribe voice message",
            callback=self._context_callback,
            extras={"private": False},
        )
        self.transcribe_menu_private = app_commands.ContextMenu(
            name="Transcribe (private)",
            callback=self._context_callback,
            extras={"private": True},
        )
        self.bot.tree.add_command(self.transcribe_menu)
        self.bot.tree.add_command(self.transcribe_menu_private)

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #

    async def cog_load(self) -> None:
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=None),
            headers={"User-Agent": "freak-cogs-tldl/1.0 (+github.com/cens0r3d)"},
        )

    async def cog_unload(self) -> None:
        self.bot.tree.remove_command(self.transcribe_menu.name, type=discord.AppCommandType.message)
        self.bot.tree.remove_command(
            self.transcribe_menu_private.name, type=discord.AppCommandType.message
        )
        if self._session and not self._session.closed:
            await self._session.close()
        self._session = None

    # ------------------------------------------------------------------ #
    # OpenRouter plumbing
    # ------------------------------------------------------------------ #

    async def _api_key(self) -> str:
        tokens = await self.bot.get_shared_api_tokens("openrouter")
        key = (tokens.get("api_key") or "").strip()
        if not key:
            raise NoAPIKey(
                "No OpenRouter key set. Run "
                f"`{self._prefix()}set api openrouter api_key,<your key>` first."
            )
        return key

    def _prefix(self) -> str:
        try:
            prefixes = self.bot.get_valid_prefixes() or ["!"]
            return prefixes[0]
        except Exception:  # pragma: no cover - prefix is cosmetic here
            return "!"

    def _session_or_create(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=None)
            )
        return self._session

    async def _request(
        self,
        method: str,
        url: str,
        *,
        form_factory=None,
        payload: Optional[dict] = None,
        timeout: float = 120,
    ) -> dict:
        """Call OpenRouter, retrying the errors that are worth retrying.

        ``429``, ``5xx`` and connection problems are tried twice more with a
        growing pause; everything else becomes a :class:`TranscriptionFailed`
        with a message a user can act on.
        """
        key = await self._api_key()
        session = self._session_or_create()
        headers = {
            "Authorization": f"Bearer {key}",
            "HTTP-Referer": "https://github.com/cens0r3d/freak-cogs",
            "X-Title": "TLDL (Red-DiscordBot)",
        }
        last_error = ""
        for attempt in range(3):
            try:
                async with session.request(
                    method,
                    url,
                    data=form_factory() if form_factory else None,
                    json=payload,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=timeout),
                ) as response:
                    if response.status in (200, 201):
                        return await response.json(content_type=None)
                    body = (await response.text())[:500]
                    if response.status in (429, 500, 502, 503, 504) and attempt < 2:
                        last_error = body
                        await asyncio.sleep(1.5 * (attempt + 1))
                        continue
                    raise TranscriptionFailed(
                        self._http_hint(response.status, body)
                    )
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_error = str(exc)
                if attempt < 2:
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                raise TranscriptionFailed(
                    f"OpenRouter did not answer in time ({exc.__class__.__name__})."
                ) from exc
        raise TranscriptionFailed(f"OpenRouter kept failing: {trim(last_error, 200)}")

    @staticmethod
    def _http_hint(status: int, body: str) -> str:
        if status in (401, 403):
            return "OpenRouter rejected the key - check `[p]set api openrouter api_key,<key>`."
        if status == 402:
            return "OpenRouter reports no credits left for this key."
        if status == 413:
            return "The audio is too large for the transcription endpoint."
        if status == 429:
            return "OpenRouter is rate limiting right now - try again in a minute."
        if status == 404:
            return "That model does not exist (any more) - pick another with `[p]tldlset model list`."
        if status >= 500:
            return f"OpenRouter had a server error ({status})."
        detail = trim(re.sub(r"\s+", " ", body), 220)
        return f"OpenRouter answered {status}: {detail}" if detail else f"OpenRouter answered {status}."

    async def _transcribe(
        self, data: bytes, filename: str, content_type: Optional[str], *, language: Optional[str]
    ) -> Transcription:
        model = await self.config.model()
        hint = await self.config.language() if language is None else language
        timeout = await self.config.timeout()

        def form() -> aiohttp.FormData:
            body = aiohttp.FormData()
            body.add_field("model", model)
            if hint:
                body.add_field("language", hint)
            body.add_field("response_format", "json")
            body.add_field(
                "file", data, filename=filename, content_type=content_type or "audio/ogg"
            )
            return body

        payload = await self._request(
            "POST", STT_URL, form_factory=form, timeout=timeout
        )
        if payload.get("error"):
            message = payload["error"]
            if isinstance(message, dict):
                message = message.get("message") or str(message)
            raise TranscriptionFailed(f"OpenRouter error: {trim(str(message), 200)}")
        usage = payload.get("usage") or {}
        return Transcription(
            text=(payload.get("text") or "").strip(),
            seconds=float(usage.get("seconds") or 0.0),
            cost=float(usage.get("cost") or 0.0),
        )

    async def _summarize(self, text: str, *, prompt: str, model: str) -> str:
        payload = {
            "model": model,
            "temperature": 0.3,
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": text},
            ],
        }
        answer = await self._request(
            "POST", CHAT_URL, payload=payload, timeout=max(60.0, await self.config.timeout())
        )
        choices = answer.get("choices") or []
        if not choices:
            raise TranscriptionFailed("The summary model returned nothing.")
        content = (choices[0].get("message") or {}).get("content") or ""
        return content.strip()

    async def _list_stt_models(self) -> list[dict]:
        """Cached list of speech-to-text models with their price per second."""
        now = asyncio.get_running_loop().time()
        if self._stt_models and (now - self._stt_models[0]) < 21_600:
            return self._stt_models[1]
        answer = await self._request(
            "GET", f"{MODELS_URL}?output_modalities=transcription", timeout=45
        )
        models = sorted(answer.get("data") or [], key=lambda m: m.get("id", ""))
        self._stt_models = (now, models)
        return models

    # ------------------------------------------------------------------ #
    # audio sources
    # ------------------------------------------------------------------ #

    @staticmethod
    def _clip_from_attachment(attachment, speaker: str, note: str = "") -> AudioClip:
        return AudioClip(
            url=attachment.url,
            filename=attachment.filename or "voice-message.ogg",
            size=int(getattr(attachment, "size", 0) or 0),
            duration=getattr(attachment, "duration", None),
            content_type=getattr(attachment, "content_type", None),
            speaker=speaker,
            note=note or "",
        )

    @classmethod
    def clips_from_message(cls, message, *, allow_any_audio: bool = False) -> list[AudioClip]:
        """Collect voice (or, on request, any audio) attachments of a message.

        Forwarded messages are message snapshots - Discord strips the original
        author, so such a clip is labelled "forwarded" unless the client
        happened to cache the source message.
        """
        clips: list[AudioClip] = []
        seen: set[int] = set()
        speaker = getattr(getattr(message, "author", None), "display_name", None) or "unknown"
        note = (getattr(message, "content", "") or "").strip()

        def usable(attachment) -> bool:
            return is_voice_attachment(attachment) or (
                allow_any_audio and is_audio_attachment(attachment)
            )

        for attachment in getattr(message, "attachments", ()) or ():
            if usable(attachment):
                seen.add(attachment.id)
                clips.append(cls._clip_from_attachment(attachment, speaker, note))

        for snapshot in getattr(message, "message_snapshots", ()) or ():
            cached = getattr(snapshot, "cached_message", None)
            cached_author = getattr(cached, "author", None)
            snap_speaker = getattr(cached_author, "display_name", None) or "forwarded"
            snap_note = (getattr(snapshot, "content", "") or "").strip()
            for attachment in getattr(snapshot, "attachments", ()) or ():
                if usable(attachment) and attachment.id not in seen:
                    seen.add(attachment.id)
                    clips.append(
                        cls._clip_from_attachment(attachment, snap_speaker, snap_note)
                    )
        return clips

    async def _download(self, clip: AudioClip) -> bytes:
        session = self._session_or_create()
        try:
            async with session.get(clip.url, timeout=aiohttp.ClientTimeout(total=90)) as response:
                if response.status != 200:
                    raise TranscriptionFailed(
                        f"Discord did not hand out the audio (HTTP {response.status})."
                    )
                if response.content_length and response.content_length > MAX_DOWNLOAD_BYTES:
                    raise AudioTooLarge("That attachment is too large to transcribe.")
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.content.iter_chunked(256 * 1024):
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_BYTES:
                        raise AudioTooLarge("That attachment is too large to transcribe.")
                    chunks.append(chunk)
        except aiohttp.ClientError as exc:
            raise TranscriptionFailed(f"Could not download the audio: {exc}") from exc
        except asyncio.TimeoutError as exc:
            raise TranscriptionFailed("Downloading the audio timed out.") from exc
        return b"".join(chunks)

    async def _split(self, data: bytes, suffix: str) -> list[tuple[bytes, str, str]]:
        """Re-encode to mono opus and cut it into pieces ffmpeg can hand over."""
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise AudioTooLarge(
                "The clip is too big for one request and ffmpeg is not installed "
                "on the bot's host."
            )
        workdir = cog_data_path(self) / "tmp"
        workdir.mkdir(parents=True, exist_ok=True)
        directory = Path(tempfile.mkdtemp(dir=str(workdir), prefix="split-"))
        try:
            source = directory / f"input{suffix or '.ogg'}"
            source.write_bytes(data)
            process = await asyncio.create_subprocess_exec(
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-y",
                "-i",
                str(source),
                "-ac",
                "1",
                "-ar",
                "16000",
                "-c:a",
                "libopus",
                "-b:a",
                "24k",
                "-f",
                "segment",
                "-segment_time",
                str(MAX_CLIP_SECONDS),
                "-reset_timestamps",
                "1",
                str(directory / "part-%03d.ogg"),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, stderr = await asyncio.wait_for(process.communicate(), timeout=180)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
                raise AudioTooLarge("ffmpeg took too long to split that clip.")
            if process.returncode != 0:
                detail = (stderr or b"").decode("utf-8", "replace").strip()
                raise TranscriptionFailed(
                    f"ffmpeg could not read the audio: {trim(detail, 200) or 'unknown error'}"
                )
            parts = sorted(directory.glob("part-*.ogg"))
            if not parts:
                raise TranscriptionFailed("Splitting the audio produced no parts.")
            return [(part.read_bytes(), part.name, "audio/ogg") for part in parts]
        finally:
            shutil.rmtree(directory, ignore_errors=True)

    async def _transcribe_clip(self, clip: AudioClip) -> Transcription:
        data = await self._download(clip)
        suffix = Path(clip.filename).suffix.lower() or ".ogg"
        oversize = len(data) > MAX_UPLOAD_BYTES
        too_long = bool(clip.duration and clip.duration > MAX_CLIP_SECONDS)
        if oversize or too_long:
            parts = await self._split(data, suffix)
        else:
            parts = [(data, clip.filename, clip.content_type or "audio/ogg")]

        if len(parts) == 1:
            async with self._semaphore:
                return await self._transcribe(*parts[0], language=None)

        texts: list[str] = []
        seconds = 0.0
        cost = 0.0
        for part in parts:
            async with self._semaphore:
                result = await self._transcribe(*part, language=None)
            texts.append(result.text)
            seconds += result.seconds
            cost += result.cost
        return Transcription(" ".join(text for text in texts if text), seconds, cost)

    # ------------------------------------------------------------------ #
    # running a transcription
    # ------------------------------------------------------------------ #

    async def _mode_for(self, channel) -> str:
        global_mode = await self.config.mode()
        guild = getattr(channel, "guild", None)
        if guild is None:
            return global_mode
        entry = (await self.config.guild(guild).auto()).get(str(channel.id)) or {}
        mode = entry.get("mode", "inherit")
        return global_mode if mode in ("inherit", None) else mode

    async def _bump_stats(self, seconds: float, cost: float) -> None:
        async with self.config.stats() as stats:
            stats["messages"] = int(stats.get("messages", 0)) + 1
            stats["seconds"] = round(float(stats.get("seconds", 0)) + seconds, 2)
            stats["cost"] = round(float(stats.get("cost", 0)) + cost, 6)

    async def _run(
        self, clips: Sequence[AudioClip], *, mode: str, language: Optional[str] = None
    ) -> Report:
        """Transcribe every clip of one message and optionally summarize it."""
        if not clips:
            raise TranscriptionFailed("No voice message found in that message.")

        lines: list[str] = []
        seconds = 0.0
        cost = 0.0
        failures = 0
        empty = 0
        multiple = len(clips) > 1
        for clip in clips:
            try:
                result = await self._transcribe_clip(clip)
            except TLDLException:
                failures += 1
                if len(clips) == 1:
                    raise
                log.warning("Skipping clip %s of %s", clip.filename, clip.speaker, exc_info=True)
                continue
            seconds += result.seconds or (clip.duration or 0.0)
            cost += result.cost
            if not result.text:
                empty += 1
                continue
            label = clip.speaker if clip.speaker not in (None, "unknown") else "speaker"
            lines.append(f"**{label}:** {result.text}" if multiple else result.text)
            if clip.note:
                lines.append(f"> {trim(clip.note, 200)}")

        transcript = "\n\n".join(lines).strip()
        model = await self.config.model()
        if not transcript:
            await self._bump_stats(seconds, cost)
            raise TranscriptionFailed(
                "No speech recognized - the clip seems to be silent or only noise."
            )

        note = ""
        if failures:
            note = f"{failures} of {len(clips)} clips could not be transcribed."
        elif empty:
            note = f"{empty} of {len(clips)} clips contained no speech."

        summary: Optional[str] = None
        if mode in ("summary", "both"):
            summary_model = await self.config.summary_model()
            prompt = await self.config.summary_prompt()
            try:
                summary = await self._summarize(transcript, prompt=prompt, model=summary_model)
            except TLDLException as exc:
                note = " ".join(filter(None, [note, f"Summary failed: {exc}"]))
                log.warning("Summary failed", exc_info=True)

        await self._bump_stats(seconds, cost)
        return Report(
            transcript=transcript,
            summary=summary,
            seconds=seconds,
            cost=cost,
            clips=len(clips) - failures,
            model=model,
            note=note,
        )

    def _build(
        self, report: Report, *, title: str = "Voice transcript"
    ) -> tuple[list[discord.Embed], list[discord.File]]:
        """Turn a report into embeds, attaching the text when it does not fit."""
        files: list[discord.File] = []

        def attach(text: str) -> None:
            files.append(
                discord.File(io.BytesIO(text.encode("utf-8")), filename="transcript.txt")
            )

        body = report.summary or report.transcript
        if len(body) > 3900:
            if not files:
                attach(report.transcript)
            body = trim(body, 3800) + "\n\n*Full text attached.*"

        embed = discord.Embed(
            title=title,
            description=body or "—",
            colour=discord.Colour.from_str("#5865F2"),
        )
        if report.summary and report.transcript:
            transcript = report.transcript
            if len(transcript) > 1020:
                if not files:
                    attach(transcript)
                value = trim(transcript, 900) + "\n\n*Full transcript attached.*"
            else:
                value = transcript
            embed.add_field(name="Transcript", value=value or "—", inline=False)
        footer = [report.model, humanize_seconds(report.seconds)]
        if report.cost:
            footer.append(humanize_cost(report.cost))
        embed.set_footer(text=" · ".join(footer))
        if report.note:
            embed.add_field(name="Note", value=trim(report.note, 1020), inline=False)
        return [embed], files

    async def _deliver(
        self,
        channel,
        report: Report,
        *,
        source: Optional[discord.Message] = None,
        thread: bool = False,
    ) -> discord.Message:
        embeds, files = self._build(report)
        if thread and source is not None and isinstance(channel, discord.TextChannel):
            try:
                name = trim(f"Transcript · {source.author.display_name}", 100)
                created = await source.create_thread(name=name, auto_archive_duration=1440)
                return await created.send(embeds=embeds, files=files)
            except (discord.HTTPException, discord.Forbidden):
                log.info("Could not open a thread, replying instead", exc_info=True)
        if source is not None:
            try:
                message = await source.reply(
                    embed=embeds[0], files=files, mention_author=False
                )
            except discord.HTTPException:
                log.info("Could not reply to the source message, sending plainly", exc_info=True)
                # a failed upload may have consumed the file handles
                embeds, files = self._build(report)
            else:
                for extra in embeds[1:]:
                    await channel.send(embed=extra)
                return message
        return await channel.send(embeds=embeds, files=files)

    async def _handle_message(
        self,
        message,
        clips: Sequence[AudioClip],
        *,
        reason: str,
        force_public: bool = False,
    ) -> None:
        """Shared path for the auto mode and the reaction trigger."""
        channel = message.channel
        guild = message.guild
        try:
            mode = await self._mode_for(channel)
            if mode == "off":
                return
            report = await self._run(clips, mode=mode)
        except NoAPIKey as exc:
            log.warning("tldl: %s", exc)
            if force_public:
                try:
                    await message.reply(f"⚠️ {exc}", mention_author=False)
                except discord.HTTPException:
                    pass
            return
        except TLDLException as exc:
            with_context = f"{reason}: {exc}"
            log.info("Transcription skipped - %s", with_context)
            if not force_public:
                return
            try:
                await message.reply(f"⚠️ {trim(str(exc), 500)}", mention_author=False)
            except discord.HTTPException:
                pass
            return

        thread = False
        if guild is not None:
            thread = await self.config.guild(guild).reply_in_thread()
        try:
            await self._deliver(channel, report, source=message, thread=thread)
        except discord.Forbidden:
            log.warning("Missing permissions to post the transcript in %s", channel.id)
            return
        try:
            await message.add_reaction("✅")
        except discord.HTTPException:
            pass

    # ------------------------------------------------------------------ #
    # triggers
    # ------------------------------------------------------------------ #

    def _mark_seen(self, message_id: int) -> bool:
        """True the first time a message id is seen, False on a repeat."""
        if message_id in self._seen:
            return False
        self._seen[message_id] = None
        while len(self._seen) > self._seen_cap:
            self._seen.popitem(last=False)
        return True

    @commands.Cog.listener("on_message")
    async def _auto_transcribe(self, message: discord.Message) -> None:
        if message.guild is None or message.author.bot:
            return
        if not message.attachments and not message.message_snapshots:
            return
        clips = self.clips_from_message(message)
        if not clips:
            return
        guild = message.guild
        auto = await self.config.guild(guild).auto()
        if str(message.channel.id) not in auto:
            return
        if not message.channel.permissions_for(guild.me).send_messages:
            return
        if not self._mark_seen(message.id):
            return
        await self._handle_message(message, clips, reason="auto")

    @commands.Cog.listener("on_raw_reaction_add")
    async def _reaction_trigger(self, payload: discord.RawReactionActionEvent) -> None:
        if payload.guild_id is None:
            return
        if self.bot.user is not None and payload.user_id == self.bot.user.id:
            return
        if getattr(payload.member, "bot", False):
            return
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return
        settings = await self.config.guild(guild)
        if not await settings.reaction_enabled():
            return
        if not emoji_matches(payload.emoji, await settings.reaction_emoji()):
            return
        channel = guild.get_channel(payload.channel_id)
        if channel is None:
            return
        if not channel.permissions_for(guild.me).read_message_history:
            return
        try:
            message = await channel.fetch_message(payload.message_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return
        clips = self.clips_from_message(message)
        if not clips:
            return
        if not self._mark_seen(message.id):
            return
        await self._handle_message(message, clips, reason="reaction", force_public=True)

    async def _context_callback(self, interaction: discord.Interaction, message: discord.Message) -> None:
        private = bool(interaction.command.extras.get("private", True))
        await interaction.response.defer(thinking=True, ephemeral=private)
        clips = self.clips_from_message(message)
        if not clips:
            await interaction.edit_original_response(
                content="That message has no voice message attached."
            )
            return
        try:
            mode = await self._mode_for(message.channel)
            if mode == "off":
                mode = "transcript"
            report = await self._run(clips, mode=mode)
        except TLDLException as exc:
            await interaction.edit_original_response(content=f"⚠️ {trim(str(exc), 900)}")
            return
        except Exception:
            log.exception("Context menu transcription failed")
            await interaction.edit_original_response(
                content="⚠️ Unexpected error - the bot log has the traceback."
            )
            return

        if private or interaction.guild is None:
            embeds, files = self._build(report)
            await interaction.edit_original_response(embeds=embeds, files=files)
            return
        thread = await self.config.guild(interaction.guild).reply_in_thread()
        try:
            await self._deliver(message.channel, report, source=message, thread=thread)
        except discord.Forbidden:
            await interaction.edit_original_response(
                content="⚠️ I am not allowed to post in this channel."
            )
            return
        except discord.HTTPException as exc:
            await interaction.edit_original_response(content=f"⚠️ {trim(str(exc), 500)}")
            return
        await interaction.edit_original_response(content="Transcript posted.")

    # ------------------------------------------------------------------ #
    # commands
    # ------------------------------------------------------------------ #

    @commands.group(name="tldl", invoke_without_command=True)
    @commands.guild_only()
    async def tldl(self, ctx: commands.Context) -> None:
        """Transcribe a voice message - reply to it, or attach an audio file."""
        if ctx.invoked_subcommand is None:
            await self._command_transcribe(ctx, None)

    @tldl.command(name="transcribe", aliases=["t", "msg"])
    @commands.guild_only()
    async def tldl_transcribe(self, ctx: commands.Context, source: Optional[str] = None) -> None:
        """Transcribe an attachment, a message link or an audio URL.

        Without an argument the command uses the message you replied to, or the
        audio attached to your own command message.
        """
        await self._command_transcribe(ctx, source)

    async def _referenced_message(self, ctx: commands.Context) -> Optional[discord.Message]:
        reference = getattr(ctx.message, "reference", None)
        if reference is None:
            return None
        if isinstance(reference.resolved, discord.Message):
            return reference.resolved
        if not reference.message_id or ctx.channel is None:
            return None
        try:
            return await ctx.channel.fetch_message(reference.message_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None

    async def _command_transcribe(self, ctx: commands.Context, source: Optional[str]) -> None:
        clips: list[AudioClip] = []
        referenced: Optional[discord.Message] = None
        if source:
            clips = await self._clips_from_source(ctx, source)
            if not clips:
                await ctx.send(
                    "I found no audio in that link. Give me an audio URL, a message "
                    "link, an attachment or reply to a voice message."
                )
                return
        if not clips:
            clips = self.clips_from_message(ctx.message, allow_any_audio=True)
        if not clips:
            referenced = await self._referenced_message(ctx)
            if referenced is not None:
                clips = self.clips_from_message(referenced, allow_any_audio=True)
        if not clips:
            await ctx.send(
                f"Reply to a voice message with `{ctx.clean_prefix}tldl`, "
                f"attach an audio file, or pass a link with "
                f"`{ctx.clean_prefix}tldl transcribe <url>`."
            )
            return

        mode = await self._mode_for(ctx.channel)
        if mode == "off":
            mode = "transcript"
        async with ctx.typing():
            try:
                report = await self._run(clips, mode=mode)
            except TLDLException as exc:
                await ctx.send(f"⚠️ {trim(str(exc), 900)}")
                return
        await self._deliver(
            ctx.channel,
            report,
            source=referenced if referenced is not None else None,
            thread=False,
        )

    async def _clips_from_source(self, ctx: commands.Context, source: str) -> list[AudioClip]:
        """Resolve a message link or a direct audio URL into clips."""
        link = MESSAGE_LINK_RE.search(source)
        if link:
            channel_id, message_id = int(link.group(2)), int(link.group(3))
            channel = self.bot.get_channel(channel_id)
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(channel_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    return []
            if ctx.guild and getattr(channel, "guild", None) != ctx.guild:
                return []
            try:
                message = await channel.fetch_message(message_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return []
            return self.clips_from_message(message, allow_any_audio=True)

        url = URL_RE.search(source)
        if not url:
            return []
        candidate = url.group(0)
        path = candidate.split("?")[0].lower()
        name = path.rsplit("/", 1)[-1] or "audio.ogg"
        if not name.endswith(AUDIO_EXTENSIONS):
            return []
        return [
            AudioClip(
                url=candidate,
                filename=name,
                size=0,
                duration=None,
                content_type=None,
                speaker="link",
            )
        ]

    @tldl.command(name="digest")
    @commands.guild_only()
    @commands.bot_has_permissions(read_message_history=True, send_messages=True, embed_links=True)
    async def tldl_digest(
        self,
        ctx: commands.Context,
        window: str = "2h",
        channel: Optional[discord.TextChannel] = None,
        limit: int = 200,
    ) -> None:
        """Sum up every voice message of the last hours into one digest.

        `[p]tldl digest 6h` looks back six hours in this channel,
        `[p]tldl digest 30m #channel` does the same in another channel.
        """
        try:
            hours = parse_window(window)
        except ValueError as exc:
            await ctx.send(f"⚠️ {exc}")
            return
        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await ctx.send("⚠️ Pick a text channel.")
            return
        limit = max(1, min(int(limit), 500))
        after = datetime.now(timezone.utc) - timedelta(hours=hours)

        found: list[discord.Message] = []
        try:
            async for message in target.history(limit=limit, after=after, oldest_first=True):
                if message.author.bot:
                    continue
                if self.clips_from_message(message):
                    found.append(message)
        except discord.Forbidden:
            await ctx.send("⚠️ I cannot read the message history of that channel.")
            return

        if not found:
            await ctx.send(
                f"No voice messages from the last {humanize_seconds(hours * 3600)} "
                f"in {target.mention}."
            )
            return

        status = await ctx.send(
            f"Transcribing {len(found)} voice message(s) from the last "
            f"{humanize_seconds(hours * 3600)}…"
        )

        async def one(message: discord.Message) -> Optional[tuple[str, str, float, float]]:
            clips = self.clips_from_message(message)
            try:
                result = await self._transcribe_clip(clips[0])
            except TLDLException:
                log.info("Digest: skipping a clip", exc_info=True)
                return None
            if not result.text:
                return None
            return (message.author.display_name, result.text, result.seconds, result.cost)

        results = await bounded_gather(
            *[one(message) for message in found],
            limit=CONCURRENCY,
            return_exceptions=True,
        )
        entries = [entry for entry in results if isinstance(entry, tuple)]
        if not entries:
            await status.edit(content="⚠️ None of those voice messages contained speech.")
            return

        seconds = sum(entry[2] for entry in entries)
        cost = sum(entry[3] for entry in entries)
        await status.edit(
            content=f"Transcribed {len(entries)} message(s), writing the digest…"
        )

        lines = [
            f"**{speaker}** ({humanize_seconds(seconds_clip)}): {text}"
            for speaker, text, seconds_clip, _ in entries
        ]
        transcript = "\n\n".join(lines)
        summary: Optional[str] = None
        note = ""
        if len(entries) < len(found):
            note = f"{len(found) - len(entries)} message(s) could not be transcribed."
        try:
            summary = await self._summarize(
                trim(transcript, 40_000),
                prompt=await self.config.digest_prompt(),
                model=await self.config.summary_model(),
            )
        except TLDLException as exc:
            note = " ".join(filter(None, [note, f"Summary failed: {exc}"]))

        await self._bump_stats(seconds, cost)
        header = (
            f"**Digest** · {len(entries)} voice message(s) · "
            f"{humanize_seconds(seconds)} audio · {target.mention}"
        )
        body = summary or "*(no summary)*"
        embeds: list[discord.Embed] = []
        chunks = list(pagify(body, page_length=1900))
        for index, chunk in enumerate(chunks[:4]):
            embed = discord.Embed(description=chunk, colour=discord.Colour.from_str("#5865F2"))
            if index == 0:
                embed.title = "Voice digest"
            embeds.append(embed)
        if note:
            embeds[0].add_field(name="Note", value=trim(note, 1000), inline=False)
        embeds[0].set_footer(text=f"{await self.config.summary_model()} · {humanize_cost(cost)}")
        await status.edit(content=header, embeds=embeds[:10])

        if len(transcript) > 3900:
            await ctx.send(
                file=discord.File(io.BytesIO(transcript.encode("utf-8")), filename="digest-transcript.txt")
            )

    # ------------------------------------------------------------------ #
    # per-channel automation
    # ------------------------------------------------------------------ #

    @tldl.group(name="auto", invoke_without_command=True)
    @checks.admin_or_permissions(manage_guild=True)
    async def tldl_auto(self, ctx: commands.Context) -> None:
        """Transcribe every new voice message in a channel automatically."""
        await ctx.send_help()

    @tldl_auto.command(name="add")
    async def tldl_auto_add(self, ctx: commands.Context, channel: Optional[discord.TextChannel] = None) -> None:
        """Add a channel (default: this one) to the automatic mode."""
        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await ctx.send("⚠️ Pick a text channel.")
            return
        async with self.config.guild(ctx.guild).auto() as auto:
            auto[str(target.id)] = {"mode": "inherit"}
        await ctx.send(f"Automatic transcription is on for {target.mention}.")

    @tldl_auto.command(name="remove", aliases=["del", "delete"])
    async def tldl_auto_remove(self, ctx: commands.Context, channel: Optional[discord.TextChannel] = None) -> None:
        """Remove a channel (default: this one) from the automatic mode."""
        target = channel or ctx.channel
        async with self.config.guild(ctx.guild).auto() as auto:
            if auto.pop(str(target.id), None) is None:
                await ctx.send(f"{target.mention} was not in the list.")
                return
        await ctx.send(f"Automatic transcription is off for {target.mention}.")

    @tldl_auto.command(name="list")
    async def tldl_auto_list(self, ctx: commands.Context) -> None:
        """Show every channel with automatic transcription."""
        auto = await self.config.guild(ctx.guild).auto()
        if not auto:
            await ctx.send("No channel is set up for automatic transcription.")
            return
        lines = []
        for channel_id, entry in auto.items():
            channel = ctx.guild.get_channel(int(channel_id))
            label = channel.mention if channel else f"`{channel_id}` (gone)"
            mode = (entry or {}).get("mode", "inherit")
            lines.append(f"{label} - {mode}")
        await ctx.send("**Automatic transcription:**\n" + "\n".join(lines))

    @tldl.command(name="mode")
    @checks.admin_or_permissions(manage_guild=True)
    async def tldl_mode(
        self,
        ctx: commands.Context,
        channel: Optional[discord.TextChannel] = None,
        mode: Optional[str] = None,
    ) -> None:
        """Set what a channel gets: transcript, summary, both, inherit or off.

        `[p]tldl mode #channel summary` - `inherit` follows the global mode.
        """
        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await ctx.send("⚠️ Pick a text channel.")
            return
        if mode is None:
            current = await self._mode_for(target)
            await ctx.send(
                f"{target.mention}: **{current}** "
                f"(choices: {humanize_list(list(CHANNEL_MODES))})"
            )
            return
        choice = mode.strip().lower()
        if choice not in CHANNEL_MODES:
            await ctx.send(
                f"⚠️ Unknown mode. Pick one of {humanize_list(list(CHANNEL_MODES))}."
            )
            return
        async with self.config.guild(ctx.guild).auto() as auto:
            entry = auto.get(str(target.id), {"mode": "inherit"})
            entry["mode"] = choice
            auto[str(target.id)] = entry
        await ctx.send(f"{target.mention} now uses **{choice}**.")

    @tldl.command(name="settings")
    @checks.admin_or_permissions(manage_guild=True)
    async def tldl_settings(self, ctx: commands.Context) -> None:
        """Show the current configuration and the spend so far."""
        global_conf = await self.config.all()
        guild_conf = await self.config.guild(ctx.guild).all()
        stats = global_conf.get("stats") or {}
        auto = guild_conf.get("auto") or {}
        channels = ", ".join(
            f"<#{cid}>" for cid in auto
        ) or "none"
        embed = discord.Embed(title="TLDL settings", colour=discord.Colour.from_str("#5865F2"))
        embed.add_field(
            name="Models",
            value=(
                f"speech: `{global_conf['model']}`\n"
                f"summary: `{global_conf['summary_model']}`\n"
                f"language hint: `{global_conf['language'] or 'auto'}`"
            ),
            inline=False,
        )
        embed.add_field(name="Default mode", value=global_conf["mode"], inline=True)
        embed.add_field(name="Thread instead of reply", value=str(guild_conf["reply_in_thread"]), inline=True)
        embed.add_field(
            name="Reaction",
            value=f"{guild_conf['reaction_emoji']} ({'on' if guild_conf['reaction_enabled'] else 'off'})",
            inline=True,
        )
        embed.add_field(name="Automatic channels", value=channels, inline=False)
        embed.add_field(
            name="Used so far",
            value=(
                f"{stats.get('messages', 0)} message(s) · "
                f"{humanize_seconds(stats.get('seconds', 0))} audio · "
                f"{humanize_cost(stats.get('cost', 0))}"
            ),
            inline=False,
        )
        embed.set_footer(text=f"Change with {ctx.clean_prefix}tldlset")
        await ctx.send(embed=embed)

    # ------------------------------------------------------------------ #
    # settings
    # ------------------------------------------------------------------ #

    @commands.group(name="tldlset", invoke_without_command=True)
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def tldlset(self, ctx: commands.Context) -> None:
        """Configure TLDL."""
        await ctx.send_help()

    @tldlset.command(name="model")
    async def tldlset_model(self, ctx: commands.Context, model: Optional[str] = None) -> None:
        """Set the speech-to-text model, or list what is available."""
        if model is None:
            current = await self.config.model()
            await ctx.send(
                f"Speech-to-text model: `{current}`\n"
                f"See the options with `{ctx.clean_prefix}tldlset model list`."
            )
            return
        if model.lower() in ("list", "ls", "models"):
            try:
                models = await self._list_stt_models()
            except TLDLException as exc:
                await ctx.send(f"⚠️ {exc}")
                return
            lines = []
            for entry in models:
                price = float((entry.get("pricing") or {}).get("prompt") or 0)
                per_hour = price * 3600
                lines.append(
                    f"`{entry.get('id')}` - ${per_hour:.3f}/h"
                    if price
                    else f"`{entry.get('id')}`"
                )
            for page in pagify("\n".join(lines), page_length=1800):
                await ctx.send(page)
            return
        await self.config.model.set(model.strip())
        await ctx.send(f"Speech-to-text model set to `{model.strip()}`.")

    @tldlset.command(name="summarymodel")
    async def tldlset_summary_model(self, ctx: commands.Context, model: Optional[str] = None) -> None:
        """Set the chat model used for summaries."""
        if model is None:
            await ctx.send(f"Summary model: `{await self.config.summary_model()}`")
            return
        await self.config.summary_model.set(model.strip())
        await ctx.send(f"Summary model set to `{model.strip()}`.")

    @tldlset.command(name="language")
    async def tldlset_language(self, ctx: commands.Context, code: Optional[str] = None) -> None:
        """Set the language hint (ISO-639-1), or `auto` to let the model decide."""
        if code is None:
            await ctx.send(f"Language hint: `{await self.config.language() or 'auto'}`")
            return
        value = "" if code.strip().lower() in ("auto", "none", "-") else code.strip().lower()
        await self.config.language.set(value)
        await ctx.send(f"Language hint set to `{value or 'auto'}`.")

    @tldlset.command(name="mode")
    async def tldlset_mode(self, ctx: commands.Context, mode: Optional[str] = None) -> None:
        """Set the default output: transcript, summary or both."""
        if mode is None:
            await ctx.send(f"Default mode: **{await self.config.mode()}**")
            return
        choice = mode.strip().lower()
        if choice not in MODES:
            await ctx.send(f"⚠️ Pick one of {humanize_list(list(MODES))}.")
            return
        await self.config.mode.set(choice)
        await ctx.send(f"Default mode set to **{choice}**.")

    @tldlset.command(name="prompt")
    async def tldlset_prompt(self, ctx: commands.Context, *, prompt: Optional[str] = None) -> None:
        """Set the system prompt for single message summaries."""
        if prompt is None:
            await ctx.send(f"```\n{await self.config.summary_prompt()}\n```")
            return
        await self.config.summary_prompt.set(prompt.strip())
        await ctx.send("Summary prompt saved.")

    @tldlset.command(name="digestprompt")
    async def tldlset_digest_prompt(self, ctx: commands.Context, *, prompt: Optional[str] = None) -> None:
        """Set the system prompt for digests."""
        if prompt is None:
            await ctx.send(f"```\n{await self.config.digest_prompt()}\n```")
            return
        await self.config.digest_prompt.set(prompt.strip())
        await ctx.send("Digest prompt saved.")

    @tldlset.command(name="timeout")
    async def tldlset_timeout(self, ctx: commands.Context, seconds: Optional[int] = None) -> None:
        """Set the per-request timeout in seconds."""
        if seconds is None:
            await ctx.send(f"Timeout: {await self.config.timeout()}s")
            return
        if not 30 <= seconds <= 600:
            await ctx.send("⚠️ Pick something between 30 and 600 seconds.")
            return
        await self.config.timeout.set(seconds)
        await ctx.send(f"Timeout set to {seconds}s.")

    @tldlset.command(name="thread")
    async def tldlset_thread(self, ctx: commands.Context, state: Optional[str] = None) -> None:
        """Post transcripts in a new thread instead of a reply."""
        current = await self.config.guild(ctx.guild).reply_in_thread()
        if state is None:
            await ctx.send(f"Thread mode: **{'on' if current else 'off'}**")
            return
        if state.strip().lower() not in ("on", "off", "true", "false", "yes", "no"):
            await ctx.send("⚠️ Say `on` or `off`.")
            return
        value = state.strip().lower() in ("on", "true", "yes")
        await self.config.guild(ctx.guild).reply_in_thread.set(value)
        await ctx.send(f"Thread mode is now **{'on' if value else 'off'}**.")

    @tldlset.command(name="reaction")
    async def tldlset_reaction(self, ctx: commands.Context, state: Optional[str] = None) -> None:
        """Turn the reaction trigger on or off."""
        current = await self.config.guild(ctx.guild).reaction_enabled()
        if state is None:
            await ctx.send(f"Reaction trigger: **{'on' if current else 'off'}**")
            return
        if state.strip().lower() not in ("on", "off", "true", "false", "yes", "no"):
            await ctx.send("⚠️ Say `on` or `off`.")
            return
        value = state.strip().lower() in ("on", "true", "yes")
        await self.config.guild(ctx.guild).reaction_enabled.set(value)
        await ctx.send(f"Reaction trigger is now **{'on' if value else 'off'}**.")

    @tldlset.command(name="emoji")
    async def tldlset_emoji(self, ctx: commands.Context, emoji: Optional[str] = None) -> None:
        """Set the emoji that triggers a transcription."""
        if emoji is None:
            await ctx.send(f"Trigger emoji: {await self.config.guild(ctx.guild).reaction_emoji()}")
            return
        if len(emoji) > 64:
            await ctx.send("⚠️ That does not look like an emoji.")
            return
        await self.config.guild(ctx.guild).reaction_emoji.set(emoji.strip())
        await ctx.send(f"Trigger emoji set to {emoji.strip()}.")

    # ------------------------------------------------------------------ #
    # housekeeping
    # ------------------------------------------------------------------ #

    async def red_delete_data_for_user(self, *, requester, user_id: int) -> None:
        """Nothing is stored per user."""
        return


async def setup(bot: Red) -> None:
    await bot.add_cog(TLDL(bot))
