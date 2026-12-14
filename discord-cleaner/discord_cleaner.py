#!/usr/bin/env python3
"""
discord_cleaner.py - bulk-delete YOUR OWN Discord messages from DMs and servers.

Inspired by https://github.com/victornpb/undiscord, but runs as a standalone
command-line program (Python 3.8+, standard library only - nothing to install).

How it works
------------
1. Logs in with your account token (asked for securely, never saved to disk).
2. Finds every DM / group DM you have open and every server you are in
   (plus closed DMs, if you point it at your Discord data package).
3. Uses Discord's search to find messages *you* authored in each one.
4. Deletes them one by one at a safe pace, backing off when Discord says
   "slow down" (HTTP 429).

WARNING: Automating a user account is against Discord's Terms of Service.
Discord can (rarely) flag or disable accounts for it. Use at your own risk,
keep the delays reasonable, and ALWAYS do a --dry-run first. Deletion is
permanent.

Run `python3 discord_cleaner.py --help` for all options.
"""

from __future__ import annotations

import argparse
import datetime as dt
import getpass
import json
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://discord.com/api/v9"
DISCORD_EPOCH_MS = 1420070400000
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Discord JSON error codes we treat as "can't delete this one, skip it".
SKIP_CODES = {
    50001: "missing access",
    50013: "missing permissions",
    50021: "system message (cannot be deleted)",
    50083: "message is in an archived thread",
    10003: "unknown channel",
}


class FatalError(Exception):
    pass


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def snowflake_from_date(date: dt.datetime) -> int:
    ms = int(date.timestamp() * 1000)
    return max(0, (ms - DISCORD_EPOCH_MS) << 22)


def date_from_snowflake(sf: int | str) -> dt.datetime:
    ms = (int(sf) >> 22) + DISCORD_EPOCH_MS
    return dt.datetime.fromtimestamp(ms / 1000, tz=dt.timezone.utc)


def parse_date(text: str) -> dt.datetime:
    """Accepts YYYY-MM-DD or YYYY-MM-DDTHH:MM (local time)."""
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M"):
        try:
            return dt.datetime.strptime(text, fmt).astimezone()
        except ValueError:
            pass
    raise argparse.ArgumentTypeError(f"bad date '{text}', use YYYY-MM-DD")


def id_list(text: str) -> set[str]:
    return {p.strip() for p in text.split(",") if p.strip()}


def log(msg: str = "") -> None:
    print(msg, flush=True)


def preview(content: str, width: int = 70) -> str:
    content = (content or "").replace("\n", " ").strip()
    if not content:
        return "[no text - attachment/embed/sticker]"
    return content if len(content) <= width else content[: width - 1] + "…"


# --------------------------------------------------------------------------- #
# Discord HTTP client
# --------------------------------------------------------------------------- #
class Discord:
    def __init__(self, token: str, verbose: bool = False):
        self.token = token
        self.verbose = verbose
        self.rate_limit_hits = 0

    def request(self, method: str, path: str, params: dict | None = None):
        """Returns (status, json_body). Retries on 429 / 5xx / 202-not-indexed."""
        url = API + path
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)

        for attempt in range(1, 9):
            req = urllib.request.Request(url, method=method)
            req.add_header("Authorization", self.token)
            req.add_header("User-Agent", USER_AGENT)
            req.add_header("Accept", "application/json")
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    status = resp.status
                    raw = resp.read()
            except urllib.error.HTTPError as e:
                status = e.code
                raw = e.read()
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                wait = min(60, 2 ** attempt)
                log(f"   ! network error ({e}); retrying in {wait}s")
                time.sleep(wait)
                continue

            body = None
            if raw:
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = {"raw": raw[:200].decode(errors="replace")}

            if status == 429:
                self.rate_limit_hits += 1
                retry = float((body or {}).get("retry_after", 5))
                wait = retry + 0.5
                log(f"   ~ rate limited, waiting {wait:.1f}s")
                time.sleep(wait)
                continue
            if status == 202:  # search index still being built
                retry = float((body or {}).get("retry_after", 2) or 2)
                wait = max(retry, 2)
                log(f"   ~ Discord is indexing this server/DM, waiting {wait:.0f}s")
                time.sleep(wait)
                continue
            if status >= 500:
                wait = min(60, 2 ** attempt)
                log(f"   ! Discord server error {status}; retrying in {wait}s")
                time.sleep(wait)
                continue
            if status == 401:
                raise FatalError("Discord rejected the token (401). Check it and try again.")
            return status, body

        raise FatalError(f"Gave up after repeated failures: {method} {path}")

    def get(self, path, params=None):
        return self.request("GET", path, params)

    def delete(self, path):
        return self.request("DELETE", path)


# --------------------------------------------------------------------------- #
# Target discovery
# --------------------------------------------------------------------------- #
def channel_display_name(ch: dict) -> str:
    if ch.get("name"):
        return ch["name"]
    recips = ch.get("recipients") or []
    names = [r.get("global_name") or r.get("username") or r.get("id") for r in recips]
    return ", ".join(n for n in names if n) or f"channel {ch.get('id')}"


def find_package_messages_dir(package_dir: Path) -> Path:
    for name in ("messages", "Messages"):
        if (package_dir / name).is_dir():
            return package_dir / name
    if (package_dir / "index.json").is_file():
        return package_dir
    raise FatalError(f"Couldn't find a 'messages' folder in {package_dir}")


def dm_channels_from_package(package_dir: Path) -> dict[str, str]:
    """Reads a Discord data package (unzipped) and returns {channel_id: name}
    for every DM / group DM you've ever sent messages in, including closed ones."""
    mdir = find_package_messages_dir(package_dir)
    index = {}
    idx_file = mdir / "index.json"
    if idx_file.is_file():
        index = json.loads(idx_file.read_text(encoding="utf-8"))

    found = {}
    for sub in mdir.iterdir():
        ch_file = sub / "channel.json"
        if not (sub.is_dir() and ch_file.is_file()):
            continue
        try:
            ch = json.loads(ch_file.read_text(encoding="utf-8"))
        except ValueError:
            continue
        ctype = ch.get("type")
        if ctype in (1, 3, "DM", "GROUP_DM"):
            cid = str(ch.get("id"))
            found[cid] = index.get(cid) or f"DM {cid}"
    return found


def build_targets(dc: Discord, args) -> list[dict]:
    targets = []

    if not args.servers_only:
        status, channels = dc.get("/users/@me/channels")
        if status != 200:
            raise FatalError(f"Couldn't list DMs (HTTP {status}): {channels}")
        dms = {c["id"]: channel_display_name(c) for c in channels if c.get("type") in (1, 3)}
        if args.package:
            extra = dm_channels_from_package(Path(args.package))
            added = 0
            for cid, name in extra.items():
                if cid not in dms:
                    dms[cid] = name + " (closed DM, from data package)"
                    added += 1
            log(f"Data package: found {len(extra)} DM channels ({added} not currently open).")
        for cid, name in dms.items():
            targets.append({"kind": "dm", "id": cid, "name": name})

    if not args.dms_only:
        guilds, after = [], None
        while True:
            params = {"limit": 200}
            if after:
                params["after"] = after
            status, page = dc.get("/users/@me/guilds", params)
            if status != 200:
                raise FatalError(f"Couldn't list servers (HTTP {status}): {page}")
            guilds.extend(page)
            if len(page) < 200:
                break
            after = page[-1]["id"]
        for g in guilds:
            targets.append({"kind": "guild", "id": g["id"], "name": g.get("name", g["id"])})

    # Filters. Giving only --only-servers means "just those servers" (no DMs),
    # giving only --only-dms means "just those DMs" (no servers); both = both.
    def keep(t):
        if t["kind"] == "guild":
            if args.only_dms and not args.only_servers:
                return False
            if args.only_servers and t["id"] not in args.only_servers:
                return False
            return t["id"] not in args.exclude_servers
        if args.only_servers and not args.only_dms:
            return False
        if args.only_dms and t["id"] not in args.only_dms:
            return False
        return t["id"] not in args.exclude_channels

    return [t for t in targets if keep(t)]


# --------------------------------------------------------------------------- #
# Search + delete
# --------------------------------------------------------------------------- #
def search_page(dc: Discord, target: dict, me: str, args, max_id: int | None):
    params = {"author_id": me, "include_nsfw": "true"}
    if max_id is not None:
        params["max_id"] = str(max_id)
    if args.after:
        params["min_id"] = str(snowflake_from_date(args.after))
    if args.content:
        params["content"] = args.content
    if args.has:
        params["has"] = args.has

    if target["kind"] == "guild":
        if args.only_channels:
            params["channel_id"] = sorted(args.only_channels)
        path = f"/guilds/{target['id']}/messages/search"
    else:
        path = f"/channels/{target['id']}/messages/search"

    status, body = dc.get(path, params)
    if status != 200:
        code = (body or {}).get("code")
        reason = SKIP_CODES.get(code) or (body or {}).get("message") or f"HTTP {status}"
        return None, None, reason

    msgs = []
    for group in body.get("messages", []):
        for m in group:
            if m.get("hit", True) and m.get("author", {}).get("id") == me:
                msgs.append(m)
    # de-dupe while keeping order
    seen, uniq = set(), []
    for m in msgs:
        if m["id"] not in seen:
            seen.add(m["id"])
            uniq.append(m)
    return uniq, body.get("total_results", 0), None


def process_target(dc: Discord, target: dict, me: str, args, stats: dict, export_fh):
    label = f"[{'DM' if target['kind'] == 'dm' else 'Server'}] {target['name']}"
    log(f"\n=== {label} ===")

    max_id = snowflake_from_date(args.before) if args.before else None
    handled_ids: set[str] = set()
    first = True

    while True:
        msgs, total, err = search_page(dc, target, me, args, max_id)
        if err:
            log(f"   - skipping: {err}")
            stats["targets_skipped"] += 1
            return
        if first:
            log(f"   {total} message(s) found by search")
            first = False
        if not msgs:
            return

        for m in msgs:
            if m["id"] in handled_ids:
                continue
            handled_ids.add(m["id"])
            cid = m["channel_id"]
            when = date_from_snowflake(m["id"]).astimezone().strftime("%Y-%m-%d %H:%M")
            text = preview(m.get("content", ""))

            if cid in args.exclude_channels:
                stats["skipped"] += 1
                continue
            if args.skip_pinned and m.get("pinned"):
                log(f"   = keep (pinned) {when}  {text}")
                stats["skipped"] += 1
                continue

            if export_fh:
                export_fh.write(json.dumps({
                    "id": m["id"], "channel_id": cid, "guild_id": m.get("guild_id"),
                    "where": target["name"], "timestamp": m.get("timestamp"),
                    "content": m.get("content", ""),
                    "attachments": [a.get("url") for a in m.get("attachments", [])],
                }, ensure_ascii=False) + "\n")
                export_fh.flush()

            if args.dry_run:
                log(f"   ? would delete {when}  {text}")
                stats["deleted"] += 1
                continue

            status, body = dc.delete(f"/channels/{cid}/messages/{m['id']}")
            if status in (200, 204):
                stats["deleted"] += 1
                log(f"   x deleted {when}  {text}   (total {stats['deleted']})")
            elif status == 404:
                stats["deleted"] += 1  # already gone
            else:
                code = (body or {}).get("code")
                reason = SKIP_CODES.get(code) or (body or {}).get("message") or f"HTTP {status}"
                log(f"   - couldn't delete {when}: {reason}")
                stats["failed"] += 1

            if args.limit and stats["deleted"] >= args.limit:
                raise KeyboardInterrupt  # reuse the graceful-stop path

            time.sleep(args.delete_delay + random.uniform(0, args.delete_delay * 0.3))

        # Page backwards in time: next search returns only messages older than
        # the oldest one we just handled. This avoids offset/index-lag issues and
        # never gets stuck on messages that can't be deleted.
        max_id = min(int(m["id"]) for m in msgs) - 1
        time.sleep(args.search_delay)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def get_token(args) -> str:
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    if not token:
        log("Paste your Discord token (input is hidden). See README.md for how to get it.")
        token = getpass.getpass("Token: ").strip()
    token = token.strip('"').strip("'")
    if not token:
        raise FatalError("No token given.")
    return token


def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        description="Bulk-delete your own Discord messages in DMs and servers.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Example: python3 discord_cleaner.py --dry-run\n"
               "         python3 discord_cleaner.py --before 2024-01-01 --skip-pinned",
    )
    scope = p.add_argument_group("what to clean")
    scope.add_argument("--dms-only", action="store_true", help="only DMs / group DMs")
    scope.add_argument("--servers-only", action="store_true", help="only servers")
    scope.add_argument("--only-servers", type=id_list, default=set(), metavar="IDS",
                       help="comma-separated server IDs to clean (others ignored)")
    scope.add_argument("--exclude-servers", type=id_list, default=set(), metavar="IDS",
                       help="comma-separated server IDs to leave alone")
    scope.add_argument("--only-dms", type=id_list, default=set(), metavar="IDS",
                       help="comma-separated DM channel IDs to clean")
    scope.add_argument("--only-channels", type=id_list, default=set(), metavar="IDS",
                       help="inside servers, only these channel IDs")
    scope.add_argument("--exclude-channels", type=id_list, default=set(), metavar="IDS",
                       help="channel / DM IDs to leave alone")
    scope.add_argument("--package", metavar="DIR",
                       help="path to your UNZIPPED Discord data package, to also find closed DMs")

    filt = p.add_argument_group("which messages")
    filt.add_argument("--before", type=parse_date, help="only messages before this date (YYYY-MM-DD)")
    filt.add_argument("--after", type=parse_date, help="only messages after this date (YYYY-MM-DD)")
    filt.add_argument("--content", help="only messages containing this text")
    filt.add_argument("--has", choices=["link", "embed", "file", "video", "image", "sound", "sticker"],
                      help="only messages that have this kind of content")
    filt.add_argument("--skip-pinned", action="store_true", help="keep pinned messages")

    run = p.add_argument_group("how to run")
    run.add_argument("--dry-run", action="store_true", help="list what WOULD be deleted, delete nothing")
    run.add_argument("--export", metavar="FILE",
                     help="save a JSON-lines backup of every message before deleting it")
    run.add_argument("--delete-delay", type=float, default=1.2,
                     help="seconds between deletes (default 1.2; lower = more rate limits)")
    run.add_argument("--search-delay", type=float, default=1.5,
                     help="seconds between search requests (default 1.5)")
    run.add_argument("--limit", type=int, default=0, help="stop after this many deletions")
    run.add_argument("--yes", action="store_true", help="don't ask for confirmation")
    args = p.parse_args(argv)

    if args.dms_only and args.servers_only:
        p.error("--dms-only and --servers-only can't be used together")
    if args.delete_delay < 0.5:
        log("Note: delete delay below 0.5s just causes more rate limiting; using 0.5s.")
        args.delete_delay = 0.5

    try:
        token = get_token(args)
        dc = Discord(token)

        status, me = dc.get("/users/@me")
        if status != 200:
            raise FatalError(f"Couldn't log in (HTTP {status}): {me}")
        my_id = me["id"]
        log(f"Logged in as {me.get('global_name') or me['username']} (@{me['username']}, id {my_id})")

        targets = build_targets(dc, args)
        if not targets:
            log("Nothing to clean with those filters.")
            return 0

        n_dm = sum(t["kind"] == "dm" for t in targets)
        n_g = len(targets) - n_dm
        log(f"\nWill scan {n_dm} DM(s) and {n_g} server(s):")
        for t in targets:
            log(f"  - [{'DM' if t['kind'] == 'dm' else 'Server'}] {t['name']}  ({t['id']})")
        desc = []
        if args.before: desc.append(f"before {args.before:%Y-%m-%d}")
        if args.after: desc.append(f"after {args.after:%Y-%m-%d}")
        if args.content: desc.append(f"containing '{args.content}'")
        if args.has: desc.append(f"with {args.has}")
        if args.skip_pinned: desc.append("keeping pinned")
        log(f"Messages: all of yours{' ' + ', '.join(desc) if desc else ''}")

        if args.dry_run:
            log("\nDRY RUN - nothing will be deleted.")
        elif not args.yes:
            log("\nThis PERMANENTLY deletes your messages. It cannot be undone.")
            if input("Type DELETE to continue: ").strip() != "DELETE":
                log("Cancelled.")
                return 1

        stats = {"deleted": 0, "skipped": 0, "failed": 0, "targets_skipped": 0}
        export_fh = open(args.export, "a", encoding="utf-8") if args.export else None
        started = time.time()
        try:
            for t in targets:
                process_target(dc, t, my_id, args, stats, export_fh)
        except KeyboardInterrupt:
            log("\nStopped.")
        finally:
            if export_fh:
                export_fh.close()

        mins = (time.time() - started) / 60
        verb = "would delete" if args.dry_run else "deleted"
        log("\n----- Summary -----")
        log(f"Messages {verb}: {stats['deleted']}")
        log(f"Kept/skipped:      {stats['skipped']}")
        log(f"Failed:            {stats['failed']}")
        log(f"DMs/servers skipped (no access etc.): {stats['targets_skipped']}")
        log(f"Rate limit waits:  {dc.rate_limit_hits}")
        log(f"Time:              {mins:.1f} min")
        if stats["failed"] or stats["targets_skipped"]:
            log("Tip: re-running later is safe; it only finds what's still there.")
        return 0
    except FatalError as e:
        log(f"\nError: {e}")
        return 2
    except KeyboardInterrupt:
        log("\nCancelled.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
