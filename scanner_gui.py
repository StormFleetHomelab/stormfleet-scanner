#!/usr/bin/env python3
"""
scanner_gui.py -- a one-page web view of what a DSD+ scanner is hearing.

Reads a DSD+ data folder (DSDPlus.groups plus the receiver event log,
e.g. 1R-DSDPlus.event) and serves a single page styled like a scanner
instrument panel:

  * "Last heard" hero panel -- talkgroup, radio, time, how long ago,
    with a pulse whose energy fades as the call ages
  * Activity by frequency -- a spectrum-style trace of the window's
    calls aggregated by the Freq value in each log line (a histogram
    of real calls, not RF data; the panel is labelled as such)
  * Call activity waterfall -- a time-by-talkgroup heat grid in the
    shape of a waterfall display: the busiest talkgroups run across
    the top like channels, minutes run down the side with the newest
    minute at the top, and each cell's heat is that talkgroup's real
    call count in that minute
  * Top talkgroups        -- busiest talkgroups in the last 24 hours of log
  * Recent activity       -- the latest calls, newest first

Standard library only. Run it next to the data, or point it at a folder:

    python3 scanner_gui.py --data-dir C:\\Radio --port 8099

Then open http://<host>:8099/ on any screen. The page refreshes itself
every 3 seconds from /api/state. A static snapshot (for sharing) can be
written with:

    python3 scanner_gui.py --data-dir <folder> --snapshot preview.html

JSON note: /api/state carries the original fields, plus chart fields
computed from the same parsed events -- "activity_minutes" (60
per-minute call counts ending with the newest call's minute),
"activity_hours" (24 per-hour counts ending with the newest call's
hour), "activity_matrix" (for the waterfall: the busiest talkgroups,
each with 60 per-minute counts on the same minute buckets as
"activity_minutes", plus the bucket labels), and "freq_activity"
([freq, count] pairs aggregating the window's calls by frequency).
Nothing on the page is decorative; every mark is a parsed call.

Lockout note: DSDPlus.groups records a talkgroup lockout in its
override column (value "L/O"). /api/state carries that too: every
group-bearing entry (last heard, recent rows, top talkgroups,
waterfall matrix groups) has a boolean "locked_out", and the
top-level "lockouts" array lists every locked-out talkgroup as
{tg, alias} sorted by alias, with "lockout_count" alongside. The
page marks locked-out groups with a red L/O tag wherever they
appear and lists them all in a "Locked out" panel. The tag carries
a tiny inline-SVG padlock glyph just before the "L/O" text (drawn
with canvas paths on the waterfall labels).

Control note: the lock tags are also controls. Clicking one asks
for confirmation, then POSTs to /api/lockout; the server flips just
that talkgroup's override in DSDPlus.groups (rows for the configured P25 system only),
saving a timestamped DSDPlus.groups.bak-<yyyymmdd-hhmmss> copy
first and re-reading the file before answering, so the page only
ever shows lockout state that is really on disk.

Restore note: locking a talkgroup first records its current
override in a sidecar file, lockout-restore.json, in the same
folder (a small {talkgroup: override} map). Unlocking restores
exactly that recorded value -- a group that was "High" comes back
"High", not "Normal" -- and drops the record; with no record,
unlocking falls back to "Normal". A missing or unreadable sidecar
never blocks an unlock; it just means the fallback applies.

Audio note: --stream-url points the page's audio panel at the
scanner's Icecast stream. The panel's play/pause button, volume
slider and mute toggle drive a real <audio> element (the slider
sets its volume property). With no stream URL configured the
panel shows "Stream offline" and its controls are disabled.
"""

import argparse
import csv
import html
import io
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
from collections import Counter, deque
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# How much of the (potentially huge) event log to read on startup.
# Live appends are picked up incrementally after that.
TAIL_BYTES = 8 * 1024 * 1024
MAX_EVENTS = 20000          # call events kept in memory
RECENT_COUNT = 25           # rows in the recent-activity list
TOP_COUNT = 8               # rows in the top-talkgroups list
MATRIX_GROUPS = 12          # talkgroup columns in the waterfall
TOP_WINDOW = timedelta(hours=24)

# A DSD+ P25 voice/grant event line looks like:
#   2026/12/26  15:22:41  Freq=851.937500  NAC=3A8  Group call; TG=351
#       [County Fire Dispatch]  RID=65050 [Console]    1s
# Encrypted calls read "Enc Group call;". The trailing "Ns" is the
# transmission length when DSD+ logged one; RID is absent on grants.
# Your P25 system's WACN.SysID exactly as it appears in DSDPlus.groups.
# The lock/unlock control only touches rows for this system.
SYS_ID = "BEE00.0000"

CALL_RE = re.compile(
    r"^(\d{4}/\d{2}/\d{2})\s+(\d{2}:\d{2}:\d{2})\s+"
    r"Freq=([\d.]+)\s+NAC=\S+\s+"
    r"(Enc )?Group call;\s+TG=(\d+)"
    r"(?:\s+\[([^\]]*)\])?"
    r"(?:\s+RID=(\d+)(?:\s+\[([^\]]*)\])?)?"
)
DUR_RE = re.compile(r"(\d+)s\s*$")


def parse_groups(path):
    """DSDPlus.groups -> {talkgroup id: {alias, priority, override, hits}}."""
    groups = {}
    try:
        with open(path, newline="", encoding="utf-8", errors="replace") as f:
            for row in csv.reader(f, skipinitialspace=True):
                if not row or row[0].lstrip().startswith(";"):
                    continue
                # protocol, networkID, group, priority, override, hits,
                # timestamp, "group alias"
                if len(row) < 8 or not row[2].strip().isdigit():
                    continue
                try:
                    hits = int(row[5].strip())
                except ValueError:
                    hits = 0
                override = row[4].strip()
                groups[int(row[2].strip())] = {
                    "alias": row[7].strip(),
                    "priority": row[3].strip(),
                    "override": override,
                    "locked_out": override == "L/O",
                    "hits": hits,
                }
    except OSError:
        pass
    return groups


def parse_call_line(line):
    """Parse one event-log line; return a call dict or None."""
    m = CALL_RE.match(line)
    if not m:
        return None
    date_s, time_s, freq, enc, tg, tg_alias, rid, rid_alias = m.groups()
    try:
        ts = datetime.strptime(date_s + " " + time_s, "%Y/%m/%d %H:%M:%S")
    except ValueError:
        return None
    dur = DUR_RE.search(line)
    return {
        "ts": ts,
        "freq": freq,
        "encrypted": bool(enc),
        "tg": int(tg),
        "tg_alias_log": tg_alias or "",
        "rid": int(rid) if rid else None,
        "rid_alias": rid_alias or "",
        "duration": int(dur.group(1)) if dur else None,
    }


def ago_text(ts, now):
    """'just now', '4 min ago', '2 h 10 min ago', '3 d ago'."""
    secs = max(0, int((now - ts).total_seconds()))
    if secs < 10:
        return "just now"
    if secs < 60:
        return "%d sec ago" % secs
    if secs < 3600:
        return "%d min ago" % (secs // 60)
    if secs < 86400:
        h, m = secs // 3600, (secs % 3600) // 60
        return "%d h %d min ago" % (h, m) if m else "%d h ago" % h
    return "%d d ago" % (secs // 86400)


class ScannerState:
    """Parsed view of one DSD+ data folder, refreshed incrementally."""

    def __init__(self, data_dir, stream_url=""):
        self.data_dir = data_dir
        self.stream_url = stream_url
        self._lock = threading.Lock()
        self.groups_path = os.path.join(data_dir, "DSDPlus.groups")
        self.restore_path = os.path.join(data_dir, "lockout-restore.json")
        self.groups = parse_groups(self.groups_path)
        self._groups_mtime = self._mtime(self.groups_path)
        self.event_path = self._find_event_file(data_dir)
        self.events = deque(maxlen=MAX_EVENTS)
        self._offset = 0        # bytes of the event file consumed so far
        self._partial = b""     # trailing partial line, if any
        self._reset_tail()

    @staticmethod
    def _mtime(path):
        try:
            return os.path.getmtime(path)
        except OSError:
            return None

    @staticmethod
    def _find_event_file(data_dir):
        """The receiver event log is the largest *.event file in the folder."""
        best, best_size = None, -1
        try:
            names = os.listdir(data_dir)
        except OSError:
            return None
        for name in names:
            if name.lower().endswith(".event"):
                p = os.path.join(data_dir, name)
                try:
                    size = os.path.getsize(p)
                except OSError:
                    continue
                if size > best_size:
                    best, best_size = p, size
        return best

    def _reset_tail(self):
        """(Re)read the tail of the event file from scratch."""
        self.events.clear()
        self._partial = b""
        if not self.event_path:
            self._offset = 0
            return
        try:
            size = os.path.getsize(self.event_path)
        except OSError:
            self._offset = 0
            return
        start = max(0, size - TAIL_BYTES)
        try:
            with open(self.event_path, "rb") as f:
                f.seek(start)
                data = f.read()
        except OSError:
            self._offset = 0
            return
        if start > 0:
            # Drop the partial first line of the chunk.
            nl = data.find(b"\n")
            data = data[nl + 1:] if nl >= 0 else b""
        self._offset = size
        self._consume(data)

    def _consume(self, data):
        data = self._partial + data
        lines = data.split(b"\n")
        self._partial = lines.pop()  # last piece may be an unfinished line
        for raw in lines:
            ev = parse_call_line(raw.decode("utf-8", "replace").rstrip("\r"))
            if ev:
                self.events.append(ev)

    def refresh(self):
        """Pick up groups edits and any event-log appends since last time."""
        mtime = self._mtime(self.groups_path)
        if mtime != self._groups_mtime:
            self.groups = parse_groups(self.groups_path)
            self._groups_mtime = mtime
        if not self.event_path:
            self.event_path = self._find_event_file(self.data_dir)
            self._reset_tail()
            return
        try:
            size = os.path.getsize(self.event_path)
        except OSError:
            return
        if size < self._offset:
            self._reset_tail()  # file was rotated or replaced
            return
        if size > self._offset:
            try:
                with open(self.event_path, "rb") as f:
                    f.seek(self._offset)
                    data = f.read()
            except OSError:
                return
            self._offset = size
            self._consume(data)

    def _backup_groups(self):
        """Save a timestamped copy of DSDPlus.groups next to the original."""
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        base = self.groups_path + ".bak-" + stamp
        path, n = base, 1
        while os.path.exists(path):
            n += 1
            path = "%s-%d" % (base, n)
        try:
            shutil.copyfile(self.groups_path, path)
        except OSError:
            return None
        return path

    def _write_groups(self, data):
        """Atomically replace DSDPlus.groups, keeping its permissions."""
        fd, tmp = tempfile.mkstemp(dir=self.data_dir,
                                   prefix=".groups-", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            try:
                os.chmod(tmp, stat.S_IMODE(os.stat(self.groups_path).st_mode))
            except OSError:
                pass
            os.replace(tmp, self.groups_path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _load_restore_map(self):
        """lockout-restore.json -> {talkgroup id (str): prior override}.

        Any problem (missing file, bad JSON, wrong shape) yields an
        empty map; callers fall back to "Normal" rather than failing.
        """
        try:
            with open(self.restore_path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(k): v for k, v in data.items()
                if isinstance(v, str) and v}

    def _save_restore_map(self, mapping):
        """Atomically write lockout-restore.json; True on success."""
        fd, tmp = tempfile.mkstemp(dir=self.data_dir,
                                   prefix=".restore-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(mapping, f, indent=1, sort_keys=True)
                f.write("\n")
            os.replace(tmp, self.restore_path)
        except (OSError, ValueError):
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return False
        return True

    def _recorded_override(self, tg):
        """The override to restore for tg, or None if none is usable."""
        value = self._load_restore_map().get(str(tg))
        if value and value != "L/O":
            return value
        return None

    def _drop_restore_record(self, tg):
        """Best-effort removal of tg's restore record."""
        mapping = self._load_restore_map()
        if str(tg) in mapping:
            del mapping[str(tg)]
            self._save_restore_map(mapping)

    def set_lockout(self, tg, locked):
        """Flip one talkgroup's override in DSDPlus.groups.

        Returns (ok, error, snapshot). Only the override field of the
        matching P25 / SYS_ID row changes; every other byte of the
        file is preserved (the replacement keeps the field's original
        width and right alignment, matching how DSD+ writes it). A
        timestamped backup copy is saved before the write, and the
        returned snapshot is re-read from disk afterwards.

        Locking first records the group's current override in
        lockout-restore.json; unlocking restores that exact value
        (so a "High" group comes back "High") and drops the record.
        With no usable record, unlocking falls back to "Normal".
        """
        with self._lock:
            try:
                with open(self.groups_path, "rb") as f:
                    raw = f.read()
            except OSError as exc:
                return False, "Cannot read DSDPlus.groups: %s" % exc, None
            parts = raw.split(b"\n")
            target = None
            for idx, part in enumerate(parts):
                line = part.rstrip(b"\r").decode("utf-8", "replace")
                if not line or line.lstrip().startswith(";"):
                    continue
                try:
                    row = next(csv.reader(io.StringIO(line),
                                          skipinitialspace=True))
                except (csv.Error, StopIteration):
                    continue
                if len(row) < 5:
                    continue
                if (row[0].strip() == "P25"
                        and row[1].strip() == SYS_ID
                        and row[2].strip() == str(tg)):
                    target = idx
                    break
            if target is None:
                return (False,
                        "Talkgroup %s not found in the P25 rows of "
                        "DSDPlus.groups" % tg, None)
            part = parts[target]
            # Fields 0..4 (protocol, network, group, priority,
            # override) sit before the first five commas; none of
            # them can contain a comma, so the override field is the
            # byte span between the 4th and 5th commas.
            commas = [i for i, b in enumerate(part) if b == 0x2C][:5]
            if len(commas) < 5:
                return (False,
                        "Talkgroup %s row is malformed; nothing changed"
                        % tg, None)
            seg = part[commas[3] + 1:commas[4]]
            current = seg.strip().decode("ascii", "replace")
            recorded = None
            if locked:
                if current == "L/O":
                    return True, None, self.snapshot()  # already locked
                # Record the override we are about to replace, so a
                # later unlock can restore it exactly (a priority
                # override like "High" must not degrade to "Normal").
                mapping = self._load_restore_map()
                mapping[str(tg)] = current
                if not self._save_restore_map(mapping):
                    return (False,
                            "Could not record the current override in "
                            "lockout-restore.json; nothing changed", None)
                want = "L/O"
            else:
                recorded = self._recorded_override(tg)
                want = recorded if recorded is not None else "Normal"
                if current == want:
                    if recorded is not None:
                        self._drop_restore_record(tg)
                    return True, None, self.snapshot()  # already as wanted
            if self._backup_groups() is None:
                return (False,
                        "Could not save a backup copy; nothing changed",
                        None)
            new_seg = want.encode("ascii").rjust(len(seg), b" ")
            if len(new_seg) > len(seg):
                new_seg = b" " + want.encode("ascii")
            parts[target] = (part[:commas[3] + 1] + new_seg
                             + part[commas[4]:])
            try:
                self._write_groups(b"\n".join(parts))
            except OSError as exc:
                return False, "Could not write DSDPlus.groups: %s" % exc, None
            self._groups_mtime = None  # force refresh() to re-read
            self.refresh()
            if recorded is not None:
                self._drop_restore_record(tg)
            return True, None, self.snapshot()

    def _alias(self, ev):
        g = self.groups.get(ev["tg"])
        if g and g["alias"]:
            return g["alias"]
        return ev["tg_alias_log"] or ("Talkgroup %d" % ev["tg"])

    def _locked_out(self, tg):
        g = self.groups.get(tg)
        return bool(g and g.get("locked_out"))

    def _describe(self, ev):
        d = {
            "ts": ev["ts"].isoformat(timespec="seconds"),
            "time": ev["ts"].strftime("%H:%M:%S"),
            "date": ev["ts"].strftime("%b %d"),
            "tg": ev["tg"],
            "alias": self._alias(ev),
            "rid": ev["rid"],
            "rid_alias": ev["rid_alias"],
            "encrypted": ev["encrypted"],
            "locked_out": self._locked_out(ev["tg"]),
            "duration": ev["duration"],
            "freq": ev["freq"],
        }
        return d

    def snapshot(self):
        """Everything the page needs, as JSON-friendly data."""
        now = datetime.now()
        calls = list(self.events)
        out = {
            "generated": now.isoformat(timespec="seconds"),
            "last_heard": None,
            "recent": [],
            "top": [],
            "calls_in_window": 0,
            "groups_known": len(self.groups),
            "activity_minutes": [],
            "activity_hours": [],
            "activity_matrix": {"minutes": [], "groups": []},
            "freq_activity": [],
            "lockouts": [],
            "lockout_count": 0,
            "stream_url": self.stream_url,
        }
        # Lockouts come straight from the groups file's override
        # column, so they are available even before any call is heard.
        lockouts = [
            {"tg": tg, "alias": g["alias"] or ("Talkgroup %d" % tg)}
            for tg, g in self.groups.items() if g.get("locked_out")
        ]
        lockouts.sort(key=lambda item: item["alias"].lower())
        out["lockouts"] = lockouts
        out["lockout_count"] = len(lockouts)
        if not calls:
            return out
        newest = calls[-1]["ts"]
        last = self._describe(calls[-1])
        last["ago"] = ago_text(calls[-1]["ts"], now)
        out["last_heard"] = last
        out["recent"] = [self._describe(ev) for ev in reversed(calls[-RECENT_COUNT:])]
        window_start = newest - TOP_WINDOW
        counts = Counter()
        last_seen = {}
        for ev in calls:
            if ev["ts"] >= window_start:
                counts[ev["tg"]] += 1
                last_seen[ev["tg"]] = ev
        out["calls_in_window"] = sum(counts.values())
        for tg, n in counts.most_common(TOP_COUNT):
            ev = last_seen[tg]
            out["top"].append({
                "tg": tg,
                "alias": self._alias(ev),
                "count": n,
                "locked_out": self._locked_out(tg),
                "last_time": ev["ts"].strftime("%H:%M:%S"),
            })
        # Activity charts (added for the redesign; see module docstring).
        # Minutes: 60 one-minute buckets ending with the newest call's
        # minute. Hours: 24 one-hour buckets ending with the newest
        # call's hour. Both count the same parsed events.
        min_start = newest.replace(second=0, microsecond=0) - timedelta(minutes=59)
        minute_counts = [0] * 60
        hour_start = newest.replace(minute=0, second=0, microsecond=0) - timedelta(hours=23)
        hour_counts = [0] * 24
        for ev in calls:
            ts = ev["ts"]
            if ts >= min_start:
                idx = int((ts - min_start).total_seconds() // 60)
                if 0 <= idx < 60:
                    minute_counts[idx] += 1
            if ts >= hour_start:
                idx = int((ts - hour_start).total_seconds() // 3600)
                if 0 <= idx < 24:
                    hour_counts[idx] += 1
        out["activity_minutes"] = [
            {"label": (min_start + timedelta(minutes=i)).strftime("%H:%M"),
             "count": minute_counts[i]} for i in range(60)
        ]
        out["activity_hours"] = [
            {"label": (hour_start + timedelta(hours=i)).strftime("%H:00"),
             "count": hour_counts[i]} for i in range(24)
        ]
        # Waterfall matrix: per-minute counts for the busiest
        # MATRIX_GROUPS talkgroups, on the same 60 minute buckets as
        # activity_minutes. Cell values are real call counts; the page
        # renders talkgroups across the top and minutes down the side.
        matrix_groups = []
        for tg, _n in counts.most_common(MATRIX_GROUPS):
            per_min = [0] * 60
            for ev in calls:
                if ev["tg"] != tg or ev["ts"] < min_start:
                    continue
                idx = int((ev["ts"] - min_start).total_seconds() // 60)
                if 0 <= idx < 60:
                    per_min[idx] += 1
            matrix_groups.append({
                "tg": tg,
                "alias": self._alias(last_seen[tg]),
                "locked_out": self._locked_out(tg),
                "counts": per_min,
            })
        out["activity_matrix"] = {
            "minutes": [(min_start + timedelta(minutes=i)).strftime("%H:%M")
                        for i in range(60)],
            "groups": matrix_groups,
        }
        # Activity by frequency: the window's calls aggregated by the
        # Freq value each log line carried, sorted by frequency.
        freq_counts = Counter()
        for ev in calls:
            if ev["ts"] >= window_start:
                freq_counts[ev["freq"]] += 1
        out["freq_activity"] = [
            [f, freq_counts[f]] for f in sorted(freq_counts, key=lambda s: float(s))
        ]
        return out


PAGE_CSS = """
:root { color-scheme: dark; --blue: #58a6ff; --blue2: #1f6feb; --cyan: #39d0ee;
        --ink: #dbe7f3; --dim: #8498ad; --faint: #54687e;
        --line: rgba(88,166,255,.16); --panel: #050b13;
        --mono: ui-monospace, "SF Mono", "Cascadia Mono", Menlo, Consolas, monospace; }
* { box-sizing: border-box; }
body { margin: 0; color: var(--ink); min-height: 100vh;
       font-family: -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
       background:
         radial-gradient(900px 420px at 50% -140px, rgba(56,139,253,.13), rgba(56,139,253,0) 70%),
         linear-gradient(180deg, #04070d 0%, #02040a 100%); }
.wrap { max-width: 1060px; margin: 0 auto; padding: 22px 16px 40px; }
header.top { display: flex; align-items: flex-end; justify-content: space-between;
             gap: 16px; padding-bottom: 12px; border-bottom: 1px solid var(--line); }
.brand { display: flex; align-items: center; gap: 11px; }
.brand svg { filter: drop-shadow(0 0 6px rgba(88,166,255,.6)); flex: 0 0 auto; }
h1 { font-size: 21px; margin: 0; font-weight: 650; letter-spacing: 2.2px;
     text-transform: uppercase; }
.clockbox { text-align: right; color: var(--dim); font-size: 11.5px; line-height: 1.55;
            font-family: var(--mono); }
.clock { color: var(--ink); font-size: 16px; font-weight: 600;
         font-variant-numeric: tabular-nums; }
.statusline { margin-top: 10px; color: var(--dim); font-size: 12.5px;
              font-family: var(--mono); }
.panel { background: linear-gradient(180deg, #060d17, var(--panel));
         border: 1px solid var(--line); border-radius: 6px;
         box-shadow: 0 10px 26px rgba(0,0,0,.5), inset 0 1px 0 rgba(160,200,255,.05);
         padding: 14px 16px 12px; margin-top: 14px; }
.panel h2 { margin: 0 0 10px; font-size: 11.5px; font-weight: 600;
            text-transform: uppercase; letter-spacing: 1.8px; color: var(--dim);
            display: flex; justify-content: space-between; align-items: baseline; gap: 12px;
            border-bottom: 1px solid rgba(88,166,255,.09); padding-bottom: 8px; }
.panel h2 .note { text-transform: none; letter-spacing: 0; font-weight: 400;
                  color: var(--faint); font-size: 12px; text-align: right;
                  font-family: var(--mono); }
canvas.plot { display: block; width: 100%; }
.axis { display: flex; justify-content: space-between; color: var(--faint);
        font-size: 11px; margin-top: 6px; font-family: var(--mono);
        font-variant-numeric: tabular-nums; }
.hero { position: relative; overflow: hidden; padding: 18px 20px 16px; }
.hero::before { content: ""; position: absolute; inset: 0; pointer-events: none;
               background: radial-gradient(560px 220px at 14% 0%, rgba(88,166,255,.13), rgba(88,166,255,0) 70%); }
.hero-row { display: flex; gap: 16px; align-items: flex-start; position: relative; }
.orb { flex: 0 0 auto; width: 13px; height: 13px; margin-top: 13px; border-radius: 50%;
       background: var(--blue); box-shadow: 0 0 13px rgba(88,166,255,.9); position: relative; }
.orb::after { content: ""; position: absolute; inset: -6px; border-radius: 50%;
              border: 2px solid rgba(88,166,255,.55);
              animation: pulse 1.6s ease-out infinite; }
.orb.recent { background: #4a90d9; box-shadow: 0 0 9px rgba(88,166,255,.6); }
.orb.recent::after { animation-duration: 3.2s; border-color: rgba(88,166,255,.35); }
.orb.aging { background: #3d6ea5; box-shadow: 0 0 6px rgba(88,166,255,.4); }
.orb.aging::after { animation-duration: 5s; border-color: rgba(88,166,255,.22); }
.orb.stale { background: #44586e; box-shadow: none; }
.orb.stale::after { display: none; }
@keyframes pulse { 0% { transform: scale(.55); opacity: .95; }
                   100% { transform: scale(1.75); opacity: 0; } }
.hero .label { color: var(--dim); font-size: 11px; text-transform: uppercase;
              letter-spacing: 2px; }
.hero .alias { font-size: 31px; font-weight: 700; line-height: 1.15; margin: 5px 0 2px;
              color: #cfe6ff; text-shadow: 0 0 20px rgba(88,166,255,.4); }
.chips { display: flex; flex-wrap: wrap; gap: 7px; margin-top: 11px; }
.chip { background: rgba(88,166,255,.07); border: 1px solid rgba(88,166,255,.18);
        color: #a9c6e8; border-radius: 4px; padding: 3px 10px; font-size: 12.5px;
        font-family: var(--mono); }
.chip b { color: #eaf4ff; font-weight: 600; }
.hero .ago { margin-top: 11px; font-size: 14px; color: var(--blue);
            font-family: var(--mono); }
.tag { display: inline-block; border-radius: 3px; padding: 1px 6px; font-size: 10.5px;
       font-weight: 700; letter-spacing: .6px; vertical-align: middle;
       font-family: var(--mono); }
.tag-enc { background: rgba(255,166,87,.13); color: #ffb86b;
           border: 1px solid rgba(255,166,87,.35); }
.tag-lo { background: rgba(248,81,73,.10); color: #e88a84;
          border: 1px solid rgba(248,81,73,.38); }
.tag-lo svg { vertical-align: -1px; margin-right: 3px; }
.hero .alias .tag-enc { margin-left: 12px; }
.hero .alias .tag-lo { margin-left: 8px; }
.lo-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 0 28px; }
@media (max-width: 780px) { .lo-grid { grid-template-columns: 1fr; } }
.lo-item { display: flex; justify-content: space-between; align-items: baseline;
           gap: 10px; padding: 4px 2px;
           border-bottom: 1px solid rgba(248,81,73,.08); }
.lo-item .tag-lo { margin-right: 8px; }
.lo-alias { color: #cf9d99; font-size: 13px; }
.lo-tg { color: var(--faint); font-size: 12px; white-space: nowrap;
         font-family: var(--mono); font-variant-numeric: tabular-nums; }
.grid { display: grid; grid-template-columns: 1fr 1.35fr; gap: 14px; }
.grid .panel { margin-top: 14px; }
@media (max-width: 780px) { .grid { grid-template-columns: 1fr; }
                            .hero .alias { font-size: 25px; } }
.cat-police { --cat: #58a6ff; } .cat-troop { --cat: #79c0ff; }
.cat-fire { --cat: #ff7b72; } .cat-ems { --cat: #7ee787; }
.cat-transit { --cat: #d2a8ff; } .cat-dot { --cat: #ffa657; }
.cat-other { --cat: #7d8ea3; }
.toprow { margin-bottom: 11px; }
.toprow:last-child { margin-bottom: 2px; }
.tophead { display: flex; justify-content: space-between; align-items: baseline;
           gap: 10px; font-size: 13.5px; margin-bottom: 4px; }
.topname { display: flex; align-items: center; gap: 8px; min-width: 0; }
.dot { width: 7px; height: 7px; border-radius: 50%; flex: 0 0 auto;
       background: var(--cat, #58a6ff); box-shadow: 0 0 7px var(--cat, #58a6ff); }
.topcount { color: var(--dim); font-size: 12.5px; font-family: var(--mono);
            font-variant-numeric: tabular-nums; white-space: nowrap; }
.topcount b { color: var(--ink); font-size: 13.5px; }
.track { height: 7px; border-radius: 2px; background: rgba(88,166,255,.09);
         overflow: hidden; }
.fill { height: 100%; border-radius: 2px;
        background: linear-gradient(90deg, var(--cat, #1f6feb), var(--cat, #58a6ff));
        box-shadow: 0 0 8px var(--cat, #58a6ff); transition: width .4s ease; }
.toplast { color: var(--faint); font-size: 11px; margin-top: 3px;
           font-family: var(--mono); }
.feed { display: flex; flex-direction: column; }
.frow { display: flex; gap: 12px; padding: 6px 6px; align-items: baseline;
        border-bottom: 1px solid rgba(88,166,255,.06); }
.frow:last-child { border-bottom: none; }
.frow:first-child { background: linear-gradient(90deg, rgba(88,166,255,.07), rgba(88,166,255,0) 65%);
                    border-radius: 4px; }
.ftime { color: var(--dim); font-size: 12.5px; white-space: nowrap;
         font-family: var(--mono); font-variant-numeric: tabular-nums; flex: 0 0 66px; }
.fmain { flex: 1 1 auto; min-width: 0; }
.falias { font-size: 13.5px; font-weight: 550; color: var(--cat, #dbe7f3); }
.falias .tag-enc { margin-left: 8px; }
.falias .tag-lo { margin-left: 8px; }
.topname .tag-lo { margin-left: 2px; }
.fsub { color: #687e95; font-size: 11.5px; margin-top: 1px; font-family: var(--mono); }
.fdur { color: var(--dim); font-size: 12.5px; white-space: nowrap;
        font-family: var(--mono); font-variant-numeric: tabular-nums; }
.empty { color: var(--dim); font-size: 13.5px; padding: 8px 0; }
footer { color: #54687e; font-size: 11.5px; margin-top: 24px; text-align: center;
         font-family: var(--mono); }
button.tag { font-family: var(--mono); cursor: pointer; }
button.tag:hover { filter: brightness(1.3); }
button.tag:focus-visible { outline: 2px solid var(--blue); outline-offset: 1px; }
.tag-ghost { background: transparent; color: #5b7189;
             border: 1px solid rgba(88,166,255,.14); }
.tag-ghost:hover { color: #a9c6e8; border-color: rgba(88,166,255,.45);
                   filter: none; }
.tag-ghost svg { vertical-align: -1px; }
.hero .alias .tag-ghost { margin-left: 8px; }
.falias .tag-ghost { margin-left: 8px; }
.topname .tag-ghost { margin-left: 2px; }
.audio-row { display: flex; align-items: center; gap: 14px; flex-wrap: wrap; }
.abtn { width: 40px; height: 40px; border-radius: 50%; flex: 0 0 auto;
        background: rgba(88,166,255,.08); border: 1px solid rgba(88,166,255,.3);
        color: var(--ink); cursor: pointer; display: inline-flex;
        align-items: center; justify-content: center; padding: 0; }
.abtn:hover:not(:disabled) { background: rgba(88,166,255,.17); }
.abtn:disabled { opacity: .38; cursor: default; }
.abtn svg { display: block; }
input[type="range"].vol { flex: 1 1 160px; max-width: 320px;
        accent-color: var(--blue2); cursor: pointer; }
input[type="range"].vol:disabled { cursor: default; opacity: .38; }
.audio-state { color: var(--dim); font-size: 12.5px; font-family: var(--mono); }
.overlay { position: fixed; inset: 0; background: rgba(2,5,10,.72);
           display: none; align-items: center; justify-content: center;
           z-index: 50; padding: 18px; }
.overlay.open { display: flex; }
.confirm-card { background: linear-gradient(180deg, #081120, #050b13);
        border: 1px solid rgba(88,166,255,.3); border-radius: 8px;
        box-shadow: 0 18px 50px rgba(0,0,0,.65); max-width: 430px; width: 100%;
        padding: 18px 20px 16px; }
.confirm-card h3 { margin: 0 0 8px; font-size: 16.5px; font-weight: 650;
        color: var(--ink); }
.confirm-card p { margin: 0 0 6px; color: var(--dim); font-size: 13px;
        line-height: 1.5; }
.confirm-card .cerr { color: #ff9d97; display: none; }
.confirm-btns { display: flex; gap: 10px; justify-content: flex-end;
        margin-top: 14px; }
.cbtn { border-radius: 5px; padding: 7px 16px; font-size: 13.5px; cursor: pointer;
        border: 1px solid rgba(88,166,255,.3); background: rgba(88,166,255,.07);
        color: var(--ink); font-family: inherit; }
.cbtn:hover { background: rgba(88,166,255,.15); }
.cbtn.primary { background: var(--blue2); border-color: var(--blue2);
        color: #fff; font-weight: 600; }
.cbtn.primary:hover { background: #2b78f6; }
"""

PAGE_JS = """
function ago(iso) {
  var t = new Date(iso), s = Math.max(0, Math.floor((Date.now() - t.getTime()) / 1000));
  if (s < 10) return "just now";
  if (s < 60) return s + " sec ago";
  if (s < 3600) return Math.floor(s / 60) + " min ago";
  if (s < 86400) { var h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60);
                   return m ? h + " h " + m + " min ago" : h + " h ago"; }
  return Math.floor(s / 86400) + " d ago";
}
function esc(s) { var d = document.createElement("div"); d.textContent = s; return d.innerHTML; }
function radioText(e) {
  if (e.rid === null || e.rid === undefined) return "Radio not logged";
  return "Radio " + e.rid + (e.rid_alias ? " · " + e.rid_alias : "");
}
function encTag(e) { return e.encrypted ? '<span class="tag tag-enc">ENC</span>' : ''; }
var LOCK_SVG = '<svg viewBox="0 0 10 10" width="9" height="9" aria-hidden="true">' +
  '<path d="M3.1 4.6V3.7a1.9 1.9 0 0 1 3.8 0v.9" fill="none" stroke="currentColor" stroke-width="1.3"/>' +
  '<rect x="2.2" y="4.4" width="5.6" height="4.3" rx="1" fill="currentColor"/></svg>';
function loTagHTML() { return '<span class="tag tag-lo">' + LOCK_SVG + 'L/O</span>'; }
function loTag(e) { return e.locked_out ? loTagHTML() : ''; }
var OPEN_LOCK_SVG = '<svg viewBox="0 0 10 10" width="9" height="9" aria-hidden="true">' +
  '<path d="M3.1 4.6V3.7a1.9 1.9 0 0 1 3.8 0v.9" fill="none" stroke="currentColor" stroke-width="1.3"/>' +
  '<rect x="2.2" y="4.4" width="5.6" height="4.3" rx="1" fill="none" stroke="currentColor" stroke-width="1.1"/></svg>';
function lockBtnHTML(e) {
  if (e.locked_out) {
    return '<button type="button" class="tag tag-lo lockbtn" data-tg="' + e.tg +
           '" title="Locked out — activate to unlock">' + LOCK_SVG + 'L/O</button>';
  }
  return '<button type="button" class="tag tag-ghost lockbtn" data-tg="' + e.tg +
         '" title="Activate to lock out this talkgroup">' + OPEN_LOCK_SVG + '</button>';
}
function loTagBtnHTML(l) {
  return '<button type="button" class="tag tag-lo lockbtn" data-tg="' + l.tg +
         '" title="Locked out — activate to unlock">' + LOCK_SVG + 'L/O</button>';
}
function catOf(alias) {
  var a = (alias || "").toLowerCase();
  if (a.indexOf("fire") >= 0) return "fire";
  if (a.indexOf("ems") >= 0 || a.indexOf("medic") >= 0 ||
      a.indexOf("ambulance") >= 0 || a.indexOf("rescue") >= 0) return "ems";
  if (a.indexOf("transit") >= 0 || a.indexOf("fastrak") >= 0) return "transit";
  if (a.indexOf("troop") >= 0) return "troop";
  if (a.indexOf("police") >= 0 || a.indexOf("sheriff") >= 0) return "police";
  if (a.indexOf("dot") >= 0 || a.indexOf("highway") >= 0) return "dot";
  return "other";
}
function setupCanvas(cv, cssH) {
  var dpr = window.devicePixelRatio || 1;
  var w = cv.clientWidth || cv.parentNode.clientWidth || 600;
  cv.style.height = cssH + "px";
  cv.width = Math.round(w * dpr);
  cv.height = Math.round(cssH * dpr);
  var ctx = cv.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  return { ctx: ctx, w: w, h: cssH };
}
var HEAT = [[0.0, [5, 9, 18]], [0.18, [10, 36, 112]], [0.38, [31, 111, 235]],
            [0.58, [57, 208, 238]], [0.76, [250, 204, 21]],
            [0.9, [249, 115, 22]], [1.0, [239, 68, 68]]];
function heatColor(t) {
  if (t <= 0) return "rgb(5,9,18)";
  for (var i = 1; i < HEAT.length; i++) {
    if (t <= HEAT[i][0]) {
      var p0 = HEAT[i - 1], p1 = HEAT[i], f = (t - p0[0]) / (p1[0] - p0[0]);
      var r = Math.round(p0[1][0] + (p1[1][0] - p0[1][0]) * f);
      var g = Math.round(p0[1][1] + (p1[1][1] - p0[1][1]) * f);
      var b = Math.round(p0[1][2] + (p1[1][2] - p0[1][2]) * f);
      return "rgb(" + r + "," + g + "," + b + ")";
    }
  }
  return "rgb(239,68,68)";
}
function drawFreq(pairs) {
  var cv = document.getElementById("freqcv");
  if (!cv) return;
  var s = setupCanvas(cv, 168), ctx = s.ctx, W = s.w, H = s.h;
  var padL = 6, padR = 6, padT = 12, padB = 6;
  var pw = W - padL - padR, ph = H - padT - padB;
  ctx.clearRect(0, 0, W, H);
  if (!pairs || !pairs.length) return;
  var pts = pairs.map(function(p) { return [parseFloat(p[0]), p[1]]; });
  var fmin = pts[0][0], fmax = pts[pts.length - 1][0];
  var span = Math.max(1.0, fmax - fmin);
  fmin -= span * 0.06; fmax += span * 0.06; span = fmax - fmin;
  var cmax = 1;
  pts.forEach(function(p) { if (p[1] > cmax) cmax = p[1]; });
  var X = function(f) { return padL + (f - fmin) / span * pw; };
  var Y = function(c) { return padT + ph - (c / cmax) * (ph - 8); };
  ctx.strokeStyle = "rgba(88,166,255,.13)"; ctx.lineWidth = 1;
  [0.25, 0.5, 0.75, 1.0].forEach(function(f) {
    var y = padT + ph * f;
    ctx.beginPath(); ctx.moveTo(padL, y + .5); ctx.lineTo(W - padR, y + .5); ctx.stroke();
  });
  ctx.strokeStyle = "rgba(88,166,255,.22)";
  ctx.beginPath(); ctx.moveTo(padL, padT + ph + .5); ctx.lineTo(W - padR, padT + ph + .5); ctx.stroke();
  var grad = ctx.createLinearGradient(0, padT, 0, padT + ph);
  grad.addColorStop(0, "rgba(57,208,238,.34)");
  grad.addColorStop(1, "rgba(31,111,235,.03)");
  ctx.beginPath();
  ctx.moveTo(padL, padT + ph);
  pts.forEach(function(p) {
    var x = X(p[0]), y = Y(p[1]), w = Math.max(2.5, pw * 0.006);
    ctx.lineTo(x - w, padT + ph);
    ctx.lineTo(x - w * 0.3, y);
    ctx.lineTo(x + w * 0.3, y);
    ctx.lineTo(x + w, padT + ph);
  });
  ctx.lineTo(W - padR, padT + ph);
  ctx.closePath();
  ctx.fillStyle = grad; ctx.fill();
  ctx.strokeStyle = "#5fd4f3"; ctx.lineWidth = 1.4;
  ctx.shadowColor = "rgba(57,208,238,.55)"; ctx.shadowBlur = 5;
  ctx.stroke();
  ctx.shadowBlur = 0;
  ctx.fillStyle = "rgba(219,231,243,.85)";
  ctx.font = "10px ui-monospace, Menlo, Consolas, monospace";
  ctx.textAlign = "center";
  pts.forEach(function(p) {
    ctx.fillText(String(p[1]), X(p[0]), Math.max(9, Y(p[1]) - 5));
  });
  var fl = document.getElementById("freq-first"), fr = document.getElementById("freq-last");
  if (fl) fl.textContent = pts[0][0].toFixed(4) + " MHz";
  if (fr) fr.textContent = pts[pts.length - 1][0].toFixed(4) + " MHz";
}
function drawLock(ctx, cx, cy, s, color) {
  ctx.save();
  ctx.strokeStyle = color; ctx.fillStyle = color;
  ctx.lineWidth = Math.max(1, s * 0.16);
  ctx.beginPath();
  ctx.arc(cx, cy - s * 0.08, s * 0.24, Math.PI, 0);
  ctx.stroke();
  var bw = s * 0.68, bh = s * 0.58, bx = cx - bw / 2, by = cy - s * 0.08;
  ctx.beginPath();
  if (ctx.roundRect) ctx.roundRect(bx, by, bw, bh, s * 0.12);
  else ctx.rect(bx, by, bw, bh);
  ctx.fill();
  ctx.restore();
}
function drawWaterfall(mx) {
  var cv = document.getElementById("wfcv");
  if (!cv) return;
  var groups = (mx && mx.groups) || [], minutes = (mx && mx.minutes) || [];
  var rows = minutes.length;
  var s = setupCanvas(cv, 392), ctx = s.ctx, W = s.w, H = s.h;
  ctx.clearRect(0, 0, W, H);
  if (!groups.length || !rows) return;
  var axisW = 44, labH = 116, plotW = W - axisW - 4, plotH = H - labH - 2;
  var cw = plotW / groups.length, ch = plotH / rows;
  var cmax = 1;
  groups.forEach(function(g) { g.counts.forEach(function(c) { if (c > cmax) cmax = c; }); });
  ctx.font = "9.5px ui-monospace, Menlo, Consolas, monospace";
  for (var r = 0; r < rows; r++) {
    var mi = rows - 1 - r;  // newest minute on the top row
    var y = labH + r * ch;
    for (var c = 0; c < groups.length; c++) {
      var n = groups[c].counts[mi];
      ctx.fillStyle = n ? heatColor(n / cmax) : "rgb(6,11,20)";
      ctx.fillRect(axisW + c * cw + .5, y + .5, Math.max(1, cw - 1), Math.max(1, ch - 1));
    }
    if (r % 10 === 0 || r === rows - 1) {
      ctx.fillStyle = "#8498ad"; ctx.textAlign = "right";
      ctx.fillText(minutes[mi], axisW - 6, y + ch * 0.72 + 1);
    }
  }
  ctx.strokeStyle = "rgba(95,212,243,.75)"; ctx.lineWidth = 1.4;
  ctx.beginPath(); ctx.moveTo(axisW, labH - 1.5); ctx.lineTo(W - 4, labH - 1.5); ctx.stroke();
  ctx.fillStyle = "#8498ad"; ctx.textAlign = "right";
  ctx.fillText("newest", W - 6, 12);
  ctx.font = "10px ui-monospace, Menlo, Consolas, monospace";
  var tilt = Math.PI / 4.5, cosT = Math.cos(tilt), sinT = Math.sin(tilt);
  groups.forEach(function(g, c) {
    // Labels rise up-left from the live edge, staggered on two tiers so
    // neighbours stay off each other. The alias is trimmed to fit its
    // budgets: the "(...)" suffix goes first, then an ellipsis cut.
    var anchorX = axisW + c * cw + cw / 2 + 3;
    var anchorY = labH - 8 - (c % 2) * 16;
    var extra = g.locked_out ? ctx.measureText(" L/O").width + 13 : 0;
    var maxLen = Math.min((anchorY - 6) / sinT, (2 * cw - 10) / cosT,
                          (anchorX - 2) / cosT) - extra;
    var tail = g.locked_out ? " ·" : "";
    var name = g.alias.replace(/\s*\([^)]*\)\s*$/, "");
    if (ctx.measureText(name + tail).width > maxLen) {
      while (name.length > 1 &&
             ctx.measureText(name + "…" + tail).width > maxLen)
        name = name.slice(0, -1);
      name = name.replace(/\s+$/, "") + "…";
    }
    ctx.save();
    ctx.translate(anchorX, anchorY);
    ctx.rotate(tilt);
    ctx.textAlign = "right";
    if (g.locked_out) {
      var suffix = " L/O", lockW = 9;
      var wSuf = ctx.measureText(suffix).width;
      ctx.fillStyle = "#e88a84";
      ctx.fillText(suffix, 0, 0);
      drawLock(ctx, -wSuf - lockW / 2 - 1, -3, 8, "#e88a84");
      ctx.fillText(name + " ·", -wSuf - lockW - 4, 0);
    } else {
      ctx.fillStyle = "#a9c6e8";
      ctx.fillText(name, 0, 0);
    }
    ctx.restore();
  });
}
var currentState = null;
function render(st) {
  currentState = st;
  var lh = st.last_heard;
  if (lh) {
    var ageS = Math.max(0, (Date.now() - new Date(lh.ts).getTime()) / 1000);
    var orb = ageS < 120 ? "orb" : ageS < 900 ? "orb recent" :
              ageS < 3600 ? "orb aging" : "orb stale";
    document.getElementById("hero").innerHTML =
      '<div class="hero-row"><div class="' + orb + '"></div><div>' +
      '<div class="label">Last heard</div>' +
      '<div class="alias">' + esc(lh.alias) + encTag(lh) + lockBtnHTML(lh) + '</div>' +
      '<div class="chips">' +
      '<span class="chip">TG <b>' + lh.tg + '</b></span>' +
      '<span class="chip">' + esc(radioText(lh)) + '</span>' +
      '<span class="chip"><b>' + esc(lh.freq) + '</b> MHz</span>' +
      '<span class="chip">' + lh.date + ' · <b>' + lh.time + '</b></span>' +
      (lh.duration ? '<span class="chip"><b>' + lh.duration + ' s</b></span>' : '') +
      '</div>' +
      '<div class="ago">' + ago(lh.ts) + '</div>' +
      '</div></div>';
  } else {
    document.getElementById("hero").innerHTML =
      '<div class="label">Last heard</div><div class="empty">No calls found in the log yet.</div>';
  }
  drawFreq(st.freq_activity || []);
  drawWaterfall(st.activity_matrix || {});
  var mx = st.activity_matrix || {};
  if (mx.groups && mx.groups.length) {
    var tot = 0;
    mx.groups.forEach(function(g) { g.counts.forEach(function(c) { tot += c; }); });
    document.getElementById("wf-note").textContent =
      mx.groups.length + ' talkgroups · ' + tot + ' calls in the last hour of log';
  }
  if ((st.freq_activity || []).length) {
    var ft = 0;
    st.freq_activity.forEach(function(p) { ft += p[1]; });
    document.getElementById("freq-note").textContent =
      ft + ' calls · ' + st.freq_activity.length + ' frequencies';
  }
  var maxTop = st.top.length ? st.top[0].count : 1;
  document.getElementById("top").innerHTML = st.top.map(function(t) {
    var c = catOf(t.alias);
    return '<div class="toprow cat-' + c + '">' +
      '<div class="tophead"><span class="topname"><span class="dot"></span>' +
      esc(t.alias) + lockBtnHTML(t) + '</span>' +
      '<span class="topcount"><b>' + t.count + '</b> calls</span></div>' +
      '<div class="track"><div class="fill" style="width:' +
      Math.round(t.count / maxTop * 100) + '%"></div></div>' +
      '<div class="toplast">TG ' + t.tg + ' · last ' + t.last_time + '</div></div>';
  }).join("") || '<div class="empty">No calls in the window.</div>';
  document.getElementById("recent").innerHTML = st.recent.map(function(e) {
    var c = catOf(e.alias);
    var sub = 'TG ' + e.tg + ' · ' + esc(radioText(e)) + ' · ' + esc(e.freq) + ' MHz';
    return '<div class="frow cat-' + c + '">' +
      '<div class="ftime">' + e.time + '</div>' +
      '<div class="fmain"><span class="falias">' + esc(e.alias) + '</span>' + encTag(e) + lockBtnHTML(e) +
      '<div class="fsub">' + sub + '</div></div>' +
      '<div class="fdur">' + (e.duration ? e.duration + 's' : '') + '</div></div>';
  }).join("") || '<div class="empty">No recent activity.</div>';
  document.getElementById("lockouts").innerHTML = (st.lockouts || []).map(function(l) {
    return '<div class="lo-item"><span>' + loTagBtnHTML(l) +
      '<span class="lo-alias">' + esc(l.alias) + '</span></span>' +
      '<span class="lo-tg">TG ' + l.tg + '</span></div>';
  }).join("") || '<div class="empty">No talkgroups are locked out.</div>';
  var ln = document.getElementById("lockout-note");
  if (ln) ln.textContent = (st.lockout_count || 0) + ' talkgroups · from the groups file';
  document.getElementById("status").textContent =
    st.calls_in_window + ' calls in the last 24 hours of log · ' +
    st.groups_known + ' talkgroups known';
  if (st.generated) {
    document.getElementById("updated").textContent = 'Updated ' + st.generated.slice(11);
  }
}
function clockTick() {
  var el = document.getElementById("clock");
  if (el) el.textContent = new Date().toLocaleTimeString([], { hour12: false });
}
function tick() {
  if (location.protocol === "file:") return;  // static snapshot: keep baked data
  fetch("/api/state").then(function(r) { return r.json(); })
    .then(render).catch(function() {});
}
function findEntry(tg) {
  if (!currentState) return null;
  var pools = [];
  if (currentState.last_heard) pools.push([currentState.last_heard]);
  pools.push(currentState.recent || [], currentState.top || [],
             currentState.lockouts || []);
  for (var i = 0; i < pools.length; i++) {
    for (var j = 0; j < pools[i].length; j++) {
      if (pools[i][j].tg === tg) {
        return { alias: pools[i][j].alias,
                 locked_out: !!pools[i][j].locked_out ||
                             pools[i] === pools[3] };
      }
    }
  }
  return null;
}
var pendingToggle = null;
function confirmError(msg) {
  var err = document.getElementById("confirm-error");
  err.textContent = msg;
  err.style.display = msg ? "block" : "none";
}
function openConfirm(tg) {
  var info = findEntry(tg);
  if (!info) return;
  pendingToggle = { tg: tg, locked: !info.locked_out };
  var verb = pendingToggle.locked ? "Lock out" : "Unlock";
  document.getElementById("confirm-title").textContent =
    verb + " " + info.alias + "?";
  document.getElementById("confirm-text").textContent =
    "TG " + tg + " · This updates the override in DSDPlus.groups. " +
    "A timestamped backup copy is saved first.";
  document.getElementById("confirm-yes").textContent = verb;
  confirmError("");
  document.getElementById("confirm-overlay").classList.add("open");
}
function closeConfirm() {
  pendingToggle = null;
  document.getElementById("confirm-overlay").classList.remove("open");
}
function doToggle() {
  if (!pendingToggle) return;
  if (location.protocol === "file:") {
    confirmError("This snapshot is read-only. Open the live page served " +
                 "by scanner_gui.py to change lockouts.");
    return;
  }
  var body = JSON.stringify({ tg: pendingToggle.tg,
                              locked: pendingToggle.locked });
  fetch("/api/lockout", { method: "POST",
                          headers: { "Content-Type": "application/json" },
                          body: body })
    .then(function(r) {
      return r.json().then(function(j) { return { ok: r.ok, j: j }; });
    })
    .then(function(res) {
      if (!res.ok) {
        confirmError((res.j && res.j.error) || "The change could not be made.");
        return;
      }
      closeConfirm();
      render(res.j);  // state re-read from disk by the server
    })
    .catch(function() {
      confirmError("Could not reach the scanner page server.");
    });
}
document.addEventListener("click", function(ev) {
  var b = ev.target.closest ? ev.target.closest(".lockbtn") : null;
  if (b) { openConfirm(parseInt(b.getAttribute("data-tg"), 10)); return; }
  if (ev.target.id === "confirm-yes") doToggle();
  else if (ev.target.id === "confirm-no" ||
           ev.target.id === "confirm-overlay") closeConfirm();
});
document.addEventListener("keydown", function(ev) {
  if (ev.key === "Escape") closeConfirm();
});
var PLAY_SVG = '<svg viewBox="0 0 16 16" width="15" height="15" aria-hidden="true">' +
  '<path d="M4 2.5v11l9-5.5z" fill="currentColor"/></svg>';
var PAUSE_SVG = '<svg viewBox="0 0 16 16" width="15" height="15" aria-hidden="true">' +
  '<rect x="3.5" y="2.5" width="3.2" height="11" fill="currentColor"/>' +
  '<rect x="9.3" y="2.5" width="3.2" height="11" fill="currentColor"/></svg>';
var VOL_SVG = '<svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">' +
  '<path d="M2 6v4h2.6L9 13.4V2.6L4.6 6H2z" fill="currentColor"/>' +
  '<path d="M10.8 5.4a3.4 3.4 0 0 1 0 5.2M12.4 3.8a5.6 5.6 0 0 1 0 8.4" ' +
  'fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/></svg>';
var MUTE_SVG = '<svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">' +
  '<path d="M2 6v4h2.6L9 13.4V2.6L4.6 6H2z" fill="currentColor"/>' +
  '<path d="M11 6l4 4M15 6l-4 4" stroke="currentColor" stroke-width="1.4" ' +
  'stroke-linecap="round"/></svg>';
function initAudio(url) {
  var el = document.getElementById("audio-el");
  var play = document.getElementById("audio-play");
  var vol = document.getElementById("audio-vol");
  var mute = document.getElementById("audio-mute");
  var note = document.getElementById("audio-note");
  var stateTx = document.getElementById("audio-state");
  if (!el || !play || !vol || !mute) return;
  play.innerHTML = PLAY_SVG;
  mute.innerHTML = VOL_SVG;
  if (!url) {
    note.textContent = "Stream offline";
    stateTx.textContent = "Stream offline — no stream is configured.";
    return;  // controls stay disabled, exactly as served
  }
  el.src = url;
  el.volume = vol.value / 100;
  play.disabled = false;
  vol.disabled = false;
  mute.disabled = false;
  note.textContent = "Live stream";
  stateTx.textContent = "Ready — press play to listen.";
  function syncPlay() { play.innerHTML = el.paused ? PLAY_SVG : PAUSE_SVG; }
  function syncMute() { mute.innerHTML = (el.muted || vol.value == 0) ? MUTE_SVG : VOL_SVG; }
  play.addEventListener("click", function() {
    if (el.paused) { var p = el.play(); if (p) p.catch(function() {}); }
    else el.pause();
  });
  el.addEventListener("play", function() {
    syncPlay(); stateTx.textContent = "Playing.";
  });
  el.addEventListener("pause", function() {
    syncPlay(); stateTx.textContent = "Paused.";
  });
  el.addEventListener("error", function() {
    stateTx.textContent = "The stream could not be played.";
  });
  vol.addEventListener("input", function() {
    el.volume = vol.value / 100;   // the slider drives the element's volume
    if (el.muted && vol.value > 0) el.muted = false;
    syncMute();
  });
  mute.addEventListener("click", function() {
    el.muted = !el.muted;
    syncMute();
  });
}
var initial = JSON.parse(document.getElementById("state").textContent);
render(initial);
initAudio(initial.stream_url || "");
clockTick();
setInterval(clockTick, 1000);
setInterval(tick, 3000);
"""


def render_page(state):
    """Full HTML page with the current state baked in (JS refreshes it)."""
    snap = state.snapshot()
    data = html.escape(json.dumps(snap), quote=False)
    return """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Scanner</title>
<style>%s</style>
</head>
<body>
<div class="wrap">
  <header class="top">
    <div class="brand">
      <svg width="30" height="30" viewBox="0 0 24 24" fill="none" stroke="#58a6ff"
           stroke-width="2" stroke-linecap="round" aria-hidden="true">
        <circle cx="12" cy="12" r="1.6" fill="#58a6ff" stroke="none"></circle>
        <path d="M8.5 15.5a5 5 0 0 1 0-7"></path>
        <path d="M15.5 8.5a5 5 0 0 1 0 7"></path>
        <path d="M6 18a9.4 9.4 0 0 1 0-12"></path>
        <path d="M18 6a9.4 9.4 0 0 1 0 12"></path>
      </svg>
      <h1>Scanner</h1>
    </div>
    <div class="clockbox"><div class="clock" id="clock"></div><div id="updated"></div></div>
  </header>
  <div class="statusline" id="status"></div>
  <section class="panel hero" id="hero"></section>
  <section class="panel">
    <h2>Audio <span class="note" id="audio-note">Stream offline</span></h2>
    <div class="audio-row">
      <button type="button" class="abtn" id="audio-play" disabled
              aria-label="Play or pause the scanner stream"></button>
      <input type="range" class="vol" id="audio-vol" min="0" max="100"
             value="80" disabled aria-label="Volume">
      <button type="button" class="abtn" id="audio-mute" disabled
              aria-label="Mute or unmute"></button>
      <span class="audio-state" id="audio-state">Stream offline</span>
    </div>
    <audio id="audio-el" preload="none"></audio>
  </section>
  <section class="panel">
    <h2>Activity by frequency <span class="note" id="freq-note"></span></h2>
    <canvas class="plot" id="freqcv"></canvas>
    <div class="axis"><span id="freq-first"></span><span>calls per frequency · last 24 hours of log</span><span id="freq-last"></span></div>
  </section>
  <section class="panel">
    <h2>Call activity waterfall <span class="note" id="wf-note"></span></h2>
    <canvas class="plot" id="wfcv"></canvas>
    <div class="axis"><span>newest minute at top</span><span>heat = calls in that minute</span><span>60 minutes</span></div>
  </section>
  <div class="grid">
    <section class="panel">
      <h2>Top talkgroups <span class="note">last 24 hours of log</span></h2>
      <div id="top"></div>
    </section>
    <section class="panel">
      <h2>Recent activity <span class="note">newest first</span></h2>
      <div class="feed" id="recent"></div>
    </section>
  </div>
  <section class="panel">
    <h2>Locked out <span class="note" id="lockout-note"></span></h2>
    <div class="lo-grid" id="lockouts"></div>
  </section>
  <footer>DSD+ activity view &middot; refreshes every few seconds</footer>
</div>
<div class="overlay" id="confirm-overlay">
  <div class="confirm-card">
    <h3 id="confirm-title">Lock out?</h3>
    <p id="confirm-text"></p>
    <p class="cerr" id="confirm-error"></p>
    <div class="confirm-btns">
      <button type="button" class="cbtn" id="confirm-no">Cancel</button>
      <button type="button" class="cbtn primary" id="confirm-yes">Confirm</button>
    </div>
  </div>
</div>
<script type="application/json" id="state">%s</script>
<script>%s</script>
</body>
</html>
""" % (PAGE_CSS, data, PAGE_JS)


def make_handler(state):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/api/state"):
                state.refresh()
                body = json.dumps(state.snapshot()).encode("utf-8")
                self._send(200, "application/json", body)
            elif self.path in ("/", "/index.html"):
                state.refresh()
                self._send(200, "text/html; charset=utf-8",
                           render_page(state).encode("utf-8"))
            elif self.path == "/favicon.ico":
                self._send(204, "text/plain", b"")
            else:
                self._send(404, "text/plain", b"Not found")

        def do_POST(self):
            if not self.path.startswith("/api/lockout"):
                self._send(404, "text/plain", b"Not found")
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                req = json.loads(raw.decode("utf-8"))
                tg, locked = req["tg"], req["locked"]
                if isinstance(tg, bool) or not isinstance(tg, int):
                    raise ValueError("tg must be an integer")
                if not isinstance(locked, bool):
                    raise ValueError("locked must be true or false")
            except (ValueError, KeyError, UnicodeDecodeError) as exc:
                body = json.dumps({"error": "Bad request: %s" % exc})
                self._send(400, "application/json", body.encode("utf-8"))
                return
            ok, error, snap = state.set_lockout(tg, locked)
            if not ok:
                body = json.dumps({"error": error})
                self._send(400, "application/json", body.encode("utf-8"))
                return
            self._send(200, "application/json",
                       json.dumps(snap).encode("utf-8"))

        def _send(self, code, ctype, body):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if body:
                self.wfile.write(body)

        def log_message(self, fmt, *args):
            pass  # keep the console quiet

    return Handler


def main(argv=None):
    ap = argparse.ArgumentParser(description="One-page web view of a DSD+ scanner folder.")
    ap.add_argument("--data-dir", default=os.path.dirname(os.path.abspath(__file__)),
                    help="folder holding DSDPlus.groups and the *.event log "
                         "(default: the folder this script lives in)")
    ap.add_argument("--port", type=int, default=8099, help="port to serve on (default 8099)")
    ap.add_argument("--host", default="0.0.0.0", help="interface to bind (default all)")
    ap.add_argument("--stream-url", default="",
                    help="URL of the scanner's Icecast stream for the audio "
                         "panel (default: none; the panel shows the stream "
                         "as offline and its controls stay disabled)")
    ap.add_argument("--snapshot", metavar="FILE",
                    help="write a static HTML snapshot of the page to FILE and exit")
    args = ap.parse_args(argv)

    state = ScannerState(args.data_dir, stream_url=args.stream_url)
    if args.snapshot:
        with open(args.snapshot, "w", encoding="utf-8") as f:
            f.write(render_page(state))
        print("Snapshot written to %s" % args.snapshot)
        return 0

    server = ThreadingHTTPServer((args.host, args.port), make_handler(state))
    print("Scanner GUI serving %s on port %d (Ctrl+C to stop)"
          % (args.data_dir, args.port))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
