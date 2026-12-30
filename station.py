#!/usr/bin/env python3
"""
station.py - mesh-path's commands for the radio itself: its settings, adverts, contacts and
channels, and the first-time questions.

Designed by Jim Glover (KX0U) and written by Claude, Anthropic's AI. December 2026.
This file isn't run by itself. Keep it in the same folder as mesh-path.py.
"""

VERSION = "2.3"

import asyncio
import contextlib
import os
import re
import time
from collections import Counter
from urllib.parse import parse_qs, quote_plus, urlsplit

import find_path as fp
import listen as ln
import path_store as ps
import path_test as pt
import paths as pl

Problem = pl.Problem

ANALYZERS = {"nebraska": "https://analyzer.nebraskamesh.net"}      # known ones, by the name to type in /setup
KINDS = {1: "person", 2: "repeater", 3: "room server", 4: "sensor"}
PLURALS = {1: "people", 2: "repeaters", 3: "room servers", 4: "sensors"}

# The settings apps offer for each place, by name: MHz, kHz, spreading factor, coding rate.
# They're the suggestions in MeshCore Open, plus the Omaha area's 500 kHz settings.
PRESETS = (
    ("USA/Canada", 910.525, 62.5, 7, 5), ("Omaha 500 kHz", 910.525, 500, 10, 5),
    ("USA Arizona", 908.205, 62.5, 9, 8), ("USA Philly", 902.250, 500, 11, 5),
    ("USA Sacramento-Foothills", 909.875, 62.5, 9, 5), ("USA Southern California", 927.875, 62.5, 7, 5),
    ("Australia", 915.8, 250, 10, 5), ("Australia (Narrow)", 916.575, 62.5, 7, 5),
    ("Australia (Mid)", 915.075, 125, 9, 5), ("Australia SA, WA, QLD", 923.125, 62.5, 8, 5),
    ("Czech Republic", 869.432, 62.5, 7, 5), ("EU 433MHz", 433.650, 250, 11, 5),
    ("EU/UK (Narrow)", 869.618, 62.5, 8, 5), ("EU/UK (Medium Range)", 869.525, 250, 10, 5),
    ("EU/UK (Long Range)", 869.525, 250, 11, 5), ("India", 867.200, 62.5, 7, 5),
    ("New Zealand", 917.375, 250, 11, 5), ("New Zealand (Narrow)", 917.375, 62.5, 7, 5),
    ("Portugal 433", 433.375, 62.5, 9, 5), ("Portugal 869", 869.618, 62.5, 7, 5),
    ("Slovakia", 869.618, 62.5, 7, 5), ("Switzerland", 869.618, 62.5, 8, 5),
    ("Vietnam", 920.250, 250, 11, 5), ("Off-Grid 433", 433.0, 250, 11, 8),
    ("Off-Grid 869", 869.495, 250, 11, 8), ("Off-Grid 918", 918.0, 250, 11, 8),
)
SHORT = {"us": "USA/Canada", "usa": "USA/Canada", "canada": "USA/Canada", "uscanada": "USA/Canada", "ca": "USA/Canada",
         "625": "USA/Canada", "500": "Omaha 500 kHz", "omaha": "Omaha 500 kHz", "omaha500": "Omaha 500 kHz",
         "eu": "EU/UK (Narrow)", "uk": "EU/UK (Narrow)", "philly": "USA Philly"}
BANDWIDTHS = (7.8, 10.4, 15.6, 20.8, 31.25, 41.7, 62.5, 125, 250, 500)
ZERO_MINUTES = (60, 240)          # the same limits repeaters put on timed adverts
FLOOD_HOURS = (3, 168)

HELP = {
    "radio": ("/radio [SETTINGS]", "show or change frequency and modulation", """
   /radio                     everything about the radio
   /radio us                  the USA/Canada preset: 910.525 MHz, 62.5 kHz, SF7, CR5
   /radio 500                 the Omaha 500 kHz preset: 910.525 MHz, 500 kHz, SF10, CR5
   /radio presets             list the presets. Any unambiguous part of a name selects one.
   /radio 910.525 62.5 7 5    frequency in MHz, bandwidth in kHz, spreading factor and coding
                              rate (5 if omitted). Commas work too.
   /radio undo                restore the settings in use before the last change
   /radio save club           save the current settings as a preset named club
   /radio forget club         delete that preset
Every change is shown first and requires confirmation. Radios hear each other only on the same
frequency, bandwidth and spreading factor. The coding rate needn't match: a higher one, up to
8, makes your own packets more robust, and longer. Settings aren't checked against local
regulations. Compliance is the operator's responsibility. Paths learned on one set of settings
may not exist on another."""),
    "power": ("/power [DBM]", "show or set transmit power", """
   /power 22     22 dBm, the maximum on many radios
The radio's own limit is shown."""),
    "name": ("/name [NEW NAME]", "show or set the radio's name", """
   /name My Radio
It accompanies your channel messages and adverts. The limit is 31 bytes, and a longer name
leaves less room in channel messages. Other stations learn a new name from your next advert
(/advert)."""),
    "position": ("/position [LAT, LON]", "show or set the advertised position", """
   /position 39.50, -98.35     set it
   /position show              include it in adverts, which puts you on others' maps
   /position hide              leave it out
   /position                   show it
An advertised position is public. Fewer decimals make it less precise."""),
    "hash": ("/hash [1, 2 or 3]", "show or set the path hash size, in bytes", """
   /hash 2     the size to use on most meshes
As a flooded message travels, each repeater adds its ID at this size. At 1 byte, repeaters
share IDs, so the path your message took can't be read with certainty, and others see entries
such as 24?. Repeaters with firmware older than 1.14 don't relay messages with 2 or 3 bytes."""),
    "advert": ("/advert [zero|flood]", "send an advert, or set timed ones", """
   /advert zero               send one now, to radios in direct range
   /advert flood              send one now, across the mesh
   /advert zero every 120     send one every 120 minutes: 60 to 240, as on repeaters
   /advert flood every 47     send one every 47 hours: 3 to 168, as on repeaters
   /advert zero off           stop the timed ones
   /advert                    show the timers, and when the next adverts are due
Timed adverts are off by default, and go out only while mesh-path is running and connected.
One that came due in the meantime goes out about a minute after startup. Flood adverts use
airtime across the whole mesh, so one or two a week suffice for most stations."""),
    "reboot": ("/reboot", "restart the radio", """
It requires confirmation. mesh-path reconnects when the radio is back."""),
    "contact": ("/contact NAME", "show one contact in detail", """
Its type, key, stored path, last advert and position."""),
    "remove-contact": ("/remove-contact NAME", "remove a contact", """
It requires confirmation. Your messages and the paths you have recorded are kept. A radio that
adds contacts automatically may add them again at their next advert: see /help auto-add."""),
    "favorite": ("/favorite NAME [off]", "protect a contact from being overwritten", """
   /favorite sam
   /favorite sam off
When the contact list is full, the radio overwrites old contacts, but not favorites."""),
    "share-contact": ("/share-contact NAME", "produce the line and link for a contact", """
The line is for another mesh-path user, and the link is for a phone app. For your own, use
/my-contact-info."""),
    "auto-add": ("/auto-add [KINDS|on|off]", "select which adverts become contacts", """
   /auto-add on                    all of them (the default on most radios)
   /auto-add off                   none
   /auto-add people rooms          only these kinds: people, repeaters, rooms, sensors
   /auto-add                       show the setting
A radio holds a few hundred contacts. On a busy mesh, adding only people keeps repeaters from
filling the list."""),
    "channels": ("/channels", "list channels", ""),
    "add-channel": ("/add-channel NAME [KEY]", "add a channel", """
   /add-channel #hamchat           a # channel, whose key is derived from its name
   /add-channel Family new         a private channel with a random key
   /add-channel Family 8b33...     a private channel whose key you were given (32 hex digits)
   /add-channel meshcore://...     a link from a phone app
/share-channel produces the line or link to give someone. Anyone with the key can read the
channel, so share it privately."""),
    "remove-channel": ("/remove-channel NAME", "remove a channel", """
It requires confirmation. To restore a private channel later you need its key, which
/share-channel shows."""),
    "share-channel": ("/share-channel NAME", "produce the line and link for a channel", """
The line is for another mesh-path user, and the link is for a phone app. Both contain the
channel's key."""),
    "setup": ("/setup", "repeat the first-time questions", """
The home repeater, primary contact, primary channel, mesh analyzer and analyzer key. Enter
accepts the answer in brackets, and /skip ends the questions."""),
}
GROUPS = (("Radio", "radio power name position hash advert reboot"),
          ("Contacts and channels", "contact remove-contact favorite share-contact auto-add "
                                    "channels add-channel remove-channel share-channel"))


class Free:
    """A question that takes any answer, not just y or n."""

    def __init__(self, act, secret=False):
        self.act, self.secret = act, secret


def settings_text(freq, bw, sf, cr):
    return f"{freq:.3f} MHz, {bw:g} kHz, SF{sf}, CR{cr}"


def same(a, b):
    return all(abs(float(x) - float(y)) < 0.0015 for x, y in zip(a, b))


def plain(text):
    return re.sub("[^a-z0-9]", "", text.lower())


def link_for(c):
    return (f"meshcore://contact/add?name={quote_plus(c.get('adv_name', ''))}"
            f"&public_key={c['public_key'].lower()}&type={c.get('type', 1)}")


class Station:
    """Part of mesh-path's App."""

    # ----- asking
    def ask_first(self, question, act):
        """Ask y or n, and do act only on a yes."""
        async def answer(yes):
            if yes:
                await act()
            else:
                self.say("   Canceled.")
        self.question = answer
        self.say(f"   {question} (y or n)")

    def need_radio(self):
        if not self.radio.connected():
            raise Problem("The radio isn't connected.")

    async def refresh(self):
        """What the radio says about itself now."""
        await self.radio.ask("send_appstart")
        r = await self.radio.ask("send_device_query")
        self.device = r.payload if r is not None and isinstance(r.payload, dict) else {}
        return self.radio.mc.self_info or {}

    # ----- the radio's settings
    def presets(self):
        return list(PRESETS) + [(n, *v) for n, v in self.settings["presets"].items()]

    def preset_named(self, values):
        mine = [(n, *v) for n, v in self.settings["presets"].items()]
        return next((p[0] for p in mine + list(PRESETS) if same(p[1:], values)), "")

    def describe(self, values):
        name = self.preset_named(values)
        if not name:                       # the coding rate needn't match, so it's still that preset
            name = self.preset_named((*values[:3], 5))
            name = name and f"{name} with coding rate {values[3]}"
        return f"{name} ({settings_text(*values)})" if name else settings_text(*values)

    @staticmethod
    def radio_values(info):
        return (info["radio_freq"], info["radio_bw"], info["radio_sf"], info["radio_cr"])

    def find_preset(self, typed):
        q = plain(typed)
        mine = self.settings["presets"]
        for n in mine:
            if plain(n) == q:
                return (n, *mine[n])
        every = self.presets()
        if q in SHORT:
            return next(p for p in every if p[0] == SHORT[q])
        for test in (lambda p: plain(p[0]) == q, lambda p: plain(p[0]).startswith(q), lambda p: q in plain(p[0])):
            hit = [p for p in every if q and test(p)]
            if len(hit) == 1:
                return hit[0]
            if hit:
                raise Problem(f"'{typed}' matches several: {', '.join(p[0] for p in hit[:8])}. Give more of the name.")
        raise Problem(f"No preset matches '{typed}'. /radio presets lists them.")

    @staticmethod
    def typed_values(rest):
        """Frequency, bandwidth, spreading factor and coding rate from what was typed, or None
        if it isn't numbers."""
        w = [x for x in re.split(r"[,\s/]+", re.sub(r"(?i)(?<![a-z])(sf|cr|bw)\s*(?=\d)|(?<=\d)\s*[mk]hz", " ", rest)) if x]
        if len(w) < 2 or not all(re.fullmatch(r"\d+(\.\d+)?", x) for x in w):
            return None
        if len(w) not in (3, 4):
            raise Problem("Give the frequency, bandwidth and spreading factor, and optionally the coding rate, as in:\n"
                          "/radio 910.525 62.5 7 5")
        freq, bw = float(w[0]), float(w[1])
        if not 150 <= freq <= 2500:
            raise Problem(f"The frequency must be in MHz, from 150 to 2500, and {w[0]} isn't.")
        if bw not in BANDWIDTHS:
            raise Problem(f"The bandwidth must be one of these, in kHz: {', '.join(f'{b:g}' for b in BANDWIDTHS)}.")
        if "." in w[2] or not 5 <= int(w[2]) <= 12:
            raise Problem("The spreading factor must be from 5 to 12.")
        cr = w[3] if len(w) == 4 else "5"
        if "." in cr or not 5 <= int(cr) <= 8:
            raise Problem("The coding rate must be from 5 to 8.")
        return freq, bw, int(w[2]), int(cr)

    async def do_radio(self, rest):
        w = rest.split()
        what = w[0].lower() if w else ""
        if what == "presets":
            self.say("   Presets for /radio. Any unambiguous part of a name selects one:")
            for n, *v in self.presets():
                self.say(f"      {n:<26} {settings_text(*v)}")
            return
        if what == "forget" and len(w) > 1:
            name = next((n for n in self.settings["presets"] if plain(n) == plain(" ".join(w[1:]))), None)
            if name is None:
                raise Problem(f"No saved preset is named {' '.join(w[1:])}.")
            del self.settings["presets"][name]
            self.save_settings()
            self.say(f"   Deleted the preset {name}.")
            return
        self.need_radio()
        info = await self.refresh()
        if "radio_freq" not in info:
            raise Problem("The radio didn't report its settings. Try again.")
        now = self.radio_values(info)
        if not w:
            await self.about_radio(info, now)
            return
        if what == "save" and len(w) > 1:
            name = " ".join(w[1:])
            if plain(name) in ("", "presets", "undo", "save", "forget") or any(plain(p[0]) == plain(name) for p in PRESETS) \
                    or plain(name) in SHORT:
                raise Problem(f"{name} is already in use as a preset or command. Choose another name.")
            self.settings["presets"][name] = list(now)
            self.save_settings()
            self.say(f"   Saved {settings_text(*now)} as {name}. /radio {name} applies it.")
            return
        key = self.store.me_key
        if what == "undo" and len(w) == 1:
            new = self.settings["radio_was"].get(key)
            if not new:
                raise Problem("There is nothing to undo. mesh-path hasn't changed this radio's settings.")
            new = (new[0], new[1], int(new[2]), int(new[3]))
        else:
            new = self.typed_values(rest) or self.find_preset(rest)[1:]
        if same(new, now):
            self.say(f"   The radio is already on {self.describe(now)}.")
            return

        async def change():
            self.need_radio()
            args = (*new, 1) if self.device.get("repeat") else new
            if await self.radio.ask("set_radio", *args) is None:
                raise Problem("The radio didn't accept those settings. Nothing was changed.")
            back = self.radio_values(await self.refresh())
            if not same(back, new):
                raise Problem(f"The radio reports {settings_text(*back)}. Try again.")
            self.settings["radio_was"][key] = list(now)
            self.save_settings()
            self.say(f"   {self.name} is now on {self.describe(new)}. /radio undo restores the previous settings.")
        self.say(f"   Current: {self.describe(now)}")
        self.say(f"   New:     {self.describe(new)}")
        if not same(new[:3], now[:3]):
            self.say(f"   {self.name} will no longer reach stations on the current settings, or hear them.")
        if not same(new[:3], now[:3]) and not self.preset_named(new) and not self.preset_named((*new[:3], 5)):
            self.say("   Confirm that these settings are permitted where you operate.")
        self.ask_first("Apply the new settings?", change)

    async def about_radio(self, info, now):
        d = self.device
        bat = await self.radio.ask("get_bat")
        self.say(f"   {self.name}: {d.get('model') or 'a MeshCore radio'}"
                 + (f", firmware {d['ver']}" if d.get("ver") else "") + (f" ({d['fw_build']})" if d.get("fw_build") else ""))
        self.say(f"   Settings: {self.describe(now)}")
        self.say(f"   Power: {self.signed(info.get('tx_power', 0))} dBm, of at most {info.get('max_tx_power', '?')}")
        if bat is not None and (bat.payload or {}).get("level"):
            self.say(f"   Battery: {bat.payload['level'] / 1000:.2f} volts")
        self.say(f"   Position: {self.position_text(info)}")
        if "path_hash_mode" in d:
            n = d["path_hash_mode"] + 1
            self.say(f"   Path hash size: {n} byte{'s' if n > 1 else ''}")
        self.say(f"   Contacts: {len(self.contacts)}" + (f" of at most {d['max_contacts']}" if d.get("max_contacts") else ""))
        self.say(f"   Key: {self.store.me_key}")

    @staticmethod
    def signed(n):
        return n - 256 if n > 127 else n

    async def do_power(self, rest):
        self.need_radio()
        info = await self.refresh()
        top = info.get("max_tx_power", 22)
        if rest:
            t = rest.lower().replace("dbm", "").strip()
            if not re.fullmatch(r"-?\d+", t) or not 0 <= int(t) <= top:
                raise Problem(f"Give the power in dBm, from 0 to {top}, as in /power {top}")
            if await self.radio.ask("set_tx_power", int(t)) is None:
                raise Problem("The radio didn't accept that.")
            info = await self.refresh()
        self.say(f"   Transmit power: {self.signed(info.get('tx_power', 0))} dBm, of at most {top}")

    async def do_name(self, rest):
        if not rest:
            self.say(f"   Name: {self.name}")
            return
        self.need_radio()
        n = len(rest.encode("utf-8", "replace"))
        if n > 31:
            raise Problem(f"That name is {n - 31} byte{'s' if n > 32 else ''} over the limit of 31. Nothing was changed.")
        if ":" in rest:
            raise Problem("A name can't contain a colon, which marks the end of the name in channel messages.")
        old = self.name
        if await self.radio.ask("set_name", rest) is None:
            raise Problem("The radio didn't accept that name.")
        self.name = (await self.refresh()).get("name") or rest
        self.store.me_name = self.ears.me_name = self.name

        def moved():                       # what the path list has for this radio goes with it
            with ps.change() as book:
                for c in book.contacts.values():
                    for k in ("set_now", "asked"):
                        if old in c[k]:
                            c[k][self.name] = c[k].pop(old)
                if book.d.get("my_radio") == old:
                    book.d["my_radio"] = self.name
        self.files(moved)
        self.say(f"   Name: {self.name} (previously {old}). /advert flood announces it.")

    def position_text(self, info):
        lat, lon = info.get("adv_lat", 0), info.get("adv_lon", 0)
        if not lat and not lon:
            return "not set"
        return f"{lat:.5f}, {lon:.5f} ({'included in' if info.get('adv_loc_policy') else 'left out of'} adverts)"

    async def do_position(self, rest):
        self.need_radio()
        info = await self.refresh()
        t = rest.lower().strip()
        if t in ("show", "hide"):
            if await self.radio.ask("set_advert_loc_policy", int(t == "show")) is None:
                raise Problem("The radio didn't accept that.")
        elif t:
            w = [x for x in re.split(r"[,\s]+", t) if x]
            if len(w) != 2 or not all(re.fullmatch(r"-?\d+(\.\d+)?", x) for x in w) \
                    or abs(float(w[0])) > 90 or abs(float(w[1])) > 180:
                raise Problem("Give the latitude and longitude, as in /position 39.50, -98.35")
            if await self.radio.ask("set_coords", float(w[0]), float(w[1])) is None:
                raise Problem("The radio didn't accept that.")
        info = await self.refresh()
        self.say(f"   Position: {self.position_text(info)}")
        if t and t not in ("show", "hide") and not info.get("adv_loc_policy"):
            self.say("   /position show includes it in adverts.")

    async def do_hash(self, rest):
        self.need_radio()
        await self.refresh()
        if "path_hash_mode" not in self.device:
            raise Problem("This radio's firmware predates that setting and always uses 1 byte.")
        if rest:
            t = rest.lower().replace("bytes", "").replace("byte", "").strip()
            if t not in ("1", "2", "3"):
                raise Problem("Give 1, 2 or 3, as in /hash 2")
            if await self.radio.ask("set_path_hash_mode", int(t) - 1) is None:
                raise Problem("The radio didn't accept that.")
            await self.refresh()
        n = self.device["path_hash_mode"] + 1
        self.say(f"   Path hash size: {n} byte{'s' if n > 1 else ''}"
                 + (". /hash 2 lets others identify the repeaters in your paths." if n == 1 else ""))

    async def do_reboot(self, _rest):
        self.need_radio()

        async def go():
            self.restarting = True
            await self.radio.reboot()
            self.say("   Restarting the radio. mesh-path will reconnect.")
        self.ask_first(f"Restart {self.name}?", go)

    # ----- adverts
    async def send_advert(self, flood):
        ok = await self.radio.ask("send_advert", flood=flood) is not None
        if ok:
            self.settings["advert_last"].setdefault(self.store.me_key, {})["flood" if flood else "zero"] = int(time.time())
            self.save_settings()
        return ok

    def advert_due(self, kind):
        """When the next timed advert goes out, or None if there are none."""
        n = self.settings["advert_" + kind]
        if not n:
            return None
        last = self.settings["advert_last"].get(self.store.me_key, {})
        begun = max(last.get(kind, 0), last.get(kind + "_from", 0)) or time.time()
        return begun + n * (60 if kind == "zero" else 3600)

    async def do_advert(self, rest):
        w = rest.lower().replace("-hop", "").split()
        if not w:
            for kind, words, unit in (("zero", "Zero-hop", "minutes"), ("flood", "Flood", "hours")):
                n = self.settings["advert_" + kind]
                due = self.advert_due(kind)
                self.say(f"   {words} adverts: " + (f"every {n} {unit}, next {'shortly' if due < time.time() else 'around ' + pl.when(due)}"
                                                   if n else "no timer"))
            self.say("   /advert zero or /advert flood sends one now. See /help advert for the timers.")
            return
        kind = w[0]
        if kind not in ("zero", "flood"):
            raise Problem("Use /advert zero (direct range) or /advert flood (the whole mesh).")
        if len(w) == 1:
            self.need_radio()
            if not await self.send_advert(kind == "flood"):
                raise Problem("The radio didn't send it.")
            self.say(f"   Sent a {'flood' if kind == 'flood' else 'zero-hop'} advert.")
            return
        low, high = FLOOD_HOURS if kind == "flood" else ZERO_MINUTES
        unit = "hours" if kind == "flood" else "minutes"
        if w[1] == "off" or w[1:] in (["every", "0"], ["0"]):
            n = 0
        else:
            t = "".join(w[2:] if w[1] == "every" else w[1:])
            m = re.fullmatch(r"(\d+)(?:h|hr|hrs|hours?)?" if kind == "flood" else r"(\d+)(?:m|min|mins|minutes?)?", t)
            if not m or not low <= int(m.group(1)) <= high:
                raise Problem(f"The interval for {'flood' if kind == 'flood' else 'zero-hop'} adverts is {low} to {high} {unit}, "
                              f"as in /advert {kind} every {47 if kind == 'flood' else 120}")
            n = int(m.group(1))
        self.settings["advert_" + kind] = n
        self.settings["advert_last"].setdefault(self.store.me_key, {})[kind + "_from"] = int(time.time())
        self.save_settings()
        if n:
            self.say(f"   {'Flood' if kind == 'flood' else 'Zero-hop'} adverts: every {n} {unit} while mesh-path is connected, "
                     f"the first around {pl.when(self.advert_due(kind))}")
        else:
            self.say(f"   Timed {'flood' if kind == 'flood' else 'zero-hop'} adverts are off.")

    async def advert_timer(self):
        """Send the timed adverts when they're due."""
        await asyncio.sleep(self.advert_check)
        while True:
            for kind in ("zero", "flood"):
                due = self.advert_due(kind)
                if due is not None and due <= time.time() and self.radio.connected():
                    if await self.send_advert(kind == "flood"):
                        self.log(chat="adverts", me=True, text=f"timed {kind} advert")
            await asyncio.sleep(self.advert_check)

    # ----- contacts
    def any_contact(self, typed, kinds=(1, 2, 3, 4)):
        """One contact of any kind, by name, part of a name, or the start of its key."""
        q = " ".join(typed.lower().split())
        if not q:
            raise Problem("No name was given.")
        every = [c for c in self.contacts.values() if c.get("type") in kinds]

        def low(c):
            return " ".join(c.get("adv_name", "").lower().split())
        for test in (lambda c: low(c) == q, lambda c: re.fullmatch("[0-9a-f]{4,64}", q) and c["public_key"].lower().startswith(q),
                     lambda c: low(c).startswith(q), lambda c: q in low(c)):
            hit = [c for c in every if test(c)]
            if len(hit) == 1:
                return hit[0]
            if hit:
                names = sorted(f"{c['adv_name']} ({c['public_key'][:4]})" for c in hit)
                more = f" and {len(names) - 8} more" if len(names) > 8 else ""
                raise Problem(f"'{typed.strip()}' matches several: {', '.join(names[:8])}{more}. Give more of the name, or the ID.")
        what = PLURALS[kinds[0]] if len(kinds) == 1 else "contact"
        raise Problem(f"None of the {what} in the contacts matches '{typed.strip()}'." if len(kinds) == 1 else
                      f"No contact matches '{typed.strip()}'. /contacts all lists them.")

    async def do_contact(self, rest):
        c = self.any_contact(rest)
        c = await self.radio.person(c["public_key"].lower()) or c
        key = c["public_key"].lower()
        self.say(f"   {c['adv_name']}, a {KINDS.get(c.get('type'), 'contact')}" + (" (favorite)" if c.get("flags", 0) & 1 else ""))
        self.say(f"      Key: {key}")
        self.say(f"      Stored path: {pt.stored_path(c) or 'none, so messages go by flood'}")
        t = c.get("last_advert") or 0
        self.say(f"      Last advert: {pl.when(t) if 1e9 < t < time.time() + 86400 else 'none received'}")
        lat, lon = c.get("adv_lat") or 0, c.get("adv_lon") or 0
        if lat or lon:
            info = self.radio.mc.self_info or {}
            here = (info.get("adv_lat"), info.get("adv_lon"))
            far = f", {fp.miles_between(here, (lat, lon)):.1f} miles from you" if any(here) else ""
            self.say(f"      Position: {lat:.5f}, {lon:.5f}{far}")

    async def do_remove_contact(self, rest):
        c = self.any_contact(rest)
        key = c["public_key"].lower()

        async def go():
            self.need_radio()
            await self.radio.ask("remove_contact", key)
            if await self.radio.has(key):
                raise Problem(f"The radio didn't remove {c['adv_name']}.")
            self.contacts.pop(key, None)
            self.contacts.pop(c["public_key"], None)
            self.say(f"   Removed {c['adv_name']} from the contacts.")
            if self.chat[0] != "#" and self.chat[1] == key:
                self.chat = ("#", self.main_channel())
                self.say(f"   Current conversation: {self.chat[1]}")
        self.ask_first(f"Remove {c['adv_name']}, a {KINDS.get(c.get('type'), 'contact')}, from the contacts?", go)

    async def do_favorite(self, rest):
        w = rest.split()
        off = len(w) > 1 and w[-1].lower() == "off"
        c = self.any_contact(" ".join(w[:-1] if off else w))
        self.need_radio()
        c = await self.radio.person(c["public_key"].lower())
        flags = c.get("flags", 0) & ~1 if off else c.get("flags", 0) | 1
        if await self.radio.ask("change_contact_flags", c, flags) is None:
            raise Problem("The radio didn't accept that.")
        self.say(f"   {c['adv_name']} is {'no longer' if off else 'now'} a favorite.")

    async def do_share_contact(self, rest):
        self.give(self.any_contact(rest))

    def give(self, c):
        """A contact as a line for mesh-path and a link for phone apps."""
        kind = {2: " repeater", 3: " room", 4: " sensor"}.get(c.get("type"), "")
        line = f"/add-contact {c['adv_name']} {c['public_key'].lower()}{kind}"
        self.say("   For another mesh-path user to paste in:")
        self.say("")
        self.say(line)
        self.say("")
        self.say("   For a phone app (open it on the phone, or add a contact from the clipboard):")
        self.say("")
        self.say(link_for(c))
        self.say("")
        if pl.copy_text(line):
            self.say("   The first is on the clipboard.")

    async def do_auto_add(self, rest):
        self.need_radio()
        info = await self.refresh()
        bits = {1: 2, 2: 4, 3: 8, 4: 16}
        r = await self.radio.ask("get_autoadd_config")
        have = (r.payload or {}).get("config", 0) if r is not None else 0
        w = rest.lower().replace(",", " ").split()
        if w:
            kinds = {"people": 1, "person": 1, "repeaters": 2, "repeater": 2, "rooms": 3, "room": 3, "sensors": 4, "sensor": 4}
            if w == ["on"]:
                ok = await self.radio.ask("set_manual_add_contacts", False)
            else:
                if w != ["off"] and any(x not in kinds for x in w):
                    raise Problem("Use /auto-add on, /auto-add off, or any of: people repeaters rooms sensors")
                want = (have & 1) | sum(bits[k] for k in {kinds[x] for x in w if x in kinds})
                ok = await self.radio.ask("set_autoadd_config", want)
                if ok is None and w != ["off"]:
                    raise Problem("The radio didn't accept that. Its firmware may support only on and off.")
                have = want if ok is not None else 0
                ok = await self.radio.ask("set_manual_add_contacts", True)
            if ok is None:
                raise Problem("The radio didn't accept that.")
            info = await self.refresh()
        if not info.get("manual_add_contacts"):
            self.say("   Adverts that become contacts: all")
            return
        on = [PLURALS[k] for k, b in bits.items() if have & b]
        self.say(f"   Adverts that become contacts: {', '.join(on) or 'none'}")

    async def add_from_link(self, link):
        """A contact from a phone app's link."""
        u = urlsplit(link.strip())
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.netloc == "contact" and q.get("public_key"):
            kind = int(q["type"]) if q.get("type", "1").isdigit() else 1
            await self.add_someone(q.get("name", "").strip(), q["public_key"].lower(), kind if kind in KINDS else 1)
            return
        if u.netloc == "channel":
            await self.do_add_channel(link)
            return
        card = link.strip()[len("meshcore://"):].strip("/")
        if not re.fullmatch("(?:[0-9a-fA-F]{2}){98,}", card):
            raise Problem("That isn't a contact link.")
        self.need_radio()
        before = set(self.contacts)
        if await self.radio.ask("import_contact", bytes.fromhex(card)) is None:
            raise Problem("The radio didn't accept that contact.")
        await asyncio.sleep(1)
        await self.load_contacts()
        new = [self.contacts[k] for k in set(self.contacts) - before]
        self.say(f"   Added {', '.join(c['adv_name'] for c in new)} to the radio's contacts." if new else
                 "   The radio accepted it, but no contact is new. It may have been there already.")

    # ----- channels
    def main_channel(self):
        """The channel to start in, or another one the radio has."""
        want = self.settings["start_in"]
        return self.channel(want) or want or self.channel("Public") or next(iter(self.channels), "Public")

    async def do_channels(self, _rest):
        if self.radio.connected():
            await self.read_channels()
        if not self.channels:
            self.say("   The radio has no channels. /add-channel adds one.")
        for n in self.channels:
            bits = ["primary"] if n.lower() == self.settings["start_in"].lower() else []
            bits += ["muted"] if n.lower() in self.settings["muted"] else []
            kind = "" if n == "Public" else "open" if n.startswith("#") else "private"
            bits = ([kind] if kind else []) + bits
            self.say(f"   {n}" + (f"   ({', '.join(bits)})" if bits else ""))

    async def do_add_channel(self, rest):
        if not rest:
            raise Problem("Give a name, as in /add-channel #hamchat   (See /help add-channel.)")
        key = None
        if rest.lower().startswith("meshcore://"):
            u = urlsplit(rest)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if u.netloc != "channel" or not q.get("name"):
                raise Problem("That isn't a channel link.")
            name, key = q["name"].strip(), q.get("secret", "").lower()
        elif rest.startswith("#"):
            name = rest.lower()
        else:
            w = rest.split()
            if len(w) < 2:
                raise Problem(f"A private channel needs a key. To create one: /add-channel {rest} new\n"
                              f"For an open channel, start the name with #: /add-channel #{rest.lower()}")
            name, key = " ".join(w[:-1]), w[-1].lower()
            if key == "new":
                key = os.urandom(16).hex()
        if name.startswith("#"):
            if not re.fullmatch(r"#[a-z0-9-]{1,30}", name):
                raise Problem("The name of a # channel can contain only letters, digits and hyphens.")
            key = None
        elif not re.fullmatch("[0-9a-f]{32}", key or ""):
            raise Problem(f"Not added. A channel key has 32 hex digits, and that one has {len(key or '')}.")
        if len(name.encode()) > 31:
            raise Problem("Not added. That name is over the limit of 31 bytes.")
        if self.channel(name):
            raise Problem(f"The radio already has {self.channel(name)}. Nothing was changed.")
        self.need_radio()
        await self.read_channels()
        if self.free_slot is None:
            raise Problem("The radio's channel list is full. /remove-channel makes room.")
        await self.radio.ask("set_channel", self.free_slot, name, *([bytes.fromhex(key)] if key else []))
        await self.read_channels()
        if not self.channel(name):
            raise Problem(f"The radio didn't add {name}. Try again.")
        self.say(f"   Added {name}. /to {name} switches to it." + (f" /share-channel {name} produces its key for others." if key else ""))

    def one_channel(self, rest):
        name = self.channel(rest) or self.channel("#" + rest)
        if not rest or name is None:
            raise Problem(f"Name one of the radio's channels: {', '.join(self.channels) or 'none'}")
        return name

    async def do_remove_channel(self, rest):
        name = self.one_channel(rest)

        async def go():
            self.need_radio()
            await self.radio.ask("set_channel", self.channels[name], "", bytes(16))
            await self.read_channels()
            if self.channel(name):
                raise Problem(f"The radio didn't remove {name}. Try again.")
            self.say(f"   Removed {name}.")
            if self.chat == ("#", name):
                self.chat = ("#", self.main_channel() if self.channel(self.main_channel()) else next(iter(self.channels), "Public"))
                self.say(f"   Current conversation: {self.chat[1]}")
        self.ask_first(f"Remove {name} from the radio?" + ("" if name.startswith("#") or name == "Public" else
                                                        " Restoring it later requires its key."), go)

    async def do_share_channel(self, rest):
        name = self.one_channel(rest)
        key = self.channel_keys[name].hex()
        line = f"/add-channel {name}" + ("" if name.startswith("#") else f" {key}")
        self.say("   For another mesh-path user to paste in:")
        self.say("")
        self.say(line)
        self.say("")
        self.say("   For a phone app:")
        self.say("")
        self.say(f"meshcore://channel/add?name={quote_plus(name)}&secret={key}")
        self.say("")
        if not name.startswith("#") and name != "Public":
            self.say("   Both contain the channel's key, so send them privately.")
        if pl.copy_text(line):
            self.say("   The first is on the clipboard.")

    # ----- the first-time questions
    def guesses(self):
        """Likely answers, from what's been going on so far. "" where there's nothing to go by."""
        s = self.settings
        home = s["home"]
        if not home:
            near = Counter({i: ln.faded(r[0], r[1], ln.LINK_HALF_LIFE_DAYS * 86400) for i, r in self.store.hears_me.items()})
            home = near.most_common(1)[0][0] if near else ""
        who = s["person"]
        if not who and not s["setup"]:
            with contextlib.suppress(ps.StoreError):
                n = Counter(r.get("who") for r in ps.read_results() if r.get("kind") == "try")
                listed = ps.load().contacts
                who = next((w for w, _k in n.most_common() if w in listed), "")
        chan = s["start_in"]
        if not chan and not s["setup"]:
            used = Counter()
            with contextlib.suppress(OSError):
                for r in self.read_history():
                    if r.get("me") and str(r.get("chat", "")) in self.channels and r["chat"] != "Public":
                        used[r["chat"]] += 1
            chan = used.most_common(1)[0][0] if used else ""
        return home, who, chan

    async def do_setup(self, _rest=""):
        self.setting_up()

    def setting_up(self):
        """Ask the first-time questions, one after another. Every one shows an answer in
        brackets, [none] if there's nothing to suggest, and Enter always takes what's shown."""
        home, who, chan = self.guesses()
        new = {}
        nothing = ("none", "no", "off")

        def ask(question, shown, take):
            async def answer(text):
                try:
                    if text.strip().startswith("/"):
                        raise Problem("Commands are available after setup. /skip ends it now.")
                    r = take(text.strip())
                    if r is not None:
                        await r
                except Problem as e:           # not an answer that makes sense: ask again
                    self.say("   " + str(e))
                    ask(question, shown, take)
            self.question = Free(answer)
            self.say(f"{question}\n   [{shown or 'none'}]")

        def named(i):
            n = self.ears.name(i) if i else ""
            return f"{i} ({n})" if n else i

        def take_home(t):
            t = t or home or "none"
            if t.lower() in nothing:
                new["home"] = ""
            elif re.fullmatch("[0-9a-f]{4}", t.lower()):
                new["home"] = t.lower()
            else:
                hit = [k for k, c in self.contacts.items() if c.get("type") == 2 and t.lower() in c.get("adv_name", "").lower()]
                if len(hit) != 1:
                    raise Problem("Give a repeater's 4-digit ID, such as a1b2, or none.")
                new["home"] = hit[0][:4]
            ask("2. Primary contact: the name of the contact that path commands apply to at startup.", who, take_who)

        def take_who(t):
            t = t or who or "none"
            new["person"] = "" if t.lower() in nothing else self.full_name(t)
            ask("3. Primary channel: the conversation at startup, and the default for path suggestions.", chan, take_channel)

        def take_channel(t):
            t = t or chan or "none"
            if t.lower() in nothing:
                new["start_in"] = ""
            else:
                have = self.channel(t) or self.channel("#" + t)
                if not have and not t.startswith("#"):
                    raise Problem(f"The radio's channels: {', '.join(self.channels)}. A # channel can also be named now and added later.")
                new["start_in"] = have or t
            known = ", ".join(f"or {n} for {n.title()}'s" for n in ANALYZERS)
            ask(f"4. Mesh analyzer: the address of a CoreScope analyzer for your area, {known}.",
                self.settings["analyzer"], take_analyzer)

        def take_analyzer(t):
            t = t or self.settings["analyzer"] or "none"
            t = ANALYZERS.get(t.lower(), t)
            if t.lower() in nothing:
                new["analyzer"] = new["analyzer_key"] = ""
                finish()
                return None
            t = t if "://" in t else "https://" + t
            if not re.fullmatch(r"https?://[\w-]+(\.[\w-]+)+(:\d+)?(/[\w./-]*)?", t):
                raise Problem("That isn't a web address.")
            new["analyzer"] = t.rstrip("/")
            return ask_key()

        async def ask_key():
            old = self.settings["analyzer_key"] if new["analyzer"] == self.settings["analyzer"] else ""
            self.say("5. Analyzer key: your own, issued by its operators. Without one, the analyzer isn't used.\n"
                     f"   It isn't shown as you type or paste it.\n   [{'the saved key' if old else 'none'}]")

            def take_key(t):
                t = t.strip() or old or "none"
                new["analyzer_key"] = "" if t.lower() in nothing else t
                finish()
            if self.session is not None:
                t = await self.hidden("Answer> ")
                if t is None or t.strip().lower() == "/skip":        # called off
                    t = ""
                take_key(t)
            else:
                async def answer(text):
                    take_key(text)
                self.question = Free(answer, secret=True)

        def finish():
            self.settings.update(new, setup=True)
            self.save_settings()
            self.use_settings()
            if self.chat[0] == "#":
                self.chat = ("#", self.main_channel())
            self.say("Setup is complete. Text goes to the conversation at the prompt.")
            self.say("/help lists the commands, and /setup repeats these questions.")
            main = self.settings["start_in"]
            if main and not self.channel(main):
                self.say(f"   The radio doesn't have {main}. /to {main} offers to add it.")
            if self.has_analyzer():
                self.background(self.check_analyzer())

        self.say("")
        self.say("Setup. Each question shows a default in brackets, and Enter accepts it. none leaves a setting empty,")
        self.say("and /skip ends the questions.")
        ask("1. Home repeater: the 4-digit ID of the repeater that first relays your packets.", named(home), take_home)

    async def check_analyzer(self):
        """After /setup: does the analyzer answer?"""
        got = await self.apart(self.finder.nodes)
        self.say(f"   The analyzer answered. It has {len(got):,} nodes." if got is not None else
                 f"   The analyzer isn't usable: {self.analyzer}.")
