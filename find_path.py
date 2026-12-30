#!/usr/bin/env python3
"""
find_path.py - mesh-path's access to a CoreScope mesh analyzer: requests to its API, and
what its records show about who hears whom and how far a message got.

Designed by Jim Glover (KX0U) and written by Claude, Anthropic's AI. December 2026.
This file isn't run by itself. Keep it in the same folder as mesh-path.py. It never uses the
radio, and it uses the analyzer only with the key saved by mesh-path's /setup.
"""

# ======================= SETTINGS =======================
ANALYZER_DAYS = 7         # How many days back to look for a station's adverts and channel messages.
ANALYZER_PACKETS = 40     # The most of each to examine.
ANALYZER_MAX_PAGES = 30   # Pages of 500 channel messages to read looking for a station's.
ANALYZER_SPACING = 1.0    # Seconds between requests to the analyzer.
STALE_HOURS = 24          # A repeater the analyzer hasn't heard for this long is presumed off the air.
MESSAGE_TEXT = "Path test"    # What /find try sends.
# ========================================================

VERSION = "2.3"

import json
import math
import threading
import time
from collections import Counter

LOOKOUT = ANALYZER_URL = ANALYZER_KEY = ""       # the home repeater, and the analyzer
try:
    from path_store import setting
    LOOKOUT, ANALYZER_URL, ANALYZER_KEY = setting("home"), setting("analyzer"), setting("analyzer_key")
except ImportError:
    pass


# ------------------------------------------------------------------ helpers

def clean_hex(text):
    """Lower-case hex with commas/spaces removed, or None if it isn't hex."""
    t = text.strip().lower().replace(",", "").replace(" ", "")
    if t and all(c in "0123456789abcdef" for c in t) and len(t) % 2 == 0:
        return t
    return None


def miles_between(a, b):
    """Great-circle distance in miles between (lat, lon) pairs."""
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = (math.sin((la2 - la1) / 2) ** 2
         + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2)
    return 3958.8 * 2 * math.asin(min(1.0, math.sqrt(h)))


# ------------------------------------------------------------------ requests

_API_LAST = [0.0]
_API_TURN = threading.Lock()


def need_key():
    """The analyzer is used only with the user's own key, since its operators go by those."""
    if not ANALYZER_URL:
        raise RuntimeError("no analyzer is set up")
    if not ANALYZER_KEY:
        raise RuntimeError("it requires your own key, entered with /setup")


def _my_turn():
    """Wait until ANALYZER_SPACING has passed since the last request, whichever thread made it."""
    with _API_TURN:
        wait = ANALYZER_SPACING - (time.monotonic() - _API_LAST[0])
        if wait > 0:
            time.sleep(wait)
        _API_LAST[0] = time.monotonic()


def analyzer_api(path, params=None, timeout=60):
    """GET one of the analyzer's API addresses and return its decoded JSON. Raises
    RuntimeError with a plain reason if it can't. Every request goes through here, so they're
    always ANALYZER_SPACING apart, and a "slow down" answer is waited out."""
    from urllib.error import HTTPError, URLError
    from urllib.parse import urlencode
    from urllib.request import Request, urlopen
    need_key()
    q = dict(params or {})
    q["key"] = ANALYZER_KEY
    url = f"{ANALYZER_URL.rstrip('/')}{path}?{urlencode(q)}"
    raw = None
    for attempt in range(4):
        _my_turn()
        req = Request(url, headers={"User-Agent": f"mesh-path/{VERSION}", "Accept": "application/json"})
        try:
            with urlopen(req, timeout=timeout) as r:
                raw = r.read()
            break
        except HTTPError as e:
            if e.code in (429, 502, 503, 504) and attempt < 3:
                ra = e.headers.get("Retry-After") if e.headers else None
                time.sleep(min(int(ra), 120) if ra and ra.strip().isdigit() else 10 * (attempt + 1))
                continue
            ray = e.headers.get("CF-RAY") if e.headers else None
            if e.code == 403 and (ray or "cloudflare" in str(e.headers.get("Server", "")).lower()):
                raise RuntimeError("Cloudflare, which protects the analyzer, refused the request"
                                   + (f" (Ray ID {ray.split('-')[0]})" if ray else "")) from None
            hint = " (check the key with /setup)" if e.code in (401, 403) else ""
            raise RuntimeError(f"the analyzer answered {e.code} {e.reason}{hint}") from None
        except URLError as e:
            if attempt < 2:
                time.sleep(5)
                continue
            raise RuntimeError(f"the analyzer can't be reached ({e.reason})") from None
        except OSError as e:
            if attempt < 2:
                time.sleep(5)
                continue
            raise RuntimeError(f"the analyzer can't be reached ({e})") from None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        raise RuntimeError("the analyzer sent a web page instead of data, possibly a bot check") from None


def fetch_analyzer_graph():
    """The analyzer's map of links: a dict with 'nodes' and 'edges'."""
    data = analyzer_api("/api/analytics/neighbor-graph", {"min_count": 1, "min_score": 0})
    if not (isinstance(data, dict) and isinstance(data.get("nodes"), list) and isinstance(data.get("edges"), list)):
        raise RuntimeError("the analyzer's map of links wasn't in the expected form")
    return data


# ------------------------------------------------------------------ reading its records

RELAY_ROLES = ("repeater", "room", "room server", "room_server", "roomserver")


def _records(data, *keys):
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for k in keys + ("items", "results", "data"):
            if isinstance(data.get(k), list):
                return [x for x in data[k] if isinstance(x, dict)]
    return []


def _norm_name(s):
    return " ".join(str(s or "").casefold().replace("ø", "0").split())


def _decoded(p):
    d = p.get("decoded_json") if isinstance(p, dict) else None
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except ValueError:
            d = None
    return d if isinstance(d, dict) else {}


def _path_hops(v):
    """An observed path as lowercase hex hashes; [] = no hops; None = unreadable."""
    if isinstance(v, str):
        t = v.strip()
        if t.startswith("["):
            try:
                v = json.loads(t)
            except ValueError:
                return None
        elif not t:
            return []
        else:
            v = [x for x in t.replace(">", ",").split(",") if x.strip()]
    if not isinstance(v, list):
        return None
    out = []
    for x in v:
        if isinstance(x, dict):
            x = x.get("hash") or x.get("prefix")
        h = clean_hex(str(x)) if x is not None else None
        if h is None:
            return None
        out.append(h)
    return out


def _packet_time(p):
    t = p.get("first_seen") or p.get("timestamp") if isinstance(p, dict) else None
    if isinstance(t, (int, float)):
        return t / 1000 if t > 1e12 else float(t)
    if isinstance(t, str):
        try:
            from datetime import datetime
            return datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _is_flood(p):
    rt = p.get("route_type")
    if isinstance(rt, str):
        return "FLOOD" in rt.upper() or rt.strip() in ("0", "1")
    return rt in (0, 1)


def _sender(p):
    d = _decoded(p)
    s = d.get("sender") or d.get("senderName")
    if isinstance(s, str) and s.strip():
        return s.strip()
    t = d.get("text")
    return t.split(": ", 1)[0].strip() if isinstance(t, str) and ": " in t else None


def analyzer_hearers(pk, name, days=None, say=print):
    """Which repeaters the analyzer saw passing a node's flood packets on first: its
    adverts (found by key) and its channel messages (found by sender name).
    Returns a dict: counts of each, "hops" {path hash: {"adverts", "messages", "last"}},
    "pairs" (links seen in those packets' paths), "direct" (observers that heard it with
    no repeater between), "channels" and "problems"."""
    days = days or ANALYZER_DAYS
    out = {"adverts": 0, "zero": 0, "messages": 0, "hops": {}, "pairs": Counter(),
           "direct": {}, "channels": Counter(), "problems": [], "oldest": None, "read": 0}
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days * 86400))

    def tally(p, obs, kind):
        flood = _is_flood(p)
        t = _packet_time(p) or 0
        firsts, pairs = set(), set()
        for o in obs:
            hops = _path_hops(o.get("path_json", o.get("path")))
            if hops is None:
                continue
            if not hops:
                out["direct"].setdefault(str(o.get("observer_name") or "an observer"), []).append(o.get("snr"))
            elif flood:
                firsts.add(hops[0])
                pairs.update(zip(hops, hops[1:]))
        if kind == "adverts":
            out["adverts" if flood else "zero"] += 1
        else:
            out["messages"] += 1
        for h in firsts:
            r = out["hops"].setdefault(h, {"adverts": 0, "messages": 0, "last": 0})
            r[kind] += 1
            r["last"] = max(r["last"], t)
        for pr in pairs:
            out["pairs"][pr] += 1

    if pk:
        try:
            d = analyzer_api("/api/packets", {"type": 4, "node": pk, "since": since, "order": "desc",
                                              "limit": 200, "expand": "observations"})
            n = 0
            for p in _records(d, "packets"):
                if str(_decoded(p).get("pubKey") or "").lower() != pk.lower():
                    continue
                tally(p, p.get("observations") or [p], "adverts")
                n += 1
                if n >= ANALYZER_PACKETS:
                    break
        except RuntimeError as e:
            out["problems"].append(f"its adverts: {e}")

    if name:
        want, matches, off = _norm_name(name), [], 0
        try:
            for page in range(ANALYZER_MAX_PAGES):
                d = analyzer_api("/api/packets", {"type": 5, "since": since, "order": "desc",
                                                  "limit": 500, "offset": off})
                ps = _records(d, "packets")
                out["read"] += len(ps)
                for p in ps:
                    t = _packet_time(p)
                    if t and (out["oldest"] is None or t < out["oldest"]):
                        out["oldest"] = t
                    if _norm_name(_sender(p)) == want:
                        matches.append(p)
                if page and page % 4 == 0:
                    say(f"   (reading channel messages: {out['read']} so far, {len(matches)} from {name})")
                if len(ps) < 500 or len(matches) >= ANALYZER_PACKETS:
                    break
                off += len(ps)
            from urllib.parse import quote
            for p in matches[:ANALYZER_PACKETS]:
                obs = None
                h = p.get("hash")
                if h:
                    try:
                        d = analyzer_api(f"/api/packets/{quote(str(h))}", {"expand": "observations"})
                        inner = d.get("packet") if isinstance(d, dict) and isinstance(d.get("packet"), dict) else d
                        obs = _records(inner, "observations") or _records(d, "observations")
                    except RuntimeError:
                        obs = None
                tally(p, obs or [p], "messages")
                out["channels"][str(_decoded(p).get("channel") or "a channel")] += 1
        except RuntimeError as e:
            out["problems"].append(f"channel messages: {e}")
    return out


# ------------------------------------------------------------------ how far a message got
#
# Every repeater that relays a message sent along a path strips its own hash from the path,
# so the number of hops left in the copy an observer heard shows which repeater sent it. The
# ACK can appear there too (matched by its code), which proves the message arrived even when
# the ACK didn't make it back.

def _frame(raw_hex):
    """Route type, payload type, path hops and payload of a raw MeshCore frame, or None."""
    try:
        b = bytes.fromhex(str(raw_hex or "").strip())
    except ValueError:
        return None
    if len(b) < 2:
        return None
    route, ptype = b[0] & 3, (b[0] >> 2) & 0x0F
    i = 1 + (4 if route in (0, 3) else 0)
    if len(b) <= i:
        return None
    pl = b[i]
    i += 1
    size, n = (pl >> 6) + 1, pl & 0x3F
    if i + size * n > len(b):
        size, n = 1, pl
        if i + n > len(b):
            return None
    path = b[i:i + size * n]
    return {"route": route, "ptype": ptype, "payload": b[i + size * n:],
            "hops": [path[k * size:(k + 1) * size].hex() for k in range(n)]}


def _msg_hashes(p):
    """(dest, src) hash hex of a direct message packet, from its decoded fields or raw bytes."""
    d = _decoded(p)
    dest, src = d.get("destHash", d.get("dest_hash")), d.get("srcHash", d.get("src_hash"))
    if dest is not None and src is not None:
        f = (lambda v: f"{v:02x}" if isinstance(v, int) else str(v).lower())
        return f(dest), f(src)
    fr = _frame(p.get("raw_hex"))
    if fr and len(fr["payload"]) >= 2:
        return f"{fr['payload'][0]:02x}", f"{fr['payload'][1]:02x}"
    return None, None


def _ack_code(p):
    fr = _frame(p.get("raw_hex"))
    if not fr:
        return None
    pay = fr["payload"]
    if fr["ptype"] == 3 and len(pay) >= 4:
        return pay[:4].hex()
    if fr["ptype"] == 10 and len(pay) >= 5 and pay[0] & 0x0F == 3:
        return pay[1:5].hex()
    return None


def _packets_between(ptype, t0, t1):
    out, off = [], 0
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
    for _ in range(10):
        d = analyzer_api("/api/packets", {"type": ptype, "since": iso(t0), "until": iso(t1),
                                          "order": "asc", "limit": 500, "offset": off,
                                          "expand": "observations"})
        page = _records(d, "packets")
        out += page
        if len(page) < 500:
            break
        off += len(page)
    return out


def analyzer_message_check(tries, me_pk, them_pk):
    """What the analyzer's observers heard of the test messages and their acknowledgements.
    tries: [{"sent", "code", "path" (hops), "hs"}]. Fills each try's "heard" (the numbers
    of hops left in the copies observers heard) and "ack_seen". Returns "" or a problem."""
    if not tries:
        return ""
    for t in tries:
        t["heard"], t["ack_seen"], t["ack_by"] = set(), False, []
    t0, t1 = min(t["sent"] for t in tries) - 120, max(t["sent"] for t in tries) + 300
    try:
        msgs = _packets_between(2, t0, t1)
        acks = _packets_between(3, t0, t1) + _packets_between(10, t0, t1)
    except RuntimeError as e:
        return str(e)
    for p in msgs:
        dest, src = _msg_hashes(p)
        if _is_flood(p) or not dest or not src or dest[:2] != them_pk[:2] or src[:2] != me_pk[:2]:
            continue
        obs = p.get("observations") or [p]
        paths = [x for x in (_path_hops(o.get("path_json", o.get("path"))) for o in obs) if x is not None]
        when = _packet_time(p) or 0

        def fits(t):
            hs = t["hs"]
            mine = [h[:2 * hs].lower() for h in t["path"]]
            return all(len(x) <= len(mine) and [h[:2 * hs] for h in x] == mine[len(mine) - len(x):]
                       for x in paths)
        cands = [t for t in tries if fits(t) and t["sent"] - 30 <= when]
        if not cands:
            continue
        t = min(cands, key=lambda t: abs(when - t["sent"] - 2))
        t["heard"].update(len(x) for x in paths)
    by_code = {t["code"]: t for t in tries}
    for p in acks:
        t = by_code.get(_ack_code(p))
        if t is not None:
            t["ack_seen"] = True
            for o in p.get("observations") or [p]:
                n = str(o.get("observer_name") or "an observer")
                if n not in t["ack_by"]:
                    t["ack_by"].append(n)
    return ""


def path_stats(hops, tries, watch=None):
    """Sum up one path's tries: acknowledged, delivered (acknowledged, or its
    acknowledgement seen by an observer), how often each repeater was heard passing a
    message on, and a rough pass rate for each link (counting only what observers heard,
    so a link next to a seldom-heard repeater looks worse than it is)."""
    n = len(hops)
    st = {"tries": len(tries), "acked": 0, "delivered": 0, "heard": [0] * (n + 1),
          "sure": [0] * (n + 2), "passed": [0] * (n + 2), "furthest": Counter(), "known": False}
    for t in tries:
        if watch is not None and t["code"] in watch.codes:
            t["acked"] = True
        heard = t.get("heard") or set()
        st["known"] |= bool(heard) or t.get("ack_seen", False)
        delivered = t["acked"] or t.get("ack_seen", False)
        st["acked"] += t["acked"]
        st["delivered"] += delivered
        sent_by = [True] + [(n - i) in heard for i in range(1, n + 1)]      # 0 = you
        for i in range(1, n + 1):
            st["heard"][i] += sent_by[i]
        last = max([i for i in range(n + 1) if sent_by[i]] + [n + 1 if delivered else 0])
        st["furthest"][last] += 1
        for j in range(n + 1):                  # link j: node j -> node j+1 (n+1 = the companion)
            later = delivered or any(sent_by[k] for k in range(j + 1, n + 1))
            if sent_by[j] or later:
                st["sure"][j] += 1
                st["passed"][j] += later
        if delivered:                           # the acknowledgement's trip back
            st["sure"][n + 1] += 1
            st["passed"][n + 1] += t["acked"]
    return st
