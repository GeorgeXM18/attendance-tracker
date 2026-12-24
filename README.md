# Attendance Tracker

A web app that replaces paper attendance sheets in a factory. Supervisors and
workers record attendance per department and pay period, the result exports to
an Excel sheet laid out like the original paper form, and attendance can be
checked against a fingerprint machine. The UI is Arabic (right-to-left).

It runs two ways: as a single-PC desktop window, or on a LAN server for several
users with different roles.

> The company name and all employee data in this repository are placeholders.
> `device_names.json` and `buses.json` contain sample names only.

## Features

- **Period-based entry** - biweekly (e.g. technicians, drivers) or monthly
  departments. The day grid is split into stacked blocks (2 for periods under
  20 days, 3 for a full month) so a whole month fits without horizontal scrolling.
- **Day statuses** - attendance, absence, annual/sick/other leave, mission,
  overtime hours, with different allowed choices on Friday/Saturday.
  Per-employee deduction, incentive, transport and notes for each period.
- **Excel in and out**
  - Export a period to an A4-printable sheet in the paper layout.
  - Download a blank fillable template (dropdown validation on every cell),
    let workers fill it in, and import it back. A hidden sheet identifies
    the type, dates and employee order, so the file is self-describing.
  - Import is read-only until you press Save, and rejects bad cells with the
    exact location instead of silently dropping data.
  - Formula-injection safe: notes starting with `=`, `+`, `-` or `@` are
    written as plain text.
- **Fingerprint review** - import the machine's monthly log (Excel/RTF) or pull
  punches directly from a ZKTeco device (`pyzk`), match machine names to
  employees (saved for next time), and flag "written present but no punch",
  "punch-out only" and contradictions. An admin can confirm a flagged day.
- **Roles and approval workflow** - worker, supervisor, general supervisor,
  manager and accounts, per department. A record moves
  worker -> supervisor -> general supervisor -> manager and only approved
  records reach accounts, who see approved data only. Approved records are locked.
- **Reports** - per-employee summaries, payroll-style report, bus-route
  rosters, print-ready exports.
- **Operations** - SQLite in WAL mode, automatic daily backups, login rate
  limiting, nightly device pull, Docker deployment.

## Tech stack

Python 3.13, Flask, SQLite, openpyxl / xlrd, waitress, pyzk, pywebview
(desktop window), Docker. Front end is plain HTML/CSS/vanilla JavaScript.

## Run it

```bash
pip install -r requirements.txt
python serve.py          # http://localhost:5000
```

On first start the app asks you to create the **manager** account. Data is
stored in a local SQLite file (`attendance.db`), created automatically.

Single-PC desktop window (Windows):

```bash
pip install -r requirements-desktop.txt
python desktop_app.py
```

Docker (LAN server):

```bash
docker compose up -d --build     # http://<host>:5000
```

The database lives in a Docker volume; backups are written to `./backups`.
Environment variables: `PORT`, `ATTENDANCE_DATA_DIR`, `ATTENDANCE_BACKUP_DIR`,
`KEEP_BACKUPS`, `TZ`.

## Project layout

| File | Purpose |
|---|---|
| `app.py` | Flask routes / REST API |
| `db.py` | SQLite schema, migrations, seed loading |
| `auth.py` | Login, sessions, roles and permissions |
| `workflow.py` | Approval workflow (submit / return / approve) |
| `export.py`, `importer.py`, `sheet_fill.py` | Excel export, fillable template, validated import |
| `report_export.py`, `payroll.py` | Reports and payroll calculations |
| `scan_check.py`, `scanner_import.py`, `device_sync.py` | Fingerprint log import, name matching, device pull |
| `serve.py` | Production entry point (waitress, backups, nightly device sync) |
| `desktop_app.py` | Single-PC desktop window (pywebview) |
| `templates/`, `static/` | Arabic RTL UI |

## Notes

- `device_names.json` / `buses.json` are loaded once on first start to seed the
  database; after that everything is edited in the app.
- The data-protecting rules (strict import validation, no overlapping periods
  for the same department, locked approved records) are enforced server-side.
