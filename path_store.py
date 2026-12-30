#!/usr/bin/env python3
"""
path_store.py - Reads and writes mesh-path's path files.

Designed by Jim Glover (KX0U) and written by Claude, Anthropic's AI. December 2026.
This file isn't run by itself. Keep it in the same folder as mesh-path.py.

THE TWO FILES (both in this folder)

paths.json - the list of paths, one per line, which can be edited by hand. For each contact:
    key         their full key
    set_now     which path each of your radios has stored for them now
    asked       the path they were last asked to set, for each of your radios
    to          paths from you to them, your side first
    from        paths from them to you, their side first
and for each path:
    no          its number, which never changes (leave it out of a line you add by hand,
                and it gets the next one)
    path        the repeaters, in order: "a1b2,6d7e,8f90,0718" ("direct" for none)
    status      good (approved: used when the set path fails), candidate (worked at least once),
                heard (seen in packets, a mirror, or suggested: unproven), or retired
    found_by, added, note
    was         earlier spellings of the path, from before a repeater was replaced
"repeaters" at the end holds the repeaters' names. Anything else you add is kept.

If a hand edit has a mistake in it, the program says which line, and leaves the file alone.
The version before the latest change is kept as paths.json.bak.

path_results.jsonl - the evidence. Lines are only ever added to the end. One line per try:
    time, script, who, key, radio (yours), msg (which message), n (try number),
    out (your path), back (their path to you, "" if not known),
    ok (acknowledged), secs (how long that took),
    last (not acknowledged: the last repeater heard passing it on, "them" if they got it
    and only the acknowledgement was lost, "" if nothing was heard or it isn't known)
one line, kind "heard", each time one of their packets is overheard taking a path to you
(it proves only their direction, so it isn't counted as a try),
and one line, kind "status", each time a path is made good, candidate or retired.
"""

VERSION = "2.4"

import datetime
import json
import os
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PATHS_FILE = os.path.join(HERE, "paths.json")
RESULTS_FILE = os.path.join(HERE, "path_results.jsonl")

STATUSES = ("good", "candidate", "heard", "retired")
HEARD_PROVEN = 3          # a heard path becomes a candidate after this many sightings...
HEARD_DAYS = 7            # ...and one sighted only once is dropped after this many days
SIDES = ("to", "from")
MAX_PATH_BYTES = 64


def setting(name, default=""):
    """Something mesh-path's /setup saved."""
    try:
        with open(os.path.join(HERE, "mesh_settings.json"), encoding="utf-8-sig") as f:
            v = json.load(f).get(name)
    except (OSError, ValueError, AttributeError):
        return default
    return v if isinstance(v, type(default)) and v else default


def learned(e):
    """Whether a path was learned from packets, not put there by you or suggested by /find."""
    return e.get("found_by") not in ("you", "/find", "suggested")


class StoreError(Exception):
    """Something is wrong with a file; the message says what, in plain words."""


# ------------------------------------------------------------------ paths and times

def clean_path(text):
    """A path in its standard form: 'a1b2, 6d7e' -> 'a1b2,6d7e'; no repeaters -> 'direct'.
    Raises ValueError, in plain words, if it isn't a path."""
    t = str(text).strip().lower().replace("->", ",").replace(" ", "")
    if t in ("direct", ""):
        return "direct"
    hops = [h for h in t.split(",") if h]
    for h in hops:
        if any(c not in "0123456789abcdef" for c in h):
            raise ValueError(f"'{h}' isn't a repeater ID such as a1b2")
        if len(h) not in (2, 4, 6):
            hint = " (separate the repeaters with commas)" if len(h) > 6 else ""
            raise ValueError(f"'{h}' should be 2, 4 or 6 digits long{hint}")
    if not hops:
        return "direct"
    if len({len(h) for h in hops}) > 1:
        raise ValueError("all the repeater IDs in a path must be the same length")
    if sum(len(h) for h in hops) > 2 * MAX_PATH_BYTES:
        raise ValueError("it has more repeaters than a path can hold")
    return ",".join(hops)


def hops_of(path):
    return [] if path == "direct" else path.split(",")


def mirror(path):
    return ",".join(reversed(hops_of(path))) or "direct"


def iso(t=None):
    d = datetime.datetime.fromtimestamp(time.time() if t is None else t)
    return d.astimezone().isoformat(timespec="seconds")


def from_iso(text):
    try:
        return datetime.datetime.fromisoformat(text).timestamp()
    except (TypeError, ValueError):
        return 0.0


def today():
    return time.strftime("%Y-%m-%d")


# ------------------------------------------------------------------ the list: paths.json

def _explain_json(e, text):
    """Python's JSON error, in plain words, with the line the mistake is on."""
    lines = text.split("\n")
    n = e.lineno
    msg = e.msg.lower()
    before = lines[n - 1][:e.colno - 1].strip() if n <= len(lines) else ""
    if not before:                        # noticed at the start of a line: look above it
        k = n - 1
        while k > 1 and not lines[k - 1].strip():
            k -= 1
        prev = lines[k - 1].strip() if k >= 1 else ""
    else:
        k, prev = n, before
    if "“" in text or "”" in text:
        k = next(i for i, ln in enumerate(lines, 1) if "“" in ln or "”" in ln)
        return k, "it has curly quotes, and only plain ones (\") work"
    if "delimiter" in msg and "','" in msg:
        return k, "a comma, closing quote or bracket appears to be missing at the end"
    at = lines[n - 1][e.colno - 1:e.colno] if n <= len(lines) else ""
    if "trailing comma" in msg or (prev.endswith(",") and at and at in "]}"):
        return k, "there is an extra comma after the last item in a list"
    if "delimiter" in msg:
        return n, "a colon appears to be missing"
    if "unterminated string" in msg or "control character" in msg:
        return n, "a closing quote (\") appears to be missing"
    if "property name" in msg:
        return n, "a name isn't in quotes (\")"
    if "extra data" in msg:
        return n, "there is extra text after the end of the list"
    return n, "invalid JSON (" + e.msg + ")"


def _line_of(text, needle, nth=1):
    """The line of paths.json something is on: a path's own line if there is one."""
    lines = [(i, ln) for i, ln in enumerate(text.split("\n"), 1) if needle in ln]
    own = [i for i, ln in lines if ln.strip().startswith("{")]
    hits = own if len(own) >= nth else [i for i, _ln in lines]
    return hits[nth - 1] if len(hits) >= nth else None


class Book:
    """The contents of paths.json."""

    def __init__(self, data):
        self.d = data
        self.numbered = 0          # how many lines added by hand were given a number

    # ----- contacts
    @property
    def contacts(self):
        return self.d["contacts"]

    @property
    def names(self):
        return self.d.setdefault("repeaters", {})

    def learn_names(self, names):
        """Add repeater names not known yet (a name you've edited stays)."""
        for k, v in (names or {}).items():
            if k and v:
                self.names.setdefault(k.lower()[:4], v)

    def name_of(self, hop):
        return self.names.get(hop[:4], "")

    def add_contact(self, name, key=""):
        c = self.contacts.setdefault(name, {})
        for k, v in (("key", key), ("set_now", {}), ("asked", {}), ("to", []), ("from", [])):
            if not c.get(k):
                c[k] = v
        return c

    def find_contact(self, query):
        """(name, problem): exact, then the start of a name, then part of one, or the key."""
        q = query.strip().lower()
        names = list(self.contacts)
        for test in (lambda n: n.lower() == q, lambda n: n.lower().startswith(q),
                     lambda n: q in n.lower(),
                     lambda n: len(q) >= 4 and self.contacts[n].get("key", "").startswith(q)):
            hit = [n for n in names if test(n)]
            if len(hit) == 1:
                return hit[0], ""
            if len(hit) > 1:
                return None, f"'{query}' matches several: {', '.join(hit)}. Give more of the name."
        return None, f"There are no paths for a contact matching '{query}'."

    # ----- paths
    def all_paths(self, who):
        """[(side, entry)] for a contact, both directions."""
        c = self.contacts[who]
        return [(s, e) for s in SIDES for e in c[s]]

    def by_number(self, who, no):
        return next(((s, e) for s, e in self.all_paths(who) if e.get("no") == no), (None, None))

    def by_path(self, who, side, path):
        return next((e for e in self.contacts[who][side] if e["path"] == path), None)

    def add_path(self, who, side, path, found_by, note="", status="candidate"):
        """Add a path unless it's already listed. Returns (entry, whether it's new).
        A path learned from them to you also adds its mirror, as one to try from you to them."""
        self.add_contact(who)
        path = clean_path(path)
        e = self.by_path(who, side, path)
        if e:
            return e, False
        e = {"no": self._next(who), "path": path, "status": status, "found_by": found_by,
             "added": today(), "note": note}
        self.contacts[who][side].append(e)
        if side == "from" and learned(e):
            self.add_path(who, "to", mirror(path), "mirror", status="heard")
        return e, True

    def add_mirrors(self):
        """Give every path learned from someone its mirror, if it's missing."""
        for who, c in self.contacts.items():
            for e in list(c["from"]):
                if e["status"] != "retired" and learned(e):
                    self.add_path(who, "to", mirror(e["path"]), "mirror", status="heard")

    def _next(self, who):
        c = self.contacts[who]             # a dropped path's number isn't used again
        c["last_no"] = max([e.get("no") or 0 for _s, e in self.all_paths(who)] + [c.get("last_no") or 0]) + 1
        return c["last_no"]

    def remove(self, who, side, path):
        """Erase a path. Its number isn't used again, and its results stay in the evidence."""
        c = self.contacts[who]
        c["last_no"] = max([e.get("no") or 0 for _s, e in self.all_paths(who)] + [c.get("last_no") or 0])
        c[side] = [e for e in c[side] if e["path"] != path]
        if side == "from":
            c["asked"] = {r: v for r, v in c["asked"].items()
                          if not (isinstance(v, dict) and v.get("path") == path)}

    def proven(self, who, side, path):
        """A path worked: if it was only heard before, it's a candidate now."""
        e = self.by_path(who, side, path)
        if e and e["status"] == "heard":
            e["status"] = "candidate"

    def drop_stale_heard(self, results):
        """Take out paths heard only once, long ago, that nothing else was done with.
        Returns how many."""
        n = 0
        old = time.time() - HEARD_DAYS * 86400
        for who, c in self.contacts.items():
            in_use = {v.get("path") for k in ("set_now", "asked") for v in c.get(k, {}).values()
                      if isinstance(v, dict)}
            c["last_no"] = max([e.get("no") or 0 for _s, e in self.all_paths(who)] + [c.get("last_no") or 0])
            for side in reversed(SIDES):       # theirs first: an unused mirror goes with its path
                keep = []
                for e in c[side]:
                    twin = side == "to" and self.by_path(who, "from", mirror(e["path"]))
                    times = sightings(results, who, c.get("key", ""), side, e)
                    if (e["status"] == "heard" and not e.get("note") and e["path"] not in in_use
                            and e.get("found_by") == ("heard" if side == "from" else "mirror")
                            and not twin and len(times) < 2
                            and max(times, default=from_iso(e.get("added"))) < old
                            and not results_for(results, who, c.get("key", ""), side, e)):
                        n += 1
                    else:
                        keep.append(e)
                c[side] = keep
        return n

    # ----- checking and tidying what was read
    def check(self, text):
        def bad(needle, why, nth=1):
            n = _line_of(text, needle, nth)
            where = f", line {n}" if n else ""
            raise StoreError(f"{os.path.basename(PATHS_FILE)}{where}: {why}.\n"
                             "   Nothing was changed. Correct that line, then try again.")

        if not isinstance(self.d, dict) or not isinstance(self.d.get("contacts"), dict):
            raise StoreError(f"{os.path.basename(PATHS_FILE)} has no \"contacts\" section, so it isn't "
                             "a path list. The previous copy is paths.json.bak.")
        for name, c in self.contacts.items():
            if not isinstance(c, dict):
                bad(json.dumps(name, ensure_ascii=False), f"{name} should have a {{ }} section")
            for k, empty in (("key", ""), ("set_now", {}), ("asked", {}), ("to", []), ("from", [])):
                if not isinstance(c.setdefault(k, empty), type(empty)):
                    bad(f'"{k}"', f"\"{k}\" for {name} isn't in the form it should be")
            numbers = {}
            for side in SIDES:
                paths = set()
                for e in c[side]:
                    if not isinstance(e, dict) or "path" not in e:
                        bad(json.dumps(e, ensure_ascii=False)[:20], "a line there has no \"path\"")
                    typed = str(e["path"])
                    try:
                        e["path"] = clean_path(typed)
                    except ValueError as x:
                        bad(f'"{typed}"', str(x))
                    if e["path"] in paths:
                        bad(f'"{typed}"', f"{e['path']} is listed twice for {name}", 2)
                    paths.add(e["path"])
                    st = str(e.get("status") or "candidate").strip().lower()
                    if st not in STATUSES:
                        bad(f'"{e.get("status")}"', f"the status \"{e.get('status')}\" should be "
                                                    "good, candidate, heard or retired")
                    e["status"] = st
                    no = e.get("no")
                    if no is not None:
                        if not isinstance(no, int) or isinstance(no, bool) or no < 1:
                            bad(f'"{typed}"', "its \"no\" should be a plain number, or left out")
                        if no in numbers:
                            bad(f'"{typed}"', f"number {no} is already used by {numbers[no]}; leave "
                                              "\"no\" out and it will get its own")
                        numbers[no] = e["path"]
        for name, c in self.contacts.items():
            for side in SIDES:
                for i, e in enumerate(c[side]):
                    if e.get("no") is None:
                        c[side][i] = {"no": self._next(name), **{k: v for k, v in e.items() if k != "no"}}
                        c[side][i].setdefault("found_by", "you")
                        c[side][i].setdefault("added", today())
                        c[side][i].setdefault("note", "")
                        self.numbered += 1

    # ----- writing it: one path per line
    def text(self):
        def j(x):
            return json.dumps(x, ensure_ascii=False)

        def section(d, ind, one_line):
            rows = []
            for k, v in d.items():
                if k in one_line and isinstance(v, list) and v:
                    rows.append(f"{ind}{j(k)}: [\n" + ",\n".join(f"{ind}  {j(e)}" for e in v)
                                + f"\n{ind}]")
                else:
                    rows.append(f"{ind}{j(k)}: {j(v)}")
            return ",\n".join(rows)

        top = []
        for k, v in self.d.items():
            if k == "contacts":
                people = [f"    {j(n)}: {{\n{section(c, '      ', SIDES)}\n    }}" for n, c in v.items()]
                top.append('  "contacts": {\n' + ",\n".join(people) + "\n  }" if people
                           else '  "contacts": {}')
            elif k == "repeaters" and v:
                top.append('  "repeaters": {\n' + ",\n".join(f"    {j(a)}: {j(b)}" for a, b in sorted(v.items()))
                           + "\n  }")
            else:
                top.append(f"  {j(k)}: {j(v)}")
        return "{\n" + ",\n".join(top) + "\n}\n"


def load():
    """Read paths.json (an empty list if there isn't one yet). Raises StoreError."""
    try:
        with open(PATHS_FILE, encoding="utf-8-sig") as f:
            text = f.read()
    except FileNotFoundError:
        return Book({"my_radio": "", "contacts": {}, "repeaters": {}})
    except (OSError, UnicodeDecodeError) as e:
        raise StoreError(f"Couldn't read {PATHS_FILE}: {e}") from None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        n, why = _explain_json(e, text)
        raise StoreError(f"{os.path.basename(PATHS_FILE)}, line {n}: {why}.\n"
                         "   Nothing was changed. Correct that line, then try again. The previous copy is paths.json.bak.") from None
    b = Book(data)
    b.check(text)
    return b


def _replace(src, dst):
    for i in range(20):                  # Windows refuses while something else is reading it
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == 19:
                raise
            time.sleep(0.1)


def _save(book):
    text = book.text()
    json.loads(text)                     # never write something that couldn't be read back
    try:
        old = None
        if os.path.exists(PATHS_FILE):
            with open(PATHS_FILE, encoding="utf-8-sig") as f:
                old = f.read()
        if old == text:
            return
        if old is not None:
            with open(PATHS_FILE + ".bak", "w", encoding="utf-8") as f:
                f.write(old)
        with open(PATHS_FILE + ".tmp", "w", encoding="utf-8") as f:
            f.write(text)
        _replace(PATHS_FILE + ".tmp", PATHS_FILE)
    except OSError as e:
        raise StoreError(f"Couldn't save {PATHS_FILE}: {e}") from None


class change:
    """Change the list:   with change() as book: ...
    It reads the file fresh, and saves it at the end unless something went wrong, so two
    scripts (or a script and your editor) don't undo each other's changes."""

    def __enter__(self):
        self.lock = PATHS_FILE + ".lock"
        end = time.time() + 10
        while True:
            try:
                os.close(os.open(self.lock, os.O_CREAT | os.O_EXCL))
                break
            except (FileExistsError, PermissionError):
                if time.time() > end:    # left behind by a script that was cut off
                    break
                time.sleep(0.1)
        try:
            self.book = load()
        except BaseException:
            self._unlock()
            raise
        return self.book

    def __exit__(self, kind, _e, _tb):
        try:
            if kind is None:
                _save(self.book)
        finally:
            self._unlock()

    def _unlock(self):
        try:
            os.remove(self.lock)
        except OSError:
            pass


# ------------------------------------------------------------------ the evidence

def add_results(records):
    """Add lines to the end of path_results.jsonl."""
    if not records:
        return
    try:
        cut = False
        if os.path.exists(RESULTS_FILE) and os.path.getsize(RESULTS_FILE):
            with open(RESULTS_FILE, "rb") as f:
                f.seek(-1, os.SEEK_END)
                cut = f.read(1) != b"\n"         # the last line was cut short
        with open(RESULTS_FILE, "a", encoding="utf-8") as f:
            f.write(("\n" if cut else "") + "".join(
                json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in records))
    except OSError as e:
        raise StoreError(f"Couldn't add to {RESULTS_FILE}: {e}") from None


def read_results():
    """Every line of the evidence that can be read, each with "t" (seconds) added."""
    out = []
    try:
        with open(RESULTS_FILE, encoding="utf-8-sig") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict):
                    r["t"] = from_iso(r.get("time"))
                    out.append(r)
    except FileNotFoundError:
        pass
    except OSError as e:
        raise StoreError(f"Couldn't read {RESULTS_FILE}: {e}") from None
    return out


def results_for(results, who, key, side, entry):
    """The tries made with one path. An acknowledged try used both directions, so it's
    evidence for your path and for theirs."""
    field = "out" if side == "to" else "back"
    paths = {entry["path"], *entry.get("was", [])}

    def theirs(r):
        return r["key"] == key if key and r.get("key") else r.get("who") == who

    return [r for r in results if r.get("kind") == "try" and r.get(field) in paths and theirs(r)]


def sightings(results, who, key, side, entry):
    """The times a path from them was overheard in use (none for your own paths)."""
    if side != "from":
        return []
    paths = {entry["path"], *entry.get("was", [])}
    return [r["t"] for r in results if r.get("kind") == "heard" and r.get("path") in paths
            and (r["key"] == key if key and r.get("key") else r.get("who") == who)]


def tally(tries, since=0.0):
    """(acknowledged, tried, last time one was acknowledged, last time it was tried)."""
    use = [r for r in tries if r["t"] >= since]
    good = [r for r in use if r.get("ok")]
    return (len(good), len(use), max((r["t"] for r in good), default=0.0),
            max((r["t"] for r in use), default=0.0))


def recent_score(tries, half_life_days=1.0, now=None):
    """How well a path is doing lately, for ranking: each try counts half as much for every
    half_life_days since it was made, and a path with few tries is held near the middle."""
    now = time.time() if now is None else now
    ok = n = 0.0
    for r in tries:
        w = 0.5 ** (max(0.0, now - r["t"]) / (half_life_days * 86400))
        n += w
        ok += w if r.get("ok") else 0.0
    return (ok + 0.5) / (n + 5)


# ------------------------------------------------------------------ tries as evidence

BACK_HOURS = 12           # how long their path, once seen, is taken to be the one they still use


def test_path(test):
    """The path a message was sent along, if its tries don't say."""
    hs = 2 * test.get("hs", 1)
    return ",".join(h[:hs].lower() for h in (test.get("path") or "").split(",") if h) or "direct"


def try_records(test, seen, back, script="mesh"):
    """One line of evidence for each try of a message. A try can have a path of its own ("out")."""
    seen = seen or {}
    by_n = {x.get("n"): x for x in seen.get("tries", [])}
    acked = {tr["n"] for tr in test["tries"] if tr.get("acked")} | set(seen.get("acked") or [])
    lines = []
    for tr in test["tries"]:
        out = tr.get("out") or test_path(test)
        hops = hops_of(out)
        r = {"kind": "try", "time": iso(tr["sent"]), "script": script,
             "who": test.get("tname") or test["target"][:8], "key": test["target"],
             "radio": test.get("radio", ""), "msg": test["id"], "n": tr["n"], "out": out,
             "back": back, "ok": tr["n"] in acked}
        if r["ok"]:
            if tr["n"] == test.get("took") and test.get("secs") is not None:
                r["secs"] = round(max(0.0, test["tries"][0]["sent"] + test["secs"] - tr["sent"]), 1)
        else:
            x = by_n.get(tr["n"], {})
            left = [k for k, _by in x.get("out", [])]
            far = len(hops) - min(left) if left else 0
            r["last"] = "them" if x.get("ack_seen") else (hops[far - 1] if far > 0 else "")
        lines.append(r)
    return lines
