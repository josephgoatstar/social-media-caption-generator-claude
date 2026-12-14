# Discord Message Cleaner

Bulk-delete **your own** Discord messages from DMs, group DMs and every server
you're in. It works like [undiscord](https://github.com/victornpb/undiscord) but runs as a
command-line program, so it works through **all** your DMs and servers in one go
instead of one channel at a time.

- Needs only Python 3.8+. There's nothing to `pip install`.
- Only deletes messages **you** wrote. It can't touch anyone else's.
- Has a dry run, date/text filters, a "keep pinned" option and a backup export.
- Waits between deletes and backs off automatically when Discord rate-limits it.
- Safe to stop (Ctrl+C) and re-run whenever you like.

> ⚠️ **Read first**
> - Automating a user account ("self-botting") is against Discord's Terms of
>   Service. Tools like this are widely used and bans are rare, but they can happen.
>   Use it at your own risk and don't lower the delays aggressively.
> - Deletion is **permanent**. Always run `--dry-run` first, and use `--export` if
>   you want a backup.
> - Your **token is the same as your password**. Never paste it into a website,
>   Discord chat or anyone's DMs. This program only sends it to `discord.com` and
>   never saves it.

## 1. Get your token

1. Open Discord **in a web browser** (discord.com/app) and log in.
2. Press `F12` (or `Ctrl+Shift+I` / `Cmd+Opt+I`) to open DevTools, then go to the **Network** tab.
3. Click any channel so some requests show up. In the filter box, type `api`.
4. Click any request, find **Request Headers**, and copy the value of `authorization`.

If you change your password, the token stops working, which also logs this tool out.

## 2. Run a dry run

```bash
cd discord-cleaner
python3 discord_cleaner.py --dry-run
```

It asks for your token with the input hidden. To avoid pasting it every time, you can set it
for your current terminal session only:

```bash
# macOS / Linux
export DISCORD_TOKEN='your-token-here'
# Windows PowerShell
$env:DISCORD_TOKEN='your-token-here'
```

The dry run lists every DM and server it will scan and every message it *would*
delete. Nothing is deleted.

## 3. Delete for real

```bash
python3 discord_cleaner.py --export my-backup.jsonl
```

You'll be asked to type `DELETE` to confirm.

## Common recipes

| Goal | Command |
|---|---|
| Everything, with a backup | `python3 discord_cleaner.py --export backup.jsonl` |
| Only DMs | `python3 discord_cleaner.py --dms-only` |
| Only servers | `python3 discord_cleaner.py --servers-only` |
| Everything except your own community server | `python3 discord_cleaner.py --exclude-servers 123456789012345678` |
| Only one server | `python3 discord_cleaner.py --only-servers 123456789012345678` |
| Only one channel in a server | `python3 discord_cleaner.py --only-servers SERVER_ID --only-channels CHANNEL_ID` |
| Messages older than 2024 | `python3 discord_cleaner.py --before 2024-01-01` |
| Keep pinned messages (rules, announcements) | add `--skip-pinned` |
| Messages containing a word | `--content "word"` |
| Only messages with links / images / files | `--has link` (or `image`, `file`, `video`, `embed`, `sound`, `sticker`) |
| Test on a few first | `--limit 20` |

**Getting IDs:** In Discord, go to *User Settings → Advanced → Developer Mode*.
Then right-click a server, channel or DM and choose **Copy ID**. Separate several
IDs with commas: `--exclude-servers 111,222`.

## Closed DMs and old conversations

Discord only lists DMs that are currently **open** in your sidebar. To find
messages in DMs you've closed:

1. Request your data: *User Settings → Data & Privacy → Request all of my Data*.
   It arrives by email after a few days.
2. Unzip it, then run:

```bash
python3 discord_cleaner.py --package /path/to/unzipped-package --dms-only --dry-run
```

This reads the package to find every DM channel you've ever messaged in.

Servers you've **left** can't be cleaned. Discord doesn't let you delete messages in a
server you're no longer a member of. Rejoin the server first if you want them gone.

## How long does it take?

Discord allows roughly one delete per second, so expect about **3,000–3,500
messages per hour**. A large account can take many hours. Leave it running.
If you stop it, run it again later and it picks up what's left, since it only finds
messages that still exist.

## What it can't delete

Some messages are skipped and reported in the summary:
- System messages (for example "X pinned a message" or call notifications).
- Messages in **archived threads**. Unarchive the thread and re-run.
- Channels or servers where you've lost access.

## All options

```
python3 discord_cleaner.py --help
```
