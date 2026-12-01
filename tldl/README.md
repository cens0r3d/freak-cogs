# TLDL — Too Long, Didn't Listen

Turns Discord voice messages into text. Transcribe one message on demand, keep a
whole channel transcribed automatically, or collapse the last hours of voice
messages into a single digest.

Speech-to-text runs on [OpenRouter](https://openrouter.ai)'s
`/api/v1/audio/transcriptions` endpoint, so it needs the same key the `tldw` cog
already uses — no local Whisper, no second account, no media ever stored on the
bot's host.

## What it handles

- **Native voice messages** — `ogg/opus`, wave form and all. Recognised by the
  attachment's voice-message flag, with the `voice-message-*.ogg` filename as a
  fallback.
- **Forwarded voice messages** — Discord puts those into a message snapshot and
  hides the original author; the attachment inside the snapshot is transcribed
  and labelled `forwarded`.
- **Plain audio attachments** — mp3, m4a, wav, flac, webm, aac, but only when you
  ask for it explicitly (`[p]tldl`, the context menu or a reaction), never in
  automatic mode.
- **Long clips** — above 20 MiB or ten minutes the audio is re-encoded to mono
  opus and split into ten-minute pieces with `ffmpeg`, then stitched together.

## Triggers

| Trigger | Where |
| --- | --- |
| Automatic | every new voice message in a channel added with `[p]tldl auto add` |
| Context menu | right click a message → *Apps* → **Transcribe voice message** |
| Private context menu | same, but only you see the result (**Transcribe (private)**) |
| Reaction | react with the configured emoji (`📝` by default) |
| Command | reply to a voice message with `[p]tldl`, or `[p]tldl transcribe <link>` |

Every trigger is independent and can be switched off: `[p]tldlset reaction off`,
`[p]tldlset thread on` (post in a thread instead of a reply), or
`[p]tldl mode #channel off` for a single channel.

## Output

Three modes, globally with `[p]tldlset mode` or per channel with
`[p]tldl mode #channel`:

- `transcript` — the text, verbatim, with the model, the audio length and the
  cost in the footer. Texts longer than an embed fit arrive as a `.txt` file.
- `summary` — two to four sentences on top of the transcript field.
- `both` — the summary as the body, the transcript as a field (or as a file
  when it does not fit).

`[p]tldl digest 6h` goes the other way: it walks the last six hours of a
channel, transcribes every voice message it finds, and asks the summary model
for one digest with a speaker per bullet point. Failed clips are counted in a
*Note* field instead of aborting the whole digest.

## Commands

| Command | What it does |
| --- | --- |
| `[p]tldl` | transcribe the message you replied to, or the audio on your own message |
| `[p]tldl transcribe <url\|link>` | transcribe an audio URL or a Discord message link (aliases `t`, `msg`) |
| `[p]tldl digest [window] [#channel] [limit]` | digest of the last `2h`, `90m`, `45s` or `1d` (default 2h, max 500 messages) |
| `[p]tldl auto add [#channel]` | transcribe every new voice message there (default: current channel) |
| `[p]tldl auto remove [#channel]` | switch that channel off again |
| `[p]tldl auto list` | show the automatic channels and their modes |
| `[p]tldl mode [#channel] [mode]` | `transcript`, `summary`, `both`, `inherit` or `off` |
| `[p]tldl settings` | models, mode, reaction, automatic channels, spend so far |
| `[p]tldlset model [name\|list]` | speech-to-text model, `list` shows every model with its price per hour |
| `[p]tldlset summarymodel [name]` | chat model for summaries and digests |
| `[p]tldlset language [code\|auto]` | ISO-639-1 hint (`de` by default), `auto` lets the model detect it |
| `[p]tldlset mode [transcript\|summary\|both]` | default output mode |
| `[p]tldlset prompt` / `digestprompt` | show or set the system prompt for summaries / digests |
| `[p]tldlset thread on\|off` | reply or open a thread |
| `[p]tldlset reaction on\|off` | reaction trigger |
| `[p]tldlset emoji [emoji]` | trigger emoji (unicode or `:name:` of a custom emoji) |
| `[p]tldlset timeout [seconds]` | per-request timeout, 30–600 s |

Administrative commands need **Manage Server**. The default prefix is used in the
table; `[p]` stands for whatever prefix your bot has.

## Setup

1. Load the cog: `[p]cog install freak-cogs tldl` then `[p]load tldl`.
2. Set the key once (the same one `tldw` uses):

   ```
   [p]set api openrouter api_key,<your key>
   ```

3. Pick a channel: `[p]tldl auto add #voice-notes` — done.
4. Optional: `[p]tldlset language en`, `[p]tldlset mode both`,
   `[p]tldlset model list`.

Permissions the bot needs: **Send Messages**, **Embed Links**, **Read Message
History** (digest and reactions), **Create Public Threads** (only with
`tldlset thread on`), **Add Reactions** (the ✅ after a successful
transcription). `message_content` is not needed — voice messages are attachments,
not text.

## Models and cost

The default is `openai/whisper-large-v3-turbo`, billed per second of audio:

| Model | Price | 8 s clip | Note |
| --- | --- | --- | --- |
| `openai/whisper-large-v3-turbo` | $0.012/h | $0.00003 | default, fastest |
| `openai/gpt-4o-transcribe` | $0.25/h | $0.0006 | better punctuation, ~20× the price |
| `elevenlabs/scribe-v2` | $0.22/h | $0.0005 | very clean on accents |
| `mistralai/voxtral-mini-transcribe` | $0.18/h | $0.0002 | EU-hosted |

A thousand 30-second voice messages cost about ten cents on the default model.
`[p]tldlset model list` always shows the live prices, because they move.

## Troubleshooting

| Symptom | Cause |
| --- | --- |
| `No OpenRouter key set` | `[p]set api openrouter api_key,<key>` was never run, or the service is spelled differently |
| `OpenRouter answered 402` | the key is out of credits |
| `OpenRouter answered 404` | the model id is gone — pick a new one from `[p]tldlset model list` |
| `No speech recognized` | silence or noise only; the transcript would have been empty |
| `ffmpeg is not installed` | only for clips above 20 MiB / 10 min; `apt install ffmpeg` |
| nothing happens on a reaction | the emoji has to match exactly (`[p]tldlset emoji`), and the bot needs Read Message History |
| nothing happens automatically | the channel is not in `[p]tldl auto list`, or the mode is `off` |
| empty transcript for a forwarded message | Discord stripped the file from very old forwards — try the original message |

## Data

Stored in Red's Config: per guild the automatic channel IDs, their mode, the
trigger emoji and the reply/thread choice; globally the models, language, prompts
and a counter of transcribed messages, audio seconds and cost. Transcripts are
posted and forgotten — they are never written to disk, and `red_delete_data_for_user`
has nothing to delete. The cost counter covers the speech-to-text call only, not
the summary call.
