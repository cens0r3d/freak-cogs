# bundesliga

Live Bundesliga in Discord: the matches running right now, a league table, the
matchday fixtures — and a live feed per channel that posts kick-off, every goal
with scorer and minute, half-time and the final result.

```
[p]bundesliga live
[p]bundesliga subscribe Borussia Dortmund
[p]bundesliga table
```

Install as `bundesliga`, load with `[p]load bundesliga`. The command is
`[p]bundesliga`, alias `[p]buli`; `fixtures` also answers to `spieltag`, `table`
to `tabelle`, `subscribe` to `abo`.

## Commands

| Command | What it does |
| --- | --- |
| `[p]buli live` | The matches running right now, with score, estimated minute and the last scorer. If nothing runs: the next three kick-offs |
| `[p]buli fixtures [matchday]` | One matchday, with Discord timestamps so every member sees their own time zone (default: the current matchday) |
| `[p]buli table` | The table, computed from the finished matches of the season (3 points for a win) |
| `[p]buli teams` | The teams you can subscribe to |
| `[p]buli subscribe <team\|all>` | Turn this channel into a live feed for one team, or for every match of the league |
| `[p]buli unsubscribe <team\|all>` | Remove one team, or (`all`) every feed of this channel |
| `[p]buli subs` | The live feeds of the server |
| `[p]buli status` | League, feed count, tracked matches, next poll, last poll, last post, last error |
| `[p]buli refresh` | Throw the cached fixtures away and fetch them again |
| `[p]buli set` | Show the server settings |
| `[p]buli set league <bl1\|bl2\|bl3>` | 1. Bundesliga (default), 2. Bundesliga or 3. Liga. Clears the feeds of the server, they were tied to the old league |
| `[p]buli set interval <30-600>` | Seconds between polls while a match runs (default 60) |
| `[p]buli set prealert <0-120>` | Minutes before kick-off for the reminder card, `0` disables it (default 10) |
| `[p]buli set role <role\|off>` | Role pinged on kick-off and goals |

`subscribe`, `unsubscribe`, `refresh` and `set` need **Manage Channels**;
everything else is open to everyone. The bot needs **View Channel**, **Send
Messages**, **Embed Links** and (for the role ping) **Mention Roles** in the
target channel.

## What the feed posts

One message per event, in the channel that subscribed:

- **Starting soon** — `prealert` minutes before kick-off
- **Kick-off**, with the role ping
- **Goal** — new score as the title, scorer, minute, penalty / own goal tags
- **Half-time** — the score at the break
- **Full-time** — the result plus the list of goals

A team subscription stays active and follows the team into the next matchday;
`[p]buli unsubscribe <team>` ends it. A channel that starts watching a match
already in progress gets the current score in the confirmation instead of the
missed goals.

## Data source

[OpenLigaDB](https://api.openligadb.de) (`/getmatchdata/<league>/<season>[/<matchday>]`).
Free, keyless, no account — and the only public source that carries Bundesliga
scores live without one. It is community-fed, so updates arrive during a match
with a minute or two of lag; the live minute is therefore **estimated from the
kick-off time** (45 minutes plus stoppage, a 15 minute break, then the second
half) and shown as `62'` rather than presented as the official clock.

Season numbering is the starting year (`2026` = 2026/27), derived from the date.
If the new season's fixtures are not published yet, the cog falls back to the
previous season instead of going blank.

## Polling

The ticker decides its own cadence from the fixture list:

- a match is running → `interval` (default 60 s)
- a match starts within two hours → every 5 minutes
- otherwise → every 15 minutes, and **no poll at all** when no channel
  subscribes to anything

Fixtures of the season are cached in memory and on disk for 30 minutes
(`data/bundesliga/season-bl1-2026.json`), a matchday payload for 15 seconds so
several servers share one request. `[p]buli refresh` clears both.

The last seen state of each followed match (phase and goal ids) is stored in
Red's config, so a restart or reload mid-match does not replay the goals.

## Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| Nothing is posted although a match runs | `[p]buli subs` shows the feeds, `[p]buli status` the ticker. A feed only posts to channels that exist and where the bot can send |
| Goal appears a minute or two late | OpenLigaDB is community-fed; the score arrives with the source's update, not instantly |
| The minute looks off by one or two | It is estimated from the kick-off, not read from the source (which has no clock) |
| Half-time card arrives late | The break is derived from the kick-off too; a long first half shifts it |
| `No team matched …` | `[p]buli teams` lists the exact names; umlauts work either way (`köln`, `koeln`) |
| `That matched more than one team` | Use the full name (`Borussia Dortmund`, not `Borussia`) |
| `OpenLigaDB is not answering …` | Source unreachable or answering a non-JSON page. `[p]buli refresh`, then check `[p]buli status` for the error |
| Feed stays silent after `set league` | Changing the league clears the server's feeds by design — subscribe again |
| Duplicate messages | Only one instance may run this cog; two bots in the same channel both post |

## Requirements

Red-DiscordBot 3.5.0+, discord.py 2.x, Python 3.9+. No extra packages —
`aiohttp` ships with Red. Outbound HTTPS to `api.openligadb.de` is all it needs.
