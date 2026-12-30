#!/usr/bin/env python3
"""
mesh-path.py - A terminal client for MeshCore companion radios, with path discovery and
management: channels, private messages, contacts, radio settings, repeaters and room servers,
and the paths that messages take.

Designed by Jim Glover (KX0U) and written by Claude, Anthropic's AI. December 2026.

    python mesh-path.py

The first run asks a few questions. Text goes to the conversation at the prompt, and commands
start with /. /help lists them, and /help and a command's name documents that one.
"mesh-path User Guide.pdf" covers everything.

A companion radio accepts one client at a time, so no other app can use it while this runs.
Messages read here are gone from the radio's queue; /history has them.

Keep these in the same folder, all from the same version: station.py, remote.py, sharing.py,
finder.py, listen.py, path_store.py, paths.py, path_test.py and find_path.py.
Requires:  python -m pip install --upgrade meshcore prompt_toolkit
"""

# ======================= SETTINGS =======================
# (/setup and other commands set everything that's meant to be changed.)
HEARD_WAIT_SECONDS = 30    # "Heard by" is complete after this long with nothing new.
RECONNECT_SECONDS = 30     # If the connection to the radio drops, try this often.
CHECK_MINUTES = 5          # If the radio has been silent this long, check it's still there.
SAVE_MINUTES = 5           # How often to save what listening has learned.
SET_FRESH_HOURS = 24       # /set with no number: use a proven path if it worked this recently.
ACK_WAIT_FACTOR = 1.2      # Wait for each acknowledgement this many times the radio's estimate.
LATE_ACK_SECONDS = 10      # After the last try, how much longer to wait before giving up.
ANALYZER_WAITS = (90, 240) # After a private message that wasn't flooded, ask the analyzer how it
                           # came after this many seconds, and once more this much later if it
                           # didn't have it yet.
COUNTDOWN_AT = 30          # Show how much room is left in a message when it's down to this.
SOUND_GAP_SECONDS = 2      # Messages closer together than this share one sound.
ADVERT_CHECK_SECONDS = 60  # How often to see if a timed advert is due.
# The defaults. Commands such as /tries, /volume and /setup change them, and the changes are
# saved in mesh_settings.json.
DEFAULTS = {"tries": 10, "switch": 4, "floodtries": 3, "muted": [], "sound": "on", "volume": 50,
            "flood": [],   # who /set flood was used for
            "own": {},     # key -> the delivery settings that differ for that contact
            "floodafter": 0, "setup": False, "home": "", "start_in": "", "person": "",
            "analyzer": "", "analyzer_key": "", "trusted": [], "advert_zero": 0, "advert_flood": 0,
            "advert_last": {}, "presets": {}, "radio_was": {}}
# The delivery settings, which can differ by contact: the lowest and highest, and how they read.
DELIVERY = {"tries": (1, 30, "Tries when a path is known"),
            "switch": (1, 30, "Tries on the set path before rotating to other good paths"),
            "floodtries": (1, 10, "Floods when no path is known"),
            "floodafter": (0, 10, "Floods after all paths fail")}
# ===============================================================================

VERSION = "2.4"

import argparse
import asyncio
import contextlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import warnings
import wave
from collections import Counter
from types import SimpleNamespace

try:
    import winsound
except ImportError:            # not Windows
    winsound = None

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
try:
    import finder as fd
    import listen as ln
    import path_store as ps
    import path_test as pt
    import paths as pl
    import remote as rm
    import sharing as sh
    import station as st
except ImportError as e:
    print("mesh-path.py needs these files in the same folder, all from the same version:")
    print("   station.py, remote.py, sharing.py, finder.py, listen.py, path_store.py, paths.py, path_test.py, find_path.py")
    print(f"   ({e})")
    sys.exit(1)

try:
    from prompt_toolkit import PromptSession
    from prompt_toolkit.completion import Completer, Completion
    from prompt_toolkit.enums import DEFAULT_BUFFER
    from prompt_toolkit.filters import Condition, has_focus
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.key_binding.bindings.named_commands import get_by_name
    from prompt_toolkit.keys import Keys
    from prompt_toolkit.lexers import Lexer
    from prompt_toolkit.patch_stdout import patch_stdout
except ImportError:
    PromptSession = None
    Lexer = Completer = object

EventType = pt.EventType
SETTINGS_FILE = os.path.join(HERE, "mesh_settings.json")
HISTORY_FILE = os.path.join(HERE, "mesh_messages.jsonl")
NOTES_FILE = os.path.join(HERE, "RELEASE_NOTES.txt")
FIND_TRIES = 3             # /find try: tries along each path
FIND_REPORT_SECONDS = 75   # ...and how long to give the analyzer's observers to report
CHANNEL_MAX = 160          # a channel message, counting your radio's name, a colon and a space
DIRECT_MAX = 158           # a private message (MeshCore's 160, less 2 it needs from try 5 on)
pl.CMD, pl.ALL = "/", "/paths all"

# ------------------------------------------------------------------ help: like man pages
# command: (what to type, one line about it, everything else)

HELP = {
    "to": ("/to NAME", "switch to a person, channel, room or repeater", """
Everything after /to is the name, so spaces need nothing special. Capitals don't matter,
and any part of a name is enough if only one contact matches. If several match, they're listed
and nothing changes.
   /to Sam Smith     private messages with Sam
   /to sam           the same, if no other contact's name contains "sam"
   /to #hamchat      the #hamchat channel
   /to Public        the Public channel
   /to               show the current conversation and the radio's channels
If the radio lacks a # channel, mesh-path offers to add it.
Switching to a person also makes the path commands (/paths, /set, /post...) apply to them.
A room server or a repeater requires /login first. In a room, text is posted there. At a
repeater, it's sent as admin commands.

Message length: 158 bytes to a person. On a channel, 158 less the length of your radio's name,
which is sent along with it. Characters outside ASCII take 2 to 4 bytes each, and some emoji
take more. The prompt counts down the last 30 bytes, as in "(12 left)", and input stops at the
limit. If pasted text is too long, the excess is shown in red and Enter won't send it."""),
    "dm": ("/dm NAME: TEXT", "send one private message without switching", """
The colon ends the name. Without one, the first word is the name.
   /dm Sam Smith: see you at 7     a name with a space needs the colon
   /dm sam see you at 7            one word is enough if it identifies the contact
   /dm sam meet at 7:30            also valid: no contact is called "sam meet at 7"
If the colon is missing after a name with a space, or if several contacts match, nothing is
sent and the reason is shown.
Only the message counts toward the length limit. See /help to for the limits, and /help tries
for how it's delivered."""),
    "kill": ("/kill", "cancel the private message being sent", """
It cancels the remaining tries. Messages queued behind it then go out in turn. A try already
transmitted can't be recalled, so the message may still be delivered. The tries completed so
far count toward the path's record. The one in progress doesn't. During /find try, it abandons
the current path and moves to the next. During /accept, it ends the test and leaves your path
unchanged. /login and /find have their own: /login stop and /find stop."""),
    "history": ("/history [NAME, all or *] [N]", "show logged messages, or search them with | grep", """
   /history              the last 20 in this conversation
   /history 50           the last 50
   /history sam          the last 20 with Sam; add a number for more
   /history #hamchat 100
   /history all          the last 20 across all conversations
   /history *            everything, in all conversations
Every message sent or received while mesh-path runs is logged in mesh_messages.jsonl, and none
is ever discarded.

To search, append | grep and a pattern. The grep is built in, so it behaves identically on
Windows, Linux and macOS:
   /history | grep antenna            this conversation
   /history sam | grep antenna        messages with Sam
   /history all | grep antenna        all conversations, the last 20 matches
   /history * | grep antenna          all conversations, every match
   /history 100 | grep antenna        up to 100 matches
   /history | grep -v antenna         lines that don't match
   /history | grep antenna | grep -v tower    one term without the other
   /history | grep -C 2 antenna       2 messages of context around each match, from the same
                                      conversation, with the matches marked >
Every search covers the full log. Each line is matched as /history shows it, including its
date, name and delivery result: | grep "Dec 24" or | grep "Not delivered". (The 5th is "Jan
05".) Case is ignored.

Patterns are Python regular expressions, which closely resemble grep -P:
   | grep tower|mast          either term
   | grep "\\b73\\b"            73 as a whole word, not within 7300
   | grep ^Dec 2[45]          December 24 or 25
   | grep (?-i:SWR)           case-sensitive
Quotes are needed only for a pattern that contains a | with spaces around it, or that starts or
ends with a space. To match one of . * + ? ( ) [ ] { } ^ $ | \\ itself, precede it with \\,
as in | grep C\\+\\+"""),
    "mute": ("/mute [#CHANNEL]", "hide a channel, or list the hidden ones", """
   /mute #wardriving     hide that channel
   /mute                 list the hidden channels
Its messages are still logged, and still used for learning paths. /unmute restores it. The
setting persists across restarts. The current channel and private messages are always shown."""),
    "unmute": ("/unmute #CHANNEL", "restore a hidden channel", ""),
    "sound": ("/sound [on|off|dm]", "select which messages play a sound", """
   /sound          show the setting, and play both sounds
   /sound on       private messages (two rising notes) and the current channel (one lower note)
   /sound dm       private messages only
   /sound off      none
A mention of your radio's name plays the private message sound, whatever the conversation,
unless the channel is muted. Messages that arrive within 2 seconds of each other share one
sound. The setting persists across restarts. /volume sets the level."""),
    "volume": ("/volume [0 to 100]", "set the sound level", """
   /volume         show the setting
   /volume 30      set the level, and play a sample
   /volume 0       silent
The default is 50. The level is relative to the system volume, and persists across restarts.
On a computer without a sound player, the terminal's own beep is used, and only 0 affects it."""),
    "contacts": ("/contacts [KIND] [TEXT]", "list contacts", """
   /contacts              people
   /contacts smi          names containing "smi"
   /contacts repeaters    or rooms, sensors, favorites or all; add TEXT to narrow the list
Lists by kind also show the start of each key, which is a repeater's ID."""),
    "add-contact": ("/add-contact NAME KEY", "add a contact by key, link or repeater ID", """
   /add-contact Bob Jones 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef
The last item is the public key, 64 hex digits. Everything before it is the name, up to 31
bytes, and spaces need nothing special. For a repeater, room or sensor, add that word after
the key.
   /add-contact meshcore://...    a link from a phone app, for any kind of contact
   /add-contact e5f6              a repeater, by ID or name, if the analyzer has a record of it
A key or name that's already in the contacts is reported, and nothing changes.
Private messages require each station to have the other as a contact. Until then, the other
radio can't decrypt or acknowledge yours.
A new contact has no path, so the first message goes by flood unless you /set one."""),
    "my-contact-info": ("/my-contact-info", "produce the line and link for your own contact", """
The line is a complete /add-contact command with your radio's name and public key, and is
copied to the clipboard if possible. Another mesh-path user pastes it in to add you. The link
is for a phone app. A public key isn't secret: your radio's adverts contain it. mesh-path
would take the line as a command, so to send it as a message, leave off the leading / and tell
the recipient to restore it."""),
    "tries": ("/tries [all] [N]", "set the maximum tries when a path is known", """
   /tries            show the setting, and any contacts that differ
   /tries 15         for the contact that path commands apply to
   /tries all 15     for all contacts, now and later. It replaces any set separately.
The default is 10. /target selects a contact without changing the conversation. A message uses
the settings in effect when its first try goes out.

The set path gets the first tries (see /help switch). The rest rotate among your other paths
marked good, and the radio's set path is restored afterward. With no other good paths, every
try uses the set path. Each try adds to the record that /paths shows. If the radio has no path
to the contact, the best proven path on the list is used. If the list has none, the message
goes by flood, and /floodtries applies instead. See also /help floodafter. The wait after each
try is 1.2 times the radio's own timeout estimate, and after the last one, another 10 seconds."""),
    "switch": ("/switch [all] [N]", "set the tries before rotating to other good paths", """
   /switch           show the setting, and any contacts that differ
   /switch 6         for the contact that path commands apply to
   /switch all 6     for all contacts, now and later. It replaces any set separately.
The set path gets this many tries, 4 by default, before the rest rotate. See /help tries. To
prevent rotation, set it as high as /tries."""),
    "floodtries": ("/floodtries [all] [N]", "set the maximum floods when no path is known", """
   /floodtries           show the setting, and any contacts that differ
   /floodtries 1         for the contact that path commands apply to
   /floodtries all 1     for all contacts, now and later. It replaces any set separately.
The default is 3. Every repeater that hears a flood relays it, so this is kept low. It applies
only when neither the radio nor the list has a proven path to the contact. When a flood is
acknowledged, the radio normally learns a path, which is added to the list. To flood
deliberately, see /set flood. To flood after paths fail, see /help floodafter."""),
    "floodafter": ("/floodafter [all] [N]", "set the maximum floods after all paths fail", """
   /floodafter           show the setting, and any contacts that differ
   /floodafter 2         for the contact that path commands apply to
   /floodafter all 2     for all contacts, now and later. It replaces any set separately.
The default is 0, or never. With 2, a message that isn't acknowledged along any path is then
flooded up to 2 times. The radio's set path is restored afterward. If a flood is acknowledged,
the path it took is added to the list, and its number is shown for use with /set."""),
    "paths": ("/paths [NAME] [all]", "list paths in both directions", """
   /paths           for the contact that path commands apply to
   /paths bob       for another contact
   /paths all       include retired paths, and every unproven one
A path keeps its number permanently. Statuses:
   heard       seen in received packets, the mirror of such a path, or suggested. Unproven. One
               seen only once is dropped after a week if nothing was done with it.
   candidate   acknowledged at least once, or seen in at least 3 packets
   good        approved with /good: used when the set path fails
   retired     withdrawn with /retire: not used, but kept on record
Percentages are the share of tries that were acknowledged, so they reflect both directions.
Sightings prove only their own direction and are counted separately. Ranking favors recent
results: a try counts half as much for each day of age.

A path learned from a contact to you adds its mirror to your paths to them, as heard. Some
links work in only one direction, so a mirror isn't used until you /set it or it's proven.
/retire keeps an unwanted one from returning.

A "?" in a path, such as 9b?, is a repeater that can't be identified: the sender's radio
recorded only the start of its ID, and several repeaters, or none known, share it. Such a path
isn't listed. The remedy is at the sender's end: a path hash size of 2 bytes.

A flooded message shows the path it took. One sent along a path doesn't, so mesh-path asks the
analyzer, if you have a key, 90 seconds after a listed contact's message and again 4 minutes
later if needed. A path reported as "probably" is one whose first repeater wasn't observed,
but only one known repeater fits. /status shows the analyzer's last response."""),
    "find": ("/find [NAME] [through ID]", "plan new paths (also /find try, /find add and /find stop)", """
   /find                       for the contact that path commands apply to
   /find sam                   for Sam, by way of the repeaters that hear Sam
   /find sam through e5f6      only by way of e5f6, or a repeater's name
   /find sam through c3d4,e5f6 ending with those two, in that order
It runs in the background for a minute or two and transmits nothing. It combines the
analyzer's record of recent flooded packets with what your radio has received, and accounts
for the direction in which each link has been seen. Links not seen for 7 days are left out, as
are retired paths and repeaters the analyzer hasn't heard for 24 hours. Results are lettered:
   /find try          send "Path test" along the paths from you to them, best first, up to 3
                      tries each, ending at the first ACK. The contact sees the messages.
   /find try B        only that one, or several: /find try A C
   /kill              abandon the path being tried, and go on to the next
   /find stop         end the run after the path being tried
   /find add B        add it to the list without trying it. To suggest one of theirs, use
                      /find add and its letter, then /post and its number.
Paths that are tried are added to the list, and the radio's set path is restored afterward.
/find never sets a path; that's /set. Your own messages take their turn between paths. The
percentages are estimates for ranking, not measured delivery rates. The ACK returns along
their path to you, so if that one fails, every path here appears to fail. When none is
acknowledged, the analyzer is asked how far the tries got. For a repeater, give its name or
ID: /find e5f6. /find try then sends traces instead of messages, which test both directions
and show the signal at every hop. See /help trace."""),
    "node": ("/node NAME or ID", "look up a node in the analyzer", """
   /node hilltop     every node with "hilltop" in its name
   /node a1b2        every node whose ID starts with a1b2
It shows each one's ID, when it was last heard and first seen, and its distance from your home
repeater. If a repeater on your path list appears to have been replaced, it says so."""),
    "show": ("/show N", "show one path in detail", """
Its repeaters by name, its results by period, where unacknowledged tries were last heard, and
how it does with each path in use the other way."""),
    "set": ("/set [N, NAME or flood]", "set or clear the radio's stored path", """
   /set 3       path 3 for the contact that path commands apply to. If 3 is one of their paths
                to you, its mirror is set.
   /set         the best path that has worked in the last 24 hours, or failing that, the one
                seen most often and most recently in received packets
   /set bob     the same, for Bob
   /set flood   clear the radio's path. Messages then go by flood, even if the list has
                paths, until the radio learns a path or you /set one.
It changes only your end. /post suggests a path for theirs."""),
    "add": ("/add [NAME:] PATH [NOTE]", "add a path from you to a contact", """
   /add a1b2,c3d4,e5f6                 for the contact that path commands apply to
   /add a1b2,c3d4,e5f6 new repeater    the same, with a note
   /add Bob Jones: a1b2,4b5c           for another contact; the colon ends the name
List the repeaters starting from your side, and leave out the contact's own node.
Adding a path doesn't set it. For another contact, use /target first, then /set.
/addfrom adds one in the other direction. /remove deletes one."""),
    "addfrom": ("/addfrom [NAME:] PATH [NOTE]", "add a path from a contact to you", """
   /addfrom e5f6,c3d4,a1b2
   /addfrom Bob Jones: 4b5c,a1b2
List the repeaters starting from their side. See /help add."""),
    "note": ("/note N TEXT", "annotate a path", """
   /note 3 best at night
   /note 3            clear the note"""),
    "good": ("/good N", "approve a path for use when the set path fails", """
See /help tries for how good paths are used, and /help paths for the statuses."""),
    "candidate": ("/candidate N", "return a path to candidate status", ""),
    "retire": ("/retire N", "withdraw a path, but keep its record", """
Its record prevents it from returning as a new discovery. /good or /candidate restores it. To
delete a path instead, see /help remove."""),
    "remove": ("/remove N", "delete a path", """
Its number isn't used again. If it was tried, the results are kept, and count again if the
path is added back. The path your radio has set can't be removed: /set another first, or /set
flood. A path learned from received packets returns if it's seen again, and so does its
mirror. /retire prevents that."""),
    "copy": ("/copy N", "copy a path to the clipboard", ""),
    "rename": ("/rename OLD NEW", "replace a repeater's ID in every path", """
   /rename a1b2 5e6f
Use it when a repeater has been replaced. Earlier results still count for the changed paths.
The radio keeps the old path until you /set the new one."""),
    "heard": ("/heard [NAME]", "report paths and repeaters heard for a station", """
The paths their packets took to you, the repeaters that hear them, and paths planned from the
links your radio has learned."""),
    "target": ("/target NAME", "select the contact that path commands apply to", """
It doesn't change the conversation. The target can be a repeater, for /paths, /add, /set,
/find and /trace. The target's packets are also shown as they arrive. /to with a person's name
does this too."""),
    "monitor": ("/monitor [NAME]", "show every copy of every packet from a station", """
   /monitor sam    show each copy of each of Sam's packets, with its path
   /monitor off    stop
It doesn't change the contact that path commands apply to."""),
    "who": ("/who", "list every station with a recorded path", ""),
    "map": ("/map", "report the links learned", """
The links, the repeaters your radio hears directly, and the repeaters that hear you."""),
    "compare": ("/compare", "compare the learned links with the analyzer's", ""),
    "all": ("/all", "toggle display of every packet received", ""),
    "status": ("/status [REPEATER]", "show the state of mesh-path, or of a repeater", """
   /status              the connection, the conversation and the settings
   /status hilltop      ask a repeater or room server for its battery, noise floor and packet
                        counts. Most require /login first."""),
    "clear": ("/clear", "clear the screen (Ctrl+L)", """
The history is unaffected: /history still shows everything."""),
    "version": ("/version [all]", "show the version and its release notes", """
   /version all      the release notes for every version
The same notes are in RELEASE_NOTES.txt."""),
    "help": ("/help [COMMAND]", "list commands, or document one", """
   /help dm"""),
    "quit": ("/quit", "save and exit (Ctrl+C)", """
Private messages still waiting to be sent are not sent, and are listed."""),
}
HELP.update(st.HELP)
HELP.update(rm.HELP)
HELP.update(sh.HELP)
GROUPS = (("Messaging", "to dm kill history sound volume mute unmute tries switch floodtries floodafter"),
          (st.GROUPS[1][0], "contacts add-contact my-contact-info " + st.GROUPS[1][1]),
          ("Paths", "paths find show set post accept trust add addfrom note good candidate retire remove copy rename"),
          ("Listening", "heard companions who target monitor node map compare all"),
          *rm.GROUPS, st.GROUPS[0],
          ("Program", "status clear setup version help quit"))
ALIASES = {"exit": "quit", "q": "quit", "h": "help", "?": "help", "man": "help", "p": "paths",
           "msg": "dm", "send": "post", "add-from": "addfrom", "addcontact": "add-contact",
           "mycontactinfo": "my-contact-info", "my-info": "my-contact-info", "retired": "retire", "delete": "remove", "nodes": "node",
           "neighbours": "neighbors", "advertise": "advert", "share": "share-contact", "info": "contact",
           "autoadd": "auto-add", "addchannel": "add-channel", "removecontact": "remove-contact", "restart": "reboot",
           "cls": "clear", "vol": "volume", "abort": "kill", "cancel": "kill"}


def help_text(topic=""):
    topic = ALIASES.get(topic.strip().lower().lstrip("/"), topic.strip().lower().lstrip("/"))
    if topic:
        if topic not in HELP:
            return f"Unknown command: /{topic}. /help lists the commands."
        use, line, more = HELP[topic]
        return f"{use}\n   {line[0].upper()}{line[1:]}." + (f"\n{more.rstrip()}" if more else "")
    wide = max(len(HELP[n][0]) for _t, names in GROUPS for n in names.split())
    out = ["Text goes to the conversation at the prompt. Commands start with /. Capitals mark values to",
           "supply, and brackets mark optional parts."]
    for title, names in GROUPS:
        out.append(f"\n{title}")
        out += [f"   {HELP[n][0]:<{wide}}  {HELP[n][1][0].upper()}{HELP[n][1][1:]}" for n in names.split()]
    out.append("\n/help and a command's name documents that command in full, as in /help dm\n"
               "Tab completes the names of commands, contacts, channels and presets.")
    return "\n".join(out)


# ------------------------------------------------------------------ small things

CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def size(text):
    return len(text.encode("utf-8", "replace"))


def cut_at(text, limit):
    """Where in the text the part that doesn't fit begins."""
    n = 0
    for i, ch in enumerate(text):
        n += size(ch)
        if n > limit:
            return i
    return len(text)


def check_size(text, limit, where):
    over = size(text) - limit
    if over > 0:
        raise Problem(f"Not sent. It's {over} byte{'s' if over > 1 else ''} too long for {where}. (The up arrow recalls it.)\n"
                      f"The excess: {text[cut_at(text, limit):]}")


# ------------------------------------------------------------------ /history ... | grep

ONLY_GREP = "Only grep can follow a | here. See /help history."
# grep's names for kinds of characters, which Python doesn't know
POSIX = {"alpha": "a-zA-Z", "digit": "0-9", "alnum": "a-zA-Z0-9", "upper": "A-Z", "lower": "a-z", "space": r"\s",
         "blank": r" \t", "punct": re.escape("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~"), "xdigit": "0-9a-fA-F", "word": r"\w"}


def split_grep(rest):
    """What follows /history, taken apart: (what's before the first "| grep", [(pattern,
    whether it's the lines without it that are wanted)], lines to show around each match)."""
    pipe = re.compile(r"\|\s*grep(?=\s|$)", re.I)
    m = pipe.search(rest)
    if not m:
        return rest.strip(), [], 0
    before, greps, around = rest[:m.start()].strip(), [], 0
    while m:
        rest, without = rest[m.end():].strip(), False
        while True:                        # -v, -C 2, -iv and so on
            o = re.match(r"-([a-zA-Z]+)(?=[\s\d]|$)\s*", rest)
            if not o:
                break
            rest = rest[o.end():]
            for x in o.group(1):
                if x == "v":
                    without = True
                elif x == "C":
                    n = re.match(r"(\d+)(?:\s+|$)", rest)
                    if not n or not o.group(1).endswith("C"):
                        raise Problem("-C needs a number of messages, as in: | grep -C 2 antenna")
                    around, rest = int(n.group(1)), rest[n.end():]
                elif x not in "iEP":       # it does what these ask for anyway
                    raise Problem(f"This grep supports -v, -i and -C, but not -{x}. See /help history.")
        if re.match(r"--\s", rest):        # nothing after this is an option
            rest = rest[2:].strip()
        q = re.match(r"""(["'])(.*?)\1\s*(?=\||$)""", rest)
        if q:
            what, rest = q.group(2), rest[q.end():]
        else:                              # up to a | that starts another command
            end = re.search(r"\s\|\s|\|\s*grep(?=\s|$)", rest, re.I)
            what, rest = (rest[:end.start()].strip(), rest[end.start():].strip()) if end else (rest, "")
            if not what:
                raise Problem("grep needs a pattern, as in: /history | grep antenna")
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                greps.append((re.compile(re.sub(r"\[:(\w+):\]", lambda k: POSIX.get(k.group(1), k.group(0)), what), re.I),
                              without))
        except re.error as e:
            raise Problem(f"'{what}' isn't a valid regular expression: {e}.\n"
                          "To match one of . * + ? ( ) [ ] { } ^ $ | \\ itself, precede it with \\.") from None
        m = pipe.match(rest)
        if rest and not m:
            raise Problem(ONLY_GREP + "\nTo match either of two terms, omit the spaces: | grep tower|mast")
    return before, greps, around


def with_nearby(talks, picked, around):
    """The matches in groups, each with the messages around it in the same conversation.
    talks: the row numbers of each conversation, in order."""
    groups = []
    for rows in talks:
        group, until = None, -1            # until: the last one already in a group
        for k in (k for k, i in enumerate(rows) if i in picked):
            start = max(k - around, until + 1)
            if group is None or start > until + 1:
                group = []
                groups.append(group)
            until = max(until, min(k + around, len(rows) - 1))
            group += rows[start:until + 1]
    return sorted(groups, key=lambda g: g[-1])


class Finish(Completer):
    """Finishes command, contact and channel names when Tab is pressed."""
    PEOPLE = {"to", "dm", "history", "paths", "target", "find", "heard", "monitor", "set", "add", "addfrom"}
    ANYONE = {"contact", "remove-contact", "favorite", "share-contact"}
    REPEATERS = {"login", "logout", "neighbors", "cmd", "status"}
    CHANNELS = {"to", "history", "mute", "unmute", "remove-channel", "share-channel"}
    WORDS = {"radio": lambda a: [p[0] for p in a.presets()] + ["presets", "undo", "save"], "sound": lambda a: ["on", "off", "dm"],
             "advert": lambda a: ["zero", "flood"], "position": lambda a: ["show", "hide"],
             "auto-add": lambda a: ["on", "off", "people", "repeaters", "rooms", "sensors"],
             "help": lambda a: list(HELP), "history": lambda a: ["all", "*"], "find": lambda a: ["try", "stop", "add"], "set": lambda a: ["flood"],
             "contacts": lambda a: ["repeaters", "rooms", "sensors", "favorites", "all"],
             **{c: lambda a: ["all"] for c in DELIVERY}}

    def __init__(self, app):
        self.app = app

    def get_completions(self, document, _event):
        text = document.text_before_cursor
        if self.app.question:
            return
        at = re.search(r"(?:^|\s)@([^@\[\]\n]*)$", text)
        if at and (not text.startswith("/") or ALIASES.get(text[1:].split()[0].lower(), text[1:].split()[0].lower()) == "dm"):
            q = at.group(1).lower()            # a mention: letters from anywhere in the name will do
            names = self.app.mention_names()
            starts = [n for n in names if n.lower().startswith(q)]
            for n in (names if not q else dict.fromkeys(starts + [n for n in names if q in n.lower()])):
                yield Completion(f"@[{n}] ", start_position=-len(at.group(1)) - 1, display=n)
            return
        if not text.startswith("/"):
            return
        cmd, space, rest = text[1:].partition(" ")
        if not space:
            for n in HELP:
                if n.startswith(cmd.lower()):
                    yield Completion("/" + n + " ", start_position=-len(text), display="/" + n, display_meta=HELP[n][1])
            return
        cmd = ALIASES.get(cmd.lower(), cmd.lower())
        kinds = ((1, 2) if cmd in ("target", "paths", "find", "add", "addfrom") else (1, 3, 2) if cmd == "to" else (1, 3)) \
            if cmd in self.PEOPLE else (1, 2, 3, 4) if cmd in self.ANYONE else (2, 3) if cmd in self.REPEATERS else ()
        names = [f(self.app) for c, f in self.WORDS.items() if c == cmd]
        names = [x for y in names for x in y]
        if cmd in self.CHANNELS:
            names += list(self.app.channels)
        names += sorted({c["adv_name"] for c in self.app.contacts.values() if c.get("type") in kinds and c.get("adv_name")},
                        key=str.lower)
        q = rest.lower()
        colon = ": " if cmd in ("dm", "cmd", "add", "addfrom") else ""
        starts = [n for n in names if n.lower().startswith(q)]
        for n in dict.fromkeys(starts + [n for n in names if q and q in n.lower()]):
            yield Completion(n + colon, start_position=-len(rest), display=n)


class RedOverflow(Lexer):
    """Shows the part of what's typed that won't fit in a message in red."""

    def __init__(self, app):
        self.app = app

    def lex_document(self, document):
        text, lines = document.text, document.lines
        cut = self.app.overflow(text)

        def one(n):
            if n >= len(lines):
                return []
            begins = sum(len(x) + 1 for x in lines[:n])
            k = len(lines[n]) if cut is None else max(0, min(len(lines[n]), cut - begins))
            return [("", lines[n][:k]), ("fg:ansired bold underline", lines[n][k:])]
        return one


def quoted(text):
    return f'"{text if len(text) <= 24 else text[:22].rstrip() + "..."}"'


def chime(notes, volume):
    """A short sound as a WAV file in memory. notes: [(pitch in Hz, seconds)]."""
    rate = 22050
    data = bytearray(2 * int(rate * 0.12))         # a little silence: some speakers miss the start
    for pitch, secs in notes:
        n = int(rate * secs)
        for i in range(n):
            t = i / rate
            fade = min(1.0, t / 0.008) * math.exp(-5 * t / secs) * min(1.0, (n - i) / (0.01 * rate))
            v = math.sin(2 * math.pi * pitch * t) + 0.25 * math.sin(4 * math.pi * pitch * t)
            data += int(32767 * 0.75 * volume / 100 * fade * v).to_bytes(2, "little", signed=True)
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(data))
    return out.getvalue()


class Sounds:
    """Plays the alerts in the background, so nothing waits for them."""
    NOTES = {"dm": [(784, 0.16), (1175, 0.45)], "channel": [(523, 0.4)]}

    def __init__(self):
        self.made = {}
        self.volume = DEFAULTS["volume"]
        self.last, self.kind = 0.0, ""

    def play(self, *kinds):
        threading.Thread(target=self._play, args=(kinds,), daemon=True).start()

    def _play(self, kinds):
        volume = self.volume
        if not volume:
            return
        try:
            for i, k in enumerate(kinds):
                if i:
                    time.sleep(0.5)
                sound = self.made.get((k, volume))
                if sound is None:
                    sound = self.made[(k, volume)] = chime(self.NOTES[k], volume)
                if winsound is None:
                    if not self._play_elsewhere(sound):
                        sys.__stdout__.write("\a")          # the terminal's own beep
                        sys.__stdout__.flush()
                    continue
                winsound.PlaySound(sound, winsound.SND_MEMORY)
        except Exception:                          # no speakers, say: never worth stopping for
            pass

    @staticmethod
    def _play_elsewhere(sound):
        """Linux and Mac: play it with whichever player the computer has. True if one did."""
        with tempfile.NamedTemporaryFile(suffix=".wav") as f:
            f.write(sound)
            f.flush()
            for player in ("pw-play", "paplay", "aplay", "afplay"):
                if shutil.which(player):
                    try:
                        if subprocess.run([player, f.name], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                          stderr=subprocess.DEVNULL, timeout=5).returncode == 0:
                            return True
                    except (OSError, subprocess.SubprocessError):
                        pass
        return False


Problem = pl.Problem       # a plain message to show: the same one the other files use


class Radio(pt.Link):
    """The connection, kept up by path_test's code, with one command at a time and what
    this program needs to know about."""

    def __init__(self, args, app):
        super().__init__(args)
        self.app = app
        self.lock = asyncio.Lock()

    def attach(self, mc):
        super().attach(mc)
        d = mc.dispatcher
        self.subs += [d.subscribe(EventType.RX_LOG_DATA, self.app.on_rx),
                      d.subscribe(EventType.MESSAGES_WAITING, lambda ev: self.app.fetch.set()),
                      d.subscribe(EventType.CONTACT_MSG_RECV, self.app.on_direct),
                      d.subscribe(EventType.CHANNEL_MSG_RECV, self.app.on_channel),
                      d.subscribe(EventType.PATH_UPDATE, self.app.on_path_update),
                      d.subscribe(EventType.LOGIN_SUCCESS, lambda ev: self.app.on_login(ev, True)),
                      d.subscribe(EventType.LOGIN_FAILED, lambda ev: self.app.on_login(ev, False))]

    async def ask(self, command, *args, timeout=15, **kw):
        """Run one of the library's commands. Returns its event, or None if it failed."""
        async with self.lock:
            if not self.connected():
                return None
            try:
                r = await asyncio.wait_for(getattr(self.mc.commands, command)(*args, **kw), timeout)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if self.args.debug:
                    self.app.say(f"   ({command}: {type(e).__name__}: {e})")
                return None
        return None if r is None or r.type == EventType.ERROR else r

    async def call(self, command, *args, timeout_all=60, **kw):
        """Run one of the library's requests that give back plain data (None if there's no answer)."""
        async with self.lock:
            if not self.connected():
                return None
            try:
                return await asyncio.wait_for(getattr(self.mc.commands, command)(*args, **kw), timeout_all)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if self.args.debug:
                    self.app.say(f"   ({command}: {type(e).__name__}: {e})")
                return None

    async def has(self, key):
        """Whether the radio has a contact with this key now."""
        r = await self.ask("get_contact_by_key", bytes.fromhex(key))
        return r is not None and str((r.payload or {}).get("public_key", "")).lower() == key

    async def reboot(self):
        """Restart the radio. It gives no answer, and the connection drops."""
        async with self.lock:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.mc.commands.reboot(), 3)
        self.lost = True

    async def person(self, key):
        """A contact as the radio has it now (its stored path included)."""
        r = await self.ask("get_contact_by_key", bytes.fromhex(key))
        c = r.payload if r is not None and isinstance(r.payload, dict) else None
        if c and str(c.get("public_key", "")).lower() == key:
            self.app.contacts[key] = c
            return c
        return self.app.contacts.get(key)

    async def set_path(self, key, path):
        """Store a path in the radio, and check that it took."""
        c = await self.person(key)
        if c is None:
            return False
        hops = ps.hops_of(path)
        hs = len(hops[0]) // 2 if hops else 1
        if await self.ask("change_contact_path", c, "".join(hops), path_hash_mode=hs - 1) is None:
            return False
        return pt.stored_path(await self.person(key)) == path

    async def clear_path(self, key):
        """Forget the path stored for someone, and check that it took."""
        if await self.person(key) is None or await self.ask("reset_path", key) is None:
            return False
        return pt.stored_path(await self.person(key)) is None


# ------------------------------------------------------------------ listening, from listen.py

class Ears(ln.Listener):
    def __init__(self, app, *args):
        super().__init__(*args)
        self.app = app
        self.latest = None             # the message whose path was shown last

    def on_path(self, who, ids, pid, kind):
        self.app.overheard(who, ids, pid)

    def show(self, v):
        if v["p"]["pt"] == 5 and v["chan"]:
            if v["who"] == "me":
                self.app.my_copy(v["chan"], v["text"], v["ids"])
                return
            full = f"{v['sender']}: {v['text']}" if v["sender"] else v["text"]
            if self.monitor and v["who"] and v["who"].lower() == self.monitor.lower():
                self.app.channel_message(v["chan"], v["ts"], full, show=False)
                super().show(v)
            elif v["first"]:
                self.latest = v["pid"]
                self.app.channel_message(v["chan"], v["ts"], full, v["hops"], v["snr"])
            elif v["new_copy"] and v["chan"].lower() == self.app.main_channel().lower():
                which = "" if v["pid"] == self.latest else f"   ({v['sender'] or 'someone'}: {quoted(v['text'])})"
                self.app.say(f"           also via {self.path_text(v['hops'])}{which}")
            return
        super().show(v)

    def post_line(self, who):          # /post has its own; the reports needn't suggest a line
        return ""


# ------------------------------------------------------------------ the program

class App(st.Station, rm.Remote, sh.Sharing):
    advert_check = ADVERT_CHECK_SECONDS

    def __init__(self, args):
        self.args = args
        self.radio = Radio(args, self)
        self.store = ln.Store()
        self.ears = None
        self.contacts = {}             # key -> contact
        self.channels = {}             # name -> slot on the radio
        self.free_slot = None
        self.chat = ("#", "Public")    # ("#", channel), ("@", key, name) or ("$", repeater's key, name)
        self.channel_keys = {}
        self.device = {}               # what the radio says about its hardware and firmware
        self.logins = {}               # key -> {"admin", "at"}: repeaters and rooms logged in to
        self.logging_in = False
        self.login_wait = None         # (start of a key, future) while waiting for the answer to a login
        self.restarting = False        # the radio was told to restart
        self.replies = {}              # start of a key -> futures waiting for answers to commands
        self.working = ""              # what's being asked of a repeater, for the line above the typing
        self.known_kinds = {}          # key -> kind, for repeaters that aren't in the contacts
        self.settings = json.loads(json.dumps(DEFAULTS))
        self.session = None
        self.sounds = Sounds()
        self.printed = 0
        self.heard = None              # my latest channel message and who has repeated it
        self.dm = None                 # the private message being sent
        self.taken = None              # the one taken from the queue, perhaps still waiting for the radio
        self.kill = asyncio.Event()    # /kill: give up on that one
        self.outbox = asyncio.Queue()
        self.fetch = asyncio.Event()
        self.shown = {}                # messages already shown, so each appears once
        self.finder = fd.Finder()
        self.ideas = None              # what /find suggested last
        self.finding = ""              # what /find is doing now, for the line above the typing
        self.trying = False            # True while /find try is sending; "stop" to end it
        self.offers = {}               # key -> the latest path that person suggested, waiting for /accept
        self.offers_seen = {}          # (who, path, private) -> when it was last suggested
        self.speakers = {}             # channel -> {name: when they last spoke}
        self.nagged = ""               # what was last said to be too long
        self.question = None           # what to do with a y or n
        self.looking = set()           # people whose latest message the analyzer is being asked about
        self.told = {}                 # key -> the path last reported from the analyzer
        self.first_hops = {}           # key -> (when asked, what the analyzer says hears them)
        self.analyzer = "not used yet this run"
        self.sights = {}               # (contact, path) -> packets it was heard on
        self.back = {}                 # key -> (their path to you, when last seen)
        self.file_trouble = False
        self.down = None
        self.name = "your radio"
        self.tasks = set()

    # ----- the screen
    def say(self, *text, **_kw):
        self.printed += 1
        # What others send could hold codes that upset the terminal, so those are taken out.
        print(*(CONTROL.sub("", str(t)) for t in text))

    def say_all(self, lines):
        """Many lines at once: much faster than one at a time."""
        lines = list(lines)
        for i in range(0, len(lines), 200):
            self.say("\n".join(lines[i:i + 200]))

    def say_loud(self, text):
        """A line that stands out: someone mentioned you."""
        if self.session is None:
            self.say(text)
            return
        self.printed += 1
        print(f"\x1b[30;43m{CONTROL.sub('', text)}\x1b[0m")

    def prompt(self):
        lines = []
        if self.heard and self.heard["by"]:
            lines.append(f"   Heard by {', '.join(self.heard['by'])}")
        lines += [f"   {x}" for x in (self.finding, self.working) if x]
        if self.dm:
            lines.append(f"   {self.dm['live']}")
        where = self.chat[1] if self.chat[0] == "#" else self.chat[2]
        if self.chat[0] == "$":
            where += " command"
        if isinstance(self.question, st.Free):
            where = "Answer"
        out = [("", "\n".join(lines + [where]))]
        left = self.room(self.session.default_buffer.text) if self.session else None
        if left is not None and left <= COUNTDOWN_AT:
            out.append(("", f" ({left} left)") if left >= 0 else ("fg:ansired bold", f" ({-left} over)"))
        return out + [("", "> ")]

    # ----- the length of what's being typed
    def measure(self, text):
        """(where the message starts in what's typed, how much it can hold), or None if this
        isn't a message."""
        t = text.rstrip()
        s = t.lstrip()
        if not s or self.question:
            return None
        if not s.startswith("/"):
            return len(t) - len(s), self.capacity()
        cmd, _, rest = s[1:].partition(" ")
        if ALIASES.get(cmd.lower(), cmd.lower()) != "dm" or not rest.strip():
            return None
        try:
            _c, message = self.split_dm(rest.strip())
        except Problem:                    # no one by that name, or not yet
            return None
        return (len(t) - len(message), DIRECT_MAX) if message else None

    def capacity(self):
        return CHANNEL_MAX - size(f"{self.name}: ") if self.chat[0] == "#" else DIRECT_MAX

    def room(self, text):
        """How much more fits (less than 0: how much is over), or None if it isn't a message."""
        m = self.measure(text)
        return None if m is None else m[1] - size(text[m[0]:].rstrip())

    def overflow(self, text):
        """Where the part that doesn't fit begins, or None if it all does."""
        m = self.measure(text)
        if m is None or size(text[m[0]:].rstrip()) <= m[1]:
            return None
        return m[0] + cut_at(text[m[0]:], m[1])

    def typing_keys(self):
        """Typing stops when a message is full. Something pasted goes in whole, so nothing is
        lost without being seen, but Enter waits until it fits."""
        keys = KeyBindings()
        typing = has_focus(DEFAULT_BUFFER)
        burst = [0.0]                      # when keys last came faster than anyone types: a paste

        @keys.add(Keys.Any, filter=typing)
        def _(event):
            t = time.monotonic()
            if event.app.key_processor.input_queue:
                burst[0] = t
            if t - burst[0] > 0.05:
                b = event.current_buffer
                at = b.cursor_position
                now, then = self.room(b.text), self.room(b.text[:at] + event.data + b.text[at:])
                if now is not None and then is not None and then < min(0, now):
                    return
            get_by_name("self-insert").call(event)

        @keys.add("enter", filter=typing & Condition(
            lambda: (self.room(self.session.default_buffer.text) or 0) < 0))
        def _(event):
            text = event.current_buffer.text
            if self.nagged != text:        # say it once for each try
                self.nagged = text
                self.say(f"   Too long by {-self.room(text)} byte{'s' if self.room(text) < -1 else ''}. The excess is in red.")
        return keys

    def redraw(self):
        if self.session is not None and self.session.app.is_running:
            self.session.app.invalidate()

    def alert(self, kind):
        """The sound for a new message, if it's wanted and one hasn't just played."""
        want = self.settings["sound"]
        if want == "off" or (want == "dm" and kind != "dm"):
            return
        gap = SOUND_GAP_SECONDS
        # A private message or a mention is worth its own sound even right after a channel one.
        if time.time() - self.sounds.last >= gap or (kind == "dm" and self.sounds.kind == "channel"):
            self.sounds.last, self.sounds.kind = time.time(), kind
            self.sounds.play(kind)

    def about(self, printed, text):
        """Which message a result is about, if something was printed since it was sent."""
        return f" ({quoted(text)})" if self.printed > printed else ""

    # ----- files
    def load_settings(self):
        try:
            with open(SETTINGS_FILE, encoding="utf-8-sig") as f:
                d = json.load(f)
            self.settings.update({k: v for k, v in d.items() if type(v) is type(DEFAULTS.get(k))})
            if self.settings["sound"] not in ("on", "off", "dm"):
                self.settings["sound"] = "on"
            self.settings["volume"] = self.sounds.volume = max(0, min(100, self.settings["volume"]))
            self.settings["own"] = {k: ok for k, d in self.settings["own"].items() if isinstance(d, dict)
                                    and (ok := {n: v for n, v in d.items() if n in DELIVERY and type(v) is int
                                                and DELIVERY[n][0] <= v <= DELIVERY[n][1]})}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError):
            self.say("   mesh_settings.json can't be read, so the default settings are in use.")

    def save_settings(self):
        try:
            with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
                json.dump(self.settings, f, ensure_ascii=False, indent=1)
        except OSError as e:
            self.say(f"   The setting wasn't saved: {e}")

    def log(self, **r):
        try:
            with open(HISTORY_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps({"time": ps.iso(), **r}, ensure_ascii=False) + "\n")
        except OSError as e:
            self.say(f"   The message wasn't logged: {e}")

    def files(self, work):
        """Do something with the shared path files. Trouble there never stops the program."""
        try:
            out = work()
            if self.file_trouble:
                self.say("   The path files are usable again.")
            self.file_trouble = False
            return out
        except ps.StoreError as e:
            if not self.file_trouble:
                self.say(f"   Problem with the path files: {e}")
                self.say("   Messages still work, but path results aren't being recorded until this is corrected.")
            self.file_trouble = True
            return None

    # ----- people and channels
    def find_contact(self, query, words=False):
        """(contact, problem). words: match only whole words or the start of a name (/dm
        without a colon)."""
        q = " ".join(query.lower().split())
        if not q:
            return None, "No name was given."
        people = [c for c in self.contacts.values() if c.get("type") in (1, 3) and c.get("adv_name")]

        def low(c):
            return " ".join(c["adv_name"].lower().split())

        tests = [lambda c: low(c) == q, lambda c: q in low(c).split(), lambda c: low(c).startswith(q)]
        if not words:
            tests = [tests[0], tests[2], tests[1], lambda c: q in low(c),
                     lambda c: re.fullmatch("[0-9a-f]{4,}", q) and c["public_key"].startswith(q)]
        for test in tests:
            hit = [c for c in people if test(c)]
            if len(hit) == 1:
                return hit[0], ""
            if len(hit) > 1:
                names = sorted(c["adv_name"] + (f" ({c['public_key'][:4]})" if low(c) == q else "") for c in hit)
                more = f" and {len(names) - 8} more" if len(names) > 8 else ""
                return None, f"'{query.strip()}' matches several: {', '.join(names[:8])}{more}. Give more of the name."
        other = next((c for c in self.contacts.values() if c.get("type") == 2 and (
            q in c.get("adv_name", "").lower() or re.fullmatch("[0-9a-f]{4,}", q) and c["public_key"].startswith(q))), None)
        if other:
            return None, f"{other['adv_name']} is a repeater, which doesn't accept messages. /cmd sends it a command."
        return None, f"No contact matches '{query.strip()}'. /contacts lists them."

    def book_name(self, key, name=""):
        """What paths.json calls a person, or None if they aren't in it."""
        try:
            b = ps.load()
        except ps.StoreError:
            return None
        return next((n for n, c in b.contacts.items()
                     if (key and c.get("key") == key) or (not c.get("key") and name and n == name)), None)

    async def read_channels(self):
        self.channels, self.free_slot = {}, None
        self.channel_keys = {}
        self.ears.keys = {}
        for idx in range(64):
            r = await self.radio.ask("get_channel", idx)
            if r is None:
                break
            name = str((r.payload or {}).get("channel_name") or "").strip()
            secret = (r.payload or {}).get("channel_secret") or b""
            if not name or not any(secret):
                if self.free_slot is None:
                    self.free_slot = idx
                continue
            self.channels[name] = idx
            self.channel_keys[name] = bytes(secret)
            self.ears.add_key(name, bytes(secret))
        if self.settings["start_in"].startswith("#"):
            self.ears.add_key(self.settings["start_in"], ln.hashtag_secret(self.settings["start_in"]))

    def channel(self, name):
        return next((n for n in self.channels if n.lower() == name.lower()), None)

    # ----- what the radio reports
    def on_rx(self, ev):
        if self.ears:
            self.ears.on_rx(ev)

    def on_path_update(self, ev):
        key = str((ev.payload or {}).get("public_key", "")).lower()
        if key and not (self.dm and self.dm["key"] == key):
            self.background(self.path_changed(key))

    def background(self, coro):
        t = asyncio.get_running_loop().create_task(coro)
        self.tasks.add(t)
        t.add_done_callback(self._done)

    async def forever(self, job):
        """Keep one of the standing jobs going: a surprise in it mustn't stop it for good."""
        while True:
            try:
                await job()
            except Exception as e:
                self.say(f"   (Error in {job.__name__}: {type(e).__name__}: {e}. Continuing.)")
                await asyncio.sleep(5)

    def _done(self, t):
        self.tasks.discard(t)
        if not t.cancelled() and t.exception():
            e = t.exception()
            self.say(f"   (Error: {type(e).__name__}: {e})")

    async def path_changed(self, key):
        """The radio learned a new path from a flood, replacing the stored one."""
        await asyncio.sleep(1)
        c = await self.radio.person(key)
        now = pt.stored_path(c)
        who = self.book_name(key, (c or {}).get("adv_name", ""))
        if not c or not now or who is None:
            return
        if key in self.settings["flood"]:
            self.flood_to(key, False)
            self.files(lambda: self.know(who, key, c, now, "flood"))
            self.say(f"   Your radio learned a path to {who} from a flood and has set it: {now}")
            return
        book = ps.load()
        was = (book.contacts[who]["set_now"].get(self.name) or {}).get("path")
        if was and was != now:
            self.files(lambda: pl.note_radio(who, self.name, c, was, now))
            old = book.by_path(who, "to", was)
            self.say(f"   Your radio learned a new path to {who} from a flood and has set it: {now}")
            self.say(f"   Previously {was}." + (f" To restore it: /target {who}, then /set {old['no']}" if old else ""))

    def once(self, key):
        """True the first time a message is seen."""
        n = self.shown.pop(key, 0) + 1
        self.shown[key] = n
        while len(self.shown) > 3000:
            self.shown.pop(next(iter(self.shown)))
        return n == 1

    def when(self, ts):
        """A message's own time if it waited in the radio; otherwise now."""
        t = time.time()
        return pl.when(ts) if ts and 300 < t - ts < 60 * 86400 else ln.clock(t)

    def channel_message(self, chan, ts, full, hops=None, snr=None, show=True):
        if not self.once(("#", chan.lower(), ts, full.strip())):
            return
        self.log(chat=chan, text=full, sent=ts, via=",".join(hops or []))
        here = self.chat[0] == "#" and self.chat[1].lower() == chan.lower()
        hidden = chan.lower() in self.settings["muted"] and not here
        name, colon, text = full.partition(": ")
        if colon:
            self.spoke(chan, name, time.time())
            self.hear(name, None, text, False)
        me = bool(colon) and self.mentions_me(text)
        if here or (me and not hidden):
            self.alert("dm" if me else "channel")
        if not show or hidden:
            return
        (self.say_loud if me else self.say)(f"[{self.when(ts)}] {chan}  {full}")
        if hops is not None:
            via = "via " + self.ears.path_text(hops) if hops else "received directly"
            self.say(f"           {via}" + (f", SNR {snr:g} dB" if snr is not None else ""))

    def on_channel(self, ev):
        p = ev.payload or {}
        name = next((n for n, i in self.channels.items() if i == p.get("channel_idx")), "a channel")
        full = str(p.get("text", ""))
        if full.startswith(f"{self.name}: "):
            return
        self.channel_message(name, p.get("sender_timestamp", 0), full)

    def on_direct(self, ev):
        p = ev.payload or {}
        pre = str(p.get("pubkey_prefix", "")).lower()
        c = next((c for k, c in self.contacts.items() if k.startswith(pre)), None)
        name = c["adv_name"] if c else f"someone (key {pre})"
        text = str(p.get("text", ""))
        ts = p.get("sender_timestamp", 0)
        if p.get("txt_type") == 1:         # a repeater's answer to a command
            self.on_reply(pre, name, text)
            return
        by = ""
        if p.get("txt_type") == 2:         # a post in a room, with the start of its author's key
            who = str(p.get("signature", "")).lower()
            a = next((x for k, x in self.contacts.items() if who and k.startswith(who)), None)
            by = "you" if who and self.store.me_key.lower().startswith(who) else a["adv_name"] if a else f"someone (key {who})"
        key = ("@", pre, ts, text)
        if not self.once(key):
            if self.shown[key] == 2:
                self.say(f"   {name}'s radio sent that again, so your ACK may not be reaching it.")
            return
        self.log(chat=name, key=c["public_key"] if c else pre, text=f"{by}: {text}" if by else text, sent=ts)
        self.say(f"[{self.when(ts)}] {name}  {by}: {text}" if by else f"[{self.when(ts)}] {name} (private): {text}")
        if by:                             # a room is like a channel: a sound only if you're in it
            if self.chat[1] == (c["public_key"].lower() if c else "") and by != "you":
                self.alert("channel")
            return
        self.alert("dm")
        if c and c.get("type") == 1:
            key = c["public_key"].lower()
            self.hear(name, key, text, True)
            if self.confirmed(name, key, text):
                return
        if self.has_analyzer() and c and p.get("path_len") == 255:       # sent along a path, not flooded
            self.background(self.ask_how(c["public_key"].lower(), name, time.time()))
        if c is None:
            self.background(self.load_contacts())

    async def load_contacts(self):
        async with self.radio.lock:
            got, problem = await pt.load_contacts(self.radio.mc, quiet=True)
        for k, c in (got or {}).items():
            self.contacts[k.lower()] = c
        return problem

    async def fetcher(self):
        """Take waiting messages off the radio. (They arrive as events, handled above.)"""
        while True:
            await self.fetch.wait()
            self.fetch.clear()
            for _ in range(300):
                r = await self.radio.ask("get_msg")
                if r is None or r.type == EventType.NO_MORE_MSGS:
                    break

    # ----- how a message sent along a path got here, from the analyzer
    #
    # Each repeater takes itself out of a direct message's path, so it arrives with none. The
    # analyzer's observers hear it along the way, with the hops it still had to go; the
    # longest of those is the path, or all of it but the first repeater or so.

    async def apart(self, work, *args):
        """Run something slow in a thread of its own. None if it fails: nobody waits for it,
        and it can't hold up stopping."""
        loop = asyncio.get_running_loop()
        done = loop.create_future()

        def finish(r):
            if not done.done():
                done.set_result(r)

        def go():
            try:
                r = work(*args)
            except Exception as e:
                r = e
            with contextlib.suppress(RuntimeError):         # the program has stopped
                loop.call_soon_threadsafe(finish, r)
        threading.Thread(target=go, daemon=True).start()
        r = await done
        at = ln.clock(time.time())
        if isinstance(r, Exception):
            missing = "404" in str(r)
            self.analyzer = f"no record of that at {at}" if missing else f"no answer at {at}: {r}"
            return None
        self.analyzer = f"answered at {at}"
        return r

    @staticmethod
    def reports(ids):
        """What the observers heard of these packets: [hops still to go, ...]. (In a thread.)"""
        out, trouble = [], None
        for i in ids:
            try:
                d = ln.fp.analyzer_api(f"/api/packets/{i}", {"expand": "observations"}, timeout=20)
            except RuntimeError as e:
                trouble = e
                continue
            p = d.get("packet") if isinstance(d, dict) and isinstance(d.get("packet"), dict) else d
            for o in ln.fp._records(p, "observations"):
                hops = ln.fp._path_hops(o.get("path_json"))
                if hops:
                    out.append([str(h).lower() for h in hops])
        if trouble and not out:
            raise trouble
        return out

    async def ask_how(self, key, name, at):
        """Ask the analyzer how a direct message came, and file the path if that settles it."""
        who = self.book_name(key, name)
        if who is None or key in self.looking:
            return
        self.looking.add(key)
        try:
            me = self.store.me_key[:2].lower()
            for wait in ANALYZER_WAITS:
                await asyncio.sleep(wait)
                # The copies of it (and of its other tries) that ended at your radio.
                ids = list(dict.fromkeys(f["hash"] for t, f in list(self.radio.rx) if at - 20 <= t <= at + 60
                                         and pt.is_test_message(f, key[:2], me) and not f["hops"]))
                if not ids:
                    return
                heard = await self.apart(self.reports, ids[:4])
                if heard:
                    break
            if not heard:
                return
            tail = max(heard, key=len)
            if any(h != tail[len(tail) - len(h):] for h in heard):
                return                          # its tries came by different paths: can't tell
            tail = [self.ears.canon(h) for h in tail]
            if not all(tail):
                return
            found = self.whole_path(who, tail)
            if found is None:
                asked, _d = self.first_hops.get(key, (0, None))
                if time.time() - asked > 6 * 3600:
                    d = await self.apart(ln.fp.analyzer_hearers, key, "")
                    if d is not None:
                        self.first_hops[key] = (time.time(), d)
                found = self.whole_path(who, tail, self.first_hops.get(key, (0, None))[1])
            if found is None:
                return
            path, sure = found
            self.overheard(who, path, ids[0], sure)
            home = (self.args.home or ln.HOME or "").lower()[:4]
            path = ",".join(path[:path.index(home) + 1] if home in path else path)
            if self.told.get(key) != path:
                self.told[key] = path
                e = ps.load().by_path(who, "from", path)
                number = f" (path {e['no']})" if e else ""
                self.say(f"   Analyzer: {name}'s {ln.clock(at)} message {'came' if sure else 'probably came'} via {path}{number}.")
        except ps.StoreError:
            pass
        finally:
            self.looking.discard(key)

    def whole_path(self, who, tail, more=None):
        """Their whole path to you, given all of it that was seen: (path, whether it's sure),
        or None. more: what the analyzer knows about who hears them."""
        c = ps.load().contacts.get(who) or {}
        listed = [ps.hops_of(e["path"]) for e in c.get("from", [])]
        if tail in listed:
            return tail, True
        near = [p for p in listed if len(p) == len(tail) + 1 and p[1:] == tail]
        if len(near) == 1 and len(tail) > 1:         # sure only if it's been seen whole before
            return near[0], bool(self.sights.get((who, ",".join(near[0]))))
        hear = set(self.ears.hearers(who))
        links = set()
        if more:
            hear |= {self.ears.canon(h) for h in more["hops"]}
            links = {frozenset((self.ears.canon(a), self.ears.canon(b))) for a, b in more["pairs"]}
        hear.discard(None)
        if tail[0] in hear:
            return tail, True
        fits = [h for h in hear if h not in tail and (self.ears.s.strength(h, tail[0]) > 0
                                                      or frozenset((h, tail[0])) in links)]
        if len(fits) == 1 and len(tail) > 1:
            return [fits[0]] + tail, False
        return None

    # ----- evidence from listening
    def overheard(self, who, ids, pid, sure=True):
        """A packet of someone's came by this path: evidence, if they're on the list. If the
        path isn't sure, it's listed, but isn't counted as a sighting."""
        key = self.ears.node_key(who)
        if not ids or not (key or who):
            return
        name = self.book_name(key, who)
        if name is None:
            return
        home = (self.args.home or ln.HOME or "").lower()[:4]
        path = ",".join(ids[:ids.index(home) + 1] if home in ids else ids)
        seen = self.sights.setdefault((name, path), set())
        if pid in seen:
            return
        if sure:
            seen.add(pid)

        def work():
            if sure:
                ps.add_results([{"kind": "heard", "time": ps.iso(), "script": "mesh", "who": name, "key": key,
                                 "radio": self.name, "msg": pid, "path": path}])
            e = ps.load().by_path(name, "from", path)
            if e is None or (e["status"] == "heard" and len(seen) >= ps.HEARD_PROVEN):
                with ps.change() as book:
                    book.add_path(name, "from", path, "heard", status="heard")
                    if len(seen) >= ps.HEARD_PROVEN:
                        book.proven(name, "from", path)
        self.files(work)

    def my_copy(self, chan, text, ids):
        """A repeater passed on something I sent on a channel."""
        h = self.heard
        if not h or h["chan"].lower() != chan.lower() or h["text"].strip() != text.strip():
            return
        for i in ids:
            if i and i not in h["by"]:
                h["by"].append(i)
                h["last"] = time.time()
        self.redraw()

    def finish_heard(self):
        """Put "Heard by" into the conversation for good."""
        h, self.heard = self.heard, None
        if h:
            by = f"Heard by {', '.join(h['by'])}" if h["by"] else "No repeater was heard relaying it"
            self.say(f"   {by}{self.about(h['printed'], h['text'])}")
            self.log(re=h["id"], result=by)

    # ----- sending
    async def send(self, text):
        if self.chat[0] == "#":
            await self.send_channel(self.chat[1], text)
        elif self.chat[0] == "$":
            await self.send_command(self.chat[1], self.chat[2], text)
        else:
            self.send_direct(self.chat[1], self.chat[2], text)

    async def send_channel(self, chan, text):
        name = self.channel(chan)
        if name is None:
            raise Problem(f"Not sent. Your radio doesn't have {chan}." + (f" /to {chan} offers to add it." if chan.startswith("#") else ""))
        check_size(text, CHANNEL_MAX - size(f"{self.name}: "), "a channel")
        if not self.radio.connected():
            raise Problem("Not sent. The radio isn't connected. (The up arrow recalls it.)")
        self.finish_heard()
        mid = f"ch{int(time.time() * 1000)}"
        self.say(f"[{ln.clock(time.time())}] You to {name}: {text}")
        # Watch for repeats before sending: the first can come back very quickly.
        self.heard = {"chan": name, "text": text, "by": [], "last": time.time(), "printed": self.printed, "id": mid}
        r = await self.radio.ask("send_chan_msg", self.channels[name], text)
        if r is None:
            self.heard = None
            raise Problem("Not sent. The radio didn't accept it. (The up arrow recalls it.)")
        self.log(chat=name, id=mid, me=True, text=text)

    def send_direct(self, key, name, text):
        check_size(text, DIRECT_MAX, "a private message")
        mid = f"dm{int(time.time() * 1000)}"
        while mid == getattr(self, "last_mid", ""):
            mid += "x"
        self.last_mid = mid
        private = " (private)" if self.kind_of(key) == 1 else ""
        self.say(f"[{ln.clock(time.time())}] You to {name}{private}: {text}")
        self.log(chat=name, key=key, id=mid, me=True, text=text)
        if self.dm or not self.outbox.empty():
            self.say("   Queued behind the message being sent.")
        self.outbox.put_nowait({"key": key, "name": name, "text": text, "id": mid, "printed": self.printed,
                                "live": "", "home": None})

    async def postman(self):
        """Send private messages, one at a time, since each may change paths."""
        while True:
            m = await self.outbox.get()
            self.kill.clear()
            self.taken = m
            if not self.radio.connected():
                self.say("   The radio isn't connected. The message will be sent when it is.")
                while not self.radio.connected() and not self.kill.is_set():
                    await asyncio.sleep(0.5)
            self.dm = m
            m["live"] = f"To {m['name']}: sending"
            if m.get("test") and not self.kill.is_set():
                self.say(f"   Trying {m['label']}, {m['test']}...")
            self.redraw()
            try:
                if self.kill.is_set():
                    m["killed"], result = True, "Stopped before it was sent"
                else:
                    result = await self.deliver(m)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                result = f"Not delivered: {type(e).__name__}: {e}"
            finally:
                self.dm = self.taken = None
            if m.get("test"):
                self.say(f"   {m['label'][0].upper()}{m['label'][1:]}: {result[0].lower() + result[1:]}")
                if not m["done"].done():
                    m["done"].set_result(result)
            else:
                self.say(f"   {result}{self.about(m['printed'], m['text'])}")
            self.log(re=m["id"], result=result)
            self.redraw()

    def limit(self, name, key=""):
        """A delivery setting, as it applies to one contact."""
        return self.settings["own"].get(key, {}).get(name, self.settings[name])

    def plan(self, who, key, home):
        """The path for each try: [(its number or None, path)]. A path of None is a flood."""
        listed, ranked = {}, []
        try:
            book = ps.load()
            if who in book.contacts:
                listed = {e["path"]: e for e in book.contacts[who]["to"]}
                ranked = [e for e, _t, _s in pl.ranked(book, who, "to", ps.read_results(), False)]
        except ps.StoreError:
            pass
        n = self.limit("tries", key)
        if home is None and key in self.settings["flood"]:
            return [(None, None)] * self.limit("floodtries", key)
        if home is None:
            # Not a mirror or a suggestion that's never been proven: a flood is likelier to find a way.
            best = next((e for st in ("good", "candidate", "heard") for e in ranked if e["status"] == st
                         and not (st == "heard" and e.get("found_by") in ("mirror", "/find", "suggested"))), None)
            if best is None:
                return [(None, None)] * self.limit("floodtries", key)
            home = best["path"]
        first = min(self.limit("switch", key), n)
        others = [e for e in ranked if e["status"] == "good" and e["path"] != home]
        no = listed[home]["no"] if home in listed else None
        out = [(no, home)] * (first if others else n)
        while len(out) < n:
            e = others[(len(out) - first) % len(others)]
            out.append((e["no"], e["path"]))
        return out + [(None, None)] * self.limit("floodafter", key)

    async def deliver(self, m):
        """Send one private message, however many tries it takes. Returns what happened."""
        key, name, text = m["key"], m["name"], m["text"]
        contact = await self.radio.person(key)
        if contact is None:
            return f"Not sent: {name} isn't in the radio's contacts"
        home = pt.stored_path(contact)
        who = self.book_name(key, name) or name
        self.files(lambda: self.know(who, key, contact, home))
        if home is not None:
            self.flood_to(key, False)      # it has learned a path since /set flood
        plan = self.plan(who, key, home)
        if m.get("test"):                  # /find try: just this path
            e = ps.load().by_path(who, "to", m["test"])
            plan = [(e["no"] if e else None, m["test"])] * FIND_TRIES
        flood = plan[0][1] is None
        current = home
        if home is None and not flood and not m.get("test"):
            home = plan[0][1]
            self.say(f"   Your radio had no path to {name}. It now has the best proven one on the list: {home}")
        elif flood:
            self.say("   Sending by flood, as set with /set flood." if key in self.settings["flood"]
                     else f"   No path to {name} is known. Sending by flood.")
        m["home"] = home
        me, them = self.radio.mc.self_info.get("public_key", "")[:2].lower(), key[:2]
        ts = int(time.time())
        start = time.time()
        test = {"id": m["id"], "target": key, "tname": who, "radio": self.name, "tries": []}
        done = asyncio.get_running_loop().create_future()
        codes = set()
        self.radio.waiter = (codes, done)
        trouble = ""
        learned = None                     # the path the radio learned, if a flood got through
        kill = asyncio.ensure_future(self.kill.wait())
        try:
            for n, (no, path) in enumerate(plan, 1):
                if self.kill.is_set():
                    break
                label = "by flood" if path is None else (f"on path {no}" if no else f"via {path}")
                m["live"] = f"To {name}: try {n} of {len(plan)}, {label}"
                self.redraw()
                if path != current:
                    if path is None and not flood:
                        self.say(f"   No ACK along your paths to {name}. Sending by flood, as set with /floodafter.")
                    if not (await self.radio.clear_path(key) if path is None else await self.radio.set_path(key, path)):
                        if not self.radio.connected():
                            trouble = "the connection to the radio dropped"
                            break
                        continue
                    current = path
                r = await self.radio.ask("send_msg", self.contacts.get(key, contact), text, ts, attempt=n - 1)
                if r is None or "expected_ack" not in (r.payload or {}):
                    if not self.radio.connected():
                        trouble = "the connection to the radio dropped"
                        break
                    trouble = "the radio didn't accept it"
                    await asyncio.sleep(2)
                    continue
                trouble = ""
                code = r.payload["expected_ack"].hex()
                wait = max(0.5, r.payload.get("suggested_timeout", 5000) / 1000 * ACK_WAIT_FACTOR)
                codes.add(code)
                test["tries"].append({"n": n, "sent": round(time.time(), 2), "code": code, "wait": wait,
                                      "out": path, "no": no})
                if any(c in codes and t >= start - 1 for t, c in self.radio.acks) and not done.done():
                    done.set_result(time.time())
                if not done.done():
                    await asyncio.wait({done, kill}, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
                if done.done():
                    break
                if self.kill.is_set():
                    test["tries"][-1]["cut"] = True      # its ACK was still being waited for
                    break
            if test["tries"] and not done.done() and not trouble and not self.kill.is_set():
                m["live"] = f"To {name}: waiting for a late ACK"
                self.redraw()
                await asyncio.wait({done, kill}, timeout=LATE_ACK_SECONDS, return_when=asyncio.FIRST_COMPLETED)
            if done.done() and current is None:
                await asyncio.sleep(1)
                learned = pt.stored_path(await self.radio.person(key))
        finally:
            kill.cancel()
            self.radio.waiter = None
            if m["home"] != current:
                ok = False
                with contextlib.suppress(Exception):
                    ok = await asyncio.wait_for(self.radio.set_path(key, m["home"]) if m["home"] is not None
                                                else self.radio.clear_path(key), 20)
                if not ok:
                    self.say(f"   Your radio's path to {name} wasn't {'set' if flood else 'restored' if m['home'] else 'cleared'}"
                             f"{': ' + m['home'] if m['home'] else ''}. Use /set when it's connected.")
        got = pt.acks_for(test, list(self.radio.acks), list(self.radio.rx)) if test["tries"] else {}
        for n in got:
            next(t for t in test["tries"] if t["n"] == n)["acked"] = True
        # A try that /kill cut short says nothing about its path.
        along = dict(test, tries=[t for t in test["tries"] if t["out"] is not None and (t["n"] in got or not t.get("cut"))])
        if along["tries"]:
            self.files(lambda: self.file_tries(who, key, along, {n: t for n, t in got.items()
                                                                 if any(x["n"] == n for x in along["tries"])}, me, them))
        if learned and m["home"] is None:
            c = self.contacts.get(key, contact)
            self.files(lambda: self.know(who, key, c, learned, "flood"))
            self.flood_to(key, False)      # /set flood has done its work
            self.say(f"   Your radio learned a path to {name} from the flood and has set it: {learned}")
        elif learned:
            def found():
                with ps.change() as book:
                    return book.add_path(who, "to", learned, "flood")[0]["no"]
            no = self.files(found)
            self.say(f"   The flood was delivered via {learned}, now path {no} on the list. /set {no} sets it.")
        m["tried"], m["worked"] = [t for t in test["tries"] if not t.get("cut")], done.done()
        if not done.done():
            sent = len(test["tries"])
            if self.kill.is_set() and not trouble:
                m["killed"] = True
                return f"Stopped after {sent} {'tries' if sent != 1 else 'try'}" if sent else "Stopped before it was sent"
            return f"Not delivered: {trouble}" if trouble else f"Not delivered in {sent} {'tries' if sent != 1 else 'try'}"
        n = min(got) if got else test["tries"][-1]["n"]
        t = next(t for t in test["tries"] if t["n"] == n)
        secs = done.result() - test["tries"][0]["sent"]
        by = "by flood" if t["out"] is None else f"via path {t['no']} ({t['out']})" if t["no"] else f"via {t['out']}"
        return f"Delivered on try {n} {by}, {max(0.0, secs):.0f} s"

    def know(self, who, key, contact, path, found="radio"):
        """Make sure the shared list has this person, and the path your radio has for them."""
        b = ps.load()
        c = b.contacts.get(who)
        if c and c.get("key") == key and path and (c["set_now"].get(self.name) or {}).get("path") == path \
                and b.by_path(who, "to", path):
            return
        with ps.change() as book:
            c = book.add_contact(who, key)
            book.d["my_radio"] = self.name
            for k, x in self.contacts.items():
                if x.get("type") == 2 and path and k[:4] in path:
                    book.learn_names({k[:4]: x.get("adv_name", "")})
            if path:
                book.add_path(who, "to", path, found)
                c["set_now"][self.name] = {"path": path, "when": ps.iso()}
            else:
                c["set_now"].pop(self.name, None)

    def file_tries(self, who, key, test, got, me, them):
        """Each try is evidence. Your radio hears your home repeater pass them along."""
        seen = {"acked": sorted(got), "tries": []}
        for i, t in enumerate(test["tries"]):
            end = test["tries"][i + 1]["sent"] if i + 1 < len(test["tries"]) else t["sent"] + t["wait"]
            hops = ps.hops_of(t["out"])
            left = {len(f["hops"]) for at, f in list(self.radio.rx) if t["sent"] - 0.5 <= at < end
                    and pt.is_test_message(f, me, them) and len(f["hops"]) <= len(hops)
                    and f["hops"] == hops[len(hops) - len(f["hops"]):]}
            seen["tries"].append({"n": t["n"], "out": [[k, "your radio"] for k in left]})
        if key not in self.back:
            self.back[key] = next(((r["back"], r["t"]) for r in reversed(ps.read_results())
                                   if r.get("key") == key and r.get("back")), ("", 0))
        back, at = self.back[key]
        asked = ps.from_iso((ps.load().contacts[who]["asked"].get(self.name) or {}).get("when"))
        if at < max(asked, time.time() - ps.BACK_HOURS * 3600):
            back = ""
        ps.add_results(ps.try_records(test, seen, back, "mesh"))
        with ps.change() as book:
            for t in test["tries"]:
                book.add_path(who, "to", t["out"], "you")
                if t.get("acked"):
                    book.proven(who, "to", t["out"])

    # ----- commands
    async def line(self, text):
        """One typed line. Returns False to stop."""
        text = text.strip()
        if self.question and text.lower() in ("/quit", "/exit"):
            return False
        if not text and not isinstance(self.question, st.Free):
            return True
        try:
            if isinstance(self.question, st.Free):
                ask, self.question = self.question, None
                if text.lower() == "/skip":
                    self.settings["setup"] = True
                    self.save_settings()
                    self.say("   Setup skipped. /setup repeats the questions.")
                    return True
                await ask.act(text)
                return True
            if self.question:
                if text.lower() not in ("y", "yes", "n", "no"):
                    self.say("   Answer y or n first.")
                    return True
                act, self.question = self.question, None
                await act(text.lower().startswith("y"))
                return True
            if not text.startswith("/"):
                await self.send(text)
                return True
            cmd, _, rest = text[1:].partition(" ")
            if cmd.lower().startswith(("history|", "history*")):
                cmd, rest = "history", text[len("/history"):]
            cmd = ALIASES.get(cmd.lower(), cmd.lower())
            if cmd != "clear":
                self.say(f"> {text}")
            if cmd == "quit":
                return False
            f = getattr(self, "do_" + cmd.replace("-", "_"), None) if cmd in HELP else None
            if f is None:
                raise Problem(f"Unknown command: /{cmd}. Nothing was sent. /help lists the commands.")
            await f(rest.strip())
        except (Problem, pl.Problem, ps.StoreError) as e:
            self.say("   " + str(e).replace("\n", "\n   "))
        except Exception as e:
            self.say(f"   (Error: {type(e).__name__}: {e})")
            if self.args.debug:
                raise
        return True

    async def do_help(self, rest):
        self.say(help_text(rest))

    async def do_to(self, rest):
        if not rest:
            self.say(f"   Current conversation: {self.chat[-1]}. Channels: {', '.join(self.channels) or 'none'}.")
            return
        have = self.channel(rest)
        if have:
            self.chat = ("#", have)
        elif rest.startswith("#"):
            await self.offer_channel(rest)
            return
        else:
            c, problem = self.find_contact(rest)
            if c is None:
                if "matches several" in problem:
                    raise Problem(problem)
                try:
                    c = self.any_contact(rest, (2,))
                except Problem as e:
                    raise Problem(str(e) if "matches several" in str(e) else problem) from None
                key = c["public_key"].lower()
                if not self.logins.get(key, {}).get("admin"):
                    raise Problem(f"{c['adv_name']} is a repeater. Sending it commands requires an admin login: /login {c['adv_name']}")
                self.chat = ("$", key, c["adv_name"])
                self.say(f"   Input now goes to {c['adv_name']} as admin commands, such as: get radio")
                self.say("   /to and a channel or person ends this.")
                return
            if c.get("type") == 3:
                self.need_login(c)
                self.chat = ("@", c["public_key"].lower(), c["adv_name"])
                self.say(f"   Room: {c['adv_name']}. Text is posted for everyone in it.")
                return
            self.chat = ("@", c["public_key"].lower(), c["adv_name"])
            self.ears.cur = c["adv_name"]
            self.say(f"   Private messages with {c['adv_name']}. Path commands now apply to them too.")
            return
        self.say(f"   Channel: {have}" + (" (hidden in other conversations)" if have.lower() in self.settings["muted"] else ""))

    async def offer_channel(self, typed):
        name = typed.lower()
        if not re.fullmatch(r"#[a-z0-9-]{1,30}", name):
            raise Problem("The name of a # channel can contain only letters, digits and hyphens.")
        if self.free_slot is None:
            raise Problem(f"Your radio doesn't have {name}, and its channel list is full. /remove-channel makes room.")

        async def add(yes):
            if not yes:
                self.say(f"   Not added. Current conversation: {self.chat[-1]}.")
                return
            if await self.radio.ask("set_channel", self.free_slot, name) is None:
                self.say(f"   The radio didn't add {name}.")
                return
            await self.read_channels()
            if not self.channel(name):
                self.say(f"   The radio accepted {name}, but doesn't list it. Try again.")
                return
            self.chat = ("#", name)
            self.say(f"   Added {name}, now the current conversation.")
        self.question = add
        self.say(f"   Your radio doesn't have {name}. Add it? (y or n)")

    def split_dm(self, rest):
        """(contact, text) from what follows /dm."""
        for m in re.finditer(":", rest):
            c, problem = self.find_contact(rest[:m.start()])
            if c:
                return c, rest[m.end():].strip()
            if "matches several" in problem:
                raise Problem("Not sent. " + problem)
        name, _, text = rest.partition(" ")
        name, text = name.rstrip(":"), text.strip()
        c, problem = self.find_contact(name, words=True)
        if c is None:
            raise Problem("Not sent. " + problem)
        full = c["adv_name"].split()
        at = next((i for i, w in enumerate(full) if w.lower() == name.lower()), 0)
        if text and at + 1 < len(full) and text.split()[0].lower() == full[at + 1].lower():
            raise Problem(f"Not sent. A name with a space needs a colon after it:\n"
                          f"/dm {c['adv_name']}: {' '.join(text.split()[len(full) - at - 1:]) or 'your message'}")
        return c, text

    async def do_dm(self, rest):
        if not rest:
            raise Problem("Give a name and a message, as in /dm sam: see you at 7")
        c, text = self.split_dm(rest)
        if not text:
            raise Problem(f"There is no message for {c['adv_name']}. To switch to them: /to {c['adv_name']}")
        if c.get("type") == 3:
            self.need_login(c)
        self.send_direct(c["public_key"].lower(), c["adv_name"], text)

    def need_login(self, c):
        if c["public_key"].lower() not in self.logins:
            raise Problem(f"{c['adv_name']} is a room server, which requires a login first: /login {c['adv_name']}")

    @staticmethod
    def read_history():
        """Every line of the message history that can be read."""
        with open(HISTORY_FILE, encoding="utf-8") as f:
            for line in f:
                with contextlib.suppress(ValueError):
                    yield json.loads(line)

    async def do_history(self, rest):
        want, greps, around = split_grep(rest)
        name, _, last = want.rpartition(" ")
        n = 20
        if last.isdecimal():
            want, n = name.strip(), int(last)
        elif want == "*":
            n = sys.maxsize                # everything there is
        everyone, key = want.lower() in ("all", "*"), ""
        if everyone:
            name = "All conversations"
        elif not want:
            name, key = self.chat[-1], self.chat[1] if self.chat[0] != "#" else ""
        elif self.channel(want) or (want.startswith("#") and "|" not in want):
            name = self.channel(want) or want
        else:
            try:
                c = self.any_contact(want)
            except Problem:
                if "|" in want:
                    raise Problem(ONLY_GREP) from None
                raise
            name, key = c["adv_name"], c["public_key"].lower()
        rows, results = [], {}
        try:
            for r in self.read_history():
                if "re" in r:
                    results[r["re"]] = r.get("result", "")
                elif everyone or (key and r.get("key") and key.startswith(r["key"])) or \
                        (not key and r.get("chat", "").lower() == name.lower()):
                    rows.append(r)
        except FileNotFoundError:
            pass
        if not rows:
            self.say("   No messages are logged." if everyone else f"   No messages with {name} are logged." if key else
                     f"   No messages in {name} are logged.")
            return

        kinds = {}

        def line(r):
            at = time.strftime("%b %d %H:%M", time.localtime(ps.from_iso(r["time"])))
            if everyone:                   # worded as when it was sent or came in
                chat = r.get("chat", "")
                k = r.get("key", "").lower()
                if k and k not in kinds:
                    kinds[k] = self.kind_of(k, chat)
                private = " (private)" if kinds.get(k) == 1 else ""
                frm = f"You to {chat}{private}: " if r.get("me") else f"{chat}{private}: " if private else f"{chat}  "
            else:
                frm = "You: " if r.get("me") else (f"{name}: " if key else "")
            end = f"   [{results[r['id']]}]" if r.get("id") in results else ""
            return CONTROL.sub("", f"{at}  {frm}{r['text']}{end}")

        total = len(rows)
        if not greps:
            self.say(f"   {name}, " + (f"last {n} of {total}:" if n < total else f"{total} message{'s' if total != 1 else ''}:"))
            self.say_all(f"   {line(r)}" for r in rows[max(0, total - n):])
            return
        hits = []
        for i, r in enumerate(rows):
            text = line(r)
            if all(bool(g.search(text)) != without for g, without in greps):
                hits.append(i)
        few = hits[max(0, len(hits) - n):]
        self.say(f"   {name}: {len(hits) or 'no'} match{'es' if len(hits) != 1 else ''} in {total} message{'s' if total != 1 else ''}"
                 + ("." if not few else ":" if len(few) == len(hits) else f". The last {len(few)}:"))
        if not around:
            self.say_all(f"   {line(rows[i])}" for i in few)
            return
        few, talks = set(few), {}
        for i, r in enumerate(rows):
            talks.setdefault(r.get("key", "").lower()[:12] or r.get("chat", "").lower(), []).append(i)
        out = []
        for k, group in enumerate(with_nearby(talks.values(), few, around)):
            out += ["   --"] if k else []
            out += [f"   {'>' if i in few else ' '} {line(rows[i])}" for i in group]
        self.say_all(out)

    async def do_clear(self, _rest):
        """Clear the screen, the way Ctrl+L does."""
        self.printed += 1
        if self.session is None and not sys.stdout.isatty():
            return
        if self.session is None and sys.platform == "win32":
            os.system("cls")
            return
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.flush()

    async def do_kill(self, _rest):
        if self.taken is None:
            raise Problem("No private message is being sent." + (" /login stop ends the login." if self.logging_in else ""))
        self.kill.set()
        n = self.outbox.qsize()
        if n:
            self.say(f"   Stopping it. {n} more {'is' if n == 1 else 'are'} queued behind it.")

    async def do_mute(self, rest):
        if not rest:
            self.say(f"   Muted: {', '.join(self.settings['muted']) or 'none'}.")
            return
        name = self.channel(rest) or self.channel("#" + rest)
        if name is None:
            raise Problem(f"Your radio has no channel {rest}. It has: {', '.join(self.channels)}.")
        if name.lower() not in self.settings["muted"]:
            self.settings["muted"].append(name.lower())
            self.save_settings()
        self.say(f"   {name} is muted. /unmute {name} restores it.")

    async def do_unmute(self, rest):
        q = rest.lower()
        hit = next((x for x in self.settings["muted"] if x in (q, "#" + q)), None)
        if not hit:
            raise Problem(f"That channel isn't muted. Muted: {', '.join(self.settings['muted']) or 'none'}.")
        self.settings["muted"].remove(hit)
        self.save_settings()
        self.say(f"   {hit} is no longer muted.")

    async def do_sound(self, rest):
        w = rest.lower()
        if w and w not in ("on", "off", "dm"):
            raise Problem("Use /sound on, /sound dm (private messages only) or /sound off.")
        if w:
            self.settings["sound"] = w
            self.save_settings()
        now = self.settings["sound"]
        self.say("   Sounds: " + {"on": "private messages and the current channel", "dm": "private messages only",
                                  "off": "none"}[now] + f". Volume: {self.settings['volume']}.")
        if not w:
            self.say("   Playing the private message sound, then the channel sound.")
            self.sounds.play("dm", "channel")
        elif w != "off":
            self.sounds.play("dm")

    async def do_volume(self, rest):
        t = rest.rstrip("%").strip()
        if rest and (not t.isdecimal() or int(t) > 100):
            raise Problem("Give a number from 0 to 100, as in /volume 30")
        if rest:
            self.settings["volume"] = self.sounds.volume = int(t)
            self.save_settings()
        self.say(f"   Volume: {self.settings['volume']}" + (", which is silent." if not self.settings["volume"] else ".")
                 + (" Sounds are off: /sound on or /sound dm turns them on." if self.settings["sound"] == "off" else ""))
        if rest:
            self.sounds.play("dm")

    async def do_contacts(self, rest):
        problem = await self.load_contacts()
        kinds = {"people": (1,), "repeaters": (2,), "repeater": (2,), "rooms": (3,), "room": (3,), "sensors": (4,),
                 "sensor": (4,), "all": (1, 2, 3, 4), "favorites": (1, 2, 3, 4), "favorite": (1, 2, 3, 4)}
        word, _, more = rest.partition(" ")
        want = kinds.get(word.lower())
        text = more.strip() if want else rest
        only = word.lower().startswith("favorite")
        hits = sorted((c for c in self.contacts.values() if c.get("type") in (want or (1,)) and c.get("adv_name")
                       and text.lower() in c["adv_name"].lower() and (not only or c.get("flags", 0) & 1)),
                      key=lambda c: c["adv_name"].lower())
        k = (want or (1,))[0]
        what = ("favorites" if only else "contacts") if want and len(want) > 1 else st.PLURALS[k]
        if len(hits) == 1:
            what = {"people": "person"}.get(what, what[:-1])
        self.say(f"   {len(hits)} {what}" + (f" with '{text}' in the name" if text else "") + (":" if hits else "."))
        for c in hits:
            kind = f"  {st.KINDS.get(c['type'], '')}" if want and len(want) > 1 else ""
            self.say(f"      {c['public_key'][:4].lower() + '  ' if want else ''}{c['adv_name']}{kind}")
        if problem:
            self.say(f"   The list may be incomplete: {problem}.")

    async def do_add_contact(self, rest):
        w = rest.split()
        usage = "Usage: /add-contact NAME KEY   (See /help add-contact.)"
        if rest.lower().startswith("meshcore://"):
            await self.add_from_link(rest)
            return
        kind = {"repeater": 2, "room": 3, "sensor": 4}.get(w[-1].lower(), 1) if len(w) > 2 else 1

        def is_key(x):
            return bool(re.fullmatch("[0-9a-f]{64}", x.strip("<>\"'").lower()))
        if kind != 1 and is_key(w[-2]):
            w = w[:-1]
        else:
            kind = 1
        if w and not any(is_key(x) for x in w) and not re.fullmatch("[0-9a-fA-F]{16,}", w[-1]):
            self.need_radio()                        # no key: a repeater the analyzer may know
            self.say(f"   Looking up {rest}...")
            self.background(self.add_known(rest, usage))
            return
        if len(w) < 2:
            raise Problem(usage)
        if is_key(w[0]) and not is_key(w[-1]):       # the two the other way around
            w = w[1:] + w[:1]
        key, name = w[-1].strip("<>\"'").lower(), " ".join(w[:-1]).strip("<>\"'").strip()
        if not is_key(key):
            if re.fullmatch("[0-9a-f]{16,}", key):
                raise Problem(f"Not added. That key has {len(key)} digits, and a public key has 64.")
            raise Problem(f"Not added. The last item must be a public key, 64 hex digits.\n{usage}")
        if not name:
            raise Problem(usage)
        await self.add_someone(name, key, kind)

    async def add_known(self, typed, usage):
        """Offer to add a repeater or room server that the analyzer knows."""
        hits = await self.apart(self.finder.search, typed)
        if hits is None:
            self.say(f"   Not added. No key was given, and the analyzer isn't available: {self.analyzer}.\n   {usage}")
            return
        hits = [n for n in hits if n["role"] in ("repeater", "room")]
        live = [n for n in hits if time.time() - n["heard"] < 86400] or hits
        if len(live) != 1:
            self.say("   " + (f"'{typed}' matches several: {', '.join(n['id'] + ' (' + n['name'] + ')' for n in live[:8])}. Use the ID."
                              if live else f"The analyzer has no repeater matching '{typed}'. A person's contact requires a key.\n   {usage}"))
            return
        n = live[0]
        if self.question:
            self.say("   Answer the pending question, then try that again.")
            return

        async def go():
            await self.add_someone(n["name"] or n["id"], n["key"], 2 if n["role"] == "repeater" else 3)
        self.ask_first(f"Add {n['id']} ({n['name']}), a {n['role']} last heard {fd.ago(n['heard'])}, to the radio's contacts?", go)

    async def add_someone(self, name, key, kind):
        if not re.fullmatch("[0-9a-f]{64}", key) or not name:
            raise Problem("Not added. The name is missing, or the key isn't valid.")
        if size(name) > 31:
            raise Problem(f"Not added. That name is {size(name) - 31} bytes over the limit of 31.")
        if key == self.store.me_key.lower():
            raise Problem("Not added. That is your own radio's key.")
        if not self.radio.connected():
            raise Problem("Not added. The radio isn't connected.")
        have = await self.radio.person(key)
        if have:
            raise Problem(f"That key is already in the contacts, as {have.get('adv_name') or '(no name)'}. Nothing was changed.")
        twin = next((c for c in self.contacts.values() if c.get("adv_name", "").lower() == name.lower()), None)
        if twin:
            raise Problem(f"Not added. {twin['adv_name']} is already in the contacts with a different key ({twin['public_key'][:8]}...).\n"
                          "If this is another station, give it a different name.")
        heard = self.ears.node_key(name) if kind == 1 else ""
        await self.radio.ask("add_contact", {
            "public_key": key, "adv_name": name, "type": kind, "flags": 0, "out_path": "", "out_path_len": -1,
            "out_path_hash_mode": -1, "last_advert": 0, "adv_lat": 0.0, "adv_lon": 0.0})
        c = await self.radio.person(key)             # what the radio really has now
        if c is None:
            raise Problem(f"The radio didn't add {name}. Its contact list may be full.")
        self.say(f"   Added {c['adv_name']} to the radio's contacts.")
        if kind == 2 or kind == 3:
            self.ears.contact_names[key[:4]] = c["adv_name"]
            self.say(f"   /find {c['adv_name']} plans a path to it, and /login {c['adv_name']} logs in.")
            return
        self.ears.s.note_node(c["adv_name"], key, kind)
        if heard and heard != key:
            self.say(f"   Check the key. A station with that name has been heard, and its key starts {heard[:8]}, not {key[:8]}.")
        if kind == 1:
            self.say("   They need your contact too. /my-contact-info produces it.")

    async def do_my_contact_info(self, _rest):
        if len(self.store.me_key) != 64:
            raise Problem("The radio didn't report its public key.")
        self.give({"adv_name": self.name, "public_key": self.store.me_key.lower(), "type": 1})

    def name_for(self, key):
        """A contact's name, even if this radio doesn't have them."""
        return self.contacts.get(key, {}).get("adv_name") or self.book_name(key) or key[:8]

    def differ(self, name, but=""):
        """The contacts with their own number for a delivery setting: [(name, number)]."""
        return sorted((self.name_for(k), d[name]) for k, d in self.settings["own"].items() if name in d and k != but)

    def delivery(self, name, rest):
        """/tries, /switch, /floodtries and /floodafter: show one, or change it for one contact
        or for all of them."""
        low, top, words = DELIVERY[name]
        w = rest.lower().split()
        everyone = bool(w) and w[0] == "all"
        w = w[1:] if everyone else w
        if len(w) > 1 or w and not (w[0].isdecimal() and low <= int(w[0]) <= top):
            n = DEFAULTS[name] or 2
            raise Problem(f"Give a number from {low} to {top}, as in /{name} {n} for one contact, or /{name} all {n} for all.\n"
                          "/target NAME selects the contact.")
        who = key = ""
        if not everyone and self.ears.cur:
            a = self.whom()
            if self.kind_of(a.key, a.who) == 2:
                if w:
                    raise Problem(f"{a.who} is a repeater, which doesn't accept messages.\n"
                                  f"/target NAME selects a person, and /{name} all {w[0]} is for all contacts.")
            elif w:
                who, key = a.who, self.person_key(a.who)
            elif a.key in self.contacts:
                who, key = a.who, a.key
        elif w and not everyone:
            raise Problem(f"No contact is selected. Use /target NAME first, or /{name} all {w[0]} for all contacts.")
        own, was = self.settings["own"], []
        if w and everyone:
            was = [x for x in self.differ(name) if x[1] != int(w[0])]
            self.settings[name] = int(w[0])
            for k in list(own):
                own[k].pop(name, None)
        elif w:
            own.setdefault(key, {})[name] = int(w[0])
            if int(w[0]) == self.settings[name]:
                del own[key][name]
        if w:
            self.settings["own"] = {k: d for k, d in own.items() if d}
            self.save_settings()

        def show(n):
            return str(n) if n else "0 (never)"

        def each(pairs):
            bits = [f"{a} ({n})" for a, n in pairs]
            return " and ".join([", ".join(bits[:-1]), bits[-1]] if len(bits) > 1 else bits)
        now, every = self.limit(name, key), self.settings[name]
        others = self.differ(name, key)
        self.say(f"   {words}: {show(now)} for "
                 + ("all contacts" if not key else f"{who} and all others" if now == every else f"{who}, {show(every)} for all others")
                 + (f", except {each(others)}" if others else "") + ".")
        if was:
            self.say(f"   It replaces what was set separately for {each(was)}.")

    async def do_tries(self, rest):
        self.delivery("tries", rest)

    async def do_switch(self, rest):
        self.delivery("switch", rest)

    async def do_floodtries(self, rest):
        self.delivery("floodtries", rest)

    async def do_floodafter(self, rest):
        self.delivery("floodafter", rest)

    # paths: the work is paths.py's
    def full_name(self, typed):
        """The one person a typed name means: a full name wins, then part of one if it fits
        only one person. Your contacts come first, then your path list, then anyone heard."""
        q = " ".join(typed.lower().split())
        if not q:
            raise Problem("No name was given.")
        listed = {}
        with contextlib.suppress(ps.StoreError):
            listed = ps.load().contacts
        c, problem = self.find_contact(typed)
        if c and " ".join(c["adv_name"].lower().split()) == q:
            return c["adv_name"]
        exact = [x for x in self.contacts.values() if " ".join(x.get("adv_name", "").lower().split()) == q]
        if len(exact) == 1:                # a repeater, say
            return exact[0]["adv_name"]
        heard, trouble = self.ears.find_person(typed)
        for n in [*listed, heard or ""]:
            if " ".join(n.lower().split()) == q:
                return n
        if c:
            return c["adv_name"]
        if "matches several" in problem:
            raise Problem(problem)
        part = [n for n in listed if q in n.lower()]
        if len(part) == 1:
            return part[0]
        if heard:
            return heard
        if len(part) > 1:
            raise Problem(f"'{typed.strip()}' matches several: {', '.join(part[:8])}. Give more of the name.")
        if "matches several" not in trouble:
            with contextlib.suppress(Problem):
                return self.any_contact(typed, (2, 3, 4))["adv_name"]
            if any(q in x.get("adv_name", "").lower() for x in self.contacts.values()):
                self.any_contact(typed, (2, 3, 4))         # says which ones it could be
        raise Problem(trouble if "matches several" in trouble else problem)

    def key_of(self, name):
        """Someone's key, from their full name."""
        c = next((c for k in (1, 3, 2, 4) for c in self.contacts.values()
                  if c.get("type") == k and c.get("adv_name") == name), None)
        if c:
            return c["public_key"].lower()
        with contextlib.suppress(ps.StoreError):      # listed under a name they've since changed
            k = ps.load().contacts.get(name, {}).get("key")
            if k:
                return k
        return self.ears.node_key(name)

    def whom(self, rest=""):
        """What paths.py needs to know: exactly who it's about."""
        name = self.full_name(rest) if rest else self.ears.cur
        if not name:
            raise Problem("No contact is selected. Use /target NAME or /to NAME first.")
        key = self.key_of(name)
        return SimpleNamespace(who=self.book_name(key, name) or name, key=key, exact=True, radio=self.name, all=False)

    def note_kind(self, a):
        """Note in the path list that someone on it is a repeater."""
        if self.kind_of(a.key, a.who) == 2:
            def work():
                with ps.change() as book:
                    if a.who in book.contacts:
                        book.contacts[a.who]["kind"] = 2
            self.files(work)

    def flood_to(self, key, on):
        """Remember that messages to someone should flood, or that they needn't any more."""
        now = self.settings["flood"]
        if (key in now) != on:
            self.settings["flood"] = now + [key] if on else [k for k in now if k != key]
            self.save_settings()

    def words(self, name, rest, need=1):
        w = rest.split()
        if len(w) < need:
            raise Problem(f"Usage: {HELP[name][0]}   (See /help {name}.)")
        return w

    async def do_paths(self, rest):
        w = rest.split()
        everything = bool(w) and w[-1].lower() in ("all", "--all")
        a = self.whom(" ".join(w[:-1] if everything else w))
        book = pl.open_book()
        if a.who not in book.contacts:
            raise Problem(f"There are no paths for {a.who}. /find plans some, and /add adds one.")
        pl.show_list(book, a.who, everything)
        if a.key in self.settings["flood"]:
            self.say("Messages go by flood, as set with /set flood, until the radio learns a path or you /set one.")

    async def do_show(self, rest):
        w = self.words("show", rest)
        a, book = self.whom(), pl.open_book()
        who = pl.person(book, a)
        pl.show_one(book, who, *pl.pick(book, who, w, "show"))

    def split_add(self, rest):
        """(whose list, the words after the name) from what follows /add."""
        def path_first(text):
            w = (text.split() or [""])[0].strip(",").lower()
            return w == "direct" or all(re.fullmatch("(?:[0-9a-f]{2}){1,3}", h) for h in w.split(","))

        colons = [(rest[:m.start()].strip(), rest[m.end():].strip()) for m in re.finditer(":", rest)]
        colons = [(name, after) for name, after in colons if name]
        problem = None
        for name, after in sorted(colons, key=lambda x: not path_first(x[1])):
            if path_first(name) and not path_first(after):
                continue                   # just a colon in a note
            try:
                return self.whom(name), after.split()
            except Problem as e:
                problem = problem or e
        if path_first(rest):
            return self.whom(), rest.split()
        if problem:
            raise problem
        at = next((i for i, w in enumerate(rest.split()) if "," in w and path_first(w)), 0)
        if at:
            w = rest.split()
            raise Problem(f"Not added. The name needs a colon after it:\n"
                          f"/add {' '.join(w[:at])}: {' '.join(w[at:])}")
        return self.whom(), rest.split()

    def add(self, command, rest, side):
        self.words(command, rest)
        a, words = self.split_add(rest)
        if not words:
            raise Problem(f"No path was given for {a.who}. See /help {command}.")
        pl.cmd_add(a, words, side)
        self.note_kind(a)
        now = self.whom().who
        if a.who != now:
            self.say(f"   Path commands still apply to {now}. To use this path: /target {a.who}")

    async def do_add(self, rest):
        self.add("add", rest, "to")

    async def do_addfrom(self, rest):
        self.add("addfrom", rest, "from")

    async def do_note(self, rest):
        w = self.words("note", rest)
        pl.cmd_note(self.whom(), w if len(w) > 1 else w + [""])

    async def do_good(self, rest):
        pl.cmd_status(self.whom(), self.words("good", rest), "good")

    async def do_candidate(self, rest):
        pl.cmd_status(self.whom(), self.words("candidate", rest), "candidate")

    async def do_retire(self, rest):
        pl.cmd_status(self.whom(), self.words("retire", rest), "retired")

    async def do_remove(self, rest):
        w, a = self.words("remove", rest), self.whom()
        if a.key in self.contacts and not (self.dm and self.dm["key"] == a.key) and a.who in pl.open_book().contacts:
            c = await self.radio.person(a.key)      # so it knows which path is set now
            self.files(lambda: self.know(a.who, a.key, c, pt.stored_path(c)))
        pl.cmd_remove(a, w)

    async def do_copy(self, rest):
        pl.cmd_copy(self.whom(), self.words("copy", rest))

    async def do_rename(self, rest):
        pl.cmd_rename(self.words("rename", rest, 2))

    def person_key(self, who):
        """The radio's contact for someone the path commands are about."""
        with contextlib.suppress(ps.StoreError):
            k = ps.load().contacts.get(who, {}).get("key")
            if k in self.contacts:
                return k
        k = self.key_of(who)
        if k not in self.contacts:
            raise Problem(f"{who} isn't in the radio's contacts. /add-contact adds a contact.")
        return k

    def choose(self, who):
        """The path /set picks by itself: (path, why)."""
        now = time.time()
        with contextlib.suppress(ps.StoreError):
            book = ps.load()
            if who in book.contacts:
                for e, tries, _s in pl.ranked(book, who, "to", ps.read_results(), False):
                    ok, _n, last, _l = ps.tally(tries, now - SET_FRESH_HOURS * 3600)
                    if ok:
                        return e["path"], f"the best proven path, which last worked {pl.when(last)}"
        mine, _theirs, src = self.ears.best_paths(who)
        if mine is not None:
            return ",".join(mine) or "direct", f"source: {src}"
        raise Problem(f"No path to {who} has worked in the last {SET_FRESH_HOURS} hours, and none has been heard.\n"
                      "To choose one yourself: /paths, then /set N")

    async def do_set(self, rest):
        w = rest.split()
        if rest.lower() == "flood":
            await self.set_flood()
            return
        by_number = len(w) == 1 and w[0].lstrip("#").isdigit() and len(w[0]) <= 3
        a = self.whom("" if by_number else rest)
        key = self.person_key(a.who)
        if by_number:
            book = pl.open_book()
            path, _e, why = pl.path_to_set(book, pl.person(book, a), w)
        else:
            path, why = self.choose(a.who)
        await self.set_path_for(a.who, key, path, why, a)

    async def set_path_for(self, who, key, path, why="", a=None):
        """Set the radio's path to someone, and note it. a: given by /set; /accept has none."""
        taken = a is None
        a = a or SimpleNamespace(who=who, key=key)
        if self.dm and self.dm["key"] == key:
            before, self.dm["home"] = self.dm["home"], path      # it's set when the message is done
            late = " It takes effect when the current message is finished."
        else:
            before = pt.stored_path(await self.radio.person(key))
            if path != before and not await self.radio.set_path(key, path):
                raise Problem("The radio didn't accept that path. /status shows whether it's connected.")
            late = ""

        def work():
            with ps.change() as book:
                book.add_contact(a.who, key)
                book.add_path(a.who, "to", path, "mirror", status="heard")
            return pl.note_radio(a.who, self.name, self.contacts[key], before or "flood", path)
        self.files(work)
        self.note_kind(a)
        self.flood_to(key, False)
        e = ps.load().by_path(a.who, "to", path)
        self.say(f"   {self.name}'s path to {a.who} is {'already' if path == before else 'now'} path {e['no']}: {path}"
                 + (f"\n   {why[0].upper()}{why[1:]}." if why else "") + (f"\n  {late}" if late else ""))
        if path != before and self.kind_of(key) == 1 and not taken:
            self.say("   /post suggests the mirror to them.")

    async def set_flood(self):
        a = self.whom()
        key = self.person_key(a.who)
        if self.dm and self.dm["key"] == key:
            before, self.dm["home"] = self.dm["home"], None
            has = "will have no path"
            late = " when the current message is finished"
        else:
            before = pt.stored_path(await self.radio.person(key))
            if before is not None and not await self.radio.clear_path(key):
                raise Problem("The radio didn't clear that path. /status shows whether it's connected.")
            has, late = "now has no path" if before else "has no path", ""
        self.flood_to(key, True)

        def work():
            with ps.change() as book:
                book.add_contact(a.who, key)
            pl.note_radio(a.who, self.name, self.contacts[key], before or "flood", "flood")
        self.files(work)
        self.say(f"   {self.name} {has} to {a.who}{late}"
                 + (f". Previously {before}." if before else "."))
        n = self.limit("floodtries", key)
        self.say(f"   Messages to them go by flood, up to {n} time{'s' if n != 1 else ''} each, until the radio learns a path "
                 "or you /set one.")

    # listening: the work is listen.py's
    async def do_heard(self, rest):
        if not rest and not self.ears.cur:
            raise Problem("Name a station, as in /heard sam")
        who, problem = self.ears.find_person(rest)
        if who is None:
            raise Problem(problem)
        self.ears.report(who)

    # finding paths: the working out is finder.py's
    def my_evidence(self, who):
        """What your own radio and list know, for finder.py."""
        t = time.time()
        half = ln.LINK_HALF_LIFE_DAYS * 86400
        links = {}
        for k, r in list(self.store.links.items()):
            n = round(ln.faded(r[0], r[1], half, t))
            if n:
                links[tuple(k.split(">"))] = [n, r[1]]
        hearers = {i: list(e) for i, e in self.ears.hearers(who).items()}
        results = ps.read_results()
        with contextlib.suppress(ps.StoreError):
            c = ps.load().contacts.get(who, {})
            for e in c.get("to", []):      # a path that has worked ends at a repeater that reaches them
                ok, _n, worked, _l = ps.tally(ps.results_for(results, who, c.get("key", ""), "to", e))
                if ok and ps.hops_of(e["path"]):
                    x = hearers.setdefault(ps.hops_of(e["path"])[-1][:4], [0, 0])
                    x[0], x[1] = x[0] + ok, max(x[1], worked)
        return {"links": links, "hearers": hearers, "names": {**self.store.names, **self.ears.contact_names}}

    def finding_now(self, text):
        self.finding = text
        self.redraw()

    async def do_find(self, rest):
        w = rest.replace(",", " ").split()
        what = w[0].lower() if w else ""
        if what == "stop" and len(w) == 1:
            if not self.trying:
                raise Problem("No paths are being tried.")
            self.trying = "stop"
            self.say("   Stopping after the current path.")
        elif what == "try":
            self.find_try([x.upper() for x in w[1:]])
        elif what == "add":
            self.find_add([x.upper() for x in w[1:]])
        else:
            m = re.fullmatch(r"(?:(.*?)\s+)?(?:through|thru|via)\s+(.+)", " " + rest, re.I)
            name, through = ((m.group(1) or "").strip(), m.group(2)) if m else (rest, "")
            if self.finding:
                raise Problem("A search is already in progress.")
            if not (self.args.home or ln.HOME):
                raise Problem("/find requires a home repeater, which /setup sets.")
            through = [x for x in re.split(r"[,]+", through) if x.strip()]
            try:
                a = self.whom(name)
            except Problem as e:
                if not name or "matches several" in str(e):
                    raise
                self.finding = f"Looking up {name}"
                self.background(self.find_unknown(name, through, str(e)))
                return
            self.finding = f"Planning paths to {a.who}"
            self.background(self.find(a, through))
            self.say(f"   Planning paths to {a.who} in the background. This takes a minute or two.")

    async def find_unknown(self, name, through, problem):
        """/find for someone who isn't in the contacts: a repeater the analyzer knows, perhaps."""
        hits = await self.apart(self.finder.search, name)
        hits = [n for n in hits or [] if n["role"] == "repeater"]
        live = [n for n in hits if time.time() - n["heard"] < 86400] or hits
        if len(live) != 1:
            self.finding_now("")
            self.say("   " + (f"'{name}' matches several: {', '.join(n['id'] + ' (' + n['name'] + ')' for n in live[:8])}. Use the ID."
                              if live else problem))
            return
        n = live[0]
        self.known_kinds[n["key"]] = 2
        who = n["name"] or n["id"]
        a = SimpleNamespace(who=self.book_name(n["key"], who) or who, key=n["key"], exact=True, radio=self.name, all=False)
        self.say(f"   Planning paths to {who} ({n['id']}), a repeater, in the background. This takes a minute or two.")
        await self.find(a, through)

    async def find(self, a, through):
        try:
            home = (self.args.home or ln.HOME).lower()[:4]
            listed, skip = {}, set()
            with contextlib.suppress(ps.StoreError):
                c = ps.load().contacts.get(a.who, {})
                results = ps.read_results()
                for side in ps.SIDES:
                    for e in c.get(side, []):
                        if e["status"] == "retired":
                            skip.add(e["path"])
                        ok, n, _w, _l = ps.tally(ps.results_for(results, a.who, c.get("key", ""), side, e))
                        listed[(side, e["path"])] = f"path {e['no']}" + (f", {ok} of {n} tries acknowledged" if n else "")
            evidence = self.my_evidence(a.who)
            loop = asyncio.get_running_loop()

            def progress(text):
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(self.finding_now, f"Planning paths to {a.who}: {text}")
            self.finder.progress = progress

            def work():                    # an answer in words is an answer too
                try:
                    return self.finder.look(a.who, a.key, home, evidence, through, skip, self.kind_of(a.key, a.who) == 2)
                except fd.NoLuck as e:
                    return str(e)
            was = self.analyzer
            got = await self.apart(work)
            if got is None:
                self.say(f"   No paths were planned to {a.who}. Analyzer: {self.analyzer}.")
                return
            if isinstance(got, str):
                self.analyzer = was
                self.say("   " + got)
                return
            if got.get("trouble"):         # it planned without the analyzer
                self.analyzer = f"no answer at {ln.clock(time.time())}: {got['trouble']}"
            self.show_ideas(a, got, listed, skip)
        finally:
            self.finding_now("")

    def show_ideas(self, a, got, listed, skip):
        first = pl.first(a.who)
        letters = iter("ABCDEFGHIJKLMNOP")
        self.ideas = {"who": a.who, "key": a.key, "paths": {}}

        def show(ideas, side):
            for x in ideas:
                k = next(letters)
                self.ideas["paths"][k] = (side, x["path"])
                on = listed.get((side, x["path"]))
                self.say(f"   {k}  {x['path']}   ({'estimate: ' if k == 'A' else ''}{x['chance']:.0%}{'; ' + on if on else ''})")
                if x["why"]:
                    self.say(f"         {x['why']}")
        self.say("")
        last = got["through"][-1] if got["through"] else ""
        to = [x for x in got["to"] if not x["group"]]
        on = [x for x in got["to"] if x["group"]]
        for n in got["notes"]:
            self.say(f"   {n}")
        if got["to"] or got["from"]:
            names = [n for i, n in got["names"].items() if n != i]
            if names:
                self.say(f"   {', '.join(sorted(names))}")
        self.say(f"Paths from you to {a.who}{f' through {last}' if last else ''}:")
        show(to, "to")
        if on:
            self.say(f"   Continuing beyond {last}, to a repeater known to hear {first}:")
            show(on, "to")
        if not got["to"]:
            self.say("   (none)")
        if got["from"]:
            self.say(f"Paths from {a.who} to you:")
            show(got["from"], "from")
        if skip:
            self.say("Retired paths are left out.")
        if got["to"]:
            self.say(f"Nothing was transmitted. /find try tests {'them' if len(got['to']) > 1 else 'it'} with "
                     f"{'traces' if self.kind_of(a.key, a.who) == 2 else 'short messages'}"
                     f"{', best first' if len(got['to']) > 1 else ''}.")

    def idea(self, letter):
        if self.ideas is None:
            raise Problem("No paths have been planned. /find NAME plans some.")
        if letter not in self.ideas["paths"]:
            has = ", ".join(self.ideas["paths"]) or "none"
            raise Problem(f"There is no path {letter}. The latest, for {self.ideas['who']}: {has}.")
        return self.ideas["paths"][letter]

    def find_add(self, letters):
        if not letters:
            raise Problem("Give a letter, as in /find add B")
        todo = [(k, *self.idea(k)) for k in dict.fromkeys(letters)]
        who = self.ideas["who"]
        for k, side, path in todo:
            with ps.change() as book:
                book.add_contact(who, self.ideas["key"])
                e, new = book.add_path(who, side, path, "/find", status="heard")
                if self.kind_of(self.ideas["key"], who) == 2:
                    book.contacts[who]["kind"] = 2
            self.say(f"   {k} is {'now' if new else 'already'} path {e['no']}, "
                     f"{f'you to {who}' if side == 'to' else f'{who} to you'}: {path}")
            if side == "from" and self.kind_of(self.ideas["key"], who) == 1:
                self.say(f"   /post {e['no']} suggests it to them" + (f", after /target {who}." if self.whom().who != who else "."))

    def find_try(self, letters):
        if self.trying:
            raise Problem("Paths are already being tried. /find stop ends that.")
        if self.ideas is None:
            self.idea("A")                 # says there are none
        letters = list(dict.fromkeys(letters)) or [k for k, (side, _p) in self.ideas["paths"].items() if side == "to"]
        todo = [(k, *self.idea(k)) for k in letters]
        theirs = [k for k, side, _p in todo if side == "from"]
        if theirs and self.kind_of(self.ideas["key"], self.ideas["who"]) == 2:
            raise Problem(f"{theirs[0]} runs from the repeater to you. A trace along one of your paths tests both directions.")
        if theirs:
            raise Problem(f"{theirs[0]} runs from them to you, so only they can try it. To suggest it to them:\n"
                          f"/find add {theirs[0]}, then /post and the number it gets.")
        if not todo:
            raise Problem("The latest search found no path to try.")
        if not self.radio.connected():
            raise Problem("The radio isn't connected.")
        who = self.ideas["who"]
        if self.kind_of(self.ideas["key"], who) == 2:
            self.trying = True
            self.say(f"   Tracing {', '.join(k for k, *_x in todo)}: up to {rm.TRACE_TRIES} traces each"
                     f"{', ending at the first that returns' if len(todo) > 1 else ''}. /find stop ends the run.")
            self.background(self.run_traces(who, self.ideas["key"], [(k, p) for k, _s, p in todo]))
            return
        key = self.person_key(who)
        self.trying = True
        self.say(f"   Testing {', '.join(k for k, *_x in todo)}: up to {FIND_TRIES} tries each"
                 f"{', ending at the first ACK' if len(todo) > 1 else ''}. {who} will see \"{ln.fp.MESSAGE_TEXT}\" messages.")
        self.say("   /kill abandons the current path, and /find stop ends the run.")
        self.background(self.run_tries(who, key, [(k, p) for k, _s, p in todo]))

    async def run_tries(self, who, key, todo):
        """Try suggestions one at a time. Each is queued like any message, so yours get their turn."""
        name = self.contacts[key]["adv_name"]
        tried, won, stopped = [], None, False
        try:
            for k, path in todo:
                if self.trying == "stop":
                    stopped = True
                    break
                with ps.change() as book:
                    book.add_contact(who, key)
                    book.add_path(who, "to", path, "/find", status="heard")
                m = {"key": key, "name": name, "text": ln.fp.MESSAGE_TEXT, "id": f"find{int(time.time() * 1000)}",
                     "printed": self.printed, "live": "", "home": None, "test": path, "label": k,
                     "done": asyncio.get_running_loop().create_future()}
                self.log(chat=name, key=key, id=m["id"], me=True, text=f"{m['text']} (/find, along {path})")
                self.outbox.put_nowait(m)
                await m["done"]
                if m.get("tried"):
                    tried.append((k, ps.hops_of(path), m["tried"]))
                if m.get("worked"):
                    won = (k, path)
                    break
        finally:
            self.trying = False
        if won:
            e = ps.load().by_path(who, "to", won[1])
            here = self.whom().who == who
            self.say(f"   {won[0]} works, and is path {e['no']} on the list. To set it: "
                     f"{'' if here else f'/target {who}, then '}/set {e['no']}")
            return
        if stopped:
            self.say("   Run ended.")
        if not tried:
            return
        if not stopped:
            self.say("   No ACK was received." + (" The analyzer will be asked how far the tries got." if self.has_analyzer() else ""))
        if not self.has_analyzer():
            return
        await asyncio.sleep(FIND_REPORT_SECONDS)
        far = await self.apart(fd.what_happened, tried, self.store.me_key.lower(), key)
        if far is None:
            self.say(f"   How far the tries got isn't known. Analyzer: {self.analyzer}.")
            return
        self.say(f"   Analyzer: how far the tries to {who} got:")
        for k, text in far.items():
            self.say(f"      {k}: {text}.")
        if any(x.startswith("delivered") or "last repeater" in x for x in far.values()):
            self.say(f"   The problem may be {pl.first(who)}'s path to you. /post suggests the mirror of yours.")

    async def do_node(self, rest):
        if len(rest) < 2:
            raise Problem("Give a name or an ID, as in /node hilltop")
        self.need_analyzer()
        self.say(f"   Looking up {rest}...")
        self.background(self.node(rest))

    async def node(self, query):
        hits = await self.apart(self.finder.search, query)
        if hits is None:
            self.say(f"   {query} wasn't looked up. Analyzer: {self.analyzer}.")
            return
        home = (self.args.home or ln.HOME or "").lower()[:4]
        here = next((n["at"] for n in self.finder.nodes() if n["id"] == home and n["at"]), None)
        if not hits:
            self.say(f"   The analyzer has no node matching '{query}'. It drops a node after about a month without hearing it.")
        for n in hits[:10]:
            far = f", {ln.fp.miles_between(here, n['at']):.1f} miles from {home}" if here and n["at"] and n["id"] != home else ""
            self.say(f"   {n['id']}  {n['name'] or '(no name)'}, {n['role'] or 'unknown type'}: "
                     f"last heard {fd.ago(n['heard']) if n['heard'] else 'never'}"
                     + (f", first seen {pl.when(n['first'])}" if n["first"] else "") + far)
        if len(hits) > 10:
            self.say(f"   ...and {len(hits) - 10} more. Give more of the name to narrow it.")
        # A repeater on the path list by a like name that's no longer around: replaced?
        live = [n for n in hits if n["role"] == "repeater" and time.time() - n["heard"] < 86400]
        with contextlib.suppress(ps.StoreError):
            book = ps.load()
            used = Counter(h[:4] for c in book.contacts.values() for s in ps.SIDES for e in c[s]
                           if e["status"] != "retired" for h in ps.hops_of(e["path"]))
            around = {n["id"] for n in self.finder.nodes() if time.time() - n["heard"] < 86400}
            names = {**self.store.names, **self.ears.contact_names, **book.names}
            for i, n in used.items():
                if len(live) == 1 and i != live[0]["id"] and i not in around and query.lower() in names.get(i, "").lower():
                    self.say(f"   {i} ({names[i]}) is in {n} listed path{'s' if n > 1 else ''}, but is apparently off the air. "
                             f"If {live[0]['id']} replaced it: /rename {i} {live[0]['id']}")

    async def do_version(self, rest):
        self.say(f"   mesh-path {VERSION}")
        try:
            with open(NOTES_FILE, encoding="utf-8-sig") as f:
                text = f.read()
        except OSError:
            self.say("   RELEASE_NOTES.txt isn't in the folder.")
            return
        parts = re.split(r"(?m)^(?=Version )", text)[1:]
        if rest.lower() != "all":
            parts = [p for p in parts if p.split()[1].rstrip(",") == VERSION]
        self.say("\n" + "\n".join(p.rstrip() + "\n" for p in parts).rstrip())

    async def do_target(self, rest):
        if not rest:
            self.say(f"   Path commands apply to {self.ears.cur or 'no one. /target NAME selects a contact'}.")
            return
        self.ears.cur = who = self.full_name(rest)
        self.say(f"   Path commands now apply to {who}. Current conversation: {self.chat[-1]}.")

    async def do_monitor(self, rest):
        if rest.lower() in ("off", "stop", "none"):
            self.say(f"   Stopped monitoring {self.ears.monitor}." if self.ears.monitor else "   No station is being monitored.")
            self.ears.monitor = None
            return
        who, problem = self.ears.find_person(rest)
        if who is None:
            raise Problem(problem)
        self.ears.monitor = who
        self.say(f"   Monitoring {who}: every copy of every packet, marked >>. /monitor off stops.")

    async def do_who(self, _rest):
        self.ears.who_report()

    async def do_map(self, _rest):
        self.ears.map_report()

    async def do_compare(self, _rest):
        self.need_analyzer()
        self.background(asyncio.to_thread(self.ears.compare))

    async def do_all(self, _rest):
        self.ears.show_all = not self.ears.show_all
        self.say("   Showing every packet received. /all again stops." if self.ears.show_all
                 else "   Showing messages only.")

    async def do_status(self, rest):
        if rest:
            self.remote_status(rest)
            return
        s = self.settings
        self.say(f"   mesh-path {VERSION}")
        self.say(f"   Radio: {self.name}, {'connected' if self.radio.connected() else 'not connected (retrying)'}. "
                 + (f"{self.ears.count:,} packet{'s' if self.ears.count != 1 else ''} received this run, the last {ln.ago(self.ears.last_heard)}."
                    if self.ears.count else "No packets received this run."))
        self.say(f"   Conversation: {self.chat[-1]}. Path commands apply to: {self.ears.cur or 'no one'}."
                 + (f" Monitoring: {self.ears.monitor}." if self.ears.monitor else ""))
        self.say(f"   Tries: {s['tries']}, rotating to other good paths after {s['switch']}. Floods: {s['floodtries']} with no path, "
                 f"{s['floodafter'] or 'none'} after paths fail.")
        own = sorted((self.name_for(k), " ".join(f"/{n} {d[n]}" for n in DELIVERY if n in d)) for k, d in s["own"].items())
        if own:
            self.say("   Set separately: " + "; ".join(f"{who} ({what})" for who, what in own) + ".")
        self.say("   Sounds: " + {"on": "private messages and the current channel", "dm": "private messages only", "off": "none"}[s["sound"]]
                 + f". Volume: {s['volume']}.")
        inside = [self.contacts[k]["adv_name"] for k in self.logins if k in self.contacts]
        if inside:
            self.say(f"   Logged in to: {', '.join(inside)}.")
        self.say(f"   Channels: {', '.join(self.channels) or 'none'}. Muted: {', '.join(s['muted']) or 'none'}.")
        self.say("   Analyzer: " + ("none (/setup adds one)" if not self.settings["analyzer"] else self.analyzer if self.settings["analyzer_key"]
                                         else "not used, for lack of a key (/setup)") + ".")
        if self.dm:
            self.say(f"   {self.dm['live']}. Queued behind it: {self.outbox.qsize()}.")

    # ----- running
    async def keeper(self):
        """Once a second: finish "Heard by", keep the connection up, save, tidy."""
        saved = tidied = time.time()
        tried = checked = 0.0
        while True:
            await asyncio.sleep(1)
            t = time.time()
            if self.heard and t - self.heard["last"] >= HEARD_WAIT_SECONDS:
                self.finish_heard()
                self.redraw()
            if t - saved >= SAVE_MINUTES * 60:
                saved = t
                self.store.save()
            if t - tidied >= 86400:
                tidied = t
                self.files(self.tidy)
            quiet = t - max(self.ears.last_heard, checked)
            if self.radio.connected() and quiet > CHECK_MINUTES * 60:
                checked = t
                if await self.radio.ask("send_device_query") is None and \
                        await self.radio.ask("send_device_query") is None:
                    self.radio.lost = True
            if not self.radio.connected():
                if self.down is None:
                    self.down = t
                    if self.restarting:
                        tried = t                  # give it a moment to start up
                    else:
                        self.say(f"[{ln.clock(t)}] The connection to the radio was lost. Retrying every {RECONNECT_SECONDS} s.")
                if t - tried >= (min(8, RECONNECT_SECONDS) if self.restarting else RECONNECT_SECONDS):
                    async with self.radio.lock:
                        ok = await self.radio.reopen()
                    tried = time.time()
                    if ok:
                        away = tried - self.down
                        self.say(f"[{ln.clock(tried)}] Reconnected after "
                                 + (f"{away:.0f} s." if away < 90 else f"{away / 60:.0f} min."))
                        self.down, checked, self.restarting = None, tried, False
                        await self.set_clock()
                        self.fetch.set()

    def tidy(self):
        with ps.change() as book:
            book.drop_stale_heard(ps.read_results())
            book.add_mirrors()

    async def set_clock(self):
        """The app sets the radio's clock when it connects; this has to do it instead."""
        r = await self.radio.ask("get_time")
        there = (r.payload or {}).get("time") if r is not None else None
        if isinstance(there, int) and time.time() - there > 20:
            await self.radio.ask("set_time", int(time.time()))

    async def start(self):
        """Connect and get ready. Returns False if it can't."""
        self.say(f"mesh-path {VERSION}   (/version shows the release notes)")
        odd = [f"{m.__name__}.py ({getattr(m, 'VERSION', 'older')})" for m in (st, rm, sh, fd, ln, ps, pl, pt, ln.fp)
               if getattr(m, "VERSION", "older") != VERSION]
        if odd:
            self.say(f"   These files are from a different version: {', '.join(odd)}.\n"
                     "   Copy all the files from one zip into the folder.")
        self.load_settings()
        self.use_settings()
        try:
            ps.load()
        except ps.StoreError as e:
            self.say(e)
            return False
        self.store.load()
        try:
            mc = await pt.choose_and_connect(self.args)
        except Exception as e:
            self.say(f"Bluetooth error: {e}\nCheck that Bluetooth is on, and that no other app is connected to the radio.")
            return False
        if mc is None:
            return False
        info = mc.self_info or {}
        self.name = info.get("name") or "your radio"
        self.say(f"Connected to {pt.radio_text(info)}.")
        got, problem = await pt.load_contacts(mc)
        self.contacts = {k.lower(): c for k, c in (got or {}).items()}
        if problem:
            self.say(f"   The contact list is incomplete: {problem}.")
        self.store.me_key, self.store.me_name = info.get("public_key", ""), self.name
        self.ears = Ears(self, self.store, self.contacts, self.store.me_key, self.name,
                         SimpleNamespace(home=self.args.home, target=self.settings["person"], all=False, debug=self.args.debug))
        for i, n in self.ears.contact_names.items():
            if n:
                self.store.names.setdefault(i, n)
        c, _p = self.find_contact(self.settings["person"])
        self.ears.cur = c["adv_name"] if c else self.settings["person"]
        self.radio.attach(mc)
        await self.read_channels()
        self.chat = ("#", self.main_channel())
        await self.set_clock()
        r = await self.radio.ask("send_device_query")
        self.device = r.payload if r is not None and isinstance(r.payload, dict) else {}

        def catch_up():
            self.tidy()
            for r in ps.read_results():
                if r.get("kind") == "heard":
                    self.sights.setdefault((r["who"], r["path"]), set()).add(r.get("msg"))
        self.files(catch_up)
        if c and self.book_name(c["public_key"].lower(), c["adv_name"]):
            now = await self.radio.person(c["public_key"].lower())
            self.files(lambda: self.know(self.book_name(c["public_key"].lower(), c["adv_name"]),
                                         c["public_key"].lower(), now, pt.stored_path(now)))
        self.say(f"Channels: {', '.join(self.channels) or 'none'}.")
        main = self.settings["start_in"]
        if main and self.channel(main) is None:
            self.say(f"   Your radio doesn't have {main}" + (", so its messages can be read but not sent." if main.startswith("#") else "."))
            self.say(f"   /to {main} offers to add it." if main.startswith("#") else "   /add-channel adds one.")
        if self.device.get("path_hash_mode") == 0:
            self.say("   The path hash size is 1 byte, so the paths your messages take can't be read with certainty.")
            self.say("   /hash 2 corrects that. See /help hash.")
        if self.settings["analyzer"] and not self.settings["analyzer_key"] and self.settings["setup"]:
            self.say("   The analyzer requires your own key, which /setup asks for. It isn't used without one.")
        if self.settings["setup"]:
            self.say("Text goes to the conversation at the prompt. /help lists the commands.")
            self.say("")
        self.fetch.set()
        return True

    def use_settings(self):
        """Give the other files what /setup saved."""
        s = self.settings
        ln.HOME, ln.TARGET, ln.CHANNEL = s["home"], s["person"], s["start_in"] or "Public"
        ln.fp.LOOKOUT, ln.fp.ANALYZER_URL, ln.fp.ANALYZER_KEY = s["home"], s["analyzer"], s["analyzer_key"]
        pt.ANALYZER_URL, pt.ANALYZER_KEY = s["analyzer"], s["analyzer_key"]
        self.finder = fd.Finder()
        if self.ears is not None:
            c, _p = self.find_contact(s["person"])
            self.ears.cur = c["adv_name"] if c else s["person"]
            if s["start_in"].startswith("#"):
                self.ears.add_key(s["start_in"], ln.hashtag_secret(s["start_in"]))

    async def stop(self):
        for t in list(self.tasks):
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        if self.heard:
            self.finish_heard()
        while not self.outbox.empty():
            m = self.outbox.get_nowait()
            if m.get("test"):
                continue
            self.say(f"   Not sent to {m['name']}: {quoted(m['text'])}")
            self.log(re=m["id"], result="Not sent: the program was stopped")
        if self.ears:
            self.store.save()
        await self.radio.close()
        self.say("Saved and disconnected.")
        if pt.LAST_CONNECTION["kind"] == "bluetooth" and sys.platform == "win32":
            self.say("Windows can take up to a minute to release the radio. When its screen shows \"Pin:\", another app can connect.")

    async def type_lines(self):
        """Read what's typed until /quit, Ctrl+C or Ctrl+D."""
        if self.args.commands is not None:                 # for testing
            for c in self.args.commands.split(";"):
                await asyncio.sleep(self.args.command_gap)
                if not await self.line(c):
                    return
            await asyncio.sleep(self.args.command_gap)
        elif self.session is not None:
            while True:
                try:
                    text = await self.session.prompt_async(self.prompt)
                except (EOFError, KeyboardInterrupt):
                    return
                if not await self.line(text):
                    return
        else:
            queue = asyncio.Queue()
            ln.start_input(asyncio.get_running_loop(), queue)
            while True:
                text = await queue.get()
                if text is None or not await self.line(text):
                    return

    async def run(self):
        ln.print = pl.print = self.say                    # so results know when something else was shown
        if not await self.start():
            await self.radio.close()
            return 2
        plain = self.args.commands is not None or not sys.stdin.isatty()
        if PromptSession is not None and not plain:
            self.session = PromptSession(erase_when_done=True, lexer=RedOverflow(self), key_bindings=self.typing_keys(),
                                         completer=Finish(self), complete_while_typing=False, reserve_space_for_menu=6)
        elif not plain:
            print("prompt_toolkit isn't installed, so incoming messages can interrupt what you type. To install it:")
            print("   python -m pip install prompt_toolkit\n")
        if not self.settings["setup"] and (not plain or self.args.setup):
            self.setting_up()
        for job in (self.keeper, self.fetcher, self.postman, self.advert_timer):
            self.background(self.forever(job))
        with patch_stdout(raw=True) if self.session is not None else contextlib.nullcontext():
            try:
                await self.type_lines()
            finally:
                await self.stop()
        return 0


def get_args():
    ap = argparse.ArgumentParser(description="A terminal client for MeshCore companion radios, with path discovery "
                                             "and management. /help lists its commands once it's running.")
    ap.add_argument("--home", default="", help="the home repeater, for this run only (/setup saves it)")
    ap.add_argument("--device", help="the Bluetooth radio to use, by name")
    ap.add_argument("--bluetooth", action="store_true", help="use Bluetooth even if a USB radio is present")
    ap.add_argument("--port", help="the USB serial port, such as COM5")
    ap.add_argument("--tcp", metavar="ADDRESS", help="a Wi-Fi radio's address, with :port if it isn't 5000")
    ap.add_argument("--setup", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--debug", action="store_true", help="show the meshcore library's log")
    ap.add_argument("--commands", help=argparse.SUPPRESS)
    ap.add_argument("--command-gap", type=float, default=0.3, help=argparse.SUPPRESS)
    return ap.parse_args()


def main():
    args = get_args()
    for s in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, ValueError):
            s.reconfigure(errors="replace")
    pt.setup_logging(args.debug)

    async def go():
        return await App(args).run()
    try:
        return asyncio.run(go())
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
