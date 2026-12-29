# StealSticker

Turns stickers, images and custom emojis that people post into the server's own
stickers and emojis.

```
[p]ss                    (as a reply to a sticker, image or emoji message)
[p]ss <message link>     (name after the link: [p]ss <link> kuscheln)
[p]ss emoji <:pepe:123>  (custom emoji markup pasted straight in)
```

The cog folder is `stealsticker`, the cog is called `StealSticker`, and the
command is `[p]stealsticker` with the alias `[p]ss`.

## Install

```
[p]repo add freak-cogs https://github.com/cens0r3d/freak-cogs
[p]cog install freak-cogs stealsticker
[p]load stealsticker
```

**Create Expressions** is the permission the bot needs (Server Settings →
Roles); Manage Expressions works too. That is the current Discord name for what
the client still shows as "Manage Emojis and Stickers". The bot also needs
**Embed Links** in the channel it answers in.

## What becomes what

`[p]ss` looks at the replied message (or the message behind the link) and
takes everything it finds:

| Found on the message | Result |
| --- | --- |
| a sticker | server sticker |
| an image attachment (PNG, JPEG, WebP, GIF, BMP) | server sticker |
| a custom emoji in the text (`<:name:id>` / `<a:name:id>`) | server emoji |

A message with exactly one candidate is uploaded right away. With more than one
(sticker plus picture, two emojis, three attachments) the bot answers with a
select menu; only the member who ran the command can use it, and it expires
after two minutes.

`[p]ss sticker` and `[p]ss emoji` override the table - a custom emoji can be
scaled up into a sticker, a sticker can be shrunk into an emoji. Text after the
source becomes the name, otherwise the source name is used (sticker name, emoji
name, attachment filename without its extension).

## Commands (`[p]stealsticker`, alias `[p]ss`)

| Command | Effect | Who |
| --- | --- | --- |
| `ss` | steal from the replied message | everyone (or `manage`, see settings) |
| `ss <link\|id> [name]` | steal from that message instead of the reply | same |
| `ss <:emoji:id> [name]` | steal a custom emoji by its markup | same |
| `ss sticker [source] [name]` | force the result to be a sticker | same |
| `ss emoji [source] [name]` | force the result to be an emoji | same |
| `ss list` | stickers, emojis and free slots of this server | everyone |
| `ss settings` | show access mode and commands | everyone |
| `ss settings access <everyone\|manage>` | who may steal (default `everyone`) | Manage Server |

`manage` limits the steal commands to members with Manage Server or the
Expressions permission. `ss list` and `ss settings` stay open so anyone can see
what exists.

## Conversion

Discord's limits, applied with Pillow:

| | Sticker | Emoji |
| --- | --- | --- |
| Size | 320 x 320 | 128 x 128 |
| File | PNG, APNG or animated GIF, max 512 KiB | PNG or animated GIF, max 256 KiB |
| Animation | max 5 seconds | no time limit |
| Slots | 5 / 15 / 30 / 60 (boost level 0-3) | 50 emojis per boost level, 200 with MORE_EMOJI, 250 at level 3 - separately for static and animated |

- Images keep their aspect ratio and are centred on a transparent square (small
  images are scaled up, large ones down; EXIF rotation from phone photos is
  applied first).
- Animated GIFs stay animated when they fit. If they are too large or longer
  than five seconds, frames are dropped after the five-second mark, the frames
  are scaled, and the GIF is recompressed; if it still misses the size limit,
  the first frame is kept as a still PNG and the answer says so.
- APNG sources pass through untouched when they already fit.
- **Lottie** stickers are vector animations only verified or partnered servers
  can upload, and there is no way to rasterise one here - the command says so
  instead of uploading nothing.
- Before uploading, the bot checks the slots and fails with the exact count
  (`3 / 5`) instead of letting Discord answer 400.

## Naming

- Sticker names: 2-30 characters, everything outside letters, digits, space,
  `_`, `-` and `+` becomes a space, fallback `sticker`.
- Emoji names: 2-32 characters, lowercased, `[a-z0-9_]` only, fallback `emoji`.

Check `ss list` after uploading - it shows the exact name Discord stored.

## Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| "I need the Create Expressions permission" | give the bot the role permission (Server Settings → Roles) |
| "This server's sticker slots are full (5/5)" | boost the server for more slots or delete one sticker |
| "Only members with Manage Server or Expressions can steal" | an admin set `ss settings access manage`; change it back |
| "That message has no sticker, image or custom emoji to steal" | the source is a link/emoji/embed the bot cannot read, or a non-image attachment |
| "Lottie stickers are vector animations…" | the source sticker is Lottie; only verified/partnered servers may upload those |
| "The source file has expired or was deleted" | the message is gone or the attachment URL expired - try again from the original message |
| "Discord rejected the sticker" | the bot log has the full answer; usually a file Discord does not accept despite the size check |
| "I cannot turn that into a sticker" | the file decodes as an image but cannot be written as PNG/GIF (damaged or exotic format) |
| "No message with that id in this channel" | ids only resolve in the current channel - paste the message link for another channel |
| Menu expired | it lives 120 seconds; run the command again |

## Data

No per-user data. One setting per guild (`access`: `everyone` or `manage`) lives
in Red's Config; nothing is cached to disk and the converted file is uploaded
immediately and dropped.
