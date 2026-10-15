# moncycle_app.py

A **local-first command line client for [moncycle.app](https://www.moncycle.app)**: record your
daily observations, read your chart as a table in the terminal, and synchronise with the
moncycle.app API when you want to.

* One Python file, **standard library only**, Python 3.6 or newer (Linux, macOS, Windows).
* Works **offline**. Nothing is sent anywhere until you run `sync`.
* Exactly **two files** hold everything: a Markdown chart database and an ini settings file.

```
moncycle_app.py            # opens the full screen chart (same as `moncycle_app.py ui`)
```

## Quick start

```bash
python3 moncycle_app.py edit --first-day --stamp red     # today is day 1 of a new cycle, red stamp
python3 moncycle_app.py edit yesterday --sensation dry --temp 36.55
python3 moncycle_app.py chart                            # print the current cycle
python3 moncycle_app.py ui                               # browse and edit full screen

python3 moncycle_app.py login                            # email + password (+ 2FA code / captcha if asked)
python3 moncycle_app.py sync                             # send my changes, fetch the others
```

An account is created on the web app (sign-up needs a captcha and an e-mail link); this client
signs in to an existing one. You can use it fully without any account.

## The chart

`chart` prints the same columns as the paper chart (see `res/*.pdf`): date, cycle day, stamp
(coloured block, `☺` = baby), peak (`▲`, followed by the counter `+1 +2 +3`), union (`❤`),
sensations / observations (or the FertilityCare codes), comment, temperature and a small
temperature curve. `?` is a day not observed. Day 1 of a cycle is highlighted, Sundays are bold.

```
chart                 current cycle           chart 2026-03-10   cycle holding that date
chart -c 2            cycle number 2          chart -c -1        latest cycle
chart -n 3            last three cycles       chart -a           everything
chart --from -30      custom range            cycles             one line per cycle
```

Colours turn off automatically when the output is not a terminal (or with `NO_COLOR`,
`--color never`). `--ascii` replaces the unicode symbols, `--lang fr` gives French headers
(`TAMPON`, `PIC`, `COMPTEUR`...). The counter semantics are an interpretation of the sample PDF:
`+1..+3` on the three days after a peak day, and `counterStart: N` shows `+1..+N` beginning on the
day itself.

### Full screen mode (`ui`)

| Key | Action | Key | Action |
|---|---|---|---|
| `↑` `↓` / `k` `j` | previous / next day | `e` / Enter | edit the whole day (form) |
| `←` `→` / `[` `]` | previous / next cycle | `1` `2` `3` `4` / `0` | stamp red, green, yellow, white / none |
| PgUp / PgDn | one week | `p` `u` `f` `b` `o` `n` | toggle peak, union, first day, baby, not observed, pregnancy |
| `t` / `g` | today / go to a date | `m` `c` `s` `v` | temperature, comment, sensations, observations |
| `S` | sync now | `x` | clear the day |
| `?` | help | `q` | quit |

Every change is written to the database file immediately. Without raw key support (piped
input), the same keys can be typed as lines (`up`, `down`, `e`, ...).

### Editing from the command line

`edit [DATE]` takes the fields as options and leaves the others untouched; with no option in a
terminal it opens a step by step form (Enter keeps a value, `-` clears it).

```bash
moncycle_app.py edit --stamp green --baby --sensation dry --sensation sticky --temp 36.6
moncycle_app.py edit 10/03 --peak --union --comment "stretchy"
moncycle_app.py edit -3 --stamp none --comment ""        # 3 days ago
moncycle_app.py clear yesterday --yes
moncycle_app.py show 2026-03-10
```

Dates: `2026-03-10`, `today`, `yesterday`, `tomorrow`, `-3`, `+1`, `10/03`, `10/03/2026`.
FertilityCare accounts use `--bleeding --mucus-code --observation-code --number-code --pain --arrow`.

## Files

By default both live in `~/.moncycle_app/`. Pass `--config FILE` to use another settings file, and
`--db FILE` (or `db =` in the ini file) for another chart database; the default database is
`moncycle.md` next to the ini file. Settings are resolved as **command line > ini file > default**.

### `moncycle.ini` (settings)

Created by `login` or `config set`; everything is optional. The **password and the TOTP secret are
never stored**; the login token is, so the file is created with mode `600`.

```ini
[server]
url = https://tableau.moncycle.app/api/v2
timeout = 20
[account]
email = marie@example.org
token = abc...            ; written by `login`
token_name = moncycle_app.py
[files]
db =                      ; empty = moncycle.md next to this file
[sync]
auto_sync = no            ; yes = sync when `ui` starts/ends and after `edit`
[display]
color = auto              ; auto | always | never
unicode = auto            ; auto | yes | no
lang = en                 ; en | fr
temperature_curve = yes
```

`moncycle_app.py config` lists the settings, `config set KEY VALUE` changes one, `config path`
prints the location.

### `moncycle.md` (chart database)

A Markdown file: a few facts about the account, then **one table per cycle**, one row per day.
Only days with content are stored. You can read it anywhere and edit it by hand.

```markdown
- method: cervicalMucus
- temperature_tracking: yes
- last_sync: 2026-10-15T18:06:10Z

## Cycle 1 - from 2026-08-26 (4 recorded days)

| Date       | Day | Stamp | Peak | Union | Temp  | Sensations | Observations | Comment | More                            |
| ---------- | --- | ----- | ---- | ----- | ----- | ---------- | ------------ | ------- | ------------------------------- |
| 2026-08-26 | 1   | Red   |      |       |       |            |              |         | first; written=2026-08-26T07:00:00Z |
| 2026-08-30 | 5   | Green |      |       | 36.55 | sec        |              |         | baby; counter=3; pending        |
```

* `Stamp`: Red, Green, Yellow, White. `Peak`, `Union`: `yes` or empty. Labels are separated by commas.
* `More` holds the other fields, separated by `;`: `first` (day 1 of a cycle, the only thing that
  defines cycles), `baby`, `not_observed`, `pregnancy`, `counter=N`, `temp_time=hh:mm:ss`,
  `other=a,b` (labels without a type), FertilityCare codes (`bleeding=`, `mucus_code=`,
  `observation_code=`, `number=`, `pain=`, `arrow=`), `written=` (when the day was last
  changed, UTC) and `pending`.
* `pending` = not sent to the server yet. To send a day you edited by hand, add `pending` to its row.
* `Day` and the cycle headings are computed; the program rewrites them on every save.
* Use `\|`, `\,`, `\;` and `\\` for those characters inside a cell (the program does it for you).
* The file is rewritten through `moncycle.md.tmp` and renamed, so a crash cannot truncate it.

## Synchronisation

`sync` follows the loop of the API guide:

1. your **pending days** are sent (`POST /day/{date}`, the whole day; an emptied day is `DELETE`d);
   if the server holds a newer version (`409 stale_write`) yours is dropped and theirs kept;
2. the account settings are read (`method`, `temperatureTracking`, nickname);
3. the days changed since the last sync are fetched (`GET /timeline_sync`) and replace the local ones,
   except days you changed meanwhile; the returned cursor is kept in the `last_sync` line.

`sync --push-only`, `--pull-only` and `--full` (re-read the whole timeline) are available. A database
that belongs to another account is refused rather than mixed. Offline problems keep your changes
pending; nothing is lost.

`login` asks for the password without echo, handles the two-factor code and the captcha (the
picture is saved to a temporary file, shown by path and deleted right after), and stores only the
token. `logout` revokes it. `account --method fertilityCare --no-temperature` changes the
account settings, `server` shows the server version and maintenance state, `status` summarises
files, login and unsent changes.

## Limits

* The token is sent both as `Authorization: Bearer` and as the `MONCYCLEAPP_TOKEN` cookie, because some
  Apache setups drop the `Authorization` header (the API accepts either).
* No sign-up, import/export or token management commands (use the web app for these).
* Label objects (`/description`) are not managed separately; labels are just text on days and the
  server creates/links them. Renames made elsewhere reach you through the changed days.
* The API cannot store a *white stamp without baby*; it reads back as no stamp.
