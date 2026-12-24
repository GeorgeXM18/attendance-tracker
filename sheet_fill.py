"""Each person's day, kept in the database (day_status) and copied into the sheets.

day_status holds one row per person per day:
  - recorded automatically for everyone who scanned (or was confirmed by hand):
    "حضور" on a work day, "اضافى" on a Friday/Saturday that isn't his work day -
    at every server start, after every pull from the device, every imported
    machine file and every device number linked (source "auto"; never replaces
    the مشرف's choice);
  - the reason the مشرف picked for someone who didn't scan (source "manual",
    تقرير البصمة -> يتسجل);
  - every cell changed by hand in a sheet's grid (source "manual") - an emptied
    cell is kept as "" so nothing refills it (not the save, not the nightly pull).

Nothing here ever creates a sheet (سجل). The records are copied into a sheet's
EMPTY cells whenever that sheet exists - right away, every night, and the moment
a sheet is made later (by hand, imported or bulk) - so nothing anyone wrote in a
sheet is overwritten. Approved sheets are never touched. Days that haven't come
yet are never recorded automatically.

Skipped by the automatic part: people exempt from the fingerprint.
"""
from datetime import date

import scan_check

WEEKEND_WEEKDAYS = {4, 5}  # Friday, Saturday
AUTO_BY = "تلقائي من البصمة"


def sheet_for(conn, type_id, day):
    """The section's sheet covering `day` (the newest one if two do), or None."""
    return conn.execute("SELECT * FROM periods WHERE logbook_type_id=? AND start_date<=? AND end_date>=? "
                        "ORDER BY created_at DESC, id DESC LIMIT 1", (type_id, day, day)).fetchone()


def record(conn, employee_id, day, status, source, by):
    """Save one person's day. A manual choice always wins; "auto" never replaces one."""
    if source == "manual":
        conn.execute(
            """INSERT INTO day_status(employee_id, date, status, source, set_by) VALUES (?,?,?,?,?)
               ON CONFLICT(employee_id, date) DO UPDATE SET status=excluded.status, source='manual',
               set_by=excluded.set_by, set_at=datetime('now','localtime')""",
            (employee_id, day, status, source, by))
        return 1
    return conn.execute(
        "INSERT OR IGNORE INTO day_status(employee_id, date, status, source, set_by) VALUES (?,?,?,?,?)",
        (employee_id, day, status, source, by)).rowcount


def apply_to_sheets(conn, period_ids=None, start=None, end=None):
    """Copy day_status into the EMPTY cells of the matching sheets (same section,
    day inside the sheet, sheet not approved). Returns how many cells were filled."""
    sql = """INSERT INTO attendance(period_id, employee_id, date, status)
             SELECT p.id, ds.employee_id, ds.date, ds.status FROM day_status ds
             JOIN employees e ON e.id = ds.employee_id
             JOIN periods p ON p.logbook_type_id = e.logbook_type_id AND ds.date BETWEEN p.start_date AND p.end_date
             WHERE p.status != 'approved' AND ds.status != ''"""
    params = []
    if period_ids is not None:
        ids = [int(i) for i in period_ids]
        if not ids:
            return 0
        sql += f" AND p.id IN ({','.join('?' * len(ids))})"
        params += ids
    if start and end:
        sql += " AND ds.date BETWEEN ? AND ?"
        params += [start, end]
    sql += """ ON CONFLICT(period_id, employee_id, date) DO UPDATE SET status=excluded.status
              WHERE attendance.status IS NULL OR attendance.status=''"""
    return conn.execute(sql, params).rowcount


def fill_from_scans(conn, today=None):
    """Record every scanned day so far (up to today) and copy every saved day into
    the existing sheets' empty cells. Never creates a sheet. Cheap enough to run
    over the whole history every time. Returns {"recorded": new day records,
    "filled": sheet cells filled}. Doesn't commit."""
    today = today or date.today()
    first = conn.execute("SELECT MIN(date) FROM scan_events").fetchone()[0]
    start, end = (first or today.isoformat()), today.isoformat()
    covered = scan_check.load_context(conn, [], start, end)["covered"]
    recorded = 0
    if covered:
        emps = {r["id"]: r for r in conn.execute(
            "SELECT id, works_weekends FROM employees WHERE active=1 AND scanner_exempt=0")}
        present = {(r[0], r[1]) for r in conn.execute(
            "SELECT DISTINCT employee_id, date FROM scan_events WHERE date BETWEEN ? AND ?", (start, end))}
        present |= {(r[0], r[1]) for r in conn.execute(
            "SELECT employee_id, date FROM scan_overrides WHERE date BETWEEN ? AND ?", (start, end))}
        for eid, d in present:
            emp = emps.get(eid)
            if not emp or d not in covered or d > end:
                continue
            day_off = date.fromisoformat(d).weekday() in WEEKEND_WEEKDAYS and not emp["works_weekends"]
            # came on his day off (Friday/Saturday) -> overtime
            recorded += record(conn, eid, d, "اضافى" if day_off else "حضور", "auto", AUTO_BY)
    filled = apply_to_sheets(conn)
    return {"recorded": recorded, "filled": filled}
