#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""moncycle_app.py - a local-first command line client for moncycle.app v16.

Everything you record lives in ONE human readable Markdown file (the "chart
database") and ONE ini file (the settings).  The chart works fully offline;
`sync` exchanges days, cycles and labels with the moncycle.app API (v3)
whenever you want.

Run `moncycle_app.py --help` (or `<command> --help`) for the documentation, and
read README.md for the file formats.  Only the Python 3.6+ standard library is
used.

Copyright (C) 2026 Tech 4 Fertility

This program is free software: you can redistribute it and/or modify it under
the terms of the GNU General Public License as published by the Free Software
Foundation, either version 3 of the License, or (at your option) any later
version.  It is distributed WITHOUT ANY WARRANTY; see the GNU General Public
License for details: <https://www.gnu.org/licenses/>.

Contents:
   1. Helpers                  8. Terminal
   2. FertilityCare notation   9. Chart, recap and statistics
   3. Days and cycles         10. Editing a day
   4. Markdown database       11. Full screen interface
   5. Settings                12. Commands: chart, days, cycles, labels
   6. API client              13. Commands: account, sign-in, data, server
   7. Synchronisation         14. Command line definition
"""

import argparse
import base64
import bisect
import collections
import configparser
import datetime
import getpass
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import textwrap
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from email.utils import parsedate_tz

VERSION = "2.0.0"
USER_AGENT = "moncycle_app.py/" + VERSION
SERVER_VERSIONS = (16, 17)          # moncycle.app versions this program talks to (API v3)
DEFAULT_SERVER = "https://tableau.moncycle.app/api/v3"
DEFAULT_DIR = os.path.join(os.path.expanduser("~"), ".moncycle_app")
DEFAULT_CONFIG = os.path.join(DEFAULT_DIR, "moncycle.ini")
DEFAULT_DB_NAME = "moncycle.md"
LOCAL_CONFIG_NAME = "moncycle_app.ini"   # found in the current directory: used instead of the default
LOCAL_DB_NAME = "moncycle_app.md"
DB_FORMAT = 2
ONE_DAY = datetime.timedelta(days=1)

COMMENT_MAX = 512
CYCLE_NOTE_MAX = 1024
LABEL_MAX = 256
BULK_MAX = 365
COMMENT_JOINER = " | "
SUPPORT_EMAIL = "hello@tech4fertility.org"
DISCLAIMER = ("moncycle.app is an independent app. It is not affiliated with any organisation "
              "that teaches a method, and none has approved it.")
HEALTH_HINT = "Do not enter health information (medication, illnesses)."


class CliError(Exception):
    """A problem the user can fix; printed without a traceback."""


# =============================================================================
# 1. Helpers: dates, texts, escaping, yes/no
# =============================================================================

def now_utc_iso():
    now = datetime.datetime.now(datetime.timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%SZ")


def to_date(text):
    return datetime.datetime.strptime(text, "%Y-%m-%d").date()


def add_days(iso, count):
    return (to_date(iso) + datetime.timedelta(days=count)).isoformat()


def days_between(first, last):
    return (to_date(last) - to_date(first)).days


def parse_date_arg(text, today, month_first=False):
    """Accept 2026-03-10, today, yesterday, tomorrow, +3, -2, 10/03, 10/03/2026.

    With the account's date order MONTH_FIRST, 03/10 is the 10th of March."""
    t = text.strip().lower()
    words = {"today": 0, "t": 0, "now": 0, "yesterday": -1, "y": -1, "tomorrow": 1}
    if t in words:
        return today + datetime.timedelta(days=words[t])
    if re.match(r"^[+-]\d{1,5}$", t):
        return today + datetime.timedelta(days=int(t))
    if re.match(r"^\d{4}-\d{1,2}-\d{1,2}$", t):
        try:
            return to_date(t)
        except ValueError:
            pass
    m = re.match(r"^(\d{1,2})[/.](\d{1,2})(?:[/.](\d{2}|\d{4}))?$", t)
    if m:
        day, month = int(m.group(1)), int(m.group(2))
        if month_first:
            day, month = month, day
        year = int(m.group(3)) if m.group(3) else today.year
        if year < 100:
            year += 2000
        try:
            return datetime.date(year, month, day)
        except ValueError:
            pass
    raise CliError("Not a date: %r (try 2026-03-10, today, yesterday, -3, %s)"
                   % (text, "03/10" if month_first else "10/03"))


def clean_text(text):
    """A free text as the server stores it: no control character, trimmed."""
    text = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(c for c in text if c in "\n\t" or unicodedata.category(c) != "Cc")
    return text.strip(" \n")


def clean_label(text):
    return clean_text(text).lower()


def esc(text, extra=""):
    """Escape text for a Markdown table cell (| and newlines are always escaped)."""
    out = []
    for ch in text:
        if ch == "\\":
            out.append("\\\\")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\t":
            out.append("\\t")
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
            out.append({"n": "\n", "t": "\t"}.get(nxt, nxt))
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
    return str(text).strip().lower() in ("yes", "y", "true", "1", "x", "oui", "on", "❤", "▲")


def yes_no(value):
    return "yes" if value else "no"


def plural(count, word, many=None):
    return "%d %s" % (count, word if count == 1 else many or word + "s")


# =============================================================================
# 2. FertilityCare notation: a note such as "VLB 10KL AD" <-> the API's lists
# =============================================================================
# Same rules as the web app: a note holding only codes is saved (with a warning
# when it does not follow the notation); one holding something else is refused.

FC_FLOWS = ["VH", "VL", "H", "M", "L"]                    # VL before L
FC_DISCHARGES = ["10DL", "10SL", "10WL", "10", "2W", "0", "2", "4", "6", "8"]   # longest first
FC_LETTERS = ["B", "C", "G", "K", "P", "Y", "R", "L"]
FC_NUMBERS = ["X1", "X2", "X3", "AD"]
FC_PAINS = ["RAP", "LAP", "AP"]

# The codes of each API field, in the order the server answers them.
FC_ORDER = collections.OrderedDict([
    ("codifiedBleedingObservation", ["VH", "H", "M", "L", "VL"]),
    ("codifiedMucusSensation", ["0", "2", "2W", "4", "6", "8", "10", "10DL", "10SL", "10WL"]),
    ("codifiedMucusObservation", FC_LETTERS),
    ("codifiedNumberObservations", FC_NUMBERS),
    ("codifiedPainObservations", ["AP", "RAP", "LAP"]),
])

FC_NOTE_RE = re.compile(r"^\s*((VH|VL|H|M|L(?!AP))\s*B?|B)?\s*(10DL|10SL|10WL|10|2W|[02468])?"
                        r"\s*(C/K|[BCGKLPYR]){0,8}\s*(X[123]|AD)?\s*(RAP|LAP|AP)?\s*$", re.I)


def fc_in_order(field, codes):
    return [code for code in FC_ORDER[field] if code in (codes or [])]


def fc_tokens(note):
    """[(part, code)] in the order typed; part "unknown" is one character that is no code."""
    text = str(note or "").upper()
    tokens = []
    rest = text.lstrip()
    first = not text[:1].isspace()

    def starts(codes):
        return next((c for c in codes if rest.startswith(c)), None)

    while rest:
        # "L" is the light flow only when it opens the note, the letter anywhere else
        flows = FC_FLOWS if first else ["VH", "VL", "H", "M"]
        if starts(FC_PAINS):
            part, code = "pain", starts(FC_PAINS)
        elif starts(FC_NUMBERS):
            part, code = "number", starts(FC_NUMBERS)
        elif starts(FC_DISCHARGES):
            part, code = "discharge", starts(FC_DISCHARGES)
        elif starts(flows):
            part, code = "bleeding", starts(flows)
        elif rest.startswith("C/K"):
            part, code = "letters", "C/K"
        elif (rest.startswith("B") and all(p == "bleeding" for p, _ in tokens)
              and not any(c == "B" for _, c in tokens)):
            part, code = "bleeding", "B"          # brown bleeding, beside the flows
        elif rest[0] in FC_LETTERS:
            part, code = "letters", rest[0]
        else:
            part, code = "unknown", rest[0]
        tokens.append((part, code))
        first = False
        rest = rest[len(code):].lstrip()
    return tokens


def fc_problems(note):
    """[(level, message)]: "error" = cannot be saved, "warning" = saved but odd."""
    text = str(note or "").upper()
    if FC_NOTE_RE.match(text):
        return []
    tokens = fc_tokens(text)
    found = lambda part: [c for p, c in tokens if p == part]
    problems = []
    for part in ("bleeding", "discharge", "number", "pain"):
        codes = [c for c in found(part) if part != "bleeding" or c != "B"]
        if len(codes) > 1:
            problems.append(("warning", "%s given more than once: %s" % (part, " ".join(codes))))
    if len(found("letters")) > 8:
        problems.append(("warning", "too many letters: %s" % " ".join(found("letters"))))
    if found("unknown"):
        problems.append(("error", "not a code: %s" % " ".join(found("unknown"))))
    if not problems:
        problems.append(("warning", "parts out of order (bleeding, discharge, letters, number, pain)"))
    return problems


def fc_to_fields(note):
    """A note -> the six API fields. What is no code is left out (check fc_problems first)."""
    found = {part: [] for part in ("bleeding", "discharge", "letters", "number", "pain")}
    brown = False
    for part, code in fc_tokens(note):
        if part == "unknown":
            continue
        if part == "bleeding" and code == "B":
            brown = True
        elif code == "C/K":
            found["letters"] += ["C", "K"]
        else:
            found[part].append(code)
    if not found["discharge"] and "B" in found["letters"]:
        brown = True
    letters = [x for x in found["letters"] if x != "B" or found["discharge"]]
    return collections.OrderedDict([
        ("codifiedBleedingObservation", fc_in_order("codifiedBleedingObservation", found["bleeding"])),
        ("codifiedBleedingBrown", brown),
        ("codifiedMucusSensation", fc_in_order("codifiedMucusSensation", found["discharge"])),
        ("codifiedMucusObservation", fc_in_order("codifiedMucusObservation", letters)),
        ("codifiedNumberObservations", fc_in_order("codifiedNumberObservations", found["number"])),
        ("codifiedPainObservations", fc_in_order("codifiedPainObservations", found["pain"])),
    ])


def fc_from_fields(day):
    """The note shown for a day: "VLB 10KL AD". The letter L alone starts with a space."""
    flows = day.get("codifiedBleedingObservation") or []
    flow = (("L" if "L" in flows else "") + "".join(c for c in flows if c != "L")
            + ("B" if day.get("codifiedBleedingBrown") else ""))
    discharge = "".join(day.get("codifiedMucusSensation") or [])
    letters = day.get("codifiedMucusObservation") or []
    parts = [flow, discharge + "".join(letters),
             "".join(day.get("codifiedNumberObservations") or []),
             "".join(day.get("codifiedPainObservations") or [])]
    note = " ".join(p for p in parts if p)
    if not flow and not discharge and letters[:1] == ["L"]:
        return " " + note
    return note


# =============================================================================
# 3. Days and cycles (plain dicts with the API's field names)
# =============================================================================
# A day does not say itself whether it starts a cycle: cycles are objects of
# their own (as in the API). `revision` is the server version the local copy is
# based on (0 = the server has no such day, None = unknown).

DAY_BOOLS = ["dayNotObserved", "stampBaby", "isPeak", "sexUnion", "observationPaused",
             "codifiedBleedingBrown"]
LABEL_TYPES = ("sensation", "observation", "undefined")
LABEL_FIELDS = collections.OrderedDict([("sensation", "freeMucusSensation"),
                                        ("observation", "freeMucusObservation"),
                                        ("undefined", "freeOther")])
FC_FIELDS = list(FC_ORDER)
LIST_FIELDS = list(LABEL_FIELDS.values()) + FC_FIELDS
SCALAR_FIELDS = ["stampColor", "temperature", "temperatureTime", "codifiedArrow", "counterStart"]
CONTENT_FIELDS = DAY_BOOLS + LIST_FIELDS + SCALAR_FIELDS + ["comment"]

STAMP_COLORS = ["Red", "Green", "Yellow", "White"]
ARROWS = ["Up", "Down", "Right"]
METHODS = ["cervicalMucus", "fertilityCare"]
CYCLE_CONTENT = ["startDate", "comment", "method", "temperatureTracking"]


def new_day(iso):
    day = {"date": iso, "comment": "", "lastWriteClientUtc": None, "revision": 0, "pending": False}
    for name in DAY_BOOLS:
        day[name] = False
    for name in LIST_FIELDS:
        day[name] = []
    for name in SCALAR_FIELDS:
        day[name] = None
    return day


def copy_day(day):
    return json.loads(json.dumps(day))


def normalize_day(raw):
    """Turn a day sent by the server into our local form (unknown fields ignored)."""
    day = new_day(raw["date"])
    for name in DAY_BOOLS:
        day[name] = bool(raw.get(name))
    for name in LIST_FIELDS:
        day[name] = [str(x) for x in (raw.get(name) or [])]
    day["stampColor"] = raw.get("stampColor") or None
    day["codifiedArrow"] = raw.get("codifiedArrow") or None
    temperature = raw.get("temperature")
    day["temperature"] = float(temperature) if temperature else None
    day["temperatureTime"] = (raw.get("temperatureTime") or None) if day["temperature"] else None
    counter = raw.get("counterStart")
    day["counterStart"] = int(counter) if counter else None
    day["comment"] = raw.get("comment") or ""
    day["lastWriteClientUtc"] = raw.get("lastWriteClientUtc") or raw.get("lastWriteDb")
    day["revision"] = int(raw.get("revision") or 0)
    return day


def day_content(day):
    """What a day says, in the form the server stores it (for comparisons)."""
    out = {}
    for name in DAY_BOOLS:
        out[name] = bool(day[name])
    for name in LABEL_FIELDS.values():
        out[name] = sorted(set(clean_label(x) for x in day[name]))
    for name in FC_FIELDS:
        out[name] = fc_in_order(name, day[name])
    out["comment"] = clean_text(day["comment"])
    temperature = day["temperature"]
    out["temperature"] = round(temperature, 2) if temperature and temperature > 0 else None
    taken = day["temperatureTime"] if out["temperature"] else None
    out["temperatureTime"] = (taken + ":00" if taken and len(taken) == 5 else taken) or None
    stamp = day["stampColor"] or None
    if out["stampBaby"] and not stamp:
        stamp = "White"
    elif stamp == "White" and not out["stampBaby"]:
        stamp = None
    out["stampColor"] = stamp
    out["codifiedArrow"] = day["codifiedArrow"] or None
    out["counterStart"] = day["counterStart"] or None
    return out


def same_day(a, b):
    return day_content(a) == day_content(b)


def differing_fields(a, b):
    left, right = day_content(a), day_content(b)
    return [name for name in CONTENT_FIELDS if left[name] != right[name]]


def is_blank(day):
    """True when the day holds no observation at all."""
    blank = new_day(day["date"])
    return all(day[name] == blank[name] for name in CONTENT_FIELDS)


def day_to_wire(day, first_day):
    """The body of POST /day/{date}: the COMPLETE day (a field left out is cleared)."""
    body = {"cycleFirstDay": bool(first_day)}
    for name in DAY_BOOLS + LIST_FIELDS:
        body[name] = day[name]
    for name in SCALAR_FIELDS:
        if day[name] is not None:
            body[name] = day[name]
    body["comment"] = day["comment"]
    if day["lastWriteClientUtc"]:
        body["lastWriteClientUtc"] = day["lastWriteClientUtc"]
    return body


def new_cycle(start, method="cervicalMucus", temperature=True):
    return {"id": None, "startDate": start, "comment": "", "method": method,
            "temperatureTracking": temperature, "finished": False, "revision": 0,
            "lastWriteClientUtc": None, "pending": "", "changed": []}


def normalize_cycle(raw):
    cycle = new_cycle(raw["startDate"], raw.get("method") or "cervicalMucus",
                      bool(raw.get("temperatureTracking")))
    cycle.update(id=raw["id"], comment=raw.get("comment") or "", finished=bool(raw.get("finished")),
                 revision=int(raw.get("revision") or 0),
                 lastWriteClientUtc=raw.get("lastWriteClientUtc"))
    return cycle


def cycle_differences(a, b):
    """The fields of CYCLE_CONTENT that differ."""
    return [name for name in CYCLE_CONTENT
            if (clean_text(a[name]) != clean_text(b[name]) if name == "comment" else a[name] != b[name])]


# ---- figures of a cycle ------------------------------------------------------

def day_kind(day, fc, temperature):
    """How the timeline draws a day: paused, not_observed, R, G, Y, BB (baby),
    none (a temperature or FertilityCare note only), else to_fill."""
    if day is None:
        return "to_fill"
    if day["observationPaused"]:
        return "paused"
    if day["dayNotObserved"]:
        return "not_observed"
    colour = {"Red": "R", "Green": "G", "Yellow": "Y"}.get(day["stampColor"])
    if colour:
        return colour
    if day["stampBaby"]:
        return "BB"
    if (temperature and day["temperature"]) or (fc and fc_from_fields(day)):
        return "none"
    return "to_fill"


def percent(part, whole):
    """Rounded, but never 0 for something nor 100 for less than everything."""
    if part <= 0 or whole <= 0:
        return 0
    if part >= whole:
        return 100
    return min(99, max(1, int(100.0 * part / whole + 0.5)))


def day_runs(numbers):
    """[1,2,3,5] -> [(1,3),(5,5)]; a run of two days is kept as two single days."""
    runs = []
    for n in numbers:
        if runs and n == runs[-1][1] + 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    out = []
    for first, last in runs:
        if last == first + 1:
            out += [(first, first), (last, last)]
        else:
            out.append((first, last))
    return out


def cycle_stats(kinds):
    """`kinds` = day_kind of each day of the cycle, in order."""
    to_fill = [i + 1 for i, kind in enumerate(kinds) if kind == "to_fill"]
    run = longest = 0
    for kind in kinds:
        run = 0 if kind == "to_fill" else run + 1
        longest = max(longest, run)
    last = len(kinds) - 1 if kinds and kinds[-1] == "to_fill" else len(kinds)
    streak = 0
    while streak < last and kinds[last - 1 - streak] != "to_fill":
        streak += 1
    return {"total": len(kinds), "to_fill": to_fill, "streak": streak, "longest": longest,
            "filled": 100 - percent(len(to_fill), len(kinds))}


def cycle_line_length(lengths):
    """Days per line of the recap, from the lengths of the latest complete cycles."""
    lengths = sorted(lengths[:12])
    if len(lengths) < 3:
        return 35
    p80 = lengths[(8 * len(lengths) + 9) // 10 - 1]
    median = (lengths[(len(lengths) - 1) // 2] + lengths[len(lengths) // 2]) / 2.0
    wanted = -(-int(max(p80, median + 5) * 2) // 10) * 5
    return min(45, max(30, wanted))


# ---- temperatures ------------------------------------------------------------

def rounded(value, decimals):
    """Round a half up, ignoring the float's noise (36.45 -> 36.5)."""
    scale = 10 ** decimals
    return int(float("%.12g" % (value * scale)) + 0.5) / float(scale)


def to_unit(celsius, unit):
    return rounded(celsius * 9 / 5.0 + 32, 1) if unit == "F" else rounded(celsius, 2)


def to_celsius(value, unit):
    return rounded((value - 32) * 5 / 9.0 if unit == "F" else value, 2)


def format_temperature(celsius, unit):
    return ("%.1f" if unit == "F" else "%.2f") % to_unit(celsius, unit)


def thermal_average(temperatures, peak):
    """`temperatures` {iso: Celsius} of one cycle, `peak` its first peak date or None.

    Mean of the 3 days before the peak, or of the last 3 days of the last run of
    consecutive days; None when fewer than 3 consecutive days have one."""
    if not temperatures:
        return None
    last = add_days(peak, -1) if peak else max(temperatures)
    found = []
    while len(found) < 3 and last in temperatures:
        found.append(temperatures[last])
        last = add_days(last, -1)
    return sum(found) / 3.0 if len(found) == 3 else None


def thermal_line(average, unit):
    """The height of the line (mean + 0.3 C), in the unit and rounding shown."""
    celsius = average + 0.3
    return rounded(celsius * 9 / 5.0 + 32, 1) if unit == "F" else rounded(celsius, 2)


def minutes_of(clock):
    return int(clock[:2]) * 60 + int(clock[3:5])


# =============================================================================
# 4. The Markdown database (the single local data file)
# =============================================================================

DAY_COLUMNS = ["Date", "Day", "Stamp", "Peak", "Union", "Temp",
               "Sensations", "Observations", "Comment", "More"]
LABEL_COLUMNS = ["Name", "Type", "Id", "Uses", "Pending"]
CYCLE_COLUMNS = ["Start", "Method", "Temp", "Id", "Rev", "Pending", "Written", "Note"]
SERVER_CYCLE_COLUMNS = ["Id", "Start", "Method", "Temp", "Rev", "Gone", "Note"]
CLEARED_COLUMNS = ["Date", "Rev"]

# The rarer fields of a day, in the "More" column: `key` or `key=value`, separated by `;`.
MORE_FLAGS = [("stampBaby", "baby"), ("dayNotObserved", "not_observed"),
              ("observationPaused", "paused")]
MORE_LISTS = [("codifiedBleedingObservation", "bleeding"),
              ("codifiedMucusSensation", "mucus_code"),
              ("codifiedMucusObservation", "observation_code"),
              ("codifiedNumberObservations", "number"),
              ("codifiedPainObservations", "pain")]

META_DEFAULTS = collections.OrderedDict([
    ("format", str(DB_FORMAT)), ("server", ""), ("account", ""), ("nickname", ""),
    ("login_email", ""), ("method", "cervicalMucus"), ("temperature_tracking", "yes"),
    ("language", ""), ("birth_year", ""), ("research", "no"), ("inscription_date", ""),
    ("oldest_day", ""), ("totp_state", ""), ("date_order", "DAY_FIRST"),
    ("temperature_unit", "C"), ("thermal_average", "no"), ("timeline_ascending", "yes"),
    ("day_background_color", "yes"), ("auto_mail_export", "no"), ("notification_emails", ""),
    ("account_etag", ""), ("account_pending", ""), ("last_sync", ""), ("full_pull", "no"),
])

DB_INTRO = """\
<!-- Chart database of moncycle_app.py. You may edit it by hand (keep the table layout).
     "Cycles" lists where each cycle starts; then one table per cycle, one row per day.
       Stamp = Red | Green | Yellow | White      Peak / Union = yes or empty
       Temp is in Celsius                        Sensations / Observations = labels, by commas
       More  = `baby`, `not_observed`, `paused`, `counter=N`, `temp_time=hh:mm:ss`, `arrow=Up`,
               `fc=VLB 10KL AD` (FertilityCare note), `other=a,b`, `written=<UTC time>`,
               `rev=N` (server version, leave it alone) and `pending`.
     `pending` means "not sent to the server yet": add it to a hand-edited row (and `new`,
     `delete` or `edit:comment` in the Pending column of a cycle) so `sync` sends it.
     The `Day` column is computed; ignore it. -->"""


def markdown_table(columns, rows):
    widths = [max([len(columns[i]), 3] + [len(r[i]) for r in rows]) for i in range(len(columns))]

    def line(cells):
        return "| " + " | ".join(c.ljust(w) for c, w in zip(cells, widths)) + " |"

    return ([line(columns), "| " + " | ".join("-" * w for w in widths) + " |"]
            + [line(r) for r in rows])


def list_cell(items):
    return ", ".join(esc(x, ",") for x in items)


def read_list(raw):
    return [unesc(x).strip() for x in split_unescaped(raw, ",") if x.strip()]


def day_row(day, number):
    """The cells of a day in a table."""
    more = [name for field, name in MORE_FLAGS if day[field]]
    if day["counterStart"]:
        more.append("counter=%d" % day["counterStart"])
    if day["temperatureTime"]:
        more.append("temp_time=" + day["temperatureTime"])
    if day["codifiedArrow"]:
        more.append("arrow=" + day["codifiedArrow"])
    if any(day[f] for f in FC_FIELDS) or day["codifiedBleedingBrown"]:
        note = fc_from_fields(day)
        back = fc_to_fields(note)
        if all(back[f] == day[f] for f in FC_FIELDS + ["codifiedBleedingBrown"]):
            more.append("fc=" + esc(note, ";"))
        else:                                   # a combination a note cannot spell
            more += ["%s=%s" % (name, "+".join(day[f])) for f, name in MORE_LISTS if day[f]]
            if day["codifiedBleedingBrown"]:
                more.append("brown")
    if day["freeOther"]:
        more.append("other=" + ",".join(esc(x, ",;") for x in day["freeOther"]))
    if day.get("cycleFirstDay"):                # only in the server version of a conflict
        more.append("first")
    if day["lastWriteClientUtc"]:
        more.append("written=" + day["lastWriteClientUtc"])
    if day["revision"] is None:
        more.append("rev=?")
    elif day["revision"]:
        more.append("rev=%d" % day["revision"])
    if day["pending"]:
        more.append("pending")
    temperature = day["temperature"]
    return [day["date"], str(number) if number else "", day["stampColor"] or "",
            "yes" if day["isPeak"] else "", "yes" if day["sexUnion"] else "",
            "%.2f" % temperature if temperature else "",
            list_cell(day["freeMucusSensation"]), list_cell(day["freeMucusObservation"]),
            esc(day["comment"]), "; ".join(more)]


def read_day_row(cell, old_format):
    """A day (and whether its row says `first`) from the cells of a table row, or None."""
    try:
        iso = to_date(unesc(cell("date"))).isoformat()
    except ValueError:
        return None, False
    day = new_day(iso)
    if old_format:
        day["revision"] = None          # the old API had no revisions
    stamp = unesc(cell("stamp")).strip().capitalize()
    day["stampColor"] = stamp if stamp in STAMP_COLORS else None
    day["isPeak"] = is_yes(cell("peak"))
    day["sexUnion"] = is_yes(cell("union"))
    temp = cell("temp").replace(",", ".")
    try:
        day["temperature"] = float(temp) if temp else None
    except ValueError:
        day["temperature"] = None
    day["freeMucusSensation"] = read_list(cell("sensations"))
    day["freeMucusObservation"] = read_list(cell("observations"))
    day["comment"] = unesc(cell("comment"))
    first, old_codes = False, {}
    for piece in split_unescaped(cell("more"), ";"):
        key, _, raw = piece.strip().partition("=")
        key = key.strip()
        for field, name in MORE_FLAGS:
            if key == name:
                day[field] = True
        for field, name in MORE_LISTS:
            if key == name and raw:
                if old_format:          # one string per field, e.g. bleeding=VHL
                    old_codes[name] = unesc(raw).strip()
                else:
                    day[field] = fc_in_order(field, [c.strip().upper() for c in re.split(r"[+, ]", raw)])
        if key == "pregnancy":          # v2 name of the pause of the observations
            day["observationPaused"] = True
        elif key == "first":
            first = True
        elif key == "brown":
            day["codifiedBleedingBrown"] = True
        elif key == "fc":
            day.update(fc_to_fields(unesc(raw)))
        elif key == "arrow" and raw.strip().capitalize() in ARROWS:
            day["codifiedArrow"] = raw.strip().capitalize()
        elif key == "counter" and raw.strip().isdigit():
            day["counterStart"] = int(raw) or None
        elif key == "temp_time":
            day["temperatureTime"] = unesc(raw).strip() or None
        elif key == "other":
            day["freeOther"] = read_list(raw)
        elif key == "written":
            day["lastWriteClientUtc"] = unesc(raw).strip() or None
        elif key == "rev":
            day["revision"] = int(raw) if raw.strip().isdigit() else None
        elif key == "pending":
            day["pending"] = True
    if old_codes:
        note = "%s %s%s %s %s" % tuple(old_codes.get(name, "") for _, name in MORE_LISTS)
        day.update(fc_to_fields(note.strip()))
    if day["temperature"] is None:
        day["temperatureTime"] = None
    return day, first


class Database(object):
    """The days, cycles and labels of the chart plus the account settings, in one .md file."""

    def __init__(self, path):
        self.path = path
        self.days = {}                          # iso -> day
        self.cycles = []                        # cycle dicts, `pending` "" | new | edit | delete
        self.labels = collections.OrderedDict()  # name -> {id, name, type, pending}
        self.cleared = {}                       # iso -> revision of a day cleared on the server
        self.day_conflicts = {}                 # iso -> the server's version
        self.cycle_conflicts = {}               # cycle id -> the server's version (None: deleted)
        self.meta = dict(META_DEFAULTS)
        self.upgraded = False                   # True: read from the format of version 1

    # ---- account settings ----------------------------------------------------
    @property
    def method(self):
        return self.meta.get("method") or "cervicalMucus"

    @property
    def temperature_tracking(self):
        return is_yes(self.meta.get("temperature_tracking", "yes"))

    @property
    def month_first(self):
        return self.meta.get("date_order") == "MONTH_FIRST"

    @property
    def unit(self):
        return "F" if self.meta.get("temperature_unit") == "F" else "C"

    def flag(self, key):
        return is_yes(self.meta.get(key, ""))

    def set_setting(self, key, value, reset=False):
        """Change an account setting here and remember to send it."""
        self.meta[key] = yes_no(value) if isinstance(value, bool) else str(value)
        waiting = [k for k in self.meta.get("account_pending", "").split(",") if k.lstrip("-") not in ("", key)]
        self.meta["account_pending"] = ",".join(waiting + [("-" if reset else "") + key])

    # ---- days -----------------------------------------------------------------
    def get(self, iso):
        """The stored day, or a fresh empty one (never stored by this call)."""
        day = self.days.get(iso)
        if day is None:
            day = new_day(iso)
            day["revision"] = self.cleared.get(iso, 0)
        return day

    def pending_dates(self):
        return sorted(d for d, day in self.days.items() if day["pending"])

    def row_dates(self):
        """Days written to the file: those with content or waiting to be cleared."""
        return sorted(d for d, day in self.days.items() if day["pending"] or not is_blank(day))

    def content_dates(self):
        return sorted(d for d, day in self.days.items() if not is_blank(day))

    def paused_dates(self):
        return sorted(d for d, day in self.days.items() if day["observationPaused"])

    def commit_day(self, iso, new):
        """Store a locally edited day (marked `pending` until synced). True if it changed."""
        old = self.get(iso)
        if day_content(old) == day_content(new):
            return False
        new = copy_day(new)
        new.pop("cycleFirstDay", None)
        new["stampColor"] = day_content(new)["stampColor"]     # baby alone = White stamp
        if not new["temperature"]:
            new["temperatureTime"] = None
        new.update(date=iso, revision=old["revision"], lastWriteClientUtc=now_utc_iso(), pending=True)
        if is_blank(new) and new["revision"] == 0 and iso not in self.day_conflicts:
            self.days.pop(iso, None)            # the server never had it: nothing to send
        else:
            self.days[iso] = new
            self.cleared.pop(iso, None)
        return True

    # ---- cycles ----------------------------------------------------------------
    def live_cycles(self):
        """The cycles not waiting to be deleted, oldest first."""
        return sorted((c for c in self.cycles if c["pending"] != "delete"), key=lambda c: c["startDate"])

    def cycle_by_id(self, ident):
        return next((c for c in self.cycles if c["id"] == ident), None)

    def cycle_starting(self, iso):
        return next((c for c in self.live_cycles() if c["startDate"] == iso), None)

    def cycle_at(self, iso):
        """The cycle that holds `iso`, or None before the first one."""
        cycles = self.live_cycles()
        i = bisect.bisect_right([c["startDate"] for c in cycles], iso) - 1
        return cycles[i] if i >= 0 else None

    def cycle_number(self, cycle):
        return self.live_cycles().index(cycle) + 1

    def day_number(self, iso):
        cycle = self.cycle_at(iso)
        return days_between(cycle["startDate"], iso) + 1 if cycle else None

    def type_at(self, iso):
        """(FertilityCare?, temperature tracked?) for a date: its cycle's, else the account's."""
        cycle = self.cycle_at(iso)
        if cycle:
            return cycle["method"] == "fertilityCare", cycle["temperatureTracking"]
        return self.method == "fertilityCare", self.temperature_tracking

    def is_finished(self, cycle):
        start = cycle["startDate"]
        return (any(c["startDate"] > start for c in self.live_cycles())
                or any(d >= start for d in self.paused_dates()))

    def start_cycle(self, iso):
        """Start a cycle on `iso`. Returns it, or None when one starts there already."""
        if self.cycle_starting(iso):
            return None
        for cycle in self.cycles:                   # deleted here, not sent yet: take it back
            if cycle["startDate"] == iso and cycle["pending"] == "delete":
                cycle["pending"] = "edit" if cycle["changed"] else ""
                return cycle
        cycle = new_cycle(iso, self.method, self.temperature_tracking)
        cycle.update(pending="new", lastWriteClientUtc=now_utc_iso())
        self.cycles.append(cycle)
        return cycle

    def delete_cycle(self, cycle):
        """Delete a cycle (its days stay and join the cycle before)."""
        self.cycle_conflicts.pop(cycle["id"], None)
        if cycle["id"] is None:
            self.cycles.remove(cycle)
        else:
            cycle.update(pending="delete", lastWriteClientUtc=now_utc_iso())

    def change_cycle(self, cycle, field, value):
        if cycle[field] == value:
            return False
        cycle[field] = value
        cycle["lastWriteClientUtc"] = now_utc_iso()
        if cycle["pending"] != "new":
            cycle["pending"] = "edit"
            if field not in cycle["changed"]:
                cycle["changed"].append(field)
        return True

    def start_bounds(self, cycle, today):
        """(first, last) dates the first day of `cycle` can move to; first may be None."""
        others = [c["startDate"] for c in self.live_cycles() if c is not cycle]
        before = [s for s in others if s < cycle["startDate"]]
        after = [s for s in others if s > cycle["startDate"]]
        low = add_days(max(before), 1) if before else None
        high = add_days(min(after), -1) if after else max(cycle["startDate"], today.isoformat())
        return low, high

    def move_cycle(self, cycle, iso, today):
        low, high = self.start_bounds(cycle, today)
        if (low and iso < low) or iso > high:
            raise CliError("The first day must be %sup to %s."
                           % ("from %s " % low if low else "", high))
        return self.change_cycle(cycle, "startDate", iso)

    def segments(self, today, cursor=None):
        """The timeline as [{number, cycle, start, end, kind}], oldest first.

        kind "cycle"; "before" (days before the first cycle); "paused" (days after a
        pause of the observations, until the next cycle).  A cycle ends at its first
        pause.  The last part is stretched up to today (and to `cursor`)."""
        cycles = self.live_cycles()
        content = [to_date(d) for d in self.content_dates()]
        firsts = [to_date(c["startDate"]) for c in cycles]
        extra = [cursor] if cursor else []
        low = min(content + firsts + extra or [today])
        high = max(content + firsts + extra + [today])
        segs = []

        def add(number, cycle, start, end, kind):
            segs.append({"number": number, "cycle": cycle, "start": start, "end": end, "kind": kind})

        if not cycles:
            add(0, None, low, high, "before")
            return segs
        if low < firsts[0]:
            add(0, None, low, firsts[0] - ONE_DAY, "before")
        pauses = [to_date(d) for d in self.paused_dates()]
        for i, (cycle, start) in enumerate(zip(cycles, firsts)):
            last = i + 1 == len(cycles)
            end = high if last else firsts[i + 1] - ONE_DAY
            pause = next((p for p in pauses if start <= p <= end), None)
            add(i + 1, cycle, start, pause or end, "cycle")
            if pause and pause < end:
                rest = pause + ONE_DAY
                holds = any(rest <= d <= end for d in content + extra)
                if holds or last:
                    add(i + 1, None, rest, end, "paused")
        return segs

    def complete_lengths(self):
        """Lengths of the finished cycles (not those closed by a pause), latest first."""
        starts = [c["startDate"] for c in self.live_cycles()]
        pauses = self.paused_dates()
        out = [days_between(a, b) for a, b in zip(starts, starts[1:])
               if not any(a <= p < b for p in pauses)]
        return out[::-1]

    # ---- labels (the free-text sensations / observations) --------------------
    def label_uses(self):
        """name -> number of days that carry it."""
        used = collections.Counter()
        for day in self.days.values():
            used.update(set(n for field in LABEL_FIELDS.values() for n in day[field]))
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
            if entry is not None and entry["pending"] in ("delete", "drop"):
                continue
            if entry is not None:
                kind, ident, pending = entry["type"], entry["id"], entry["pending"]
            else:
                kind, ident, pending = kinds[name].most_common(1)[0][0], None, ""
            out.append({"name": name, "type": kind, "id": ident, "uses": uses.get(name, 0),
                        "pending": pending})
        out.sort(key=lambda item: (-item["uses"], item["name"]))
        return out

    def find_label(self, name):
        items = self.all_labels()
        for wanted in (name, clean_label(name)):
            for item in items:
                if item["name"] == wanted:
                    return item
        raise CliError("No label named %r (see `labels list`)." % name)

    def _carriers(self, name):
        return [iso for iso, day in sorted(self.days.items())
                if any(name in day[f] for f in LABEL_FIELDS.values())]

    def _mark(self, iso):
        self.days[iso].update(pending=True, lastWriteClientUtc=now_utc_iso())

    def _take_off(self, iso, name):
        for field in LABEL_FIELDS.values():
            self.days[iso][field] = [x for x in self.days[iso][field] if x != name]

    def _put_on(self, iso, name, kind):
        field = LABEL_FIELDS[kind]
        if name not in self.days[iso][field]:
            self.days[iso][field] = self.days[iso][field] + [name]

    def label_add(self, name, kind):
        name = check_label_name(name)
        if kind == "undefined":
            raise CliError("A new label is a sensation or an observation.")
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
        if new_kind == "undefined" and item["type"] != "undefined":
            raise CliError("A label cannot become unclassified again.")
        if new_name != name and new_name in [i["name"] for i in self.all_labels()]:
            raise CliError("The label %r already exists (use `labels merge`)." % new_name)
        entry = self.labels.get(name)
        for iso in self._carriers(name):
            day = self.days[iso]
            for kind, field in LABEL_FIELDS.items():
                if name not in day[field]:
                    continue
                if kind == new_kind:
                    day[field] = [new_name if x == name else x for x in day[field]]
                else:
                    day[field] = [x for x in day[field] if x != name]
                    self._put_on(iso, new_name, new_kind)
            if entry is None or entry["id"] is None:
                self._mark(iso)             # the server does not know it: send the days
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
        entry = self.labels.get(name)
        for iso in self._carriers(name):
            self._take_off(iso, name)
            if entry is None or entry["id"] is None:
                self._mark(iso)
        if entry is not None:
            if entry["id"] is None:
                del self.labels[name]
            else:
                entry["pending"] = "delete"

    def _retire(self, name):
        """A label whose days were rewritten: delete it once they are sent."""
        entry = self.labels.get(name)
        if entry is None or entry["id"] is None:
            self.labels.pop(name, None)
        else:
            entry["pending"] = "drop"

    def merge_plan(self, source, target):
        source, target = self.find_label(source), self.find_label(target)
        if source["name"] == target["name"]:
            raise CliError("Choose two different labels.")
        if target["type"] == "undefined":
            raise CliError("Give %r a type first (labels type)." % target["name"])
        return source, target, self._carriers(source["name"])

    def merge_labels_into(self, source, target):
        """Every day that carries `source` carries `target` instead."""
        source, target, dates = self.merge_plan(source, target)
        for iso in dates:
            self._take_off(iso, source["name"])
            self._put_on(iso, target["name"], target["type"])
            self._mark(iso)
        self._retire(source["name"])
        return dates

    def comment_plan(self, name):
        """What moving a label into the comments would do: ({iso: comment}, kept, too_long)."""
        name = self.find_label(name)["name"]
        change, kept, too_long = collections.OrderedDict(), [], []
        joiner = COMMENT_JOINER
        for iso in self._carriers(name):
            comment = self.days[iso]["comment"]
            items = joiner + joiner.join(line.strip() for line in comment.split("\n")) + joiner
            if joiner + name + joiner in items:
                kept.append(iso)
                continue
            joined = comment + joiner + name if comment else name
            if len(joined) > COMMENT_MAX:
                too_long.append(iso)
            else:
                change[iso] = joined
        return change, kept, too_long

    def label_to_comments(self, name):
        name = self.find_label(name)["name"]
        change, kept, too_long = self.comment_plan(name)
        if too_long:
            raise CliError("Nothing changed: the comment would pass %d characters on %s."
                           % (COMMENT_MAX, ", ".join(too_long)))
        entry = self.labels.get(name)
        for iso in self._carriers(name):
            self._take_off(iso, name)
            if iso in change:
                self.days[iso]["comment"] = change[iso]
                self._mark(iso)
            elif entry is None or entry["id"] is None:
                self._mark(iso)
        self._retire(name)
        return change, kept

    # ---- reading the file ----------------------------------------------------
    def load(self):
        if not os.path.exists(self.path):
            return
        with open(self.path, encoding="utf-8") as handle:
            lines = handle.read().split("\n")
        columns, section, firsts = None, "header", []
        for line in lines:
            text = line.strip()
            if text.startswith("## "):
                title = text[3:].strip().lower()
                columns = None
                section = ("cycles" if title == "cycles" else
                           "labels" if title.startswith("labels") else
                           "cleared" if title.startswith("cleared") else
                           "day_conflicts" if title.startswith("to choose: days") else
                           "cycle_conflicts" if title.startswith("to choose: cycles") else "days")
                continue
            if section == "header" and text.startswith("- ") and ":" in text:
                key, _, value = text[2:].partition(":")
                self.meta[key.strip()] = value.strip()
                continue
            if not text.startswith("|"):
                continue
            cells = [c.strip() for c in split_unescaped(text, "|")][1:-1]
            if not cells:
                continue
            if cells[0].lower() in ("date", "name", "start", "id"):
                columns = {name.lower(): i for i, name in enumerate(cells)}
                continue
            if columns is None or all(re.match(r"^:?-+:?$", c) for c in cells):
                continue

            def cell(name, cells=cells, columns=columns):
                i = columns.get(name)
                return cells[i] if i is not None and i < len(cells) else ""

            old = self.meta.get("format") == "1"
            if section == "labels":
                self._read_label(cell)
            elif section == "cycles":
                self._read_cycle(cell)
            elif section == "cleared":
                if cell("rev").isdigit():
                    self.cleared[unesc(cell("date"))] = int(cell("rev"))
            elif section == "cycle_conflicts":
                self._read_server_cycle(cell)
            else:
                day, first = read_day_row(cell, old)
                if day is None:
                    continue
                if section == "day_conflicts":
                    day.update(cycleFirstDay=first, pending=False)
                    self.day_conflicts[day["date"]] = day
                else:
                    self.days[day["date"]] = day
                    if first and old:
                        firsts.append(day)
        if self.meta.get("format") == "1":
            self._upgrade(firsts)
        elif self.meta.get("format") != str(DB_FORMAT):
            raise CliError("%s has the format %s, written by a newer version of this program."
                           % (self.path, self.meta.get("format")))

    def _upgrade(self, firsts):
        """A database of version 1 (API v2): cycles become objects, everything is fetched again."""
        for day in firsts:
            cycle = new_cycle(day["date"], self.method, self.temperature_tracking)
            cycle.update(pending="new", lastWriteClientUtc=day["lastWriteClientUtc"])
            self.cycles.append(cycle)
        for name in list(self.labels):              # label names are now lower case
            entry = self.labels.pop(name)
            entry["name"] = clean_label(name)
            self.labels[entry["name"]] = entry
        for day in self.days.values():
            for field in LABEL_FIELDS.values():
                day[field] = list(collections.OrderedDict.fromkeys(clean_label(x) for x in day[field]))
        self.meta.update(format=str(DB_FORMAT), last_sync="", full_pull="yes")
        self.upgraded = True

    def _read_label(self, cell):
        name = unesc(cell("name")).strip()
        if not name:
            return
        kind = unesc(cell("type")).strip().lower()
        kind = "undefined" if kind == "unclassified" else kind
        pending = cell("pending").strip().lower()
        self.labels[name] = {
            "id": int(cell("id")) if cell("id").isdigit() else None, "name": name,
            "type": kind if kind in LABEL_TYPES else "undefined",
            "pending": pending if pending in ("new", "edit", "delete", "drop") else ""}

    def _read_cycle(self, cell):
        try:
            start = to_date(unesc(cell("start"))).isoformat()
        except ValueError:
            return
        method = cell("method") if cell("method") in METHODS else self.method
        cycle = new_cycle(start, method, is_yes(cell("temp")))
        pending, _, fields = cell("pending").partition(":")
        cycle.update(
            id=int(cell("id")) if cell("id").isdigit() else None,
            revision=int(cell("rev")) if cell("rev").isdigit() else 0,
            pending=pending if pending in ("new", "edit", "delete") else "",
            changed=[f for f in fields.split(",") if f in CYCLE_CONTENT],
            lastWriteClientUtc=cell("written") or None, comment=unesc(cell("note")))
        if cycle["id"] is None and cycle["pending"] != "delete":
            cycle["pending"] = "new"
        self.cycles.append(cycle)

    def _read_server_cycle(self, cell):
        if not cell("id").isdigit():
            return
        ident = int(cell("id"))
        if is_yes(cell("gone")):
            self.cycle_conflicts[ident] = None
            return
        cycle = new_cycle(unesc(cell("start")), cell("method") or "cervicalMucus", is_yes(cell("temp")))
        cycle.update(id=ident, revision=int(cell("rev") or 0), comment=unesc(cell("note")))
        self.cycle_conflicts[ident] = cycle

    # ---- writing the file ----------------------------------------------------
    def _day_table(self, days, start):
        rows = [day_row(day, days_between(start, day["date"]) + 1 if start else 0) for day in days]
        return markdown_table(DAY_COLUMNS, rows)

    def text(self):
        """The whole file."""
        self.meta["format"] = str(DB_FORMAT)
        lines = ["# moncycle.app chart database", "", DB_INTRO, ""]
        lines += ["- %s: %s" % (key, self.meta.get(key, "")) for key in META_DEFAULTS]
        lines.append("- days: %d" % len(self.content_dates()))
        lines.append("- pending: %d" % len(self.pending_dates()))
        cycles = sorted(self.cycles, key=lambda c: c["startDate"])
        if cycles:
            rows = []
            for c in cycles:
                pending = c["pending"]
                if pending == "edit":
                    pending += ":" + ",".join(c["changed"])
                rows.append([c["startDate"], c["method"], yes_no(c["temperatureTracking"]),
                             str(c["id"] or ""), str(c["revision"] or ""), pending,
                             c["lastWriteClientUtc"] or "", esc(c["comment"])])
            lines += ["", "## Cycles", ""] + markdown_table(CYCLE_COLUMNS, rows)
        rows = self.row_dates()
        firsts = [c["startDate"] for c in self.live_cycles()]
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
            lines += ["", "## " + title, ""] + self._day_table([self.days[d] for d in dates], start)
        if self.labels:
            uses = self.label_uses()
            table = [[esc(e["name"]), e["type"], str(e["id"] or ""), str(uses.get(e["name"], 0)),
                      e["pending"]] for e in self.labels.values()]
            lines += ["", "## Labels", ""] + markdown_table(LABEL_COLUMNS, table)
        if self.cleared:
            table = [[d, str(rev)] for d, rev in sorted(self.cleared.items())]
            lines += ["", "## Cleared days", ""] + markdown_table(CLEARED_COLUMNS, table)
        if self.day_conflicts:
            days = [self.day_conflicts[d] for d in sorted(self.day_conflicts)]
            lines += ["", "## To choose: days (the server's version)", ""] + self._day_table(days, None)
        if self.cycle_conflicts:
            table = []
            for ident, c in sorted(self.cycle_conflicts.items()):
                if c is None:
                    table.append([str(ident), "", "", "", "", "yes", ""])
                else:
                    table.append([str(ident), c["startDate"], c["method"], yes_no(c["temperatureTracking"]),
                                  str(c["revision"]), "", esc(c["comment"])])
            lines += ["", "## To choose: cycles (the server's version)", ""]
            lines += markdown_table(SERVER_CYCLE_COLUMNS, table)
        return "\n".join(lines) + "\n"

    def save(self):
        folder = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(folder, exist_ok=True)
        if self.upgraded and os.path.exists(self.path):
            shutil.copyfile(self.path, self.path + ".v1.bak")     # once, before the first rewrite
            self.upgraded = False
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(self.text())
        os.replace(tmp, self.path)


def check_label_name(text):
    name = clean_label(" ".join(str(text).split()))
    if not name:
        raise CliError("A label needs a name.")
    if len(name) > LABEL_MAX:
        raise CliError("A label name is limited to %d characters." % LABEL_MAX)
    return name


# =============================================================================
# 5. Settings (ini file) and command line merging
# =============================================================================

# flat key -> (section, name, default, description)
SETTINGS = collections.OrderedDict([
    ("server", ("server", "url", DEFAULT_SERVER, "API address of the moncycle.app server")),
    ("timeout", ("server", "timeout", "20", "network timeout in seconds")),
    ("email", ("account", "email", "", "login address")),
    ("token", ("account", "token", "", "login token, written by `login` (never the password)")),
    ("token_name", ("account", "token_name", "moncycle_app.py", "name shown in the server's token list")),
    ("db", ("files", "db", "", "chart database (.md); empty = moncycle.md next to this ini file")),
    ("auto_sync", ("sync", "auto_sync", "no", "yes = sync when the ui starts/ends and after changes")),
    ("color", ("display", "color", "auto", "auto | always | never")),
    ("unicode", ("display", "unicode", "auto", "auto | yes | no (no = plain ASCII symbols)")),
    ("lang", ("display", "lang", "en", "en | fr (headers, month and weekday names)")),
    ("curve", ("display", "temperature_curve", "yes", "yes | no: draw the temperature curve")),
    ("order", ("display", "order", "account", "account | newest | oldest: which days are listed first")),
    ("dismissed", ("display", "dismissed_message", "", "server message you hid (written by `news --dismiss`)")),
])


def normalize_server(url):
    """https://host -> https://host/api/v3 (an address of the old API v2 is upgraded)."""
    url = (url or "").strip().rstrip("/")
    if url.endswith("/api/v2"):
        return url[:-1] + "3"
    if url and not re.search(r"/api/v\d+$", url):
        return url + "/api/v3"
    return url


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
        self.values["server"] = normalize_server(self.values["server"]) or DEFAULT_SERVER

    def save(self):
        lines = ["; Settings of moncycle_app.py. Command line options win over this file.",
                 "; The password and the TOTP secret are never stored."]
        section = None
        for key, (sec, name, _, desc) in SETTINGS.items():
            if sec != section:
                lines += ["", "[%s]" % sec]
                section = sec
            lines.append("; " + desc)
            lines.append("%s = %s" % (name, " ".join(self.values[key].split("\n"))))
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with open(descriptor, "w", encoding="utf-8", newline="\n") as handle:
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
        return normalize_server(value) if key == "server" else value

    def flag(self, key):
        return is_yes(self.get(key))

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
# 6. The API client (API v3, JSON)
# =============================================================================

ERROR_HINTS = {
    "unauthorized": "The token was refused. Run `moncycle_app.py login` again.",
    "read_only_token": "This token can only read. Sign in again without `--scope readOnly`.",
    "demo_account": "The public demo accounts cannot do this.",
    "maintenance": "The server is in maintenance; try again later.",
    "schema_mismatch": "The server is being updated; try again later.",
}


class ApiError(Exception):
    def __init__(self, status, code, message, details=None):
        Exception.__init__(self, message)
        self.status, self.code, self.message = status, code, message
        self.details = details or {}

    def __str__(self):
        return "%s (%s)" % (self.message, self.code)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """The API never redirects; following one could hand the token to another host."""

    def redirect_request(self, *args, **kwargs):
        return None


class Api(object):
    def __init__(self, base, token=None, timeout=20.0):
        self.base = base.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.opener = urllib.request.build_opener(NoRedirect)
        self.info = None
        self.meta = {}

    def request(self, method, path, query=None, body=None, raw=None, auth=True, headers=None,
                binary=False):
        """Returns (status, headers, value): the `data` of the answer (bytes with `binary`),
        None for 204 and 304.  Raises ApiError."""
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        sent = {"Accept": "*/*" if binary else "application/json", "User-Agent": USER_AGENT}
        data = raw
        if body is not None:
            data = json.dumps(body).encode("utf-8")
        if data is not None:
            sent["Content-Type"] = "application/json"
        if auth:
            if not self.token:
                raise ApiError(401, "not_logged_in",
                               "Not logged in. Run `moncycle_app.py login` first.")
            sent["Authorization"] = "Bearer " + self.token
            # Some web servers (Apache with CGI/FastCGI) drop the Authorization
            # header; the API accepts the same token as a cookie, so send both.
            sent["Cookie"] = "MONCYCLEAPP_TOKEN=%s; __Host-MONCYCLEAPP_TOKEN=%s" % (self.token, self.token)
        sent.update(headers or {})
        request = urllib.request.Request(url, data=data, headers=sent, method=method)
        try:
            response = self.opener.open(request, timeout=self.timeout)
            status, answered, content = response.getcode(), response.headers, response.read()
        except urllib.error.HTTPError as err:
            status, answered, content = err.code, err.headers, err.read()
        except (urllib.error.URLError, OSError, ValueError) as err:
            reason = getattr(err, "reason", err)
            raise ApiError(0, "network_error", "Cannot reach %s: %s" % (self.base, reason))
        if status == 304 or status == 204:
            return status, answered, None
        if 300 <= status < 400:
            raise ApiError(status, "redirected", "The server redirects to %s; set `config set server` to "
                           "the right address." % answered.get("Location"))
        if binary and status < 300:
            return status, answered, content
        try:
            payload = json.loads(content.decode("utf-8")) if content.strip() else {}
        except ValueError:
            payload = None
        if status >= 400:
            error = payload.get("error") if isinstance(payload, dict) else None
            error = error or {}
            message = error.get("message") or (
                "The server refused the request (HTTP %d)%s"
                % (status, ": too many requests, wait a moment" if status == 429 else ""))
            details = error.get("details") or {}
            for issue in (details.get("issues") or [])[:5]:
                message += "\n    - %s: %s" % (issue.get("field") or issue.get("path") or "?",
                                              issue.get("message") or issue.get("code"))
            raise ApiError(status, error.get("code") or "http_%d" % status, message, details)
        if not isinstance(payload, dict) or "data" not in payload:
            raise ApiError(status, "invalid_response",
                           "The server answered something unexpected. Is %s the API address?" % self.base)
        self.meta = payload.get("meta") or {}       # what a write did, besides `data`
        return status, answered, payload["data"]

    def call(self, method, path, **options):
        return self.request(method, path, **options)[2]

    def days(self, dates):
        """{date: day} as the server has them now, empty days included."""
        found = {}
        for i in range(0, len(dates), 100):
            for day in self.call("GET", "/day", query={"dates": ",".join(dates[i:i + 100])}):
                found[day["date"]] = day
        return found

    def server_info(self):
        if self.info is None:
            self.info = self.call("GET", "/server_info", auth=False)
        return self.info

    def check_server(self):
        """Nothing is sent to a server this program was not written for."""
        try:
            info = self.server_info()
        except ApiError as err:
            if err.status != 404:
                raise
            raise CliError("No API v3 at %s: check the address; the server must be moncycle.app "
                           "%d or later. Nothing was sent." % (self.base, SERVER_VERSIONS[0]))
        version = str(info.get("appVersion"))
        found = re.match(r"^v?(\d+)(dev)?$", version)
        if not found or not SERVER_VERSIONS[0] <= int(found.group(1)) <= SERVER_VERSIONS[1]:
            raise CliError("This program works with moncycle.app versions %d to %d; the server says %r. "
                           "Nothing was sent." % (SERVER_VERSIONS + (version,)))
        if info.get("maintenanceMode"):
            raise CliError("The server is in maintenance; try again later.")
        return info


# =============================================================================
# 7. Synchronisation
# =============================================================================

# (key in the database, name in the API, type)
ACCOUNT_FIELDS = [("method", "method", str), ("temperature_tracking", "temperatureTracking", bool),
                  ("nickname", "nickname", str), ("language", "language", str),
                  ("birth_year", "birthYear", int), ("research", "research", bool),
                  ("date_order", "dateOrder", str), ("temperature_unit", "temperatureUnit", str),
                  ("thermal_average", "thermalAverage", bool),
                  ("timeline_ascending", "timelineAscending", bool),
                  ("day_background_color", "dayBackgroundColor", bool),
                  ("auto_mail_export", "autoMailExport", bool)]
DISPLAY_KEYS = ["date_order", "temperature_unit", "thermal_average", "timeline_ascending",
                "day_background_color"]


def pending_settings(db):
    """{database key: True when it goes back to its default}."""
    out = collections.OrderedDict()
    for item in db.meta.get("account_pending", "").split(","):
        if item.lstrip("-"):
            out[item.lstrip("-")] = item.startswith("-")
    return out


def apply_account(db, account):
    """Copy the account into the database (changes not sent yet stay)."""
    options = account.get("settings") or {}
    waiting = pending_settings(db)
    for key, name, kind in ACCOUNT_FIELDS:
        if key in waiting:
            continue
        value = options[name].get("value") if name in options else account.get(name)
        if value is None:
            value = META_DEFAULTS[key]
        db.meta[key] = yes_no(value) if isinstance(value, bool) else str(value)
    db.meta["login_email"] = account.get("loginEmail") or ""
    db.meta["inscription_date"] = account.get("inscriptionDate") or ""
    db.meta["oldest_day"] = account.get("oldestDay") or ""
    db.meta["totp_state"] = account.get("totpState") or ""
    if "notificationEmails" in options:
        db.meta["notification_emails"] = options["notificationEmails"].get("value") or ""


def fetch_account(db, api):
    """GET /account (skipped by the server when unchanged)."""
    headers = {}
    if db.meta.get("account_etag") and db.meta.get("account"):
        headers["If-None-Match"] = db.meta["account_etag"]
    status, answered, data = api.request("GET", "/account", headers=headers)
    if status == 304:
        return
    owner = str(data.get("userId"))
    if db.meta.get("account") and db.meta["account"] != owner and (db.content_dates() or db.cycles):
        raise CliError("This database belongs to another account (id %s, you are %s). "
                       "Use --db with another file." % (db.meta["account"], owner))
    first_time = not db.meta.get("account")
    db.meta["account"] = owner
    apply_account(db, data)
    db.meta["account_etag"] = answered.get("ETag") or ""
    if first_time:          # cycles started before the account was known get its type
        for cycle in db.cycles:
            if cycle["pending"] == "new":
                cycle.update(method=db.method, temperatureTracking=db.temperature_tracking)


def push_account(db, api, out):
    """Send the account settings changed here.  Returns how many."""
    waiting = pending_settings(db)
    if not waiting:
        return 0
    if "method" in waiting or "temperature_tracking" in waiting:     # the type goes as a whole
        waiting.setdefault("method", False)
        waiting.setdefault("temperature_tracking", False)
    body = {"lastWriteClientUtc": now_utc_iso()}
    for key, name, kind in ACCOUNT_FIELDS:
        if key in waiting:
            value = db.meta.get(key, "")
            body[name] = (None if waiting[key] else is_yes(value) if kind is bool
                          else int(value) if kind is int else value)
    try:
        api.call("POST", "/account", body=body)
    except ApiError as err:
        if err.status not in (400, 403, 409):
            raise
        out("  account settings refused by the server: %s" % err.message)
        waiting = {}
    db.meta["account_pending"] = ""
    db.meta["account_etag"] = ""
    return len(waiting)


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


def merge_cycles(db, remote):
    """The server lists every cycle.  Changes made here and not sent yet stay; one made to a
    cycle the server changed or deleted is left for the user to choose."""
    server = collections.OrderedDict((c["id"], normalize_cycle(c)) for c in remote)
    kept, used = [], set()
    for local in db.cycles:
        if local["pending"] == "new":
            same = next((c for c in server.values() if c["startDate"] == local["startDate"]), None)
            if same is None:
                kept.append(local)
                continue
            used.add(same["id"])
            if local["comment"] and clean_text(local["comment"]) != clean_text(same["comment"]):
                db.cycle_conflicts[same["id"]] = same
                kept.append(dict(same, comment=local["comment"], pending="edit", changed=["comment"],
                                 lastWriteClientUtc=local["lastWriteClientUtc"]))
            else:
                kept.append(dict(same))
            continue
        found = server.get(local["id"])
        if found is None:
            if local["pending"] == "edit":          # deleted elsewhere, changed here
                db.cycle_conflicts[local["id"]] = None
                kept.append(local)
            continue
        used.add(local["id"])
        if not local["pending"]:
            kept.append(found)
            continue
        if local["pending"] == "edit":
            for field in CYCLE_CONTENT:             # what we did not touch follows the server
                if field not in local["changed"]:
                    local[field] = found[field]
            local["finished"] = found["finished"]
            if not cycle_differences(local, found):
                db.cycle_conflicts.pop(local["id"], None)
                kept.append(found)
                continue
        if local["id"] in db.cycle_conflicts:
            db.cycle_conflicts[local["id"]] = found
        kept.append(local)
    kept += [dict(c) for ident, c in server.items() if ident not in used]
    db.cycles = kept
    idents = set(c["id"] for c in kept)
    for ident in list(db.cycle_conflicts):
        if ident not in idents:
            del db.cycle_conflicts[ident]


class Sync(object):
    """One exchange with the server: your changes first, then what changed there."""

    def __init__(self, db, api, out):
        self.db, self.api, self.out = db, api, out
        self.report = collections.OrderedDict((key, 0) for key in (
            "settings sent", "labels sent", "cycles sent", "sent", "cleared", "received",
            "removed", "failed"))

    def refused(self, what, err):
        """The server did not take a change: say so, and read everything again."""
        self.report["failed"] += 1
        self.db.meta["full_pull"] = "yes"
        self.out("  %s: refused by the server: %s" % (what, err.message))

    # ---- labels -----------------------------------------------------------------
    def push_labels(self):
        for name, entry in list(self.db.labels.items()):
            if entry["pending"] not in ("new", "edit", "delete"):
                continue
            body = {"name": name, "lastWriteClientUtc": now_utc_iso()}
            if entry["type"] != "undefined":
                body["type"] = entry["type"]
            try:
                if entry["pending"] == "delete":
                    self.delete_label(name, entry)
                    continue
                if entry["id"] is None:
                    if "type" in body:
                        entry["id"] = self.api.call("POST", "/description", body=body)["id"]
                else:
                    self.api.call("POST", "/description/%d" % entry["id"], body=body)
                entry["pending"] = ""
                self.report["labels sent"] += 1
            except ApiError as err:
                if err.code == "duplicate_name" and entry["id"] is None:
                    entry["pending"] = ""          # it exists: the next pull brings its id
                elif err.status in (400, 404, 409):
                    self.refused("label %r" % name, err)
                    entry["pending"] = ""
                else:
                    raise
            self.db.save()

    def delete_label(self, name, entry):
        try:
            self.api.call("DELETE", "/description/%d" % entry["id"])
        except ApiError as err:
            if err.status != 404:
                raise
        del self.db.labels[name]
        self.report["labels sent"] += 1
        self.db.save()

    def drop_labels(self):
        """Labels merged or moved into comments: deleted once every day is through."""
        if self.db.pending_dates():
            return
        for name, entry in list(self.db.labels.items()):
            if entry["pending"] == "drop":
                self.delete_label(name, entry)
                self.db.meta["full_pull"] = "yes"

    # ---- cycles -----------------------------------------------------------------
    def replace_cycle(self, old, new):
        if old in self.db.cycles:
            self.db.cycles[self.db.cycles.index(old)] = new

    def reload_cycle(self, cycle):
        """Put the server's version back after a refused change."""
        try:
            self.replace_cycle(cycle, normalize_cycle(self.api.call("GET", "/cycle/%d" % cycle["id"])))
        except ApiError as err:
            if err.status != 404:
                raise
            self.db.cycles.remove(cycle)

    def push_cycles(self):
        order = {"delete": 0, "edit": 1, "new": 2}       # free a date before taking it
        waiting = sorted((c for c in self.db.cycles if c["pending"]),
                         key=lambda c: (order[c["pending"]], c["startDate"]))
        for cycle in waiting:
            if cycle["id"] in self.db.cycle_conflicts:
                continue
            try:
                if cycle["pending"] == "new":
                    self.create_cycle(cycle)
                else:
                    self.change_cycle(cycle)
            except ApiError as err:
                if err.code == "revision_mismatch":
                    self.cycle_mismatch(cycle, normalize_cycle(err.details["current"]))
                elif err.status == 404 and cycle["pending"] == "edit":
                    self.db.cycle_conflicts[cycle["id"]] = None
                elif err.status in (400, 409):
                    self.refused("cycle of %s" % cycle["startDate"], err)
                    if cycle["id"] is not None:
                        self.reload_cycle(cycle)
                else:
                    raise
            self.db.save()

    def create_cycle(self, cycle):
        body = {"startDate": cycle["startDate"], "lastWriteClientUtc": cycle["lastWriteClientUtc"] or now_utc_iso()}
        if clean_text(cycle["comment"]):
            body["comment"] = cycle["comment"]
        try:
            made = normalize_cycle(self.api.call("POST", "/cycle", body=body))
        except ApiError as err:
            if err.code != "cycle_exists":
                raise
            current = normalize_cycle(self.api.call("GET", "/cycle/%d" % err.details["id"]))
            if "comment" in body and clean_text(current["comment"]) != clean_text(body["comment"]):
                self.db.cycle_conflicts[current["id"]] = current
                self.replace_cycle(cycle, dict(current, comment=cycle["comment"], pending="edit",
                                               changed=["comment"]))
            else:
                self.replace_cycle(cycle, current)
            return
        wanted = {name: cycle[name] for name in ("method", "temperatureTracking")
                  if cycle[name] != made[name]}
        self.report["cycles sent"] += 1
        if wanted:                                  # a new cycle gets the account's type
            self.replace_cycle(cycle, dict(made, pending="edit", changed=list(wanted), **wanted))
            self.change_cycle(self.db.cycle_by_id(made["id"]), count=False)
        else:
            self.replace_cycle(cycle, made)

    def change_cycle(self, cycle, count=True):
        headers = {"If-Match": '"%d"' % cycle["revision"]} if cycle["revision"] else {}
        written = cycle["lastWriteClientUtc"] or now_utc_iso()
        path = "/cycle/%d" % cycle["id"]
        if cycle["pending"] == "delete":
            try:
                self.api.call("DELETE", path, query={"lastWriteClientUtc": written}, headers=headers)
            except ApiError as err:
                if err.status != 404:
                    raise
            self.db.cycles.remove(cycle)
        else:
            body = {name: cycle[name] for name in cycle["changed"]}
            if body:
                body["lastWriteClientUtc"] = written
                cycle_now = normalize_cycle(self.api.call("POST", path, body=body, headers=headers))
                self.replace_cycle(cycle, cycle_now)
            else:
                cycle["pending"] = ""
        if count:
            self.report["cycles sent"] += 1

    def cycle_mismatch(self, cycle, current):
        if cycle["pending"] != "delete" and not cycle_differences(cycle, current):
            self.replace_cycle(cycle, current)          # both say the same: nothing to choose
        else:
            self.db.cycle_conflicts[cycle["id"]] = current

    def held_dates(self):
        """Days that start a cycle whose change is not through: not written yet, because
        writing them would settle that cycle without asking."""
        held = set()
        for cycle in self.db.cycles:
            if cycle["pending"] or cycle["id"] in self.db.cycle_conflicts:
                held.add(cycle["startDate"])
                server = self.db.cycle_conflicts.get(cycle["id"])
                if server:
                    held.add(server["startDate"])
        return held

    # ---- days ---------------------------------------------------------------------
    def cycle_revisions(self):
        return {c["id"]: c["revision"] for c in self.api.call("GET", "/cycle")}

    def rebase(self, send):
        """Run `send` (changes of settings, labels and cycles, which move the revision of
        days and cycles) and keep our unsent changes based on the same versions as before."""
        days = self.db.days
        dates = [d for d in self.db.pending_dates()
                 if days[d]["revision"] is not None and d not in self.db.day_conflicts]
        cycles = [c for c in self.db.cycles
                  if c["pending"] in ("edit", "delete") and c["id"] not in self.db.cycle_conflicts]
        before = self.api.days(dates)
        current = [d for d in dates if int(before[d]["revision"]) == days[d]["revision"]]
        if cycles:
            revisions = self.cycle_revisions()
            cycles = [c for c in cycles if revisions.get(c["id"]) == c["revision"]]
        send()
        after = self.api.days(current)
        for iso in current:
            days[iso]["revision"] = int(after[iso]["revision"])
        if cycles:
            revisions = self.cycle_revisions()
            for cycle in cycles:
                cycle["revision"] = revisions.get(cycle["id"], cycle["revision"])
        self.db.save()

    def push_settings(self):
        def send():
            self.report["settings sent"] = push_account(self.db, self.api, self.out)

        if pending_settings(self.db):
            self.rebase(send)

    def push_days(self):
        held = self.held_dates()
        for iso in self.db.pending_dates():
            if iso in self.db.day_conflicts:
                continue
            if iso in held:
                self.out("  %s: waits until its cycle is sent (see `conflicts`)" % iso)
                continue
            day = self.db.days[iso]
            first = self.db.cycle_starting(iso) is not None
            headers = {} if day["revision"] is None else {"If-Match": '"%d"' % day["revision"]}
            try:
                if is_blank(day) and not first:
                    query = {"lastWriteClientUtc": day["lastWriteClientUtc"] or now_utc_iso()}
                    answered = self.api.request("DELETE", "/day/" + iso, query=query, headers=headers)[1]
                    etag = (answered.get("ETag") or "").strip('"')
                    del self.db.days[iso]
                    if etag.isdigit() and int(etag):
                        self.db.cleared[iso] = int(etag)
                    self.report["cleared"] += 1
                else:
                    stored = self.api.call("POST", "/day/" + iso, body=day_to_wire(day, first),
                                           headers=headers)
                    self.db.days[iso] = normalize_day(stored)
                    self.db.cleared.pop(iso, None)
                    self.report["sent"] += 1
            except ApiError as err:
                if err.code == "revision_mismatch":
                    self.day_mismatch(iso, err.details["current"], first)
                elif err.code == "stale_write":      # only without If-Match (old database)
                    self.day_mismatch(iso, self.api.call("GET", "/day/" + iso), first)
                elif err.status in (400, 404, 409):
                    self.report["failed"] += 1
                    self.out("  %s: refused by the server: %s" % (iso, err.message))
                else:
                    raise
            self.db.save()

    def day_mismatch(self, iso, raw, first):
        """The server's day is not the one our change was made on."""
        current = normalize_day(raw)
        mine = self.db.days[iso]
        if same_day(mine, current) and bool(raw.get("cycleFirstDay")) == first:
            self.keep_server_day(current)
        else:
            current["cycleFirstDay"] = bool(raw.get("cycleFirstDay"))
            self.db.day_conflicts[iso] = current

    def keep_server_day(self, current):
        iso = current["date"]
        current.pop("cycleFirstDay", None)
        self.db.day_conflicts.pop(iso, None)
        if is_blank(current):
            self.db.days.pop(iso, None)
            if current["revision"]:
                self.db.cleared[iso] = current["revision"]
        else:
            self.db.days[iso] = current
            self.db.cleared.pop(iso, None)

    # ---- pull ---------------------------------------------------------------------
    def pull(self, full):
        db = self.db
        full = full or is_yes(db.meta.get("full_pull"))
        since = None if full else (db.meta.get("last_sync") or None)
        status, _, data = self.api.request("GET", "/timeline_sync",
                                           query={"since": since} if since else None)
        if status == 304:
            return
        seen = set()
        for raw in data.get("days", []):
            iso = raw["date"]
            seen.add(iso)
            day = normalize_day(raw)
            local = db.days.get(iso)
            if local is not None and local["pending"]:
                if iso in db.day_conflicts:           # keep the choice up to date
                    day["cycleFirstDay"] = bool(raw.get("cycleFirstDay"))
                    db.day_conflicts[iso] = day
                continue                              # keep our unsent change
            if is_blank(day):
                if db.days.pop(iso, None) is not None:
                    self.report["removed"] += 1
                if day["revision"]:
                    db.cleared[iso] = day["revision"]
            else:
                if local is None or day_content(local) != day_content(day):
                    self.report["received"] += 1
                db.days[iso] = day
                db.cleared.pop(iso, None)
        if not since:                                 # everything was listed
            for iso in [d for d, day in db.days.items() if d not in seen and not day["pending"]]:
                del db.days[iso]
                self.report["removed"] += 1
            for iso in [d for d in db.cleared if d not in seen]:
                del db.cleared[iso]
        merge_labels(db, data.get("descriptions", []))
        merge_cycles(db, data.get("cycles", []))
        db.meta["last_sync"] = data["syncTimestamp"]
        db.meta["full_pull"] = "no"

    def run(self, push=True, pull=True, full=False):
        db, api = self.db, self.api
        api.check_server()
        db.meta["server"] = api.base
        fetch_account(db, api)                     # also checks whose database this is
        if push:
            self.push_settings()
            fetch_account(db, api)
        merge_cycles(db, api.call("GET", "/cycle"))
        if push:
            if any(e["pending"] in ("new", "edit", "delete") for e in db.labels.values()) \
                    or any(c["pending"] for c in db.cycles):
                self.rebase(lambda: (self.push_labels(), self.push_cycles()))
            self.push_days()
            self.drop_labels()
        if pull:
            self.pull(full)
        db.save()
        return self.report


def sync_database(db, api, push=True, pull=True, full=False, out=print):
    return Sync(db, api, out).run(push, pull, full)


def conflict_count(db):
    return len(db.day_conflicts) + len(db.cycle_conflicts)


def describe_report(db, report):
    parts = ["%d %s" % (n, name.replace("s sent", " sent") if n == 1 else name)
             for name, n in report.items() if n]
    text = ", ".join(parts) if parts else (
        "nothing sent or received" if conflict_count(db) else "already up to date")
    if conflict_count(db):
        text += "; %d to choose between (run `moncycle_app.py conflicts`)" % conflict_count(db)
    return text


def choose_day(db, iso, mine):
    """Settle a day changed both here and on the server."""
    server = db.day_conflicts.pop(iso)
    day = db.days.get(iso)
    if mine and day is not None:
        day.update(revision=server["revision"], pending=True, lastWriteClientUtc=now_utc_iso())
    else:
        Sync(db, None, None).keep_server_day(server)
        db.meta["full_pull"] = "yes"


def choose_cycle(db, ident, mine):
    """Settle a cycle changed both here and on the server."""
    server = db.cycle_conflicts.pop(ident)
    local = db.cycle_by_id(ident)
    if local is None:
        return
    if server is None:                              # deleted on the server
        if mine:
            local.update(id=None, revision=0, pending="new", changed=[])
        else:
            db.cycles.remove(local)
    elif mine:
        local["revision"] = server["revision"]
        if local["pending"] == "edit":
            local["changed"] = cycle_differences(local, server)
            if not local["changed"]:
                db.cycles[db.cycles.index(local)] = dict(server)
    else:
        db.cycles[db.cycles.index(local)] = dict(server)
    db.meta["full_pull"] = "yes"


def make_api(settings, need_token=True):
    """An API client, after checking the server is one this program knows."""
    token = settings.get("token")
    if need_token and not token:
        raise CliError("Not logged in. Run `moncycle_app.py login` first (or pass --token).")
    api = Api(settings.get("server"), token if need_token else None, settings.timeout)
    api.check_server()
    return api


# =============================================================================
# 8. Terminal: colours, symbols, words, keys
# =============================================================================

ANSI = {"bold": "1", "dim": "2", "italic": "3", "underline": "4", "reverse": "7", "red": "31",
        "green": "32", "yellow": "33", "purple": "35", "cyan": "36", "gray": "90", "bg_red": "41",
        "bg_green": "42", "bg_yellow": "43", "bg_white": "47", "first": "97;40", "cursor": "30;46",
        "black": "30"}
STAMP_BACKGROUND = {"Red": "bg_red", "Green": "bg_green", "Yellow": "bg_yellow", "White": "bg_white"}

SYMBOLS = {
    True: {"heart": "❤", "peak": "▲", "baby": "☺", "point": "■", "ellipsis": "…", "cursor": "▶",
           "rule": "─", "deg": "°", "arrows": {"Up": "↑", "Down": "↓", "Right": "→"},
           "arrow_to": "→", "paused": "‖", "not_observed": "✕", "thermal": "┆", "dot": "·",
           "unsent": "•", "note": "✎", "full": "█", "empty": "░"},
    False: {"heart": "U", "peak": "^", "baby": "b", "point": "*", "ellipsis": "~", "cursor": ">",
            "rule": "-", "deg": "", "arrows": {"Up": "up", "Down": "down", "Right": "right"},
            "arrow_to": "->", "paused": "=", "not_observed": "x", "thermal": ":", "dot": "-",
            "unsent": "+", "note": "note:", "full": "#", "empty": "."},
}

TEXT = {
    "en": {"date": "DATE", "day": "DAY", "stamp": "STAMP", "peak": "PEAK", "count": "COUNT",
           "union": "UNION", "sens": "SENSATIONS", "obs": "OBSERVATIONS", "other": "OTHER",
           "comment": "COMMENT", "temp": "TEMP.", "codes": "CODES", "cycle": "Cycle",
           "before": "Days before the first cycle", "paused": "Observation paused",
           "range": "Custom range", "from": "from", "to": "to", "today": "today", "d": "d",
           "to_fill_in": "to fill in", "thermal": "thermal average", "fc_peak": "PEAK",
           "legend": "? to fill in   %(x)s not observed   %(p)s charting paused   %(b)s baby",
           "weekdays": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
           "months": ["January", "February", "March", "April", "May", "June", "July", "August",
                      "September", "October", "November", "December"],
           "short_months": ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT",
                            "NOV", "DEC"]},
    "fr": {"date": "DATE", "day": "JOUR", "stamp": "TAMPON", "peak": "PIC", "count": "COMPTEUR",
           "union": "UNION", "sens": "SENSATIONS", "obs": "OBSERVATIONS", "other": "AUTRE",
           "comment": "COMMENTAIRE", "temp": "TEMP.", "codes": "CODES", "cycle": "Cycle",
           "before": "Jours avant le premier cycle", "paused": "Observations en pause",
           "range": "Période choisie", "from": "du", "to": "au", "today": "aujourd'hui", "d": "j",
           "to_fill_in": "à remplir", "thermal": "moyenne thermique", "fc_peak": "PIC",
           "legend": "? à remplir   %(x)s non observé   %(p)s observations en pause   %(b)s bébé",
           "weekdays": ["Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi", "Samedi", "Dimanche"],
           "months": ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
                      "septembre", "octobre", "novembre", "décembre"],
           "short_months": ["JANV", "FÉVR", "MARS", "AVR", "MAI", "JUIN", "JUIL", "AOÛT", "SEPT",
                            "OCT", "NOV", "DÉC"]},
}

TYPE_NAMES = {(False, False): "cervical mucus", (False, True): "cervical mucus + temperature",
              (True, False): "FertilityCare", (True, True): "FertilityCare + temperature"}


class Style(object):
    def __init__(self, enabled):
        self.enabled = enabled

    def __call__(self, text, *names):
        if not self.enabled or not names:
            return text
        return "\x1b[%sm%s\x1b[0m" % (";".join(ANSI[n] for n in names), text)


class Screen(object):
    """Everything display related, from the settings of this computer and of the account."""

    def __init__(self, settings, db):
        self.settings, self.db = settings, db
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
    def newest_first(self):
        order = self.settings.get("order")
        if order in ("newest", "oldest"):
            return order == "newest"
        return self.db.flag("timeline_ascending")     # the web app's "Newest dates first"

    @property
    def width(self):
        return shutil.get_terminal_size((100, 30)).columns

    @property
    def height(self):
        return shutil.get_terminal_size((100, 30)).lines

    def clear(self):
        sys.stdout.write("\x1b[2J\x1b[H")

    # ---- dates and temperatures in the account's formats ----------------------
    def short_date(self, date):
        """3 NOV (NOV 3 with the month first), with the year when it is not this one."""
        month = self.text["short_months"][date.month - 1]
        parts = (month, str(date.day)) if self.db.month_first else (str(date.day), month)
        year = "" if date.year == datetime.date.today().year else " %02d" % (date.year % 100)
        return " ".join(parts) + year

    def compact_date(self, date):
        return "%s %s" % (self.text["weekdays"][date.weekday()][0], self.short_date(date))

    def long_date(self, date):
        weekday = self.text["weekdays"][date.weekday()]
        month = self.text["months"][date.month - 1]
        if self.db.month_first:
            return "%s, %s %d, %d" % (weekday, month, date.day, date.year)
        return "%s %d %s %d" % (weekday, date.day, month, date.year)

    def temperature(self, celsius, unit_letter=False):
        unit = self.db.unit
        text = format_temperature(celsius, unit)
        return text + self.sym["deg"] + (unit if unit_letter else "")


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


def ask_yes(question):
    """A yes/no question; anything but yes (or no terminal) is no."""
    if not sys.stdin.isatty():
        return False
    return input(question + " [y/N] ").strip().lower() in ("y", "yes", "o", "oui")


# =============================================================================
# 9. Chart, recap and statistics
# =============================================================================

def fit(text, width, align, ell):
    if len(text) > width:
        text = text[:max(width - 1, 0)] + ell if width > 1 else text[:width]
    if align == "r":
        return text.rjust(width)
    if align == "c":
        return text.center(width)
    return text.ljust(width)


def segment_dates(seg):
    return [seg["start"] + datetime.timedelta(days=i)
            for i in range((seg["end"] - seg["start"]).days + 1)]


def day_marks(db, today):
    """{iso: {"peak": n, "counter": n}}: +1 +2 +3 and the last day of the cycle after a
    peak day; +1..+N from a day that starts a counter (cervical mucus)."""
    marks = collections.defaultdict(dict)
    for seg in db.segments(today):
        end = min(seg["end"], max(today, seg["start"]))
        for date in segment_dates(seg):
            day = db.days.get(date.isoformat())
            if day is None or not day["isPeak"]:
                continue
            last = (end - date).days
            for n in (1, 2, 3, last):
                if 1 <= n <= last:
                    marks[(date + datetime.timedelta(days=n)).isoformat()]["peak"] = n
    for iso in db.content_dates():
        count = db.days[iso]["counterStart"]
        if count:
            for k in range(count):
                marks[add_days(iso, k)]["counter"] = k + 1
    return marks


def usual_minutes(db, today):
    """The mean time of day of the temperatures of the last 30 days, or None."""
    times = []
    for back in range(30):
        day = db.days.get((today - datetime.timedelta(days=back)).isoformat())
        if day and day["temperatureTime"]:
            times.append(minutes_of(day["temperatureTime"]))
    return sum(times) / float(len(times)) if times else None


def segment_temperatures(db, seg):
    out = {}
    for date in segment_dates(seg):
        day = db.days.get(date.isoformat())
        if day and day["temperature"]:
            out[day["date"]] = day["temperature"]
    return out


def segment_kinds(db, seg, today):
    """day_kind of each day of a cycle up to today."""
    kinds = []
    for date in segment_dates(seg):
        if date > today:
            break
        iso = date.isoformat()
        fc, temperature = db.type_at(iso)
        kinds.append(day_kind(db.days.get(iso), fc, temperature))
    return kinds


def segment_heading(db, screen, seg, today, title=None):
    tx, sym = screen.text, screen.sym
    if title is None:
        title = ("%s %d" % (tx["cycle"], seg["number"]) if seg["kind"] == "cycle"
                 else tx[seg["kind"]])
    count = (seg["end"] - seg["start"]).days + 1
    end = tx["today"] if seg["end"] == today else screen.short_date(seg["end"])
    heading = "%s %s %s %s %s %s %s %d%s" % (
        title, sym["dot"], tx["from"], screen.short_date(seg["start"]), tx["to"], end,
        sym["dot"], count, tx["d"])
    if seg["kind"] == "cycle":
        todo = len(cycle_stats(segment_kinds(db, seg, today))["to_fill"])
        if todo:
            heading += " %s %d%s %s" % (sym["dot"], todo, tx["d"], tx["to_fill_in"])
    return heading


def note_lines(screen, note, limit=3):
    width = max(screen.width - 6, 20)
    lines = []
    for paragraph in note.split("\n"):
        lines += textwrap.wrap(paragraph, width) or [""]
    if len(lines) > limit:
        lines = lines[:limit - 1] + [lines[limit - 1][:width - 1] + screen.sym["ellipsis"]]
    return lines


def render_segment(db, screen, seg, cursor=None, title=None):
    """Return (header_lines, [(date, line)...], footer_lines) for one part of the timeline."""
    st, sym, tx = screen.style, screen.sym, screen.text
    today = datetime.date.today()
    dates = segment_dates(seg)
    if screen.newest_first:
        dates.reverse()
    isos = [x.isoformat() for x in dates]
    days = [db.get(i) for i in isos]
    types = [db.type_at(i) for i in isos]
    marks = day_marks(db, today)
    cycle = seg.get("cycle")
    firsts = set(c["startDate"] for c in db.live_cycles())
    fc_columns = any(fc for fc, _ in types) or any(fc_from_fields(d) for d in days)
    mucus_columns = any(not fc for fc, _ in types) or any(
        d["freeMucusSensation"] or d["freeMucusObservation"] for d in days)
    temps = segment_temperatures(db, seg)
    show_temp = any(t for _, t in types) or bool(temps)
    usual = usual_minutes(db, today)
    unit = db.unit

    def codes_text(day):
        parts = [fc_from_fields(day).strip()]
        if day["codifiedArrow"]:
            parts.append(sym["arrows"].get(day["codifiedArrow"], ""))
        return " ".join(p for p in parts if p)

    def count_text(iso, fc):
        mark = marks.get(iso, {})
        parts = ["+%d" % mark["peak"]] if "peak" in mark else []
        if "counter" in mark and not fc:
            parts.append("+%d" % mark["counter"])
        return "/".join(parts)

    def temp_text(day):
        if not day["temperature"]:
            return ""
        text = screen.temperature(day["temperature"])
        taken = day["temperatureTime"]
        if taken and usual is not None and abs(minutes_of(taken) - usual) >= 30:
            text += " " + taken[:5]
        return text

    # Columns: key, header, align, flexible, plain texts.
    cols = [("date", tx["date"], "l", False, [screen.compact_date(x) for x in dates]),
            ("day", tx["day"], "r", False, [str(db.day_number(i) or "") for i in isos]),
            ("stamp", tx["stamp"], "c", False, ["   "] * len(dates)),
            ("peak", tx["peak"], "c", False,
             [(tx["fc_peak"] if fc else sym["peak"]) if d["isPeak"] else "" for d, (fc, _) in zip(days, types)]),
            ("count", tx["count"], "c", False, [count_text(i, fc) for i, (fc, _) in zip(isos, types)]),
            ("union", tx["union"], "c", False, [sym["heart"] if x["sexUnion"] else "" for x in days])]
    if fc_columns:
        cols.append(("codes", tx["codes"], "l", True, [codes_text(x) for x in days]))
    if mucus_columns:
        cols.append(("sens", tx["sens"], "l", True, [", ".join(x["freeMucusSensation"]) for x in days]))
        cols.append(("obs", tx["obs"], "l", True, [", ".join(x["freeMucusObservation"]) for x in days]))
    if any(x["freeOther"] for x in days):
        cols.append(("other", tx["other"], "l", True, [", ".join(x["freeOther"]) for x in days]))
    cols.append(("comment", tx["comment"], "l", True, [x["comment"].replace("\n", " ") for x in days]))
    if show_temp:
        cols.append(("temp", tx["temp"], "r", False, [temp_text(x) for x in days]))

    # Temperature curve: a small column where each point sits between min and max,
    # with the thermal average line when the account asks for it.
    lo = hi = line = None
    curve_w = 0
    if show_temp and db.flag("thermal_average") and seg["kind"] == "cycle" and temps:
        peak = next((d for d in sorted(isos) if db.get(d)["isPeak"]), None)
        average = thermal_average(temps, peak)
        if average is not None:
            line = average + 0.3
            line_text = "%s%s%s (+%s%s%s)" % (
                ("%.1f" if unit == "F" else "%.2f") % thermal_line(average, unit), sym["deg"], unit,
                "0.54" if unit == "F" else "0.30", sym["deg"], unit)
    if show_temp and screen.curve and temps:
        points = list(temps.values()) + ([line] if line else [])
        lo, hi = min(points), max(points)
        if hi - lo < 0.1:
            lo, hi = lo - 0.05, hi + 0.05
        curve_w = 16
        cols.append(("curve", screen.temperature(lo), "l", False, [" " * curve_w] * len(days)))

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
        tint = db.flag("day_background_color") and STAMP_BACKGROUND.get(day["stampColor"])
        if key in ("date", "day"):
            if key == "date" and cursor is not None and dates[i] == cursor:
                return st(text, "cursor")
            extra = ["underline"] if dates[i] == today and key == "date" else []
            if iso in firsts:
                return st(text, "first", *extra)
            if tint:
                return st(text, tint, "black", *extra)
            if key == "day":
                return st(text, *extra)
            return st(text, "bold" if dates[i].weekday() == 6 else "gray", *extra)
        color = {"peak": "yellow", "union": "red", "temp": "purple", "comment": "italic"}.get(key)
        if key == "count":
            return st(text, "yellow" if "peak" in marks.get(iso, {}) else "green", "bold")
        return st(text, color) if color else text

    def stamp_cell(i):
        width, day, iso = widths["stamp"], days[i], isos[i]
        fc, temperature = types[i]
        kind = day_kind(db.days.get(iso), fc, temperature)
        baby = sym["baby"] if day["stampBaby"] else " "
        if kind == "paused":
            inner = st(" %s " % sym["paused"], "cyan")
        elif kind == "not_observed":
            inner = st(" %s " % sym["not_observed"], "gray")
        elif day["stampColor"] and st.enabled:
            inner = st("  ", STAMP_BACKGROUND[day["stampColor"]]) + baby
        elif day["stampColor"]:
            inner = day["stampColor"][0] + baby + " "
        elif kind == "to_fill" and seg["kind"] == "cycle" and dates[i] <= today:
            inner = st(" ? ", "yellow")
        else:
            inner = " " + baby + " "
        left = (width - 3) // 2
        return " " * left + inner + " " * (width - 3 - left)

    def curve_cell(i):
        temp = days[i]["temperature"]
        cells = [" "] * curve_w

        def column(value):
            return int(round((value - lo) / (hi - lo) * (curve_w - 1)))

        if line:
            cells[column(line)] = sym["thermal"]
        if temp:
            cells[column(temp)] = sym["point"]
        return st("".join(cells), "purple")

    header_cells = []
    for key, header, align, flexible, texts in cols:
        if key == "curve":
            hi_text = screen.temperature(hi)
            gap = max(1, widths[key] - len(header) - len(hi_text))
            header_cells.append(st(header + " " * gap + hi_text, "bold"))
        else:
            header_cells.append(st(fit(header, widths[key], align, sym["ellipsis"]), "bold"))

    rows = []
    for i, d in enumerate(dates):
        pieces = []
        for key, header, align, flexible, texts in cols:
            if key == "stamp":
                pieces.append(stamp_cell(i))
            elif key == "curve":
                pieces.append(curve_cell(i))
            else:
                pieces.append(paint(key, i, fit(texts[i], widths[key], align, sym["ellipsis"])))
        marker = st(sym["cursor"], "bold") if cursor is not None and d == cursor else " "
        flag = (st("!", "red", "bold") if isos[i] in db.day_conflicts
                else st(sym["unsent"], "gray") if days[i]["pending"] else " ")
        rows.append((d, marker + flag + "  ".join(pieces)))

    heading = segment_heading(db, screen, seg, today, title)
    if cycle:
        kind = (cycle["method"] == "fertilityCare", cycle["temperatureTracking"])
        if kind != (db.method == "fertilityCare", db.temperature_tracking):
            heading += "  (%s)" % TYPE_NAMES[kind]
    header = ["  " + st(heading, "bold")]
    if cycle:
        if cycle["id"] in db.cycle_conflicts:
            header.append("  " + st("! this cycle was changed elsewhere: see `conflicts`", "red"))
        if cycle["comment"]:
            header += ["  " + st(("%s " % sym["note"] if n == 0 else "  ") + text, "cyan")
                       for n, text in enumerate(note_lines(screen, cycle["comment"]))]
    if seg["kind"] == "paused" and seg["end"] >= today:
        header.append("  " + st("Start a new cycle when you resume (`cycle new DATE`, or f in `ui`).", "cyan"))
    rule = st(sym["rule"] * min(total(), screen.width), "gray")
    header += ["", "  " + "  ".join(header_cells), rule]
    footer = [rule]
    if line:
        footer.append("  " + st("%s %s: %s" % (sym["thermal"], tx["thermal"], line_text), "purple"))
    legend = tx["legend"] % {"x": sym["not_observed"], "p": sym["paused"], "b": sym["baby"]}
    footer.append("  " + st(legend, "gray"))
    return header, rows, footer


def print_segment(db, screen, seg, title=None):
    header, rows, footer = render_segment(db, screen, seg, None, title)
    print("\n".join(header + [line for _, line in rows] + footer))


def recap_lines(db, screen, segs):
    """The compact view: one line per cycle, one small cell per day."""
    st, sym = screen.style, screen.sym
    today = datetime.date.today()
    marks = day_marks(db, today)
    segs = [s for s in segs if s["kind"] == "cycle"]
    if screen.newest_first:
        segs = segs[::-1]
    labels = ["%s %d %s %d%s" % (screen.text["cycle"], s["number"], screen.short_date(s["start"]),
                                 (s["end"] - s["start"]).days + 1, screen.text["d"]) for s in segs]
    label_w = max([len(x) for x in labels] or [0]) + 2
    per_line = cycle_line_length(db.complete_lengths())
    cell_w = 3 if label_w + per_line * 3 <= screen.width else 2
    per_line = max(7, min(per_line, (screen.width - label_w) // cell_w))

    def cell(date):
        iso = date.isoformat()
        fc, temperature = db.type_at(iso)
        day = db.get(iso)
        kind = day_kind(db.days.get(iso), fc, temperature)
        mark = marks.get(iso, {})
        if kind == "paused":
            text = sym["paused"]
        elif day["isPeak"]:
            text = sym["peak"]
        elif "peak" in mark:
            text = str(mark["peak"])
        elif "counter" in mark and not fc:
            text = str(mark["counter"])
        elif kind == "not_observed":
            text = sym["not_observed"]
        elif day["stampBaby"]:
            text = sym["baby"]
        elif kind == "to_fill":
            text = "?" if date <= today else " "
        elif kind == "none":
            text = sym["dot"]
        else:
            text = " "
        stamp = day["stampColor"] if kind not in ("paused", "not_observed") else None
        if stamp and st.enabled:
            return st(text[:cell_w - 1].center(cell_w - 1), STAMP_BACKGROUND[stamp], "black") + " "
        if stamp:
            text = stamp[0] + text.strip()
        return text[:cell_w].ljust(cell_w)

    lines = []
    for label, seg in zip(labels, segs):
        dates = segment_dates(seg)
        for n in range(0, len(dates), per_line):
            prefix = (label if n == 0 else "").ljust(label_w)
            lines.append(st(prefix, "bold") + "".join(cell(d) for d in dates[n:n + per_line]).rstrip())
    return lines or ["No cycle yet: start one with `moncycle_app.py cycle new DATE`."]


def cycle_table(db, screen, today):
    """Text lines summarising every cycle."""
    rows = [["#", "START", "END", "DAYS", "FILLED", "PEAK DAY", "AFTER PEAK", "NOTES"]]
    segs = [s for s in db.segments(today) if s["kind"] == "cycle"]
    for seg in segs:
        cycle = seg["cycle"]
        dates = segment_dates(seg)
        days = [db.get(d.isoformat()) for d in dates]
        peaks = [i for i, x in enumerate(days) if x["isPeak"]]
        stats = cycle_stats(segment_kinds(db, seg, today))
        notes = []
        if seg is segs[-1]:
            notes.append("current")
        if any(x["observationPaused"] for x in days):
            notes.append("paused")
        if cycle["id"] in db.cycle_conflicts:
            notes.append("to choose")
        elif cycle["pending"]:
            notes.append("not sent")
        if (cycle["method"], cycle["temperatureTracking"]) != (db.method, db.temperature_tracking):
            notes.append(TYPE_NAMES[(cycle["method"] == "fertilityCare", cycle["temperatureTracking"])])
        if cycle["comment"]:
            notes.append('"%s"' % fit(cycle["comment"].replace("\n", " "), 30, "l", screen.sym["ellipsis"]).rstrip())
        rows.append([str(seg["number"]), screen.short_date(seg["start"]),
                     screen.short_date(seg["end"]), str(len(dates)), "%d%%" % stats["filled"],
                     str(peaks[-1] + 1) if peaks else "-",
                     str(len(dates) - 1 - peaks[-1]) if peaks else "-", ", ".join(notes)])
    if screen.newest_first:
        rows = rows[:1] + rows[:0:-1]
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return ["  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in rows]


def fill_message(stats, todo_is_today, finished):
    """The word of encouragement for how much of a cycle is filled in."""
    left = len(stats["to_fill"])
    days = plural(left, "more day")
    if not left:
        return ("Well done, every day of this cycle is charted!" if finished
                else "Well done, your chart is up to date!")
    if todo_is_today and not finished:
        return "All caught up: only today is left to fill in."
    if stats["filled"] >= 95:
        return "Almost complete: %s to fill in." % days
    if stats["filled"] >= 90:
        return "Very well charted: %s to fill in." % days
    if stats["filled"] >= 80:
        return "Good charting! Fill in the remaining %s to complete the cycle." % plural(left, "day")
    if stats["filled"] >= 60:
        return "You're on your way: %s to fill in." % days
    return ("Every charted day counts: %s to fill in. A day without an observation can be "
            "marked \"day not observed\"." % days)


def run_text(seg, screen, first, last):
    """D2 (3 MAR) or D5-D7 (6 MAR to 8 MAR)."""
    start = seg["start"] + datetime.timedelta(days=first - 1)
    if first == last:
        return "D%d (%s)" % (first, screen.short_date(start))
    end = seg["start"] + datetime.timedelta(days=last - 1)
    return "D%d-D%d (%s %s %s)" % (first, last, screen.short_date(start), screen.text["to"],
                                   screen.short_date(end))


def cycle_report(db, screen, seg, today):
    """The statistics of one cycle, as lines."""
    st, sym = screen.style, screen.sym
    cycle = seg["cycle"]
    stats = cycle_stats(segment_kinds(db, seg, today))
    finished = db.is_finished(cycle)
    kind = (cycle["method"] == "fertilityCare", cycle["temperatureTracking"])
    lines = [st(segment_heading(db, screen, seg, today), "bold"),
             "  type     : %s%s" % (TYPE_NAMES[kind], " (finished)" if finished else " (current)")]
    if cycle["comment"]:
        lines.append("  note     : " + "\n             ".join(note_lines(screen, cycle["comment"], 20)))
    charted = stats["total"] - len(stats["to_fill"])
    filled = int(round(stats["filled"] * 30 / 100.0))
    lines.append("")
    lines.append("  %s charted out of %d (%d%%)" % (plural(charted, "day"), stats["total"], stats["filled"]))
    lines.append("  " + st(sym["full"] * filled, "green") + st(sym["empty"] * (30 - filled), "gray"))
    if not finished:
        lines.append("  current streak     : %s" % plural(stats["streak"], "day"))
    lines.append("  longest run charted: %s" % plural(stats["longest"], "day"))
    only_today = stats["to_fill"] == [(today - seg["start"]).days + 1]
    lines.append("")
    lines += textwrap.wrap(fill_message(stats, only_today, finished), max(screen.width - 4, 30),
                           initial_indent="  ", subsequent_indent="  ")
    if stats["to_fill"]:
        runs = [run_text(seg, screen, a, b) for a, b in day_runs(stats["to_fill"])]
        lines += textwrap.wrap("days to fill in: " + ", ".join(runs), max(screen.width - 4, 30),
                               initial_indent="  ", subsequent_indent="    ")
    peaks = [i for i, d in enumerate(segment_dates(seg)) if db.get(d.isoformat())["isPeak"]]
    if peaks:
        lines.append("  peak day: D%d, %s after it" % (
            peaks[-1] + 1, plural((seg["end"] - seg["start"]).days - peaks[-1], "day")))
    return lines


# =============================================================================
# 10. Editing a day: validation, changes, interactive form, summaries
# =============================================================================

def parse_stamp(text):
    t = text.strip().lower()
    for name in STAMP_COLORS:
        if t and name.lower().startswith(t):
            return name
    raise ValueError("choose Red, Green, Yellow, White or none")


def parse_bool(text):
    t = text.strip().lower()
    if t in ("y", "yes", "oui", "o", "true", "1", "on"):
        return True
    if t in ("n", "no", "non", "false", "0", "off"):
        return False
    raise ValueError("answer yes or no")


def parse_labels(text):
    items = [clean_label(x) for x in text.split(",") if x.strip()]
    if any(len(x) > LABEL_MAX for x in items):
        raise ValueError("a label is limited to %d characters" % LABEL_MAX)
    return list(collections.OrderedDict.fromkeys(x for x in items if x))


def parse_label_type(text):
    """sensation / observation / unclassified, or just s / o / u."""
    word = text.strip().lower()
    for kind in LABEL_TYPES:
        if word and (kind.startswith(word) or (kind == "undefined" and "unclassified".startswith(word))):
            return kind
    raise ValueError("type must be sensation, observation or unclassified")


def label_type_name(kind):
    return "unclassified" if kind == "undefined" else kind


def parse_temperature(text, unit="C"):
    """A temperature typed in the account's unit (or with C / F), as Celsius."""
    t = text.strip().replace(",", ".").replace("°", "").strip()
    if t[-1:].upper() in ("C", "F"):
        unit, t = t[-1].upper(), t[:-1].strip()
    try:
        value = float(t)
    except ValueError:
        raise ValueError("a number like %s" % ("97.7" if unit == "F" else "36.55"))
    celsius = to_celsius(value, unit) if value > 0 else 0
    if not 0 < celsius <= 99.99:
        raise ValueError("out of range for degrees %s" % unit)
    return celsius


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
    text = clean_text(text)
    if len(text) > COMMENT_MAX:
        raise ValueError("a comment is limited to %d characters" % COMMENT_MAX)
    return text


def parse_note(text):
    text = clean_text(text)
    if len(text) > CYCLE_NOTE_MAX:
        raise ValueError("a cycle note is limited to %d characters" % CYCLE_NOTE_MAX)
    return text


def parse_arrow(text):
    words = {"up": "Up", "u": "Up", "↑": "Up", "down": "Down", "d": "Down", "↓": "Down",
             "right": "Right", "r": "Right", "→": "Right"}
    if text.strip().lower() in words:
        return words[text.strip().lower()]
    raise ValueError("up, down or right")


def parse_codes(field):
    """A parser of one FertilityCare field: codes separated by spaces or commas."""
    def parse(text):
        codes = [c for c in re.split(r"[\s,+]+", text.strip().upper()) if c]
        unknown = [c for c in codes if c not in FC_ORDER[field]]
        if unknown:
            raise ValueError("%s: not one of %s" % (" ".join(unknown), " ".join(FC_ORDER[field])))
        return fc_in_order(field, codes)
    return parse


def parse_fc_note(text):
    """A whole FertilityCare note as the six fields; refuses what is no code."""
    errors = [message for level, message in fc_problems(text) if level == "error"]
    if errors:
        raise ValueError("; ".join(errors))
    return fc_to_fields(text)


def fc_feedback(note):
    problems = fc_problems(note)
    if not problems:
        return "valid syntax"
    return "saved, to review: " + "; ".join(message for _, message in problems)


def day_summary(day, db, first=False):
    """A one-line description of a day (used in messages)."""
    parts = []
    if first:
        parts.append("day 1")
    if day["stampColor"]:
        parts.append(day["stampColor"].lower() + (" baby" if day["stampBaby"] else ""))
    elif day["stampBaby"]:
        parts.append("baby")
    for field, word in (("dayNotObserved", "not observed"), ("isPeak", "peak"), ("sexUnion", "union"),
                        ("observationPaused", "charting paused")):
        if day[field]:
            parts.append(word)
    if day["temperature"]:
        parts.append(format_temperature(day["temperature"], db.unit) + db.unit)
    parts += day["freeMucusSensation"] + day["freeMucusObservation"] + day["freeOther"]
    note = fc_from_fields(day).strip()
    if note:
        parts.append(note)
    if day["codifiedArrow"]:
        parts.append("arrow " + day["codifiedArrow"].lower())
    if day["counterStart"]:
        parts.append("counter %d" % day["counterStart"])
    if day["comment"]:
        parts.append('"%s"' % day["comment"].replace("\n", " "))
    return ", ".join(parts) if parts else "(empty)"


def show_day(db, screen, iso):
    day = db.get(iso)
    st = screen.style
    cycle = db.cycle_at(iso)
    lines = [st("%s  (%s)" % (screen.long_date(to_date(iso)), iso), "bold")]
    lines.append("  cycle       : " + ("day %d of cycle %d, started %s" % (
        db.day_number(iso), db.cycle_number(cycle), screen.short_date(to_date(cycle["startDate"])))
        if cycle else "no cycle started yet"))
    if cycle and cycle["startDate"] == iso:
        lines.append("  first day   : yes" + (" (the cycle has a note)" if cycle["comment"] else ""))
    if is_blank(day):
        lines.append("  (nothing recorded)")
    else:
        if day["stampColor"] or day["stampBaby"]:
            lines.append("  stamp       : %s%s" % (day["stampColor"] or "-",
                                                   " + baby" if day["stampBaby"] else ""))
        for label, field in (("not observed", "dayNotObserved"), ("peak day", "isPeak"),
                             ("union", "sexUnion"), ("paused", "observationPaused")):
            if day[field]:
                lines.append("  %-12s: yes" % label)
        note = fc_from_fields(day).strip()
        if note:
            lines.append("  FC note     : %s" % note)
        if day["codifiedArrow"]:
            lines.append("  arrow       : %s" % day["codifiedArrow"])
        for label, key in (("sensations", "freeMucusSensation"),
                           ("observations", "freeMucusObservation"), ("other labels", "freeOther")):
            if day[key]:
                lines.append("  %-12s: %s" % (label, ", ".join(day[key])))
        if day["temperature"]:
            lines.append("  temperature : %s%s" % (
                screen.temperature(day["temperature"], True),
                " at " + day["temperatureTime"][:5] if day["temperatureTime"] else ""))
        if day["counterStart"]:
            lines.append("  counter     : starts, shown for %d days" % day["counterStart"])
        if day["comment"]:
            lines.append("  comment     : " + day["comment"].replace("\n", "\n                "))
    if day["lastWriteClientUtc"]:
        lines.append(st("  modified    : %s UTC" % day["lastWriteClientUtc"].replace("T", " ").rstrip("Z"), "gray"))
    if iso in db.day_conflicts:
        lines.append(st("  ! changed elsewhere too: run `conflicts` to choose", "red"))
    elif day["pending"]:
        lines.append(st("  not sent to the server yet", "yellow"))
    return "\n".join(lines)


def save_day(db, iso, new, first, confirm=None):
    """Apply an edit of a day, including starting or removing a cycle on it.
    `confirm(question)` is asked before a cycle note is lost.  True if something changed."""
    cycle = db.cycle_starting(iso)
    changed = False
    if first is not None and bool(first) != bool(cycle):
        if first:
            db.start_cycle(iso)
            changed = True
        elif not cycle["comment"] or (confirm and confirm(
                "This day starts a cycle that has a note. Delete the cycle and its note?")):
            db.delete_cycle(cycle)
            changed = True
        else:
            print("The cycle was kept (it has a note: `cycle delete` or `cycle note %s \"\"`)." % iso)
    changed = db.commit_day(iso, new) or changed
    if changed:
        db.save()
    return changed


def delete_day(db, iso):
    """Clear a day; a day that starts a cycle deletes the cycle with it."""
    cycle = db.cycle_starting(iso)
    if cycle:
        db.delete_cycle(cycle)
    db.commit_day(iso, new_day(iso))
    db.save()


def delete_day_question(db, screen, iso):
    date = screen.long_date(to_date(iso))
    cycle = db.cycle_starting(iso)
    if not cycle:
        return "Delete everything recorded on %s?" % date
    after = "join the previous cycle" if db.live_cycles()[0] is not cycle else "no longer be part of any cycle"
    return ("Delete %s? It starts a cycle: the cycle (and its note) will be deleted and the days "
            "after it will %s." % (date, after))


def repeat_dates(db, iso, count):
    """The `count` days before `iso` in the same cycle."""
    if not 1 <= count <= BULK_MAX:
        raise CliError("The number of days must be between 1 and %d." % BULK_MAX)
    cycle = db.cycle_at(iso)
    if not cycle:
        raise CliError("%s is not part of a cycle." % iso)
    count = min(count, days_between(cycle["startDate"], iso))
    return [add_days(iso, -n) for n in range(1, count + 1)]


def repeat_day(db, iso, count):
    """Give the previous days of the same cycle the content of `iso`.  Returns their dates."""
    source = db.get(iso)
    changed = []
    for other in repeat_dates(db, iso, count):
        day = copy_day(db.get(other))
        for name in CONTENT_FIELDS:
            day[name] = copy_day(source[name])
        if db.commit_day(other, day):
            changed.append(other)
    db.save()
    return changed


def top_labels(db, field, count=8):
    used = collections.Counter()
    for day in db.days.values():
        used.update(day[field])
    return [name for name, _ in used.most_common(count)]


def ask(label, current, show, parse, empty):
    """Prompt: Enter keeps `current`, '-' gives `empty`, otherwise parse the answer."""
    while True:
        raw = input("  %-26s [%s] " % (label, show(current))).strip()
        if not raw:
            return current
        if raw == "-":
            return empty
        try:
            return parse(raw)
        except ValueError as err:
            print("    ! %s" % err)


def edit_form(db, screen, iso):
    """Walk through every field of a day. Returns (day, first day?) or None if cancelled."""
    day = copy_day(db.get(iso))
    st = screen.style
    fc, temperature = db.type_at(iso)
    unit = db.unit
    print(st("Editing %s" % screen.long_date(to_date(iso)), "bold") +
          st("   (Enter keeps the value, - clears it, Ctrl-C cancels)", "gray"))
    flag = yes_no
    shown = lambda v: v if v else ""
    try:
        first = ask("New cycle on this day?", db.cycle_starting(iso) is not None, flag, parse_bool, False)
        day["stampColor"] = ask("Stamp (R/G/Y/W)", day["stampColor"], shown, parse_stamp, None)
        day["stampBaby"] = ask("Baby on the stamp?", day["stampBaby"], flag, parse_bool, False)
        if fc:
            print(st("    FertilityCare note, e.g. VL B 10KL X1 RAP (bleeding, discharge, letters, "
                     "number, pain)", "gray"))
            note = fc_from_fields(day)
            fields = ask("FC note", None, lambda v: note, parse_fc_note, fc_to_fields(""))
            if fields is not None:
                day.update(fields)
                if fc_from_fields(day):
                    print(st("    " + fc_feedback(fc_from_fields(day)), "gray"))
            day["codifiedArrow"] = ask("Arrow (up, down, right)", day["codifiedArrow"], shown, parse_arrow, None)
        if not fc or day["freeMucusSensation"] or day["freeMucusObservation"]:
            for field, label in (("freeMucusSensation", "Sensations (a, b)"),
                                 ("freeMucusObservation", "Observations (a, b)")):
                usual = top_labels(db, field)
                if usual:
                    print(st("    usual: " + ", ".join(usual), "gray"))
                day[field] = ask(label, day[field], ", ".join, parse_labels, [])
        if day["freeOther"]:
            print(st("    give these older labels a type in `labels`", "gray"))
            day["freeOther"] = ask("Unclassified labels", day["freeOther"], ", ".join, parse_labels, [])
        if temperature or day["temperature"]:
            day["temperature"] = ask(
                "Temperature (°%s)" % unit, day["temperature"],
                lambda v: format_temperature(v, unit) if v else "",
                lambda t: parse_temperature(t, unit), None)
            if day["temperature"]:
                usual_time = day["temperatureTime"] or datetime.datetime.now().strftime("%H:%M:00")
                day["temperatureTime"] = ask("Temperature time (hh:mm)", usual_time,
                                             lambda v: v[:5] if v else "", parse_time, None)
        day["sexUnion"] = ask("Union?", day["sexUnion"], flag, parse_bool, False)
        day["isPeak"] = ask("Peak day?", day["isPeak"], flag, parse_bool, False)
        if not fc:
            day["counterStart"] = ask("Counter of N days", day["counterStart"],
                                      lambda v: str(v) if v else "", parse_counter, None)
        day["dayNotObserved"] = ask("Day not observed?", day["dayNotObserved"], flag, parse_bool, False)
        day["observationPaused"] = ask("Pause charting from today?", day["observationPaused"], flag,
                                       parse_bool, False)
        print(st("    " + HEALTH_HINT, "gray"))
        day["comment"] = ask("Comment", day["comment"], lambda v: v.replace("\n", " "), parse_comment, "")
    except (KeyboardInterrupt, EOFError):
        print("\n  cancelled")
        return None
    return day, first


# ---- cycle actions, shared by the commands and the full screen interface -----

def cycle_segment(db, cycle, today):
    return next(s for s in db.segments(today) if s["kind"] == "cycle" and s["cycle"] is cycle)


def find_cycle(db, screen, ref, today):
    """A cycle from its number (1.., -1 = latest) or a date inside it; default: the latest."""
    cycles = db.live_cycles()
    if not cycles:
        raise CliError("No cycle yet: start one with `cycle new DATE`.")
    if ref in (None, ""):
        return cycles[-1]
    if re.match(r"^-?\d+$", str(ref)):
        number = int(ref)
        if 1 <= number <= len(cycles) or -len(cycles) <= number <= -1:
            return cycles[number - 1 if number > 0 else number]
        raise CliError("No cycle %d (there are %d)." % (number, len(cycles)))
    date = parse_date_arg(str(ref), today, db.month_first).isoformat()
    cycle = db.cycle_at(date)
    if not cycle:
        raise CliError("%s is before the first cycle." % date)
    return cycle


def new_cycle_at(db, screen, iso, note=None):
    cycle = db.start_cycle(iso)
    if cycle is None:
        raise CliError("A cycle already starts on %s." % iso)
    if note:
        db.change_cycle(cycle, "comment", note)
    db.save()
    return cycle


def fill_plan(db, cycle, today):
    """The days of a finished cycle still to fill in: (segment, day numbers)."""
    if not db.is_finished(cycle):
        raise CliError("Only a finished cycle can be marked at once.")
    seg = cycle_segment(db, cycle, today)
    return seg, cycle_stats(segment_kinds(db, seg, today))["to_fill"]


def fill_question(screen, seg, numbers):
    runs = day_runs(numbers)
    lines = ["Mark %s as \"not observed\"?" % plural(len(numbers), "day")]
    lines += ["  - " + run_text(seg, screen, a, b) for a, b in runs[:8]]
    if len(runs) > 8:
        lines.append("  - and %d more" % (len(runs) - 8))
    return "\n".join(lines)


def fill_not_observed(db, seg, numbers):
    for n in numbers:
        iso = (seg["start"] + datetime.timedelta(days=n - 1)).isoformat()
        day = copy_day(db.get(iso))
        day["dayNotObserved"] = True
        db.commit_day(iso, day)
    db.save()


# ---- files exported by the server --------------------------------------------

def unsent_warning(db):
    waiting = len(db.pending_dates()) + sum(1 for c in db.cycles if c["pending"])
    if waiting:
        print("note: %s not sent yet; run `sync` first to have them in the export."
              % plural(waiting, "change is", "changes are"))


def write_download(answered, content, output, fallback, force=False):
    """Write a file sent by the server (never over an existing one without --force)."""
    name = answered.get_filename() or fallback
    name = os.path.basename(name.replace("\\", "/")).lstrip(".") or fallback
    path = os.path.expanduser(output) if output else name
    if path.endswith(("/", os.sep)):
        os.makedirs(path, exist_ok=True)
    if os.path.isdir(path):
        path = os.path.join(path, name)
    flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if force else os.O_EXCL) | getattr(os, "O_BINARY", 0)
    try:
        descriptor = os.open(path, flags, 0o600)     # health data: for you only
    except FileExistsError:
        raise CliError("%s exists already (use --force, or -o another name)." % path)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(content)
    return path


def export_period(api, kind, start, end, anonymous=False, output=None, force=False):
    query = {"from": start, "to": end}
    if anonymous and kind != "csv":
        query["anonymous"] = "true"
    try:
        _, answered, content = api.request("GET", "/export/" + kind, query=query, binary=True)
    except ApiError as err:
        if err.code == "no_data_in_period":
            raise CliError("Export failed: no observations in this date range.")
        raise
    fallback = "moncycle_%s_%s.%s" % (start, end, "json" if kind == "nfp" else kind)
    return write_download(answered, content, output, fallback, force)


def untyped_label_note(db, kind):
    if kind == "nfp" and any(item["type"] == "undefined" and item["uses"] for item in db.all_labels()):
        print("note: unclassified labels are not part of an NFP file; give them a type in `labels`.")


# =============================================================================
# 11. Full screen interface (`ui`)
# =============================================================================

HELP_TEXT = """\
 Move     up/down or k/j: day      left/right or [ / ]: previous/next cycle
          PgUp/PgDn: week          t: today     g: go to a date
 Edit     e or Enter: edit the whole day
          1 Red  2 Green  3 Yellow  4 White  0 no stamp
          p peak   u union   b baby   o not observed   n pause charting
          m temperature   c comment   s sensations   v observations
          w FertilityCare note   a arrow   f start / remove a cycle here
          r repeat this day on the previous days of the cycle
          x delete the day
 Cycles   C: statistics, note, move, delete, export     V: compact view
 Other    L: labels    S: synchronise    !: choose between two versions
          ?: this help    q: quit

 Changes are saved to the database file immediately.  A dot in the margin marks
 a day not sent to the server yet, a "!" one that was changed elsewhere too."""

STAMP_KEYS = {"1": "Red", "2": "Green", "3": "Yellow", "4": "White"}
TOGGLE_KEYS = {"p": "isPeak", "u": "sexUnion", "b": "stampBaby", "o": "dayNotObserved",
               "n": "observationPaused"}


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
        pause()
        return False, current


def pause():
    try:
        input("\n(press Enter)")
    except (KeyboardInterrupt, EOFError):
        pass


def pager(screen, lines):
    """Print lines a screenful at a time."""
    screen.clear()
    room = max(screen.height - 3, 5)
    for i in range(0, len(lines), room):
        print("\n".join(lines[i:i + room]))
        if i + room < len(lines):
            print(screen.style("-- more: any key, q to stop --", "gray"))
            if read_key() in ("q", "quit", "esc"):
                return
            screen.clear()
    pause()


def important_message(screen, settings, info):
    """(text, fingerprint) of the server operator's message, unless it was hidden."""
    messages = (info or {}).get("importantMessages") or {}
    lang = "fr" if screen.text is TEXT["fr"] else "en"
    text = messages.get(lang) or messages.get("en")
    if not isinstance(text, str) or not text.strip():
        return None, None
    text = clean_text(text)[:500]
    mark = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    return (None, mark) if mark == settings.get("dismissed") else (text, mark)


def ui_sync(db, settings, screen, message):
    try:
        api = make_api(settings)
        report = sync_database(db, api, out=lambda text: None)
        message[0] = "Sync: " + describe_report(db, report)
        important = important_message(screen, settings, api.info)[0]
        if important:
            message[0] = "Important: " + important.replace("\n", " ")
    except (ApiError, CliError) as err:
        message[0] = "Sync failed: %s" % str(err).splitlines()[0]


def run_conflicts(db, screen):
    """Choose, one at a time, between this computer's version and the server's."""
    while conflict_count(db):
        screen.clear()
        kind, key, lines = describe_conflicts(db, screen)[0]
        print(screen.style("Changed here and on the server (%d left)" % conflict_count(db), "bold"))
        print()
        print("\n".join(lines))
        print()
        print("  m keep mine   s keep the server's   q decide later")
        choice = read_key()
        if choice in ("q", "quit", "esc"):
            return
        if choice in ("m", "s"):
            (choose_day if kind == "day" else choose_cycle)(db, key, choice == "m")
            db.save()


def describe_conflicts(db, screen):
    """[(kind, key, lines)] for everything to choose, cycles first."""
    out = []
    for ident, server in sorted(db.cycle_conflicts.items()):
        local = db.cycle_by_id(ident)

        def text(c):
            if c is None or c["pending"] == "delete":
                return "deleted"
            return "starts %s, %s, note: %s" % (
                c["startDate"], TYPE_NAMES[(c["method"] == "fertilityCare", c["temperatureTracking"])],
                '"%s"' % c["comment"].replace("\n", " ") if c["comment"] else "none")

        start = (local or server)["startDate"]
        out.append(("cycle", ident, ["  cycle of %s" % start, "    here   : " + text(local),
                                     "    server : " + text(server)]))
    for iso, server in sorted(db.day_conflicts.items()):
        mine = db.get(iso)
        names = differing_fields(mine, server)
        out.append(("day", iso, [
            "  %s  (%s)" % (screen.long_date(to_date(iso)), iso),
            "    here   : " + day_summary(mine, db, db.cycle_starting(iso) is not None),
            "    server : " + day_summary(server, db, server.get("cycleFirstDay")),
            "    differs: " + (", ".join(FIELD_NAMES.get(n, n) for n in names) or "first day of a cycle")]))
    return out


FIELD_NAMES = {"stampColor": "stamp", "stampBaby": "baby", "dayNotObserved": "not observed",
               "isPeak": "peak", "sexUnion": "union", "observationPaused": "charting paused",
               "codifiedBleedingBrown": "FC note", "codifiedBleedingObservation": "FC note",
               "codifiedMucusSensation": "FC note", "codifiedMucusObservation": "FC note",
               "codifiedNumberObservations": "FC note", "codifiedPainObservations": "FC note",
               "codifiedArrow": "arrow", "freeMucusSensation": "sensations",
               "freeMucusObservation": "observations", "freeOther": "other labels",
               "temperatureTime": "temperature time", "counterStart": "counter"}


def run_cycle_menu(db, settings, screen, cycle):
    today = datetime.date.today()
    message = ""
    while cycle in db.cycles and cycle["pending"] != "delete":
        screen.clear()
        seg = cycle_segment(db, cycle, today)
        print("\n".join(cycle_report(db, screen, seg, today)))
        print()
        finished = db.is_finished(cycle)
        print(screen.style("  n note  m move the first day  d delete the cycle%s  e export  q back"
                           % ("  f mark days not observed" if finished else ""), "gray"))
        if message:
            print("  " + message)
        message = ""
        key = read_key()
        try:
            if key in ("q", "quit", "esc", "enter"):
                return
            elif key == "n":
                if cycle["comment"]:
                    print("Note: " + cycle["comment"])
                print(screen.style(HEALTH_HINT, "gray"))
                changed, value = quick_prompt("Cycle note", parse_note, "", lambda v: "new text")
                if changed and db.change_cycle(cycle, "comment", value or ""):
                    db.save()
                    message = "Saved."
            elif key == "m":
                low, high = db.start_bounds(cycle, today)
                raw = input("First day (%sto %s, Enter cancels): " % (low + " " if low else "", high)).strip()
                if raw and db.move_cycle(cycle, parse_date_arg(raw, today, db.month_first).isoformat(), today):
                    db.save()
                    message = "Moved."
            elif key == "d":
                if ask_yes("Delete this cycle%s? Its days are kept." % (" and its note" if cycle["comment"] else "")):
                    db.delete_cycle(cycle)
                    db.save()
            elif key == "f" and finished:
                seg, numbers = fill_plan(db, cycle, today)
                if not numbers:
                    message = "Nothing left to fill in."
                elif ask_yes(fill_question(screen, seg, numbers)):
                    fill_not_observed(db, seg, numbers)
                    message = "Saved."
            elif key == "e":
                kind = input("Export as pdf, csv or nfp (Enter cancels): ").strip().lower()
                if kind in ("pdf", "csv", "nfp"):
                    anonymous = kind != "csv" and ask_yes("Anonymize (no nickname)?")
                    unsent_warning(db)
                    untyped_label_note(db, kind)
                    path = export_period(make_api(settings), kind, seg["start"].isoformat(),
                                         seg["end"].isoformat(), anonymous)
                    message = "Written: " + path
        except (CliError, ApiError) as err:
            message = str(err)
        except (KeyboardInterrupt, EOFError):
            pass


def run_ui(db, settings, screen):
    if not screen.interactive:
        raise CliError("`ui` needs a terminal. Use `chart`, `edit` and `sync` in scripts.")
    st = screen.style
    cursor = datetime.date.today()
    message = [""]
    if settings.flag("auto_sync") and settings.get("token"):
        ui_sync(db, settings, screen, message)
    while True:
        today = datetime.date.today()
        segs = db.segments(today, cursor)
        seg = next((s for s in segs if s["start"] <= cursor <= s["end"]), segs[-1])
        cursor = min(max(cursor, seg["start"]), seg["end"])
        header, rows, footer = render_segment(db, screen, seg, cursor)
        iso = cursor.isoformat()
        day = db.get(iso)
        number = db.day_number(iso)
        status = screen.compact_date(cursor)
        if number:
            status += "  cycle day %d" % number
        status += "  " + day_summary(day, db, db.cycle_starting(iso) is not None) + (" *" if day["pending"] else "")
        keys = ("e edit  1-4 stamp  p peak  m temp  c comment  f cycle  C cycle menu  V compact  "
                "L labels  S sync  ? help  q quit")
        if conflict_count(db):
            keys = "! %d to choose   %s" % (conflict_count(db), keys)
        room = max(screen.height - len(header) - len(footer) - 4, 5)
        index = [d for d, _ in rows].index(cursor)
        first = min(max(index - room // 2, 0), max(len(rows) - room, 0))
        visible = rows[first:first + room]
        screen.clear()
        print("\n".join(header + [line for _, line in visible] + footer))
        print("  " + st(status[:screen.width - 4], "bold"))
        print("  " + st((message[0] or keys)[:screen.width - 4], "gray"))
        message[0] = ""
        step = -ONE_DAY if screen.newest_first else ONE_DAY     # one row down
        key = read_key()
        new = copy_day(day)
        try:
            if key in ("q", "quit", "esc"):
                break
            elif key in ("up", "k"):
                cursor -= step
            elif key in ("down", "j"):
                cursor += step
            elif key == "pgup":
                cursor -= 7 * step
            elif key == "pgdn":
                cursor += 7 * step
            elif key in ("left", "h", "["):
                cursor = (seg["start"] - ONE_DAY) if cursor == seg["start"] else seg["start"]
            elif key in ("right", "l", "]"):
                cursor = seg["end"] + ONE_DAY
            elif key == "home":
                cursor = seg["end"] if screen.newest_first else seg["start"]
            elif key == "end":
                cursor = seg["start"] if screen.newest_first else seg["end"]
            elif key == "t":
                cursor = today
            elif key == "g":
                screen.clear()
                raw = input("Go to date (2026-03-10, -3, 10/03): ").strip()
                if raw:
                    cursor = parse_date_arg(raw, today, db.month_first)
            elif key == "?":
                screen.clear()
                print(HELP_TEXT)
                pause()
            elif key in ("e", "enter"):
                screen.clear()
                print(show_day(db, screen, iso) + "\n")
                result = edit_form(db, screen, iso)
                if result is not None and save_day(db, iso, result[0], result[1], ask_yes):
                    message[0] = "Saved."
            elif key in STAMP_KEYS or key == "0":
                new["stampColor"] = STAMP_KEYS.get(key)
                if key == "0":
                    new["stampBaby"] = False
                if save_day(db, iso, new, None):
                    message[0] = "Saved."
            elif key in TOGGLE_KEYS:
                new[TOGGLE_KEYS[key]] = not new[TOGGLE_KEYS[key]]
                if key == "b" and not new["stampBaby"] and new["stampColor"] == "White":
                    new["stampColor"] = None
                if save_day(db, iso, new, None):
                    message[0] = "Saved."
            elif key == "f":
                if save_day(db, iso, new, db.cycle_starting(iso) is None, ask_yes):
                    message[0] = "A cycle starts here." if db.cycle_starting(iso) else "Cycle removed."
            elif key == "m":
                changed, value = quick_prompt(
                    "Temperature (°%s)" % db.unit, lambda t: parse_temperature(t, db.unit),
                    day["temperature"], lambda v: format_temperature(v, db.unit) if v else "")
                if changed:
                    new["temperature"] = value
                    if value and not new["temperatureTime"]:
                        new["temperatureTime"] = datetime.datetime.now().strftime("%H:%M:00")
                    save_day(db, iso, new, None)
            elif key in ("c", "s", "v"):
                field, label, parse, show, empty = {
                    "c": ("comment", "Comment", parse_comment, str, ""),
                    "s": ("freeMucusSensation", "Sensations (a, b)", parse_labels, ", ".join, []),
                    "v": ("freeMucusObservation", "Observations (a, b)", parse_labels, ", ".join, [])}[key]
                if key == "c":
                    print(st(HEALTH_HINT, "gray"))
                changed, value = quick_prompt(label, parse, day[field], show)
                if changed:
                    new[field] = value if value is not None else empty
                    save_day(db, iso, new, None)
            elif key == "w":
                changed, value = quick_prompt("FertilityCare note", parse_fc_note,
                                              fc_from_fields(day), lambda v: v if isinstance(v, str) else "")
                if changed:
                    new.update(value if value is not None else fc_to_fields(""))
                    if save_day(db, iso, new, None):
                        message[0] = "Saved (%s)." % fc_feedback(fc_from_fields(new))
            elif key == "a":
                changed, value = quick_prompt("Arrow (up, down, right)", parse_arrow,
                                              day["codifiedArrow"], lambda v: v or "")
                if changed:
                    new["codifiedArrow"] = value
                    save_day(db, iso, new, None)
            elif key == "r":
                raw = input("Repeat this day on how many previous days of the cycle? ").strip()
                if raw.isdigit() and int(raw):
                    count = len(repeat_dates(db, iso, int(raw)))
                    if count and ask_yes("Replace the content of %s?" % plural(count, "day")):
                        message[0] = "Changed %s." % plural(len(repeat_day(db, iso, int(raw))), "day")
            elif key == "x":
                if (not is_blank(day) or db.cycle_starting(iso)) and ask_yes(delete_day_question(db, screen, iso)):
                    delete_day(db, iso)
                    message[0] = "Day deleted."
            elif key == "C":
                cycle = db.cycle_at(iso)
                if cycle:
                    run_cycle_menu(db, settings, screen, cycle)
                else:
                    message[0] = "No cycle here (f starts one)."
            elif key == "V":
                pager(screen, recap_lines(db, screen, db.segments(today)))
            elif key == "!":
                run_conflicts(db, screen)
            elif key == "L":
                run_labels(db, settings, screen)
            elif key == "S":
                message[0] = "Syncing..."
                ui_sync(db, settings, screen, message)
        except (CliError, ApiError) as err:
            message[0] = str(err).splitlines()[0]
        except (KeyboardInterrupt, EOFError):
            print()
    if settings.flag("auto_sync") and settings.get("token") and (
            db.pending_dates() or any(c["pending"] for c in db.cycles)):
        ui_sync(db, settings, screen, message)
        print(message[0])


LABEL_HELP = ("up/down  a add  r rename  s sensation  o observation  M merge  C into comments  "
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
        lines.append("%s  %-13s %5d%s" % (fit(item["name"], width, "l", screen.sym["ellipsis"]),
                                          label_type_name(item["type"]), item["uses"], mark))
    return items, lines


def sync_before_labels(db, settings):
    """Merging or moving works on the days the server holds: bring the copy up to date."""
    if settings.get("token"):
        sync_database(db, make_api(settings), out=print)


def finish_label_move(db, settings):
    """Send the rewritten days, then the server drops the label."""
    db.save()
    if settings.get("token"):
        sync_database(db, make_api(settings), out=print)


def merge_label(db, settings, screen, source, target, assume_yes=False):
    sync_before_labels(db, settings)
    source_item, target_item, dates = db.merge_plan(source, target)
    question = "Merge %r into %r? %s will carry %r instead, and %r is deleted." % (
        source_item["name"], target_item["name"], plural(len(dates), "day"), target_item["name"],
        source_item["name"])
    if not (assume_yes or ask_yes(question)):
        return None
    db.merge_labels_into(source_item["name"], target_item["name"])
    finish_label_move(db, settings)
    return "%r merged into %r (%s)." % (source_item["name"], target_item["name"], plural(len(dates), "day"))


def label_into_comments(db, settings, screen, name, assume_yes=False):
    sync_before_labels(db, settings)
    name = db.find_label(name)["name"]
    change, kept, too_long = db.comment_plan(name)
    if too_long:
        raise CliError("Nothing changed: the comment would pass %d characters on %s."
                       % (COMMENT_MAX, ", ".join(too_long)))
    if not change and not kept:
        raise CliError("No day carries %r." % name)
    question = "Write %r into the comment of %s%s, then delete the label?" % (
        name, plural(len(change), "day"),
        " (%s already have it)" % len(kept) if kept else "")
    if not (assume_yes or ask_yes(question)):
        return None
    db.label_to_comments(name)
    finish_label_move(db, settings)
    return "%r is now in the comments of %s." % (name, plural(len(change) + len(kept), "day"))


def run_labels(db, settings, screen):
    """Full screen label manager: add, rename, retype, merge, delete."""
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
            line = lines[i + 1]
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
                    kind = parse_label_type(input("Type: sensation or observation [s/o, Enter = s]: ") or "s")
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
            elif key in ("s", "o") and current:
                kind = {"s": "sensation", "o": "observation"}[key]
                if kind != current["type"]:
                    db.label_change(current["name"], new_kind=kind)
                    db.save()
                    message[0] = "Type: %s." % kind
            elif key == "M" and current:
                target = input("Merge %r into which label? (Enter cancels): " % current["name"]).strip()
                if target:
                    message[0] = merge_label(db, settings, screen, current["name"], target) or ""
            elif key == "C" and current:
                message[0] = label_into_comments(db, settings, screen, current["name"]) or ""
            elif key in ("d", "x", "delete") and current:
                if ask_yes("Delete %r%s?" % (current["name"], " and take it off %d day(s)" % current["uses"]
                                             if current["uses"] else "")):
                    db.label_remove(current["name"])
                    db.save()
                    message[0] = "Deleted."
            elif key == "S":
                ui_sync(db, settings, screen, message)
        except (CliError, ApiError, ValueError) as err:
            message[0] = str(err).splitlines()[0]
        except (KeyboardInterrupt, EOFError):
            pass


# =============================================================================
# 12. Commands: chart, days, cycles, labels, conflicts, synchronisation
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
        self.db = Database(self.settings.db_path)
        self.db.load()
        self.screen = Screen(self.settings, self.db)
        self.today = datetime.date.today()
        if self.db.upgraded:
            self.db.save()          # keeps the previous file as .v1.bak
            print("note: %s was written for the old API; it is upgraded (the previous file is kept "
                  "as .v1.bak) and the next sync reads everything again." % self.db.path, file=sys.stderr)

    def date(self, text):
        return parse_date_arg(text or "today", self.today, self.db.month_first)

    def iso(self, text):
        return self.date(text).isoformat()

    def api(self, need_token=True):
        return make_api(self.settings, need_token)

    def maybe_auto_sync(self):
        if self.settings.flag("auto_sync") and self.settings.get("token"):
            try:
                report = sync_database(self.db, self.api())
                print("sync: " + describe_report(self.db, report))
            except (ApiError, CliError) as err:
                print("sync failed (changes kept locally): %s" % str(err).splitlines()[0])

    def confirm(self, question):
        """True with --yes, else the answer at the terminal."""
        return bool(getattr(self.args, "yes", False)) or (self.screen.interactive and ask_yes(question))


def pick_segments(app):
    """The parts of the timeline `chart` displays, from its options."""
    args, db, today = app.args, app.db, app.today
    segs = db.segments(today)
    numbers = sorted(set(s["number"] for s in segs if s["number"]))
    if getattr(args, "date_from", None) or getattr(args, "date_to", None):
        start = app.date(args.date_from) if args.date_from else segs[0]["start"]
        end = app.date(args.date_to)
        if end < start:
            raise CliError("--to is before --from")
        if (end - start).days > 1000:
            raise CliError("A range of 1000 days at most.")
        return [{"number": 0, "cycle": None, "kind": "range", "start": start, "end": end}]
    if getattr(args, "all", False):
        chosen = segs
    elif getattr(args, "last", None):
        wanted = numbers[-args.last:]
        chosen = [s for s in segs if s["number"] in wanted] or segs[-1:]
    elif getattr(args, "cycle", None):
        n = args.cycle
        if n < 0 and -n <= len(numbers):
            n = numbers[n]
        chosen = [s for s in segs if s["number"] == n and n]
        if not chosen:
            raise CliError("No cycle %d (there are %d)" % (args.cycle, len(numbers)))
    elif getattr(args, "date", None):
        day = app.date(args.date)
        chosen = [s for s in segs if s["start"] <= day <= s["end"]]
        if not chosen:
            raise CliError("No chart contains %s" % day.isoformat())
    else:
        chosen = [s for s in segs if s["number"] == numbers[-1]] if numbers else segs[-1:]
    return chosen[::-1] if app.screen.newest_first else chosen


def cmd_chart(app):
    for i, seg in enumerate(pick_segments(app)):
        if i:
            print()
        print_segment(app.db, app.screen, seg)


def cmd_recap(app):
    segs = [s for s in app.db.segments(app.today) if s["kind"] == "cycle"]
    if app.args.last:
        segs = segs[-app.args.last:]
    print("\n".join(recap_lines(app.db, app.screen, segs)))


def cmd_show(app):
    print(show_day(app.db, app.screen, app.iso(app.args.date)))


def build_day_from_flags(app, day):
    """Apply the edit options to a day.  Returns (first day option, a note about the syntax)."""
    args, db = app.args, app.db
    note = None

    def given(name):
        return getattr(args, name, None)

    def apply(name, field, parse, empty=None):
        value = given(name)
        if value is None:
            return
        try:
            day[field] = empty if value.strip().lower() in ("", "none", "-") else parse(value)
        except ValueError as err:
            raise CliError("--%s: %s" % (name.replace("_", "-"), err))

    for name, field in (("baby", "stampBaby"), ("peak", "isPeak"), ("union", "sexUnion"),
                        ("not_observed", "dayNotObserved"), ("paused", "observationPaused"),
                        ("brown", "codifiedBleedingBrown")):
        if given(name) is not None:
            day[field] = given(name)
    if given("fc") is not None:
        try:
            day.update(parse_fc_note("" if given("fc").strip().lower() == "none" else given("fc")))
        except ValueError as err:
            raise CliError("--fc: %s" % err)
        if fc_from_fields(day):
            note = fc_feedback(fc_from_fields(day))
    apply("stamp", "stampColor", parse_stamp)
    if given("stamp") is not None and day["stampColor"] is None and given("baby") is None:
        day["stampBaby"] = False
    if given("baby") is False and day["stampColor"] == "White":
        day["stampColor"] = None
    apply("arrow", "codifiedArrow", parse_arrow)
    for name, field in (("bleeding", "codifiedBleedingObservation"), ("mucus_code", "codifiedMucusSensation"),
                        ("observation_code", "codifiedMucusObservation"),
                        ("number_code", "codifiedNumberObservations"), ("pain", "codifiedPainObservations")):
        apply(name, field, parse_codes(field), [])
    apply("temp", "temperature", lambda t: parse_temperature(t, db.unit))
    apply("temp_time", "temperatureTime", parse_time)
    if (given("temp") is not None and day["temperature"] and not day["temperatureTime"]
            and day["date"] == app.today.isoformat()):
        day["temperatureTime"] = datetime.datetime.now().strftime("%H:%M:00")
    apply("counter", "counterStart", parse_counter)
    if given("comment") is not None:
        try:
            day["comment"] = parse_comment(args.comment)
        except ValueError as err:
            raise CliError("--comment: %s" % err)
    for name, field in (("sensation", "freeMucusSensation"), ("observation", "freeMucusObservation"),
                        ("other", "freeOther")):
        values = given(name)
        if values is None:
            continue
        try:
            labels = parse_labels(",".join(values))
        except ValueError as err:
            raise CliError("--%s: %s" % (name, err))
        if name == "other":
            untyped = [i["name"] for i in db.all_labels() if i["type"] == "undefined"]
            unknown = [x for x in labels if x not in untyped]
            if unknown:
                raise CliError("--other only takes older unclassified labels, not %s (use --sensation "
                               "or --observation)." % ", ".join(unknown))
        day[field] = labels
    return given("first_day"), note


EDIT_FLAGS = ["first_day", "baby", "peak", "union", "not_observed", "paused", "stamp", "arrow", "fc",
              "bleeding", "brown", "mucus_code", "observation_code", "number_code", "pain", "temp",
              "temp_time", "counter", "comment", "sensation", "observation", "other"]


def cmd_edit(app):
    args, db = app.args, app.db
    iso = app.iso(args.date)
    changed = False
    edited = any(getattr(args, name, None) is not None for name in EDIT_FLAGS)
    if edited:
        new = copy_day(db.get(iso))
        first, note = build_day_from_flags(app, new)
        changed = save_day(db, iso, new, first, app.confirm)
        if note:
            print("FertilityCare note: " + note)
    elif not args.repeat:
        edited = True
        if not app.screen.interactive:
            raise CliError("No field given. Pass options such as --stamp or --comment "
                           "(see `edit --help`), or run in a terminal for the form.")
        print(show_day(db, app.screen, iso) + "\n")
        result = edit_form(db, app.screen, iso)
        if result is None:
            return
        changed = save_day(db, iso, result[0], result[1], app.confirm)
    if edited:
        print("%s: %s" % (iso, "saved: " + day_summary(db.get(iso), db, db.cycle_starting(iso) is not None)
                          if changed else "no change"))
    if args.repeat:
        dates = repeat_dates(db, iso, args.repeat)
        if dates and app.confirm("Replace the content of %s (%s to %s) with this day's?"
                                 % (plural(len(dates), "day"), dates[-1], dates[0])):
            done = repeat_day(db, iso, args.repeat)
            print("repeated on %s" % plural(len(done), "day"))
            changed = changed or bool(done)
        else:
            print("Nothing repeated%s." % ("" if dates else " (this is the first day of the cycle)"))
    if changed:
        app.maybe_auto_sync()


def cmd_delete_day(app):
    db = app.db
    iso = app.iso(app.args.date)
    if is_blank(db.get(iso)) and not db.cycle_starting(iso):
        print("%s is already empty" % iso)
        return
    if not app.args.yes:
        print(show_day(db, app.screen, iso))
    if not app.confirm(delete_day_question(db, app.screen, iso)):
        print("Nothing deleted (use --yes to skip the question).")
        return
    delete_day(db, iso)
    print("%s: deleted" % iso)
    app.maybe_auto_sync()


def cmd_cycles(app):
    if not app.db.live_cycles():
        print("No cycle yet: start one with `cycle new DATE`.")
        return
    print("\n".join(cycle_table(app.db, app.screen, app.today)))


def cmd_cycle(app):
    args, db, today = app.args, app.db, app.today
    action, values = args.action or "show", list(args.values)
    if action not in ("show", "new", "note", "move", "delete", "fill"):
        action, values = "show", [action] + values
    ref = values.pop(0) if values else None
    if action == "new":
        note = None
        if args.note is not None:
            try:
                note = parse_note(args.note)
            except ValueError as err:
                raise CliError("--note: %s" % err)
        iso = app.iso(ref)
        new_cycle_at(db, app.screen, iso, note)
        print("A cycle starts on %s." % app.screen.long_date(to_date(iso)))
        app.maybe_auto_sync()
        return
    cycle = find_cycle(db, app.screen, ref, today)
    if action == "show":
        print("\n".join(cycle_report(db, app.screen, cycle_segment(db, cycle, today), today)))
        return
    if action == "note":
        if not values:
            print(cycle["comment"] or "(no note; write one with `cycle note REF TEXT`)")
            return
        try:
            note = parse_note(" ".join(values))
        except ValueError as err:
            raise CliError(str(err))
        if not db.change_cycle(cycle, "comment", note):
            print("No change.")
            return
        print("Note %s." % ("saved" if note else "removed"))
    elif action == "move":
        if len(values) != 1:
            raise CliError("Usage: cycle move REF NEW_FIRST_DAY")
        iso = app.iso(values[0])
        if not db.move_cycle(cycle, iso, today):
            print("No change.")
            return
        print("The cycle now starts on %s." % app.screen.long_date(to_date(iso)))
    elif action == "delete":
        if not app.confirm("Delete the cycle of %s%s? Its days are kept."
                           % (cycle["startDate"], " and its note" if cycle["comment"] else "")):
            print("Nothing deleted (use --yes to skip the question).")
            return
        db.delete_cycle(cycle)
        print("Cycle deleted (the days are kept).")
    elif action == "fill":
        seg, numbers = fill_plan(db, cycle, today)
        if not numbers:
            print("Nothing left to fill in.")
            return
        if not app.confirm(fill_question(app.screen, seg, numbers)):
            print("Nothing changed (use --yes to skip the question).")
            return
        fill_not_observed(db, seg, numbers)
        print("%s marked as not observed." % plural(len(numbers), "day"))
    db.save()
    app.maybe_auto_sync()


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
        if not items and args.type and db.all_labels():
            print("No %s label." % args.type)
        elif not items:
            print("No labels yet. `labels add NAME` creates one; labels also appear when you use them in `edit`.")
        for item in items:
            mark = {"new": "  not sent", "edit": "  changed, not sent"}.get(item["pending"], "")
            print("%-30s %-13s %4d day(s)%s" % (item["name"], label_type_name(item["type"]),
                                                item["uses"], st(mark, "yellow") if mark else ""))
        if any(i["type"] == "undefined" for i in items):
            print("\nUnclassified labels are old ones: give them a type (labels type NAME -t sensation).")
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
        print("renamed %r to %r (on every day that had it)" % (args.names[0], clean_label(args.names[1])))
    elif action == "type":
        if len(args.names) != 1 or not args.type:
            raise CliError("Usage: labels type NAME --type sensation|observation")
        db.label_change(args.names[0], new_kind=args.type)
        print("the type of %r is now: %s" % (args.names[0], label_type_name(args.type)))
    elif action in ("merge", "to-comment"):
        if action == "merge":
            if len(args.names) != 2:
                raise CliError("Usage: labels merge LABEL INTO_LABEL")
            done = merge_label(db, app.settings, app.screen, args.names[0], args.names[1], args.yes)
        else:
            if len(args.names) != 1:
                raise CliError("Usage: labels to-comment LABEL")
            done = label_into_comments(db, app.settings, app.screen, args.names[0], args.yes)
        print(done or "Nothing changed (use --yes to skip the question).")
        return
    elif action == "remove":
        if not args.names:
            raise CliError("Usage: labels remove NAME [NAME...]")
        for name in args.names:
            item = db.find_label(name)
            if not args.yes and app.screen.interactive:
                if not ask_yes("Delete %r%s?" % (item["name"], " and take it off %d day(s)" % item["uses"]
                                                 if item["uses"] else "")):
                    print("kept " + item["name"])
                    continue
            db.label_remove(item["name"])
            print("deleted " + item["name"])
    db.save()
    app.maybe_auto_sync()


def cmd_conflicts(app):
    args, db = app.args, app.db
    if not conflict_count(db):
        print("Nothing to choose: no day or cycle was changed both here and on the server.")
        return
    action = args.action or ("choose" if app.screen.interactive else "list")
    if action == "choose":
        run_conflicts(db, app.screen)
    elif action == "list":
        for _, _, lines in describe_conflicts(db, app.screen):
            print("\n".join(lines))
        print("\nSettle with `conflicts keep-mine DATE|--all` or `conflicts keep-server DATE|--all`, then `sync`.")
        return
    else:
        if not args.dates and not args.all:
            raise CliError("Which ones? Give date(s), or --all.")
        wanted = set(app.iso(d) for d in args.dates)
        chosen = []
        for kind, key, _ in describe_conflicts(db, app.screen):
            if kind == "cycle":
                date = (db.cycle_by_id(key) or db.cycle_conflicts[key])["startDate"]
            else:
                date = key
            if args.all or date in wanted:
                chosen.append((kind, key))
        if not chosen:
            raise CliError("Nothing to choose on %s." % ", ".join(sorted(wanted)))
        for kind, key in chosen:
            (choose_day if kind == "day" else choose_cycle)(db, key, action == "keep-mine")
        db.save()
        print("%s settled with %s version." % (
            plural(len(chosen), "item"), "your" if action == "keep-mine" else "the server's"))
    if app.settings.get("token"):
        print("sync: " + describe_report(db, sync_database(db, app.api())))


def print_important(app, info):
    text = important_message(app.screen, app.settings, info)[0]
    if text:
        print(app.screen.style("Important information: ", "bold", "yellow") + text)


def reset_local_data(app):
    """Forget the copy on this computer; the next sync downloads everything again."""
    db = app.db
    unsent = len(db.pending_dates()) + sum(1 for c in db.cycles if c["pending"]) \
        + sum(1 for e in db.labels.values() if e["pending"])
    question = "Delete the local copy and download it again?"
    if unsent:
        question = "%s will be LOST. %s" % (plural(unsent, "unsent change"), question)
    if not app.confirm(question):
        raise CliError("Nothing done (use --yes to skip the question).")
    if os.path.exists(db.path):
        shutil.copyfile(db.path, db.path + ".bak")
        print("The previous copy is in %s.bak" % db.path)
    fresh = Database(db.path)
    for key in ("account", "server"):
        fresh.meta[key] = db.meta.get(key, "")
    fresh.meta["full_pull"] = "yes"
    return fresh


def cmd_sync(app):
    args = app.args
    api = app.api()
    if args.reset:
        if args.push_only:
            raise CliError("--reset downloads the data: it cannot go with --push-only.")
        app.db = reset_local_data(app)
    push, pull = not args.pull_only, not args.push_only
    report = sync_database(app.db, api, push=push, pull=pull, full=args.full or args.reset)
    print("sync: " + describe_report(app.db, report))
    print_important(app, api.info)


def cmd_status(app):
    db, settings = app.db, app.settings
    content = db.content_dates()
    print("Settings file : %s%s" % (app.config.path, "" if os.path.exists(app.config.path) else " (not created yet)"))
    print("Database file : %s%s" % (db.path, "" if os.path.exists(db.path) else " (not created yet)"))
    print("Server        : %s" % settings.get("server"))
    print("Logged in     : %s" % ("yes (%s)" % (settings.get("email") or "?") if settings.get("token") else "no"))
    print("Method        : %s" % TYPE_NAMES[(db.method == "fertilityCare", db.temperature_tracking)])
    print("Days recorded : %d%s" % (len(content), " (%s to %s)" % (content[0], content[-1]) if content else ""))
    print("Cycles        : %d" % len(db.live_cycles()))
    print("Not sent yet  : %s, %s, %s, %s" % (
        plural(len(db.pending_dates()), "day"),
        plural(sum(1 for c in db.cycles if c["pending"]), "cycle change"),
        plural(sum(1 for e in db.labels.values() if e["pending"]), "label change"),
        plural(len(pending_settings(db)), "setting")))
    print("To choose     : %d" % conflict_count(db))
    print("Last sync     : %s" % (db.meta.get("last_sync") or "never"))


# =============================================================================
# 13. Commands: account, sign-in, files, server
# =============================================================================
# Passwords, two-factor secrets and tokens made for other apps are asked for or
# shown, never written to a file.

def read_secret(prompt, given=None):
    if given:
        return given
    if not sys.stdin.isatty():
        raise CliError("%s is needed; run in a terminal." % prompt.strip(": "))
    return getpass.getpass(prompt)


def read_line(prompt, given=None, default=None):
    if given is not None:
        return given
    if not sys.stdin.isatty():
        if default is not None:
            return default
        raise CliError("%s is needed; run in a terminal or pass it as an option." % prompt)
    answer = input("%s%s: " % (prompt, " [%s]" % default if default not in (None, "") else "")).strip()
    return answer or (default if default is not None else "")


def new_password(info):
    """A new password, typed twice and checked against the server's rule."""
    rule = info.get("passwordPolicyRegex")
    while True:
        first = read_secret("New password: ")
        try:
            good = not rule or re.search(rule, first)
        except re.error:
            good = True                         # a rule Python cannot read: the server decides
        if not good:
            print("! Too weak for this server (by default: 10 characters or more, with upper "
                  "case, lower case and a digit).")
        elif read_secret("New password again: ") != first:
            print("! The two differ.")
        else:
            return first


def ask_captcha(api, purpose, email):
    """Show the captcha picture (saved to a temporary file, removed afterwards)."""
    if not sys.stdin.isatty():
        raise CliError("A captcha is required; run this in a terminal.")
    answer = api.call("POST", "/captcha", body={"purpose": purpose, "email": email}, auth=False)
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
    return {"captcha": text, "captchaToken": answer["token"]}


def sign_in(api, body, code=None):
    """POST /token, asking for the two-factor code or a captcha when the server wants one."""
    captcha = {}
    for _ in range(5):
        attempt = dict(body, **captcha)
        if code:
            attempt["code"] = code
        try:
            return api.call("POST", "/token", body=attempt, auth=False)
        except ApiError as err:
            if err.code in ("totp_required", "totp_invalid"):
                if err.code == "totp_invalid":
                    print("! Wrong code.")
                code = read_secret("Two-factor code: ")
            elif err.code in ("captcha_required", "captcha_expired", "captcha_invalid") \
                    or err.details.get("captchaRequired"):
                if err.code == "invalid_credentials":
                    raise
                captcha = ask_captcha(api, "login", body["email"])
            else:
                raise
    raise CliError("Login failed too many times.")


def cmd_login(app):
    args, settings = app.args, app.settings
    api = app.api(need_token=False)
    if args.demo:
        email, password = "demo.%s@moncycle.app" % args.demo, "demo"
    else:
        email = args.email or settings.get("email")
        if not email or email.startswith("demo."):
            email = read_line("Email", args.email)
        password = read_secret("Password: ", args.password)
    body = {"email": email, "password": password, "name": args.name or settings.get("token_name")}
    if args.scope:
        body["scope"] = args.scope
    if args.expires_days is not None:
        if not 1 <= args.expires_days <= 365:
            raise CliError("--expires-days: 1 to 365")
        body["expiresInMinutes"] = args.expires_days * 1440
    elif args.public:
        body["expiresInMinutes"] = 120
    data = sign_in(api, body, args.totp)
    app.config.values["email"] = email
    app.config.values["token"] = data["token"]
    app.config.values["server"] = settings.get("server")
    app.config.values["token_name"] = body["name"]
    app.config.save()
    print("Logged in as %s (token %s..., scope %s). Token saved in %s" %
          (email, data.get("prefix"), data.get("scope"), app.config.path))
    if args.public:
        print("This sign-in lasts 2 hours. On a shared computer, `logout` when you are done and "
              "delete the database file.")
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


def cmd_register(app):
    api = app.api(need_token=False)
    info = api.info
    if not info.get("registrationEnabled", True):
        raise CliError("This server does not accept new accounts.")
    if not app.screen.interactive:
        raise CliError("`register` asks questions; run it in a terminal.")
    print("Create a moncycle.app account. " + DISCLAIMER)
    body = {"nickname": read_line("Nickname (your initials are enough, not your name)")}
    body["email"] = read_line("Email", app.args.email)
    body["password"] = new_password(info)
    year = read_line("Year of birth")
    if not year.isdigit():
        raise CliError("The year of birth is a number such as 1992.")
    body["birthYear"] = int(year)
    body["method"] = METHODS[1] if read_line("Method: 1 cervical mucus, 2 FertilityCare", default="1") == "2" else METHODS[0]
    body["temperatureTracking"] = ask_yes("Do you also record your temperature?")
    body["language"] = read_line("Language of the e-mails (EN FR ES DE IT PL PT)",
                                 default="FR" if app.settings.get("lang") == "fr" else "EN").upper()
    body["okForResearch"] = ask_yes("Contribute anonymous data to research?")
    terms = info.get("termsOfServiceUrl")
    if terms:
        print("Terms of service: %s" % terms)
    if not ask_yes("Do you accept the terms of service?"):
        raise CliError("No account was created.")
    body["termsAccepted"] = True
    body.update(ask_captcha(api, "register", body["email"]))
    api.call("POST", "/register", body=body, auth=False)
    print("Check your mailbox: open the link, or run `moncycle_app.py verify 'LINK'`, then `login`.")


def cmd_recover(app):
    api = app.api(need_token=False)
    email = read_line("Email", app.args.email or app.settings.get("email") or None)
    body = dict({"email": email}, **ask_captcha(api, "recover", email))
    api.call("POST", "/recover_password", body=body, auth=False)
    print("If an account has this address, a link was mailed to it (check the spam folder too).\n"
          "Open it, or run `moncycle_app.py verify 'LINK'`.")


def cmd_verify(app):
    args = app.args
    token, purpose = args.link, args.purpose
    if token and "?" in token:
        parsed = urllib.parse.urlparse(token)
        query = urllib.parse.parse_qs(parsed.fragment.partition("?")[2] or parsed.query)
        token = (query.get("t") or query.get("token") or [""])[0]
        purpose = purpose or (query.get("purpose") or [None])[0]
    if not token or not purpose:
        raise CliError("Give the whole link of the e-mail, or TOKEN --purpose "
                       "accountCreation|resetPassword|changeEmail.")
    api = app.api(need_token=False)
    body = {"purpose": purpose, "token": token}
    if purpose == "resetPassword":
        body["newPassword"] = new_password(api.info)
    data = api.call("POST", "/verify_email", body=body, auth=False)
    email = data.get("loginEmail")
    print({"accountCreation": "Your account is confirmed.", "resetPassword": "Your password is changed.",
           "changeEmail": "Your login address is changed."}.get(purpose, "Done."))
    if email:
        print("Sign in with: %s" % email)
        if purpose == "changeEmail" and app.settings.get("email"):
            app.config.values["email"] = email
            app.config.save()


def account_change(api, body):
    """A change of the account that needs the password (and the two-factor code)."""
    body = dict(body, password=read_secret("Current password: "))
    for _ in range(3):
        try:
            return api.call("POST", "/account", body=body)
        except ApiError as err:
            issues = json.dumps(err.details)
            if "code" not in body and ("totp" in err.code or "totp" in issues):
                body["code"] = read_secret("Two-factor code: ")
            else:
                raise
    raise CliError("The change was refused.")


def cmd_password(app):
    api = app.api()
    fresh = new_password(api.info)
    others = app.args.sign_out_others or (app.screen.interactive
                                          and ask_yes("Sign out every other device?"))
    account_change(api, {"newPassword": fresh, "logoutOtherDevices": bool(others)})
    print("Password changed.%s" % (" %s signed out." % plural(api.meta.get("loggedOutDevices", 0), "device")
                                   if others else ""))


def cmd_email(app):
    api = app.api()
    account_change(api, {"loginEmail": app.args.address})
    if api.meta.get("loginEmailLinkSent") is False:
        raise CliError("The server could not send the confirmation e-mail; try again later.")
    print("A link was sent to %s. The address changes when you open it (or run `verify 'LINK'`),\n"
          "within one day." % app.args.address)


def cmd_totp(app):
    args, api = app.args, app.api()
    state = api.call("GET", "/account").get("totpState")
    if args.action == "status":
        print("Two-factor authentication: %s" % ("on" if state == "active" else "off"))
    elif args.action == "enable":
        if state == "active":
            raise CliError("Two-factor authentication is on already.")
        if not app.screen.interactive:
            raise CliError("Run this in a terminal.")
        data = api.call("POST", "/totp", body={})
        print("Add this account to your authenticator app.\n  secret : %s\n  link   : %s"
              % (data["initSecret"], data["otpauth"]))
        if args.qr:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            with open(os.open(args.qr, flags, 0o600), "w", encoding="utf-8") as handle:
                handle.write(data["qrcode"])
            print("  QR code: %s (it holds the secret: delete it once scanned)" % args.qr)
        code = read_line("Code shown by the app").replace(" ", "")
        api.call("POST", "/totp/confirm", body={"code": code, "password": read_secret("Password: ")})
        print("Two-factor authentication is on.")
    else:
        api.call("POST", "/totp/disable", body={"code": read_secret("Two-factor code: ")})
        print("Two-factor authentication is off.")


def print_tokens(tokens):
    rows = [["ID", "NAME", "SCOPE", "CREATED", "LAST USED", "EXPIRES", ""]]
    for t in tokens:
        rows.append([t.get("prefix") or "-", (t.get("name") or "-")[:30], t.get("scope") or "",
                     (t.get("createdAt") or "")[:10], (t.get("lastUsedAt") or "never")[:10],
                     (t.get("expiresAt") or "-")[:10], "this one" if t.get("current") else ""])
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for row in rows:
        print("  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip())


def cmd_tokens(app):
    args, api = app.args, app.api()
    if args.action == "list":
        print_tokens(api.call("GET", "/token"))
    elif args.action == "revoke":
        if not args.prefix:
            raise CliError("Usage: tokens revoke ID (see `tokens list`)")
        current = any(t.get("current") and t.get("prefix") == args.prefix for t in api.call("GET", "/token"))
        if current:
            raise CliError("That is this program's own token: use `logout`.")
        api.call("DELETE", "/token/" + urllib.parse.quote(args.prefix, safe=""))
        print("Revoked.")
    elif args.action == "revoke-others":
        if not app.confirm("Sign out every other device and app?"):
            raise CliError("Nothing done (use --yes to skip the question).")
        data = api.call("DELETE", "/token", query={"others": "true"})
        print("%s revoked." % plural(data.get("revoked", 0), "token"))
    else:
        if not app.screen.interactive:
            raise CliError("Creating a token asks for your password; run it in a terminal.")
        if args.days not in (30, 90, 365):
            raise CliError("--days: 30, 90 or 365")
        # the server says whose token this is; a stored address may be out of date
        email = api.call("GET", "/account").get("loginEmail") or read_line("Email")
        body = {"email": email, "password": read_secret("Password: "),
                "name": args.name or read_line("Name of the token"),
                "scope": args.scope or "readOnly", "expiresInMinutes": args.days * 1440}
        data = sign_in(api, body)
        print("\nToken (%s, %d days) - copy it now, it is not shown again:\n\n  %s\n"
              % (data.get("scope"), args.days, data["token"]))


def cmd_delete_account(app):
    api = app.api()
    if not app.screen.interactive:
        raise CliError("Deleting the account asks for your password; run it in a terminal.")
    account = api.call("GET", "/account")      # name the account this token really opens
    print("This deletes the account %s and everything in it on the server, for good.\n"
          "Export your data first (`export all-data`). The local files stay."
          % account.get("loginEmail"))
    if input("Type DELETE to go on: ").strip() != "DELETE":
        raise CliError("Nothing was deleted.")
    body = {"password": read_secret("Password: ")}
    if account.get("totpState") == "active":
        body["code"] = read_secret("Two-factor code: ")
    api.call("POST", "/account/deletion", body=body)
    app.config.values["token"] = ""
    app.config.save()
    print("The account is deleted. Your local copy is still in %s" % app.db.path)


def account_report(app):
    db = app.db
    kind = (db.method == "fertilityCare", db.temperature_tracking)
    rows = [("account number", db.meta.get("account") or "-"),
            ("login email", db.meta.get("login_email") or app.settings.get("email") or "-"),
            ("nickname", db.meta.get("nickname") or "-"),
            ("method", "%s (%s)" % (db.method, TYPE_NAMES[kind])),
            ("temperature", yes_no(db.temperature_tracking)),
            ("language", db.meta.get("language") or "-"),
            ("birth year", db.meta.get("birth_year") or "-"),
            ("research", db.meta.get("research")),
            ("signed up", db.meta.get("inscription_date") or "-"),
            ("oldest day", db.meta.get("oldest_day") or "-"),
            ("two-factor", "on" if db.meta.get("totp_state") == "active" else "off"),
            ("newest first", db.meta.get("timeline_ascending")),
            ("day colours", db.meta.get("day_background_color")),
            ("date order", db.meta.get("date_order")),
            ("temperature unit", db.unit),
            ("thermal average", db.meta.get("thermal_average")),
            ("cycles by e-mail", db.meta.get("auto_mail_export")),
            ("also mailed to", db.meta.get("notification_emails") or "-")]
    for label, value in rows:
        print("%-18s: %s" % (label, value))
    waiting = pending_settings(db)
    if waiting:
        print("(not sent yet: %s)" % ", ".join(waiting))


def cmd_account(app):
    args, db = app.args, app.db
    changes = collections.OrderedDict(
        (key, getattr(args, key)) for key, _, _ in ACCOUNT_FIELDS if getattr(args, key, None) is not None)
    logged_in = bool(app.settings.get("token"))
    if "birth_year" in changes and not 0 <= app.today.year - changes["birth_year"] <= 100:
        raise CliError("--birth-year: between %d and %d" % (app.today.year - 100, app.today.year))
    if "nickname" in changes:
        changes["nickname"] = clean_text(changes["nickname"])
        if not changes["nickname"]:
            raise CliError("The nickname cannot be empty.")
    if args.notification_emails is not None:
        api = app.api()
        account_change(api, {"notificationEmails": args.notification_emails})
        db.meta["notification_emails"] = args.notification_emails
        db.meta["account_etag"] = ""
        db.save()
        print("Addresses saved.")
    if args.reset_display:
        for key in DISPLAY_KEYS:
            db.set_setting(key, META_DEFAULTS[key], reset=True)
    for key, value in changes.items():
        db.set_setting(key, value)
    if changes or args.reset_display:
        if "method" in changes or "temperature_tracking" in changes:
            current = db.live_cycles()[-1:]            # the current cycle follows the account
            if current and not db.is_finished(current[0]):
                current[0].update(method=db.method, temperatureTracking=db.temperature_tracking)
        db.save()
        if not logged_in:
            print("Saved here (not logged in: sent by the first `sync` after `login`).")
            return
        try:
            api = app.api()
            fetch_account(db, api)
            Sync(db, api, print).push_settings()
            fetch_account(db, api)
            db.save()
            print("Account updated on the server and here.")
        except ApiError as err:
            if err.status != 0:
                raise
            print("Saved here; the server cannot be reached, the next `sync` sends it.")
        return
    if args.notification_emails is None:
        if logged_in:
            try:
                fetch_account(db, app.api())
                db.save()
            except ApiError as err:
                if err.status != 0:
                    raise
                print("(offline: showing the local copy)")
        account_report(app)


# ---- files --------------------------------------------------------------------

def cmd_export(app):
    args, db, today = app.args, app.db, app.today
    api = app.api()
    if args.kind == "all-data":
        _, answered, content = api.request("GET", "/all_of_my_data_plz", binary=True)
        path = write_download(answered, content, args.output, "moncycle_all_data.csv", args.force)
        print("Written: " + path)
        return
    if args.date_from or args.date_to or args.all:
        known = [d for d in [db.meta.get("oldest_day")] + db.content_dates()[:1] if d]
        if args.date_from:
            start = app.iso(args.date_from)
        elif known:
            start = min(known)
        else:
            raise CliError("Nothing recorded yet: give --from.")
        end = app.iso(args.date_to)
    else:
        seg = cycle_segment(db, find_cycle(db, app.screen, args.cycle, today), today)
        start, end = seg["start"].isoformat(), min(seg["end"], max(today, seg["start"])).isoformat()
    if end < start:
        raise CliError("--to is before --from")
    unsent_warning(db)
    untyped_label_note(db, args.kind)
    path = export_period(api, args.kind, start, end, args.anonymous, args.output, args.force)
    print("Written: %s (%s to %s)" % (path, start, end))


def print_import_report(report):
    def dates(name, label):
        found = report.get(name) or []
        if found:
            print("  %-26s: %d  (%s%s)" % (label, len(found), ", ".join(found[:6]),
                                           ", ..." if len(found) > 6 else ""))

    print("File from %s: %s, %s." % (report.get("sourceApp") or "an unknown app",
                                      plural(report.get("cyclesRead", 0), "cycle"),
                                      plural(report.get("daysRead", 0), "day")))
    dates("daysCreated", "new days")
    dates("daysOverwritten", "days replaced")
    dates("daysSkipped", "days kept as they are")
    dates("daysAlreadyInAccount", "already in the account")
    if report.get("descriptionsCreated"):
        print("  %-26s: %d" % ("new labels", report["descriptionsCreated"]))
    for name, label in (("warnings", "warnings"), ("mappedFields", "fields converted"),
                        ("ignoredFields", "fields ignored")):
        items = report.get(name) or []
        if items:
            print("  %s:" % label)
            for item in items[:15]:
                print("    - %s" % (item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)))
            if len(items) > 15:
                print("    - and %d more" % (len(items) - 15))


def cmd_import(app):
    args = app.args
    api = app.api()
    try:
        with open(os.path.expanduser(args.file), "rb") as handle:
            content = handle.read()
        json.loads(content.decode("utf-8-sig"))
    except ValueError:
        raise CliError("%s is not a JSON (NFP) file." % args.file)
    limit = (api.info.get("limits") or {}).get("requestBodyMaxBytes")
    if limit and len(content) > limit:
        raise CliError("The file is larger than the server accepts (%d bytes)." % limit)
    if content.startswith(b"\xef\xbb\xbf"):
        content = content[3:]
    if not args.check and (app.db.pending_dates() or any(c["pending"] for c in app.db.cycles)):
        print("Sending your unsent changes first: " + describe_report(app.db, sync_database(app.db, api)))
    query = {"override": "1" if args.override else "0", "dryRun": "1",
             "lastWriteClientUtc": now_utc_iso()}
    report = api.call("POST", "/import", query=query, raw=content)
    print_import_report(report)
    if args.check:
        print("Checked only: nothing was written.")
        return
    to_write = len(report.get("daysCreated") or []) + len(report.get("daysOverwritten") or [])
    if not to_write:
        print("Nothing to import%s." % ("" if args.override else " (--override replaces existing days)"))
        return
    question = "Write %s%s?" % (plural(to_write, "day"),
                                " (%d of them REPLACED)" % len(report.get("daysOverwritten") or [])
                                if report.get("daysOverwritten") else "")
    if not app.confirm(question):
        print("Nothing imported (use --yes to skip the question).")
        return
    query["dryRun"] = "0"
    report = api.call("POST", "/import", query=query, raw=content)
    print("Imported: %s written." % plural(report.get("daysWritten", to_write), "day"))
    app.db.meta["full_pull"] = "yes"
    print("sync: " + describe_report(app.db, sync_database(app.db, api)))


# ---- the server and this program ------------------------------------------------

def cmd_server(app):
    api = Api(app.settings.get("server"), None, app.settings.timeout)
    data = api.server_info()
    for key in ("app", "appVersion", "maintenanceMode", "registrationEnabled", "demoEnabled",
                "termsOfServiceUrl", "newsUrl"):
        print("%-20s: %s" % (key, data.get(key)))
    for key, value in sorted((data.get("limits") or {}).items()):
        print("  limit %-24s: %s" % (key, value))
    print_important(app, data)
    api.check_server()


def parse_published(text):
    try:
        return to_date(text[:10])
    except ValueError:
        found = parsedate_tz(text)
        if not found:
            raise ValueError("pubDate is not a date")
        return datetime.date(*found[:3])


def fetch_news(url, lang, timeout):
    """The latest news of the operator, or None.  No cookie, no token, no redirect."""
    if urllib.parse.urlparse(url).scheme not in ("https", "http"):
        return None
    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})
    with urllib.request.build_opener(NoRedirect).open(request, timeout=timeout) as response:
        if not re.match(r"^application/json\s*(;|$)", response.headers.get("Content-Type", ""), re.I):
            raise ValueError("unexpected content type")
        text = response.read(70000).decode("utf-8")
    if len(text) > 16384:
        raise ValueError("answer too large")
    news = json.loads(text)
    if not isinstance(news, dict) or "fr" not in news:
        raise ValueError("unexpected content")
    item = news[lang if lang in news else "fr"]
    if item is None:
        return None
    limits = {"title": 200, "description": 600, "url": 500, "pubDate": 100}
    clean = {}
    for key, limit in limits.items():
        value = item.get(key) if isinstance(item, dict) else None
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
            raise ValueError("unexpected %s" % key)
        clean[key] = clean_text(value)
    link = urllib.parse.urlparse(clean["url"])
    if link.scheme != "https" or link.username or link.password:
        raise ValueError("the link is not a plain https address")
    if (datetime.date.today() - parse_published(clean["pubDate"])).days > 30:
        return None
    return clean


def cmd_news(app):
    api = Api(app.settings.get("server"), None, app.settings.timeout)
    info = api.server_info()
    text, mark = important_message(app.screen, app.settings, info)
    if app.args.dismiss:
        if mark:
            app.config.values["dismissed"] = mark
            app.config.save()
        print("The important message is hidden until it changes." if mark else "There is no message to hide.")
        return
    if text:
        print(app.screen.style("Important information: ", "bold", "yellow") + text + "\n")
    item = None
    if info.get("newsUrl"):
        try:
            item = fetch_news(info["newsUrl"], "fr" if app.settings.get("lang") == "fr" else "en",
                              app.settings.timeout)
        except (ValueError, OSError) as err:
            print("The news could not be read (%s)." % err)
            return
    if item:
        print(app.screen.style(item["title"], "bold"))
        print(textwrap.fill(item["description"], max(app.screen.width - 2, 30)))
        print(item["url"])
    elif not text:
        print("No news.")


def cmd_about(app):
    print("moncycle_app.py %s, a command line client of moncycle.app (GPL-3.0)" % VERSION)
    print(textwrap.fill(DISCLAIMER, 78))
    try:
        info = Api(app.settings.get("server"), None, app.settings.timeout).server_info()
    except ApiError:
        info = {}
    rows = [("server", app.settings.get("server")),
            ("server version", info.get("appVersion") or "(not reachable)"),
            ("account number", app.db.meta.get("account") or "-"),
            ("email", app.db.meta.get("login_email") or app.settings.get("email") or "-"),
            ("signed up", app.db.meta.get("inscription_date") or "-"),
            ("terms", info.get("termsOfServiceUrl") or "-"),
            ("contact", SUPPORT_EMAIL)]
    for label, value in rows:
        print("%-15s: %s" % (label, value))


def cmd_config(app):
    args, config = app.args, app.config
    if args.action == "path":
        print(config.path)
    elif args.action == "set":
        if args.key not in SETTINGS or args.value is None:
            raise CliError("Usage: config set KEY VALUE. Known keys: %s" % ", ".join(SETTINGS))
        if args.key == "token":
            raise CliError("The token is written by `login`.")
        value = normalize_server(args.value) if args.key == "server" else args.value
        config.values[args.key] = value
        config.save()
        print("%s = %s  (saved in %s)" % (args.key, value, config.path))
    else:
        for key, (section, name, default, desc) in SETTINGS.items():
            value = config.values[key]
            if key == "token" and value:
                value = value[:5] + "... (hidden)"
            print("%-11s = %-36s ; %s" % (key, value, desc))


def cmd_ui(app):
    run_ui(app.db, app.settings, app.screen)


# =============================================================================
# 14. Command line definition (this is what --help prints)
# =============================================================================

DESCRIPTION = """\
Local-first command line client for moncycle.app v16 (menstrual cycle charts).

Your chart is stored in ONE Markdown file and your settings in ONE ini file.
The chart works offline; `sync` talks to the moncycle.app API when you want.

Start here:
  moncycle_app.py                     open the full screen chart (same as `ui`)
  moncycle_app.py edit --stamp red    record today from the command line
  moncycle_app.py chart               print the current cycle
  moncycle_app.py login && moncycle_app.py sync

Files (default folder %(dir)s):
  moncycle.ini   settings, login token (never the password or TOTP secret)
  moncycle.md    the chart database: cycles and days, readable and editable
A moncycle_app.ini and/or moncycle_app.md in the current directory are used
instead of these (handy for one chart per folder).

Settings come from the command line first, then from the ini file, then defaults.
Dates can be written 2026-03-10, today, yesterday, -3 (3 days ago), +1, 10/03
(day/month, or month/day when your account says so).
"""

EPILOG = """\
%(disclaimer)s

examples:
  moncycle_app.py ui
  moncycle_app.py chart --last 3
  moncycle_app.py edit yesterday --stamp green --sensation dry --temp 36.55
  moncycle_app.py cycle new today
  moncycle_app.py sync
  moncycle_app.py export pdf --cycle -1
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
    group.add_argument("--lang", choices=["en", "fr"], help="language of the chart (ini: lang)")
    group.add_argument("--order", choices=["account", "newest", "oldest"],
                       help="which days are listed first (ini: order)")
    group.add_argument("--no-curve", action="store_true", default=argparse.SUPPRESS,
                       help="do not draw the temperature curve")
    group.add_argument("--auto-sync", action="store_true", default=argparse.SUPPRESS,
                       help="sync automatically (ini: auto_sync)")
    return parser


def flag_pair(group, name, help_text, dest=None, no_name=None):
    """--name / --no-name, None when neither is given."""
    dest = dest or name.replace("-", "_")
    group.add_argument("--" + name, dest=dest, action="store_const", const=True, default=None,
                       help=help_text)
    group.add_argument("--" + (no_name or "no-" + name), dest=dest, action="store_const", const=False,
                       help=argparse.SUPPRESS)


def build_parser():
    common = common_options()
    fmt = argparse.RawDescriptionHelpFormatter
    parser = argparse.ArgumentParser(
        prog="moncycle_app.py", parents=[common], formatter_class=fmt,
        description=DESCRIPTION % {"dir": DEFAULT_DIR},
        epilog=EPILOG % {"disclaimer": textwrap.fill(DISCLAIMER, 78)})
    parser.add_argument("--version", action="version", version="moncycle_app.py " + VERSION)
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    def add(name, help_text, func, long_help=None, epilog=None, aliases=()):
        p = sub.add_parser(name, parents=[common], help=help_text, formatter_class=fmt,
                           description=long_help or help_text, epilog=epilog, aliases=list(aliases))
        p.set_defaults(func=func)
        return p

    def yes(p):
        p.add_argument("-y", "--yes", action="store_true", help="do not ask")

    # ---- the chart ---------------------------------------------------------
    add("ui", "full screen chart browser and editor", cmd_ui,
        "Full screen chart: move with the arrow keys, edit with one key.\n"
        "Press ? inside for the key list.")

    p = add("chart", "print a cycle chart (like the paper chart)", cmd_chart,
            "Print the chart of one or several cycles: date, cycle day, stamp, peak,\n"
            "count (+1 +2 +3 and the last day after a peak, counters), union,\n"
            "sensations/observations or FertilityCare notes, comment, temperature with\n"
            "its curve (and the thermal average line when your account shows it).\n"
            "Default: the current cycle.")
    p.add_argument("date", nargs="?", help="print the cycle that contains this date")
    p.add_argument("-c", "--cycle", type=int, metavar="N", help="cycle number; -1 is the latest")
    p.add_argument("-n", "--last", type=int, metavar="N", help="the last N cycles")
    p.add_argument("-a", "--all", action="store_true", default=argparse.SUPPRESS, help="all cycles")
    p.add_argument("--from", dest="date_from", metavar="DATE", help="custom range start")
    p.add_argument("--to", dest="date_to", metavar="DATE", help="custom range end (default today)")

    p = add("recap", "compact view: one line per cycle, one cell per day", cmd_recap)
    p.add_argument("-n", "--last", type=int, metavar="N", help="only the last N cycles")

    add("cycles", "list the cycles with their length, filling and peak day", cmd_cycles)

    p = add("cycle", "statistics, note, first day, deletion of one cycle", cmd_cycle,
            "cycle [REF]              statistics and days left to fill in\n"
            "cycle new DATE           start a cycle (--note TEXT)\n"
            "cycle note REF [TEXT]    read or write the note (\"\" removes it)\n"
            "cycle move REF DATE      move its first day\n"
            "cycle delete REF         delete the cycle (its days are kept)\n"
            "cycle fill REF           mark the days left of a finished cycle as not observed\n\n"
            "REF is a cycle number (-1 = the latest, the default) or a date in the cycle.\n"
            "Each cycle keeps its own method; the current one follows `account --method`.")
    p.add_argument("action", nargs="?", help="show (default), new, note, move, delete, fill")
    p.add_argument("values", nargs="*", metavar="REF", help="cycle, then what the action needs")
    p.add_argument("--note", help="note of the new cycle")
    yes(p)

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
            "  moncycle_app.py edit -3 --stamp none --comment \"\"\n"
            "  moncycle_app.py edit --fc \"VL B 10KL X1\" --arrow up\n"
            "  moncycle_app.py edit today --not-observed --repeat 3\n")
    p.add_argument("date", nargs="?", help="default: today")
    g = p.add_argument_group("common fields")
    g.add_argument("--stamp", metavar="COLOR", help="red, green, yellow, white or none")
    flag_pair(g, "baby", "baby picture on the stamp (--no-baby to remove)")
    flag_pair(g, "peak", "peak day (--no-peak to remove)")
    flag_pair(g, "union", "sexual union (--no-union to remove)")
    flag_pair(g, "first-day", "day 1 of a new cycle (--no-first-day to remove)")
    flag_pair(g, "not-observed", "day not observed (--no-not-observed to remove)")
    flag_pair(g, "paused", "charting paused from this day (--no-paused to remove)")
    g.add_argument("--temp", metavar="T", help="basal temperature in your unit, e.g. 36.55 or 97.9F")
    g.add_argument("--temp-time", metavar="HH:MM", help="time the temperature was taken")
    g.add_argument("--counter", metavar="N", help="start a counter shown for N days")
    g.add_argument("--comment", metavar="TEXT", help="free note, %d characters at most. %s" % (COMMENT_MAX, HEALTH_HINT))
    g.add_argument("--repeat", type=int, metavar="N",
                   help="then give the N previous days of the cycle the same content")
    yes(g)
    g = p.add_argument_group("cervical mucus method")
    g.add_argument("--sensation", action="append", metavar="LABEL",
                   help="what you feel; repeat for several; replaces the list (\"\" clears)")
    g.add_argument("--observation", action="append", metavar="LABEL",
                   help="what you see; repeat for several; replaces the list (\"\" clears)")
    g.add_argument("--other", action="append", metavar="LABEL", help="older unclassified labels")
    g = p.add_argument_group("FertilityCare method")
    g.add_argument("--fc", metavar="NOTE", help="the whole note, e.g. \"H\", \"VLB 10KL AD\", \"8KL X2 RAP\"")
    g.add_argument("--bleeding", metavar="CODES", help="VH H M L VL")
    flag_pair(g, "brown", "brown or black bleeding (B)")
    g.add_argument("--mucus-code", metavar="CODES", help="0 2 2W 4 6 8 10 10DL 10SL 10WL")
    g.add_argument("--observation-code", metavar="CODES", help="letters among B C G K P Y R L")
    g.add_argument("--number-code", metavar="CODES", help="X1 X2 X3 AD")
    g.add_argument("--pain", metavar="CODES", help="AP RAP LAP")
    g.add_argument("--arrow", metavar="DIR", help="up, down or right")

    p = add("clear", "delete everything recorded on one day", cmd_delete_day, aliases=["delete"])
    p.add_argument("date")
    yes(p)

    p = add("labels", "manage the sensation / observation labels", cmd_labels,
            "Labels are the words of the cervical mucus method (dry, sticky, stretchy...).\n"
            "Rename, change the type of, merge or delete one and every day that carries it\n"
            "follows. `to-comment` moves a label into the comments of its days.\n"
            "With no action, a terminal opens the label manager (also: L in `ui`).",
            "examples:\n"
            "  moncycle_app.py labels add \"clear and stretchy\" --type observation\n"
            "  moncycle_app.py labels rename sticky tacky\n"
            "  moncycle_app.py labels merge gluey sticky\n"
            "  moncycle_app.py labels to-comment cramps\n")
    p.add_argument("action", nargs="?",
                   choices=["manage", "list", "add", "rename", "type", "merge", "to-comment", "remove"],
                   help="default: manage (in a terminal) or list")
    p.add_argument("names", nargs="*", metavar="NAME", help="label name(s)")
    p.add_argument("-t", "--type", type=lambda t: parse_label_type(t) if t else None,
                   metavar="TYPE", help="sensation or observation (`list` also takes unclassified)")
    yes(p)

    # ---- the server ---------------------------------------------------------
    p = add("sync", "exchange days, cycles and labels with the server", cmd_sync,
            "Sends your unsent changes, then fetches what changed on the server since\n"
            "the last sync. Something changed on both sides is never overwritten: both\n"
            "versions are kept until you choose with `conflicts`.")
    p.add_argument("--push-only", action="store_true", help="only send your changes")
    p.add_argument("--pull-only", action="store_true", help="only fetch")
    p.add_argument("--full", action="store_true", help="fetch the whole timeline again")
    p.add_argument("--reset", action="store_true", help="delete the local copy and download it again")
    yes(p)

    p = add("conflicts", "choose between your version and the server's", cmd_conflicts,
            "Days and cycles changed both here and on the server.\n"
            "  conflicts                     choose one at a time (in a terminal)\n"
            "  conflicts list                show both versions\n"
            "  conflicts keep-mine DATE      send yours over the server's\n"
            "  conflicts keep-server --all   drop yours")
    p.add_argument("action", nargs="?", choices=["choose", "list", "keep-mine", "keep-server"])
    p.add_argument("dates", nargs="*", metavar="DATE")
    p.add_argument("--all", action="store_true", help="every one of them")

    add("status", "show files, login, counts and unsent changes", cmd_status)

    p = add("account", "show or change the account and display settings", cmd_account,
            "Without options: show the account. With options: change it here and on the\n"
            "server. The method and temperature apply to the current and later cycles;\n"
            "finished cycles keep theirs.")
    g = p.add_argument_group("tracking")
    g.add_argument("--method", choices=METHODS)
    flag_pair(g, "temperature", "track temperature (--no-temperature to stop)", dest="temperature_tracking")
    g = p.add_argument_group("profile")
    g.add_argument("--nickname")
    g.add_argument("--language", type=str.upper, choices=["EN", "FR", "ES", "DE", "IT", "PL", "PT"],
                   help="language of the e-mails")
    g.add_argument("--birth-year", type=int, metavar="YEAR")
    flag_pair(g, "research", "contribute anonymous data to research")
    g = p.add_argument_group("display (shared with the web app)")
    flag_pair(g, "newest-first", "today at the top", dest="timeline_ascending", no_name="oldest-first")
    flag_pair(g, "day-colors", "colour behind each day", dest="day_background_color")
    g.add_argument("--date-order", metavar="ORDER", choices=["DAY_FIRST", "MONTH_FIRST"],
                   type=lambda t: {"dmy": "DAY_FIRST", "mdy": "MONTH_FIRST"}.get(t.lower(), t.upper()),
                   help="DAY_FIRST (dmy) or MONTH_FIRST (mdy)")
    g.add_argument("--unit", dest="temperature_unit", type=str.upper, choices=["C", "F"],
                   help="temperature unit")
    flag_pair(g, "thermal-average", "thermal average line on the temperature curve")
    g.add_argument("--reset-display", action="store_true", help="back to the default display")
    g = p.add_argument_group("cycles by e-mail")
    flag_pair(g, "mail-export", "mail each finished cycle", dest="auto_mail_export")
    g.add_argument("--notification-emails", metavar="LIST",
                   help="other addresses, separated by ; (\"\" for none; asks your password)")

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
    p.add_argument("--public", action="store_true", help="shared computer: the sign-in lasts 2 hours")
    p.add_argument("--demo", nargs="?", const="en", choices=["en", "fr"],
                   help="try the public demo account")

    add("logout", "revoke the token on the server and forget it locally", cmd_logout)

    p = add("register", "create an account", cmd_register)
    p.add_argument("--email")
    p = add("recover", "lost password: get a link by e-mail", cmd_recover)
    p.add_argument("--email")
    p = add("verify", "use a link received by e-mail", cmd_verify,
            "Paste the link of the e-mail (between quotes) to confirm an account, set a\n"
            "new password or confirm a new login address.")
    p.add_argument("link", nargs="?", help="the link, or its token")
    p.add_argument("--purpose", choices=["accountCreation", "resetPassword", "changeEmail"])

    p = add("password", "change your password", cmd_password)
    p.add_argument("--sign-out-others", action="store_true", help="sign out every other device")
    p = add("email", "change your login address", cmd_email)
    p.add_argument("address")
    p = add("totp", "two-factor authentication", cmd_totp)
    p.add_argument("action", nargs="?", choices=["status", "enable", "disable"], default="status")
    p.add_argument("--qr", metavar="FILE.svg", help="`enable`: also write the QR code to this file")

    p = add("tokens", "signed-in devices and access tokens", cmd_tokens,
            "tokens                    list the sign-ins and tokens\n"
            "tokens revoke ID          sign one out\n"
            "tokens revoke-others      sign every other one out\n"
            "tokens create             make a token for another app (shown once)")
    p.add_argument("action", nargs="?", choices=["list", "revoke", "revoke-others", "create"], default="list")
    p.add_argument("prefix", nargs="?", metavar="ID")
    p.add_argument("--name", help="`create`: name of the token")
    p.add_argument("--scope", choices=["readOnly", "readWrite"], help="`create` (default readOnly)")
    p.add_argument("--days", type=int, default=30, help="`create`: 30 (default), 90 or 365")
    yes(p)

    add("delete-account", "delete your account on the server", cmd_delete_account)

    p = add("export", "download PDF, CSV or NFP files made by the server", cmd_export,
            "pdf, csv, nfp: the current cycle, or --cycle N, or --from/--to, or --all.\n"
            "all-data: everything the server holds about you, as CSV.")
    p.add_argument("kind", choices=["pdf", "csv", "nfp", "all-data"])
    p.add_argument("-c", "--cycle", metavar="REF", help="cycle number or a date in it")
    p.add_argument("--from", dest="date_from", metavar="DATE")
    p.add_argument("--to", dest="date_to", metavar="DATE")
    p.add_argument("--all", action="store_true", help="from the oldest day")
    p.add_argument("--anonymous", action="store_true", help="PDF and NFP without your nickname")
    p.add_argument("-o", "--output", metavar="PATH", help="file or folder to write")
    p.add_argument("--force", action="store_true", help="replace an existing file")

    p = add("import", "import an NFP file (JSON)", cmd_import,
            "The file is checked first and you are asked before anything is written.")
    p.add_argument("file")
    p.add_argument("--check", action="store_true", help="only check, write nothing")
    p.add_argument("--override", action="store_true", help="replace the days you have already")
    yes(p)

    add("server", "ask the server who it is (version, maintenance, limits)", cmd_server)
    p = add("news", "important information and news", cmd_news)
    p.add_argument("--dismiss", action="store_true", help="hide the important message until it changes")
    add("about", "version, account number, terms, contact", cmd_about)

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
            if not (sys.stdin.isatty() and sys.stdout.isatty()):
                parser.print_help()
                return 0
            args.func = cmd_ui
        args.func(App(args))
        return 0
    except CliError as err:
        print("error: %s" % err, file=sys.stderr)
        return 2
    except ApiError as err:
        print("error: %s" % err.message, file=sys.stderr)
        if err.code in ERROR_HINTS:
            print(ERROR_HINTS[err.code], file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print()
        return 130
    except BrokenPipeError:
        return 0
    except OSError as err:
        print("error: %s" % err, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
