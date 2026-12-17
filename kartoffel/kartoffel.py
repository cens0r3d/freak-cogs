"""German text-to-speech on the CPU with Kartoffel-TinyVoca.

Kartoffel-TinyVoca-v0.4 is a 31.5M-parameter German TTS model (Conformer-RoPE
+ 2-step rectified flow, 60 MB fp16 safetensors, 73 voices) from SebastianBodza
on Hugging Face. It needs no GPU; a few CPU threads are enough for a sentence
in well under a second. The model checkout is downloaded into the cog's data
directory on first use.

The front end (German grapheme-to-phoneme) is ``dizione``, which ships inside
the model repository, so ``espeak-ng`` is not required.

Two ways to get audio out, both in the text channel:

* ``[p]ktts <text>`` - post a native Discord voice message (ogg/opus, needs
  ``ffmpeg``/``ffprobe``).
* ``[p]kttsfile <text>`` - post an mp3 attachment instead (needs ``ffmpeg``
  with libmp3lame).

Both accept an optional leading voice code (``m10``, ``f29``, ``s01``) to pick
a voice for that one message. ``[p]kttsvoice`` sets your own default, admins
can set a server default with ``[p]kttsguildvoice``.

The model handles at most 512 phoneme tokens per call, so longer texts are
split at sentence boundaries, packed under a safe limit and joined with a
short pause.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import re
import shutil
import struct
import sys
import time
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional, Sequence

import discord
from redbot.core import Config, commands
from redbot.core.bot import Red
from redbot.core.data_manager import cog_data_path

if TYPE_CHECKING:  # pragma: no cover
    import numpy as np

log = logging.getLogger("red.freak_cogs.kartoffel")

MODEL_REPO = "SebastianBodza/Kartoffel-TinyVoca-v0.4"
#: Only the files the engine needs - the repository also ships sample audio,
#: an ONNX export and a demo video that would triple the download.
MODEL_PATTERNS = ("kartoffel_tinyvoca_v4.py", "config.json", "model.safetensors", "src/*")
MODEL_FILES = (
    "kartoffel_tinyvoca_v4.py",
    "config.json",
    "model.safetensors",
    "src/tiny_voca/model.py",
    "src/dizione/__init__.py",
)
MODEL_DIRNAME = "model-v0.4"
#: Version 0.1 used a different model layout; its checkout is dead weight now.
LEGACY_MODEL_DIRNAME = "model"
MODEL_ENGINE_FILE = "kartoffel_tinyvoca_v4.py"
MODEL_ENGINE_CLASS = "KartoffelTinyVocaV4"

#: Embed colours: Kartoffel gold for results, red for errors, blurple for info.
COLOR_OK = 0xC9A227
COLOR_ERROR = 0xE74C3C
COLOR_INFO = 0x5865F2
VOICE_LABELS = {"f": "Female", "m": "Male", "s": "Studio / narrator"}

DEFAULT_VOICE = "m10"
#: Longest text accepted per command; longer texts are cut off by Discord anyway.
MAX_TEXT_CHARS = 600
#: The model's ``max_tokens`` is 512 (including <bos>/<eos>); stay below it.
MAX_PHONEMES = 480
CHUNK_PAUSE = 0.12
#: How often an over-long chunk may be halved before giving up.
MAX_SPLIT_DEPTH = 4
THREADS = 2
SAMPLE_RATE = 24000

VOICE_RE = re.compile(r"^([fms]\d{2})(?:\s+|$)")
SENTENCE_SPLIT = re.compile(r"(?<=[.!?…])\s+|\s*\n+\s*")
CLAUSE_SPLIT = re.compile(r"(?<=[,;:])\s+")


class KartoffelError(Exception):
    """A user-facing failure (unknown voice, nothing to pronounce, ...)."""


# --------------------------------------------------------------------------- #
# pure text helpers
# --------------------------------------------------------------------------- #
def parse_voice(text: str) -> tuple[Optional[str], str]:
    """Split an optional leading voice code (``m10``) off the text."""
    text = text.strip()
    match = VOICE_RE.match(text)
    if not match:
        return None, text
    return match.group(1), text[match.end() :].strip()


def _split(text: str, pattern: re.Pattern[str]) -> list[str]:
    return [part.strip() for part in pattern.split(text) if part and part.strip()]


def _pack(units: Sequence[str], measure: Callable[[str], int], limit: int) -> list[str]:
    packed: list[str] = []
    current = ""
    for unit in units:
        if not current:
            current = unit
            continue
        candidate = f"{current} {unit}"
        if measure(candidate) <= limit:
            current = candidate
        else:
            packed.append(current)
            current = unit
    if current:
        packed.append(current)
    return packed


def _words(text: str, measure: Callable[[str], int], limit: int) -> list[str]:
    """Split a clause into word groups that fit; hard-split monster tokens."""
    units: list[str] = []
    current = ""
    for word in text.split():
        candidate = f"{current} {word}".strip()
        if measure(candidate) <= limit:
            current = candidate
            continue
        if current:
            units.append(current)
            current = ""
        if measure(word) <= limit:
            current = word
            continue
        piece = ""
        for char in word:
            if measure(piece + char) <= limit:
                piece += char
            else:
                if piece:
                    units.append(piece)
                piece = char
        current = piece
    if current:
        units.append(current)
    return units


def _fit(text: str, measure: Callable[[str], int], limit: int) -> list[str]:
    """Break one over-long sentence into pieces that fit the limit."""
    if measure(text) <= limit:
        return [text]
    units: list[str] = []
    clauses = _split(text, CLAUSE_SPLIT) or [text]
    for clause in clauses:
        if measure(clause) <= limit:
            units.append(clause)
        else:
            units.extend(_words(clause, measure, limit))
    return _pack(units, measure, limit)


def plan_chunks(
    text: str, measure: Callable[[str], int], limit: int = MAX_PHONEMES
) -> list[str]:
    """Split ``text`` into pieces that each stay under ``limit`` phonemes."""
    text = text.strip()
    if not text:
        return []
    units: list[str] = []
    for sentence in _split(text, SENTENCE_SPLIT) or [text]:
        units.extend(_fit(sentence, measure, limit))
    return _pack(units, measure, limit)


def split_in_half(text: str) -> list[str]:
    """Cut ``text`` in two, preferring the whitespace nearest the middle."""
    text = text.strip()
    if len(text) < 2:
        return [text]
    middle = len(text) // 2
    cut = None
    for index, char in enumerate(text):
        if char.isspace() and (cut is None or abs(index - middle) < abs(cut - middle)):
            cut = index
    if cut is None:
        cut = middle
    elif cut == 0 or cut >= len(text) - 1:
        cut = middle
    left, right = text[:cut].strip(), text[cut:].strip()
    return [part for part in (left, right) if part] or [text]


# --------------------------------------------------------------------------- #
# model handling
# --------------------------------------------------------------------------- #
def model_present(model_dir: Path) -> bool:
    return all((Path(model_dir) / name).is_file() for name in MODEL_FILES)


def download_model(target: Path) -> Path:
    """Fetch the engine files from Hugging Face into ``target``."""
    from huggingface_hub import snapshot_download

    target = Path(target)
    target.mkdir(parents=True, exist_ok=True)
    snapshot_download(
        repo_id=MODEL_REPO,
        local_dir=str(target),
        allow_patterns=list(MODEL_PATTERNS),
    )
    return target


def zeros(length: int):
    import numpy as np

    return np.zeros(length, dtype=np.float32)


def np_asarray(samples):
    import numpy as np

    return np.asarray(samples, dtype=np.float32)


def concatenate(parts):
    import numpy as np

    return np.concatenate(parts)


def wav_bytes(samples, sample_rate: int) -> bytes:
    import soundfile as sf

    buffer = io.BytesIO()
    sf.write(buffer, samples, sample_rate, format="WAV", subtype="PCM_16")
    return buffer.getvalue()


class KartoffelEngine:
    """Thin wrapper around the model checkout: text in, float32 samples out."""

    def __init__(self, model_dir: Path, threads: int = THREADS) -> None:
        import torch

        torch.set_num_threads(threads)
        self._torch = torch
        model_dir = Path(model_dir)
        if str(model_dir) not in sys.path:
            sys.path.insert(0, str(model_dir))
        module = import_module("kartoffel_tinyvoca_v4")
        self._text = import_module("tiny_voca.text")
        engine_cls = getattr(module, MODEL_ENGINE_CLASS)
        self._engine = engine_cls.from_pretrained(str(model_dir), device="cpu")
        self.voices: list[str] = list(self._engine.voices_list)
        self.sample_rate: int = int(self._engine.sample_rate)
        self.threads = threads

    def measure(self, text: str) -> int:
        try:
            return len(self._text.phonemize(text).ids)
        except Exception:
            # Punctuation-only fragments have nothing to pronounce; treat them
            # as empty so the chunk planner can drop them.
            return 0

    def _render_chunk(self, chunk: str, voice: str, pause, depth: int = 0) -> list:
        """Synthesize one chunk; split and retry if it exceeds the model's frames."""
        try:
            return [np_asarray(self._engine.synthesize(chunk, voice=voice))]
        except Exception as exc:
            if not (type(exc).__name__ == "UtteranceTooLong" or "max_frames" in str(exc)):
                raise
            if depth >= MAX_SPLIT_DEPTH:
                raise
            halves = split_in_half(chunk)
            if len(halves) < 2:
                raise
            parts: list = []
            for index, half in enumerate(halves):
                if index:
                    parts.append(pause)
                parts.extend(self._render_chunk(half, voice, pause, depth + 1))
            return parts

    def synthesize(self, text: str, voice: str) -> "np.ndarray":
        """Return float32 mono samples for ``text`` in ``voice``."""
        if voice not in self.voices:
            raise KartoffelError(f"Unknown voice `{voice}`.")
        chunks = plan_chunks(text, self.measure)
        if not chunks:
            raise KartoffelError("There is nothing to pronounce in that text.")
        pause = zeros(int(CHUNK_PAUSE * self.sample_rate))
        parts: list = []
        try:
            for index, chunk in enumerate(chunks):
                if index:
                    parts.append(pause)
                parts.extend(self._render_chunk(chunk, voice, pause))
        except Exception as exc:
            message = str(exc) or exc.__class__.__name__
            if "nothing to pronounce" in message.lower():
                raise KartoffelError("There is nothing to pronounce in that text.") from exc
            raise
        if not parts:
            raise KartoffelError("There is nothing to pronounce in that text.")
        return concatenate(parts) if len(parts) > 1 else parts[0]


# --------------------------------------------------------------------------- #
# ffmpeg helpers for native voice messages (same trick as the VoiceSay cog)
# --------------------------------------------------------------------------- #
async def _run_ffmpeg(args: Sequence[str], data: bytes) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate(data)
    if proc.returncode != 0 or not stdout:
        raise KartoffelError(
            "ffmpeg could not convert the audio: " + (stderr.decode(errors="replace")[:200] or "unknown error")
        )
    return stdout


async def to_mp3(wav: bytes) -> bytes:
    return await _run_ffmpeg(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-i", "pipe:0",
            "-c:a", "libmp3lame", "-q:a", "4", "-f", "mp3", "pipe:1",
        ],
        wav,
    )


async def to_ogg_opus(wav: bytes) -> bytes:
    return await _run_ffmpeg(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-i", "pipe:0",
            "-c:a", "libopus", "-b:a", "32k", "-vbr", "on",
            "-compression_level", "10", "-f", "ogg", "pipe:1",
        ],
        wav,
    )


async def get_duration(audio: bytes) -> float:
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            "-i", "pipe:0",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate(audio)
        if proc.returncode == 0 and stdout.strip():
            return round(float(stdout.decode().strip()), 2)
    except (FileNotFoundError, ValueError):
        pass
    except Exception:
        log.exception("ffprobe duration failed")
    try:
        return _ogg_duration(audio)
    except Exception:
        log.debug("Ogg granule duration parse failed", exc_info=True)
    return 1.0


def _ogg_duration(data: bytes) -> float:
    granule = 0
    i = 0
    while i < len(data) - 27:
        if data[i : i + 4] != b"OggS":
            i += 1
            continue
        granule = struct.unpack_from("<q", data, i + 6)[0]
        segments = data[i + 26]
        table = data[i + 27 : i + 27 + segments]
        i += 27 + segments + sum(table)
    return round(granule / 48000.0, 2) if granule > 0 else 1.0


def pcm_to_waveform(pcm_bytes: bytes, samples: int = 100) -> str:
    if len(pcm_bytes) < 2:
        return base64.b64encode(bytes(samples)).decode("ascii")
    sample_count = len(pcm_bytes) // 2
    step = max(1, sample_count // samples)
    waveform = bytearray()
    for i in range(0, sample_count, step):
        if len(waveform) >= samples:
            break
        sample = struct.unpack_from("<h", pcm_bytes, i * 2)[0]
        waveform.append(int(abs(sample) / 32768.0 * 255))
    return base64.b64encode(waveform).decode("ascii")


async def get_waveform(audio: bytes, samples: int = 100) -> str:
    try:
        pcm = await _run_ffmpeg(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-i", "pipe:0", "-ac", "1", "-ar", "1000", "-f", "s16le", "pipe:1",
            ],
            audio,
        )
    except Exception:
        log.debug("ffmpeg waveform failed", exc_info=True)
        return base64.b64encode(bytes(samples)).decode("ascii")
    return pcm_to_waveform(pcm, samples)


# --------------------------------------------------------------------------- #
# the cog
# --------------------------------------------------------------------------- #
class Kartoffel(commands.Cog):
    """German text-to-speech with Kartoffel-TinyVoca v0.4 (CPU, 73 voices)."""

    __version__ = "1.0.0"
    __author__ = "cens0r3d"

    def __init__(self, bot: Red, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.bot = bot
        self.config = Config.get_conf(self, identifier=4271908623047, force_registration=True)
        self.config.register_user(voice=None)
        self.config.register_guild(voice=None)
        self._data_dir = cog_data_path(self)
        self._model_dir = self._data_dir / MODEL_DIRNAME
        self._engine: Optional[KartoffelEngine] = None
        self._load_lock = asyncio.Lock()
        self._synth_lock = asyncio.Lock()
        self._last_rtf: Optional[float] = None

    # ---- lifecycle ------------------------------------------------------- #
    async def red_delete_data_for_user(self, *, requester: str, user_id: int) -> None:
        await self.config.user_from_id(user_id).voice.clear()

    async def red_get_data_for_user(self, *, user_id: int) -> dict[str, io.BytesIO]:
        voice = await self.config.user_from_id(user_id).voice()
        if not voice:
            return {}
        buffer = io.BytesIO(f"Kartoffel TTS default voice: {voice}\n".encode())
        return {"kartoffel.txt": buffer}

    # ---- engine ---------------------------------------------------------- #
    async def _get_engine(self) -> KartoffelEngine:
        if self._engine is not None:
            return self._engine
        async with self._load_lock:
            if self._engine is None:
                self._engine = await asyncio.to_thread(self._load_engine)
        return self._engine

    def _load_engine(self) -> KartoffelEngine:
        if not model_present(self._model_dir):
            legacy = self._data_dir / LEGACY_MODEL_DIRNAME
            if legacy.is_dir():
                shutil.rmtree(legacy, ignore_errors=True)
            log.info("Downloading %s into %s", MODEL_REPO, self._model_dir)
            download_model(self._model_dir)
        started = time.monotonic()
        engine = KartoffelEngine(self._model_dir)
        log.info("Kartoffel model loaded in %.2fs (%d voices)", time.monotonic() - started, len(engine.voices))
        return engine

    async def _pick_voice(
        self,
        engine: KartoffelEngine,
        explicit: Optional[str],
        author: discord.abc.User,
        guild: Optional[discord.Guild],
    ) -> str:
        if explicit:
            voice = explicit
        else:
            voice = await self.config.user(author).voice()
            if not voice and guild is not None:
                voice = await self.config.guild(guild).voice()
            voice = voice or DEFAULT_VOICE
        if voice not in engine.voices:
            raise KartoffelError(
                f"Unknown voice `{voice}`. Use `[p]kttsvoices` to list the {len(engine.voices)} voices."
            )
        return voice

    async def _synthesize(
        self,
        text: str,
        explicit_voice: Optional[str],
        author: discord.abc.User,
        guild: Optional[discord.Guild],
    ) -> tuple["np.ndarray", str, int]:
        """Synthesize ``text``; returns (float32 samples, voice, sample_rate)."""
        engine = await self._get_engine()
        voice = await self._pick_voice(engine, explicit_voice, author, guild)
        async with self._synth_lock:
            started = time.monotonic()
            samples = await asyncio.to_thread(engine.synthesize, text, voice)
            seconds = len(samples) / float(engine.sample_rate)
            self._last_rtf = (time.monotonic() - started) / seconds if seconds else None
        return samples, voice, engine.sample_rate

    def _check_text(self, body: str) -> Optional[str]:
        if not body:
            return "Give me some text to speak, e.g. `ktts m10 Hallo Welt`."
        if len(body) > MAX_TEXT_CHARS:
            return (
                f"That is {len(body)} characters - please keep it under "
                f"{MAX_TEXT_CHARS}."
            )
        return None

    # ---- embeds ---------------------------------------------------------- #
    def _footer(self) -> str:
        count = len(self._engine.voices) if self._engine is not None else 73
        return f"Kartoffel-TinyVoca v0.4 · {count} voices · CPU"

    def _embed(
        self,
        title: Optional[str] = None,
        description: Optional[str] = None,
        colour: int = COLOR_OK,
    ) -> discord.Embed:
        embed = discord.Embed(title=title, description=description, colour=discord.Colour(colour))
        embed.set_footer(text=self._footer())
        return embed

    async def _fail(self, ctx: commands.Context, message: str) -> None:
        await ctx.send(embed=self._embed("Something went wrong", message, COLOR_ERROR))

    def _result_embed(self, text: str, voice: str, seconds: float, output: str) -> discord.Embed:
        label = VOICE_LABELS.get(voice[:1], "Voice")
        embed = self._embed(f"🥔 {label} · `{voice}`")
        preview = text if len(text) <= 180 else text[:177] + "…"
        embed.description = f"> {preview}"
        embed.add_field(name="Length", value=f"{seconds:.1f} s", inline=True)
        if self._last_rtf:
            embed.add_field(name="Speed", value=f"{1 / self._last_rtf:.0f}× realtime", inline=True)
        embed.add_field(name="Characters", value=str(len(text)), inline=True)
        embed.add_field(name="Output", value=output, inline=True)
        return embed

    # ---- commands -------------------------------------------------------- #
    @commands.hybrid_command(name="ktts", usage="[voice] <text>")
    @commands.cooldown(3, 20, commands.BucketType.user)
    @commands.bot_has_permissions(send_messages=True, attach_files=True)
    async def ktts(self, ctx: commands.Context, *, text: str) -> None:
        """Post German text as a native Discord voice message.

        Prefix the text with a voice code such as `m10` or `f29` to pick a
        voice for this message. `[p]kttsvoice` sets your default, `[p]kttsfile`
        gives you an mp3 attachment instead of a voice message.
        """
        voice_code, body = parse_voice(text)
        problem = self._check_text(body)
        if problem:
            await self._fail(ctx, problem)
            return
        async with ctx.typing():
            try:
                samples, voice, rate = await self._synthesize(body, voice_code, ctx.author, ctx.guild)
                seconds = len(samples) / float(rate)
                ogg = await to_ogg_opus(wav_bytes(samples, rate))
                duration = await get_duration(ogg)
                waveform = await get_waveform(ogg)
                await self._send_voice_message(ctx.channel, ogg, duration, waveform)
            except KartoffelError as exc:
                await self._fail(ctx, str(exc))
                return
            except FileNotFoundError:
                await self._fail(
                    ctx,
                    "ffmpeg/ffprobe are not installed on the host, so voice messages are "
                    "unavailable. `kttsfile` needs ffmpeg too.",
                )
                return
            except Exception:
                log.exception("Kartoffel voice message failed")
                await self._fail(ctx, "Creating the voice message failed. Check the logs for details.")
                return
        await ctx.send(embed=self._result_embed(body, voice, seconds, "Voice message"))

    @commands.command(name="kttsfile", usage="[voice] <text>")
    @commands.cooldown(2, 15, commands.BucketType.user)
    @commands.bot_has_permissions(send_messages=True, attach_files=True)
    async def kttsfile(self, ctx: commands.Context, *, text: str) -> None:
        """Post German text as an mp3 attachment (needs ffmpeg with libmp3lame)."""
        voice_code, body = parse_voice(text)
        problem = self._check_text(body)
        if problem:
            await self._fail(ctx, problem)
            return
        async with ctx.typing():
            try:
                samples, voice, rate = await self._synthesize(body, voice_code, ctx.author, ctx.guild)
                seconds = len(samples) / float(rate)
                mp3 = await to_mp3(wav_bytes(samples, rate))
            except KartoffelError as exc:
                await self._fail(ctx, str(exc))
                return
            except FileNotFoundError:
                await self._fail(ctx, "ffmpeg is not installed on the host, so mp3 output is unavailable.")
                return
            except Exception:
                log.exception("Kartoffel mp3 export failed")
                await self._fail(ctx, "Creating the mp3 failed. Check the logs for details.")
                return
        buffer = io.BytesIO(mp3)
        buffer.seek(0)
        embed = self._result_embed(body, voice, seconds, "mp3 attachment")
        await ctx.send(
            embed=embed, file=discord.File(buffer, filename=f"kartoffel-{voice}.mp3")
        )

    @commands.command(name="kttsvoice")
    async def kttsvoice(self, ctx: commands.Context, voice: Optional[str] = None) -> None:
        """Show or set your default Kartoffel voice (e.g. `f29`, or `reset`)."""
        guild = ctx.guild
        if voice is None:
            own = await self.config.user(ctx.author).voice()
            guild_voice = await self.config.guild(guild).voice() if guild else None
            effective = own or guild_voice or DEFAULT_VOICE
            source = "your default" if own else ("server default" if guild_voice else "built-in default")
            embed = self._embed("🔊 Your Kartoffel voice", f"`{effective}` — {VOICE_LABELS.get(effective[:1], 'Voice')} ({source})", COLOR_INFO)
            await ctx.send(embed=embed)
            return
        voice = voice.strip().lower()
        if voice in ("reset", "default", "auto"):
            await self.config.user(ctx.author).voice.set(None)
            embed = self._embed("🔊 Voice reset", f"Your voice is back to the server default (`{DEFAULT_VOICE}` unless an admin changed it).", COLOR_INFO)
            await ctx.send(embed=embed)
            return
        engine = await self._get_engine()
        if voice not in engine.voices:
            await self._fail(ctx, f"Unknown voice `{voice}`. Use `[p]kttsvoices` to list the {len(engine.voices)} voices.")
            return
        await self.config.user(ctx.author).voice.set(voice)
        embed = self._embed("🔊 Voice saved", f"Your Kartoffel voice is now `{voice}` ({VOICE_LABELS.get(voice[:1], 'Voice')}).", COLOR_INFO)
        await ctx.send(embed=embed)

    @commands.command(name="kttsguildvoice")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def kttsguildvoice(self, ctx: commands.Context, voice: Optional[str] = None) -> None:
        """Show or set this server's default Kartoffel voice (manage server)."""
        guild = ctx.guild
        assert guild is not None
        if voice is None:
            current = await self.config.guild(guild).voice() or DEFAULT_VOICE
            embed = self._embed("🔊 Server Kartoffel voice", f"`{current}` — {VOICE_LABELS.get(current[:1], 'Voice')}", COLOR_INFO)
            await ctx.send(embed=embed)
            return
        voice = voice.strip().lower()
        if voice in ("reset", "default", "auto"):
            await self.config.guild(guild).voice.set(None)
            await ctx.send(embed=self._embed("🔊 Server voice reset", f"Server default reset to `{DEFAULT_VOICE}`.", COLOR_INFO))
            return
        engine = await self._get_engine()
        if voice not in engine.voices:
            await self._fail(ctx, f"Unknown voice `{voice}`. Use `[p]kttsvoices` to list the {len(engine.voices)} voices.")
            return
        await self.config.guild(guild).voice.set(voice)
        embed = self._embed("🔊 Server voice saved", f"Server default is now `{voice}` ({VOICE_LABELS.get(voice[:1], 'Voice')}).", COLOR_INFO)
        await ctx.send(embed=embed)

    @commands.command(name="kttsvoices")
    async def kttsvoices(self, ctx: commands.Context) -> None:
        """List the Kartoffel voices."""
        engine = await self._get_engine()
        groups: dict[str, list[str]] = {"f": [], "m": [], "s": []}
        for code in engine.voices:
            groups.setdefault(code[:1], []).append(code)
        embed = self._embed(
            f"🎙 {len(engine.voices)} Kartoffel voices",
            "Put a voice code in front of the text: `ktts f29 Guten Morgen`. "
            "Set yours with `[p]kttsvoice <code>`.",
            COLOR_INFO,
        )
        for key in ("f", "m", "s"):
            codes = groups.get(key) or []
            if codes:
                embed.add_field(
                    name=f"{VOICE_LABELS[key]} ({len(codes)})",
                    value=" ".join(f"`{c}`" for c in codes),
                    inline=False,
                )
        await ctx.send(embed=embed)

    @commands.command(name="kttsinfo")
    async def kttsinfo(self, ctx: commands.Context) -> None:
        """Show the Kartoffel TTS model status."""
        present = model_present(self._model_dir)
        size = 0
        if present:
            for item in self._model_dir.rglob("*"):
                if item.is_file():
                    try:
                        size += item.stat().st_size
                    except OSError:
                        pass
        embed = self._embed("🥔 Kartoffel TTS", None, COLOR_INFO)
        embed.add_field(
            name="Model",
            value=f"{'downloaded' if present else 'not downloaded yet'} · {size / 1_048_576:.1f} MB\n`{MODEL_REPO}`",
            inline=False,
        )
        embed.add_field(
            name="Engine",
            value=f"{'loaded' if self._engine is not None else 'not loaded yet'} · CPU, {THREADS} threads · {SAMPLE_RATE} Hz",
            inline=True,
        )
        embed.add_field(
            name="Voices",
            value=f"{len(self._engine.voices) if self._engine else 73} · `[p]kttsvoices`",
            inline=True,
        )
        embed.add_field(
            name="Limits",
            value=f"{MAX_TEXT_CHARS} chars per command\n{MAX_PHONEMES} phonemes / chunk, auto-split",
            inline=False,
        )
        if self._last_rtf:
            embed.add_field(name="Last synthesis", value=f"RTF {self._last_rtf:.3f} · {1 / self._last_rtf:.0f}× realtime", inline=True)
        if ctx.guild:
            guild_voice = await self.config.guild(ctx.guild).voice() or DEFAULT_VOICE
            embed.add_field(name="Server voice", value=f"`{guild_voice}`", inline=True)
        await ctx.send(embed=embed)

    # ---- voice message plumbing ------------------------------------------ #
    async def _send_voice_message(
        self,
        channel: discord.abc.Messageable,
        audio_bytes: bytes,
        duration: float,
        waveform: str,
    ) -> None:
        """Send audio as a native Discord voice message (internal payload flag)."""
        buffer = io.BytesIO(audio_bytes)
        buffer.seek(0)
        file = discord.File(buffer, filename="voice-message.ogg")
        params = discord.http.handle_message_parameters(file=file)
        payload = {
            "flags": 8192,
            "attachments": [
                {
                    "id": 0,
                    "filename": "voice-message.ogg",
                    "duration_secs": duration,
                    "waveform": waveform,
                }
            ],
        }
        payload_json = json.dumps(payload)
        for part in params.multipart:
            if part.get("name") == "payload_json":
                part["value"] = payload_json
                break
        else:
            params.multipart[0]["value"] = payload_json
        await channel._state.http.send_message(channel.id, params=params)

    def cog_unload(self) -> None:
        self._engine = None