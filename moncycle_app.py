#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""moncycle_app.py - a local-first command line client for moncycle.app.

Everything you record lives in ONE human readable Markdown file (the "chart
database") and ONE ini file (the settings).  The program works fully offline;
`sync` exchanges the days with the moncycle.app API whenever you want.

Run `moncycle_app.py --help` (or `<command> --help`) for the documentation, and
read README.md for the file formats.  Only the Python 3.6+ standard library is
used.

Copyright (C) 2026 Tech 4 Fertility

This program is free software: you can redistribute it and/or modify it under
the terms of the GNU General Public License as published by the Free Software
Foundation, either version 3 of the License, or (at your option) any later
version.  It is distributed WITHOUT ANY WARRANTY; see the GNU General Public
License for details: <https://www.gnu.org/licenses/>.
"""

import argparse
import base64
import bisect
import collections
import configparser
import datetime
import getpass
import json
import os
import re
import shutil
import sys
import tempfile
import textwrap
import urllib.error
import urllib.parse
import urllib.request

VERSION = "1.0.0"
USER_AGENT = "moncycle_app.py/" + VERSION
DEFAULT_SERVER = "https://tableau.moncycle.app/api/v2"
DEFAULT_DIR = os.path.join(os.path.expanduser("~"), ".moncycle_app")
DEFAULT_CONFIG = os.path.join(DEFAULT_DIR, "moncycle.ini")
DEFAULT_DB_NAME = "moncycle.md"
LOCAL_CONFIG_NAME = "moncycle_app.ini"   # found in the current directory: used instead of the default
LOCAL_DB_NAME = "moncycle_app.md"
DB_FORMAT = 1
ONE_DAY = datetime.timedelta(days=1)


class CliError(Exception):
    """A problem the user can fix; printed without a traceback."""


# =============================================================================
# 1. Small helpers: dates, escaping, yes/no
# =============================================================================

def now_utc_iso():
    now = datetime.datetime.now(datetime.timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%SZ")


def to_date(text):
    return datetime.datetime.strptime(text, "%Y-%m-%d").date()


def parse_date_arg(text, today):
    """Accept 2026-03-10, today, yesterday, tomorrow, +3, -2, 10/03, 10/03/2026."""
    t = text.strip().lower()
    words = {"today": 0, "t": 0, "now": 0, "yesterday": -1, "y": -1, "tomorrow": 1}
    if t in words:
        return today + datetime.timedelta(days=words[t])
    if re.match(r"^[+-]\d+$", t):
        return today + datetime.timedelta(days=int(t))
    if re.match(r"^\d{4}-\d{1,2}-\d{1,2}$", t):
        try:
            return to_date(t)
        except ValueError:
            pass
    m = re.match(r"^(\d{1,2})[/.](\d{1,2})(?:[/.](\d{2}|\d{4}))?$", t)
    if m:
        year = int(m.group(3)) if m.group(3) else today.year
        if year < 100:
            year += 2000
        try:
            return datetime.date(year, int(m.group(2)), int(m.group(1)))
        except ValueError:
            pass
    raise CliError("Not a date: %r (try 2026-03-10, today, yesterday, -3, 10/03)" % text)


def esc(text, extra=""):
    """Escape text for a Markdown table cell (| and newlines are always escaped)."""
    out = []
    for ch in text:
        if ch == "\\":
            out.append("\\\\")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            continue
        elif ch == "|" or ch in extra:
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


def unesc(text):
    out = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            out.append("\n" if nxt == "n" else nxt)
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def split_unescaped(text, sep):
    """Split on `sep` unless it is escaped with a backslash (escapes are kept)."""
    parts, current, i = [], [], 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            current.append(text[i:i + 2])
            i += 2
            continue
        if ch == sep:
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
        i += 1
    parts.append("".join(current))
    return parts


def is_yes(text):
    return text.strip().lower() in ("yes", "y", "true", "1", "x", "oui", "on", "❤", "▲")


def yes_no(value):
    return "yes" if value else "no"


# =============================================================================
# 2. The day model (a plain dict, same field names as the API)
# =============================================================================

BOOL_FIELDS = ["cycleFirstDay", "dayNotObserved", "stampBaby", "isPeak", "sexUnion",
               "booleanPregnancyDetected"]
LIST_FIELDS = ["freeMucusSensation", "freeMucusObservation", "freeOther"]
TEXT_FIELDS = ["stampColor", "temperatureTime", "codifiedBleedingObservation",
               "codifiedMucusSensation", "codifiedMucusObservation",
               "codifiedNumberObservations", "codifiedPainObservations", "codifiedArrow"]
NUMBER_FIELDS = ["counterStart", "temperature"]

STAMP_COLORS = ["Red", "Green", "Yellow", "White"]
ARROWS = ["Up", "Down", "Right"]
MUCUS_SENSATION_CODES = ["0", "2", "2W", "4", "6", "8", "10", "10DL", "10SL", "10WL"]
NUMBER_CODES = ["X1", "X2", "X3", "AD"]
PAIN_CODES = ["AP", "RAP", "LAP"]
BLEEDING_RE = re.compile(r"^(?:(?:VH|H|M|VL|B)L?|L)$")
OBSERVATION_RE = re.compile(r"^[CGKPYL]+$")


def new_day(iso):
    day = {"date": iso, "comment": "", "lastWriteClientUtc": None, "pending": False}
    for name in BOOL_FIELDS:
        day[name] = False
    for name in LIST_FIELDS:
        day[name] = []
    for name in TEXT_FIELDS + NUMBER_FIELDS:
        day[name] = None
    return day


def normalize_day(raw):
    """Turn a day sent by the server into our local form (unknown fields ignored)."""
    day = new_day(raw["date"])
    for name in BOOL_FIELDS:
        day[name] = bool(raw.get(name))
    for name in LIST_FIELDS:
        day[name] = [str(x) for x in (raw.get(name) or [])]
    for name in TEXT_FIELDS:
        day[name] = raw.get(name) or None
    temperature = raw.get("temperature")
    day["temperature"] = float(temperature) if temperature else None
    counter = raw.get("counterStart")
    day["counterStart"] = int(counter) if counter else None
    if day["temperature"] is None:
        day["temperatureTime"] = None
    day["comment"] = raw.get("comment") or ""
    day["lastWriteClientUtc"] = raw.get("lastWriteClientUtc")
    return day


def is_empty(day):
    """True when the day holds no observation at all."""
    if day["comment"]:
        return False
    for name in BOOL_FIELDS:
        if day[name]:
            return False
    for name in LIST_FIELDS:
        if day[name]:
            return False
    for name in TEXT_FIELDS + NUMBER_FIELDS:
        if day[name] is not None:
            return False
    return True


def content_key(day):
    """What a day says, ignoring bookkeeping (used to detect real changes)."""
    skip = ("date", "lastWriteClientUtc", "pending")
    return json.dumps({k: v for k, v in day.items() if k not in skip}, sort_keys=True)


def day_to_wire(day):
    """The body for POST /day/{date}: the complete day, without computed fields."""
    body = {}
    for name in BOOL_FIELDS + LIST_FIELDS:
        body[name] = day[name]
    for name in TEXT_FIELDS + NUMBER_FIELDS:
        if day[name] is not None:
            body[name] = day[name]
    body["comment"] = day["comment"]
    if day["lastWriteClientUtc"]:
        body["lastWriteClientUtc"] = day["lastWriteClientUtc"]
    return body


# =============================================================================
# 3. The Markdown database (the single local data file)
# =============================================================================

LABEL_TYPES = ("sensation", "observation", "undefined")
LABEL_FIELDS = collections.OrderedDict([("sensation", "freeMucusSensation"),
                                        ("observation", "freeMucusObservation"),
                                        ("undefined", "freeOther")])
LABEL_COLUMNS = ["Name", "Type", "Id", "Uses", "Pending"]
TABLE_COLUMNS = ["Date", "Day", "Stamp", "Peak", "Union", "Temp",
                 "Sensations", "Observations", "Comment", "More"]

# "More" holds the rarer fields as `key` or `key=value`, separated by `;`.
MORE_CODES = [("codifiedBleedingObservation", "bleeding"),
              ("codifiedMucusSensation", "mucus_code"),
              ("codifiedMucusObservation", "observation_code"),
              ("codifiedNumberObservations", "number"),
              ("codifiedPainObservations", "pain"),
              ("codifiedArrow", "arrow")]
MORE_FLAGS = [("cycleFirstDay", "first"), ("stampBaby", "baby"),
              ("dayNotObserved", "not_observed"), ("booleanPregnancyDetected", "pregnancy")]

DB_INTRO = """\
<!-- Chart database of moncycle_app.py. One table per cycle, one row per day.
     You may edit it by hand (keep the table layout). Columns:
       Stamp = Red | Green | Yellow | White      Peak / Union = yes or empty
       Sensations / Observations = labels separated by commas
       More  = `first` (day 1 of a cycle), `baby`, `not_observed`, `pregnancy`,
               `counter=N`, `temp_time=hh:mm:ss`, `other=a,b`, FertilityCare
               codes (`bleeding`, `mucus_code`, `observation_code`, `number`,
               `pain`, `arrow`), `written=<UTC time>` and `pending`.
     `pending` means "not sent to the server yet": add it to a hand-edited row
     so the next `sync` sends it. The `Day` column is computed; ignore it. -->"""


class Database(object):
    """All days of the chart plus a few facts about the account, in one .md file."""

    def __init__(self, path):
        self.path = path
        self.days = {}
        self.meta = {"format": str(DB_FORMAT), "server": "", "account": "", "nickname": "",
                     "method": "cervicalMucus", "temperature_tracking": "yes",
                     "last_sync": ""}
        # label registry: name -> {id, name, type, pending ("", new, edit, delete)}
        self.labels = collections.OrderedDict()

    # ---- facts -------------------------------------------------------------
    @property
    def method(self):
        return self.meta.get("method") or "cervicalMucus"

    @property
    def temperature_tracking(self):
        return is_yes(self.meta.get("temperature_tracking", "yes"))

    def get(self, iso):
        """The stored day, or a fresh empty one (never stored by this call)."""
        day = self.days.get(iso)
        return day if day is not None else new_day(iso)

    def pending_dates(self):
        return sorted(d for d, day in self.days.items() if day["pending"])

    def row_dates(self):
        """Days written to the file: those with content or waiting to be cleared."""
        return sorted(d for d, day in self.days.items() if day["pending"] or not is_empty(day))

    def content_dates(self):
        return sorted(d for d, day in self.days.items() if not is_empty(day))

    def first_days(self):
        return sorted(d for d, day in self.days.items() if day["cycleFirstDay"])

    def cycle_of(self, iso):
        """(start date as text, day number) of the cycle that holds `iso`."""
        firsts = self.first_days()
        i = bisect.bisect_right(firsts, iso) - 1
        if i < 0:
            return None, None
        return firsts[i], (to_date(iso) - to_date(firsts[i])).days + 1

    # ---- cycles as display segments ---------------------------------------
    def segments(self, today, cursor=None):
        """Cycles as [{'number','start','end'}] (dates). Number 0 = before the first cycle.

        The last cycle is stretched up to today (and to `cursor`) so that a day
        that has no data yet can be edited."""
        firsts = [to_date(d) for d in self.first_days()]
        content = [to_date(d) for d in self.content_dates()]
        anchors = content + firsts + [today] + ([cursor] if cursor else [])
        low = min(content + firsts + ([cursor] if cursor else []) or [today])
        high = max(anchors)
        segs = []
        if not firsts:
            return [{"number": 0, "start": low, "end": high}]
        if low < firsts[0]:
            segs.append({"number": 0, "start": low, "end": firsts[0] - ONE_DAY})
        for i, start in enumerate(firsts):
            end = firsts[i + 1] - ONE_DAY if i + 1 < len(firsts) else high
            segs.append({"number": i + 1, "start": start, "end": end})
        return segs

    # ---- reading the file ----------------------------------------------------
    def load(self):
        if not os.path.exists(self.path):
            return
        with open(self.path, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
        columns = None
        in_header = True
        in_labels = False
        for line in lines:
            text = line.strip()
            if text.startswith("## "):
                in_header, columns = False, None
                in_labels = text[3:].strip().lower().startswith("labels")
                continue
            if in_header and text.startswith("- ") and ":" in text:
                key, _, value = text[2:].partition(":")
                self.meta[key.strip()] = value.strip()
                continue
            if not text.startswith("|"):
                continue
            cells = [c.strip() for c in split_unescaped(text, "|")][1:-1]
            if not cells:
                continue
            if cells[0].lower() in ("date", "name"):
                columns = {name.lower(): i for i, name in enumerate(cells)}
                continue
            if all(re.match(r"^:?-+:?$", c) for c in cells):
                continue
            if columns is None:
                continue
            if in_labels:
                self._read_label(cells, columns)
            else:
                self._read_row(cells, columns)

    def _read_label(self, cells, columns):
        def cell(name):
            i = columns.get(name)
            return unesc(cells[i]).strip() if i is not None and i < len(cells) else ""

        name = cell("name")
        if not name:
            return
        kind = cell("type").lower()
        pending = cell("pending").lower()
        self.labels[name] = {
            "id": int(cell("id")) if cell("id").isdigit() else None, "name": name,
            "type": kind if kind in LABEL_TYPES else "undefined",
            "pending": pending if pending in ("new", "edit", "delete") else ""}

    def _read_row(self, cells, columns):
        def cell(name):
            i = columns.get(name)
            return cells[i] if i is not None and i < len(cells) else ""

        try:
            iso = to_date(unesc(cell("date"))).isoformat()
        except ValueError:
            return
        day = new_day(iso)
        stamp = unesc(cell("stamp")).strip().capitalize()
        day["stampColor"] = stamp if stamp in STAMP_COLORS else None
        day["isPeak"] = is_yes(cell("peak"))
        day["sexUnion"] = is_yes(cell("union"))
        temp = cell("temp").replace(",", ".")
        try:
            day["temperature"] = float(temp) if temp else None
        except ValueError:
            day["temperature"] = None
        day["freeMucusSensation"] = self._read_list(cell("sensations"))
        day["freeMucusObservation"] = self._read_list(cell("observations"))
        day["comment"] = unesc(cell("comment"))
        for piece in split_unescaped(cell("more"), ";"):
            key, _, raw = piece.strip().partition("=")
            self._read_more(day, key.strip(), raw)
        if day["temperature"] is None:
            day["temperatureTime"] = None
        self.days[iso] = day

    @staticmethod
    def _read_list(raw):
        return [unesc(x).strip() for x in split_unescaped(raw, ",") if x.strip()]

    def _read_more(self, day, key, raw):
        for field, name in MORE_FLAGS:
            if key == name:
                day[field] = True
        for field, name in MORE_CODES:
            if key == name and raw:
                day[field] = unesc(raw).strip() or None
        if key == "counter" and raw.strip().isdigit():
            day["counterStart"] = int(raw) or None
        elif key == "temp_time":
            day["temperatureTime"] = unesc(raw).strip() or None
        elif key == "other":
            day["freeOther"] = self._read_list(raw)
        elif key == "written":
            day["lastWriteClientUtc"] = unesc(raw).strip() or None
        elif key == "pending":
            day["pending"] = True

    # ---- writing the file ----------------------------------------------------
    @staticmethod
    def _list_cell(items):
        return ", ".join(esc(x, ",") for x in items)

    def _row(self, iso, number):
        day = self.days[iso]
        more = [name for field, name in MORE_FLAGS if day[field]]
        if day["counterStart"]:
            more.append("counter=%d" % day["counterStart"])
        if day["temperatureTime"]:
            more.append("temp_time=" + day["temperatureTime"])
        if day["freeOther"]:
            more.append("other=" + ",".join(esc(x, ",;") for x in day["freeOther"]))
        for field, name in MORE_CODES:
            if day[field]:
                more.append("%s=%s" % (name, esc(day[field], ";")))
        if day["lastWriteClientUtc"]:
            more.append("written=" + day["lastWriteClientUtc"])
        if day["pending"]:
            more.append("pending")
        return [iso, str(number) if number else "", day["stampColor"] or "",
                "yes" if day["isPeak"] else "", "yes" if day["sexUnion"] else "",
                "%.2f" % day["temperature"] if day["temperature"] else "",
                self._list_cell(day["freeMucusSensation"]),
                self._list_cell(day["freeMucusObservation"]),
                esc(day["comment"]), "; ".join(more)]

    def _table(self, dates, start):
        rows = []
        for iso in dates:
            number = (to_date(iso) - to_date(start)).days + 1 if start else 0
            rows.append(self._row(iso, number))
        widths = [max(len(TABLE_COLUMNS[i]), 3, *(len(r[i]) for r in rows))
                  for i in range(len(TABLE_COLUMNS))]

        def line(cells):
            return "| " + " | ".join(c.ljust(w) for c, w in zip(cells, widths)) + " |"

        out = [line(TABLE_COLUMNS), "| " + " | ".join("-" * w for w in widths) + " |"]
        return out + [line(r) for r in rows]

    def _label_table(self):
        uses = self.label_uses()
        rows = [[esc(e["name"]), e["type"], str(e["id"] or ""), str(uses.get(e["name"], 0)),
                 e["pending"]] for e in self.labels.values()]
        heads = LABEL_COLUMNS
        widths = [max(len(heads[i]), 3, *(len(r[i]) for r in rows)) for i in range(len(heads))]

        def line(cells):
            return "| " + " | ".join(c.ljust(w) for c, w in zip(cells, widths)) + " |"

        return ([line(heads), "| " + " | ".join("-" * w for w in widths) + " |"]
                + [line(r) for r in rows])

    # ---- labels (the free-text sensations / observations) --------------------
    def label_uses(self):
        """name -> number of days that carry it."""
        used = collections.Counter()
        for day in self.days.values():
            for field in LABEL_FIELDS.values():
                used.update(set(day[field]))
        return used

    def all_labels(self):
        """Every label to show: the registry plus names only used by days, most used first.
        Each item: {name, type, id, uses, pending}."""
        uses = self.label_uses()
        kinds = {}
        for day in self.days.values():
            for kind, field in LABEL_FIELDS.items():
                for name in day[field]:
                    kinds.setdefault(name, collections.Counter())[kind] += 1
        out = []
        for name in set(uses) | set(self.labels):
            entry = self.labels.get(name)
            if entry is not None and entry["pending"] == "delete":
                continue
            if entry is not None:
                kind, ident, pending = entry["type"], entry["id"], entry["pending"]
            else:
                kind, ident, pending = kinds[name].most_common(1)[0][0], None, ""
            out.append({"name": name, "type": kind, "id": ident, "uses": uses.get(name, 0),
                        "pending": pending})
        out.sort(key=lambda item: (-item["uses"], item["name"].lower()))
        return out

    def find_label(self, name):
        for item in self.all_labels():
            if item["name"] == name:
                return item
        found = [i for i in self.all_labels() if i["name"].lower() == name.lower()]
        if len(found) == 1:
            return found[0]
        raise CliError("No label named %r (names are case-sensitive; see `labels`)." % name)

    def _touch_days(self, names, change, mark):
        """Apply change(list_by_kind) to the days carrying one of `names`."""
        for day in self.days.values():
            if not any(n in day[f] for f in LABEL_FIELDS.values() for n in names):
                continue
            change(day)
            if mark:
                day["pending"] = True
                day["lastWriteClientUtc"] = now_utc_iso()

    def label_add(self, name, kind):
        name = check_label_name(name)
        if name in [i["name"] for i in self.all_labels()]:
            raise CliError("The label %r already exists." % name)
        old = self.labels.get(name)         # waiting to be deleted: reuse it
        if old is not None:
            old.update(type=kind, pending="edit")
        else:
            self.labels[name] = {"id": None, "name": name, "type": kind, "pending": "new"}

    def label_change(self, name, new_name=None, new_kind=None):
        """Rename and/or retype a label in the registry and on every day that carries it."""
        item = self.find_label(name)
        name = item["name"]
        new_name = check_label_name(new_name) if new_name is not None else name
        new_kind = new_kind or item["type"]
        if new_name == name and new_kind == item["type"]:
            return item
        if new_name != name and new_name in [i["name"] for i in self.all_labels()]:
            raise CliError("The label %r already exists." % new_name)
        target = LABEL_FIELDS[new_kind]

        def change(day):
            for kind, field in LABEL_FIELDS.items():
                items = day[field]
                if name not in items:
                    continue
                if field == target:
                    day[field] = [new_name if x == name else x for x in items]
                else:
                    day[field] = [x for x in items if x != name]
                    if new_name not in day[target]:
                        day[target] = day[target] + [new_name]
            for field in LABEL_FIELDS.values():     # never twice in one list
                seen = []
                for x in day[field]:
                    if x not in seen:
                        seen.append(x)
                day[field] = seen

        entry = self.labels.get(name)
        self._touch_days([name], change, entry is None or entry["id"] is None)
        if entry is None:
            return {"name": new_name, "type": new_kind}
        del self.labels[name]
        entry.update(name=new_name, type=new_kind)
        if not entry["pending"]:
            entry["pending"] = "edit"
        self.labels[new_name] = entry
        return entry

    def label_remove(self, name):
        """Delete a label and take it off every day that carries it."""
        name = self.find_label(name)["name"]

        def change(day):
            for field in LABEL_FIELDS.values():
                day[field] = [x for x in day[field] if x != name]

        entry = self.labels.get(name)
        self._touch_days([name], change, entry is None or entry["id"] is None)
        if entry is not None:
            if entry["id"] is None:
                del self.labels[name]
            else:
                entry["pending"] = "delete"

    def save(self):
        rows = self.row_dates()
        firsts = [d for d in self.first_days()]
        self.meta["format"] = str(DB_FORMAT)
        lines = ["# moncycle.app chart database", "", DB_INTRO, ""]
        for key in ("format", "server", "account", "nickname", "method",
                    "temperature_tracking", "last_sync"):
            lines.append("- %s: %s" % (key, self.meta.get(key, "")))
        lines.append("- days: %d" % len(self.content_dates()))
        lines.append("- pending: %d" % len(self.pending_dates()))
        groups = []
        before = [d for d in rows if not firsts or d < firsts[0]]
        if before:
            groups.append(("Days before the first cycle", None, before))
        for i, start in enumerate(firsts):
            end = firsts[i + 1] if i + 1 < len(firsts) else None
            dates = [d for d in rows if d >= start and (end is None or d < end)]
            title = "Cycle %d - from %s (%d recorded days)" % (i + 1, start, len(dates))
            groups.append((title, start, dates))
        for title, start, dates in groups:
            lines += ["", "## " + title, ""] + self._table(dates, start)
        if self.labels:
            lines += ["", "## Labels", ""] + self._label_table()
        folder = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(folder, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("\n".join(lines) + "\n")
        os.replace(tmp, self.path)


def commit_day(db, iso, new, save=True):
    """Store a locally edited day (marked `pending` until synced). True if it changed."""
    old = db.days.get(iso)
    if old is None and is_empty(new):
        return False
    if old is not None and content_key(old) == content_key(new):
        return False
    new["date"] = iso
    new["lastWriteClientUtc"] = now_utc_iso()
    new["pending"] = True
    db.days[iso] = new
    if save:
        db.save()
    return True


# =============================================================================
# 4. Settings (ini file) and command line merging
# =============================================================================

# flat key -> (section, name, default, description)
SETTINGS = collections.OrderedDict([
    ("server", ("server", "url", DEFAULT_SERVER, "API address of the moncycle.app server")),
    ("timeout", ("server", "timeout", "20", "network timeout in seconds")),
    ("email", ("account", "email", "", "login address")),
    ("token", ("account", "token", "", "login token, written by `login` (never the password)")),
    ("token_name", ("account", "token_name", "moncycle_app.py", "name shown in the server's token list")),
    ("db", ("files", "db", "", "chart database (.md); empty = moncycle.md next to this ini file")),
    ("auto_sync", ("sync", "auto_sync", "no", "yes = sync when the ui starts/ends and after `edit`")),
    ("color", ("display", "color", "auto", "auto | always | never")),
    ("unicode", ("display", "unicode", "auto", "auto | yes | no (no = plain ASCII symbols)")),
    ("lang", ("display", "lang", "en", "en | fr (headers and weekday letters)")),
    ("curve", ("display", "temperature_curve", "yes", "yes | no: draw the temperature curve")),
])


class Config(object):
    """The ini file. Missing file or missing key = default."""

    def __init__(self, path):
        self.path = path
        self.values = {key: spec[2] for key, spec in SETTINGS.items()}
        parser = configparser.ConfigParser(interpolation=None)
        if os.path.exists(path):
            parser.read(path, encoding="utf-8")
            for key, (section, name, _, _) in SETTINGS.items():
                if parser.has_option(section, name):
                    self.values[key] = parser.get(section, name).strip()

    def save(self):
        lines = ["; Settings of moncycle_app.py. Command line options win over this file.",
                 "; The password and the TOTP secret are never stored."]
        section = None
        for key, (sec, name, _, desc) in SETTINGS.items():
            if sec != section:
                lines += ["", "[%s]" % sec]
                section = sec
            lines.append("; " + desc)
            lines.append("%s = %s" % (name, self.values[key]))
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        with open(self.path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("\n".join(lines) + "\n")
        try:
            os.chmod(self.path, 0o600)   # it holds the login token
        except OSError:
            pass


class Settings(object):
    """Effective settings: command line option > ini file > default."""

    def __init__(self, args, config):
        self.args = args
        self.config = config

    def get(self, key):
        value = getattr(self.args, key, None)
        if key == "unicode" and getattr(self.args, "ascii", False):
            value = "no"
        if key == "curve" and getattr(self.args, "no_curve", False):
            value = "no"
        if key == "auto_sync" and getattr(self.args, "auto_sync", False):
            value = "yes"
        if value is None:
            value = self.config.values[key]
        return value

    def flag(self, key):
        return is_yes(str(self.get(key)))

    @property
    def db_path(self):
        explicit = getattr(self.args, "db", None)
        if explicit:
            return os.path.expanduser(explicit)
        local = os.path.join(os.getcwd(), LOCAL_DB_NAME)
        if os.path.isfile(local):
            return local                        # a chart database in the current directory wins
        configured = self.config.values["db"]
        if configured:
            return os.path.expanduser(configured)
        folder = os.path.dirname(os.path.abspath(self.config.path))
        if os.path.basename(self.config.path) == LOCAL_CONFIG_NAME:
            return os.path.join(folder, LOCAL_DB_NAME)
        return os.path.join(folder, DEFAULT_DB_NAME)

    @property
    def timeout(self):
        try:
            return float(self.get("timeout"))
        except ValueError:
            raise CliError("timeout must be a number of seconds")


# =============================================================================
# 5. The API client and the synchronisation
# =============================================================================

class ApiError(Exception):
    def __init__(self, status, code, message, details=None):
        Exception.__init__(self, message)
        self.status, self.code, self.message, self.details = status, code, message, details

    def __str__(self):
        return "%s (%s)" % (self.message, self.code)


class Api(object):
    """Minimal JSON client. Success returns the decoded envelope {'data': ..}."""

    def __init__(self, base, token=None, timeout=20.0):
        self.base = base.rstrip("/")
        self.token = token
        self.timeout = timeout

    def call(self, method, path, query=None, body=None, auth=True):
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if auth:
            if not self.token:
                raise ApiError(401, "not_logged_in",
                               "Not logged in. Run `moncycle_app.py login` first.")
            headers["Authorization"] = "Bearer " + self.token
            # Some web servers (Apache with CGI/FastCGI) drop the Authorization
            # header; the API accepts the same token as a cookie, so send both.
            headers["Cookie"] = "MONCYCLEAPP_TOKEN=" + self.token
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            response = urllib.request.urlopen(request, timeout=self.timeout)
            status, raw = response.getcode(), response.read()
        except urllib.error.HTTPError as err:
            status, raw = err.code, err.read()
        except (urllib.error.URLError, OSError) as err:
            reason = getattr(err, "reason", err)
            raise ApiError(0, "network_error", "Cannot reach %s: %s" % (self.base, reason))
        try:
            payload = json.loads(raw.decode("utf-8")) if raw.strip() else None
        except ValueError:
            raise ApiError(status, "invalid_response", "The server answered something that is not JSON.")
        if status >= 400:
            error = (payload or {}).get("error") or {}
            message = error.get("message") or "HTTP %d" % status
            issues = (error.get("details") or {}).get("issues") or []
            for issue in issues[:5]:
                message += "\n    - %s: %s" % (issue.get("field"), issue.get("message"))
            raise ApiError(status, error.get("code") or "http_%d" % status, message,
                           error.get("details"))
        return payload


def apply_account(db, account):
    """Copy the account settings that change how days are displayed."""
    db.meta["method"] = account.get("method") or db.meta["method"]
    db.meta["temperature_tracking"] = yes_no(account.get("temperatureTracking", True))
    db.meta["nickname"] = account.get("nickname") or ""


def push_labels(db, api, report, out):
    """Send the label changes made locally (create, rename/retype, delete)."""
    for name, entry in list(db.labels.items()):
        if not entry["pending"]:
            continue
        try:
            if entry["pending"] == "delete":
                try:
                    api.call("DELETE", "/description/%d" % entry["id"])
                except ApiError as err:
                    if err.code != "not_found":
                        raise
                del db.labels[name]
            elif entry["pending"] == "new" or entry["id"] is None:
                answer = api.call("POST", "/description", body={
                    "name": name, "type": entry["type"], "lastWriteClientUtc": now_utc_iso()})
                entry.update(id=answer["data"]["id"], pending="")
            else:
                api.call("POST", "/description/%d" % entry["id"], body={
                    "name": name, "type": entry["type"], "lastWriteClientUtc": now_utc_iso()})
                entry["pending"] = ""
            report["labels sent"] += 1
        except ApiError as err:
            if err.status in (400, 404, 409):
                report["failed"] += 1
                out("  label %r: refused by the server: %s" % (name, err.message))
                entry["pending"] = ""      # the next sync brings the server's version back
            else:
                db.save()
                raise
        db.save()


def merge_labels(db, remote):
    """The server lists every label: replace ours, except changes not sent yet."""
    waiting = [e for e in db.labels.values() if e["pending"]]
    by_id = {e["id"]: e for e in waiting if e["id"] is not None}
    created = {e["name"]: e for e in waiting if e["id"] is None}
    merged = collections.OrderedDict()
    for item in remote:
        entry = by_id.pop(item["id"], None)
        created.pop(item["name"], None)    # the server knows it now (made with a day)
        if entry is None:
            entry = {"id": item["id"], "name": item["name"], "pending": "",
                     "type": item.get("type") or "undefined"}
        merged[entry["name"]] = entry
    for name, entry in created.items():    # not sent yet
        merged[name] = entry
    db.labels = merged


def sync_database(db, api, push=True, pull=True, full=False, out=print):
    """Your changes first, then what changed on the server (API guide, section 8)."""
    report = collections.OrderedDict([("sent", 0), ("cleared", 0), ("labels sent", 0),
                                      ("conflicts", 0), ("failed", 0), ("received", 0),
                                      ("removed", 0)])
    account = api.call("GET", "/account")["data"]
    owner = str(account.get("userId"))
    if db.meta.get("account") and db.meta["account"] != owner and db.content_dates():
        raise CliError("This database belongs to another account (id %s, you are %s). "
                       "Use --db with another file." % (db.meta["account"], owner))
    db.meta["account"] = owner
    db.meta["server"] = api.base
    apply_account(db, account)

    if push:
        push_labels(db, api, report, out)
        for iso in db.pending_dates():
            day = db.days[iso]
            try:
                if is_empty(day):
                    query = {"lastWriteClientUtc": day["lastWriteClientUtc"]} \
                        if day["lastWriteClientUtc"] else None
                    api.call("DELETE", "/day/" + iso, query=query)
                    del db.days[iso]
                    report["cleared"] += 1
                else:
                    answer = api.call("POST", "/day/" + iso, body=day_to_wire(day))
                    db.days[iso] = normalize_day(answer["data"])
                    report["sent"] += 1
            except ApiError as err:
                if err.code == "stale_write":
                    # Someone wrote this day after us: drop ours, take the server's.
                    fresh = normalize_day(api.call("GET", "/day/" + iso)["data"])
                    if is_empty(fresh):
                        del db.days[iso]
                    else:
                        db.days[iso] = fresh
                    report["conflicts"] += 1
                    out("  %s: the server has a newer version, yours was dropped" % iso)
                elif err.status == 400:
                    report["failed"] += 1
                    out("  %s: refused by the server: %s" % (iso, err.message))
                else:
                    db.save()
                    raise
            db.save()

    if pull:
        since = None if full else (db.meta.get("last_sync") or None)
        data = api.call("GET", "/timeline_sync", query={"since": since} if since else None)["data"]
        seen = set()
        for raw in data.get("days", []):
            iso = raw["date"]
            seen.add(iso)
            local = db.days.get(iso)
            if local is not None and local["pending"]:
                continue                      # keep our unsent change
            day = normalize_day(raw)
            if is_empty(day):
                if db.days.pop(iso, None) is not None:
                    report["removed"] += 1
            else:
                db.days[iso] = day
                report["received"] += 1
        if full:
            for iso in [d for d, day in db.days.items() if d not in seen and not day["pending"]]:
                del db.days[iso]
                report["removed"] += 1
        if "descriptions" in data:
            merge_labels(db, data["descriptions"])
        db.meta["last_sync"] = data["syncTimestamp"]
    db.save()
    return report


def describe_report(report):
    parts = ["%d %s" % (n, name) for name, n in report.items() if n]
    return ", ".join(parts) if parts else "already up to date"


def make_api(settings, need_token=True):
    token = settings.get("token")
    if need_token and not token:
        raise CliError("Not logged in. Run `moncycle_app.py login` first (or pass --token).")
    return Api(settings.get("server"), token, settings.timeout)


# =============================================================================
# 6. Terminal: colours, symbols, keys
# =============================================================================

ANSI = {"bold": "1", "dim": "2", "italic": "3", "reverse": "7", "red": "31", "green": "32",
        "yellow": "33", "purple": "35", "gray": "90", "bg_red": "41", "bg_green": "42",
        "bg_yellow": "43", "bg_white": "47", "first": "97;40", "cursor": "30;46",
        "black": "30"}

SYMBOLS = {
    True: {"heart": "❤", "peak": "▲", "baby": "☺", "point": "■",
           "ellipsis": "…", "cursor": "▶", "rule": "─", "deg": "°",
           "arrows": {"Up": "↑", "Down": "↓", "Right": "→"}, "arrow_to": "→"},
    False: {"heart": "U", "peak": "^", "baby": "b", "point": "*", "ellipsis": "~",
            "cursor": ">", "rule": "-", "deg": "",
            "arrows": {"Up": "up", "Down": "down", "Right": "right"}, "arrow_to": "->"},
}

TEXT = {
    "en": {"date": "DATE", "day": "DAY", "stamp": "STAMP", "peak": "PEAK", "count": "COUNT",
           "union": "UNION", "sens": "SENSATIONS", "obs": "OBSERVATIONS", "comment": "COMMENT",
           "temp": "TEMP.", "codes": "CODES", "weekdays": "MTWTFSS",
           "unobserved": "day not observed or not filled in", "cycle": "Cycle",
           "before": "Days before the first cycle", "days": "days"},
    "fr": {"date": "DATE", "day": "JOUR", "stamp": "TAMPON", "peak": "PIC", "count": "COMPTEUR",
           "union": "UNION", "sens": "SENSATIONS", "obs": "OBSERVATIONS", "comment": "COMMENTAIRE",
           "temp": "TEMP.", "codes": "CODES", "weekdays": "LMMJVSD",
           "unobserved": "jour non observé ou non renseigné", "cycle": "Cycle",
           "before": "Jours avant le premier cycle", "days": "jours"},
}


class Style(object):
    def __init__(self, enabled):
        self.enabled = enabled

    def __call__(self, text, *names):
        if not self.enabled or not names:
            return text
        return "\x1b[%sm%s\x1b[0m" % (";".join(ANSI[n] for n in names), text)


class Screen(object):
    """Everything display related, resolved once from the settings."""

    def __init__(self, settings):
        mode = settings.get("color")
        tty = sys.stdout.isatty()
        enabled = mode == "always" or (mode == "auto" and tty and "NO_COLOR" not in os.environ
                                       and os.environ.get("TERM") != "dumb")
        if enabled and os.name == "nt":
            os.system("")                      # switches Windows 10+ consoles to ANSI mode
        self.style = Style(enabled)
        uni = settings.get("unicode")
        encoding = (sys.stdout.encoding or "").lower()
        self.sym = SYMBOLS[uni == "yes" or (uni == "auto" and "utf" in encoding)]
        self.text = TEXT.get(settings.get("lang"), TEXT["en"])
        self.curve = settings.flag("curve")
        self.interactive = tty and sys.stdin.isatty()

    @property
    def width(self):
        return shutil.get_terminal_size((100, 30)).columns

    @property
    def height(self):
        return shutil.get_terminal_size((100, 30)).lines

    def clear(self):
        sys.stdout.write("\x1b[2J\x1b[H")


def read_key():
    """One key press as a name ('up', 'enter', 'a', ...). Falls back to typed lines."""
    if not sys.stdin.isatty():
        line = sys.stdin.readline()
        return "quit" if line == "" else (line.strip() or "enter")
    if os.name == "nt":
        import msvcrt
        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):
            return {"H": "up", "P": "down", "K": "left", "M": "right", "I": "pgup",
                    "Q": "pgdn", "G": "home", "O": "end", "S": "delete"}.get(msvcrt.getwch(), "")
        return {"\r": "enter", "\x1b": "esc", "\x08": "backspace"}.get(ch, ch)
    import select
    import termios
    import tty
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        ch = os.read(fd, 1).decode("utf-8", "ignore")
        if ch == "\x1b":
            seq = ""
            while select.select([fd], [], [], 0.05)[0]:
                seq += os.read(fd, 1).decode("utf-8", "ignore")
                if seq[-1:].isalpha() or seq[-1:] == "~":
                    break
            names = {"[A": "up", "[B": "down", "[C": "right", "[D": "left", "[5~": "pgup",
                     "[6~": "pgdn", "[H": "home", "[F": "end", "[3~": "delete", "OH": "home",
                     "OF": "end", "OA": "up", "OB": "down", "OC": "right", "OD": "left"}
            return names.get(seq, "esc" if not seq else "")
        if ch == "\x04":
            return "quit"
        return {"\n": "enter", "\r": "enter", "\x7f": "backspace"}.get(ch, ch)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)


# =============================================================================
# 7. The chart (timeline table, like the paper chart)
# =============================================================================

def fit(text, width, align, ell):
    if len(text) > width:
        text = text[:max(width - 1, 0)] + ell if width > 1 else text[:width]
    if align == "r":
        return text.rjust(width)
    if align == "c":
        return text.center(width)
    return text.ljust(width)


def counters(db):
    """Counters of the chart: +1..+3 after each peak day, +1..+N from a counterStart day."""
    shown = {}
    for iso in db.content_dates():
        n = db.days[iso]["counterStart"]
        if n:
            for k in range(n):       # the counter starts on the day itself: +1, +2, ...
                shown[(to_date(iso) + datetime.timedelta(days=k)).isoformat()] = ("start", k + 1)
    for iso in db.content_dates():
        if db.days[iso]["isPeak"]:
            for k in range(1, 4):
                shown[(to_date(iso) + datetime.timedelta(days=k)).isoformat()] = ("peak", k)
    return shown


def render_segment(db, screen, seg, cursor=None, title=None):
    """Return (header_lines, [(date, line)...], footer_lines) for one cycle."""
    st, sym, tx = screen.style, screen.sym, screen.text
    dates = []
    d = seg["start"]
    while d <= seg["end"]:
        dates.append(d)
        d += ONE_DAY
    isos = [x.isoformat() for x in dates]
    days = [db.get(i) for i in isos]
    shown = counters(db)
    fc = db.method == "fertilityCare"
    temps = [x["temperature"] for x in days if x["temperature"]]
    show_temp = db.temperature_tracking or bool(temps)

    def codes_text(day):
        parts = [day[f] for f in ("codifiedBleedingObservation", "codifiedMucusSensation",
                                  "codifiedMucusObservation", "codifiedNumberObservations",
                                  "codifiedPainObservations") if day[f]]
        if day["codifiedArrow"]:
            parts.append(sym["arrows"].get(day["codifiedArrow"], ""))
        return " ".join(parts)

    def counter_text(iso):
        kind = shown.get(iso)
        return "+%d" % kind[1] if kind else ""

    # Columns: key, header, align, flexible, plain texts.
    cols = [("date", tx["date"], "l", False,
             ["%s %s" % (tx["weekdays"][x.weekday()], x.strftime("%d/%m")) for x in dates]),
            ("day", tx["day"], "r", False, [str(i + 1) for i in range(len(dates))]),
            ("stamp", tx["stamp"], "c", False, ["   "] * len(dates)),
            ("peak", tx["peak"], "c", False, [sym["peak"] if x["isPeak"] else "" for x in days]),
            ("count", tx["count"], "c", False, [counter_text(i) for i in isos]),
            ("union", tx["union"], "c", False, [sym["heart"] if x["sexUnion"] else "" for x in days])]
    if fc:
        cols.append(("codes", tx["codes"], "l", True, [codes_text(x) for x in days]))
    else:
        cols.append(("sens", tx["sens"], "l", True, [", ".join(x["freeMucusSensation"] + x["freeOther"]) for x in days]))
        cols.append(("obs", tx["obs"], "l", True, [", ".join(x["freeMucusObservation"]) for x in days]))
    cols.append(("comment", tx["comment"], "l", True, [x["comment"].replace("\n", " ") for x in days]))
    if show_temp:
        cols.append(("temp", tx["temp"], "r", False,
                     ["%.2f%s" % (x["temperature"], sym["deg"]) if x["temperature"] else "" for x in days]))

    # Temperature curve: a small column where each point sits between min and max.
    lo = hi = None
    curve_w = 0
    if show_temp and screen.curve and temps:
        lo, hi = min(temps), max(temps)
        if hi - lo < 0.1:
            lo, hi = lo - 0.05, hi + 0.05
        curve_w = 16
        cols.append(("curve", "%.2f%s" % (lo, sym["deg"]), "l", False,
                     [" " * curve_w] * len(days)))

    widths = {}
    for key, header, align, flex, texts in cols:
        widths[key] = max([len(header)] + [len(t) for t in texts] + [5 if key == "stamp" else 0])
        if flex:
            widths[key] = min(widths[key], 40)
    if curve_w:
        widths["curve"] = curve_w

    def total():
        return 2 + sum(widths.values()) + 2 * (len(cols) - 1)

    flex = {c[0]: c[1] for c in cols if c[3]}

    def shrink(floor):
        while total() > screen.width:
            room = [k for k in flex if widths[k] > floor(k)]
            if not room:
                return
            widths[max(room, key=lambda k: widths[k])] -= 1

    shrink(lambda k: max(len(flex[k]), 8))               # keep headers readable
    if "curve" in widths:                                # squeeze, then drop the curve
        widths["curve"] = max(8, min(curve_w, curve_w - (total() - screen.width)))
        if total() > screen.width:
            cols = [c for c in cols if c[0] != "curve"]
            del widths["curve"]
        else:
            curve_w = widths["curve"]
    shrink(lambda k: max(len(flex[k]), 8))
    shrink(lambda k: 5)

    def paint(key, i, text):
        day, iso = days[i], isos[i]
        if key == "date":
            if cursor is not None and dates[i] == cursor:
                return st(text, "cursor")
            if day["cycleFirstDay"]:
                return st(text, "first")
            return st(text, "bold") if dates[i].weekday() == 6 else st(text, "gray")
        if key == "day":
            return st(text, "bold") if day["cycleFirstDay"] else text
        if key == "peak":
            return st(text, "yellow")
        if key == "count":
            kind = shown.get(iso)
            return st(text, "yellow" if kind and kind[0] == "peak" else "green", "bold")
        if key == "union":
            return st(text, "red")
        if key == "temp":
            return st(text, "purple")
        if key == "comment":
            return st(text, "italic")
        return text

    def stamp_cell(i):
        width, day = widths["stamp"], days[i]
        baby = sym["baby"] if day["stampBaby"] else " "
        if day["dayNotObserved"]:
            inner = st(" ? ", "gray")
        elif day["stampColor"] and st.enabled:
            block = st("  ", {"Red": "bg_red", "Green": "bg_green", "Yellow": "bg_yellow",
                              "White": "bg_white"}[day["stampColor"]])
            inner = block + baby
        elif day["stampColor"]:
            inner = day["stampColor"][0] + baby + " "
        else:
            inner = " " + baby + " "
        left = (width - 3) // 2
        return " " * left + inner + " " * (width - 3 - left)

    def curve_cell(i):
        temp = days[i]["temperature"]
        if not temp:
            return " " * curve_w
        cells = [" "] * curve_w
        cells[int(round((temp - lo) / (hi - lo) * (curve_w - 1)))] = sym["point"]
        return st("".join(cells), "purple")

    header_cells = []
    for key, header, align, flex, texts in cols:
        if key == "curve":
            hi_text = "%.2f%s" % (hi, sym["deg"])
            gap = max(1, widths[key] - len(header) - len(hi_text))
            header_cells.append(st(header + " " * gap + hi_text, "bold"))
        else:
            header_cells.append(st(fit(header, widths[key], align, sym["ellipsis"]), "bold"))

    rows = []
    for i, d in enumerate(dates):
        pieces = []
        for key, header, align, flex, texts in cols:
            if key == "stamp":
                pieces.append(stamp_cell(i))
            elif key == "curve":
                pieces.append(curve_cell(i))
            else:
                pieces.append(paint(key, i, fit(texts[i], widths[key], align, sym["ellipsis"])))
        marker = st(sym["cursor"], "bold") + " " if cursor is not None and d == cursor else "  "
        rows.append((d, marker + "  ".join(pieces)))

    if title is None:
        if seg["number"]:
            title = "%s %d" % (tx["cycle"], seg["number"])
        else:
            title = tx["before"]
    count = (seg["end"] - seg["start"]).days + 1
    heading = "%s  %s %s %s  (%d %s)" % (title, seg["start"].isoformat(), sym["arrow_to"],
                                         seg["end"].isoformat(), count, tx["days"])
    rule = st(sym["rule"] * min(total(), screen.width), "gray")
    header = ["  " + st(heading, "bold"), "", "  " + "  ".join(header_cells), rule]
    footer = [rule, "  " + st("? " + tx["unobserved"], "gray")]
    return header, rows, footer


def print_segment(db, screen, seg, title=None):
    header, rows, footer = render_segment(db, screen, seg, None, title)
    print("\n".join(header + [line for _, line in rows] + footer))


def pick_segments(db, args, today):
    """Choose the cycles `chart` displays from its options."""
    segs = db.segments(today)
    if getattr(args, "date_from", None) or getattr(args, "date_to", None):
        start = parse_date_arg(args.date_from, today) if args.date_from else segs[0]["start"]
        end = parse_date_arg(args.date_to, today) if args.date_to else today
        if end < start:
            raise CliError("--to is before --from")
        return [{"number": 0, "start": start, "end": end, "title": "Custom range"}]
    if getattr(args, "all", False):
        return segs
    if getattr(args, "last", None):
        return segs[-args.last:]
    if getattr(args, "cycle", None):
        numbered = [s for s in segs if s["number"]]
        n = args.cycle
        if n < 0 and -n <= len(numbered):
            return [numbered[n]]
        for seg in numbered:
            if seg["number"] == n:
                return [seg]
        raise CliError("No cycle %d (there are %d)" % (n, len(numbered)))
    if getattr(args, "date", None):
        day = parse_date_arg(args.date, today)
        for seg in segs:
            if seg["start"] <= day <= seg["end"]:
                return [seg]
        raise CliError("No chart contains %s" % day.isoformat())
    return segs[-1:]


def cycle_table(db, today):
    """Text lines summarising every cycle."""
    rows = [["#", "START", "END", "LENGTH", "PEAK DAY", "AFTER PEAK", "OBSERVED", "NOTES"]]
    for seg in db.segments(today):
        if not seg["number"]:
            continue
        isos = [(seg["start"] + datetime.timedelta(days=i)).isoformat()
                for i in range((seg["end"] - seg["start"]).days + 1)]
        days = [db.get(i) for i in isos]
        peaks = [i for i, x in enumerate(days) if x["isPeak"]]
        notes = []
        if any(x["booleanPregnancyDetected"] for x in days):
            notes.append("pregnancy")
        if seg["end"] >= today >= seg["start"]:
            notes.append("current")
        rows.append([str(seg["number"]), isos[0], isos[-1], str(len(isos)),
                     str(peaks[-1] + 1) if peaks else "-",
                     str(len(isos) - 1 - peaks[-1]) if peaks else "-",
                     str(sum(1 for x in days if not is_empty(x))), ", ".join(notes)])
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return ["  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in rows]


# =============================================================================
# 8. Editing a day: validation, interactive form, one-line summary
# =============================================================================

def parse_stamp(text):
    t = text.strip().lower()
    for name in STAMP_COLORS:
        if t and name.lower().startswith(t):
            return name
    raise ValueError("choose Red, Green, Yellow or White")


def parse_bool(text):
    t = text.strip().lower()
    if t in ("y", "yes", "oui", "true", "1", "on"):
        return True
    if t in ("n", "no", "non", "false", "0", "off"):
        return False
    raise ValueError("answer yes or no")


def parse_labels(text):
    items = [x.strip() for x in text.split(",") if x.strip()]
    if any(len(x) > 256 for x in items):
        raise ValueError("a label is limited to 256 characters")
    return items


def check_label_name(text):
    name = " ".join(str(text).split())
    if not name:
        raise CliError("A label needs a name.")
    if len(name) > 256:
        raise CliError("A label name is limited to 256 characters.")
    return name


def parse_label_type(text):
    """sensation / observation / unclassified, or just s / o / u."""
    word = text.strip().lower()
    for kind in LABEL_TYPES:
        if word and (kind.startswith(word) or (kind == "undefined" and "unclassified".startswith(word))):
            return kind
    raise ValueError("type must be sensation, observation or unclassified")


def label_type_name(kind):
    return "unclassified" if kind == "undefined" else kind


def parse_temperature(text):
    try:
        value = round(float(text.strip().replace(",", ".")), 2)
    except ValueError:
        raise ValueError("a number like 36.55")
    if not 0 < value <= 99.99:
        raise ValueError("between 0.01 and 99.99")
    return value


def parse_time(text):
    m = re.match(r"^(\d{1,2})[:h](\d{2})(?::(\d{2}))?$", text.strip())
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59 or int(m.group(3) or 0) > 59:
        raise ValueError("a time like 06:45")
    return "%02d:%02d:%02d" % (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def parse_counter(text):
    if not text.strip().isdigit() or not 1 <= int(text) <= 255:
        raise ValueError("a whole number from 1 to 255")
    return int(text)


def parse_comment(text):
    if len(text) > 256:
        raise ValueError("a comment is limited to 256 characters")
    return text


def choice_parser(options, label):
    def parse(text):
        t = text.strip().upper()
        for option in options:
            if option.upper() == t:
                return option
        raise ValueError("%s: one of %s" % (label, ", ".join(options)))
    return parse


def parse_bleeding(text):
    t = text.strip().upper()
    if not BLEEDING_RE.match(t):
        raise ValueError("one of VH, H, M, VL, B (add L for spotting), or L")
    return t


def parse_observation_code(text):
    t = text.strip().upper()
    if not OBSERVATION_RE.match(t):
        raise ValueError("any combination of C G K P Y L")
    return t


def day_summary(day, method):
    """A one-line description of a day (used in messages)."""
    parts = []
    if day["cycleFirstDay"]:
        parts.append("day 1")
    if day["stampColor"]:
        parts.append(day["stampColor"].lower() + (" baby" if day["stampBaby"] else ""))
    if day["dayNotObserved"]:
        parts.append("not observed")
    if day["isPeak"]:
        parts.append("peak")
    if day["sexUnion"]:
        parts.append("union")
    if day["booleanPregnancyDetected"]:
        parts.append("pregnancy")
    if day["temperature"]:
        parts.append("%.2f" % day["temperature"])
    parts += day["freeMucusSensation"] + day["freeMucusObservation"] + day["freeOther"]
    parts += [day[f] for f in ("codifiedBleedingObservation", "codifiedMucusSensation",
                               "codifiedMucusObservation", "codifiedNumberObservations",
                               "codifiedPainObservations", "codifiedArrow") if day[f]]
    if day["comment"]:
        parts.append('"%s"' % day["comment"])
    return ", ".join(parts) if parts else "(empty)"


def show_day(db, screen, iso):
    day = db.get(iso)
    st = screen.style
    start, number = db.cycle_of(iso)
    date = to_date(iso)
    lines = [st("%s  %s" % (iso, date.strftime("%A")), "bold")]
    lines.append("  cycle       : " + ("day %d of the cycle starting %s" % (number, start)
                                     if start else "no cycle started yet"))
    if is_empty(day):
        lines.append("  (nothing recorded)")
    else:
        lines.append("  stamp       : %s%s" % (day["stampColor"] or "-", " + baby" if day["stampBaby"] else ""))
        for label, value in (("not observed", day["dayNotObserved"]), ("peak day", day["isPeak"]),
                             ("union", day["sexUnion"]), ("pregnancy", day["booleanPregnancyDetected"]),
                             ("day 1", day["cycleFirstDay"])):
            if value:
                lines.append("  %-12s: yes" % label)
        if day["counterStart"]:
            lines.append("  counter     : starts, shown for %d days" % day["counterStart"])
        if day["temperature"]:
            lines.append("  temperature : %.2f%s" % (day["temperature"],
                         " at " + day["temperatureTime"] if day["temperatureTime"] else ""))
        for label, key in (("sensations", "freeMucusSensation"), ("observations", "freeMucusObservation"),
                           ("other labels", "freeOther")):
            if day[key]:
                lines.append("  %-12s: %s" % (label, ", ".join(day[key])))
        for label, key in (("bleeding", "codifiedBleedingObservation"), ("mucus code", "codifiedMucusSensation"),
                           ("obs. code", "codifiedMucusObservation"), ("number", "codifiedNumberObservations"),
                           ("pain", "codifiedPainObservations"), ("arrow", "codifiedArrow")):
            if day[key]:
                lines.append("  %-12s: %s" % (label, day[key]))
        if day["comment"]:
            lines.append("  comment     : " + day["comment"])
    if day["pending"]:
        lines.append(st("  not sent to the server yet", "yellow"))
    return "\n".join(lines)


def top_labels(db, field, count=8):
    used = collections.Counter()
    for day in db.days.values():
        used.update(day[field])
    return [name for name, _ in used.most_common(count)]


def ask(label, current, show, parse, empty):
    """Prompt: Enter keeps `current`, '-' gives `empty`, otherwise parse the answer."""
    while True:
        raw = input("  %-24s [%s] " % (label, show(current))).strip()
        if not raw:
            return current
        if raw == "-":
            return empty
        try:
            return parse(raw)
        except ValueError as err:
            print("    ! %s" % err)


def edit_form(db, screen, iso):
    """Walk through every field of a day. Returns the new day, or None if cancelled."""
    day = json.loads(json.dumps(db.get(iso)))
    st = screen.style
    print(st("Editing %s" % iso, "bold") +
          st("   (Enter keeps the value, - clears it, Ctrl-C cancels)", "gray"))
    text = str
    flag = yes_no
    shown = lambda v: v if v else ""
    try:
        day["cycleFirstDay"] = ask("First day of a cycle?", day["cycleFirstDay"], flag, parse_bool, False)
        day["stampColor"] = ask("Stamp (R/G/Y/W)", day["stampColor"], shown, parse_stamp, None)
        day["stampBaby"] = ask("Baby on the stamp?", day["stampBaby"], flag, parse_bool, False)
        day["dayNotObserved"] = ask("Day not observed?", day["dayNotObserved"], flag, parse_bool, False)
        day["isPeak"] = ask("Peak day?", day["isPeak"], flag, parse_bool, False)
        day["sexUnion"] = ask("Union?", day["sexUnion"], flag, parse_bool, False)
        if db.method == "fertilityCare":
            day["codifiedBleedingObservation"] = ask("Bleeding (VH,H,M,VL,B[L])", day["codifiedBleedingObservation"], shown, parse_bleeding, None)
            day["codifiedMucusSensation"] = ask("Mucus sensation code", day["codifiedMucusSensation"], shown, choice_parser(MUCUS_SENSATION_CODES, "code"), None)
            day["codifiedMucusObservation"] = ask("Mucus observation (CGKPYL)", day["codifiedMucusObservation"], shown, parse_observation_code, None)
            day["codifiedNumberObservations"] = ask("Number (X1,X2,X3,AD)", day["codifiedNumberObservations"], shown, choice_parser(NUMBER_CODES, "number"), None)
            day["codifiedPainObservations"] = ask("Pain (AP,RAP,LAP)", day["codifiedPainObservations"], shown, choice_parser(PAIN_CODES, "pain"), None)
            day["codifiedArrow"] = ask("Arrow (Up,Down,Right)", day["codifiedArrow"], shown, choice_parser(ARROWS, "arrow"), None)
        else:
            for field, label in (("freeMucusSensation", "Sensations (a, b)"),
                                 ("freeMucusObservation", "Observations (a, b)")):
                usual = top_labels(db, field)
                if usual:
                    print(st("    usual: " + ", ".join(usual), "gray"))
                day[field] = ask(label, day[field], ", ".join, parse_labels, [])
            if day["freeOther"]:
                day["freeOther"] = ask("Unclassified labels", day["freeOther"], ", ".join, parse_labels, [])
        if db.temperature_tracking or day["temperature"]:
            day["temperature"] = ask("Temperature", day["temperature"], lambda v: "%.2f" % v if v else "", parse_temperature, None)
            if day["temperature"]:
                day["temperatureTime"] = ask("Temperature time (hh:mm)", day["temperatureTime"], shown, parse_time, None)
            else:
                day["temperatureTime"] = None
        day["booleanPregnancyDetected"] = ask("Pregnancy detected?", day["booleanPregnancyDetected"], flag, parse_bool, False)
        day["counterStart"] = ask("Counter (days to count)", day["counterStart"], lambda v: str(v) if v else "", parse_counter, None)
        day["comment"] = ask("Comment", day["comment"], text, parse_comment, "")
    except (KeyboardInterrupt, EOFError):
        print("\n  cancelled")
        return None
    return day


# =============================================================================
# 9. Interactive full screen browser (`ui`)
# =============================================================================

HELP_TEXT = """\
 Move        up/down or k/j: day      left/right or [ / ]: previous/next cycle
             PgUp/PgDn: week          t: today     g: go to a date
 Edit        e or Enter: edit the whole day
             1 Red  2 Green  3 Yellow  4 White  0 no stamp
             p peak   u union   f first day of a cycle   b baby   o not observed
             n pregnancy   m temperature   c comment   s sensations   v observations
             x clear the day
 Labels      L: manage labels (add, rename, change type, delete)
 Server      S: synchronise now
 Other       ?: this help      q: quit

 Changes are saved to the database file immediately.  A day marked with '*' in
 the status line has not been sent to the server yet."""

STAMP_KEYS = {"1": "Red", "2": "Green", "3": "Yellow", "4": "White"}
TOGGLE_KEYS = {"p": "isPeak", "u": "sexUnion", "f": "cycleFirstDay", "b": "stampBaby",
               "o": "dayNotObserved", "n": "booleanPregnancyDetected"}


def quick_prompt(label, parse, current, show=str):
    """One-line prompt used by the ui. Returns (changed, value)."""
    try:
        raw = input("%s [%s] (Enter keeps, - clears): " % (label, show(current))).strip()
    except (KeyboardInterrupt, EOFError):
        return False, current
    if not raw:
        return False, current
    if raw == "-":
        return True, None
    try:
        return True, parse(raw)
    except ValueError as err:
        print("! %s" % err)
        input("(press Enter)")
        return False, current


def ui_sync(db, settings, message):
    try:
        report = sync_database(db, make_api(settings), out=lambda text: None)
        message[0] = "Sync: " + describe_report(report)
    except (ApiError, CliError) as err:
        message[0] = "Sync failed: %s" % str(err).splitlines()[0]


def run_ui(db, settings, screen):
    if not screen.interactive:
        raise CliError("`ui` needs a terminal. Use `chart`, `edit` and `sync` in scripts.")
    st = screen.style
    cursor = datetime.date.today()
    message = [""]
    if settings.flag("auto_sync") and settings.get("token"):
        ui_sync(db, settings, message)
    while True:
        today = datetime.date.today()
        segs = db.segments(today, cursor)
        seg = [s for s in segs if s["start"] <= cursor <= s["end"]][0]
        header, rows, footer = render_segment(db, screen, seg, cursor)
        iso = cursor.isoformat()
        day = db.get(iso)
        start, number = db.cycle_of(iso)
        status = "%s %s" % (iso, cursor.strftime("%a"))
        if number:
            status += "  cycle day %d" % number
        status += "  " + day_summary(day, db.method) + (" *" if day["pending"] else "")
        keys = ("up/down day  left/right cycle  e edit  1-4 stamp  p peak  u union  f day 1  "
                "m temp  c comment  L labels  S sync  ? help  q quit")
        room = max(screen.height - len(header) - len(footer) - 4, 5)
        index = [d for d, _ in rows].index(cursor)
        first = min(max(index - room // 2, 0), max(len(rows) - room, 0))
        visible = rows[first:first + room]
        screen.clear()
        print("\n".join(header + [line for _, line in visible] + footer))
        print("  " + st(status[:screen.width - 4], "bold"))
        print("  " + st((message[0] or keys)[:screen.width - 4], "gray"))
        message[0] = ""
        key = read_key()
        if key in ("q", "quit", "esc"):
            break
        elif key in ("up", "k"):
            cursor -= ONE_DAY
        elif key in ("down", "j"):
            cursor += ONE_DAY
        elif key == "pgup":
            cursor -= 7 * ONE_DAY
        elif key == "pgdn":
            cursor += 7 * ONE_DAY
        elif key in ("left", "h", "["):
            cursor = (seg["start"] - ONE_DAY) if cursor == seg["start"] else seg["start"]
        elif key in ("right", "l", "]"):
            cursor = seg["end"] + ONE_DAY
        elif key in ("home",):
            cursor = seg["start"]
        elif key == "end":
            cursor = seg["end"]
        elif key == "t":
            cursor = today
        elif key == "g":
            screen.clear()
            try:
                cursor = parse_date_arg(input("Go to date (2026-03-10, -3, 10/03): "), today)
            except (CliError, EOFError, KeyboardInterrupt) as err:
                message[0] = str(err)
        elif key == "?":
            screen.clear()
            print(HELP_TEXT)
            input("\n(press Enter)")
        elif key in ("e", "enter"):
            screen.clear()
            print(show_day(db, screen, iso) + "\n")
            new = edit_form(db, screen, iso)
            if new is not None and commit_day(db, iso, new):
                message[0] = "Saved."
        elif key in STAMP_KEYS or key == "0":
            new = json.loads(json.dumps(day))
            new["stampColor"] = STAMP_KEYS.get(key)
            if commit_day(db, iso, new):
                message[0] = "Saved."
        elif key in TOGGLE_KEYS:
            new = json.loads(json.dumps(day))
            new[TOGGLE_KEYS[key]] = not new[TOGGLE_KEYS[key]]
            if commit_day(db, iso, new):
                message[0] = "Saved."
        elif key == "m":
            changed, value = quick_prompt("Temperature", parse_temperature, day["temperature"],
                                          lambda v: "%.2f" % v if v else "")
            if changed:
                new = json.loads(json.dumps(day))
                new["temperature"] = value
                if value is None:
                    new["temperatureTime"] = None
                commit_day(db, iso, new)
        elif key in ("c", "s", "v"):
            field = {"c": "comment", "s": "freeMucusSensation", "v": "freeMucusObservation"}[key]
            label = {"c": "Comment", "s": "Sensations (a, b)", "v": "Observations (a, b)"}[key]
            parse = parse_comment if key == "c" else parse_labels
            show = str if key == "c" else ", ".join
            changed, value = quick_prompt(label, parse, day[field], show)
            if changed:
                new = json.loads(json.dumps(day))
                new[field] = value if value is not None else ("" if key == "c" else [])
                commit_day(db, iso, new)
        elif key == "x":
            if not is_empty(day) and quick_prompt("Clear this day? yes/no", parse_bool, False, yes_no)[1]:
                commit_day(db, iso, new_day(iso))
                message[0] = "Day cleared."
        elif key == "L":
            run_labels(db, settings, screen)
        elif key == "S":
            message[0] = "Syncing..."
            ui_sync(db, settings, message)
    if settings.flag("auto_sync") and settings.get("token") and db.pending_dates():
        ui_sync(db, settings, message)
        print(message[0])


LABEL_HELP = ("up/down move  a add  r rename  s sensation  o observation  u unclassified  "
              "d delete  S sync  q back")


def label_rows(db, screen):
    """Printable lines for the label list (header first), one per db.all_labels() item."""
    st = screen.style
    items = db.all_labels()
    width = max([len(i["name"]) for i in items] + [10])
    width = min(width, max(screen.width - 40, 12))
    lines = [st("  %-*s  %-13s %5s" % (width, "LABEL", "TYPE", "DAYS"), "bold")]
    for item in items:
        mark = {"new": " (new)", "edit": " (changed)"}.get(item["pending"], "")
        text = "%-*s  %-13s %5d%s" % (width, fit(item["name"], width, "left", screen.sym["ellipsis"]),
                                      label_type_name(item["type"]), item["uses"], mark)
        lines.append((item, text))
    return items, lines


def run_labels(db, settings, screen):
    """Full screen label manager: add, rename, retype, delete."""
    if not screen.interactive:
        raise CliError("The label manager needs a terminal. Use `labels list|add|rename|type|remove`.")
    st = screen.style
    index, message = 0, [""]
    while True:
        items, lines = label_rows(db, screen)
        index = min(max(index, 0), max(len(items) - 1, 0))
        screen.clear()
        print(st("  Labels", "bold") + st("   sensations are what you feel, observations what you see", "gray"))
        print(lines[0])
        room = max(screen.height - 6, 5)
        first = min(max(index - room // 2, 0), max(len(items) - room, 0))
        for i in range(first, min(first + room, len(items))):
            line = lines[i + 1][1]
            print(st(screen.sym["cursor"] + " " + line, "cursor") if i == index else "  " + line)
        if not items:
            print("  (no label yet: press a to add one)")
        print()
        print("  " + st((message[0] or LABEL_HELP)[:screen.width - 4], "gray"))
        message[0] = ""
        key = read_key()
        current = items[index] if items else None
        try:
            if key in ("q", "quit", "esc"):
                return
            elif key in ("up", "k"):
                index -= 1
            elif key in ("down", "j"):
                index += 1
            elif key == "pgup":
                index -= room
            elif key == "pgdn":
                index += room
            elif key == "home":
                index = 0
            elif key == "end":
                index = len(items) - 1
            elif key == "a":
                name = input("New label: ").strip()
                if name:
                    kind = parse_label_type(input("Type: sensation, observation, unclassified [s/o/u, Enter = s]: ")
                                            or "s")
                    db.label_add(name, kind)
                    db.save()
                    index = [i["name"] for i in db.all_labels()].index(check_label_name(name))
                    message[0] = "Added."
            elif key in ("r", "enter") and current:
                name = input("Rename %r to (Enter cancels): " % current["name"]).strip()
                if name:
                    db.label_change(current["name"], new_name=name)
                    db.save()
                    message[0] = "Renamed on every day that had it."
            elif key in ("s", "o", "u") and current:
                kind = {"s": "sensation", "o": "observation", "u": "undefined"}[key]
                if kind != current["type"]:
                    db.label_change(current["name"], new_kind=kind)
                    db.save()
                    message[0] = "Now a %s." % label_type_name(kind)
            elif key in ("d", "x", "delete") and current:
                if input("Delete %r%s? (y/N) " % (current["name"], " and take it off %d day(s)" % current["uses"]
                                                  if current["uses"] else "")).strip().lower() in ("y", "yes"):
                    db.label_remove(current["name"])
                    db.save()
                    message[0] = "Deleted."
            elif key == "S":
                ui_sync(db, settings, message)
        except CliError as err:
            message[0] = str(err)
        except ValueError as err:
            message[0] = str(err)
        except (KeyboardInterrupt, EOFError):
            pass


# =============================================================================
# 10. Commands
# =============================================================================

def find_config():
    """moncycle_app.ini in the current directory, else the one in ~/.moncycle_app."""
    local = os.path.join(os.getcwd(), LOCAL_CONFIG_NAME)
    return local if os.path.isfile(local) else DEFAULT_CONFIG


class App(object):
    """Everything a command needs."""

    def __init__(self, args):
        self.args = args
        self.config = Config(os.path.expanduser(getattr(args, "config", None) or find_config()))
        self.settings = Settings(args, self.config)
        self.screen = Screen(self.settings)
        self.db = Database(self.settings.db_path)
        self.db.load()
        self.today = datetime.date.today()

    def maybe_auto_sync(self):
        if self.settings.flag("auto_sync") and self.settings.get("token"):
            try:
                report = sync_database(self.db, make_api(self.settings))
                print("sync: " + describe_report(report))
            except (ApiError, CliError) as err:
                print("sync failed (changes kept locally): %s" % str(err).splitlines()[0])


def cmd_chart(app):
    segs = pick_segments(app.db, app.args, app.today)
    for i, seg in enumerate(segs):
        if i:
            print()
        print_segment(app.db, app.screen, seg, seg.get("title"))


def cmd_show(app):
    iso = parse_date_arg(app.args.date or "today", app.today).isoformat()
    print(show_day(app.db, app.screen, iso))


def cmd_cycles(app):
    print("\n".join(cycle_table(app.db, app.today)))


def build_day_from_flags(args, day, method):
    """Apply the edit options to a copy of the day. Returns the list of changed fields."""
    changed = []

    def put(field, value):
        if day[field] != value:
            day[field] = value
            changed.append(field)

    def text_option(name, field, parse):
        value = getattr(args, name, None)
        if value is not None:
            try:
                put(field, None if value.lower() in ("", "none", "-") else parse(value))
            except ValueError as err:
                raise CliError("--%s: %s" % (name.replace("_", "-"), err))

    for name, field in (("first_day", "cycleFirstDay"), ("baby", "stampBaby"), ("peak", "isPeak"),
                        ("union", "sexUnion"), ("not_observed", "dayNotObserved"),
                        ("pregnancy", "booleanPregnancyDetected")):
        value = getattr(args, name, None)
        if value is not None:
            put(field, value)
    text_option("stamp", "stampColor", parse_stamp)
    text_option("arrow", "codifiedArrow", choice_parser(ARROWS, "arrow"))
    text_option("bleeding", "codifiedBleedingObservation", parse_bleeding)
    text_option("mucus_code", "codifiedMucusSensation", choice_parser(MUCUS_SENSATION_CODES, "code"))
    text_option("observation_code", "codifiedMucusObservation", parse_observation_code)
    text_option("number_code", "codifiedNumberObservations", choice_parser(NUMBER_CODES, "number"))
    text_option("pain", "codifiedPainObservations", choice_parser(PAIN_CODES, "pain"))
    text_option("temp", "temperature", parse_temperature)
    text_option("temp_time", "temperatureTime", parse_time)
    text_option("counter", "counterStart", parse_counter)
    if getattr(args, "comment", None) is not None:
        try:
            put("comment", parse_comment(args.comment))
        except ValueError as err:
            raise CliError("--comment: %s" % err)
    for name, field in (("sensation", "freeMucusSensation"), ("observation", "freeMucusObservation")):
        values = getattr(args, name, None)
        if values is not None:
            labels = [v.strip() for v in values if v.strip()]
            if any(len(v) > 256 for v in labels):
                raise CliError("--%s: a label is limited to 256 characters" % name)
            put(field, labels)
    if day["temperature"] is None:
        day["temperatureTime"] = None
    return changed


EDIT_FLAGS = ["first_day", "baby", "peak", "union", "not_observed", "pregnancy", "stamp", "arrow",
              "bleeding", "mucus_code", "observation_code", "number_code", "pain", "temp",
              "temp_time", "counter", "comment", "sensation", "observation"]


def cmd_edit(app):
    args = app.args
    iso = parse_date_arg(args.date or "today", app.today).isoformat()
    old = app.db.get(iso)
    new = json.loads(json.dumps(old))
    if any(getattr(args, name, None) is not None for name in EDIT_FLAGS):
        changed = build_day_from_flags(args, new, app.db.method)
        if not changed:
            print("%s: nothing to change" % iso)
            return
    else:
        if not app.screen.interactive:
            raise CliError("No field given. Pass options such as --stamp or --comment "
                           "(see `edit --help`), or run in a terminal for the form.")
        print(show_day(app.db, app.screen, iso) + "\n")
        new = edit_form(app.db, app.screen, iso)
        if new is None:
            return
    if commit_day(app.db, iso, new):
        print("%s: saved: %s" % (iso, day_summary(new, app.db.method)))
        app.maybe_auto_sync()
    else:
        print("%s: no change" % iso)


def cmd_clear(app):
    iso = parse_date_arg(app.args.date, app.today).isoformat()
    day = app.db.get(iso)
    if is_empty(day):
        print("%s is already empty" % iso)
        return
    if not app.args.yes:
        print(show_day(app.db, app.screen, iso))
        if not app.screen.interactive or input("Clear this day? [y/N] ").strip().lower() not in ("y", "yes"):
            print("Nothing cleared (use --yes to skip the question).")
            return
    commit_day(app.db, iso, new_day(iso))
    print("%s: cleared" % iso)
    app.maybe_auto_sync()


def read_secret(prompt, given):
    if given:
        return given
    if not sys.stdin.isatty():
        raise CliError("%s is needed; run in a terminal or pass it as an option." % prompt.strip(": "))
    return getpass.getpass(prompt)


def ask_captcha(api, email):
    """Show the captcha picture (saved to a temporary file, removed afterwards)."""
    answer = api.call("POST", "/captcha", body={"purpose": "login", "email": email},
                      auth=False)["data"]
    header, _, payload = answer["image"].partition(",")
    suffix = ".png" if "png" in header else ".jpg"
    handle, path = tempfile.mkstemp(suffix=suffix, prefix="moncycle_captcha_")
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(base64.b64decode(payload))
        print("A captcha is required. Open the picture: " + path)
        text = input("Characters shown: ").strip()
    finally:
        os.remove(path)
    return text, answer["token"]


def cmd_login(app):
    args, settings = app.args, app.settings
    api = Api(settings.get("server"), None, settings.timeout)
    email = args.email or settings.get("email")
    if not email:
        if not sys.stdin.isatty():
            raise CliError("An email address is needed (--email).")
        email = input("Email: ").strip()
    password = read_secret("Password: ", getattr(args, "password", None))
    body = {"email": email, "password": password,
            "name": args.name or settings.get("token_name")}
    if args.scope:
        body["scope"] = args.scope
    if args.expires_days:
        body["expiresInDays"] = args.expires_days
    code = args.totp
    captcha = None
    for _ in range(5):
        attempt = dict(body)
        if code:
            attempt["code"] = code
        if captcha:
            attempt["captcha"], attempt["captchaToken"] = captcha
        try:
            data = api.call("POST", "/token", body=attempt, auth=False)["data"]
            break
        except ApiError as err:
            if err.code in ("totp_required", "totp_invalid"):
                code = read_secret("Two-factor code: ", None)
            elif err.code in ("captcha_required", "captcha_expired", "captcha_invalid"):
                if not sys.stdin.isatty():
                    raise
                captcha = ask_captcha(api, email)
            else:
                raise
    else:
        raise CliError("Login failed too many times.")
    app.config.values["email"] = email
    app.config.values["token"] = data["token"]
    app.config.values["server"] = settings.get("server")
    app.config.values["token_name"] = body["name"]
    app.config.save()
    print("Logged in as %s (token %s..., scope %s). Token saved in %s" %
          (email, data.get("prefix"), data.get("scope"), app.config.path))
    print("Next: moncycle_app.py sync")


def cmd_logout(app):
    token = app.settings.get("token")
    if token:
        try:
            Api(app.settings.get("server"), token, app.settings.timeout).call("DELETE", "/token")
            print("Token revoked on the server.")
        except ApiError as err:
            print("Could not revoke the token on the server (%s); forgetting it locally." % err.message)
    app.config.values["token"] = ""
    app.config.save()
    print("Logged out. Local data kept in %s" % app.db.path)


def cmd_sync(app):
    args = app.args
    push, pull = not args.pull_only, not args.push_only
    report = sync_database(app.db, make_api(app.settings), push=push, pull=pull, full=args.full)
    print("sync: " + describe_report(report))


def cmd_status(app):
    db, settings = app.db, app.settings
    content = db.content_dates()
    print("Settings file : %s%s" % (app.config.path, "" if os.path.exists(app.config.path) else " (not created yet)"))
    print("Database file : %s%s" % (db.path, "" if os.path.exists(db.path) else " (not created yet)"))
    print("Server        : %s" % settings.get("server"))
    print("Logged in     : %s" % ("yes (%s)" % (settings.get("email") or "?") if settings.get("token") else "no"))
    print("Method        : %s, temperature tracking %s" % (db.method, yes_no(db.temperature_tracking)))
    print("Days recorded : %d%s" % (len(content), " (%s to %s)" % (content[0], content[-1]) if content else ""))
    print("Cycles        : %d" % len(db.first_days()))
    print("Not sent yet  : %d day(s), %d label change(s)" % (
        len(db.pending_dates()), len([e for e in db.labels.values() if e["pending"]])))
    print("Last sync     : %s" % (db.meta.get("last_sync") or "never"))


def cmd_account(app):
    args, db = app.args, app.db
    patch = {}
    if args.method:
        patch["method"] = args.method
    if args.temperature is not None:
        patch["temperatureTracking"] = args.temperature
    if args.nickname is not None:
        patch["nickname"] = args.nickname
    if patch:
        if "method" in patch:
            db.meta["method"] = patch["method"]
        if "temperatureTracking" in patch:
            db.meta["temperature_tracking"] = yes_no(patch["temperatureTracking"])
        if "nickname" in patch:
            db.meta["nickname"] = patch["nickname"]
        db.save()
        if app.settings.get("token"):
            patch["lastWriteClientUtc"] = now_utc_iso()
            make_api(app.settings).call("POST", "/account", body=patch)
            print("Account updated on the server and locally.")
        else:
            print("Updated locally (not logged in, so not sent to the server).")
    elif app.settings.get("token"):
        data = make_api(app.settings).call("GET", "/account")["data"]
        apply_account(db, data)
        db.save()
        for key in ("loginEmail", "nickname", "method", "temperatureTracking", "birthYear",
                    "timelineAscending", "totpState", "inscriptionDate"):
            print("%-20s: %s" % (key, data.get(key)))
    else:
        print("Local settings: method %s, temperature tracking %s, nickname %s" %
              (db.method, yes_no(db.temperature_tracking), db.meta.get("nickname") or "-"))


def cmd_server(app):
    data = Api(app.settings.get("server"), None, app.settings.timeout).call(
        "GET", "/server_info", auth=False)["data"]
    for key in ("app", "appVersion", "maintenanceMode", "registrationEnabled", "termsOfServiceUrl"):
        print("%-20s: %s" % (key, data.get(key)))


def cmd_config(app):
    args, config = app.args, app.config
    if args.action == "path":
        print(config.path)
    elif args.action == "set":
        if args.key not in SETTINGS:
            raise CliError("Unknown setting %r. Known: %s" % (args.key, ", ".join(SETTINGS)))
        if args.key == "token":
            raise CliError("The token is written by `login`.")
        config.values[args.key] = args.value
        config.save()
        print("%s = %s  (saved in %s)" % (args.key, args.value, config.path))
    else:
        for key, (section, name, default, desc) in SETTINGS.items():
            value = config.values[key]
            if key == "token" and value:
                value = value[:5] + "... (hidden)"
            print("%-11s = %-34s ; %s" % (key, value, desc))


def cmd_labels(app):
    args, db = app.args, app.db
    action = args.action
    if action is None:
        action = "manage" if app.screen.interactive else "list"
    if action == "manage":
        run_labels(db, app.settings, app.screen)
        app.maybe_auto_sync()
        return
    if action == "list":
        st = app.screen.style
        items = db.all_labels()
        if args.type:
            items = [i for i in items if i["type"] == args.type]
        if not items:
            print("No labels yet. `labels add NAME` creates one; labels also appear when you use them in `edit`.")
        for item in items:
            mark = {"new": "  not sent", "edit": "  changed, not sent"}.get(item["pending"], "")
            print("%-30s %-13s %4d day(s)%s" % (item["name"], label_type_name(item["type"]),
                                                 item["uses"], st(mark, "yellow") if mark else ""))
        return
    if action == "add":
        names = [check_label_name(n) for n in args.names]
        if not names:
            raise CliError("Give the label name(s): labels add dry sticky --type sensation")
        for name in names:
            db.label_add(name, args.type or "sensation")
        print("added: " + ", ".join(names))
    elif action == "rename":
        if len(args.names) != 2:
            raise CliError("Usage: labels rename OLD NEW")
        db.label_change(args.names[0], new_name=args.names[1])
        print("renamed %r to %r (on every day that had it)" % (args.names[0], args.names[1].strip()))
    elif action == "type":
        if len(args.names) != 1 or not args.type:
            raise CliError("Usage: labels type NAME --type sensation|observation|unclassified")
        db.label_change(args.names[0], new_kind=args.type)
        print("%r is now a %s" % (args.names[0], label_type_name(args.type)))
    elif action == "remove":
        if not args.names:
            raise CliError("Usage: labels remove NAME [NAME...]")
        for name in args.names:
            item = db.find_label(name)
            if not args.yes and app.screen.interactive:
                answer = input("Delete %r%s? (y/N) " % (item["name"], " and take it off %d day(s)" % item["uses"]
                                                       if item["uses"] else ""))
                if answer.strip().lower() not in ("y", "yes"):
                    print("kept " + item["name"])
                    continue
            db.label_remove(item["name"])
            print("deleted " + item["name"])
    db.save()
    app.maybe_auto_sync()


def cmd_ui(app):
    run_ui(app.db, app.settings, app.screen)


# =============================================================================
# 11. Command line definition (this is what --help prints)
# =============================================================================

DESCRIPTION = """\
Local-first command line client for moncycle.app (menstrual cycle charts).

Your chart is stored in ONE Markdown file and your settings in ONE ini file.
Everything works offline; `sync` talks to the moncycle.app API when you want.

Start here:
  moncycle_app.py                     open the full screen chart (same as `ui`)
  moncycle_app.py edit --stamp red    record today from the command line
  moncycle_app.py chart               print the current cycle
  moncycle_app.py login && moncycle_app.py sync

Files (default folder %(dir)s):
  moncycle.ini   settings, login token (never the password or TOTP secret)
  moncycle.md    the chart database: one table per cycle, readable and editable
A moncycle_app.ini and/or moncycle_app.md in the current directory are used
instead of these (handy for one chart per folder).

Settings come from the command line first, then from the ini file, then defaults.
Dates can be written 2026-03-10, today, yesterday, -3 (3 days ago), +1, 10/03.
"""

EXAMPLES = """\
examples:
  moncycle_app.py ui
  moncycle_app.py chart --last 3
  moncycle_app.py edit yesterday --stamp green --sensation dry --temp 36.55
  moncycle_app.py edit --first-day --stamp red
  moncycle_app.py sync
  moncycle_app.py config set auto_sync yes
"""


def common_options():
    """Options accepted before or after the command name."""
    parser = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    group = parser.add_argument_group("global options (also valid after the command)")
    group.add_argument("--config", metavar="FILE", help="ini settings file (default: ./%s if present, else %s)" % (LOCAL_CONFIG_NAME, DEFAULT_CONFIG))
    group.add_argument("--db", metavar="FILE", help="chart database .md file (default: ./%s if present; ini: db)" % LOCAL_DB_NAME)
    group.add_argument("--server", metavar="URL", help="API address (ini: server; default %s)" % DEFAULT_SERVER)
    group.add_argument("--token", metavar="TOKEN", help="login token, overrides the ini file")
    group.add_argument("--timeout", metavar="SEC", help="network timeout in seconds (ini: timeout)")
    group.add_argument("--color", choices=["auto", "always", "never"], help="colours (ini: color)")
    group.add_argument("--ascii", action="store_true", default=argparse.SUPPRESS,
                       help="plain ASCII symbols instead of unicode")
    group.add_argument("--lang", choices=["en", "fr"], help="language of the chart headers (ini: lang)")
    group.add_argument("--no-curve", action="store_true", default=argparse.SUPPRESS,
                       help="do not draw the temperature curve")
    group.add_argument("--auto-sync", action="store_true", default=argparse.SUPPRESS,
                       help="sync automatically (ini: auto_sync)")
    return parser


def flag_pair(group, name, help_text):
    dest = name.replace("-", "_")
    group.add_argument("--" + name, dest=dest, action="store_true", default=argparse.SUPPRESS, help=help_text)
    group.add_argument("--no-" + name, dest=dest, action="store_false", default=argparse.SUPPRESS,
                       help=argparse.SUPPRESS)


def build_parser():
    common = common_options()
    fmt = argparse.RawDescriptionHelpFormatter
    parser = argparse.ArgumentParser(
        prog="moncycle_app.py", parents=[common], formatter_class=fmt,
        description=DESCRIPTION % {"dir": DEFAULT_DIR}, epilog=EXAMPLES)
    parser.add_argument("--version", action="version", version="moncycle_app.py " + VERSION)
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    def add(name, help_text, func, long_help=None, epilog=None):
        p = sub.add_parser(name, parents=[common], help=help_text, formatter_class=fmt,
                           description=long_help or help_text, epilog=epilog)
        p.set_defaults(func=func)
        return p

    add("ui", "full screen chart browser and editor", cmd_ui,
        "Full screen chart: move with the arrow keys, edit with one key.\n"
        "Press ? inside for the key list. Works in any terminal (falls back to typed\n"
        "commands when raw keys are unavailable).")

    p = add("chart", "print a cycle chart (like the paper chart)", cmd_chart,
            "Print the chart of one or several cycles: date, cycle day, stamp, peak,\n"
            "counter (+1..+3 after a peak), union, sensations/observations (or\n"
            "FertilityCare codes), comment and temperature with its curve.\n"
            "Default: the current (latest) cycle.")
    p.add_argument("date", nargs="?", help="print the cycle that contains this date")
    p.add_argument("-c", "--cycle", type=int, metavar="N", help="cycle number; -1 is the latest")
    p.add_argument("-n", "--last", type=int, metavar="N", help="the last N cycles")
    p.add_argument("-a", "--all", action="store_true", default=argparse.SUPPRESS, help="all cycles")
    p.add_argument("--from", dest="date_from", metavar="DATE", help="custom range start")
    p.add_argument("--to", dest="date_to", metavar="DATE", help="custom range end (default today)")

    p = add("cycles", "list the cycles with their length and peak day", cmd_cycles)

    p = add("show", "show everything recorded for one day", cmd_show)
    p.add_argument("date", nargs="?", help="default: today")

    p = add("edit", "record or change a day (options, or a form when none is given)", cmd_edit,
            "Change one day (default: today). Give options to change fields directly;\n"
            "give none in a terminal to get a step by step form. Fields you do not\n"
            "mention keep their value. Use an empty value (\"\") or `none` to clear a field.\n"
            "Changes are stored locally and sent by the next `sync`.",
            "examples:\n"
            "  moncycle_app.py edit --first-day --stamp red\n"
            "  moncycle_app.py edit yesterday --sensation dry --sensation sticky --temp 36.6\n"
            "  moncycle_app.py edit 10/03 --peak --union --comment \"stretchy\"\n"
            "  moncycle_app.py edit -3 --stamp none --comment \"\"\n")
    p.add_argument("date", nargs="?", help="default: today")
    g = p.add_argument_group("common fields")
    g.add_argument("--stamp", metavar="COLOR", help="red, green, yellow, white or none")
    flag_pair(g, "baby", "baby picture on the stamp (--no-baby to remove)")
    flag_pair(g, "peak", "peak day (--no-peak to remove)")
    flag_pair(g, "union", "sexual union (--no-union to remove)")
    flag_pair(g, "first-day", "day 1 of a new cycle (--no-first-day to remove)")
    flag_pair(g, "not-observed", "day not observed (--no-not-observed to remove)")
    flag_pair(g, "pregnancy", "pregnancy detected (--no-pregnancy to remove)")
    g.add_argument("--temp", metavar="T", help="basal temperature, e.g. 36.55 (none clears)")
    g.add_argument("--temp-time", metavar="HH:MM", help="time the temperature was taken")
    g.add_argument("--counter", metavar="N", help="start a counter shown for N days")
    g.add_argument("--comment", metavar="TEXT", help="free note, 256 characters at most")
    g = p.add_argument_group("cervical mucus method")
    g.add_argument("--sensation", action="append", metavar="LABEL",
                   help="what you feel; repeat for several; replaces the list (\"\" clears)")
    g.add_argument("--observation", action="append", metavar="LABEL",
                   help="what you see; repeat for several; replaces the list (\"\" clears)")
    g = p.add_argument_group("FertilityCare method")
    g.add_argument("--bleeding", metavar="CODE", help="VH, H, M, VL, B (+L for spotting) or L")
    g.add_argument("--mucus-code", metavar="CODE", help="0 2 2W 4 6 8 10 10DL 10SL 10WL")
    g.add_argument("--observation-code", metavar="CODE", help="letters among C G K P Y L")
    g.add_argument("--number-code", metavar="CODE", help="X1 X2 X3 AD")
    g.add_argument("--pain", metavar="CODE", help="AP RAP LAP")
    g.add_argument("--arrow", metavar="DIR", help="up, down or right")

    p = add("labels", "manage the sensation / observation labels", cmd_labels,
            "Labels are the free-text words of the cervical mucus method (dry, sticky,\n"
            "stretchy...). Rename, change the type of, or delete one and every day that\n"
            "carries it follows. Labels used in `edit` appear here automatically.\n"
            "With no action, a terminal opens the label manager (also: L in `ui`).\n"
            "Changes are sent by the next `sync`.",
            "examples:\n"
            "  moncycle_app.py labels\n"
            "  moncycle_app.py labels add \"clear and stretchy\" --type observation\n"
            "  moncycle_app.py labels rename sticky tacky\n"
            "  moncycle_app.py labels type tacky --type sensation\n"
            "  moncycle_app.py labels remove tacky --yes\n")
    p.add_argument("action", nargs="?", choices=["manage", "list", "add", "rename", "type", "remove"],
                   help="default: manage (in a terminal) or list")
    p.add_argument("names", nargs="*", metavar="NAME", help="label name(s); rename takes OLD NEW")
    p.add_argument("-t", "--type", type=lambda t: parse_label_type(t) if t else None,
                   metavar="TYPE", help="sensation, observation or unclassified (filters `list`)")
    p.add_argument("-y", "--yes", action="store_true", help="do not ask before deleting")

    p = add("clear", "empty one day", cmd_clear)
    p.add_argument("date")
    p.add_argument("-y", "--yes", action="store_true", help="do not ask")

    p = add("login", "sign in and keep the token in the ini file", cmd_login,
            "Sign in with your email and password (asked without echo). Only the\n"
            "token is saved; the password and the TOTP secret never are.\n"
            "A two-factor code or a captcha is asked for when the server wants one.")
    p.add_argument("--email", help="login address (saved in the ini file)")
    p.add_argument("--password", help="password (prefer the prompt: options show up in `ps`)")
    p.add_argument("--totp", metavar="CODE", help="6 digit two-factor code")
    p.add_argument("--name", help="how this token is called in the server's list")
    p.add_argument("--scope", choices=["readWrite", "readOnly"], help="token scope (default readWrite)")
    p.add_argument("--expires-days", type=int, metavar="N", help="token lifetime, 1 to 365 days")

    add("logout", "revoke the token on the server and forget it locally", cmd_logout)

    p = add("sync", "exchange days with the server", cmd_sync,
            "Sends your unsent days, then fetches what changed on the server since the\n"
            "last sync. If a day was changed elsewhere after your edit, the server's\n"
            "newer version wins.")
    p.add_argument("--push-only", action="store_true", help="only send your changes")
    p.add_argument("--pull-only", action="store_true", help="only fetch")
    p.add_argument("--full", action="store_true", help="fetch the whole timeline again")

    add("status", "show files, login, counts and unsent changes", cmd_status)

    p = add("account", "show or change the account settings", cmd_account,
            "Without options: show the account. With options: change the tracking\n"
            "method / temperature tracking / nickname locally and on the server.")
    p.add_argument("--method", choices=["cervicalMucus", "fertilityCare"])
    p.add_argument("--temperature", dest="temperature", action="store_true", default=None,
                   help="track temperature")
    p.add_argument("--no-temperature", dest="temperature", action="store_false", help="do not track temperature")
    p.add_argument("--nickname")

    add("server", "ask the server who it is (version, maintenance)", cmd_server)

    p = add("config", "show or change the ini settings", cmd_config,
            "config show           list every setting\n"
            "config set KEY VALUE  change one (server, db, color, lang, auto_sync, ...)\n"
            "config path           print the ini file location")
    p.add_argument("action", nargs="?", choices=["show", "set", "path"], default="show")
    p.add_argument("key", nargs="?")
    p.add_argument("value", nargs="?")
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if getattr(args, "command", None) is None:
            args.func = cmd_ui if sys.stdin.isatty() and sys.stdout.isatty() else None
            if args.func is None:
                parser.print_help()
                return 0
        app = App(args)
        args.func(app)
        return 0
    except CliError as err:
        print("error: %s" % err, file=sys.stderr)
        return 2
    except ApiError as err:
        print("error: %s" % err.message, file=sys.stderr)
        if err.code == "unauthorized":
            print("The token was refused. Run `moncycle_app.py login` again.", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print()
        return 130
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    sys.exit(main())
