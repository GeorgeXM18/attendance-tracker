import os
import re
import sqlite3
from pathlib import Path

# On the server (Docker) this points at the persistent volume, so rebuilding
# the container for an update never touches the data.
DATA_DIR = Path(os.environ.get("ATTENDANCE_DATA_DIR") or Path(__file__).parent)
DB_PATH = DATA_DIR / "attendance.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS logbook_types (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    period_kind TEXT NOT NULL CHECK(period_kind IN ('biweekly','monthly')),
    sort_order INTEGER NOT NULL DEFAULT 0,
    group_name TEXT NOT NULL DEFAULT ''  -- e.g. المهندسين: only groups sections for picking/reports
);

CREATE TABLE IF NOT EXISTS employees (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    logbook_type_id INTEGER NOT NULL REFERENCES logbook_types(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    job_title TEXT,
    sort_order INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    scanner_exempt INTEGER NOT NULL DEFAULT 0,
    works_weekends INTEGER NOT NULL DEFAULT 0,
    bus_id INTEGER REFERENCES buses(id) ON DELETE SET NULL  -- the company bus he comes on
);

-- Company buses (routes). Arrival/departure times are worked out from their
-- riders' fingerprints (bus_times.py).
CREATE TABLE IF NOT EXISTS buses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS periods (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    logbook_type_id INTEGER NOT NULL REFERENCES logbook_types(id) ON DELETE CASCADE,
    title TEXT,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    -- approval path, see workflow.py
    status TEXT NOT NULL DEFAULT 'draft',
    status_note TEXT,
    status_by TEXT,
    status_at TEXT
);

CREATE TABLE IF NOT EXISTS attendance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    period_id INTEGER NOT NULL REFERENCES periods(id) ON DELETE CASCADE,
    employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    date TEXT NOT NULL,
    status TEXT,
    sahar_hours REAL,
    UNIQUE(period_id, employee_id, date)
);

CREATE TABLE IF NOT EXISTS period_employee_extra (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    period_id INTEGER NOT NULL REFERENCES periods(id) ON DELETE CASCADE,
    employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    khasm REAL,
    hafez REAL,
    transport REAL,
    notes TEXT,
    UNIQUE(period_id, employee_id)
);

-- Fingerprint-machine name -> app employee, confirmed once and reused on
-- every later import. employee_id NULL = "not one of ours, ignore".
CREATE TABLE IF NOT EXISTS scanner_aliases (
    scanner_name TEXT PRIMARY KEY,
    employee_id INTEGER REFERENCES employees(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS scan_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    date TEXT NOT NULL,
    time TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('in','out')),
    UNIQUE(employee_id, date, time, kind)
);

-- Date ranges the machine log covers. A day outside every range has no
-- machine data yet, so it can't be judged (rather than looking like "no scan").
CREATE TABLE IF NOT EXISTS scan_imports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    source_name TEXT,
    imported_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- App-wide settings (fingerprint device address, nightly pull time, work start
-- for lateness, last pull result...). See device_sync.DEFAULTS.
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);

-- Users and raw punches read from the fingerprint device (device_sync.py).
-- Kept even for people not linked to an employee yet, so linking later loses nothing.
CREATE TABLE IF NOT EXISTS device_users (
    pin TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT ''
);

-- Device number (ZKTime "Badgenumber") -> name as ZKTime knows it, loaded on
-- every start from device_names.json (ZKTime's user list, built into the app). Wins over the name stored on the device itself (often
-- empty or garbled), so people link through the same names as the ZKTime files.
CREATE TABLE IF NOT EXISTS device_name_map (
    pin TEXT PRIMARY KEY,
    name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS device_punches (
    pin TEXT NOT NULL,
    date TEXT NOT NULL,
    time TEXT NOT NULL,
    state INTEGER NOT NULL DEFAULT 0,
    pull_id INTEGER,  -- the pull that brought it (device_pulls.id)
    UNIQUE(pin, date, time)
);

-- Every pull from the device (automatic or "سحب الآن"), with what it brought.
-- Deleting one removes its scans; the next pull reads them again from the device.
CREATE TABLE IF NOT EXISTS device_pulls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    trigger TEXT NOT NULL,       -- auto / manual / old
    user_name TEXT,
    ok INTEGER NOT NULL DEFAULT 0,
    message TEXT,
    new_punches INTEGER NOT NULL DEFAULT 0,
    first_date TEXT,
    last_date TEXT,
    deleted_at TEXT
);

-- Each person's day, independent of the sheets (sheet_fill.py): حضور recorded
-- automatically from the fingerprint, or the reason the مشرف picked for a day
-- without a scan. Copied into a sheet's empty cells whenever the sheet exists.
-- The pay periods of each month, set by the مشرف/مدير: 2-week sections use
-- the 1st (p1) and 2nd (p2) period, monthly sections p1_start -> p2_end.
-- p2 starts the day after p1 ends.
CREATE TABLE IF NOT EXISTS month_periods (
    month TEXT PRIMARY KEY,        -- 'YYYY-MM'
    p1_start TEXT NOT NULL,
    p1_end TEXT NOT NULL,
    p2_end TEXT NOT NULL,
    set_by TEXT,
    set_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS day_status (
    employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    date TEXT NOT NULL,
    status TEXT NOT NULL,
    source TEXT NOT NULL,          -- auto / manual
    set_by TEXT,
    set_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    PRIMARY KEY(employee_id, date)
);

-- Admin's manual confirmation for a flagged day (e.g. attended, forgot to scan).
CREATE TABLE IF NOT EXISTS scan_overrides (
    employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    date TEXT NOT NULL,
    reason TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    created_by TEXT,
    PRIMARY KEY(employee_id, date)
);

-- role: admin = مدير (everything, approves) / general = مشرف عام (reviews after the مشرف,
-- sends to مدير) / supervisor = مشرف (reviews, bulk forms)
-- / accountant = حسابات (reads approved sheets, summaries and payroll only)
-- / worker = عامل (imports and fixes his section's sheet, sends it for approval).
-- all_sections=0 limits supervisor/worker to the sections in user_sections.
-- session_version is bumped on password reset/deactivation to log out old sessions.
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin','general','supervisor','worker','accountant')),
    all_sections INTEGER NOT NULL DEFAULT 0,
    can_scanner INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    session_version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    seen_until TEXT  -- حسابات: approvals up to this time were already looked at
);

CREATE TABLE IF NOT EXISTS user_sections (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    logbook_type_id INTEGER NOT NULL REFERENCES logbook_types(id) ON DELETE CASCADE,
    PRIMARY KEY(user_id, logbook_type_id)
);

"""

DEFAULT_TYPES = [
    ("الفنيين", "biweekly"),
    ("السائقين", "biweekly"),
    ("موظفو المصنع (شهري)", "monthly"),
]


def connect():
    # timeout: with several users, wait briefly for another save to finish
    # rather than failing immediately with "database is locked".
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _table_columns(conn, table):
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _migrate_extra_table(conn):
    """Older installs had period_employee_extra(mamouria_count INTEGER, notes,
    transport TEXT). It's now (khasm, hafez, transport) as numbers + notes as
    text. Rebuild the table in place, best-effort carrying over old values
    (mamouria_count -> khasm; any old free-text transport that isn't actually
    numeric can't be kept as a number, so it's dropped rather than silently
    turned into a misleading 0)."""
    cols = _table_columns(conn, "period_employee_extra")
    if {"khasm", "hafez"} <= cols:
        return  # already on the new schema

    old_rows = conn.execute("SELECT * FROM period_employee_extra").fetchall()
    conn.execute("ALTER TABLE period_employee_extra RENAME TO period_employee_extra_old")
    conn.execute(
        """CREATE TABLE period_employee_extra (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            period_id INTEGER NOT NULL REFERENCES periods(id) ON DELETE CASCADE,
            employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
            khasm REAL,
            hafez REAL,
            transport REAL,
            notes TEXT,
            UNIQUE(period_id, employee_id)
        )"""
    )
    for r in old_rows:
        keys = r.keys()
        khasm_val = r["mamouria_count"] if "mamouria_count" in keys else None
        old_transport = r["transport"] if "transport" in keys else None
        try:
            transport_val = float(old_transport) if old_transport not in (None, "") else None
        except (TypeError, ValueError):
            transport_val = None
        conn.execute(
            """INSERT INTO period_employee_extra(id, period_id, employee_id, khasm, hafez, transport, notes)
               VALUES (?,?,?,?,?,?,?)""",
            (
                r["id"], r["period_id"], r["employee_id"], khasm_val, None, transport_val,
                r["notes"] if "notes" in keys else None,
            ),
        )
    conn.execute("DROP TABLE period_employee_extra_old")


def _migrate_employees_table(conn):
    """Older installs don't have employees.job_title - add it in place (a
    plain nullable column, so a simple ADD COLUMN is enough; no data to
    reshape like the extra-table migration)."""
    cols = _table_columns(conn, "employees")
    if "job_title" not in cols:
        conn.execute("ALTER TABLE employees ADD COLUMN job_title TEXT")
    if "scanner_exempt" not in cols:
        conn.execute("ALTER TABLE employees ADD COLUMN scanner_exempt INTEGER NOT NULL DEFAULT 0")
    if "works_weekends" not in cols:
        # حضور is a normal choice on Friday/Saturday for these (e.g. security)
        from statuses import WEEKEND_WORKERS_AT_START, is_security
        conn.execute("ALTER TABLE employees ADD COLUMN works_weekends INTEGER NOT NULL DEFAULT 0")
        conn.executemany("UPDATE employees SET works_weekends=1 WHERE name=?",
                         [(n,) for n in WEEKEND_WORKERS_AT_START])
        conn.executemany("UPDATE employees SET works_weekends=1 WHERE id=?",
                         [(r[0],) for r in conn.execute("SELECT id, job_title FROM employees") if is_security(r[1])])
    if "bus_id" not in cols:
        conn.execute("ALTER TABLE employees ADD COLUMN bus_id INTEGER REFERENCES buses(id) ON DELETE SET NULL")


ROLE_CHECK = "CHECK(role IN ('admin','general','supervisor','worker','accountant'))"


def _migrate_users_roles(conn):
    """Keep the users table's list of allowed roles current (the old 'viewer'
    became 'worker'; 'accountant' was added). A CHECK constraint can't be
    altered in SQLite, so the table is rebuilt - foreign keys off, or dropping
    the old table would cascade-delete every user's sections."""
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='users'").fetchone()["sql"]
    if ROLE_CHECK in sql:
        return
    conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF")
    new_sql = re.sub(r"CHECK\s*\(\s*role\s+IN\s*\([^)]*\)\s*\)", ROLE_CHECK, sql, count=1)
    new_sql = re.sub(r'CREATE TABLE\s+(IF NOT EXISTS\s+)?"?users"?', "CREATE TABLE users_new", new_sql, count=1)
    assert ROLE_CHECK in new_sql, "could not update the users role list"
    conn.execute(new_sql)
    names = [r["name"] for r in conn.execute("PRAGMA table_info(users)")]
    picks = {"role": "CASE role WHEN 'viewer' THEN 'worker' ELSE role END",
             "can_scanner": "CASE role WHEN 'viewer' THEN 0 ELSE can_scanner END"}
    conn.execute(f"INSERT INTO users_new({', '.join(names)}) SELECT "
                 f"{', '.join(picks.get(n, n) for n in names)} FROM users")
    conn.execute("DROP TABLE users")
    conn.execute("ALTER TABLE users_new RENAME TO users")
    conn.commit()
    conn.execute("PRAGMA foreign_keys = ON")


# The first groups, by job title: a section goes in a group when every one of
# its people matches (these are one-person sections, each with its own sheet).
STARTING_GROUPS = (
    ("المهندسين", ("مهندس",)),
    ("الأمن", ("امن",)),
    ("المشتريات", ("مشتريات", "مشريات")),
    ("الحسابات", ("محاسب", "المدير المالي")),
)


def _starting_group(job_titles):
    norm = [(t or "").replace("أ", "ا").replace("إ", "ا").replace("ى", "ي") for t in job_titles]
    for group, words in STARTING_GROUPS:
        if norm and all(any(w in t for w in words) for t in norm):
            return group
    return ""


def _migrate_type_groups(conn):
    if "group_name" in _table_columns(conn, "logbook_types"):
        return
    conn.execute("ALTER TABLE logbook_types ADD COLUMN group_name TEXT NOT NULL DEFAULT ''")
    for (tid,) in conn.execute("SELECT id FROM logbook_types").fetchall():
        titles = [r[0] for r in conn.execute(
            "SELECT job_title FROM employees WHERE logbook_type_id=? AND active=1", (tid,))]
        group = _starting_group(titles)
        if group:
            conn.execute("UPDATE logbook_types SET group_name=? WHERE id=?", (group, tid))


def in_group_order(types):
    """Sections in the order they're shown: those without a group first, then
    each group's sections together (groups in the order of their first section).
    Expects rows already in sort_order, id order - that order is kept inside."""
    types = list(types)
    first = {}
    for i, t in enumerate(types):
        first.setdefault(t["group_name"] or "", i)
    return sorted(types, key=lambda t: (bool(t["group_name"]), first[t["group_name"] or ""]))


def _migrate_periods_status(conn):
    """Sheets saved before the approval path existed start as 'waiting مدير
    approval', so مدير can approve them (or approve them all at once)."""
    if "status" in _table_columns(conn, "periods"):
        return
    conn.execute("ALTER TABLE periods ADD COLUMN status TEXT NOT NULL DEFAULT 'draft'")
    for col in ("status_note", "status_by", "status_at"):
        conn.execute(f"ALTER TABLE periods ADD COLUMN {col} TEXT")
    conn.execute("UPDATE periods SET status='reviewed'")


def _rename_statuses(conn):
    """Saved days still using an old status name get the current one
    (statuses.RENAMES) - once, then there's nothing left to rename."""
    from statuses import RENAMES
    for old, new in RENAMES.items():
        conn.execute("UPDATE attendance SET status=? WHERE status=?", (new, old))


def _load_device_names(conn):
    """device_names.json -> device_name_map, once. After that the list is edited in
    the app (مراجعة البصمة -> أرقام الجهاز والأسماء), so a restart never undoes an edit."""
    path = Path(__file__).parent / "device_names.json"
    if not path.exists() or conn.execute("SELECT 1 FROM settings WHERE key='device_names_loaded'").fetchone():
        return
    import json
    names = json.loads(path.read_text(encoding="utf-8")).get("names", {})
    conn.executemany("INSERT OR IGNORE INTO device_name_map(pin, name) VALUES (?,?)",
                     [(str(pin), name) for pin, name in names.items()])
    conn.execute("INSERT INTO settings(key, value) VALUES ('device_names_loaded', '1')")


def _migrate_device_pulls(conn):
    """Punches pulled before pulls were logged get one "earlier pulls" entry."""
    if "pull_id" not in _table_columns(conn, "device_punches"):
        conn.execute("ALTER TABLE device_punches ADD COLUMN pull_id INTEGER")
    old = conn.execute("SELECT COUNT(*) n, MIN(date) a, MAX(date) b FROM device_punches WHERE pull_id IS NULL").fetchone()
    if old["n"]:
        at = conn.execute("SELECT value FROM settings WHERE key='last_sync_at'").fetchone()
        pid = conn.execute(
            """INSERT INTO device_pulls(at, trigger, ok, message, new_punches, first_date, last_date)
               VALUES (?, 'old', 1, 'سحوبات قبل تسجيل السجل ده', ?, ?, ?)""",
            (at[0] if at and at[0] else old["a"], old["n"], old["a"], old["b"]),
        ).lastrowid
        conn.execute("UPDATE device_punches SET pull_id=? WHERE pull_id IS NULL", (pid,))


def _load_buses(conn):
    """buses.json (bus routes and their riders, by exact employee name) -> buses +
    employees.bus_id, once. After that buses and riders are edited in the app."""
    path = Path(__file__).parent / "buses.json"
    if not path.exists() or conn.execute("SELECT 1 FROM settings WHERE key='buses_loaded'").fetchone():
        return
    import json
    buses = json.loads(path.read_text(encoding="utf-8")).get("buses", {})
    for i, (name, riders) in enumerate(buses.items()):
        row = conn.execute("SELECT id FROM buses WHERE name=?", (name,)).fetchone()
        bus_id = row[0] if row else conn.execute("INSERT INTO buses(name, sort_order) VALUES (?,?)", (name, i)).lastrowid
        conn.executemany("UPDATE employees SET bus_id=? WHERE name=? AND active=1 AND bus_id IS NULL",
                         [(bus_id, r) for r in riders])
    conn.execute("INSERT INTO settings(key, value) VALUES ('buses_loaded', '1')")


# One-time data fixes, each applied once (a later change made in the app is
# never undone). key -> callable(conn) or (SQL, params)
ONE_TIME_FIXES = {
    "split_agaza": None,  # set below (_split_agaza)
}


def _split_agaza(conn):
    """"اجازة" was split into specific leave types. Saved days (sheets + saved
    days) of security staff (works_weekends / أمن) become ا.امن. Anyone else keeps
    "اجازة" (shown as an old value, nothing guessed). Per-person overrides (e.g.
    ا.زواج / ا.وفاة) go in by_name below."""
    norm = lambda n: " ".join((n or "").replace("ى", "ي").replace("أ", "ا").replace("إ", "ا").split())
    by_name = {}  # {norm("employee name"): "new status"} - per-person overrides
    from statuses import is_security
    for e in conn.execute("SELECT id, name, job_title, works_weekends FROM employees").fetchall():
        new = by_name.get(norm(e["name"])) or ("ا.امن" if e["works_weekends"] or is_security(e["job_title"]) else None)
        if new:
            conn.execute("UPDATE attendance SET status=? WHERE employee_id=? AND status='اجازة'", (new, e["id"]))
            conn.execute("UPDATE day_status SET status=? WHERE employee_id=? AND status='اجازة'", (new, e["id"]))


ONE_TIME_FIXES["split_agaza"] = _split_agaza


def _one_time_fixes(conn):
    for key, fix in ONE_TIME_FIXES.items():
        if not conn.execute("SELECT 1 FROM settings WHERE key=?", (key,)).fetchone():
            if callable(fix):
                fix(conn)
            else:
                conn.execute(*fix)
            conn.execute("INSERT INTO settings(key, value) VALUES (?, '1')", (key,))


def init_db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = connect()
    # WAL lets one user's save and another user's page load happen at the
    # same time instead of blocking each other. It's persistent (stored in
    # the file), so setting it once here is enough.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    # the activity log and the per-sheet status history were removed from the app
    conn.execute("DROP TABLE IF EXISTS audit_log")
    conn.execute("DROP TABLE IF EXISTS period_history")
    _migrate_users_roles(conn)
    if "seen_until" not in _table_columns(conn, "users"):
        conn.execute("ALTER TABLE users ADD COLUMN seen_until TEXT")
    _migrate_periods_status(conn)
    _rename_statuses(conn)
    _migrate_extra_table(conn)
    _migrate_employees_table(conn)
    _migrate_type_groups(conn)
    _load_device_names(conn)
    _migrate_device_pulls(conn)
    _load_buses(conn)
    _one_time_fixes(conn)
    import sheet_fill  # every scanned day so far -> the saved days and the sheets' empty cells
    sheet_fill.fill_from_scans(conn)
    if "created_by" not in _table_columns(conn, "scan_overrides"):
        conn.execute("ALTER TABLE scan_overrides ADD COLUMN created_by TEXT")
    count = conn.execute("SELECT COUNT(*) c FROM logbook_types").fetchone()["c"]
    if count == 0:
        for i, (name, kind) in enumerate(DEFAULT_TYPES):
            conn.execute(
                "INSERT INTO logbook_types(name, period_kind, sort_order) VALUES (?,?,?)",
                (name, kind, i),
            )
    conn.commit()
    conn.close()


def snapshot_bytes():
    """The whole database as one self-contained file's bytes, taken with SQLite's
    backup API - a consistent copy even while people are saving."""
    import tempfile
    fd, tmp = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        src = connect()
        dst = sqlite3.connect(tmp)
        src.backup(dst)
        dst.execute("PRAGMA journal_mode=DELETE")  # no -wal side file
        dst.close()
        src.close()
        return Path(tmp).read_bytes()
    finally:
        os.unlink(tmp)
