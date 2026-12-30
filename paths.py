#!/usr/bin/env python3
"""
paths.py - Lists and edits MeshCore paths, and sets one in the radio.

Designed by Jim Glover (KX0U) and written by Claude, Anthropic's AI. December 2026.

mesh-path.py uses this file for its path commands. It also runs by itself: with no command it
shows the list. A path keeps its number permanently, and the commands use that number. Only
"set" and "read" use the radio.

It needs path_store.py in the same folder, and path_test.py for "set" and "read". The list is
in paths.json and the evidence in path_results.jsonl; path_store.py describes both.
"""

# ======================= SETTINGS =======================
WHO = ""                  # Whose paths, unless you add --who and a name. Blank: the person
                          # mesh-path's /setup saved.
APP_TRIES = 10            # How many tries your app gives a message. Used for the estimate of
                          # how many messages a path gets through.
CHANNEL = "your channel"  # Where the line from "send" gets pasted.
CHANNEL_LIMIT = 130       # Longest line to make for it.
SUGGEST_TRIES = 30        # Suggest approving or retiring a path only after this many
                          # tries in the last week.
SUGGEST_SHARE = 80        # Suggest approving it if it should get at least this percent of
                          # messages through within APP_TRIES tries.
HEARD_SHOWN = 5           # Show only this many of the paths that have only been heard.
SUGGEST_DEAD_DAYS = 3     # Suggest retiring one that has been tried but hasn't worked for this long.
# ===============================================================================

COMMANDS = """N is a path's number from the list.
   python paths.py                     List the paths (--all includes retired ones)
   python paths.py show N              Show one path in detail
   python paths.py copy N              Copy a path to the clipboard

   python paths.py set N               Store a path in the radio
   python paths.py read                Read the path the radio has stored
   python paths.py send [N]            Produce the line that suggests a path to the other station:
                                       path N, or the mirror of the one you have set

   python paths.py add PATH [note]     Add a path from you to a contact, such as a1b2,c3d4,e5f6
   python paths.py add-from PATH       Add a path from a contact to you, starting on their side
   python paths.py note N TEXT         Annotate a path
   python paths.py good N              Approve a path for use when the set path fails
   python paths.py candidate N         Return a path to candidate status
   python paths.py retire N            Withdraw a path, but keep its record
   python paths.py remove N            Delete a path

   python paths.py rename OLD NEW      Replace a repeater's ID in every path
   python paths.py help                Show this list
Add --who and part of a name to select a contact, such as --who bob"""

VERSION = "2.4"

import argparse
import asyncio
import re
import shutil
import subprocess
import sys
import time

try:
    import path_store as ps
except ImportError as e:
    print(f"paths.py needs path_store.py in the same folder. ({e})")
    sys.exit(1)

WHO = WHO or ps.setting("person")
CMD = "python paths.py "      # how its suggestions tell you to run a command (mesh-path: "/")
ALL = "--all"                    # ...and to show everything (mesh-path: "/paths all")
FOUND = {"you": "entered by you", "radio": "stored in the radio", "heard": "received packets", "mirror": "mirror of another path",
         "flood": "an acknowledged flood", "suggested": "suggested by them", "path_test": "path_test.py"}      # found_by, in words
DAY = 86400


class Problem(Exception):
    """A plain message to show; nothing else to do."""


# ------------------------------------------------------------------ words

def when(t):
    if not t:
        return "-"
    if time.time() - t < DAY and time.strftime("%d") == time.strftime("%d", time.localtime(t)):
        return time.strftime("%H:%M", time.localtime(t))
    return time.strftime("%b %d %H:%M", time.localtime(t))


def share(ok, n):
    return f"{ok / n:.0%} of {n}" if n else "-"


def in_app(ok, n):
    """The share of messages that should get through within the app's tries."""
    return 1 - (1 - ok / n) ** APP_TRIES if n else 0.0


def first(who):
    return who.split()[0]


def side_words(side, who):
    return f"you to {first(who)}" if side == "to" else f"{first(who)} to you"


def tidy(text):
    """One line, fit for a list."""
    return " ".join(str(text or "").split())


def radios_with(c, field, path):
    """The radios of yours that a path is set on (or that they were asked about)."""
    out = []
    for radio, v in c.get(field, {}).items():
        if isinstance(v, dict) and v.get("path") == path:
            out.append((radio, v))
    return out


def marks(c, side, e, who):
    if side == "to":
        on = [r for r, _v in radios_with(c, "set_now", e["path"])]
        return f"<- set on {', '.join(on)}" if on else ""
    asked = radios_with(c, "asked", e["path"])
    return "; ".join(f"<- suggested to {first(who)} for {r}, {v.get('when', '')[:10]}"
                     for r, v in asked)


def copy_text(text):
    """Put text on the clipboard. True if it worked."""
    if sys.platform != "win32":
        for tool in (["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "-ib"], ["pbcopy"]):
            if shutil.which(tool[0]):
                try:
                    subprocess.run(tool, input=text.encode(), check=True, timeout=5,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    return True
                except (OSError, subprocess.SubprocessError):
                    pass
        return False
    try:
        data = text.encode("ascii") if text.isascii() else text.encode("utf-16")
        subprocess.run("clip", input=data, check=True, shell=True, timeout=10)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


# ------------------------------------------------------------------ choosing

def open_book():
    """The list, with any lines added by hand given their numbers."""
    book = ps.load()
    if book.numbered:
        with ps.change() as book:
            n = book.numbered
        print(f"(Numbered {n} path{'s' if n > 1 else ''} added by hand.)")
    return book


def find(book, args):
    """(name in the list, problem). mesh-path has already worked out exactly who's meant, so
    for it only that person will do; otherwise part of a name is enough."""
    if getattr(args, "exact", False):
        if args.who in book.contacts:
            return args.who, ""
        return None, f"There are no paths for {args.who}. {CMD}add adds one."
    return book.find_contact(args.who)


def person(book, args):
    who, why = find(book, args)
    if who is None:
        if not book.contacts and not getattr(args, "exact", False):
            raise Problem("The list is empty. To add a path:  python paths.py add a1b2,c3d4,e5f6")
        raise Problem(why)
    return who


def pick(book, who, words, what, side=None):
    """The path whose number was typed (asked for if it wasn't). side: the only direction
    that makes sense."""
    if not words:
        show_list(book, who, False, side)
        try:
            words = [input(f"Number of the path to {what}: ")]
        except EOFError:
            words = [""]
    t = words[0].strip().lstrip("#")
    if not t.isdigit():
        raise Problem(f"'{words[0]}' isn't a path number." if t else "No number was given. Nothing was changed.")
    s, e = book.by_number(who, int(t))
    if e is None:
        raise Problem(f"{who} has no path number {t}.")
    if side and s != side:
        m = book.by_path(who, side, ps.mirror(e["path"]))
        hint = f" Its mirror is path {m['no']}." if m else ""
        raise Problem(f"Path {t} runs from {side_words(s, who)}, the wrong direction for this.{hint}")
    return s, e


# ------------------------------------------------------------------ the list

def ranked(book, who, side, results, retired):
    c = book.contacts[who]
    rows = []
    for e in c[side]:
        if e["status"] == "retired" and not retired:
            continue
        tries = ps.results_for(results, who, c.get("key", ""), side, e)
        seen = ps.sightings(results, who, c.get("key", ""), side, e)
        rank = {"heard": 1, "retired": 2}.get(e["status"], 0)
        twin = book.by_path(who, "from", ps.mirror(e["path"])) if side == "to" and rank == 1 else None
        if twin:                          # an unproven mirror: rank it by when theirs was heard
            seen = ps.sightings(results, who, c.get("key", ""), "from", twin)
        recent = -max(seen, default=0) if rank == 1 else -ps.recent_score(tries)
        rows.append((rank, recent, e["no"], e, tries, seen))
    return [(e, tries, seen) for _r, _s, _n, e, tries, seen in sorted(rows, key=lambda x: x[:3])]


def show_list(book, who, retired=False, only=None):
    results = ps.read_results()
    c = book.contacts[who]
    now = time.time()
    hints = []
    hidden = 0
    for side in ps.SIDES:
        if only and side != only:
            continue
        hidden += sum(e["status"] == "retired" for e in c[side]) if not retired else 0
        print()
        print(f"Paths from {'you to ' + who if side == 'to' else who + ' to you'}, best lately first:")
        rows = ranked(book, who, side, results, retired)
        if not rows:
            print("   (none)")
            continue
        wide = max([len(e["path"]) for e, _t, _h in rows] + [4])
        more = [e["no"] for e, _t, _h in rows if e["status"] == "heard"][HEARD_SHOWN:] if not retired else []
        print(f"   {'No':>3}  {'Path':<{wide}}  {'Status':<9}  {'Last 24 h':>11}  {'Overall':>11}  Last worked")
        for e, tries, seen in rows:
            if e["no"] in more:
                continue
            ok1, n1, _g, _l = ps.tally(tries, now - DAY)
            ok, n, worked, _last = ps.tally(tries)
            mark = marks(c, side, e, who)
            twin = book.by_path(who, "from", ps.mirror(e["path"])) if side == "to" and e["status"] == "heard" else None
            if twin:
                mark = f"mirror of {twin['no']}, untried" + (f"  {mark}" if mark else "")
                if tries:
                    mark = mark.replace("untried", "unproven")
            elif seen:
                mark = (f"heard {'once' if len(seen) == 1 else f'{len(seen)} times'}, latest "
                        f"{when(max(seen))}" + (f"  {mark}" if mark else ""))
            print(f"   {e['no']:>3}  {e['path']:<{wide}}  {e['status']:<9}  {share(ok1, n1):>11}  "
                  f"{share(ok, n):>11}  {when(worked)}" + (f"  {mark}" if mark else ""))
            if tidy(e.get("note")):
                print(f"        {tidy(e['note'])}")
            h = suggestion(e, tries, now)
            if h:
                hints.append(h)
        if more:
            print(f"        ...and {len(more)} more unproven ({ALL} shows them)")
    print()
    print("Percentages are the share of traces that returned, so they reflect both directions." if c.get("kind") == 2 else
          "Percentages are the share of tries that were acknowledged, so they reflect both directions.")
    if hidden:
        print(f"({hidden} retired; {ALL} shows {'it' if hidden == 1 else 'them'}.)")
    for h in dict.fromkeys(hints):
        print(h)


def suggestion(e, tries, now):
    """Something to suggest about a path, or ''. The user decides."""
    ok, n, _w, _l = ps.tally(tries, now - 7 * DAY)
    _ok, _n, worked, last = ps.tally(tries)
    if n < SUGGEST_TRIES or e["status"] == "retired":
        return ""
    dead = now - SUGGEST_DEAD_DAYS * DAY
    if worked < dead and last - max(worked, min(r["t"] for r in tries)) > SUGGEST_DEAD_DAYS * DAY:
        return (f"Path {e['no']} has been tried without success since "
                f"{when(worked) if worked else 'it was added'}. To retire it: {CMD}retire {e['no']}")
    if e["status"] == "candidate" and worked >= dead and in_app(ok, n) * 100 >= SUGGEST_SHARE:
        return (f"Path {e['no']} had {ok} of {n} tries acknowledged in the past week, enough for about "
                f"{in_app(ok, n):.0%} of messages\n   at {APP_TRIES} tries each. To approve it: {CMD}good {e['no']}")
    return ""


def show_one(book, who, side, e):
    c = book.contacts[who]
    results = ps.read_results()
    tries = ps.results_for(results, who, c.get("key", ""), side, e)
    now = time.time()
    print()
    print(f"Path {e['no']}, {side_words(side, who)}: {e['path']}")
    ends = ["you"] + ps.hops_of(e["path"]) + [first(who)]
    if side == "from":
        ends[0], ends[-1] = ends[-1], ends[0]
    print("   " + " -> ".join(f"{h} ({book.name_of(h)})" if book.name_of(h) else h for h in ends))
    print(f"   Status: {e['status']}. Source: {FOUND.get(e.get('found_by'), e.get('found_by')) or 'unknown'}. Added: {e.get('added') or 'unknown'}.")
    if tidy(e.get("note")):
        print(f"   Note: {tidy(e['note'])}")
    if marks(c, side, e, who):
        print("   Now: " + marks(c, side, e, who).replace("<- ", ""))
    if e.get("was"):
        print(f"   Before a repeater's ID changed: {'; '.join(e['was'])}")
    other = "from" if side == "to" else "to"
    m = book.by_path(who, other, ps.mirror(e["path"]))
    print(f"   Mirror, {side_words(other, who)}: {ps.mirror(e['path'])}"
          + (f" (path {m['no']})" if m else " (not listed)"))
    print()
    seen = ps.sightings(results, who, c.get("key", ""), side, e)
    if seen:
        print(f"   Seen in {first(who)}'s packets {'once' if len(seen) == 1 else f'{len(seen)} times'}, latest {when(max(seen))}.")
    if not tries:
        print("   Not tried.")
        return
    for label, since in (("Last 24 hours", now - DAY), ("Last 7 days", now - 7 * DAY), ("Overall", 0)):
        ok, n, _w, _l = ps.tally(tries, since)
        if not n:
            print(f"   {label}: not tried")
            continue
        msgs = {}
        for r in tries:
            if r["t"] >= since:
                k = (r.get("script"), r.get("msg"))
                msgs[k] = msgs.get(k, False) or bool(r.get("ok"))
        got = sum(msgs.values())
        print(f"   {label}: {ok} of {n} tries acknowledged ({ok / n:.0%}); "
              f"{got} of {len(msgs)} messages ({got / len(msgs):.0%})")
    ok, n, worked, last = ps.tally(tries)
    print(f"   Last worked: {when(worked)}. Last tried: {when(last)}.")
    lost = {}
    for r in tries:
        if not r.get("ok"):
            lost[r.get("last") or ""] = lost.get(r.get("last") or "", 0) + 1
    if lost and side == "to":
        print("   Where the unacknowledged tries were last heard:")
        order = ps.hops_of(tries[-1].get("out") or "direct")
        for k in sorted(lost, key=lambda k: (k == "them", order.index(k) if k in order else -1)):
            what = (f"reached {first(who)}, but the ACK was lost" if k == "them" else
                    "not heard after leaving your radio" if not k else
                    f"relayed by {k}" + (f" ({book.name_of(k)})" if book.name_of(k) else ""))
            print(f"      {lost[k]:>5}  {what}")
    pairs = {}
    field = "back" if side == "to" else "out"
    for r in tries:
        x = pairs.setdefault(r.get(field) or "", [0, 0])
        x[0] += bool(r.get("ok"))
        x[1] += 1
    if len(pairs) > 1:
        print(f"   By the path in use the other way, {side_words(other, who)}:")
        for p, (a, b) in sorted(pairs.items(), key=lambda x: -x[1][1]):
            print(f"      {p or 'unknown':<32} {a} of {b} ({a / b:.0%})")


# ------------------------------------------------------------------ editing

def cmd_add(args, words, side):
    if not words:
        raise Problem("Give the path, such as:  python paths.py add a1b2,c3d4,e5f6")
    # "a1b2, 6d7e, 8f90 a note": pieces belong to the path while a comma joins them, or while
    # they look like more repeater IDs (PowerShell turns a1b2,6d7e into a1b2 6d7e).
    k = 1
    size = len(words[0].split(",")[0])
    while k < len(words) and (words[k - 1].endswith(",") or words[k].startswith(",") or (
            len(words[k]) == size and all(ch in "0123456789abcdef" for ch in words[k].lower()))):
        k += 1
    try:
        path = ps.clean_path(",".join(words[:k]))
    except ValueError as e:
        raise Problem(f"Invalid path: {e}.")
    note = " ".join(words[k:])
    with ps.change() as book:
        who, why = find(book, args)
        started = who is None
        if started:
            if "matches several" in why:
                raise Problem(why)
            who = args.who
        c = book.add_contact(who, getattr(args, "key", ""))
        hops = ps.hops_of(path)
        end = hops[-1] if side == "to" else hops[0]
        if hops and c.get("key", "").startswith(end) and len(end) >= 4:
            raise Problem(f"{end} is {first(who)}'s own node. Leave it out, since a path lists only the repeaters.")
        e, new = book.add_path(who, side, path, "you", note)
        if not new:
            raise Problem(f"That is already path {e['no']} for {who} ({e['status']}).")
    if started:
        print(f"New contact on the list: {who}")
    print(f"Added path {e['no']}, {f'you to {who}' if side == 'to' else f'{who} to you'}: {path}")


def cmd_note(args, words):
    book = open_book()
    who = person(book, args)
    _s, e = pick(book, who, words[:1], "change the note of")
    text = " ".join(words[1:])
    if len(words) < 2:
        text = input("New note (Enter clears it): ").strip()
    with ps.change() as book:
        _s, e = book.by_number(who, e["no"])
        e["note"] = text
    print(f"Path {e['no']}: {text or 'note cleared'}")


def cmd_status(args, words, status):
    book = open_book()
    who = person(book, args)
    side, e = pick(book, who, words, {"good": "approve", "candidate": "make a candidate",
                                      "retired": "retire"}[status])
    if e["status"] == status:
        print(f"Path {e['no']} is already {status}.")
        return
    key = book.contacts[who].get("key", "")
    tries = ps.results_for(ps.read_results(), who, key, side, e)
    ok1, n1, _w, _l = ps.tally(tries, time.time() - DAY)
    ok7, n7, _w, _l = ps.tally(tries, time.time() - 7 * DAY)
    ok, n, worked, _l = ps.tally(tries)
    with ps.change() as book:
        _s, x = book.by_number(who, e["no"])
        old, x["status"] = x["status"], status
    ps.add_results([{"kind": "status", "time": ps.iso(), "script": "paths", "who": who, "key": key,
                     "side": side, "path": e["path"], "old": old, "new": status, "by": "you",
                     "day": [ok1, n1], "week": [ok7, n7], "all": [ok, n],
                     "worked": ps.iso(worked) if worked else ""}])
    print(f"Path {e['no']}, {e['path']}, is now {status} (previously {old}).")
    if status == "retired" and marks(book.contacts[who], side, e, who):
        print("   The radio still has it set. /set selects another." if CMD == "/" else "   The radio still has it set. Set another one.")


def cmd_remove(args, words):
    book = open_book()
    who = person(book, args)
    side, e = pick(book, who, words, "remove")
    no, path = e["no"], e["path"]
    twin = book.by_path(who, "from" if side == "to" else "to", ps.mirror(path))
    on = [r for r, _v in radios_with(book.contacts[who], "set_now", path)] if side == "to" else []
    if (args.radio or book.d.get("my_radio") or "") in on:
        raise Problem(f"Path {no} wasn't removed, because your radio has it set for {who}.\n"
                      f"Set another one first" + (f", or clear it with {CMD}set flood." if CMD == "/" else "."))
    if side == "to" and twin and twin["status"] != "retired" and ps.learned(twin):
        raise Problem(f"Path {no} is the mirror of path {twin['no']}, which was learned from {first(who)}, so it would be "
                      f"added again.\nTo stop using it: {CMD}retire {no}\n"
                      f"To delete both: {CMD}remove {twin['no']}, then {CMD}remove {no}")
    tries = ps.results_for(ps.read_results(), who, book.contacts[who].get("key", ""), side, e)
    with ps.change() as book:
        book.remove(who, side, path)
    print(f"Removed path {no}, {f'you to {who}' if side == 'to' else f'{who} to you'}: {path}")
    if tries:
        print("   Its results are kept, and count again if the path is added back.")
    if on:
        print(f"   {', '.join(on)} still has it set, so it returns when that radio is used.")
    if side == "from" and ps.learned(e):
        print(f"   It returns if {first(who)}'s packets are seen taking it again. Retiring a path prevents that.")
    if side == "from" and twin:
        print(f"   Its mirror is still listed. To delete it: {CMD}remove {twin['no']}")


def cmd_rename(words):
    if len(words) != 2:
        raise Problem(f"Give the old and new IDs, such as: {CMD}rename a1b2 5e6f")
    try:
        old, new = (ps.clean_path(w) for w in words)
    except ValueError as e:
        raise Problem(f"{e}.")
    if len(ps.hops_of(old)) != 1 or len(ps.hops_of(new)) != 1 or len(old) != len(new):
        raise Problem("Give one repeater ID for each, of the same length.")
    if old == new:
        raise Problem("The two IDs are the same.")

    def swap(p):
        return ",".join(new if h == old else h for h in ps.hops_of(p)) or "direct"

    def trim(e):                         # its own path isn't an earlier one
        e["was"] = [p for p in dict.fromkeys(e["was"]) if p != e["path"]]
        if not e["was"]:
            del e["was"]

    n = 0
    stale, asked = [], []
    with ps.change() as book:
        for who, c in book.contacts.items():
            for side in ps.SIDES:
                keep = []
                for e in c[side]:
                    p = swap(e["path"])
                    if p == e["path"]:
                        keep.append(e)
                        continue
                    n += 1
                    was = e.get("was", []) + [e["path"]]
                    twin = next((x for x in c[side] if x["path"] == p), None)
                    if twin:                     # already listed with the new ID: join them
                        twin["was"] = twin.get("was", []) + was
                        trim(twin)
                        print(f"   {who}: path {e['no']} is now the same as path {twin['no']}, so the two were merged.")
                    else:
                        e["path"], e["was"] = p, was
                        trim(e)
                        keep.append(e)
                c[side] = keep
            for radio, v in c.get("set_now", {}).items():
                if isinstance(v, dict) and swap(v.get("path", "")) != v.get("path"):
                    stale.append((who, radio))
            if any(isinstance(v, dict) and swap(v.get("path", "")) != v.get("path")
                   for v in c.get("asked", {}).values()):
                asked.append(who)
    if not n:
        print(f"No path contains {old}.")
        return
    print(f"Changed {old} to {new} in {n} path{'s' if n > 1 else ''}. Their results still count.")
    for who, radio in stale:
        print(f"   {radio} still has the old path to {who}. {CMD}set stores the new one.")
    for who in asked:
        print(f"   A path containing {old} was suggested to {first(who)}. {CMD}{'post' if CMD == '/' else 'send'} suggests the new one.")


# ------------------------------------------------------------------ copying and sending

def cmd_copy(args, words):
    book = open_book()
    who = person(book, args)
    side, e = pick(book, who, words, "copy")
    print(f"Path {e['no']}, {side_words(side, who)}:")
    print()
    print(e["path"])
    print()
    print("Copied to the clipboard." if copy_text(e["path"]) else "The clipboard isn't available. Select the line above to copy it.")


def request_line(args, words):
    """The line that suggests a path to someone, which the list then marks as suggested.
    Returns (line, the path's entry, whether it's new)."""
    book = open_book()
    who = person(book, args)
    c = book.contacts[who]
    radio = args.radio or book.d.get("my_radio") or ""
    mine = c["set_now"].get(radio, {}).get("path") if radio else None
    if words:
        _s, e = pick(book, who, words, "send", "from")
        theirs = e["path"]
    elif mine:
        theirs = ps.mirror(mine)
    else:
        raise Problem("The list doesn't show which path your radio has set. To read it:  python paths.py read\n"
                      "Or give the number of the path to suggest:  python paths.py send N")
    if theirs == "direct":
        raise Problem("That path has no repeaters, so there is nothing to suggest.")
    full = f"Path suggestion for {getattr(args, 'name', '') or who}: {theirs}"
    with ps.change() as book:
        e, new = book.add_path(who, "from", theirs, "mirror", status="heard")
        book.contacts[who]["asked"][radio or "my radio"] = {"path": theirs, "when": ps.iso()}
    return full, e, new


def cmd_send(args, words):
    full, e, new = request_line(args, words)
    print(f"Paste this into {CHANNEL}:")
    print()
    print(full)
    print()
    if copy_text(full):
        print("Copied to the clipboard.")
    print(f"Path {e['no']}{', newly listed,' if new else ''} is now marked as suggested.")


# ------------------------------------------------------------------ the radio

async def with_radio(args, book, who, path=None):
    """Read (or with path, set) the path your radio has for a contact.
    Returns (radio's name, contact, path before, path now)."""
    try:
        import path_test as pt
    except ImportError as e:
        raise Problem(f"This requires path_test.py in the same folder. ({e})")
    pt.setup_logging(args.debug)
    try:
        mc = await pt.choose_and_connect(args)
    except Exception as e:
        raise Problem(f"Bluetooth error: {e}\nCheck that Bluetooth is on, and that no other app is connected to the radio.")
    if mc is None:
        raise Problem("Nothing was changed.")
    try:
        info = mc.self_info or {}
        print(f"Connected to {pt.radio_text(info)}.")
        key = book.contacts[who].get("key", "")

        async def read_one(k):
            try:
                r = await mc.commands.get_contact_by_key(bytes.fromhex(k))
            except Exception:
                return None
            p = getattr(r, "payload", None)
            if (r is None or r.type == pt.EventType.ERROR or not isinstance(p, dict)
                    or str(p.get("public_key", "")).lower() != k):
                return None
            return p

        async def read_all():
            contacts, _why = await pt.load_contacts(mc)
            for k, x in (contacts or {}).items():
                if k.lower() == key or (not key and x.get("adv_name", "").lower() == who.lower()):
                    return x
            return None

        contact = (await read_one(key) if len(key) == 64 else None) or await read_all()
        if contact is None:
            raise Problem(f"{who} isn't in this radio's contacts. Nothing was changed.")
        key = contact["public_key"].lower()

        def stored(x):
            n = x.get("out_path_len", -1)
            if n is None or n < 0:
                return "flood"
            hs = max(0, x.get("out_path_hash_mode", 0) or 0) + 1
            return ",".join(pt.split_hops((x.get("out_path") or "").lower(), hs)[:n]) or "direct"

        before = after = stored(contact)
        if path is not None and path != before:
            hops = ps.hops_of(path)
            hs = len(hops[0]) // 2 if hops else 1
            try:
                r = await mc.commands.change_contact_path(contact, "".join(hops), path_hash_mode=hs - 1)
                took = r is not None and r.type != pt.EventType.ERROR
            except Exception:
                took = False
            if not took:
                raise Problem(f"The radio didn't accept that path. It should still have {before}.")
            check = await read_one(key)          # what it really has now
            after = stored(check) if check else path
            if after != path:
                raise Problem(f"The radio accepted the path, but reports {after}. Try again.")
        return info.get("name") or "your radio", contact, before, after
    finally:
        try:
            await mc.disconnect()
        except Exception:
            pass
        if pt.LAST_CONNECTION["kind"] == "usb":
            print("Disconnected. The USB port is free.")
        elif sys.platform == "win32":
            print("Disconnected. Windows can take up to a minute to release the radio. When its screen shows \"Pin:\",")
            print("another app can connect.")


def note_radio(who, radio, contact, before, now_path):
    """File what the radio had and has. Returns the entries for them (None for flood)."""
    out = []
    with ps.change() as book:
        c = book.contacts[who]
        c["key"] = contact["public_key"].lower()
        book.d["my_radio"] = radio
        for p in (before, now_path):
            if p == "flood":
                out.append((None, False))
            else:
                out.append(book.add_path(who, "to", p, "radio"))
        if now_path == "flood":
            c["set_now"].pop(radio, None)
        else:
            c["set_now"][radio] = {"path": now_path, "when": ps.iso()}
    return out


def path_to_set(book, who, words):
    """The path from you to them that a number means. For one of theirs, that's its mirror.
    Returns (path, its entry if it's listed, a note about it)."""
    s, e = pick(book, who, words, "set")
    if s == "to":
        return e["path"], e, ""
    path = ps.mirror(e["path"])
    return path, book.by_path(who, "to", path), f"the mirror of path {e['no']}, which runs from {first(who)} to you"


def cmd_set(args, words):
    book = open_book()
    who = person(book, args)
    path, e, note = path_to_set(book, who, words)
    if e is None:
        with ps.change() as book:
            e, _new = book.add_path(who, "to", path, "mirror", status="heard")
    if note:
        print(f"Using path {e['no']}, {note}.")
    if e["status"] == "retired":
        print(f"Path {e['no']} is retired. Setting it anyway.")
    radio, contact, before, now_path = asyncio.run(with_radio(args, book, who, e["path"]))
    (old, new), _ = note_radio(who, radio, contact, before, now_path)
    print()
    if before == now_path:
        print(f"{radio}'s path to {who} is already path {e['no']}: {now_path}")
    else:
        was = "none" if old is None else f"path {old['no']}{', newly listed' if new else ''}: {before}"
        print(f"{radio}'s path to {who} is now path {e['no']}: {now_path}")
        print(f"   Previously {was}")
    print(f"To suggest the mirror to {first(who)}:  python paths.py send")


def cmd_read(args):
    book = ps.load()
    who, why = book.find_contact(args.who)
    if who is None:
        if "matches several" in why:
            raise Problem(why)
        with ps.change() as book:
            who = args.who
            book.add_contact(who)
    radio, contact, before, _now = asyncio.run(with_radio(args, book, who))
    (e, new), _ = note_radio(who, radio, contact, before, before)
    print()
    if e is None:
        print(f"{radio} has no path to {who}, so messages flood.")
    else:
        print(f"{radio}'s path to {who} is path {e['no']}{' (newly listed)' if new else ''}: {before}")


# ------------------------------------------------------------------ main

def get_args():
    ap = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    ap.add_argument("words", nargs="*")
    ap.add_argument("--who", default=WHO)
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--radio", default="")           # send: which of your radios it's about
    ap.add_argument("--device", default=None)        # these four are the same as mesh-path's
    ap.add_argument("--port", default=None)
    ap.add_argument("--bluetooth", action="store_true")
    ap.add_argument("--debug", action="store_true")
    ap.add_argument("-h", "--help", action="store_true")
    args, extra = ap.parse_known_args()
    if extra:
        raise Problem(f"Unknown option: {extra[0]}\n\n{COMMANDS}")
    return args


def main():
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(errors="replace")          # emoji in names mustn't stop anything
        except (AttributeError, ValueError):
            pass
    try:
        args = get_args()
        cmd = args.words[0].lower().lstrip("/") if args.words else "list"
        words = args.words[1:]
        if args.help or cmd in ("help", "?"):
            print(COMMANDS)
        elif not args.who and cmd != "rename" and not (cmd == "list" and words):
            raise Problem("Name a contact, such as:  python paths.py --who bob")
        elif cmd == "list":
            if words:
                args.who = " ".join(words)
            book = open_book()
            show_list(book, person(book, args), args.all)
            print("Commands:  python paths.py help")
        elif cmd == "show":
            book = open_book()
            who = person(book, args)
            show_one(book, who, *pick(book, who, words, "show"))
        elif cmd in ("add", "add-from"):
            cmd_add(args, words, "to" if cmd == "add" else "from")
        elif cmd == "note":
            cmd_note(args, words)
        elif cmd in ("good", "candidate", "retire"):
            cmd_status(args, words, "retired" if cmd == "retire" else cmd)
        elif cmd == "remove":
            cmd_remove(args, words)
        elif cmd == "copy":
            cmd_copy(args, words)
        elif cmd == "send":
            cmd_send(args, words)
        elif cmd == "set":
            cmd_set(args, words)
        elif cmd == "read":
            cmd_read(args)
        elif cmd == "rename":
            cmd_rename(words)
        elif re.fullmatch(r"#?\d+", cmd):
            book = open_book()
            who = person(book, args)
            show_one(book, who, *pick(book, who, [cmd], "show"))
        else:
            raise Problem(f"Unknown command: {cmd}\n\n{COMMANDS}")
    except (Problem, ps.StoreError) as e:
        print(e)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nStopped.")
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
