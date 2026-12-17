"""Unit tests for the Kartoffel cog.

Run from the repository root with the bot's interpreter:

    ~/redenv/bin/python -m pytest kartoffel/tests -q

The synthesis test needs the model checkout; point KARTOFFEL_TEST_MODEL at it
(or leave the default ~/dev/kartoffel-model) and it is skipped if missing.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import shutil
from pathlib import Path

import pytest

MODULE_PATH = Path(__file__).resolve().parents[1] / "kartoffel.py"
spec = importlib.util.spec_from_file_location("kartoffel_under_test", MODULE_PATH)
assert spec is not None and spec.loader is not None
kartoffel = importlib.util.module_from_spec(spec)
spec.loader.exec_module(kartoffel)

MODEL_DIR = Path(os.environ.get("KARTOFFEL_TEST_MODEL", Path.home() / "dev" / "kartoffel-model-v4"))

parse_voice = kartoffel.parse_voice
plan_chunks = kartoffel.plan_chunks


def chars(text: str) -> int:
    return len(text)


class TestParseVoice:
    def test_plain_text(self):
        assert parse_voice("Hallo Welt") == (None, "Hallo Welt")

    def test_voice_in_front(self):
        assert parse_voice("  m10  Hallo Welt ") == ("m10", "Hallo Welt")

    @pytest.mark.parametrize("code", ["f01", "m32", "s23"])
    def test_all_groups(self, code):
        assert parse_voice(f"{code} Text") == (code, "Text")

    def test_voice_alone_leaves_no_text(self):
        assert parse_voice("m10") == ("m10", "")

    def test_voice_must_be_a_separate_token(self):
        assert parse_voice("m10x Hallo") == (None, "m10x Hallo")
        assert parse_voice("Hallo m10") == (None, "Hallo m10")


class TestPlanChunks:
    def test_short_text_is_one_chunk(self):
        assert plan_chunks("Hallo Welt.", chars, 100) == ["Hallo Welt."]

    def test_empty_text(self):
        assert plan_chunks("   ", chars, 100) == []

    def test_sentences_are_packed_until_limit(self):
        text = "Eins zwei drei. Vier fuenf sechs. Sieben acht neun."
        chunks = plan_chunks(text, chars, 40)
        assert all(chars(c) <= 40 for c in chunks)
        assert " ".join(chunks) == text

    def test_long_sentence_splits_on_clauses(self):
        text = "Erster Teil mit vielen Woertern, zweiter Teil mit noch mehr Woertern, dritter Teil."
        chunks = plan_chunks(text, chars, 40)
        assert all(chars(c) <= 40 for c in chunks)
        assert chunks[0].endswith(",")
        assert " ".join(chunks) == text

    def test_overlong_word_is_hard_split(self):
        chunks = plan_chunks("A" * 50, chars, 10)
        assert "".join(chunks) == "A" * 50
        assert all(chars(c) <= 10 for c in chunks)

    def test_limit_is_never_exceeded(self):
        text = " ".join(["Das ist ein Satz mit ein paar Woertern."] * 40)
        chunks = plan_chunks(text, chars, 80)
        assert len(chunks) > 1
        assert all(chars(c) <= 80 for c in chunks)
        assert " ".join(chunks).split() == text.split()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg missing")
class TestVoiceMessageHelpers:
    def test_wav_roundtrip_to_ogg_opus(self):
        import numpy as np

        samples = (np.sin(np.linspace(0, 400, 24000)) * 8000).astype("int16")
        wav = kartoffel.wav_bytes(samples, 24000)
        assert wav[:4] == b"RIFF"

        ogg = asyncio.run(kartoffel.to_ogg_opus(wav))
        assert ogg[:4] == b"OggS"
        duration = asyncio.run(kartoffel.get_duration(ogg))
        assert 0.9 <= duration <= 1.1
        waveform = asyncio.run(kartoffel.get_waveform(ogg))
        assert waveform and len(waveform) > 20

    def test_mp3_export(self):
        import numpy as np

        samples = (np.sin(np.linspace(0, 400, 24000)) * 8000).astype("int16")
        mp3 = asyncio.run(kartoffel.to_mp3(kartoffel.wav_bytes(samples, 24000)))
        assert mp3[:3] == b"ID3" or mp3[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")


@pytest.fixture(scope="module")
def engine():
    return kartoffel.KartoffelEngine(MODEL_DIR, threads=2)


@pytest.mark.skipif(
    not (MODEL_DIR / "model.safetensors").is_file(),
    reason="Kartoffel model checkout not present",
)
class TestEngine:
    def test_voices(self, engine):
        assert len(engine.voices) == 73
        assert {"f01", "m10", "s01"} <= set(engine.voices)
        assert "f04" not in engine.voices

    def test_short_synthesis(self, engine):
        samples = engine.synthesize("Hallo, ich bin eine Kartoffel.", "m10")
        seconds = len(samples) / engine.sample_rate
        assert 1.0 < seconds < 5.0
        assert float(abs(samples).max()) > 0.5

    def test_long_text_is_chunked_and_synthesized(self, engine):
        text = " ".join(["Das ist ein langer Satz fuer einen Test der Sprachausgabe."] * 12)
        chunks = plan_chunks(text, engine.measure)
        assert len(chunks) > 1
        assert all(engine.measure(chunk) <= kartoffel.MAX_PHONEMES for chunk in chunks)
        samples = engine.synthesize(text, "f01")
        assert len(samples) / engine.sample_rate > 10.0

    def test_unknown_voice_raises(self, engine):
        with pytest.raises(kartoffel.KartoffelError):
            engine.synthesize("Hallo", "x99")

    def test_plan_keeps_model_limit(self, engine):
        text = "Guten Morgen! " * 40
        chunks = plan_chunks(text, engine.measure)
        assert all(engine.measure(c) <= kartoffel.MAX_PHONEMES for c in chunks)

class TestResultEmbed:
    @staticmethod
    def _cog():
        cog = object.__new__(kartoffel.Kartoffel)
        cog._engine = None
        cog._last_rtf = 0.25
        return cog

    def test_result_embed_fields(self):
        embed = self._cog()._result_embed("Hallo Welt", "m10", 1.234, "Voice message")
        assert "`m10`" in embed.title and "Male" in embed.title
        assert embed.description == "> Hallo Welt"
        names = [f.name for f in embed.fields]
        assert names == ["Length", "Speed", "Characters", "Output"]
        assert embed.fields[0].value == "1.2 s"
        assert embed.fields[1].value == "4× realtime"

    def test_long_text_is_previewed(self):
        embed = self._cog()._result_embed("x" * 400, "f29", 2.0, "mp3 attachment")
        assert len(embed.description) < 200

    def test_footer_names_model(self):
        embed = self._cog()._embed("t", "d", kartoffel.COLOR_ERROR)
        assert "v0.4" in embed.footer.text
        assert embed.colour.value == kartoffel.COLOR_ERROR
