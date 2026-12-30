# mesh-path

A terminal client for [MeshCore](https://github.com/meshcore-dev/MeshCore) companion radios, with path discovery and management built in. It keeps a record of the paths to and from each contact, and how well each one performs, so private messages can be delivered without flooding.

**[Download mesh-path 2.4](https://github.com/KX0U-Jim/mesh-path/raw/main/mesh-path.zip)** · [User guide (PDF)](mesh-path%20User%20Guide.pdf) · [Release notes](RELEASE_NOTES.txt)

## What it does

- **Learns paths by listening.** Every flooded packet your radio receives shows the path it took and which repeaters hear each other, in which direction. This costs no airtime.
- **Tracks each path.** Every contact has a list of paths in both directions, ranked by how often tries were acknowledged, with recent results counting most.
- **Finds new paths.** `/find` plans them without transmitting. `/find try` tests them with short messages, one path at a time, and never floods.
- **Shares paths.** `/post` suggests a path to another station. If they run mesh-path, `/accept` tests it and sets it if it works.
- **Covers the rest.** Channels, private messages, searchable history, contacts, adverts, radio settings and presets, traces, and administration of repeaters and room servers.

```
> /find
   Planning paths to Sam Smith in the background. This takes a minute or two.
Paths from you to Sam Smith:
   A a1b2,c3d4,e5f6     (estimate: 56%)
   B a1b2,4b5c    (31%)

> /find try
   Trying A, a1b2,c3d4,e5f6...
   A: delivered on try 2 via path 1 (a1b2,c3d4,e5f6), 1 s
   A works, and is path 1 on the list. To set it: /set 1
```

## Airtime

mesh-path transmits only on command, apart from two features that are off by default: timed adverts and automatic testing of a trusted contact's suggestions. Every command has a fixed limit on transmissions, and the user guide lists them all.

## Requirements

- Windows or Linux, with Python 3.10 or later
- A radio with MeshCore companion firmware, connected by USB, Bluetooth or Wi-Fi

## Getting started

Download and unzip [mesh-path.zip](https://github.com/KX0U-Jim/mesh-path/raw/main/mesh-path.zip), and disconnect any other app from the radio. Then open a terminal in the `mesh-path` folder.

**Windows**

```
python -m pip install meshcore prompt_toolkit
python mesh-path.py
```

**Linux**

```
python3 -m venv venv
venv/bin/pip install meshcore prompt_toolkit
venv/bin/python mesh-path.py
```

On its first run, mesh-path asks for up to five settings. After that, `/help` lists the commands, and `/help` with a command's name documents it in full. The user guide assumes a working knowledge of MeshCore.

A mesh analyzer is optional. If a [CoreScope](https://github.com/Kpa-clawbot/CoreScope) analyzer covers your area and its operators give you a key, `/find` also draws on its record. Without one, mesh-path uses what your own radio has heard.

## Bugs and requests

Please [open an issue](https://github.com/KX0U-Jim/mesh-path/issues). Include the version, your operating system, your radio and its firmware version, and what you typed. Leave out your analyzer key and anything private from your messages.

To share mesh-path with someone, send them the download link or the zip. Your own folder also holds your private messages and your analyzer key.

## Credits and license

Designed by Jim Glover (KX0U) and written by Claude, Anthropic's AI. Built on the [meshcore](https://github.com/fdlamotte/meshcore_py) and [prompt_toolkit](https://github.com/prompt-toolkit/python-prompt-toolkit) packages. Thanks to the Nebraska Mesh community and the operators of its analyzer, whose network it was developed on.

Released under the [MIT License](LICENSE).
