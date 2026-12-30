#!/usr/bin/env python3
"""
remote.py - mesh-path's commands for repeaters and room servers: logins, status, admin
commands, and traces.

Designed by Jim Glover (KX0U) and written by Claude, Anthropic's AI. December 2026.
This file isn't run by itself. Keep it in the same folder as mesh-path.py.
"""

VERSION = "2.4"

import asyncio
import re
import time

import path_store as ps
import path_test as pt
import paths as pl
from station import Free, KINDS

try:
    from prompt_toolkit import PromptSession
except ImportError:
    PromptSession = None

Problem = pl.Problem

LOGIN_TRIES = 5            # /login: how many times to try, unless you give a number
LOGIN_PAUSE = 2            # seconds between those tries
ASK_TRIES = 3              # /status and /neighbors: how many times to ask
REPLY_SECONDS = 30         # how long to wait for the answer to a command
TRACE_TRIES = 3            # traces to send along each path
TRACE_PAUSE = 3            # seconds between them

# Commands to a repeater that can cut it off, or that can't be undone from afar.
RISKY = re.compile(r"^\s*(\w\w\|)?\s*(reboot|poweroff|shutdown|erase|clkreboot|start ota|tempradio|password|"
                   r"set\s+(radio|freq|bw|sf|cr|tx|repeat|prv\.key|guest\.password|name|flood\.max|bridge\.\S+)|"
                   r"region\b|setperm|powersaving)\b", re.I)
SECRET = re.compile(r"^(\s*(?:\w\w\|)?\s*(?:password|set\s+guest\.password|set\s+prv\.key|set\s+bridge\.secret)\s+)\S.*$", re.I)
# commands whose answer has a password or key in it
SECRET_ANSWER = re.compile(r"^\s*(?:\w\w\|)?\s*(?:password|(?:set|get)\s+(?:guest\.password|prv\.key|bridge\.secret))\b", re.I)

HELP = {
    "login": ("/login NAME [TRIES]", "log in to a repeater or room server", """
   /login hilltop        the password is requested, and not shown as it's typed
   /login hilltop 50     retry up to 50 times, in the background
   /login stop           stop trying
Enter without a password requests a guest login, if the owner allows those. The password is
never saved. It must be in the radio's contacts: /add-contact can add it by ID. The login goes
along the radio's path to it, or by flood if there is none, so consider /find and /set first.
Guests can use /status and /neighbors on most repeaters. Admins can also send commands, with
/cmd or /to. In a room, posts are shown as they arrive, including those you missed, and /to
and its name switches to it for posting. Most repeaters don't answer a wrong password, so no
reply can mean either that or a failed path."""),
    "logout": ("/logout NAME", "end a session", ""),
    "neighbors": ("/neighbors NAME", "list the repeaters a repeater hears directly", """
It requires a login. It shows how strongly and how recently each one was heard. Recent ones
are also added to the links that /find uses."""),
    "cmd": ("/cmd NAME: COMMAND", "send an admin command", """
   /cmd my repeater: get radio
   /cmd my repeater: set flood.advert.interval 47
The colon ends the name. It requires an admin login. After /to NAME, all input is sent as
commands until the next /to. The commands are MeshCore's own:
https://docs.meshcore.io/cli_commands One that could cut the repeater off, or can't be undone
remotely, requires confirmation. Passwords in commands aren't logged."""),
    "trace": ("/trace N or PATH", "trace a path out and back", """
   /trace 3                  path 3 on the list. For a person, the trace ends at the last
                             repeater, since companions don't relay traces.
   /trace a1b2,c3d4,e5f6     any path
   /trace                    the radio's stored path
It reports the SNR of every hop in both directions. 0 dB or more is strong, and below about -5
dB at SF7, or -13 dB at SF10, a link is close to its limit. It sends up to 3 traces, 3 seconds
apart, and stops at the first that returns. Repeaters limit how many traces they relay, so one
that doesn't return isn't proof that the path has failed. Traces can't use 3-byte repeater
IDs."""),
}
GROUPS = (("Repeaters and room servers", "login logout neighbors cmd trace"),)


def span(seconds):
    s = int(seconds)
    if s < 5400:
        return f"{max(1, round(s / 60))} min"
    return f"{s / 3600:.0f} hours" if s < 172800 else f"{s / 86400:.0f} days"


class Remote:
    """Part of mesh-path's App."""

    # ----- logging in
    async def hidden(self, question):
        """Something typed that mustn't show or be kept. None if it was called off."""
        try:
            return await PromptSession().prompt_async(question, is_password=True)
        except (EOFError, KeyboardInterrupt):
            return None

    async def do_login(self, rest):
        w = rest.split()
        if rest.lower() == "stop":
            if not self.logging_in:
                raise Problem("No login is in progress.")
            self.logging_in = "stop"
            self.say("   Stopping.")
            return
        if not w:
            raise Problem("Name a repeater or room, as in /login hilltop")
        tries = LOGIN_TRIES
        try:
            c = self.any_contact(rest, (2, 3))
        except Problem:
            if len(w) < 2 or not w[-1].isdigit():
                raise Problem(f"No repeater or room in the contacts matches '{rest}'.\n"
                              "/add-contact and its ID adds it, if the analyzer has a record of it.") from None
            c, tries = self.any_contact(" ".join(w[:-1]), (2, 3)), max(1, min(500, int(w[-1])))
        if self.logging_in:
            raise Problem("Another login is in progress. /login stop ends it.")
        self.need_radio()

        def go(password):
            self.logging_in = True
            self.background(self.login(c, password, tries))
        question = f"Password for {c['adv_name']} (Enter alone for a guest login): "
        if self.session is not None and PromptSession is not None:
            password = await self.hidden(question)
            if password is None:
                self.say("   Login canceled.")
                return
            go(password)
        else:
            async def answer(text):
                go(text)
            self.question = Free(answer, secret=True)
            self.say(f"   {question}")

    async def login(self, c, password, tries):
        key, name = c["public_key"].lower(), c["adv_name"]
        said = None
        n = 0
        try:
            c = await self.radio.person(key) or c
            way = f"along {pt.stored_path(c)}" if pt.stored_path(c) else "by flood"
            self.say(f"   Logging in to {name} {way}, up to {tries} {'tries' if tries > 1 else 'try'}...")
            for n in range(1, tries + 1):
                if self.logging_in == "stop":
                    n -= 1
                    break
                while not self.radio.connected():
                    await asyncio.sleep(1)
                self.working_now(f"Logging in to {name}: try {n} of {tries}")
                said = asyncio.get_running_loop().create_future()
                self.login_wait = (key[:12], said)
                r = await self.radio.ask("send_login", key, password)
                wait = max(8.0, (r.payload or {}).get("suggested_timeout", 8000) / 1000 * 1.5) if r is not None else 2
                await asyncio.wait({said}, timeout=wait)
                if said.done():
                    break
                await asyncio.sleep(LOGIN_PAUSE)
        finally:
            stopped = self.logging_in == "stop"
            self.logging_in, self.login_wait = False, None
            self.working_now("")
        if said is None or not said.done():
            self.say(f"   {'Stopped' if stopped else 'No answer'} after {n} {'tries' if n != 1 else 'try'}."
                     + ("" if stopped else " The path may have failed in either direction, or the password may be wrong,\n"
                                           "   since most repeaters don't answer a wrong one."))
            return
        ok, p = said.result()
        if not ok:
            self.say(f"   {name} refused the login. The password is probably wrong.")
            return
        role = p.get("acl_permissions", 3 if p.get("is_admin") else 0) & 3
        admin = role == 3 or bool(p.get("is_admin"))
        self.logins[key] = {"admin": admin, "at": time.time()}
        level = "an admin" if admin else "a guest" if role == 0 else "a member"
        self.say(f"   Logged in to {name} as {level} on try {n}.")
        if c.get("type") == 3:
            self.say(f"   /to {name} switches to it for posting. Posts are shown as they arrive."
                     + (" Guests may be limited to reading." if level == "a guest" else ""))
        else:
            self.say(f"   Available: /status {name}, /neighbors {name}" + (f", /cmd {name}: COMMAND" if admin else ""))

    def on_login(self, ev, ok):
        p = ev.payload if isinstance(ev.payload, dict) else {}
        w = self.login_wait
        if w and not w[1].done() and p.get("pubkey_prefix", w[0]) == w[0]:
            w[1].set_result((ok, p))

    async def do_logout(self, rest):
        c = self.any_contact(rest, (2, 3))
        key = c["public_key"].lower()
        self.need_radio()
        await self.radio.ask("send_logout", key)
        self.logins.pop(key, None)
        self.say(f"   Logged out of {c['adv_name']}.")
        if self.chat[0] != "#" and self.chat[1] == key:
            self.chat = ("#", self.main_channel())
            self.say(f"   Current conversation: {self.chat[1]}")

    def working_now(self, text):
        self.working = text
        self.redraw()

    # ----- how it's doing
    async def ask_it(self, c, what, command, **kw):
        """Ask a repeater for something, a few times if need be. None if it never answers."""
        self.need_radio()
        name = c["adv_name"]
        try:
            for n in range(1, ASK_TRIES + 1):
                self.working_now(f"Asking {name} for {what}: try {n} of {ASK_TRIES}")
                got = await self.radio.call(command, c, min_timeout=10, timeout_all=150, **kw)
                if got:
                    return got
                await asyncio.sleep(1)
        finally:
            self.working_now("")
        self.say(f"   {name} didn't answer."
                 + ("" if c["public_key"].lower() in self.logins else f" It may require a login: /login {name}"))
        return None

    def remote_status(self, rest):
        c = self.any_contact(rest, (2, 3))
        self.background(self.show_status(c))

    async def show_status(self, c):
        s = await self.ask_it(c, "its status", "req_status_sync")
        if not s:
            return
        up = max(1, s.get("uptime", 0))
        self.say(f"   {c['adv_name']}: up {span(up)}, battery {s.get('bat', 0) / 1000:.2f} volts")
        self.say(f"      Noise floor {s.get('noise_floor')} dBm. Last packet: RSSI {s.get('last_rssi')} dBm, SNR {s.get('last_snr'):g} dB")
        self.say(f"      Received {s.get('nb_recv', 0):,} packets ({s.get('recv_flood', 0):,} flood, {s.get('recv_direct', 0):,} along paths)"
                 + (f", {s['recv_errors']:,} with errors" if s.get("recv_errors") else ""))
        self.say(f"      Sent {s.get('nb_sent', 0):,} ({s.get('sent_flood', 0):,} flood, {s.get('sent_direct', 0):,} along paths), "
                 f"transmitting {s.get('airtime', 0) / up:.1%} of the time")
        if s.get("tx_queue_len"):
            self.say(f"      Transmit queue: {s['tx_queue_len']}")

    async def do_neighbors(self, rest):
        if not rest:
            raise Problem("Name a repeater, as in /neighbors hilltop")
        self.background(self.show_neighbors(self.any_contact(rest, (2, 3))))

    async def show_neighbors(self, c):
        got = await self.ask_it(c, "its neighbors", "fetch_all_neighbours")
        if not got:
            return
        rows = sorted(got.get("neighbours", []), key=lambda x: -x.get("snr", 0))
        here = c["public_key"][:4].lower()
        self.say(f"   Repeaters heard directly by {c['adv_name']}: {len(rows)}"
                 + (f" of {got['neighbours_count']}; the rest weren't received"
                    if got.get("neighbours_count", 0) > len(rows) else "") + (", strongest first:" if rows else ""))
        for x in rows:
            i = x["pubkey"][:4].lower()
            n = self.ears.name(i)
            self.say(f"      {i}  {n or '(name unknown)':<28} SNR {x.get('snr', 0):>6.2f} dB, {span(x.get('secs_ago', 0))} ago")
            if 0 <= x.get("secs_ago", 0) < 3 * 86400:
                self.store.add_link(i, here)          # it's a link that works in that direction

    # ----- commands
    async def do_cmd(self, rest):
        for m in re.finditer(":", rest):
            try:
                c = self.any_contact(rest[:m.start()], (2, 3))
            except Problem as e:
                if "matches several" in str(e):
                    raise
                continue
            text = rest[m.end():].strip()
            if not text:
                raise Problem(f"No command was given for {c['adv_name']}.")
            await self.send_command(c["public_key"].lower(), c["adv_name"], text)
            return
        raise Problem("Give the repeater's name, a colon and the command, as in /cmd my repeater: get radio")

    async def send_command(self, key, name, text):
        if not self.logins.get(key, {}).get("admin"):
            raise Problem(f"Commands to {name} require an admin login: /login {name}")
        self.need_radio()
        shown = SECRET.sub(r"\1(hidden)", text)

        async def go():
            c = await self.radio.person(key)
            if c is None:
                raise Problem(f"{name} is no longer in the radio's contacts.")
            self.log(chat=name, key=key, me=True, text=shown)
            self.background(self.command(c, text, shown))
        if RISKY.match(text):
            self.ask_first(f"\"{shown}\" could cut {name} off, or can't be undone remotely. Send it?", go)
        else:
            await go()

    async def command(self, c, text, shown):
        key, name = c["public_key"].lower(), c["adv_name"]
        said = asyncio.get_running_loop().create_future()
        self.replies.setdefault(key[:12], []).append((said, bool(SECRET_ANSWER.match(text))))
        self.say(f"   To {name}: {shown}")
        try:
            r = await self.radio.ask("send_cmd", c, text)
            if r is None:
                self.say("   Not sent. The radio didn't accept it.")
                return
            wait = max(REPLY_SECONDS, (r.payload or {}).get("suggested_timeout", 0) / 1000 * 2)
            await asyncio.wait({said}, timeout=wait)
            if not said.done():
                self.say(f"   No reply from {name} to \"{shown}\". It may have been carried out, with only the reply lost.")
        finally:
            q = self.replies.get(key[:12], [])
            q[:] = [x for x in q if x[0] is not said]

    def on_reply(self, pre, name, text):
        """A repeater's answer to a command."""
        q = self.replies.get(pre[:12], [])
        secret = text.lower().startswith("password now")
        if q and not q[0][0].done():
            said, hide = q.pop(0)
            said.set_result(text)
            secret = secret or hide
        self.log(chat=name, key=pre, text="(a reply containing a password, not logged)" if secret else text)
        self.say(f"   {name}: " + text.strip().replace("\n", "\n      "))

    # ----- traces
    async def trace_once(self, path, beyond=""):
        """One trace along a path, on to the repeater beyond it if there's one, and back."""
        hops = ps.hops_of(path)
        hs = len(hops[0]) // 2 if hops else 2
        out = hops + ([beyond[:2 * hs]] if beyond else [])
        if not out:
            raise Problem("That path has no repeaters to trace.")
        if hs not in (1, 2, 4):
            raise Problem("Traces can't use 3-byte repeater IDs.")
        async with self.radio.lock:
            return await pt.send_trace(self.radio, out + out[-2::-1], hs)

    def show_trace(self, r, target=""):
        links = r.get("links") or []

        def label(i):
            if i == "you":
                return "you"
            n = self.ears.name(i[:4])
            return f"{i} ({n})" if n else i
        half = (len(links) + 1) // 2
        for title, part in (("Out:", links[:half]), ("Back:", links[half:])):
            for a, b, snr in part:
                self.say(f"      {title:<6}{label(a)} to {label(b)}: " + (f"{snr:g} dB" if isinstance(snr, (int, float)) else "?"))
                title = ""
        known = [(snr, a, b) for a, b, snr in links if isinstance(snr, (int, float))]
        if len(known) > 1:
            snr, a, b = min(known)
            self.say(f"      Weakest: {a} to {b}, {snr:g} dB")

    async def do_trace(self, rest):
        self.need_radio()
        w = rest.split()
        beyond, who = "", ""
        if w and (len(w) > 1 or "," in rest or not re.fullmatch(r"#?\d{1,3}", w[0])):
            try:
                path = ps.clean_path(rest)
            except ValueError as e:
                raise Problem(f"Invalid path: {e}.") from None
        else:
            a = self.whom()
            who = a.who
            if w:
                path, _e, _why = pl.path_to_set(pl.open_book(), pl.person(pl.open_book(), a), w)
            else:
                path = pt.stored_path(await self.radio.person(self.person_key(who)))
                if path is None:
                    raise Problem(f"The radio has no path to {who}. /trace N traces one on the list.")
            if self.kind_of(a.key, who) == 2:
                beyond = a.key
        self.say(f"   Tracing {path}" + (f" to {who}" if beyond else "") + " and back...")
        self.background(self.trace(path, beyond, who))

    async def trace(self, path, beyond, who):
        try:
            r, n = await self.trace_tries(path, beyond, who, "")
        except Problem as e:
            self.say(f"   {e}")
            return
        if r is None:
            self.say(f"   No trace returned in {n} tries. The path has probably failed, but repeaters also limit how many\n"
                     "   traces they relay.")
            return
        self.say(f"   Returned on try {n}, in {r['secs']:g} s:")
        self.show_trace(r)

    async def trace_tries(self, path, beyond, who, label):
        """Trace a path until one comes back: (what came back or None, tries). A trace to a
        repeater on the list is evidence for its path."""
        got, n, lines = None, 0, []
        msg = f"trace{int(time.time() * 1000)}"
        for n in range(1, TRACE_TRIES + 1):
            if n > 1:
                await asyncio.sleep(TRACE_PAUSE)
            self.working_now(f"Tracing {label or path}: try {n} of {TRACE_TRIES}")
            try:
                r = await self.trace_once(path, beyond)
            finally:
                self.working_now("")
            if r is None:
                raise Problem("The radio didn't send the trace.")
            lines.append({"kind": "try", "time": ps.iso(), "script": "trace", "who": who, "key": beyond, "radio": self.name,
                          "msg": msg, "n": n, "out": path, "back": ps.mirror(path), "ok": r["ok"],
                          **({"secs": r["secs"]} if r["ok"] else {"last": ""})})
            if r["ok"]:
                got = r
                break
        if beyond and who:
            def note():
                book = ps.load()
                if who in book.contacts and book.by_path(who, "to", path):
                    ps.add_results(lines)
                    if got:
                        with ps.change() as book:
                            book.proven(who, "to", path)
            self.files(note)
        return got, n

    async def run_traces(self, who, key, todo):
        """/find try for a repeater: trace the suggestions, best first, until one comes back."""
        won, stopped = None, False
        try:
            for k, path in todo:
                if self.trying == "stop":
                    stopped = True
                    break
                with ps.change() as book:
                    book.add_contact(who, key)["kind"] = 2
                    book.add_path(who, "to", path, "/find", status="heard")
                self.say(f"   Tracing {k}, {path}...")
                r, n = await self.trace_tries(path, key, who, k)
                if r is None:
                    self.say(f"   {k}: no trace returned in {n} tries")
                    continue
                self.say(f"   {k}: returned on try {n}, so both directions work:")
                self.show_trace(r)
                won = (k, path)
                break
        except Problem as e:
            self.say(f"   {e}")
            return
        finally:
            self.trying = False
        if won:
            e = ps.load().by_path(who, "to", won[1])
            here = self.whom().who == who if self.ears.cur else False
            self.say(f"   {won[0]} is path {e['no']} on the list. To set it: "
                     + ("" if here else f"/target {who}, then ") + f"/set {e['no']}"
                     + ("" if key in self.contacts else f"\n   Setting it requires the repeater in the contacts: /add-contact {key[:4]}"))
        elif stopped:
            self.say("   Run ended.")
        else:
            self.say("   No trace returned. That isn't proof that the paths have failed, since repeaters limit how many they relay.")

    # ----- what kind of node someone is
    def kind_of(self, key, who=""):
        c = self.contacts.get(key)
        if c:
            return c.get("type", 1)
        try:
            k = ps.load().contacts.get(who, {}).get("kind")
        except ps.StoreError:
            k = None
        return k or self.known_kinds.get(key, 1)

    def kind_word(self, key, who=""):
        return KINDS.get(self.kind_of(key, who), "contact")
