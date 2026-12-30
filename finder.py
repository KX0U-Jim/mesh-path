#!/usr/bin/env python3
"""
finder.py - Plans paths for mesh-path's /find, and looks up nodes for /node.

Designed by Jim Glover (KX0U) and written by Claude, Anthropic's AI. December 2026.
This file isn't run by itself. Keep it in the same folder as mesh-path.py.

It never uses the radio. It combines the mesh analyzer's record of recent flooded packets
with what the radio itself has received. A flooded packet lists the repeaters that relayed it,
in order, so every neighboring pair in the list shows that the second one heard the first.
That tells the two directions of a link apart, which matters because some links work in only one.

Packets sent along a set path are ignored: they carry the hops remaining, which show only the
intended route.
"""

VERSION = "2.3"

import heapq
import math
import time
from collections import Counter

import find_path as fp

ADVERT_PAGES = 2          # Pages of 500 recent adverts to read for links...
MESSAGE_PAGES = 3         # ...and of 500 recent channel messages.
NEAR_PACKETS = 100        # Packets to read closely around each repeater next to them, and yours.
KEEP_MINUTES = 60         # Use what was read again for this long.
LINK_DAYS = 7             # Ignore links not seen for this long.
MAX_REPEATERS = 5         # Longest path to suggest.
PATHS_SHOWN = 3           # Most paths to suggest from you to them...
PATHS_BACK = 2            # ...and from them to you.
HEARERS = 4               # How many of the repeaters that hear them to look at closely.


class NoLuck(Exception):
    """Why it can't be done, in plain words."""


def ago(t):
    s = max(0, time.time() - t)
    if s < 5400:
        return f"{max(1, round(s / 60))} min ago"
    return f"{s / 3600:.0f} h ago" if s < 172800 else f"{s / 86400:.0f} days ago"


def times(n):
    return {1: "once", 2: "twice"}.get(n, f"{n} times")


def id4(h):
    """A repeater's ID as 4 digits, or None if only 2 were recorded."""
    h = str(h or "").lower()
    return h[:4] if len(h) >= 4 else None


class Finder:
    def __init__(self):
        self.kept = {}            # what -> (when it was read, what was read)
        self.progress = lambda text: None

    def once(self, what, read):
        """Something read from the analyzer, or the copy from a little while ago."""
        at, got = self.kept.get(what, (0, None))
        if got is None or time.time() - at > KEEP_MINUTES * 60:
            got = read()
            self.kept[what] = (time.time(), got)
        return got

    # ----- nodes
    def nodes(self):
        def read():
            out = []
            for n in fp._records(fp.analyzer_api("/api/nodes", {"limit": 5000}), "nodes"):
                pk = str(n.get("public_key") or n.get("pubkey") or "").lower()
                if len(pk) < 8:
                    continue
                seen = [t for t in (fp._packet_time({"first_seen": n.get(f)}) for f in ("last_heard", "last_seen")) if t]
                here = (n.get("lat"), n.get("lon"))
                out.append({"key": pk, "id": pk[:4], "name": str(n.get("name") or "").strip(),
                            "role": str(n.get("role") or "").lower(), "heard": max(seen, default=0),
                            "first": fp._packet_time({"first_seen": n.get("first_seen")}) or 0,
                            "at": here if all(isinstance(x, (int, float)) for x in here) and any(here) else None})
            if not out:
                raise RuntimeError("the analyzer's list of nodes was empty")
            return out
        return self.once("nodes", read)

    def search(self, query):
        """The nodes whose name has the query in it, or whose key starts with it, latest
        heard first."""
        q = fp._norm_name(query)
        h = q.replace(" ", "")
        hexed = len(h) >= 2 and all(c in "0123456789abcdef" for c in h)
        hits = [n for n in self.nodes() if (hexed and n["key"].startswith(h)) or q in fp._norm_name(n["name"])]
        return sorted(hits, key=lambda n: -n["heard"])

    def repeater(self, typed):
        """The 4-digit ID of the repeater meant by an ID or part of a name."""
        t = typed.strip().lower()
        if len(t) in (4, 6, 8, 64) and all(c in "0123456789abcdef" for c in t):
            return t[:4]
        if len(t) < 3:
            raise NoLuck(f"'{typed}' is too short. Give the repeater's 4-digit ID, or part of its name.")
        hits = [n for n in self.search(t) if n["role"] in ("repeater", "room")]
        live = [n for n in hits if time.time() - n["heard"] < fp.STALE_HOURS * 3600] or hits
        if len(live) == 1:
            return live[0]["id"]
        if not live:
            raise NoLuck(f"The analyzer has no repeater matching '{typed}'.")
        raise NoLuck(f"'{typed}' matches several: " + ", ".join(f"{n['id']} ({n['name']})" for n in live[:8])
                     + ". Use the ID.")

    # ----- links: who has been seen passing on whom
    @staticmethod
    def pairs(hops):
        ids = [id4(h) for h in hops or []]
        return {(a, b) for a, b in zip(ids, ids[1:]) if a and b and a != b}

    def add(self, links, pairs, t, n=1):
        for pr in pairs:
            r = links.setdefault(pr, [0, 0])
            r[0] += n
            r[1] = max(r[1], t)

    def recent(self):
        """(links, channel messages) from the analyzer's latest flood packets."""
        def read():
            links, messages = {}, []
            for kind, pages in ((4, ADVERT_PAGES), (5, MESSAGE_PAGES)):
                for page in range(pages):
                    self.progress("reading recent packets")
                    got = fp._records(fp.analyzer_api("/api/packets", {"type": kind, "order": "desc", "limit": 500,
                                                                       "offset": page * 500}), "packets")
                    for p in got:
                        if not fp._is_flood(p):
                            continue
                        t = fp._packet_time(p) or 0
                        self.add(links, self.pairs(fp._path_hops(p.get("path_json"))), t)
                        if kind == 5:
                            messages.append((fp._norm_name(fp._sender(p)), str(p.get("hash") or ""), t))
                    if len(got) < 500:
                        break
            return links, messages
        return self.once("recent", read)

    def key_for(self, i):
        """The key of the repeater with this ID, if only one that's on the air has it."""
        hits = [n for n in self.nodes() if n["id"] == i and n["role"] in ("repeater", "room")]
        live = [n for n in hits if time.time() - n["heard"] < fp.STALE_HOURS * 3600] or hits
        return live[0]["key"] if len(live) == 1 else None

    def near(self, i):
        """Links into and out of one repeater, from every copy of packets it passed on."""
        def read():
            links = {}
            key = self.key_for(i)
            if key:
                self.progress(f"reading packets relayed by {i}")
                d = fp.analyzer_api("/api/packets", {"node": key, "order": "desc", "limit": NEAR_PACKETS,
                                                     "expand": "observations"})
                for p in fp._records(d, "packets"):
                    if fp._is_flood(p):
                        seen = set()
                        for o in p.get("observations") or [p]:
                            seen |= self.pairs(fp._path_hops(o.get("path_json", o.get("path"))))
                        self.add(links, {pr for pr in seen if i in pr}, fp._packet_time(p) or 0)
            return links
        return self.once("near " + i, read)

    def graph(self):
        """The analyzer's own map: pairs that are neighbours, without which way."""
        def read():
            self.progress("reading the analyzer's link map")
            out = {}
            for e in fp.fetch_analyzer_graph()["edges"]:
                a, b = id4(e.get("source")), id4(e.get("target"))
                if a and b and a != b and not e.get("ambiguous"):
                    k = frozenset((a, b))
                    out[k] = max(out.get(k, 0), float(e.get("score") or 0))
            return out
        return self.once("graph", read)

    # ----- who hears them
    def hearers(self, key, name, local):
        """{repeater: [times, last]}: the first to pass on what they send."""
        out = Counter(), {}

        def note(ids, t, n=1):
            for i in ids:
                if i:
                    out[0][i] += n
                    out[1][i] = max(out[1].get(i, 0), t)

        def firsts(p):
            got = set()
            for o in p.get("observations") or [p]:
                hops = fp._path_hops(o.get("path_json", o.get("path")))
                if hops:
                    got.add(id4(hops[0]))
            return got

        def read():
            found = []
            if key:
                self.progress("finding which repeaters hear them")
                since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - LINK_DAYS * 86400))
                d = fp.analyzer_api("/api/packets", {"type": 4, "node": key, "since": since, "order": "desc",
                                                     "limit": 40, "expand": "observations"})
                for p in fp._records(d, "packets"):
                    if fp._is_flood(p) and str(fp._decoded(p).get("pubKey") or "").lower() == key:
                        found.append((firsts(p), fp._packet_time(p) or 0))
            for _who, h, t in [m for m in self.recent()[1] if m[0] == fp._norm_name(name) and m[1]][:8]:
                self.progress("finding which repeaters hear them")
                d = fp.analyzer_api(f"/api/packets/{h}", {"expand": "observations"})
                found.append((firsts(d.get("packet") if isinstance(d.get("packet"), dict) else d), t))
            return found
        for ids, t in self.once("hearers " + (key or name), read):
            note(ids, t)
        for i, (n, t) in local["hearers"].items():
            note([i], t, n)
        return {i: [n, out[1][i]] for i, n in out[0].items()}

    def companions(self, i):
        """({name in lower case: [name, kind, packets, last]}, the oldest time read): who the
        repeater with this ID was first to pass on, other than repeaters."""
        def read():
            packets = []
            key = self.key_for(i)
            since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - LINK_DAYS * 86400))
            for kind, pages in ((4, ADVERT_PAGES), (5, MESSAGE_PAGES)):
                if key:                        # what it passed on, with every copy
                    packets += fp._records(fp.analyzer_api("/api/packets", {
                        "type": kind, "node": key, "since": since, "order": "desc", "limit": 200,
                        "expand": "observations"}), "packets")
                for page in range(pages):      # and the latest from anyone
                    got = fp._records(fp.analyzer_api("/api/packets", {"type": kind, "order": "desc", "limit": 500,
                                                                       "offset": page * 500}), "packets")
                    packets += got
                    if len(got) < 500:
                        break
            by_key = {n["key"]: n for n in self.nodes()}
            by_name = {}
            for n in sorted(self.nodes(), key=lambda n: n["heard"]):
                by_name[fp._norm_name(n["name"])] = n
            rows, seen, oldest = {}, set(), time.time()
            for p in packets:
                t = fp._packet_time(p) or 0
                oldest = min(oldest, t or oldest)
                h = str(p.get("hash") or "")
                if not fp._is_flood(p) or (h and h in seen):
                    continue
                firsts = {id4((fp._path_hops(o.get("path_json", o.get("path"))) or [None])[0])
                          for o in p.get("observations") or [p]}
                if i not in firsts:
                    continue
                seen.add(h)
                d = fp._decoded(p)
                n = by_key.get(str(d.get("pubKey") or "").lower())
                name = n["name"] if n else str(d.get("name") or "").strip() or fp._sender(p) or ""
                n = n or by_name.get(fp._norm_name(name))
                role = n["role"] if n else ""
                if not name or role == "repeater":
                    continue
                r = rows.setdefault(name.casefold(), [name, 3 if role in fp.RELAY_ROLES else 4 if role == "sensor" else 1, 0, 0])
                r[2] += 1
                r[3] = max(r[3], t)
            return rows, oldest
        rows, oldest = self.once("companions " + i, read)
        return {k: list(r) for k, r in rows.items()}, oldest

    # ----- working out paths
    def look(self, name, key, home, local, through=(), skip=(), repeater=False):
        """Paths worth trying. local: what your own radio and list know: "links" {(a, b):
        [times, last]}, "hearers" {id: [times, last]}, "names". through: IDs or names; the last is the one next to them.
        repeater: they're a repeater themselves, so the links into them show how to get there.
        Returns {"to": [...], "from": [...], "notes": [...], "through": [ids]}; each path is
        {"path", "chance", "why", "group"} (group 1: goes on to a repeater known to hear them)."""
        notes, trouble = [], ""
        links, graph, by_id = {}, {}, {}
        for pr, (n, t) in local["links"].items():
            self.add(links, {pr}, t, n)

        def attempt(work):
            nonlocal trouble
            try:
                return work()
            except RuntimeError as e:
                trouble = trouble or str(e)
                return None

        for n in attempt(self.nodes) or []:
            by_id.setdefault(n["id"], []).append(n)
        through = [self.repeater(x) if by_id or len(x.strip()) == 4 else self.fail(trouble) for x in through]
        for pr, (n, t) in (attempt(self.recent) or ({}, []))[0].items():
            self.add(links, {pr}, t, n)
        them = key[:4] if repeater else ""
        hear = {} if repeater else \
            (None if trouble else attempt(lambda: self.hearers(key, name, local))) or dict(local["hearers"])

        def gone(i, last=0):
            """Off the air, as far as the analyzer knows."""
            old = time.time() - fp.STALE_HOURS * 3600
            if i == home or not by_id:
                return False
            return max([n["heard"] for n in by_id.get(i, [])] + [last]) < old

        def relay(i):
            return i not in by_id or any(n["role"] in ("repeater", "room", "") for n in by_id[i])

        def label(i):
            nm = next((n["name"] for n in by_id.get(i, []) if n["role"] in ("repeater", "room") and n["name"]), "")
            return f"{i} ({nm or local['names'].get(i)})" if nm or local["names"].get(i) else i

        lost = [i for i in hear if gone(i, hear[i][1])]
        for i in lost:
            del hear[i]
        for i in through:
            if gone(i):
                notes.append(f"The analyzer hasn't heard {label(i)} for 24 hours or more, so it may be off the air.")
        if lost:
            notes.append(f"Left out, as apparently off the air: {', '.join(label(i) for i in lost[:3])}, which heard them earlier.")
        best = sorted(hear, key=lambda i: (-hear[i][0], -hear[i][1]))[:HEARERS]
        if not trouble:
            for i in dict.fromkeys([home, *([them] if them else []), *through, *best[:2]]):
                for pr, (n, t) in (attempt(lambda i=i: self.near(i)) or {}).items():
                    links[pr] = [max(n, links.get(pr, [0, 0])[0]), max(t, links.get(pr, [0, 0])[1])]
            graph = attempt(self.graph) or {}
        if trouble:
            notes.append(f"Based only on what your radio has received: {trouble}."
                         if not by_id else f"Some of the analyzer's records are missing: {trouble}.")
        old = time.time() - LINK_DAYS * 86400
        links = {pr: r for pr, r in links.items() if r[1] > old}

        def chance(a, b):
            """A guess at how often a packet gets from a to b."""
            n = links.get((a, b), [0])[0]
            if n:
                return 0.92 - 0.3 * 0.6 ** n
            back = links.get((b, a), [0])[0]
            if back:
                return 0.5 - 0.15 * 0.6 ** back
            s = graph.get(frozenset((a, b)))
            return 0.0 if s is None else 0.2 + 0.2 * min(1.0, s)

        near = {}
        for a, b in list(links) + [tuple(k) for k in graph]:
            near.setdefault(a, set()).add(b)
            near.setdefault(b, set()).add(a)
        off = {i for i in near if not relay(i) or gone(i, max([r[1] for pr, r in links.items() if i in pr], default=0))}
        off -= {home, *through, them}
        if them and gone(them):
            notes.append(f"The analyzer hasn't heard {label(them)} for 24 hours or more, so it may be off the air.")

        def routes(starts, goals, most, avoid=(), k=8):
            """The likeliest routes from any start to any goal (each {id: weight})."""
            heap = [(-math.log(w), [i], False) for i, w in starts.items() if i not in avoid]
            heapq.heapify(heap)
            been, out = Counter(), []
            while heap and len(out) < k:
                cost, path, done = heapq.heappop(heap)
                if done:
                    out.append((math.exp(-cost), path))
                    continue
                last = path[-1]
                been[last] += 1
                if been[last] > 12:
                    continue
                if last in goals:
                    heapq.heappush(heap, (cost - math.log(goals[last]), path, True))
                if len(path) >= most:
                    continue
                for nxt in near.get(last, ()):
                    if nxt not in path and nxt not in off and nxt not in avoid:
                        p = chance(last, nxt)
                        if p > 0:
                            heapq.heappush(heap, (cost - math.log(p), path + [nxt], False))
            return out

        def why(path):
            bits = []
            hops = list(zip(path, path[1:]))
            unseen = [pr for pr in hops if pr not in links]
            for only in (True, False):
                those = [f"{a} to {b}" for a, b in unseen if ((b, a) in links) == only]
                if those:
                    bits.append(f"Not seen in this direction: {' and '.join(those)}" + (" (seen in the other)" if only else ""))
            if hops and not unseen:
                a, b = min(hops, key=lambda pr: links[pr][0])
                n, t = links[(a, b)]
                bits.append(f"Every link has been seen in this direction. Least often: {a} to {b}, {times(n)}, latest {ago(t)}"
                            if len(hops) > 1 else f"Seen in this direction: {a} to {b}, {times(n)}, latest {ago(t)}")
            return " ".join(b + "." for b in bits)

        def pick(cands, most, group=0):
            out = []
            for p, path in sorted(cands, key=lambda x: -x[0]):
                text = ",".join(i for i in path if i != them) or "direct"
                if out and p < out[0]["chance"] / 4:       # not worth the airtime
                    break
                if len(out) >= most or text in skip or any(x["path"] == text for x in out):
                    continue
                # Not a longer way round something already picked that's just as well seen.
                if any(x["sure"] and set(x["hops"]) < set(path) for x in out):
                    continue
                out.append({"path": text, "hops": path, "chance": p, "why": why(path), "group": group,
                            "sure": all(pr in links for pr in zip(path, path[1:]))})
            return out

        def weight(i):
            if i not in hear:
                return 0.8                 # your word for it
            n, t = hear[i]
            return (0.95 - 0.35 * 0.6 ** n) * (0.6 + 0.4 * 0.5 ** ((time.time() - t) / 259200))

        goals = {i: weight(i) for i in best}
        to, back = [], []
        if them:
            most = MAX_REPEATERS + 1
            if home == them:
                raise NoLuck(f"{label(them)} is your home repeater, so no path is needed.")
            ways = routes({home: 1.0}, {them: 1.0}, most, k=24 if not through else 200)
            to = pick([(p, x) for p, x in ways if not through or x[-1 - len(through):-1] == through], PATHS_SHOWN)
            if through and not to:
                first = routes({home: 1.0}, {through[0]: 1.0}, most - len(through), {them, *through[1:]})
                to = pick([(p * math.prod(chance(a, b) or 0.1 for a, b in zip(through, [*through[1:], them])),
                            [*x, *through[1:], them]) for p, x in first], PATHS_SHOWN)
            back = pick(routes({them: 1.0}, {home: 1.0}, most, k=24), PATHS_BACK)
        elif through:
            head, tail = through[0], through[1:]
            rest = math.prod(chance(a, b) or 0.1 for a, b in zip(through, tail)) if tail else 1.0
            if head == home:
                first = [(1.0, [home])]
            else:
                first = routes({home: 1.0}, {head: 1.0}, MAX_REPEATERS - len(tail), set(tail))
            ends = [(p * rest * weight(through[-1]), path + tail) for p, path in first]
            to = pick(ends, PATHS_SHOWN)
            on = {i: w for i, w in goals.items() if i not in through}
            if on and through[-1] not in hear:
                go = [(p * rest * q, path + tail + more[1:]) for p, path in first[:4]
                      for q, more in routes({through[-1]: 1.0}, on, 3, set(path) | set(through[:-1]))
                      if len(path) + len(tail) + len(more) - 1 <= MAX_REPEATERS]
                to += pick(go, 2, 1)
            back = pick([(p, path) for p, path in routes({through[-1]: weight(through[-1])}, {home: 1.0}, MAX_REPEATERS)],
                        PATHS_BACK)
        elif goals:
            to = pick(routes({home: 1.0}, goals, MAX_REPEATERS, k=24), PATHS_SHOWN)
            back = pick(routes(goals, {home: 1.0}, MAX_REPEATERS, k=24), PATHS_BACK)
        else:
            notes.append("No repeater is known to hear them. If you know of one, add it to the command, such as: through e5f6")
        ends = {} if them else dict.fromkeys(([through[-1]] if through else []) + [x["hops"][-1] for x in to] + [x["hops"][0] for x in back])
        for i in ends:
            notes.append(f"{label(i)} has relayed their packets directly {times(hear[i][0])}, latest {ago(hear[i][1])}."
                         if i in hear else f"No evidence yet that {label(i)} hears them.")
        return {"to": to, "from": back, "notes": notes, "through": through, "trouble": trouble,
                "names": {i: label(i) for x in to + back for i in x["hops"]}}

    @staticmethod
    def fail(trouble):
        raise NoLuck(f"Give the repeater's 4-digit ID. Its name can't be looked up: {trouble}.")


# ------------------------------------------------------------------ after trying them

def what_happened(tried, me, them):
    """What the analyzer's observers heard of tries that weren't acknowledged. tried:
    [(label, path as hops, [{"sent", "code"}])]. Returns {label: what to say}."""
    tries, by = [], {}
    for label, hops, sent in tried:
        by[label] = [{"sent": t["sent"], "code": t["code"], "path": hops, "hs": len(hops[0]) // 2 if hops else 1,
                      "acked": bool(t.get("acked"))} for t in sent]
        tries += by[label]
    problem = fp.analyzer_message_check(tries, me, them)
    if problem:
        raise RuntimeError(problem)
    out = {}
    for label, hops, _sent in tried:
        st = fp.path_stats(hops, by[label])
        far = max((k for k, c in st["furthest"].items() if c), default=0)
        if st["delivered"] > st["acked"]:
            out[label] = "delivered. The ACK was heard, but lost on the way back to you"
        elif not st["known"] or not far:
            out[label] = "no observer heard a repeater relay it"
        elif far == len(hops):
            out[label] = f"relayed by {hops[-1]}, the last repeater. Nothing shows what happened after that"
        else:
            out[label] = f"last heard from {hops[far - 1]}, so it was probably lost between there and {hops[far]}"
    return out
