# Notes for agents working on this repository

## What this is
`moncycle_app.py`: a single-file, stdlib-only (Python 3.6+) local-first CLI client for moncycle.app
v16 (API v3; `SERVER_VERSIONS` lists what it accepts). Docs for users: `README.md`.
API contract: `res/moncycle_app_open_api.yaml`, a copy of the server's
`www_data/api/moncycle_app_open_api.yaml` (the only source of truth for the API: do **not** use the
online docs, they are inaccurate while the app is in heavy development). The web app is the
reference for what a feature does and how it is worded.
`res/*.pdf` is a sample paper chart that the `chart` rendering imitates.

## Hard constraints from the owner
* One program file `moncycle_app.py`, readable code, widely compatible Python 3 (no walrus, no
  `dataclasses`, no `fromisoformat`, no 3.9+ argparse features).
* Files: `moncycle_app.ini`/`.md` in the cwd override `~/.moncycle_app/` (`find_config`, `Settings.db_path`).
  `moncycle_app.example.ini` is the template (never name a real ini in the repo root: it would be picked up).
* Persistent state = exactly two files: the Markdown DB (all days, grouped by cycle, human
  readable) and the ini settings (token allowed; **never** the password or TOTP secret).
  Sync cursor and account facts therefore live in the DB header, not in extra files.
  (`.v1.bak`, `.bak` and `.tmp` copies of the DB are safety copies, not state.)
* Settings come from the command line or the ini file. Everything documented in `--help` and README.

## Design
* Day = dict with the API field names (`new_day`, `normalize_day`, `day_to_wire`) plus local
  `pending`. `revision`: 0 = the server has no row, None = unknown.
* Cycles are objects of their own (`Database.cycles`, `pending` = "", new, edit, delete), as in
  API v3. Days no longer say they start a cycle.
* `Database.load/save` is the only code that knows the Markdown layout. It still reads the
  version 1 layout and keeps the old file as `.v1.bak`.
* `Sync` (entry point `sync_database`): settings, labels, cycles, days (with `If-Match`), then
  pull. A 412 keeps both versions (`day_conflicts`, `cycle_conflicts`): **never pick a side**.
* `Database.commit_day` is how a local change to a day is stored.
* `render_segment` builds the chart rows; `chart` and `ui` share it.
* The FertilityCare notation is a port of the web app's `fc_notation.js`.
* Global options are on every subparser (`common_options`, `argument_default=SUPPRESS` so a value
  given before the command is not overwritten by a default).

## Testing
No test suite. Manual check: use a throw-away `--config /tmp/x/c.ini`, create days with `edit`,
look at `chart`, `cat` the .md, re-run `edit` to confirm load/save round-trips.
For sync and account commands, start the server repository's throw-away test server
(`tests/run.sh --keep <test name>`, needs Docker), point `--server` at it, and remove the
container afterwards. Its `/_test/...` routes create accounts and give e-mail and 2FA codes.
Never test against a real account.
