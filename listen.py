#!/usr/bin/env python3
"""
listen.py - Learns paths by listening, and shows and sends messages on one channel.

Designed by Jim Glover (KX0U) and written by Claude, Anthropic's AI. December 2026.
mesh-path.py does all of this and more, and uses this file for its listening. This file also
runs by itself.

HOW IT LEARNS
Every flooded packet carries the list of repeaters that relayed it, in order. Each pair next
to each other in that list is a link that worked at that moment, in that direction: the
second repeater heard the first. The program collects those links from everything the radio
receives and builds a map of the mesh from them. This transmits nothing, and needs no analyzer.

It also records the paths that each station's packets took to reach you: channel messages,
adverts, and flooded messages to you. Each one is a path that worked from them to you. Its
mirror is one to try from you to them, and its first repeater is one that hears them. Paths
are cut short at your home repeater, since it hears you directly.

When your radio hears repeaters relay something you sent, the first repeater on those copies
is one that hears you.

Everything learned is saved in listen_map.json and accumulates from run to run.

BY ITSELF
  python listen.py                         listen and chat until /quit
  python listen.py --target "Bob Jones"    follow someone else
  python listen.py --minutes 120 --quiet   listen for 2 hours, then report
  python listen.py --report                report from saved data, without a radio
  python listen.py --report --who          the same, and list everyone with a path
  python listen.py --report --compare      the same, and compare the map with the analyzer's
Private messages stay in the radio for another app to show. It needs find_path.py,
path_store.py and path_test.py in the same folder.
"""

# ======================= SETTINGS (for running it by itself) =======================
TARGET = ""               # Who to follow at the start: the name their radio uses.
TARGET_KEY = ""           # Their full key, if they aren't in your contacts and never advertise.
CHANNEL = ""              # The channel to show and send on. Your radio needs it added.
HOME = ""                 # Your home repeater's ID, such as a1b2: it hears you, so paths can start
                          # (and end) there. Blank ones: what mesh-path's /setup saved.
FRESH_HOURS = 24          # A path older than this isn't offered as the one to use.
PATH_HALF_LIFE_HOURS = 12 # How fast a path someone used counts for less as it ages.
LINK_HALF_LIFE_DAYS = 3   # How fast a link the map learned counts for less as it ages.
MAX_HOPS = 7              # Longest path the map will suggest.
KEEP_PER_NODE = 60        # Paths kept for each companion (the newest).
SAVE_MINUTES = 5          # How often to save what it's learned while running.
STATUS_MINUTES = 15       # How often to print a one-line summary (0 = never).
QUIET_WARN_MINUTES = 10   # Warn if nothing is received for this long.
SHOW_ALL = False          # True: print every packet heard (same as typing /all).
# ===============================================================================

VERSION = "2.4"

import argparse
import asyncio
import hashlib
import hmac
import heapq
import json
import math
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_FILE = os.path.join(HERE, "listen_map.json")

try:
    sys.path.insert(0, HERE)
    import find_path as fp
    import path_test as pt
    from path_store import setting
except ImportError as e:
    print(f"listen.py needs find_path.py, path_store.py and path_test.py in the same folder. ({e})")
    sys.exit(1)

try:
    from Crypto.Cipher import AES as _AES        # comes with the meshcore library

    def _aes_decrypt(key, data):
        return _AES.new(key, _AES.MODE_ECB).decrypt(data)
except ImportError:
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        def _aes_decrypt(key, data):
            d = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
            return d.update(data) + d.finalize()
    except ImportError:
        _aes_decrypt = None

TARGET = TARGET or setting("person")
CHANNEL = CHANNEL or setting("start_in") or "Public"
HOME = HOME or setting("home")
EventType = pt.EventType

PACKET_TYPES = {0: "request", 1: "response", 2: "message", 3: "ack", 4: "advert",
                5: "channel message", 6: "channel data", 7: "anon request", 8: "path",
                9: "trace", 10: "multipart", 11: "control", 15: "raw"}
ROUTES = {0: "flood", 1: "flood", 2: "direct", 3: "direct"}


def now():
    return time.time()


def clock(t):
    return time.strftime("%H:%M", time.localtime(t))


def when(t):
    age = now() - t
    if age < 86400:
        return clock(t)
    return time.strftime("%b %d %H:%M", time.localtime(t))


def ago(t):
    s = max(0, now() - t)
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{max(1, int(s // 60))} min ago"
    if s < 2 * 86400:
        return f"{s / 3600:.1f} h ago"
    return f"{s / 86400:.0f} days ago"


def faded(n, last, half_life_s, t=None):
    return n * 0.5 ** (max(0.0, (t or now()) - last) / half_life_s)


def plural(n, word, many=None):
    return f"{n} {word if n == 1 else (many or word + 's')}"


# ------------------------------------------------------------------ packets

def parse_packet(b):
    """A raw MeshCore packet -> {rt, pt, hs, path [hex hops], payload} or None."""
    if len(b) < 2:
        return None
    h = b[0]
    rt, pt = h & 3, (h >> 2) & 15
    i = 1
    if rt in (0, 3):              # transport codes (regions)
        i += 4
    if len(b) <= i:
        return None
    pl = b[i]
    i += 1
    hs, hops = (pl >> 6) + 1, pl & 63
    if hs > 3 or len(b) < i + hops * hs:
        return None
    raw = b[i:i + hops * hs]
    i += hops * hs
    # A trace's path field holds signal reports, not repeaters.
    path = [] if pt == 9 else [raw[k * hs:(k + 1) * hs].hex() for k in range(hops)]
    return {"rt": rt, "pt": pt, "hs": hs, "path": path, "payload": b[i:],
            "flood": rt in (0, 1), "hops": hops}


def channel_hash(secret):
    return hashlib.sha256(secret).digest()[0]


def hashtag_secret(name):
    return hashlib.sha256(name.encode("utf-8")).digest()[:16]


def read_channel_message(payload, keys):
    """Decrypt a channel message with the channel keys known.
    Returns (channel, sender, text, timestamp), or (None, ...) if it can't be read."""
    if len(payload) < 3 + 16:
        return None, "", "", 0
    ch, mac, ct = payload[0], payload[1:3], payload[3:]
    for name, secret in keys.get(ch, []):
        if hmac.new(secret, ct, hashlib.sha256).digest()[:2] != mac:
            continue
        if _aes_decrypt is None or len(ct) % 16:
            return name, "", "", 0
        plain = _aes_decrypt(secret, ct)
        ts = int.from_bytes(plain[:4], "little")
        text = plain[5:].split(b"\0")[0].decode("utf-8", "replace")
        sender, sep, body = text.partition(": ")
        if not sep:
            sender, body = "", text
        return name, sender.strip(), body, ts
    return None, "", "", 0


def read_advert(payload):
    """(key, name, node type) from an advert, or None."""
    if len(payload) < 101:
        return None
    key = payload[:32].hex()
    flags = payload[100]
    i = 101
    if flags & 0x10:
        i += 8
    if flags & 0x20:
        i += 2
    if flags & 0x40:
        i += 2
    name = ""
    if flags & 0x80:
        name = payload[i:].split(b"\0")[0].decode("utf-8", "replace").strip()
    return key, name, flags & 0x0F


# ------------------------------------------------------------------ what it learns

class Store:
    """The map and everyone's paths, saved in listen_map.json."""

    def __init__(self):
        self.links = {}       # "a>b": [faded count, last time, total]   (b heard a)
        self.heard = {}       # repeater id: [faded count, last, total, snr sum, snr count]
        self.hears_me = {}    # repeater id: [faded count, last, total]  (first hop of your packets)
        self.names = {}       # repeater id: name (from adverts and contacts)
        self.nodes = {}       # companion name, lower case: {"name", "key", "type"}
        self.paths = []       # {"who", "p": [ids their side first], "t", "kind", "snr"}
        self.me_key = ""      # your radio's key and name (for reports without the radio)
        self.me_name = ""
        self.packets = 0
        self.since = now()

    def load(self):
        try:
            with open(DATA_FILE, encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            return False
        self.links = d.get("links", {})
        self.heard = d.get("heard", {})
        self.hears_me = d.get("hears_me", {})
        self.names = d.get("names", {})
        self.nodes = d.get("nodes", {})
        self.paths = [p for p in d.get("paths", []) if now() - p.get("t", 0) < 30 * 86400]
        for p in self.paths:                      # files from the first version: all one person's
            p.setdefault("who", TARGET)
        if d.get("target_key") and TARGET.lower() not in self.nodes:
            self.nodes[TARGET.lower()] = {"name": TARGET, "key": d["target_key"], "type": 1}
        self.me_key = d.get("me_key", "")
        self.me_name = d.get("me_name", "")
        self.packets = d.get("packets", 0)
        self.since = d.get("since", now())
        return True

    def trim(self):
        per = {}
        keep = []
        for p in reversed(self.paths):
            k = p["who"].lower()
            per[k] = per.get(k, 0) + 1
            if per[k] <= KEEP_PER_NODE:
                keep.append(p)
        self.paths = list(reversed(keep))[-5000:]

    def save(self):
        self.trim()
        d = {"version": 2, "saved": now(), "links": self.links, "heard": self.heard,
             "hears_me": self.hears_me, "names": self.names, "nodes": self.nodes,
             "paths": self.paths, "me_key": self.me_key, "me_name": self.me_name,
             "packets": self.packets, "since": self.since}
        tmp = DATA_FILE + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False)
            os.replace(tmp, DATA_FILE)
        except OSError as e:
            print(f"   (Couldn't save {os.path.basename(DATA_FILE)}: {e})")

    @staticmethod
    def _bump(table, key, extra=None, half_life=LINK_HALF_LIFE_DAYS * 86400):
        t = now()
        r = table.get(key)
        if r is None:
            r = [0.0, t, 0] + ([0.0, 0] if extra is not None else [])
            table[key] = r
        r[0] = faded(r[0], r[1], half_life, t) + 1
        r[1] = t
        r[2] += 1
        if extra is not None:
            r[3] += extra
            r[4] += 1

    def add_link(self, a, b):
        if a and b and a != b:
            self._bump(self.links, f"{a}>{b}")

    def note_node(self, name, key="", typ=1):
        if not name:
            return
        n = self.nodes.setdefault(name.lower(), {"name": name, "key": "", "type": typ})
        n["name"] = name
        if key:
            n["key"] = key.lower()
        if typ:
            n["type"] = typ

    def strength(self, a, b):
        """How much to trust a hop from a to b: 0 to 1."""
        hl = LINK_HALF_LIFE_DAYS * 86400
        r = self.links.get(f"{a}>{b}")
        fwd = 1 - 0.5 ** faded(r[0], r[1], hl) if r else 0.0
        r = self.links.get(f"{b}>{a}")       # seen only the other way: links often are
        back = 0.6 * (1 - 0.5 ** faded(r[0], r[1], hl)) if r else 0.0
        return max(fwd, back)

    def ids(self):
        out = set(self.heard) | set(self.hears_me) | set(self.names)
        for k in self.links:
            a, b = k.split(">")
            out.update((a, b))
        return out


# ------------------------------------------------------------------ the listener

COMPANION_TYPES = (1, 3, 4)      # chat companions, room servers, sensors
RELAY_TYPES = (2, 3)


class Listener:
    def __init__(self, store, contacts, me_key, me_name, args):
        self.s = store
        self.contacts = contacts or {}
        self.me_key = (me_key or "").lower()
        self.me_name = me_name or ""
        self.args = args
        self.keys = {}          # channel hash byte -> [(name, secret)]
        self.chan_idx = None    # CHANNEL's slot on the radio (for sending)
        self.show_all = SHOW_ALL or args.all
        self.seen = {}          # packet id -> (first time, paths already shown)
        self.last_heard = now()
        self.count = 0
        self.contact_names = {}
        for k, c in self.contacts.items():
            if c.get("type") in RELAY_TYPES:
                self.contact_names[k[:4].lower()] = c.get("adv_name", "")
            if c.get("type") in COMPANION_TYPES:
                store.note_node(c.get("adv_name", ""), k, c.get("type"))
        if TARGET_KEY:
            store.note_node(TARGET, TARGET_KEY, 1)
        self.cur = args.target          # who the commands and live display are about
        self.monitor = None             # whose traffic /monitor is showing (None: no one)
        self.mon_seen = {}              # packet id -> time /monitor first showed it
        self.mon_last = None            # the packet /monitor showed most recently
        self._known = None

    # ----- names and ids
    def known_ids(self):
        if self._known is None:
            self._known = self.s.ids() | set(self.contact_names)
        return self._known

    def canon(self, h):
        """A repeater id as 4 hex digits. A 1-byte hash is kept only if one known
        repeater starts with it."""
        h = h.lower()
        if len(h) >= 4:
            return h[:4]
        m = [i for i in self.known_ids() if i.startswith(h)]
        return m[0] if len(m) == 1 else None

    def name(self, i):
        return self.contact_names.get(i) or self.s.names.get(i, "")

    def label(self, i):
        n = self.name(i)
        return f"{i} ({n})" if n else i

    def is_me(self, name):
        return bool(name) and name == self.me_name

    def by_key_byte(self, byte):
        """The companion whose key starts with this byte, if only one known one does."""
        h = f"{byte:02x}"
        m = {n["name"] for n in self.s.nodes.values()
             if n.get("key", "").startswith(h) and not self.is_me(n["name"])}
        return m.pop() if len(m) == 1 else None

    def node_key(self, name):
        n = self.s.nodes.get((name or "").lower())
        return n.get("key", "") if n else ""

    def find_person(self, query):
        """A companion's name from what was typed: exact, then the start of a name, then
        part of one. Returns (name, problem)."""
        q = query.strip().lower()
        if not q:
            return self.cur, ""
        names = {n["name"] for n in self.s.nodes.values()} | {p["who"] for p in self.s.paths}
        names = {n for n in names if n and not self.is_me(n)}
        for test in (lambda n: n.lower() == q, lambda n: n.lower().startswith(q),
                     lambda n: q in n.lower()):
            m = sorted(n for n in names if test(n))
            if len(m) == 1:
                return m[0], ""
            if len(m) > 1:
                more = f" and {len(m) - 8} more" if len(m) > 8 else ""
                return None, f"'{query.strip()}' matches several: {', '.join(m[:8])}{more}. Give more of the name."
        return None, f"No station matching '{query.strip()}' has been heard. /who lists those that have."

    # ----- channels
    def add_key(self, name, secret):
        self.keys.setdefault(channel_hash(secret), [])
        if (name, secret) not in self.keys[channel_hash(secret)]:
            self.keys[channel_hash(secret)].append((name, secret))

    async def read_channels(self, mc):
        found = []
        for idx in range(40):
            try:
                r = await asyncio.wait_for(mc.commands.get_channel(idx), 6)
            except (asyncio.TimeoutError, Exception):
                break
            if r is None or r.type == EventType.ERROR:
                break
            p = r.payload or {}
            name = str(p.get("channel_name") or "").strip()
            secret = p.get("channel_secret")
            if isinstance(secret, str):
                try:
                    secret = bytes.fromhex(secret)
                except ValueError:
                    secret = None
            if not name or not secret or not any(secret):
                continue
            self.add_key(name, bytes(secret))
            found.append(name)
            if name.lower() == CHANNEL.lower():
                self.chan_idx = idx
        if CHANNEL.startswith("#"):               # read it even if the radio lacks it
            self.add_key(CHANNEL, hashtag_secret(CHANNEL))
        return found

    # ----- each packet heard
    def on_rx(self, ev):
        try:
            self.handle(ev.payload or {})
        except Exception as e:          # never let one odd packet stop the listening
            if self.args.debug:
                print(f"   (Unreadable packet: {type(e).__name__}: {e})")

    def handle(self, d):
        raw = d.get("payload")
        if not raw and d.get("raw_hex"):
            raw = d["raw_hex"][4:]           # snr and rssi bytes come first
        if not raw:
            return
        b = bytes.fromhex(raw) if isinstance(raw, str) else bytes(raw)
        p = parse_packet(b)
        if p is None:
            return
        snr = d.get("snr")
        self.last_heard = now()
        self.count += 1
        self.s.packets += 1
        pid = hashlib.sha256(bytes([p["pt"]]) + p["payload"]).hexdigest()[:16]
        first = pid not in self.seen
        if first:
            self.seen[pid] = (now(), set())
            if len(self.seen) > 3000:
                cut = sorted(self.seen.items(), key=lambda x: x[1][0])[:1000]
                for k, _ in cut:
                    del self.seen[k]
        shown = self.seen[pid][1]
        ids = [self.canon(h) for h in p["path"]]
        # As shown: a repeater that couldn't be identified keeps the part that is known, "9b?".
        hops = [i or f"{h.lower()}?" for i, h in zip(ids, p["path"])]
        key = ",".join(hops)
        new_copy = key not in shown
        shown.add(key)

        # Who sent it? who is "me", a companion's name, or None.
        who, kind, chan, text, sender = None, PACKET_TYPES.get(p["pt"], "packet"), None, "", ""
        ts = 0
        pay = p["payload"]
        if p["pt"] == 4:
            adv = read_advert(pay)
            if adv:
                akey, aname, atype = adv
                if atype in RELAY_TYPES and aname:
                    self.s.names[akey[:4]] = aname
                if akey.lower() == self.me_key:
                    who = "me"
                elif atype in COMPANION_TYPES and aname:
                    self.s.note_node(aname, akey, atype)
                    who = aname
                if not p["path"] and atype in RELAY_TYPES:     # heard straight from the repeater
                    self.s._bump(self.s.heard, akey[:4], snr if snr is not None else 0.0)
                    self._known = None
        elif p["pt"] == 5:
            chan, sender, text, ts = read_channel_message(pay, self.keys)
            if chan:
                kind = chan
                if self.is_me(sender):
                    who = "me"
                elif sender:
                    self.s.note_node(sender, "", 0)
                    who = sender
        elif p["pt"] in (0, 1, 2, 8) and len(pay) >= 2 and p["flood"] and self.me_key:
            # These name sender and receiver by the first byte of their keys only. One
            # byte is too easily shared to say a packet is yours, but a packet to you from
            # a known companion whose key alone starts with that byte is a fair bet.
            dest, src = pay[0], pay[1]
            if dest == int(self.me_key[:2], 16):
                who = self.by_key_byte(src)
                if who:
                    kind = "flood " + kind + " to you"

        # Learn from flood paths.
        if p["flood"] and p["pt"] != 9 and new_copy:
            for a, c in zip(ids, ids[1:]):
                self.s.add_link(a, c)
            if ids and ids[-1]:
                self.s._bump(self.s.heard, ids[-1], snr if snr is not None else 0.0)
            if who == "me" and ids and ids[0]:
                self.s._bump(self.s.hears_me, ids[0])
            self._known = None

        if who and who != "me" and p["flood"] and new_copy and all(ids):
            self.s.paths.append({"who": who, "p": ids, "t": now(), "kind": kind,
                                 "snr": snr if snr is not None else None})
            self.on_path(who, ids, pid, kind)

        self.show({"p": p, "pay": pay, "pid": pid, "first": first, "new_copy": new_copy, "who": who,
                   "kind": kind, "chan": chan, "text": text, "sender": sender, "ts": ts, "ids": ids, "hops": hops,
                   "snr": snr})

    def on_path(self, who, ids, pid, kind):
        """A companion's flood packet reached you by a path (mesh-path files these)."""

    def show(self, v):
        """What to show of a packet just heard."""
        p, pay, pid, first, new_copy = v["p"], v["pay"], v["pid"], v["first"], v["new_copy"]
        who, kind, chan, text, sender = v["who"], v["kind"], v["chan"], v["text"], v["sender"]
        ids, snr = v["hops"], v["snr"]
        via = ",".join(ids) if ids else "no repeaters"
        if self.monitor and new_copy:
            m = self.monitor.lower()
            by_byte = None
            if p["pt"] in (0, 1, 2, 8) and len(pay) >= 2 and not (who and who != "me"):
                by_byte = self.by_key_byte(pay[1])        # sent straight, or to someone else
            if (who and who != "me" and who.lower() == m) or (by_byte and by_byte.lower() == m):
                self.show_monitor(pid, p, kind, chan, text, ids, snr, bool(by_byte))
                return
        following = bool(who) and who != "me" and who.lower() == (self.cur or "").lower()
        if p["pt"] == 5 and chan and chan.lower() == CHANNEL.lower() and who != "me":
            if first:
                print(f"[{clock(now())}] {sender or '(someone)'}: {text}")
                print(f"           via {via}" + (f", SNR {snr:g} dB" if snr is not None else ""))
            elif new_copy:
                print(f"           also via {via}")
            return
        if following and new_copy:
            what = f"message on {kind}" if p["pt"] == 5 and chan else kind
            print(f"[{clock(now())}] {who}: {what}, via {via}")
            return
        if self.show_all and new_copy:
            frm = f" from {who}" if who and who != "me" else (" from you" if who == "me" else "")
            print(f"   {clock(now())} {ROUTES.get(p['rt'], '?')} {kind}{frm}: {via}"
                  + (f"  (SNR {snr:g})" if snr is not None else ""))

    def show_monitor(self, pid, p, kind, chan, text, ids, snr, by_byte):
        """A line or two for each copy of a packet from the person being monitored."""
        via = ",".join(ids)
        sig = f", SNR {snr:g} dB" if snr is not None else ""
        if p["flood"]:
            where = f"via {via}" if ids else "received directly, no repeaters"
            again = f"also via {via}" if ids else "also received directly"
        else:
            where = (f"sent along a path; hops remaining: {via}" if ids
                     else "sent along a path; on its last hop, or received directly")
            again = f"heard again; hops remaining: {via}" if ids else "heard again, on its last hop"
        pay = p["payload"]
        if p["pt"] == 5 and chan:
            what = f'on {chan}: "{text}"'
        elif p["pt"] in (0, 1, 2, 8) and len(pay) >= 2:
            names = {0: "request", 1: "response", 2: "message", 8: "path reply"}
            to = ("to you" if self.me_key and pay[0] == int(self.me_key[:2], 16)
                  else f"to another station (key {pay[0]:02x}...)")
            what = f"{names[p['pt']]} {to}, identified by the first byte of the key"
        else:
            what = kind
        t = now()
        if pid not in self.mon_seen:
            self.mon_seen[pid] = t
            if len(self.mon_seen) > 2000:
                for k in sorted(self.mon_seen, key=self.mon_seen.get)[:500]:
                    del self.mon_seen[k]
            print(f"[{clock(t)}] >> {self.monitor} {what}")
            print(f"           {where}{sig}")
        elif self.mon_last == pid:
            print(f"           {again}{sig}")
        else:                    # another copy of something shown a while ago
            print(f"[{clock(t)}] >> {self.monitor} {what} (first heard at {clock(self.mon_seen[pid])})")
            print(f"           {again}{sig}")
        self.mon_last = pid

    # ----- paths to and from a companion
    def home_set(self):
        hm = {k for k, r in self.s.hears_me.items()
              if faded(r[0], r[1], LINK_HALF_LIFE_DAYS * 86400) > 0.2}
        home = (self.args.home or HOME or "").lower()[:4]
        return home, hm | ({home} if home else set())

    def their_paths(self, who):
        w = (who or "").lower()
        return [r for r in self.s.paths if r["who"].lower() == w]

    def evidence(self, who):
        """Their paths to you, shortened at a repeater that hears you, best first:
        [(score, path their side first, uses, last time, kinds)]."""
        home, starts = self.home_set()
        groups = {}
        hl = PATH_HALF_LIFE_HOURS * 3600
        for r in self.their_paths(who):
            p = list(r["p"])
            cut = next((k for k, h in enumerate(p) if h in starts), None)
            if cut is not None:
                p = p[:cut + 1]
            g = groups.setdefault(tuple(p), [0.0, 0, 0, {}])
            g[0] += 0.5 ** ((now() - r["t"]) / hl)
            g[1] += 1
            g[2] = max(g[2], r["t"])
            g[3][r["kind"]] = g[3].get(r["kind"], 0) + 1
        out = [(g[0], list(k), g[1], g[2], g[3]) for k, g in groups.items()]
        return sorted(out, key=lambda x: (-x[0], len(x[1])))

    def hearers(self, who):
        """Repeaters that hear them (first hop of their packets): {id: [uses, last]}."""
        out = {}
        for r in self.their_paths(who):
            if r["p"]:
                e = out.setdefault(r["p"][0], [0, 0])
                e[0] += 1
                e[1] = max(e[1], r["t"])
        return out

    def plan(self, starts, goals, k=3):
        """The k most trusted paths over the learned map from any of starts to any of
        goals (each a dict id -> weight 0..1). Returns [(estimate, [ids])]."""
        best = []
        heap = [(-math.log(max(w, 1e-6)), [s]) for s, w in starts.items()]
        heapq.heapify(heap)
        adj = {}
        for key in self.s.links:
            a, b = key.split(">")
            adj.setdefault(a, set()).add(b)
            adj.setdefault(b, set()).add(a)
        pops, done = 0, set()
        while heap and len(best) < k and pops < 60000:
            cost, path = heapq.heappop(heap)
            pops += 1
            last = path[-1]
            if last in goals:
                t = tuple(path)
                if t not in done:
                    done.add(t)
                    best.append((math.exp(-cost) * goals[last], path))
                continue
            if len(path) > MAX_HOPS:
                continue
            for nxt in adj.get(last, ()):
                if nxt in path:
                    continue
                st = self.s.strength(last, nxt)
                if st <= 0.01:
                    continue
                heapq.heappush(heap, (cost - math.log(st), path + [nxt]))
        return sorted(best, key=lambda x: -x[0])

    def best_paths(self, who):
        """(path for you to them, path for them to you, where it's from)."""
        ev = [e for e in self.evidence(who) if now() - e[3] < FRESH_HOURS * 3600]
        if ev:
            _s, p, uses, last, _k = ev[0]
            return list(reversed(p)), p, f"received packets, {plural(uses, 'time')}, latest {ago(last)}"
        home, starts = self.home_set()
        hearers = self.hearers(who)
        if not hearers or not starts:
            return None, None, ""
        goals = {h: 0.5 + 0.5 * min(1.0, e[0] / 3) for h, e in hearers.items()}
        out = self.plan({s: 1.0 if s == home else 0.8 for s in starts}, goals, 1)
        back = self.plan({h: 1.0 for h in goals}, {s: 1.0 for s in starts}, 1)
        mine = out[0][1] if out else None
        theirs = back[0][1] if back else (list(reversed(mine)) if mine else None)
        return mine, theirs, "planned from the link map" if mine or theirs else ""

    def path_text(self, ids):
        return ",".join(ids) if ids else "direct"

    def post_line(self, who):
        _mine, theirs, _src = self.best_paths(who)
        return f"Path suggestion for {who}: {self.path_text(theirs)}" if theirs else ""

    # ----- reports
    def report(self, who):
        print()
        print(f"Paths to and from {who}")
        ev = self.evidence(who)
        hearers = self.hearers(who)
        home, starts = self.home_set()
        if not ev:
            print(f"No path from {who} is known. A channel message or flood advert from them shows one,")
            print("if every repeater in it can be identified (no \"?\").")
        else:
            print("Paths their packets took to you, their side first, cut short at a repeater that hears you:")
            for sc, p, uses, last, kinds in ev[:6]:
                k = ", ".join(f"{n} {kd}" for kd, n in sorted(kinds.items(), key=lambda x: -x[1]))
                stale = "" if now() - last < FRESH_HOURS * 3600 else "  (old)"
                print(f"   {self.path_text(p):<28} {plural(uses, 'time')}, latest {when(last)} ({k}){stale}")
            if hearers:
                hs = sorted(hearers.items(), key=lambda x: (-x[1][0], -x[1][1]))
                print(f"Repeaters that hear {who}: " + ", ".join(
                    f"{self.label(h)} {plural(e[0], 'time')}" for h, e in hs))
        mine, theirs, src = self.best_paths(who)
        if mine or theirs:
            print()
            print(f"Best path from you to {who}: {self.path_text(mine) if mine else 'none'}")
            print(f"Best path from {who} to you: {self.path_text(theirs) if theirs else 'none'}")
            print(f"   Source: {src}")
            if mine and mine[0] not in starts:
                print(f"   Your radio hears its first hop, {self.label(mine[0])}, but nothing yet shows that it hears")
                print("   you. If this path fails, try one that starts at your home repeater.")
        if hearers and starts:
            goals = {h: 0.5 + 0.5 * min(1.0, e[0] / 3) for h, e in hearers.items()}
            out = self.plan({x: 1.0 if x == home else 0.8 for x in starts}, goals, 3)
            if out:
                print("Alternatives planned from the link map, with estimates for ranking:")
                for est, p in out:
                    print(f"   you to them: {self.path_text(p):<28} {est:.0%}")
        line = self.post_line(who)
        if line:
            print()
            post = "/post" if who.lower() == (self.cur or "").lower() else f"/post {who}"
            print(f"Suggestion to send with {post}:")
            print(f"   {line}")
        print()

    def who_report(self, limit=25):
        groups = {}
        for r in self.s.paths:
            g = groups.setdefault(r["who"].lower(), [r["who"], 0, 0, set()])
            g[1] += 1
            g[2] = max(g[2], r["t"])
            if r["p"]:
                g[3].add(r["p"][0])
        rows = sorted(groups.values(), key=lambda g: -g[2])
        print()
        if not rows:
            print("No station's packets have been heard yet.")
            print()
            return
        print(f"Stations with paths to you ({len(rows)}, latest first):")
        for name, n, last, hear in rows[:limit]:
            mark = "  <- following" if name.lower() == (self.cur or "").lower() else ""
            if self.monitor and name.lower() == self.monitor.lower():
                mark += "  <- monitoring"
            hs = ", ".join(sorted(hear)[:4]) + ("..." if len(hear) > 4 else "")
            print(f"   {name[:26]:<26} {plural(n, 'path'):>9}, latest {when(last):<12} heard by {hs}{mark}")
        if len(rows) > limit:
            print(f"   ...and {len(rows) - limit} more")
        print()

    def map_report(self):
        s = self.s
        hl = LINK_HALF_LIFE_DAYS * 86400
        live = [k for k, r in s.links.items() if faded(r[0], r[1], hl) > 0.1]
        nodes = set()
        for k in live:
            nodes.update(k.split(">"))
        print()
        print(f"Link map since {when(s.since)}, from {plural(s.packets, 'packet')}")
        print(f"{plural(len(live), 'link')} among {plural(len(nodes), 'repeater')}; "
              f"paths for {plural(len({p['who'].lower() for p in s.paths}), 'station')}.")
        heard = sorted(s.heard.items(), key=lambda x: -faded(x[1][0], x[1][1], hl))
        if heard:
            print("Repeaters your radio hears directly, most often first:")
            for h, r in heard[:10]:
                snr = f", SNR {r[3] / r[4]:.1f} dB" if r[4] else ""
                print(f"   {self.label(h):<34} {plural(r[2], 'time')}, last {ago(r[1])}{snr}")
        hm = sorted(s.hears_me.items(), key=lambda x: -x[1][2])
        if hm:
            print("Repeaters that hear you, having relayed your packets: " +
                  ", ".join(f"{self.label(h)} {plural(r[2], 'time')}" for h, r in hm[:8]))
        else:
            print("No repeater is known to hear you yet. The relayed copies of a channel message will show it.")
        print()

    def compare(self, who=None):
        """Check the map against the analyzer's."""
        who = who or self.cur
        print()
        print("Requesting the analyzer's link map...")
        try:
            data = fp.analyzer_api("/api/analytics/neighbor-graph", {"min_count": 1, "min_score": 0})
        except RuntimeError as e:
            print(f"   No comparison: {e}.")
            return
        theirs = set()
        for e in (data or {}).get("edges", []):
            a, b = str(e.get("source", ""))[:4].lower(), str(e.get("target", ""))[:4].lower()
            if len(a) == 4 and len(b) == 4 and a != b:
                theirs.add(frozenset((a, b)))
        mine = {frozenset(k.split(">")) for k in self.s.links}
        mine = {x for x in mine if len(x) == 2}
        nodes = set().union(*mine) if mine else set()
        shared = mine & theirs
        local = {x for x in theirs if x <= nodes}
        print(f"Links learned by your radio: {len(mine)}. Links in the analyzer's map: {len(theirs)}.")
        if mine:
            print(f"   The analyzer has {len(shared)} of yours ({len(shared) / len(mine):.0%}), and lacks "
                  f"{len(mine) - len(shared)}.")
        if local:
            print(f"   Among the repeaters known to your radio, the analyzer has {plural(len(local), 'link')}. "
                  f"Your radio has learned {len(local & mine)} of them ({len(local & mine) / len(local):.0%}).")
        mine_p, theirs_p, src = self.best_paths(who)
        for nm, p in ((f"from you to {who}", mine_p), (f"from {who} to you", theirs_p)):
            if p and len(p) > 1:
                pairs = [frozenset((a, b)) for a, b in zip(p, p[1:])]
                n = sum(1 for x in pairs if x in theirs)
                print(f"   Best path {nm}, {self.path_text(p)}: the analyzer has {n} of its {plural(len(pairs), 'link')}.")
        print()


# ------------------------------------------------------------------ running

def start_input(loop, queue):
    """Read typed lines in a background thread (so Ctrl+C still works)."""
    def reader():
        while True:
            try:
                line = sys.stdin.readline()
            except Exception:
                line = ""
            if not line:
                loop.call_soon_threadsafe(queue.put_nowait, None)
                return
            loop.call_soon_threadsafe(queue.put_nowait, line.rstrip("\r\n"))
    threading.Thread(target=reader, daemon=True).start()


def help_text(lis):
    who = lis.cur if lis else TARGET
    return f"""Text goes to {CHANNEL}. Commands start with /. A name can be any unambiguous part, and without
one they apply to {who}:
   /paths [NAME]     Report the paths learned to and from a station
   /post [NAME]      Suggest a path to a station, on {CHANNEL}
   /set [NAME]       Store the best path to a station in the radio
   /map              Report the links learned
   /who              List every station with a path
   /target NAME      Follow another station: the commands and live display apply to it
   /monitor [NAME]   Show every copy of every packet from a station (/monitor off to stop)
   /compare          Compare the learned links with the analyzer's
   /all              Toggle display of every packet received
   /help             Show this list
   /quit             Save and exit (Ctrl+C)"""


async def set_contact_path(mc, contact, hops, hs):
    """Store hops as a contact's path in the radio."""
    path = ",".join(h[:2 * hs] for h in hops) or "direct"
    try:
        r = await mc.commands.change_contact_path(contact, "".join(h[:2 * hs] for h in hops), path_hash_mode=hs - 1)
        ok = r is not None and r.type != EventType.ERROR
    except Exception:
        ok = False
    name = contact.get("adv_name", "that contact")
    print(f"   Your radio's path to {name} is now {path}." if ok else f"   The radio didn't accept the path to {name}.")


async def send_channel(mc, lis, text):
    if lis.chan_idx is None:
        print(f"   Not sent. Your radio doesn't have {CHANNEL}. Add it, then start again.")
        return False
    try:
        r = await asyncio.wait_for(mc.commands.send_chan_msg(lis.chan_idx, text), 15)
        ok = r is not None and r.type != EventType.ERROR
    except Exception:
        ok = False
    print(f"[{clock(now())}] You: {text}" if ok else "   Not sent. The radio didn't accept the message.")
    return ok


def contact_for(lis, who):
    key = lis.node_key(who)
    for k, c in lis.contacts.items():
        if c.get("type") in COMPANION_TYPES and (
                (key and k.lower() == key) or c.get("adv_name", "").lower() == who.lower()):
            return c
    return None


async def command(mc, lis, line):
    """Handle one typed line. Returns False to stop."""
    cmd = line.strip()
    if not cmd:
        return True
    if not cmd.startswith("/"):
        await send_channel(mc, lis, cmd)
        return True
    c, _, rest = cmd.partition(" ")
    c = c.lower()
    if c in ("/quit", "/exit", "/q"):
        return False
    if c in ("/help", "/h", "/?"):
        print(help_text(lis))
        return True
    if c == "/monitor" and rest.strip().lower() in ("off", "stop", "none"):
        if lis.monitor:
            print(f"   Stopped monitoring {lis.monitor}.")
        else:
            print("   No station is being monitored.")
        lis.monitor = None
        return True
    if c in ("/paths", "/p", "/post", "/set", "/target", "/monitor"):
        if c == "/target" and not rest.strip():
            print(f"   Following {lis.cur}.")
            return True
        who, problem = lis.find_person(rest)
        if who is None:
            print(f"   {problem}")
            return True
    if c in ("/paths", "/p"):
        lis.report(who)
    elif c == "/target":
        lis.cur = who
        print(f"   Following {who}. /paths, /post and /set apply to them, and their packets are shown as they arrive.")
    elif c == "/post":
        msg = lis.post_line(who)
        if not msg:
            print(f"   Nothing to post. No path to or from {who} is known.")
        else:
            await send_channel(mc, lis, msg)
    elif c == "/set":
        mine, _theirs, src = lis.best_paths(who)
        contact = contact_for(lis, who)
        if mine is None:
            print(f"   No path to {who} is known.")
        elif contact is None:
            print(f"   {who} isn't in the radio's contacts, so a path can't be set.")
        else:
            await set_contact_path(mc, contact, mine, 2)
            print(f"   Source: {src}")
    elif c == "/map":
        lis.map_report()
    elif c == "/monitor":
        lis.monitor = who
        print(f"   Monitoring {who}: every copy of every packet, marked >>. Still following {lis.cur}. /monitor off stops.")
        if not lis.node_key(who):
            print("   Their key isn't known yet. Until an advert from them is heard, only channel messages are recognized.")
    elif c == "/who":
        lis.who_report()
    elif c == "/compare":
        await asyncio.to_thread(lis.compare)
    elif c == "/all":
        lis.show_all = not lis.show_all
        print("   Showing every packet received." if lis.show_all
              else f"   Showing {CHANNEL} messages and {lis.cur}'s packets only.")
    else:
        print(f"   Unknown command: {c}")
        print(help_text(lis))
    return True


async def run(args):
    store = Store()
    had = store.load()
    try:
        mc = await pt.choose_and_connect(args)
    except Exception as e:
        print(f"Bluetooth error: {e}")
        print("Check that Bluetooth is on, and that no other app is connected to the radio.")
        return 2
    if mc is None:
        return 2
    lis = None
    try:
        info = mc.self_info or {}
        print(f"Connected to {pt.radio_text(info)}.")
        contacts, problem = await pt.load_contacts(mc)
        if problem:
            print(f"   The contact list is incomplete: {problem}.")
        contacts = contacts or {}
        store.me_key, store.me_name = info.get("public_key", ""), info.get("name", "")
        lis = Listener(store, contacts, store.me_key, store.me_name, args)
        if args.target_key:
            store.note_node(args.target, args.target_key, 1)
        who, problem = lis.find_person(args.target)
        lis.cur = who or args.target
        if who is None and "matches several" in problem:
            print(f"   {problem}")
        for i, n in lis.contact_names.items():      # so reports without the radio have names
            if n:
                store.names.setdefault(i, n)
        chans = await lis.read_channels(mc)
        if _aes_decrypt is None:
            print("   No AES library was found, so channel messages can't be decrypted. Paths are still learned.")
        if lis.chan_idx is None:
            print(f"   Your radio doesn't have {CHANNEL}, so its messages can be read here but not sent.")
        print(f"Listening{', adding to the saved data' if had else ''}. Channels: "
              f"{', '.join(dict.fromkeys(chans + [CHANNEL]))}.")
        if not lis.node_key(lis.cur):
            print(f"   The key for {lis.cur} isn't known yet. An advert from them supplies it.")
        print(f"Following {lis.cur}. /help lists the commands.")
        rx_event = getattr(EventType, "RX_LOG_DATA", None)
        if rx_event is None:
            print("This version of the meshcore library doesn't report received packets. To update it:")
            print("   python -m pip install -U meshcore")
            return 2
        sub = mc.dispatcher.subscribe(rx_event, lis.on_rx)
        interactive = not args.quiet and sys.stdin is not None and sys.stdin.isatty()
        if args.commands:                    # for testing: commands given on the command line
            interactive = True
        queue = asyncio.Queue()
        if interactive and not args.commands:
            start_input(asyncio.get_running_loop(), queue)
        elif args.commands:
            for c in args.commands.split(";"):
                queue.put_nowait(c)
        print()
        stop_at = now() + args.minutes * 60 if args.minutes else None
        next_save = now() + SAVE_MINUTES * 60
        next_status = now() + STATUS_MINUTES * 60 if STATUS_MINUTES else None
        warned = False
        keep = True
        while keep:
            try:
                line = await asyncio.wait_for(queue.get(), 1.0)
            except asyncio.TimeoutError:
                line = ""
            if line is None:
                interactive = False
            elif line:
                if args.commands:
                    await asyncio.sleep(args.command_gap)
                keep = await command(mc, lis, line)
            t = now()
            if stop_at and t >= stop_at:
                break
            if t >= next_save:
                store.save()
                next_save = t + SAVE_MINUTES * 60
            if next_status and t >= next_status:
                mine = lis.their_paths(lis.cur)
                last = mine[-1] if mine else None
                extra = (f"; {lis.cur} latest {ago(last['t'])} via {lis.path_text(last['p'])}"
                         if last else "")
                print(f"[{clock(t)}] {plural(lis.count, 'packet')} this run; "
                      f"{plural(len(store.links), 'link')} known{extra}")
                next_status = t + STATUS_MINUTES * 60
            if t - lis.last_heard > QUIET_WARN_MINUTES * 60 and not warned:
                print(f"[{clock(t)}] Nothing received for {QUIET_WARN_MINUTES} minutes. The connection may have dropped.")
                print("   If this continues, /quit and start again.")
                warned = True
            elif t - lis.last_heard < 60:
                warned = False
        sub.unsubscribe()
    except asyncio.CancelledError:
        pass
    finally:
        store.save()
        if lis is not None:
            lis.report(lis.cur)
            if args.compare:
                lis.compare()
        try:
            await mc.disconnect()
        except Exception:
            pass
    return 0


def report_only(args):
    store = Store()
    if not store.load():
        print(f"There is no saved data ({os.path.basename(DATA_FILE)}). Run this with a radio first.")
        return 1
    if args.target_key:
        store.note_node(args.target, args.target_key, 1)
    lis = Listener(store, {}, store.me_key, store.me_name, args)
    who, problem = lis.find_person(args.target)
    if who is None:
        print(problem)
        return 1
    lis.cur = who
    lis.map_report()
    if args.who:
        lis.who_report()
    lis.report(who)
    if args.compare:
        lis.compare()
    return 0


def get_args():
    ap = argparse.ArgumentParser(description="Learns MeshCore paths by listening, and shows and sends messages on one channel.")
    ap.add_argument("--target", default=TARGET, help=f"the station to follow{f' (default {TARGET})' if TARGET else ''}")
    ap.add_argument("--target-key", default="", help="its full key, if not known yet")
    ap.add_argument("--home", default="", help=f"your home repeater{f' (default {HOME})' if HOME else ''}")
    ap.add_argument("--minutes", type=float, default=0, help="stop after this many minutes")
    ap.add_argument("--quiet", action="store_true", help="listen only, without input")
    ap.add_argument("--all", action="store_true", help="show every packet received")
    ap.add_argument("--report", action="store_true", help="report from saved data, without a radio")
    ap.add_argument("--compare", action="store_true", help="also compare the links with the analyzer's")
    ap.add_argument("--who", action="store_true", help="with --report: list every station with a path")
    ap.add_argument("--device", default=None, help="the radio to use, by name")
    ap.add_argument("--bluetooth", action="store_true", help="use Bluetooth even if a USB radio is present")
    ap.add_argument("--port", default=None, help="the USB serial port, such as COM5")
    ap.add_argument("--debug", action="store_true", help="show the meshcore library's log")
    ap.add_argument("--commands", default="", help=argparse.SUPPRESS)       # for testing
    ap.add_argument("--command-gap", type=float, default=0.5, help=argparse.SUPPRESS)
    return ap.parse_args()


def main():
    args = get_args()
    if not args.target:
        print("Name a station to follow, such as --target bob. (mesh-path's /setup saves one.)")
        return 2
    if args.report:
        return report_only(args)
    pt.setup_logging(args.debug)
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
