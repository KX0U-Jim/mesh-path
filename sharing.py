#!/usr/bin/env python3
"""
sharing.py - mesh-path's exchange of paths with other stations: suggesting a path, accepting
a suggestion, and listing the stations a repeater hears.

Designed by Jim Glover (KX0U) and written by Claude, Anthropic's AI. December 2026.
This file isn't run by itself. Keep it in the same folder as mesh-path.py.

A suggestion is one line that both a person and mesh-path can read:

    Path suggestion for Sam Smith: e5f6,c3d4,a1b2

The path is the one Sam's radio should use to reach whoever sent the line, starting with the
repeater nearest Sam. Sender names on a channel aren't authenticated, so nothing is set from there
without /accept. Private messages are tied to the sender's key, so /trust can accept those
automatically. Nothing here posts a suggestion, or answers one on a channel, unasked.
"""

VERSION = "2.3"

import asyncio
import re
import time

import listen as ln
import path_store as ps
import path_test as pt
import paths as pl
from station import KINDS

Problem = pl.Problem

AGAIN_SECONDS = 3600       # the same suggestion again within this long is ignored
NEW_A_DAY = 6              # new paths one name can add to the list in a day from channels
SAME_PACKET_SECONDS = 20   # copies of a packet this close together count as one

HELP = {
    "post": ("/post [N] [WHERE]", "suggest a path to the other station", """
   /post                 the mirror of your radio's path, on your primary channel
   /post 4               path 4, which must be one from them to you
   /post Public          on another channel
   /post 4 #hamchat      both
   /post private         as a private message
It sends "Path suggestion for Sam Smith: e5f6,c3d4,a1b2" and marks that path as suggested. A
station running mesh-path adds it to its list and can /accept it. In a phone app, the path can
be entered by hand. /setup names the primary channel."""),
    "accept": ("/accept [NAME]", "test a suggested path, and set it if it works", """
   /accept        the latest suggestion
   /accept sam    the latest one from Sam
It sends one short private message along the path, with up to 3 tries and never by flood. An
ACK shows that both directions work, and the path is set. Without one, your radio's path is
unchanged, and the suggested path stays on the list. Sender names on a channel aren't
authenticated, so a suggestion from one is never used until you accept it."""),
    "trust": ("/trust [NAME] [off]", "accept a contact's private suggestions automatically", """
   /trust            list the contacts you trust
   /trust sam        test Sam's private suggestions as they arrive, and set those that work
   /trust sam off    return to /accept
It applies only to private messages, which are tied to the sender's key. Suggestions on a
channel always wait for /accept."""),
    "companions": ("/companions [REPEATER] [all]", "list stations a repeater hears directly", """
   /companions              your home repeater
   /companions a1b2         another, by ID or name
   /companions a1b2 all     include the analyzer's record, for a more complete list
The first repeater in a packet's path is the one that heard its sender. This lists the people,
room servers and sensors whose packets started at that repeater. (/neighbors lists repeaters.)
Without all, it covers only packets that reached your own radio, so the list for a distant
repeater is short. all requires an analyzer key: see /setup."""),
}

STARTS = re.compile(r"\s*path suggestion for\s+", re.I)
TRYING = re.compile(r"\s*trying your path suggestion:\s*([0-9a-f, ]+?|direct)\s*\.?\s*", re.I)


def suggestion(text, me):
    """The path suggested to the radio named me by a message, or None."""
    m = STARTS.match(text)
    if not m or not me:
        return None
    rest = text[m.end():]
    if rest[:len(me)].casefold() != me.casefold() or rest[len(me):len(me) + 1] != ":":
        return None
    try:
        path = ps.clean_path(rest[len(me) + 1:].strip().rstrip("."))
    except ValueError:
        return None
    hops = ps.hops_of(path)
    if not hops or (len(hops[0]) > 2 and len(set(hops)) < len(hops)):      # no path, or one that goes in circles
        return None
    return path


class Sharing:
    # ----- suggesting a path to someone
    async def do_post(self, rest):
        a = self.whom()
        if self.kind_of(a.key, a.who) != 1:
            raise Problem(f"{a.who} is a {self.kind_word(a.key, a.who)}, which can't act on a suggestion.")
        w = rest.split()
        number = next((i for i in (0, -1) if w and w[i].isdigit() and len(w[i]) <= 3), None)
        n = [] if number is None else [w.pop(number)]
        where = " ".join(w)
        private = where.lower() in ("private", "privately", "dm")
        if not where and not self.settings["start_in"]:
            raise Problem("No primary channel is set. Name one, as in /post Public, or use /post private. /setup sets it.")
        chan = where or self.settings["start_in"]
        have = self.channel(chan) or self.channel("#" + chan)
        if not private and have is None:
            raise Problem(f"The radio doesn't have {chan}. " + (
                f"/to {chan} offers to add it." if chan.startswith("#") else f"It has: {', '.join(self.channels)}."))
        self.need_radio()
        key = self.person_key(a.who)
        if not (self.dm and self.dm["key"] == key):
            c = await self.radio.person(key)
            self.know(a.who, key, c, pt.stored_path(c))
        if not n and not (ps.load().contacts[a.who]["set_now"].get(self.name) or {}).get("path"):
            raise Problem(f"The radio has no path to {a.who} to mirror. /set one first, or use /post N.")
        a.name = self.contacts[key]["adv_name"]            # as their radio has it now
        line, e, _new = pl.request_line(a, n)
        if private:
            self.send_direct(key, a.name, line)
        else:
            await self.send_channel(have, line)
        self.say(f"   Path {e['no']} is marked as suggested to {a.name}.")

    # ----- a suggestion from someone
    def hear(self, name, key, text, private):
        """A message came. If it suggests a path to this radio, see to it."""
        path = suggestion(text, self.name)
        if path and name and name != self.name:
            self.background(self.suggested(name, key, path, private))

    async def suggested(self, name, key, path, private):
        now = time.time()
        if key is None:
            hits = [k for k, c in self.contacts.items() if c.get("type") == 1
                    and c.get("adv_name", "").casefold() == name.casefold()]
            key = hits[0] if len(hits) == 1 else None
        for k, t in list(self.offers_seen.items()):
            if now - t > 86400:
                del self.offers_seen[k]
        seen = (name.casefold(), path, private)
        if now - self.offers_seen.get(seen, 0) < AGAIN_SECONDS:
            return
        if not private and sum(k[0] == seen[0] and not k[2] for k in self.offers_seen) >= NEW_A_DAY:
            return
        self.offers_seen[seen] = now
        if key is None:
            self.say(f"   {name} suggests a path, which can't be used because " + (
                "several contacts have that name." if hits else "they aren't in the radio's contacts."))
            return
        c = await self.radio.person(key) or self.contacts[key]
        name = c["adv_name"]
        who = self.book_name(key, name) or name

        def work():
            with ps.change() as book:
                book.add_contact(who, key)
                return book.add_path(who, "to", path, "suggested", status="heard")[0]
        e = self.files(work)
        if e is None:
            return
        if pt.stored_path(c) == path:
            self.say(f"   {name} suggests path {e['no']}, which is already set: {path}")
            return
        gone = e["status"] == "retired"
        self.offers.pop(key, None)
        self.offers[key] = {"who": who, "key": key, "path": path, "no": e["no"]}
        self.say(f"   {name} suggests path {e['no']}{', which you retired' if gone else ''}: {path}")
        if private and key in self.settings["trusted"] and not gone:
            self.say(f"   {name} is trusted, so it's being tested now.")
            self.take_up(key)
        else:
            self.say("   /accept tests it, and sets it if it works." if len(self.offers) == 1 else
                     f"   /accept {name} tests it, and sets it if it works.")

    async def do_accept(self, rest):
        if not self.offers:
            raise Problem("No suggestion is waiting.")
        if rest:
            q = rest.casefold()
            hits = [k for k, o in self.offers.items() if o["who"].casefold() == q] or \
                   [k for k, o in self.offers.items() if q in o["who"].casefold()]
            if len(hits) != 1:
                raise Problem(f"Suggestions are waiting from: {', '.join(o['who'] for o in self.offers.values())}.")
            key = hits[0]
        elif len(self.offers) > 1:
            raise Problem(f"Name the sender, as in /accept {next(reversed(self.offers.values()))['who']}. "
                          f"Suggestions are waiting from: {', '.join(o['who'] for o in self.offers.values())}.")
        else:
            key = next(iter(self.offers))
        self.need_radio()
        if key not in self.contacts:
            raise Problem(f"{self.offers[key]['who']} is no longer in the radio's contacts.")
        self.take_up(key)

    def take_up(self, key):
        self.background(self.try_offer(self.offers.pop(key)))

    async def try_offer(self, o):
        """Send a message along a suggested path. If it's acknowledged, both ends work: set it."""
        key, who, path = o["key"], o["who"], o["path"]
        name = self.contacts[key]["adv_name"]
        text = f"Trying your path suggestion: {path}"
        m = {"key": key, "name": name, "text": text, "id": f"use{int(time.time() * 1000)}", "printed": self.printed,
             "live": "", "home": None, "test": path, "label": f"path {o['no']}",
             "done": asyncio.get_running_loop().create_future()}
        self.log(chat=name, key=key, id=m["id"], me=True, text=text)
        self.outbox.put_nowait(m)
        await m["done"]
        if m.get("worked"):
            await self.set_path_for(who, key, path, "it was acknowledged, so both directions work")
            return
        self.offers.setdefault(key, o)
        self.say(f"   Your path to {name} is unchanged." + (
            "" if m.get("killed") else " Either this path doesn't reach them, or theirs doesn't reach you."))
        self.say(f"   /accept tests it again. To set it regardless: /target {who}, then /set {o['no']}")

    def confirmed(self, name, key, text):
        """Someone is trying the path you suggested, and the message got here. True if that's what this was."""
        m = TRYING.fullmatch(text)
        if not m:
            return False
        try:
            path = ps.clean_path(m.group(1))
        except ValueError:
            return False
        who = self.book_name(key, name)
        e = ps.load().by_path(who, "from", path) if who else None
        if e is None:
            return False
        self.say(f"   Path {e['no']}, from {name} to you, works.")
        self.overheard(who, ps.hops_of(path), f"trying{int(time.time())}")
        return True

    async def do_trust(self, rest):
        w = rest.split()
        trusted = self.settings["trusted"]
        if not w:
            names = [self.contacts[k]["adv_name"] if k in self.contacts else f"key {k[:8]}" for k in trusted]
            self.say(f"   Trusted: {', '.join(names) or 'none. Every suggestion waits for /accept.'}")
            return
        off = len(w) > 1 and w[-1].lower() == "off"
        c = self.any_contact(" ".join(w[:-1] if off else w), (1,))
        key, name = c["public_key"].lower(), c["adv_name"]
        self.settings["trusted"] = [k for k in trusted if k != key] + ([] if off else [key])
        self.save_settings()
        self.say(f"   {name} is no longer trusted. Suggestions wait for /accept." if off else
                 f"   {name} is trusted. Paths suggested by private message are tested as they arrive, and set if they work.")

    # ----- who a repeater hears
    def repeater_id(self, typed):
        """(ID, name) of the repeater meant by an ID or part of a name."""
        t = typed.strip().lower()
        names = {**self.store.names, **self.ears.contact_names}
        if re.fullmatch("[0-9a-f]{4}|[0-9a-f]{64}", t):
            return t[:4], names.get(t[:4], "")
        hits = {i: n for i, n in names.items() if n and t in n.lower()}
        hits = {i: n for i, n in hits.items() if n.lower() == t} or hits
        if len(hits) == 1:
            return next(iter(hits.items()))
        if hits:
            some = list(hits.items())[:8]
            raise Problem(f"'{typed}' matches several: {', '.join(f'{n} ({i})' for i, n in some)}. Use the ID.")
        raise Problem(f"No repeater heard by your radio matches '{typed}'. Use its 4-digit ID.")

    async def do_companions(self, rest):
        w = rest.split()
        everything = bool(w) and w[-1].lower() == "all"
        typed = " ".join(w[:-1] if everything else w)
        home = (self.args.home or ln.HOME or "").lower()[:4]
        if not typed and not home:
            raise Problem("Name a repeater, as in /companions a1b2. /setup sets a home repeater as the default.")
        i, name = self.repeater_id(typed or home)
        if everything:
            self.need_analyzer()
            self.say(f"   Asking the analyzer which stations {name or i} hears, in the background. This takes about a minute.")
            self.background(self.all_companions(i, name))
        else:
            self.show_companions(i, name, self.my_companions(i))

    def my_companions(self, i):
        """{name in lower case: [name, kind, packets, last]}, from what this radio has heard."""
        times = {}
        for r in self.store.paths:
            if r["p"] and r["p"][0] == i:
                times.setdefault(r["who"], []).append(r["t"])
        out = {}
        for who, ts in times.items():
            ts.sort()
            n = 1 + sum(b - a > SAME_PACKET_SECONDS for a, b in zip(ts, ts[1:]))
            out[who.casefold()] = [who, (self.store.nodes.get(who.lower()) or {}).get("type") or 1, n, ts[-1]]
        return out

    async def all_companions(self, i, name):
        mine = self.my_companions(i)
        got = await self.apart(self.finder.companions, i)
        if got is None:
            self.say(f"   Analyzer: {self.analyzer}. Showing what your radio has received.")
            self.show_companions(i, name, mine)
            return
        rows, since = got
        for k, r in mine.items():
            x = rows.get(k)
            rows[k] = [r[0], r[1], max(r[2], x[2]), max(r[3], x[3])] if x else r
        self.show_companions(i, name, rows, since)

    def show_companions(self, i, name, rows, since=None):
        label = f"{name} ({i})" if name else i
        if not rows:
            self.say(f"   No station is known to be heard by {label}."
                     + ("" if since is not None or not self.has_analyzer() else f" /companions {i} all includes the analyzer's record."))
            return
        source = "from packets your radio received" if since is None else \
            f"from your radio and the analyzer's record since {pl.when(since)}" if since else "from your radio and the analyzer"
        self.say(f"Heard directly by {label}, {source}:")
        rows = sorted(rows.values(), key=lambda r: -r[3])
        wide = min(26, max(len(r[0]) for r in rows))
        for who, kind, n, last in rows[:60]:
            what = f"   ({KINDS[kind]})" if kind in (3, 4) else ""
            self.say(f"   {who[:26]:<{wide}}  {n:>4} packet{'s' if n != 1 else ' '}  latest {pl.when(last)}{what}")
        if len(rows) > 60:
            self.say(f"   ...and {len(rows) - 60} more.")

    # ----- the analyzer is used only with your own key
    def has_analyzer(self):
        return bool(self.settings["analyzer"] and self.settings["analyzer_key"])

    def need_analyzer(self):
        if not self.settings["analyzer"]:
            raise Problem("That requires a mesh analyzer, which /setup sets.")
        if not self.settings["analyzer_key"]:
            raise Problem("That requires your own analyzer key, issued by its operators and entered with /setup.")

    # ----- mentions, written @[name]
    def mentions_me(self, text):
        t, me = text.casefold(), self.name.casefold()
        return f"@[{me}]" in t or re.search(rf"(?<!\w)@{re.escape(me)}(?!\w)", t) is not None

    def spoke(self, chan, name, t):
        """Note who spoke on a channel, for finishing @ names."""
        if name:
            self.speakers.setdefault(chan.lower(), {})[name] = t

    def mention_names(self):
        """Everyone who could be mentioned: lately on this channel first."""
        here = self.speakers.get(self.chat[1].lower(), {}) if self.chat[0] == "#" else {self.chat[2]: 1}
        elsewhere = {}
        for names in self.speakers.values():
            for n, t in names.items():
                elsewhere[n] = max(t, elsewhere.get(n, 0))
        out = sorted(here, key=lambda n: -here[n]) + sorted(elsewhere, key=lambda n: -elsewhere[n])
        out += sorted([c["adv_name"] for c in self.contacts.values() if c.get("type") == 1 and c.get("adv_name")]
                      + [n["name"] for n in self.store.nodes.values() if n.get("type") in (0, 1)], key=str.lower)
        return [n for n in dict.fromkeys(out) if n != self.name and "]" not in n and n.strip()]
