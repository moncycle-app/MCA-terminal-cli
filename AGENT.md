# Notes for agents working on this repository

## What this is
`moncycle_app.py`: a single-file, stdlib-only (Python 3.6+) local-first CLI client for moncycle.app.
Docs for users: `README.md`. API contract: `res/moncycle_app_open_api.yaml` (the only source of
truth: do **not** use the online docs, they are inaccurate while the app is in heavy development).
`res/*.pdf` is a sample paper chart that the `chart` rendering imitates.

## Hard constraints from the owner
* One program file `moncycle_app.py`, readable code, widely compatible Python 3 (no walrus, no
  `dataclasses`, no `fromisoformat`, no 3.9+ argparse features).
* Files: `moncycle_app.ini`/`.md` in the cwd override `~/.moncycle_app/` (`find_config`, `Settings.db_path`).
  `moncycle_app.example.ini` is the template (never name a real ini in the repo root: it would be picked up).
* Labels: `Database.labels` registry + `label_*` methods rewrite days; `push_labels`/`merge_labels` sync them.
* Persistent state = exactly two files: the Markdown DB (all days, grouped by cycle, human
  readable) and the ini settings (token allowed; **never** the password or TOTP secret).
  Sync cursor and account facts therefore live in the DB header, not in extra files.
* Settings come from the command line or the ini file. Everything documented in `--help` and README.

## Design
* Day = dict with the API field names (`new_day`, `normalize_day`, `day_to_wire`) plus local
  `pending`. A cycle is derived from `cycleFirstDay` flags, never stored.
* `Database.load/save` is the only code that knows the Markdown layout.
* `sync_database` implements the guide's loop (push pending, GET /account, GET /timeline_sync).
* `render_segment` builds the chart rows; `chart` and `ui` share it.
* Global options are on every subparser (`common_options`, `argument_default=SUPPRESS` so a value
  given before the command is not overwritten by a default).

## Testing
No test suite. Manual check: use a throw-away `--config /tmp/x/c.ini`, create days with `edit`,
look at `chart`, `cat` the .md, re-run `edit` to confirm load/save round-trips. For sync, run a
tiny fake server (`http.server`) implementing /token, /account, /timeline_sync, /day/{date}.
