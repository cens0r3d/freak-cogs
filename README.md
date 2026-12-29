# freak-cogs

[![Bandit](https://github.com/cens0r3d/freak-cogs/actions/workflows/bandit.yml/badge.svg)](https://github.com/cens0r3d/freak-cogs/actions/workflows/bandit.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Red 3.5.0+](https://img.shields.io/badge/Red-3.5.0%2B-7B68EE.svg)](https://github.com/Cog-Creators/Red-DiscordBot)
[![discord.py 2.x](https://img.shields.io/badge/discord.py-2.x-5865F2.svg)](https://github.com/Rapptz/discord.py)
[![vibe-coded](.github/vibecode.svg)](.github/.vibecode)
[![Built with DeepSeek](https://vibecoded.fyi/badges/flat/llms/deepseek.svg)](https://vibecoded.fyi/)

Red-DiscordBot cogs by [cens0r3d](https://github.com/cens0r3d).

Most of the code was written together with DeepSeek, then reviewed, tested against a
running bot and fixed by hand.

## Install

```
[p]repo add freak-cogs https://github.com/cens0r3d/freak-cogs
[p]cog install freak-cogs <cog>
[p]load <cog>
```

## Cogs

| Cog | What it does |
| --- | --- |
| [vcstatus](vcstatus/README.md) | Status lines on voice channels: a count text, plus the current track while the music bot plays there. |
| [kickalerts](kickalerts/README.md) | Kick.com livestream alerts, plus a stream summary with peak and average viewers. |
| [bundesliga](bundesliga/README.md) | Live Bundesliga: running matches, table, matchday fixtures, and a goal feed per channel. |
| [tiktokwatch](tiktokwatch/README.md) | TikTok livestream and clip alerts. |
| [voicesay](voicesay/README.md) | Sends an audio attachment as a native Discord voice message. |
| [micwatch](micwatch/README.md) | Moves members who keep their mic open into a quarantine channel. |
| [autoplayguard](autoplayguard/README.md) | Restarts autoplay when Red's Audio cog closed the player after repeated playback errors — keeps a 24/7 channel running. |
| [naminter](namint/README.md) | Checks a username against 700+ sites. |
| [osint](osint/README.md) | Passive lookups for IPs, domains, ASNs, URLs and files. |
| [sherlockosint](sherlockosint/README.md) | Archived fork: username search over the Sherlock site list. |
| [twitterfixer](twitterfixer/README.md) | Archived fork: turns Twitter/X links into vxtwitter embeds. |
| [idlerpg](idlerpg/README.md) | idlerpg.net as a Discord game — level up by idling. |
| [discogs](discogs/README.md) | Discogs browser: releases, masters, artists, labels, prices. |
| [bandcamp](bandcamp/README.md) | Bandcamp browser: search, discographies, tracklists, lyrics. |
| [shazam](shazam/README.md) | Song recognition for audio and video - attachments, replies and media URLs. |
| [tldl](tldl/README.md) | Transcribes voice messages to text - automatically per channel, by right click, reaction or command, plus a digest of the last hours. |
| [goabase](goabase/README.md) | Goa/Psytrance party feed from goabase.net. |
| [dbd](deadbydaylight/README.md) | Dead by Daylight data: killers, survivors, perks, items, maps. |
| [psychonaut](psychonaut/README.md) | PsychonautWiki reference: substance class, doses, duration, effects. |
| [fakemessage](fakemessage/README.md) | Fake screenshots of Discord, WhatsApp, Telegram, Instagram, Snapchat, iMessage, YouTube, X, Facebook, Reddit, Twitch and Kick, with optional pictures. |
| [quoter](quoter/README.md) | Turns a message into a quote card (`[p]quote`, alias `[p]quoter`) - gradient/avatar or photo-and-text split - from a reply, a link or the message menu. |
| [diskinfo](diskinfo/README.md) | Disk usage of the bot's host: an embed with bars, plus an optional PNG chart. |
| [kartoffel](kartoffel/README.md) | German text-to-speech on the CPU: Kartoffel-TinyVoca v0.4, 73 voices, 60 MB model — voice message or mp3 file, embeds. |
| [stealsticker](stealsticker/README.md) | Steals stickers, images and custom emojis from messages as server stickers and emojis (`[p]stealsticker`, alias `[p]ss`). |

Every cog folder has its own README with the full command list, setup steps and troubleshooting.

## Requirements

Red-DiscordBot 3.5.0+ and discord.py 2.x; `naminter` needs Python 3.11+.
Some cogs want extra permissions, `ffmpeg`, or API credentials — each cog README says which.

## Credits

- **goabase.net** — the party data, published under
  [CC BY-SA 2.0](https://creativecommons.org/licenses/by-sa/2.0/). The share-alike
  credit is carried in every party embed.
- **tombly** — original author of TwitterFixer.
- **unnamed** — original author of SherlockOSINT.
- **japandotorg** — original author of the `shazam` cog
  ([Seina-Cogs](https://github.com/japandotorg/Seina-Cogs), MIT), which this repo's
  `shazam` replaces. Recognition is done by
  [shazamio](https://github.com/shazamio/ShazamIO) (MIT), talking to Shazam's
  reverse-engineered API — not affiliated with Shazam.
- **DeepSeek** (`deepseek-v4.1-flash`) — pair-programmed the cogs.

## License

MIT — see [LICENSE](LICENSE).
