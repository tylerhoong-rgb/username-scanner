#!/usr/bin/env python3
"""Username scanner: find available names on Roblox, Minecraft and Discord.

Run with no arguments for a menu, or see --help. Standard library only.
Hits trigger a notification; you claim the name yourself.
Instagram has no reliable public lookup, so its names are only listed.
"""
import argparse
import csv
import itertools
import json
import math
import os
import queue
import random
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime
from pathlib import Path

OUT = Path(__file__).resolve().parent / "username_results"
WORDS = str(Path(__file__).resolve().parent / "words.txt")  # filtered list, 3-8 letters
LETTERS = "abcdefghijklmnopqrstuvwxyz"
DIGITS = "0123456789"
CLASSES = {"l": LETTERS, "d": DIGITS, "a": LETTERS + DIGITS,
           "v": "aeiou", "c": "bcdfghjklmnpqrstvwxyz"}
LEET = {"a": "a4", "b": "b8", "e": "e3", "g": "g9", "i": "i1", "l": "l1",
        "o": "o0", "s": "s5", "t": "t7", "z": "z2"}

FREE, TAKEN, INVALID, UNKNOWN = "available", "taken", "invalid", "unknown"
COLORS = {FREE: "92;1", TAKEN: "90", INVALID: "90", UNKNOWN: "93"}
stop = threading.Event()
lock = threading.Lock()


def say(text, color=None):
    if color and sys.stdout.isatty():
        text = f"\033[{color}m{text}\033[0m"
    with lock:
        print(text, flush=True)


# ---------- platform lookups ----------

class RateLimited(Exception):
    def __init__(self, wait):
        self.wait = wait


def fetch(url, body=None):
    """Return (status, parsed JSON). Raises RateLimited on HTTP 429."""
    headers = {"User-Agent": "username-scanner/1.0", "Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
        if status == 429:
            try:
                wait = float(e.headers.get("Retry-After") or 0)
            except ValueError:
                wait = 0
            raise RateLimited(wait)
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = {}
    return status, parsed if isinstance(parsed, dict) else {}


def check_roblox(name):
    query = urllib.parse.urlencode(
        {"Username": name, "Birthday": "2000-01-01", "Context": "Signup"})
    status, d = fetch("https://auth.roblox.com/v1/usernames/validate?" + query)
    if status != 200 or "code" not in d:
        return UNKNOWN
    # 0 = valid, 1 = in use, anything else = refused (filtered, bad format...)
    return {0: FREE, 1: TAKEN}.get(d["code"], INVALID)


def check_minecraft(name):
    status, d = fetch("https://api.mojang.com/users/profiles/minecraft/" + name)
    if status == 200 and "id" in d:
        return TAKEN
    # Require Mojang's own message so an unrelated 404 is not a false hit.
    if status == 404 and "find any profile" in d.get("errorMessage", ""):
        return FREE
    return UNKNOWN


def check_discord(name):
    status, d = fetch("https://discord.com/api/v9/unique-username/"
                      "username-attempt-unauthed", {"username": name})
    if status == 200 and isinstance(d.get("taken"), bool):
        return TAKEN if d["taken"] else FREE
    if status == 400 and "username" in d.get("errors", {}):
        return INVALID
    return UNKNOWN


# check function, seconds between requests, name rule, page to claim on
PLATFORMS = {
    "roblox": (check_roblox, 0.5,
               r"(?=.{3,20}$)[a-z0-9]+(_[a-z0-9]+)?", "https://www.roblox.com/"),
    "minecraft": (check_minecraft, 1.1, r"[a-z0-9_]{3,16}",
                  "https://www.minecraft.net/en-us/msaprofile/mygames/editprofile"),
    "discord": (check_discord, 4.0,
                r"(?!.*\.\.)[a-z0-9_.]{2,32}", "https://discord.com/register"),
    "instagram": (None, 0,
                  r"(?!.*\.\.)(?!\.)[a-z0-9_.]{1,30}(?<!\.)", None),
}


# Discord blocks for up to half an hour with no warning, after anything from 1 to
# 20 lookups. A fixed budget makes that less likely. It is saved between runs.
BUDGET_MAX, BUDGET_SPAN = 12, 35 * 60


class DiscordBudget:
    def __init__(self, path):
        self.path, self.times, self.until = path, [], 0
        try:
            saved = json.loads(path.read_text())
            self.times, self.until = list(saved["times"]), float(saved["until"])
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def wait(self):
        now = time.time()
        self.times = [t for t in self.times if t > now - BUDGET_SPAN]
        full = len(self.times) >= BUDGET_MAX
        next_free = self.times[-BUDGET_MAX] + BUDGET_SPAN if full else 0
        return max(self.until - now, next_free - now, 0)

    def used(self, blocked_for=0):
        if blocked_for:
            self.until = time.time() + blocked_for
        else:
            self.times.append(time.time())
        self.path.write_text(json.dumps({"times": self.times, "until": self.until}))


# ---------- name generators ----------

def product(sets, shuffle, seed):
    """Every combination of the character sets, in order or shuffled.

    Shuffling steps through the index space with a stride coprime to its size,
    which visits each name exactly once without holding them in memory.
    """
    sets = ["".join(dict.fromkeys(s)) for s in sets]
    total = math.prod(map(len, sets))
    step, start = 1, 0
    if shuffle and total > 2:
        rng = random.Random(seed)
        start = rng.randrange(total)
        step = rng.randrange(1, total)
        while math.gcd(step, total) != 1:
            step = rng.randrange(1, total)
    for i in range(total):
        n, chars = (start + i * step) % total, []
        for s in reversed(sets):
            n, r = divmod(n, len(s))
            chars.append(s[r])
        yield "".join(reversed(chars))


def parse_pattern(pattern):
    """?l letter, ?d digit, ?a either, ?v vowel, ?c consonant, [xyz] a set."""
    sets, pos = [], 0
    for m in re.finditer(r"\?([ldavc])|\[([a-z0-9_.]+)\]|([a-z0-9_.])", pattern.lower()):
        if m.start() != pos:
            break
        pos = m.end()
        sets.append(CLASSES[m[1]] if m[1] else m[2] or m[3])
    if not sets or pos != len(pattern):
        raise ValueError(f"cannot read pattern {pattern!r} at position {pos + 1}")
    return sets


def parse_lengths(text):
    m = re.fullmatch(r"(\d+)(?:-(\d+))?", text.strip())
    lo, hi = (int(m[1]), int(m[2] or m[1])) if m else (0, 0)
    if not 1 <= lo <= hi <= 32:
        raise ValueError("length must look like 4 or 3-5 (maximum 32)")
    return lo, hi


def names(a):
    """Yield candidate names for the chosen mode, without duplicates."""
    if a.mode == "chars":
        lo, hi = parse_lengths(a.length)
        for n in range(lo, hi + 1):
            yield from product([a.chars.lower()] * n, a.shuffle, a.seed)
    elif a.mode == "pattern":
        yield from product(parse_pattern(a.pattern), a.shuffle, a.seed)
    elif a.mode == "leet":
        yield from product([LEET.get(c, c) for c in a.word.lower()], a.shuffle, a.seed)
    else:
        lo, hi = parse_lengths(a.length)
        with open(a.wordlist, encoding="utf-8", errors="ignore") as f:
            words = dict.fromkeys(w.strip().lower() for w in f)
        words = [w for w in words if lo <= len(w) <= hi]
        if a.shuffle:
            random.Random(a.seed).shuffle(words)
        for w in words:
            yield a.prefix.lower() + w + a.suffix.lower()


# ---------- scanning ----------

def notify(platform, name):
    say(f"\a  *** {platform}: {name} looks available ***", COLORS[FREE])
    if sys.platform == "darwin":
        # Passed as arguments, never spliced into the AppleScript source.
        subprocess.run(["osascript", "-e", "on run argv", "-e",
                        "display notification (item 2 of argv) with title (item 1 of argv)"
                        ' sound name "Glass"', "-e", "end run",
                        "Username available", f"{platform}: {name}"],
                       capture_output=True, check=False)


def load_done(path):
    if not path.exists():
        return set()
    with open(path, newline="") as f:
        return {row[0] for row in csv.reader(f) if row}


def lookup(platform, check, name, budget=None):
    """Check one name, waiting out rate limits and retrying network errors."""
    failures, backoff = 0, 15
    while not stop.is_set():
        if budget:
            pause = budget.wait()
            if pause:
                until = datetime.fromtimestamp(time.time() + pause)
                say(f"  {platform}: pausing until {until:%H:%M} to stay under "
                    "its limit", COLORS[UNKNOWN])
                stop.wait(pause + 1)
                continue
            budget.used()
        try:
            result = check(name)
            if result != UNKNOWN:
                return result
        except RateLimited as e:
            wait = max(e.wait, backoff)
            backoff = min(backoff * 2, 600)
            if budget:
                budget.used(blocked_for=wait)
            say(f"  {platform}: rate limited, waiting {wait:.0f}s", COLORS[UNKNOWN])
            stop.wait(wait)
            continue
        except OSError as e:
            say(f"  {platform}: {e}", COLORS[UNKNOWN])
        failures += 1
        if failures == 3:
            return UNKNOWN
        stop.wait(5 * failures)
    return None


def free_elsewhere(feed):
    """Yield names found free on other platforms: earlier ones, then new ones."""
    path, given = OUT / "available.txt", set()
    earlier = [line.split() for line in path.read_text().splitlines()] if path.exists() else []
    for row in earlier:
        if len(row) == 3 and row[1] != "discord" and row[2] not in given:
            given.add(row[2])
            yield row[2]
    while not stop.is_set():
        try:
            name = feed.get(timeout=0.3)
        except queue.Empty:
            continue
        if name is None:
            return
        if name not in given:
            given.add(name)
            yield name


def scan(platform, a, summary, feed=None):
    check, delay, rule, claim_url = PLATFORMS[platform]
    delay = max(delay, a.delay or 0)
    path = OUT / f"{platform}_checked.csv"
    done = load_done(path)
    is_discord = platform == "discord"
    budget = DiscordBudget(OUT / "discord_budget.json") if is_discord else None
    source = free_elsewhere(feed) if is_discord and feed else names(a)
    counts = dict.fromkeys((FREE, TAKEN, INVALID, UNKNOWN), 0)
    checked = unknown_run = 0
    with open(path, "a", newline="") as log, open(OUT / "available.txt", "a") as hits:
        writer = csv.writer(log)
        for name in source:
            if stop.is_set() or (a.limit and checked >= a.limit):
                break
            if name in done or not re.fullmatch(rule, name):
                continue
            result = lookup(platform, check, name, budget)
            if result is None:
                break
            checked += 1
            counts[result] += 1
            if result == UNKNOWN:
                say(f"  {platform:<10}{name:<20}{result}", COLORS[result])
                unknown_run += 1
                if unknown_run == 5:
                    say(f"  {platform}: 5 unclear answers in a row, stopping. "
                        "The lookup may have changed.", COLORS[UNKNOWN])
                    break
            else:
                unknown_run = 0
                done.add(name)
                now = datetime.now().isoformat(timespec="seconds")
                writer.writerow([name, result, now])
                log.flush()
                if result == FREE:
                    hits.write(f"{now}  {platform:<10} {name}\n")
                    hits.flush()
                    notify(platform, name)
                    if feed and not is_discord:
                        feed.put(name)
                    if a.open and counts[FREE] == 1:
                        webbrowser.open(claim_url)
                else:
                    say(f"  {platform:<10}{name:<20}{result}", COLORS[result])
            stop.wait(delay)
    summary[platform] = counts


def list_instagram(a):
    rule = PLATFORMS["instagram"][2]
    valid = (n for n in names(a) if re.fullmatch(rule, n))
    path = OUT / "instagram_to_check.txt"
    picked = list(itertools.islice(valid, a.limit or 500))
    path.write_text("".join(f"{n}  https://www.instagram.com/{n}/\n" for n in picked))
    say(f"  instagram: {len(picked)} names NOT checked, listed in {path}", COLORS[UNKNOWN])


# ---------- menu and command line ----------

def ask(prompt, default=""):
    return input(f"{prompt}{f' [{default}]' if default else ''} > ").strip() or default


def menu(a):
    print("\n  USERNAME SCANNER\n"
          "  1  By length       every name of a given length\n"
          "  2  Dictionary      real words\n"
          "  3  Characters      every combination of characters you pick\n"
          "  4  Pattern         e.g. ?l?l?d, x?v?v, [abc]?d\n"
          "  5  Variations      number swaps of one word, e.g. ghost -> gh0st\n")
    choice = ask("Select option", "1")
    if choice == "1":
        a.mode, a.length = "chars", ask("Length, e.g. 4 or 3-4", "4")
        kind = ask("Use letters (l), digits (d) or both (a)", "l").lower()
        a.chars = CLASSES[kind if kind in "lda" else "l"]
    elif choice == "2":
        a.mode, a.length = "words", ask("Word length", "4-6")
        a.wordlist = ask("Word list file", WORDS)
    elif choice == "3":
        a.mode, a.chars = "chars", ask("Characters", "xyz0")
        a.length = ask("Length", "4")
    elif choice == "4":
        print("  ?l letter  ?d digit  ?a either  ?v vowel  ?c consonant  [abc] a set")
        a.mode, a.pattern = "pattern", ask("Pattern", "?c?v?c?v")
    elif choice == "5":
        a.mode, a.word = "leet", ask("Word", "ghost")
    else:
        sys.exit("Not an option.")
    a.platforms = ask("Platforms", "roblox,minecraft,discord")
    a.shuffle = ask("Random order? y/n", "y").lower().startswith("y")
    a.limit = int(ask("Max names per platform (0 = no limit)", "200"))
    a.open = ask("Open the claim page on the first hit? y/n", "n").lower().startswith("y")


def parse_args():
    p = argparse.ArgumentParser(description="Scan for available usernames.")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-p", "--platforms", default="roblox,minecraft,discord",
                        help="comma separated: " + ", ".join(PLATFORMS))
    common.add_argument("-n", "--limit", type=int, default=0,
                        help="max names to check per platform (default: no limit)")
    common.add_argument("--shuffle", action="store_true", help="random order")
    common.add_argument("--seed", type=int, default=1, help="changes the random order")
    common.add_argument("--delay", type=float,
                        help="seconds between checks (can only slow the defaults down)")
    common.add_argument("--open", action="store_true",
                        help="open the claim page on each platform's first hit")
    common.add_argument("--discord-all", action="store_true",
                        help="check every name on Discord, not only names already "
                             "free on another chosen platform")
    common.add_argument("--dry-run", action="store_true",
                        help="print the names without checking them")
    sub = p.add_subparsers(dest="mode")
    c = sub.add_parser("chars", parents=[common], help="all combinations by length")
    c.add_argument("length", help="4 or 3-5")
    c.add_argument("--chars", default=LETTERS, help="characters to use (default a-z)")
    w = sub.add_parser("words", parents=[common], help="dictionary words")
    w.add_argument("length", help="4 or 3-5, before any prefix or suffix")
    w.add_argument("--wordlist", default=WORDS)
    w.add_argument("--prefix", default="")
    w.add_argument("--suffix", default="")
    t = sub.add_parser("pattern", parents=[common], help="e.g. '?l?l?d' or 'x[aei]?d'")
    t.add_argument("pattern", help="?l letter ?d digit ?a either ?v vowel ?c consonant [set]")
    v = sub.add_parser("leet", parents=[common], help="number swaps of one word")
    v.add_argument("word")
    a = p.parse_args()
    if a.mode is None:
        a = argparse.Namespace(seed=1, delay=None, dry_run=False, discord_all=False, prefix="",
                               suffix="", wordlist=WORDS)
        menu(a)
    return a


def main():
    try:
        a = parse_args()
        chosen = list(dict.fromkeys(
            x.strip().lower() for x in a.platforms.split(",") if x.strip()))
        bad = [x for x in chosen if x not in PLATFORMS]
        if bad or not chosen:
            raise ValueError(f"unknown platform: {', '.join(bad) or '(none)'}")
        next(names(a), None)  # surfaces a bad length, pattern or word list now
        if a.dry_run:
            for name in itertools.islice(names(a), a.limit or None):
                print(name)
            return
    except (ValueError, OSError) as e:
        sys.exit(f"Error: {e}")
    except (EOFError, KeyboardInterrupt):
        sys.exit("\nCancelled.")
    except BrokenPipeError:
        os._exit(0)

    OUT.mkdir(exist_ok=True)
    if "instagram" in chosen:
        list_instagram(a)
    summary = {}
    live = [x for x in chosen if x != "instagram"]
    feed = queue.Queue() if "discord" in live and len(live) > 1 and not a.discord_all else None
    threads = {x: threading.Thread(target=scan, args=(x, a, summary, feed), daemon=True)
               for x in live}
    if not threads:
        return
    say("Scanning. Ctrl+C stops; the same command resumes later.\n")
    if feed:
        say("Discord only gets names found free elsewhere (--discord-all to change).\n")
    for t in threads.values():
        t.start()
    try:
        # Discord last: the others finishing is what ends its feed.
        for x in sorted(threads, key=lambda x: x == "discord"):
            if x == "discord" and feed:
                feed.put(None)
            while threads[x].is_alive():
                threads[x].join(0.3)
    except KeyboardInterrupt:
        say("\nStopping...")
        stop.set()
        for t in threads.values():
            t.join(20)
    print()
    for platform, c in summary.items():
        print(f"  {platform:<10}" + "  ".join(f"{v} {k}" for k, v in c.items()))
    print(f"\nHits are saved in {OUT / 'available.txt'}")


if __name__ == "__main__":
    main()
