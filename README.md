# StormFleet Scanner

A software-defined radio scanner that lives in a Windows virtual machine, and the two tools built around it: a one-page web dashboard for DSD+ and an additions-only talkgroup upkeep script.

![The scanner dashboard](scanner-gui.png)

## The setup

- **Receiver:** Nooelec NESDR SMArt v5, fed by a powered Nooelec inline amplifier on its own USB lead, behind 100 feet of coax to a small antenna on the roof ridgeline. Two USB ports in total, one for the dongle and one for the amplifier's power.
- **Decoding:** DSD+ Fast Lane (FMP24 plus DSD+) on Windows 11, following a statewide 700/800 MHz P25 trunked system. DSD+ is separate commercial software from its authors and is not included here.
- **Home:** the whole stack runs in a Windows VM on a small Proxmox host, with the dongle passed through over USB extenders, so the scanner is an always-on appliance instead of a tower PC that has to stay awake. It runs 24/7.

## The dashboard: scanner_gui.py

A single-file, standard-library-only Python web page that reads a DSD+ data folder (`DSDPlus.groups` plus the receiver event log) and shows what the scanner is hearing:

- Last heard panel: talkgroup, radio, and how long ago, with a pulse that fades as the call ages
- Activity by frequency, computed from real logged calls
- A call activity waterfall: busiest talkgroups across the top, minutes down the side, heat from real call counts
- Top talkgroups for the last 24 hours of log, and a newest-first recent activity feed
- A locked out panel listing every talkgroup carrying an L/O override

The lock tags are controls, not just labels. Clicking one asks for confirmation, then flips that talkgroup's override in `DSDPlus.groups`, saving a timestamped backup copy first and re-reading the file before the page answers, so what the page shows is always what is really on disk. Locking a group first records its previous override, so an unlock restores exactly what was there before.

Run it next to your DSD+ folder, or point it at one:

```
python scanner_gui.py --data-dir C:\Radio --port 8099
```

Then open `http://<host>:8099/` on any screen. The page refreshes itself every 3 seconds. Two options worth knowing:

- `--stream-url <url>` adds a listen panel wired to an audio stream (VB-CABLE out of the VM into an Icecast server, in my build).
- `--snapshot <file>` writes a static copy of the page for sharing, which is how the screenshot above was made.

**One setting to change:** `SYS_ID` near the top of the file holds your P25 system's WACN.SysID exactly as it appears in your `DSDPlus.groups` (for example `BEE00.29A`). The lock/unlock control only touches rows for that system.

## Talkgroup upkeep: additions_merge.py

Talkgroup lists go stale, and the hand-curated file is the valuable part: your own names, priorities, and lockouts. This tool refreshes the list from a RadioReference CSV export without ever touching what you curated.

- Every existing line of your master `DSDPlus.groups` is preserved byte-for-byte.
- Talkgroups in the RadioReference export that are not already in the file are appended in ascending order, with an `(Encrypted)` marker added when the export's mode column calls for it.
- It never renames, reorders, or deletes anything. New groups are the only change.

```
python additions_merge.py --master DSDPlus.groups --rr rr_talkgroups.csv --out DSDPlus.groups.new --sys-id BEE00.29A
```

It prints `ADDED <n>` and one line per addition. In my setup it runs weekly against the live file, with a safety copy taken first.

## What is not in this repo

- DSD+ Fast Lane itself: buy it from the DSD+ authors; it is their work.
- Any talkgroup data: the lists come from RadioReference, and my own curated file stays home.
- Anything about my network: no addresses, no hostnames, no credentials. The code is the code.

## Status

Running 24/7. The dashboard has been through several design passes and a round of live verification against real scanner data. Audio streaming is wired into the page and lands with the VM build-out.

## Disclaimer

This is a personal hobby project, shared in the hope it is useful to someone else building the same thing. It is not affiliated with, endorsed by, or sponsored by Nooelec, the DSD+ authors, or RadioReference. All product names belong to their respective owners. Questions and corrections are welcome at code@stormrig.net.
