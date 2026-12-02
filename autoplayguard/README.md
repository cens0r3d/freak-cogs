# AutoplayGuard

Keeps a 24/7 autoplay channel running. Red's Audio cog closes a player **for
good** after five consecutive track errors — for example when YouTube answers
`This video requires login` / `Sign in to confirm you're not a bot` for every
client. At that moment the queue is empty, so nothing ever starts playback
again and the channel goes silent until someone types `[p]play`.

This cog notices exactly that shutdown, rejoins the voice channel and asks
Audio's own autoplay API for the next track. The autoplay chain then continues
on its own, as if nothing happened.

It does **not** fix a broken audio source. If YouTube blocks the node for hours,
restarting will not help — see [Why the player died](#why-the-player-died).
The cog is the safety net, not the cure.

## How it works

Audio dispatches `red_audio_audio_disconnect` for every shutdown, including a
plain `[p]stop`, so the event alone is not enough. The cog hooks
`Audio.increase_error_counter()`: that method returns `True` only on the fifth
consecutive error, right before the player is stopped. Only then does the cog
act. A user running `[p]stop` or `[p]disconnect` is left alone.

On a real error shutdown it:

1. waits 5 seconds (Lavalink needs a moment to forget the old guild state),
2. rejoins the last known voice channel with `lavalink.connect()`,
3. calls `api_interface.autoplay()` — the same call Audio makes when a queue
   ends with autoplay enabled,
4. clears Audio's error counter so the next single error does not kill the
   player again,
5. posts one short line in the report channel (optional).

If a step fails it retries after 10, 30 and 60 seconds. At most
`maxrestarts` restarts per hour are allowed (default 6), so a permanently
broken source cannot turn into an endless reconnect loop.

## Install

```
[p]repo add freak-cogs https://github.com/cens0r3d/freak-cogs
[p]cog install freak-cogs autoplayguard
[p]load autoplayguard
```

No requirements beyond Red and its Audio cog.

## Setup

```
[p]audioset autoplay toggle          # autoplay has to be on, this cog only restarts it
[p]autoplayguard enable              # per server
[p]play <anything>                   # once, so the voice channel gets remembered
[p]autoplayguard                     # check the status embed
```

Without that one manual start the cog has no voice channel to rejoin after a
`[p]play` never happened on this server.

## Commands

Server settings need **Manage Server**.

| Command | What it does |
| --- | --- |
| `[p]autoplayguard` | Status: enabled, watchdog, voice channel, restarts in the last hour, player state |
| `[p]autoplayguard enable` | Enable automatic restarts on this server |
| `[p]autoplayguard disable` | Turn it off again (Audio behaves exactly like before) |
| `[p]autoplayguard watchdog` | Extra check every 2 minutes: bot in a voice channel, nothing playing → nudge autoplay. Catches silent dead air that never produced five errors |
| `[p]autoplayguard notify` | Toggle the short message after a restart (default on) |
| `[p]autoplayguard maxrestarts <1-50>` | Restarts allowed per hour before the cog gives up and says so (default 6) |
| `[p]autoplayguard test` | Trigger a restart right now — no need to wait 200 hours for a real error |

## Stored data

Per guild, in Red's Config: `enabled`, `watchdog`, `notify`, `max_restarts`,
`vc_id` (last voice channel the bot was in), `notify_channel` (channel of the
last playing track). No user data, no message content.

## Why the player died

The screenshot case — every client failing with `requires login` — is a
YouTube-side block, not a Red bug. Two Lavalink-side cures, both in
`application.yml`:

- `plugins.youtube.oauth`: enable it and complete the device-code flow once.
  Lavalink then talks to YouTube as a logged-in account and the block usually
  disappears. Needs a (throwaway) Google account.
- `plugins.youtube.pot`: supply a PoToken/visitorData from a PoT provider. No
  account, but you have to run or buy the provider.

Until one of those is configured, expect this cog to fire every few hundred
hours and to give up when the block lasts longer than its restart limit.

## Development

Two harnesses drive the cog against stubs — no Discord connection, no Lavalink,
no running bot:

```
python autoplayguard/tests/test_offline.py      # hook, restart, retries, rate limit, watchdog
python autoplayguard/tests/test_integration.py  # real commands.Bot: command tree, dispatch, embed
```

Both need the bot's venv (Red, discord.py, lavalink installed) and exit non-zero
on failure. Re-run them after a Red update: the cog reads Audio's
`increase_error_counter()`, `_error_counter`, `_disconnected_players` and
`api_interface.autoplay()`.

## Troubleshooting

- **Nothing happens on an error.** Check `[p]autoplayguard` — it must be
  enabled, `[p]audioset autoplay toggle` must be on, and the voice channel must
  be known ("unknown" means the bot was never connected since the cog loaded).
- **"Not started: no voice channel known".** Run `[p]autoplayguard test` while
  the bot sits in the channel, or start a track once.
- **"rate limit reached".** The source is broken for longer than restarts can
  bridge. Fix the source, then `[p]autoplayguard test`.
- **Restart happened but the next track fails too.** That is the expected
  YouTube block; the cog retries three times per attempt and then reports.
- **Watchdog reconnects although nobody is listening.** That is what a 24/7
  channel wants, but it fights Audio's own timeouts: with `watchdog` on, turn
  `[p]audioset emptydc` (and `[p]audioset emptypause` if you want music in an
  empty channel) off, otherwise Red and this cog undo each other every couple
  of minutes.
- **Audio equalizer settings are not re-applied** to a restarted player. Red
  only applies them on the command path; the restarts use the node defaults.
- **Bot restarts.** Queue restore is Audio's `persistqueue` job; this cog only
  handles players that die while the bot keeps running.
