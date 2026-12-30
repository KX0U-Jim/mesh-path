#!/usr/bin/env python3
"""
path_test.py - mesh-path's connection to the radio: finding and pairing it, reading its
contacts, sending traces, and matching ACKs to the tries that earned them.

Designed by Jim Glover (KX0U) and written by Claude, Anthropic's AI. December 2026.
This file isn't run by itself. Keep it in the same folder as mesh-path.py. listen.py and
paths.py connect through it too.
"""

# ======================= SETTINGS =======================

DEVICE = None             # None: find the companion automatically, and ask if several are on.
                          # Or a node name, such as "My Radio", to always use that one.
BLE_PIN = None            # None: ask for the PIN shown on the radio's screen when pairing.
USB_PORT = None           # None: use a USB companion if there is one, otherwise Bluetooth.
                          # Or a port, such as "COM5", to always use that one.
CONTACTS_QUIET_SECONDS = 20   # Give up on the contact list after this long without a contact. (A
                              # Heltec V3 sends about 16 a second over Bluetooth, so a full list of
                              # 350 takes over 20 s.)
# ========================================================

VERSION = "2.3"

import asyncio
import collections
import hashlib
import logging
import os
import sys
import time

try:
    from meshcore import MeshCore, EventType
except ImportError:
    print("The 'meshcore' library isn't installed for this copy of Python. To install it:")
    print("   python -m pip install meshcore prompt_toolkit")
    sys.exit(1)

try:
    import path_store as ps
    ANALYZER_URL, ANALYZER_KEY = ps.setting("analyzer"), ps.setting("analyzer_key")
except ImportError as e:
    print(f"path_test.py needs path_store.py in the same folder. ({e})")
    sys.exit(1)

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


class _LogRecorder(logging.Handler):
    """Keeps the MeshCore library's log lines so a failed connection can be explained."""
    def __init__(self):
        super().__init__(logging.INFO)
        self.lines = []

    def emit(self, record):
        try:
            self.lines.append(record.getMessage())
        except Exception:
            pass


RECORDER = _LogRecorder()


def setup_logging(debug):
    lib = logging.getLogger("meshcore")
    lib.addHandler(RECORDER)
    if debug:
        logging.basicConfig(level=logging.DEBUG)
        lib.setLevel(logging.DEBUG)
    else:
        logging.basicConfig(level=logging.CRITICAL)   # keep the window tidy
        lib.setLevel(logging.INFO)
        lib.propagate = False


# ------------------------------------------------------------------ helpers

def split_hops(path_hex, hash_bytes):
    """Split a path hex string into hops of hash_bytes each."""
    step = 2 * hash_bytes
    return [path_hex[i:i + step] for i in range(0, len(path_hex), step) if path_hex[i:i + step]]


def count(n, word):
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def try_tag(n):
    """The byte an ACK carries for try n: the firmware adds the try number from the 5th try on."""
    return n - 1 if n - 1 > 3 else 0


# ------------------------------------------------------------------ radio actions

CONTACTS_TOTAL_LIMIT = 300    # never wait longer than this for the whole contact list
CONTACTS_NOTE_SECONDS = 10    # on a slow radio, a progress line this often


async def load_contacts(mc, quiet=False):
    """Read the radio's contact list. Returns (contacts, problem): contacts is the
    library's own contact dictionary (None if nothing came through), and problem is
    "" or why the list is incomplete.

    Done here rather than with the library's get_contacts(), because some library
    versions (2.3.17, for one) give up if the whole list hasn't arrived within 5 s,
    and an ESP32 radio such as the Heltec V3 spaces its Bluetooth messages 60 ms
    apart, so a long list takes longer than that. This keeps waiting as long as
    contacts keep coming. If the radio stops partway, what came through is used."""
    loop = asyncio.get_running_loop()
    done = loop.create_future()
    got = {}
    last = [time.monotonic()]

    def on_next(ev):
        c = ev.payload
        if isinstance(c, dict) and "public_key" in c:
            got[c["public_key"]] = c
        last[0] = time.monotonic()

    def on_end(ev):
        if not done.done():
            done.set_result(ev)

    subs = [mc.dispatcher.subscribe(EventType.NEXT_CONTACT, on_next),
            mc.dispatcher.subscribe(EventType.CONTACTS, on_end),
            mc.dispatcher.subscribe(EventType.ERROR, on_end)]
    started = time.monotonic()
    next_note = started + CONTACTS_NOTE_SECONDS
    problem = ""
    try:
        await mc.commands.get_contacts_async()
        while not done.done():
            await asyncio.wait({done}, timeout=1)
            if done.done():
                break
            now = time.monotonic()
            if now - last[0] > CONTACTS_QUIET_SECONDS:
                problem = (f"the radio stopped after {count(len(got), 'contact')} and sent "
                           f"nothing more for {CONTACTS_QUIET_SECONDS} s" if got else
                           f"the radio sent nothing for {CONTACTS_QUIET_SECONDS} s")
                break
            if now - started > CONTACTS_TOTAL_LIMIT:
                problem = f"it was still arriving after {CONTACTS_TOTAL_LIMIT} s"
                break
            if not quiet and now >= next_note:
                print(f"   (Reading the contact list: {len(got)} so far)")
                next_note = now + CONTACTS_NOTE_SECONDS
    finally:
        for sub in subs:
            try:
                sub.unsubscribe()
            except Exception:
                pass

    book = mc.contacts
    if done.done():
        ev = done.result()
        if ev.type == EventType.ERROR:
            p = ev.payload if isinstance(ev.payload, dict) else {}
            problem = ("the radio answered with an error ("
                       f"{p.get('code_string') or p.get('error_code') or ev.payload})")
        else:
            # The library files the finished list a moment after it arrives (updating the
            # contacts it already had, so they follow path changes); wait for that.
            want = set(ev.payload) if isinstance(ev.payload, dict) else set()
            until = time.monotonic() + 3
            while not want <= set(book) and time.monotonic() < until:
                await asyncio.sleep(0.05)
            for k in want - set(book):           # in case the library didn't
                book[k] = ev.payload[k]
            secs = time.monotonic() - started
            if not quiet and secs >= 5:
                print(f"   (Read {count(len(want), 'contact')} in {secs:.0f} s.)")
            return book, ""
    if not got and not book:
        return None, problem
    # Incomplete: file what did come through, the way the library files a full list.
    for k, c in got.items():
        if k in book:
            book[k].update(c)
        else:
            book[k] = c
    return book, problem


# ------------------------------------------------------------------ packets
#
# A MeshCore packet: a header byte (route type in the low 2 bits, payload type in the
# next 4), 4 bytes of transport codes on some route types, a path-length byte (hop count
# in the low 6 bits, bytes per hop minus 1 in the top 2), the path, then the payload.
# Its "hash" is the one the firmware and the analyzer use to tell packets apart.

def parse_frame(raw_hex):
    """A raw packet in hex -> {route, type, hops, hs, payload, hash}, or None."""
    try:
        b = bytes.fromhex(raw_hex or "")
    except (ValueError, TypeError):
        return None
    if len(b) < 2:
        return None
    route = b[0] & 0x03
    ptype = (b[0] >> 2) & 0x0F
    off = 1 + (4 if route in (0, 3) else 0)
    if off >= len(b):
        return None
    plen = b[off]
    off += 1
    hs = (plen >> 6) + 1
    n = plen & 0x3F
    if off + n * hs > len(b):
        return None
    hops = [b[off + i * hs:off + (i + 1) * hs].hex() for i in range(n)]
    payload = b[off + n * hs:]
    extra = bytes([plen, 0]) if ptype == 9 else b""
    digest = hashlib.sha256(bytes([ptype]) + extra + payload).hexdigest()[:16]
    return {"route": route, "type": ptype, "hops": hops, "hs": hs, "payload": payload,
            "hash": digest}


def is_test_message(frame, me, them):
    """A private message sent along a path, from the key starting me to the one starting them (both hex)."""
    p = frame["payload"]
    return (frame["type"] == 2 and frame["route"] in (2, 3) and len(p) >= 4
            and p[0:1].hex() == them and p[1:2].hex() == me)


def ack_of(frame):
    """(ACK code in hex, as your radio reports it; the try byte or None) for an ACK
    or a multi-ACK packet, else (None, None)."""
    p = frame["payload"]
    if frame["type"] == 3 and len(p) >= 4:
        return p[:4].hex(), (p[4] if len(p) >= 5 else None)
    if frame["type"] == 10 and len(p) >= 5 and p[0] & 0x0F == 3:
        return p[1:5].hex(), (p[5] if len(p) >= 6 else None)
    return None, None


def acks_for(test, ack_events, rx):
    """{try number: when your radio got its ACK} from the ACKs your radio has had so far.
    Tries 1, 5 and 9 share an ACK code (so do 2, 6 and 10), so the try byte in the ACK
    packet your radio heard decides between them; failing that, the latest such try."""
    by_code = collections.defaultdict(list)
    for tr in test["tries"]:
        by_code[tr["code"]].append(tr)
    tags = collections.defaultdict(list)
    for t, f in rx:
        if f["type"] in (3, 10):
            code, tag = ack_of(f)
            if code in by_code:
                tags[code].append((t, tag))
    got = {}
    for t, code in ack_events:
        cands = [tr for tr in by_code.get(code, []) if tr["sent"] <= t + 0.5]
        if not cands:
            continue
        near = [tag for ft, tag in tags.get(code, []) if abs(ft - t) < 3 and tag is not None]
        pick = None
        if near:
            pick = next((tr for tr in cands if try_tag(tr["n"]) == near[-1]), None)
        pick = pick or cands[-1]
        got.setdefault(pick["n"], t)
    return got


# ------------------------------------------------------------------ the radio link

class Link:
    """The connection to the companion, kept up for days (it reconnects if it drops), plus
    what the radio has heard lately: its RX log and the ACKs it got."""

    def __init__(self, args):
        self.args = args
        self.mc = None
        self.rx = collections.deque(maxlen=20000)   # (time, packet) for messages and ACKs heard
        self.acks = collections.deque(maxlen=2000)  # (time, ACK code)
        self.waiter = None                          # (ACK codes wanted, future)
        self.subs = []
        self.lost = False
        self.contact = None
        self.by_key = True

    def attach(self, mc):
        self.mc, self.lost = mc, False
        d = mc.dispatcher
        self.subs = [d.subscribe(EventType.RX_LOG_DATA, self._on_rx),
                     d.subscribe(EventType.ACK, self._on_ack),
                     d.subscribe(EventType.DISCONNECTED, self._on_gone)]

    def _on_rx(self, ev):
        p = ev.payload if isinstance(ev.payload, dict) else {}
        f = parse_frame(p.get("payload") or "")
        if f and f["type"] in (2, 3, 10):
            self.rx.append((time.time(), f))

    def _on_ack(self, ev):
        p = ev.payload if isinstance(ev.payload, dict) else {}
        code = str(p.get("code") or "").lower()
        now = time.time()
        self.acks.append((now, code))
        w = self.waiter
        if w and code in w[0] and not w[1].done():
            w[1].set_result(now)

    def _on_gone(self, ev):
        p = ev.payload if isinstance(ev.payload, dict) else {}
        if p.get("reason") != "manual_disconnect":
            self.lost = True

    def connected(self):
        if self.mc is None or self.lost:
            return False
        try:
            return bool(getattr(self.mc, "is_connected", True))
        except Exception:
            return True

    async def close(self):
        for s in self.subs:
            try:
                s.unsubscribe()
            except Exception:
                pass
        self.subs = []
        if self.mc is not None:
            try:
                await asyncio.wait_for(self.mc.disconnect(), 10)
            except Exception:
                pass
        self.mc = None

    async def reopen(self):
        """Connect again to the radio used at the start. True if it worked."""
        await self.close()
        mc = None
        RECORDER.lines.clear()
        try:
            if LAST_CONNECTION["kind"] == "usb":
                mc = await asyncio.wait_for(MeshCore.create_serial(
                    LAST_CONNECTION["port"], 115200, debug=self.args.debug), 15)
            elif LAST_CONNECTION["kind"] == "wifi":
                mc = await asyncio.wait_for(MeshCore.create_tcp(*LAST_CONNECTION["host"],
                                                                debug=self.args.debug), 15)
            elif LAST_CONNECTION["kind"] == "bluetooth" and LAST_CONNECTION["dev"] is not None:
                mc, _advice, _details = await connect(LAST_CONNECTION["dev"], self.args,
                                                      tries=1, quiet=True)
        except Exception:
            mc = None
        if mc is None:
            return False
        self.attach(mc)
        return True

    async def target_contact(self, key):
        """The target's contact as the radio has it now (its stored path included)."""
        if self.by_key:
            try:
                res = await self.mc.commands.get_contact_by_key(bytes.fromhex(key))
            except Exception:
                res = None
            if (res is not None and res.type != EventType.ERROR and isinstance(res.payload, dict)
                    and str(res.payload.get("public_key", "")).lower() == key.lower()):
                self.contact = res.payload
                return self.contact
            self.by_key = False       # older firmware or library: use the copy read at the start
        if self.contact is None:
            contacts, _problem = await load_contacts(self.mc, quiet=True)
            self.contact = (contacts or {}).get(key)
        return self.contact


def stored_path(contact):
    """A contact's stored path as the shared list writes it, or None if it has none."""
    n = (contact or {}).get("out_path_len", -1)
    if n is None or n < 0:
        return None
    hs = max(0, contact.get("out_path_hash_mode", 0) or 0) + 1
    return ",".join(split_hops((contact.get("out_path") or "").lower(), hs)[:n]) or "direct"


async def send_trace(link, seq, hs):
    """One trace along seq (hops out and back). None if it can't be sent; else a dict with
    ok, and for one that came back, each link's SNR: [[from, to, snr], ...]."""
    flags = {1: 0, 2: 1, 4: 2}.get(hs)
    if flags is None or not seq:
        return None
    path_bytes = bytes.fromhex("".join(h[:2 * hs] for h in seq))
    start = time.time()
    try:
        res = await link.mc.commands.send_trace(path=path_bytes, flags=flags)
    except Exception:
        return None
    if res is None or res.type == EventType.ERROR or not isinstance(res.payload, dict):
        return None
    tag = int.from_bytes(res.payload["expected_ack"], byteorder="little")
    timeout = max(res.payload.get("suggested_timeout", 4000) / 1000 * 1.5, 6.0)
    ev = await link.mc.wait_for_event(EventType.TRACE_DATA, attribute_filters={"tag": tag},
                                      timeout=timeout)
    if ev is None:
        return {"ok": False}
    links, prev = [], "you"
    for node in ev.payload.get("path", []):
        here = node["hash"].lower() if "hash" in node else "you"
        links.append([prev, here, node.get("snr")])
        prev = here
    return {"ok": True, "secs": round(time.time() - start, 1), "links": links}


# ------------------------------------------------------------------ finding and connecting to a radio

UART_UUID = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"   # the Bluetooth service MeshCore companions use
LAST_RADIO_FILE = os.path.join(SCRIPT_DIR, "path_test_last_radio.txt")


def radio_text(info):
    """'My Radio - 910.525 MHz, 62.5 kHz, SF7' from what the radio reports about itself."""
    try:
        return (f"{info.get('name', '?')} - {info['radio_freq']:.3f} MHz, "
                f"{info['radio_bw']:g} kHz, SF{info['radio_sf']}")
    except (KeyError, TypeError, ValueError):
        return info.get("name", "?")


def read_last_radio():
    try:
        with open(LAST_RADIO_FILE) as f:
            return f.read().strip()
    except OSError:
        return ""


def save_last_radio(address):
    try:
        with open(LAST_RADIO_FILE, "w") as f:
            f.write(address)
    except OSError:
        pass


def _address_text(value):
    """Windows gives Bluetooth addresses as a number; turn it into E4:0E:3B:21:F1:06."""
    return ":".join(f"{(value >> (8 * i)) & 0xFF:02X}" for i in reversed(range(6)))


async def windows_paired_radios(debug=False):
    """MeshCore radios Windows has paired. Returns [(device, connected_to_windows)].

    A paired radio that Windows is connected to stops advertising, so a scan can't
    see it, but programs can still share Windows' connection to it."""
    if sys.platform != "win32":
        return []
    try:
        from winrt.windows.devices.bluetooth import BluetoothLEDevice
        from winrt.windows.devices.enumeration import DeviceInformation
        from bleak.backends.device import BLEDevice
    except ImportError:
        return []
    radios = []
    try:
        selector = BluetoothLEDevice.get_device_selector_from_pairing_state(True)
        finder = getattr(DeviceInformation, "find_all_async_aqs_filter", None)
        infos = await (finder(selector) if finder else DeviceInformation.find_all_async(selector))
        for info in infos:
            name = info.name or ""
            if debug:
                print(f"   (paired with Windows: {name})")
            if not name.startswith("MeshCore"):
                continue
            le = await BluetoothLEDevice.from_id_async(info.id)
            if le is None:
                continue
            address = _address_text(int(le.bluetooth_address))
            connected = int(le.connection_status) == 1
            try:
                le.close()
            except Exception:
                pass
            radios.append((BLEDevice(address, name, None), connected))
    except Exception as e:
        if debug:
            print(f"   (couldn't read Windows' paired devices: {type(e).__name__}: {e})")
    return radios


def _windows_pairing_api():
    """The Windows pieces needed for pairing, or None when not on Windows."""
    if sys.platform != "win32":
        return None
    try:
        from winrt.windows.devices.bluetooth import BluetoothLEDevice
        from winrt.windows.devices.enumeration import (
            DevicePairingKinds, DevicePairingProtectionLevel, DevicePairingResultStatus)
    except ImportError:
        return None
    return BluetoothLEDevice, DevicePairingKinds, DevicePairingProtectionLevel, DevicePairingResultStatus


async def windows_is_paired(dev):
    """True or False on Windows; None when it can't be told (or not on Windows)."""
    api = _windows_pairing_api()
    if api is None:
        return None
    try:
        le = await api[0].from_bluetooth_address_async(int(dev.address.replace(":", ""), 16))
        if le is None:
            return None
        try:
            return bool(le.device_information.pairing.is_paired)
        finally:
            le.close()
    except Exception:
        return None


async def windows_pair(dev):
    """Pair the radio the way app.meshcore.nz does: with its PIN, but NOT through
    Windows Settings (a Settings pairing makes Windows keep hold of the radio).
    Returns (ok, message)."""
    api = _windows_pairing_api()
    if api is None:
        return True, ""
    BluetoothLEDevice, Kinds, Level, Status = api
    print("This radio isn't paired with this computer. Pairing is needed once.")
    pin = input("PIN shown on the radio's screen: ").strip()
    if not pin.isdigit():
        return False, "no PIN was entered"
    le = await BluetoothLEDevice.from_bluetooth_address_async(int(dev.address.replace(":", ""), 16))
    if le is None:
        return False, "Windows couldn't find the radio"
    try:
        custom = le.device_information.pairing.custom

        def on_request(sender, request):
            if request.pairing_kind == Kinds.PROVIDE_PIN:
                accept_pin = getattr(request, "accept_with_pin", None)
                if accept_pin:
                    accept_pin(pin)
                else:
                    request.accept(pin)
            else:
                request.accept()

        token = custom.add_pairing_requested(on_request)
        try:
            print("Pairing...")
            result = await custom.pair_with_protection_level_async(
                Kinds.CONFIRM_ONLY | Kinds.PROVIDE_PIN, Level.ENCRYPTION_AND_AUTHENTICATION)
        finally:
            custom.remove_pairing_requested(token)
        status = int(result.status)
        if status in (int(Status.PAIRED), int(Status.ALREADY_PAIRED)):
            print("Paired.")
            return True, ""
        try:
            why = Status(status).name.replace("_", " ").lower()
        except ValueError:
            why = f"code {status}"
        if status == int(Status.AUTHENTICATION_FAILURE):
            why += ", probably a wrong PIN"
        return False, f"pairing failed ({why})"
    finally:
        le.close()


async def pair_if_needed(dev, how):
    """Pair an advertising radio that Windows hasn't paired yet. Returns (ok, message)."""
    if how != "advertising":
        return True, ""                  # Windows already knows it
    if await windows_is_paired(dev) is False:
        return await windows_pair(dev)
    return True, ""


async def scan_radios(debug=False):
    """Every MeshCore companion we might use: advertising ones, plus ones Windows has
    paired. Returns (radios, notes) where notes maps address -> how it was found."""
    from bleak import BleakScanner
    print("Scanning for MeshCore radios (about 10 seconds)...")
    found = await BleakScanner.discover(timeout=8, return_adv=True)
    radios, notes = [], {}
    for dev, adv in found.values():
        name = adv.local_name or dev.name or ""
        uuids = [u.lower() for u in (adv.service_uuids or [])]
        if name.startswith("MeshCore") or UART_UUID in uuids:
            radios.append(dev)
            notes[dev.address.upper()] = "advertising"
    for dev, connected in await windows_paired_radios(debug):
        if dev.address.upper() in notes:
            continue
        radios.append(dev)
        notes[dev.address.upper()] = "windows-connected" if connected else "paired-only"
    return radios, notes


def explain_failure(exc, log_lines):
    """What a failed Bluetooth connection suggests doing. Returns (advice, details)."""
    text = f"{type(exc).__name__}: {exc}" if exc is not None else ""
    log = " | ".join(log_lines[-6:])
    both = (text + " " + log).lower()
    details = text or log or "no error text"
    if sys.platform != "win32":
        return ("Pair the radio once in the system's Bluetooth settings, using the PIN on its screen.\n"
                "   If it's already paired, disconnect any other app or browser tab from it, turn the\n"
                "   radio off and on, and try again. With USB companion firmware, a cable avoids this."), details
    if any(k in both for k in ("access is denied", "accessdenied", "-2147024891", "in use")):
        return ("Another program is holding the radio. Close every Chrome and Edge window (a browser\n"
                "   can hold it even when app.meshcore.nz isn't working), then try again."), details
    if any(k in both for k in ("authentication", "encryption", "insufficient", "pair")):
        return ("The radio isn't properly paired with Windows. If it's listed in Windows Settings,\n"
                "   remove it there and start again. mesh-path then asks for the PIN and pairs it."), details
    if "ble connection started" in both:
        return ("The radio accepted the Bluetooth link but didn't answer, which on Windows usually\n"
                "   means the pairing is missing or stale. If the radio is listed in Windows Settings,\n"
                "   remove it there and start again. mesh-path then asks for the PIN and pairs it."), details
    if "unreachable" in both:
        return ("The radio stopped answering during the connection. Move it closer, or turn it off\n"
                "   and on, then try again."), details
    if (exc is None or isinstance(exc, asyncio.TimeoutError) or "timeout" in both
            or "failed to connect to device" in both):
        return ("The connection timed out. Usual causes: a browser window is still holding the radio\n"
                "   (close all Chrome and Edge windows), or the radio is connected to something else\n"
                "   (its screen shows \"< Connected >\")."), details
    if stale_services(exc, log_lines):
        return ("Windows' list of the radio's Bluetooth services is out of date, even when read from\n"
                "   the radio. Disconnect everything else from the radio (its screen shows\n"
                "   \"< Connected >\"), including phone apps and browser tabs. Then turn the radio and\n"
                "   Windows' Bluetooth off and on, and try again."), details
    return "Unrecognized Bluetooth error.", details


def stale_services(exc, log_lines):
    """Whether a failed connection looks like Windows handing over an out-of-date list
    of the radio's Bluetooth services (the radio's message channel "was not found")."""
    text = ((f"{type(exc).__name__}: {exc} " if exc is not None else "")
            + " ".join(log_lines[-6:])).lower()
    return ("characteristicnotfound" in text or "was not found" in text
            or "could not find uart" in text)


def fresh_client(dev):
    """A Bluetooth client that reads the radio's services from the radio itself, not from
    Windows' cache of them (which can go stale, e.g. after another program used the radio)."""
    from bleak import BleakClient
    try:
        return BleakClient(dev, winrt={"use_cached_services": False})
    except (AttributeError, TypeError):      # older Bleak wants more than the address here
        return BleakClient(dev.address, winrt={"use_cached_services": False})


async def connect(dev, args, tries=2, quiet=False):
    """Connect to one radio, retrying once. If Windows' list of the radio's services looks
    out of date, one extra try reads them from the radio itself.
    Returns (mc, advice, details)."""
    advice = details = ""
    attempt = 0
    fresh = False
    while attempt < tries:
        attempt += 1
        RECORDER.lines.clear()
        exc = None
        mc = None
        try:
            if fresh:
                mc = await asyncio.wait_for(
                    MeshCore.create_ble(address=dev.address, client=fresh_client(dev),
                                        pin=BLE_PIN, debug=args.debug), 60)
            else:
                mc = await asyncio.wait_for(
                    # Give the address as well as the device: without it this library
                    # version reports a good connection as a failure.
                    MeshCore.create_ble(address=dev.address, device=dev, pin=BLE_PIN,
                                        debug=args.debug), 40)
        except Exception as e:
            exc = e
        if mc is not None:
            return mc, "", ""
        advice, details = explain_failure(exc, RECORDER.lines)
        if not fresh and stale_services(exc, RECORDER.lines):
            fresh = True
            attempt -= 1              # the fresh read gets a try of its own
            if not quiet:
                print("   Windows' list of the radio's services is out of date. Reading it from the radio...")
            await asyncio.sleep(3)
            continue
        if attempt < tries:
            if not quiet:
                print("   No connection. Trying once more...")
            await asyncio.sleep(4)
    return None, advice, details


def report_failure(advice, details):
    print("The connection to the radio failed.")
    print(f"   {advice}")
    print(f"   Details: {details}")


def name_matches(want, info, dev):
    w = want.lower()
    return (info.get("name", "").lower() == w or (dev.name or "").lower() in (w, "meshcore-" + w)
            or dev.address.lower() == w)


# USB chips used by MeshCore boards. Only these ports are tried automatically, so the
# script never sends anything to other serial gear (for example a radio's CAT port).
MESHCORE_USB_IDS = {
    (0x2886, None): "Seeed (Wio Tracker L1)",
    (0x239A, None): "Adafruit nRF52 (RAK4631 and others)",
    (0x303A, None): "Espressif built-in USB (Heltec V4 and others)",
    (0x10C4, 0xEA60): "CP2102 (Heltec V3)",
}

LAST_CONNECTION = {"kind": None, "port": None, "dev": None}   # how to reconnect


def usb_candidates(forced=None):
    """Serial ports to try: the one named, or USB ports with a MeshCore board's chip."""
    try:
        from serial.tools import list_ports
    except ImportError:
        return []
    ports = []
    for p in list_ports.comports():
        if forced:
            if p.device.lower() == forced.lower():
                ports.append(p)
            continue
        if p.vid is None:
            continue
        if (p.vid, None) in MESHCORE_USB_IDS or (p.vid, p.pid) in MESHCORE_USB_IDS:
            ports.append(p)
    if forced and not ports:
        class _Named:
            device = forced
            description = forced
        ports.append(_Named())
    return ports


async def connect_usb(args):
    """Use a USB-connected companion if there is one. Returns (mc, handled):
    handled is True when a USB companion was found (connected or reported)."""
    forced = args.port or USB_PORT
    ports = usb_candidates(forced)
    if not ports:
        if forced:
            print(f"There is no port {forced}. Check the cable.")
            return None, True
        return None, False
    for p in ports:
        print(f"Trying USB port {p.device}...")
        RECORDER.lines.clear()
        try:
            mc = await asyncio.wait_for(
                MeshCore.create_serial(p.device, 115200, debug=args.debug), 15)
        except Exception as e:
            text = f"{type(e).__name__}: {e}"
            if sys.platform.startswith("linux") and "permission" in text.lower():
                print(f"   No permission to use {p.device}. It requires membership in the dialout group (uucp on Arch):")
                print("      sudo usermod -aG dialout $USER")
                print("   This takes effect at the next login.")
                return None, True
            if any(k in text.lower() for k in ("access is denied", "permission", "busy", "in use")):
                print(f"   {p.device} is in use by another program. Disconnect any other app (such as")
                print("   app.meshcore.nz), then try again.")
                return None, True
            if args.debug:
                print(f"   ({text})")
            mc = None
        if mc is not None:
            LAST_CONNECTION["kind"] = "usb"
            LAST_CONNECTION["port"] = p.device
            return mc, True
        print(f"   No MeshCore companion answered on {p.device}.")
    if forced:
        return None, True
    return None, False


async def choose_and_connect(args):
    """Find the companion to use and return a connected MeshCore object (or None)."""
    want = args.device or DEVICE
    if getattr(args, "tcp", None):
        host, _, port = args.tcp.partition(":")
        LAST_CONNECTION.update(kind="wifi", host=(host, int(port) if port.isdigit() else 5000))
        print(f"Trying the radio at {host}...")
        try:
            mc = await asyncio.wait_for(MeshCore.create_tcp(*LAST_CONNECTION["host"], debug=args.debug), 15)
        except (OSError, asyncio.TimeoutError):
            mc = None
        if mc is None:
            print(f"   No MeshCore radio answered at {host}. Check that it's on, on the same network, and not")
            print("   connected to another app.")
        return mc
    if not args.bluetooth:
        mc, handled = await connect_usb(args)
        if mc is not None or handled:
            return mc
    LAST_CONNECTION["kind"] = "bluetooth"
    radios, notes = await scan_radios(args.debug)
    if not radios:
        print("No MeshCore radio found on USB or Bluetooth" + (", and Windows has none paired." if sys.platform == "win32" else "."))
        print("Check that it's on, within range, and not connected to another app.")
        return None

    if len(radios) == 1:
        how = notes.get(radios[0].address.upper(), "")
        if how == "windows-connected":
            print("Found one radio, already connected to Windows. Connecting...")
        elif how == "paired-only":
            print("Found one radio, paired with Windows but not advertising. Trying it...")
        else:
            print("Found one radio. Connecting...")
        ok, why = await pair_if_needed(radios[0], how)
        if not ok:
            print(f"The radio wasn't paired: {why}. Start again to retry.")
            return None
        mc, advice, details = await connect(radios[0], args)
        if mc is None:
            if how == "paired-only":
                advice = ("The radio is paired with Windows, but not advertising or connected. It may be off,\n"
                          "   out of range, or connected to something else.\n   " + advice)
            report_failure(advice, details)
            return None
        if want and not name_matches(want, mc.self_info, radios[0]):
            print(f"The only radio on is {radio_text(mc.self_info)}, not {want}.")
            await mc.disconnect()
            return None
        save_last_radio(radios[0].address)
        LAST_CONNECTION["dev"] = radios[0]
        return mc

    # Several radios: ask each one who it is.
    print(f"Found {len(radios)} radios. Reading their names...")
    known = []
    failures = []
    for dev in radios:
        how = notes.get(dev.address.upper(), "")
        if how == "advertising" and await windows_is_paired(dev) is False:
            label = (dev.name or dev.address).replace("MeshCore-", "")
            known.append((dev, {"name": f"{label} (not paired with this computer)",
                                "_unpaired": True}))
            continue
        tries = 1 if how == "paired-only" else 2
        mc, advice, details = await connect(dev, args, tries=tries, quiet=True)
        if mc is not None:
            known.append((dev, dict(mc.self_info)))
            await mc.disconnect()
            await asyncio.sleep(1)
        else:
            failures.append((advice, details))
    if not known:
        print("None of them answered.")
        report_failure(*failures[0])
        return None

    pick = None
    if want:
        hits = [k for k in known if name_matches(want, k[1], k[0])]
        if hits:
            pick = hits[0]
        else:
            print(f"None of them is {want}.")
    if pick is None and len(known) == 1:
        pick = known[0]
    if pick is None:
        last = read_last_radio()
        default = next((i for i, (dev, _) in enumerate(known, 1) if dev.address == last), 1)
        print("Radios:")
        for i, (dev, info) in enumerate(known, 1):
            mark = "   (used last time)" if dev.address == last else ""
            print(f"   {i}. {radio_text(info)}{mark}")
        answer = input(f"Number of the radio to use [{default}]: ").strip()
        try:
            pick = known[(int(answer) if answer else default) - 1]
        except (ValueError, IndexError):
            print("That number isn't on the list.")
            return None

    if pick[1].get("_unpaired"):
        ok, why = await pair_if_needed(pick[0], "advertising")
        if not ok:
            print(f"The radio wasn't paired: {why}. Start again to retry.")
            return None
    await asyncio.sleep(2)            # give Bluetooth a moment between connections
    mc, advice, details = await connect(pick[0], args)
    if mc is None:
        report_failure(advice, details)
        return None
    save_last_radio(pick[0].address)
    LAST_CONNECTION["dev"] = pick[0]
    return mc
