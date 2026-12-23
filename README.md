# moncycle_app.py

A **local-first command line client for [moncycle.app](https://www.moncycle.app)**: record your
daily observations, read your chart as a table in the terminal, and synchronise with your account
when you want to. For **moncycle.app v16** (API v3; versions 16 and 17 are accepted).

* One Python file, **standard library only**, Python 3.6 or newer (Linux, macOS, Windows).
* Works **offline**. Your chart goes nowhere until you sign in and `sync`.
* **Two files** hold everything: a Markdown chart database and an ini settings file.

```
moncycle_app.py            # opens the full screen chart (same as `moncycle_app.py ui`)
```

![screenshot](./screenshot.png)

It's a suuccesful PoC : Claude Code created the first version only from the Open API specification and a PDF export. Use it at your own risk !

## Quick start

```bash
python3 moncycle_app.py cycle new today                  # today is day 1 of a cycle
python3 moncycle_app.py edit --stamp red
python3 moncycle_app.py edit yesterday --sensation dry --temp 36.55
python3 moncycle_app.py chart                            # print the current cycle
python3 moncycle_app.py ui                               # browse and edit full screen

python3 moncycle_app.py register                         # no account yet? (or `login --demo`)
python3 moncycle_app.py login                            # email + password (+ 2FA code / captcha if asked)
python3 moncycle_app.py sync                             # send my changes, fetch the others
```

You can use it fully without any account. `COMMAND --help` documents every command.

### Coming from version 1

moncycle.app v16 replaced the API v2 that version 1 used with v3. Nothing needs to be done:

* an `.../api/v2` address in your ini file is read as `.../api/v3`;
* your database is rewritten in the new layout the first time you run the program, and the old
  file is kept next to it as `moncycle_app.md.v1.bak` (or `moncycle.md.v1.bak`);
* old FertilityCare codes are converted the way the server converts them;
* the first `sync` reads the whole account again.

Check `chart --all` before deleting the backup.

## The chart

`chart` prints the columns of the paper chart (see `res/*.pdf`): date, cycle day, stamp (coloured
block, `☺` = baby), peak (`▲`), count (`+1 +2 +3` and the last day after a peak, and counters),
union (`❤`), sensations / observations (or the FertilityCare note), comment, temperature with a
small curve, and the thermal average line if your account shows it.

```
chart                 current cycle           chart 2026-03-10   cycle holding that date
chart -c 2            cycle number 2          chart -c -1        latest cycle
chart -n 3            last three cycles       chart -a           everything
chart --from -30      custom range            recap              one line per cycle, one cell per day
cycles                list of the cycles      cycle              statistics of the current one
```

A day to fill in shows `?`, a day not observed `✕`, a charting pause `‖`. In the left margin,
`•` marks a day not sent yet and `!` a day waiting for your choice (see Conflicts).

Date format, temperature unit (°C or °F), listing order, day colours and the thermal average line
come from your account and are shared with the web app (`account`, below). `--order newest|oldest`
overrides the order on this computer. Colours turn off when the output is not a terminal (or with
`NO_COLOR`, `--color never`), `--ascii` replaces the unicode symbols, `--lang fr` gives French
headers.

### Full screen mode (`ui`)

| Key | Action | Key | Action |
|---|---|---|---|
| `↑` `↓` / `k` `j` | previous / next day | `e` / Enter | edit the whole day (form) |
| `←` `→` / `[` `]` | previous / next cycle | `1` `2` `3` `4` / `0` | stamp red, green, yellow, white / none |
| PgUp / PgDn | one week | `p` `u` `b` `o` | peak, union, baby, not observed |
| `t` / `g` | today / go to a date | `n` | pause charting from this day |
| `f` | start / remove a cycle here | `m` `c` `s` `v` | temperature, comment, sensations, observations |
| `C` | cycle: note, move, delete, fill, export | `w` `a` | FertilityCare note, arrow |
| `V` | compact view | `r` | repeat this day on the previous days |
| `L` | labels | `x` | delete the day |
| `S` | sync now | `!` | choose between two versions |
| `?` | help | `q` | quit |

Every change is written to the database file immediately. Without raw key support (piped
input), the same keys can be typed as lines (`up`, `down`, `e`, ...).

## Days

`edit [DATE]` changes the fields you name and leaves the others alone; with no option in a
terminal it asks them one by one (Enter keeps a value, `-` clears it).

```bash
moncycle_app.py edit --stamp green --baby --sensation dry --sensation sticky --temp 36.6
moncycle_app.py edit 10/03 --peak --union --comment "stretchy"
moncycle_app.py edit -3 --stamp none --comment ""        # 3 days ago
moncycle_app.py edit --not-observed --repeat 3           # today and the 3 days before
moncycle_app.py show 2026-03-10
moncycle_app.py clear yesterday --yes                    # delete the day
```

* Dates: `2026-03-10`, `today`, `yesterday`, `tomorrow`, `-3`, `+1`, `10/03`, `10/03/2026`
  (day/month, or month/day when your account says so).
* Temperatures are typed in your unit; `36.55C` or `97.9F` forces one.
* `--counter N` starts a counter shown for N days; `--paused` pauses charting from that day.
* Comments are limited to 512 characters. Do not put health information (medication, illnesses)
  in comments or cycle notes.

With the **FertilityCare** method, `--fc` takes the note as you would write it, and only accepts
valid codes. The separate options (`--bleeding`, `--brown`, `--mucus-code`,
`--observation-code`, `--number-code`, `--pain`) work too.

```bash
moncycle_app.py edit --fc "VL B 10KL X1" --arrow up
```

## Cycles

A cycle starts where you say it does and runs until the next one. Each keeps its own method and
temperature setting; changing them in the account applies to the current and later cycles only.

```bash
moncycle_app.py cycle new today --note "Travelled"
moncycle_app.py cycle                      # current cycle: statistics, days left to fill in
moncycle_app.py cycle 3                    # cycle number 3 (-1 = the latest; a date works too)
moncycle_app.py cycle note 3 "Back home"   # "" removes the note
moncycle_app.py cycle move 3 2026-03-12    # move its first day
moncycle_app.py cycle fill 3               # mark what is left of a finished cycle as not observed
moncycle_app.py cycle delete 3             # its days are kept
```

`edit --first-day` / `--no-first-day` also starts or removes a cycle.

## Labels (sensations and observations)

With the cervical mucus method, the words you write (`dry`, `sticky`, `clear and stretchy`...) are
**labels**, shared by all days. Every day that carries a label follows what you do to it.

```bash
moncycle_app.py labels                                  # full screen manager (list in a script)
moncycle_app.py labels list --type observation
moncycle_app.py labels add "clear and stretchy" --type observation
moncycle_app.py labels rename sticky tacky              # renamed on every day
moncycle_app.py labels type tacky --type sensation      # sensation | observation
moncycle_app.py labels merge gluey tacky                # gluey becomes tacky everywhere
moncycle_app.py labels to-comment cramps                # moved into the comments, label deleted
moncycle_app.py labels remove tacky --yes               # taken off every day
```

In the manager (`labels`, or `L` in `ui`): `↑` `↓` move, `a` add, `r` / Enter rename,
`s` `o` make it a sensation / observation, `M` merge, `C` move into comments, `d` delete,
`S` sync, `q` back.

Names are unique and case-sensitive (`Dry` and `dry` are two labels). Labels you only used in
`edit` show up in the list by themselves. `merge` and `to-comment` synchronise before and after
when you are signed in; the other changes wait for the next `sync`.

## Synchronisation

`sync` sends your label, cycle and day changes, then fetches what changed on the server (days,
cycles, labels, account settings) since the last time.

```
sync                  send, then fetch
sync --push-only      only send
sync --pull-only      only fetch
sync --full           fetch the whole timeline again
sync --reset          drop the local copy and download it again (old one kept as .bak; asks first)
status                files, login, counts, what is not sent yet
```

With `auto_sync = yes` (or `--auto-sync`), this also happens when `ui` starts and ends and after
`edit`, `clear`, `cycle` and `labels` changes. Offline, your changes simply stay pending. A
database that belongs to another account is refused rather than mixed. A server that is older
than v16, newer than v17 or in maintenance is sent nothing.

### Conflicts

When a day or a cycle was changed both here and elsewhere (web app, phone), neither version is
thrown away: both are kept until you choose. Identical changes settle themselves.

```bash
moncycle_app.py conflicts                     # choose one at a time (`!` in `ui`)
moncycle_app.py conflicts list                # show both versions
moncycle_app.py conflicts keep-mine DATE      # yours is sent by the next sync
moncycle_app.py conflicts keep-server --all   # drop yours
```

## Account

### Signing in

```bash
moncycle_app.py register                      # create an account (captcha + e-mail link)
moncycle_app.py verify "https://...link..."   # confirm with the link of the e-mail
moncycle_app.py login                         # --public for a shared computer (2 hours)
moncycle_app.py login --demo                  # the public demo account (en or fr)
moncycle_app.py logout                        # revoke the token and forget it
moncycle_app.py recover                       # lost password, then `verify` with the link
moncycle_app.py password --sign-out-others
moncycle_app.py email new@example.org         # confirmed by a link, then `verify`
moncycle_app.py totp enable --qr qr.svg       # two-factor authentication; delete qr.svg after
moncycle_app.py totp disable
moncycle_app.py tokens                        # signed-in devices and tokens
moncycle_app.py tokens revoke ID              # or revoke-others
moncycle_app.py tokens create --name phone --days 90    # read-only unless --scope readWrite
moncycle_app.py delete-account                # for good; `export all-data` first
```

Passwords are asked without echo. The captcha picture is saved to a temporary file, shown by
path and deleted right after. Only this program's login token is stored.

### Settings shared with the web app

`account` without options shows them; with options it changes them here and on the server
(offline, the change is sent by the next `sync`).

```
--method cervicalMucus|fertilityCare      --temperature | --no-temperature
--nickname NAME                           --language EN|FR|ES|DE|IT|PL|PT    (e-mails)
--birth-year YEAR                         --research | --no-research
--newest-first | --oldest-first           --day-colors | --no-day-colors
--date-order dmy|mdy                      --unit C|F
--thermal-average | --no-thermal-average  --reset-display
--mail-export | --no-mail-export          --notification-emails "a@x.org;b@y.org"
```

## Export and import

The files are made by the server, so these need a sign-in and hold what has been synchronised.

```bash
moncycle_app.py export pdf                      # current cycle
moncycle_app.py export pdf --cycle 3 --anonymous
moncycle_app.py export csv --from 2026-01-01 --to 2026-03-31
moncycle_app.py export nfp --all -o backups/
moncycle_app.py export all-data                 # everything the server holds about you

moncycle_app.py import file.nfp --check         # only check
moncycle_app.py import file.nfp                 # check, ask, write; --override replaces days
```

## Other commands

`news` shows important information and news (`--dismiss` hides the message), `server` shows the
server version, state and limits, `about` the version, account number, terms and contact,
`config` the ini settings.

moncycle.app is an independent app. It is not affiliated with any organisation that teaches a
method, and none has approved it.

## Files

Both are looked up in this order:

1. `--config FILE` / `--db FILE` on the command line;
2. **`moncycle_app.ini` and `moncycle_app.md` in the current directory**, when they exist. This gives
   one chart per folder; a `moncycle_app.ini` without a `.md` uses `moncycle_app.md` next to it;
3. otherwise `~/.moncycle_app/moncycle.ini` and `~/.moncycle_app/moncycle.md`.

`db =` in the ini file picks another database (a `moncycle_app.md` in the current directory still
wins). Settings are resolved as **command line > ini file > default**.

`moncycle_app.example.ini` in this repository is a commented template: copy it to
`moncycle_app.ini` for a quick set-up. Keep your real files and their backups out of version
control: they hold your token and your health data.

### `moncycle.ini` (settings)

Created by `login` or `config set`; everything is optional. The **password and the TOTP secret are
never stored**; the login token is, so the file is created with mode `600`.

```ini
[server]
url = https://tableau.moncycle.app/api/v3
timeout = 20
[account]
email = marie@example.org
; written by `login`
token = abc...
token_name = moncycle_app.py
[files]
; empty = moncycle.md next to this file
db =
[sync]
auto_sync = no
[display]
; auto | always | never
color = auto
; auto | yes | no
unicode = auto
; en | fr
lang = en
temperature_curve = yes
; account | newest | oldest
order = account
; written by `news --dismiss`
dismissed_message =
```

`moncycle_app.py config` lists the settings, `config set KEY VALUE` changes one, `config path`
prints the location.

### `moncycle.md` (chart database)

A Markdown file: a few facts about the account, the list of cycles, then **one table per cycle**,
one row per day. Only days with content are stored. You can read it anywhere and edit it by hand.
An extract:

```markdown
- method: cervicalMucus
- temperature_tracking: yes
- temperature_unit: C

## Cycles

| Start      | Method        | Temp | Id  | Rev | Pending | Written              | Note      |
| ---------- | ------------- | ---- | --- | --- | ------- | -------------------- | --------- |
| 2026-08-26 | cervicalMucus | yes  |     |     | new     | 2026-09-08T19:02:11Z | Travelled |

## Cycle 1 - from 2026-08-26 (2 recorded days)

| Date       | Day | Stamp | Peak | Union | Temp  | Sensations | Observations | Comment | More               |
| ---------- | --- | ----- | ---- | ----- | ----- | ---------- | ------------ | ------- | ------------------ |
| 2026-08-26 | 1   | Red   |      |       |       |            |              |         | pending            |
| 2026-08-29 | 4   | Green |      |       | 36.55 | dry        |              |         | counter=3; pending |
```

* `Stamp`: Red, Green, Yellow, White. `Peak`, `Union`: `yes` or empty. Labels are separated by commas.
* `Temp` is always in Celsius, whatever unit you display.
* `More` holds the other fields, separated by `;`: `baby`, `not_observed`, `paused`, `counter=N`,
  `temp_time=hh:mm:ss`, `arrow=Up`, `fc=VLB 10KL AD` (FertilityCare note), `other=a,b` (labels
  without a type), `written=` (last change, UTC), `rev=N` (server version) and `pending`.
* `pending` = not sent to the server yet. To send a day you edited by hand, add `pending` to its
  row (leave `rev=` as it is). For a cycle, put `new`, `delete` or `edit:comment` in its
  `Pending` column.
* `Day` and the cycle headings are computed; the program rewrites them on every save.
* Use `\|`, `\,`, `\;` and `\\` for those characters inside a cell (the program does it for you).
* Further tables may follow: `## Labels` (edit with `labels`, not by hand), `## Cleared days`
  and `## To choose` (the server's version of a conflict).
* The file is rewritten through a `.tmp` file and renamed, so a crash cannot truncate it.

## Limits

* Export, import and account management are done by the server, so they need a connection.
* A *white stamp without baby* cannot be stored by the server; it reads back as no stamp.

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
