# Kartoffel

German text-to-speech that runs **on the CPU**. The engine is
[Kartoffel-TinyVoca-v0.1](https://huggingface.co/SebastianBodza/Kartoffel-TinyVoca-v0.1)
by SebastianBodza: **v0.4**, 31.5 million parameters (Conformer-RoPE text
encoder, 2-step rectified-flow mel generator, anti-metallic NSF-iSTFTNet
vocoder), a 60 MB fp16 `model.safetensors`, **73 German voices** (female
`f01`–`f32`, male `m02`–`m32`, studio/narrator `s01`–`s23` — `f04` was dropped
in v0.4). No GPU, no cloud API, no gTTS.

Output goes into the text channel — **never into a voice channel** (Red's Audio
cog is not needed):

```
[p]ktts Hallo Welt              native Discord voice message (ogg/opus)
[p]ktts m10 Hallo Welt          pick a voice for this one message
[p]kttsfile Hallo Welt          mp3 attachment instead
```

The trigger is `ktts`, not `tts`, so the cog can live next to the gTTS cog
without a command collision.

## Install

```
[p]repo add freak-cogs https://github.com/cens0r3d/freak-cogs
[p]cog install freak-cogs kartoffel
[p]load kartoffel
```

Python packages (in the bot's venv; `torch` is the big one — install the
**CPU build** so pip does not pull two gigabytes of CUDA wheels):

```
pip install torch --index-url https://download.pytorch.org/whl/cpu
pip install safetensors soundfile huggingface_hub
```

`torch` is deliberately **not** in `info.json` requirements: Red installs cog
requirements with `pip install -U`, which would replace the CPU build with the
CUDA wheel from PyPI. Install torch once by hand, the rest is handled by
`[p]cog install`.
On the host: `ffmpeg` (built with `libmp3lame`, the default on Debian/Ubuntu)
and `ffprobe` — `apt install ffmpeg` covers both. `espeak-ng` is **not**
needed: the German grapheme-to-phoneme model (`dizione`) ships inside the model
repository.

On a fresh install the model is downloaded into the cog's data directory
(`model-v0.4/`, about 91 MB including the dizione front end) on first use.
Lazy: nothing is fetched at cog load. A leftover `model/` from the v0.1 cog is
deleted when the v0.4 model is downloaded.

## Commands

| Command | What it does |
| --- | --- |
| `[p]ktts [voice] <text>` | Render German text and post it as a native Discord voice message in the current channel (also as `/ktts`) |
| `[p]kttsfile [voice] <text>` | Render the text and post it as an mp3 attachment |
| `[p]kttsvoice [<code>\|reset]` | Show or set **your** default voice |
| `[p]kttsguildvoice [<code>\|reset]` | Show or set this server's default voice (**Manage Server**) |
| `[p]kttsvoices` | List all 74 voice codes, grouped female / male / studio |
| `[p]kttsinfo` | Model status, size, threads, last real-time factor |

Every answer is an embed: results show voice, length, realtime factor, character
count and a preview of the text; errors come as a red embed.

- **Voice pick** — prefix the text with a code: `[p]ktts f29 Guten Morgen`.
  Without a code the order is: your default → server default → `m10`.
- **Text limit** — 600 characters per command.
- **Rate limit** — `ktts` 3 uses per 20 s, `kttsfile` 2 per 15 s, per user.

## How the long text is handled

The model takes at most **512 phoneme tokens** per call and at most **3000
audio frames** (about 32 s) per utterance. A longer text would raise. So the cog:

1. splits the text at sentence ends, then at commas, then at words,
2. packs the pieces under 480 phonemes each,
3. and, if a chunk still comes back as "utterance exceeds max_frames" (slow
   voices like `m10` stretch), halves that chunk and retries — recursively.

Chunks are joined with a 120 ms pause. Nothing is written to disk: the 24 kHz
mono PCM lives in memory, and `ffmpeg` turns it into Opus (voice message,
32 kbit/s) or mp3 (`kttsfile`, libmp3lame VBR q4) over stdin/stdout.

## Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| "Unknown voice `x`" | Voice codes look like `f01`, `m10`, `s23`; `[p]kttsvoices` lists them |
| "There is nothing to pronounce in that text" | The text has no letters/numbers after the voice code |
| "ffmpeg/ffprobe are not installed" | `apt install ffmpeg` |
| `kttsfile` says ffmpeg failed | The ffmpeg build has no mp3 encoder — install a build with `libmp3lame` |
| First use takes a moment | 91 MB model download into the cog data directory |
| `pip check` complains after installing torch | Red pins `typing-extensions==4.13.2`, newer torch wants a higher one. The cog works regardless; use an older torch CPU build if the warning bothers you |

## Data

Red's Config stores one string per user (their default voice) and one per
guild (the server default). `[p]mydata` shows the user entry; `[p]mydata
delete` clears it. Generated audio is never written to disk. The model checkout
stays in the cog data directory (`model-v0.4/`) until you delete it.

## Credits

- Model: [SebastianBodza/Kartoffel-TinyVoca-v0.1](https://huggingface.co/SebastianBodza/Kartoffel-TinyVoca-v0.1),
  CC-BY-4.0. The cog only downloads and runs it.
