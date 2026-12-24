"""Cross-checking what a worker wrote against the fingerprint machine.
static/app.js has a mirror of classify() for live, not-yet-saved grid edits -
keep the two in sync."""
from datetime import date, timedelta

from statuses import NO_SCAN_NEEDED, PRESENT as PRESENT_STATUSES

LABELS = {
    "ok": "مطابق للبصمة",
    "partial": "بصمة انصراف فقط (نسي بصمة الحضور)",
    "no_scan": "مكتوب حضور بدون بصمة",
    "contradiction": "مكتوب إجازة/غياب وهو بصم",
    "unrecorded": "بصم ومكتوبش حاجة",
    "override": "مؤكد يدوياً",
}
FLAG_CODES = {"partial", "no_scan", "contradiction", "unrecorded"}


def classify(status, scan, override, exempt, covered):
    """status: what was written ('' for blank). scan: {'in','out'} bools or None.
    Returns a code from LABELS, or None when there's nothing to say."""
    if exempt or not covered:
        return None
    if override is not None:
        return "override"
    status = status or ""
    has_in = bool(scan and scan.get("in"))
    has_any = bool(scan and (scan.get("in") or scan.get("out")))
    if status in PRESENT_STATUSES:
        if has_in:
            return "ok"
        return "partial" if has_any else "no_scan"
    if status in NO_SCAN_NEEDED:
        return None
    if has_any:
        return "unrecorded" if not status else "contradiction"
    return None


def dates_between(start, end):
    d, out = date.fromisoformat(start), []
    last = date.fromisoformat(end)
    while d <= last:
        out.append(d.isoformat())
        if d == date.max:  # 9999-12-31 has no next day
            break
        d += timedelta(days=1)
    return out


def to_ranges(days):
    """{'2026-09-01','2026-09-02','2026-09-05'} -> [['2026-09-01','2026-09-02'], ['2026-09-05','2026-09-05']]"""
    out = []
    for d in sorted(days):
        if out and date.fromisoformat(d) - date.fromisoformat(out[-1][1]) == timedelta(days=1):
            out[-1][1] = d
        else:
            out.append([d, d])
    return out


def load_context(conn, employee_ids, start, end):
    """Everything classify() needs for these employees over [start, end]."""
    ids = list(employee_ids)
    ctx = {"covered": set(), "scans": {}, "overrides": {}, "override_by": {}, "exempt": set()}
    for r in conn.execute("SELECT start_date, end_date FROM scan_imports WHERE NOT (end_date < ? OR start_date > ?)",
                          (start, end)).fetchall():
        for d in dates_between(max(r["start_date"], start), min(r["end_date"], end)):
            ctx["covered"].add(d)
    if not ids:
        return ctx
    marks = ",".join("?" * len(ids))
    for r in conn.execute(
        f"SELECT employee_id, date, kind FROM scan_events WHERE employee_id IN ({marks}) AND date BETWEEN ? AND ?",
        (*ids, start, end),
    ):
        ctx["scans"].setdefault((r["employee_id"], r["date"]), {"in": False, "out": False})[r["kind"]] = True
    for r in conn.execute(
        f"""SELECT employee_id, date, reason, created_by FROM scan_overrides
            WHERE employee_id IN ({marks}) AND date BETWEEN ? AND ?""",
        (*ids, start, end),
    ):
        ctx["overrides"][(r["employee_id"], r["date"])] = r["reason"] or ""
        ctx["override_by"][(r["employee_id"], r["date"])] = r["created_by"]
    for r in conn.execute(f"SELECT id FROM employees WHERE id IN ({marks}) AND scanner_exempt=1", ids):
        ctx["exempt"].add(r["id"])
    return ctx


def flags(ctx, employee_ids, start, end, written):
    """written: {(employee_id, iso_date): status}. Returns {(employee_id, iso_date): code}
    for every day in range that has something to say (unrecorded scans included)."""
    out = {}
    days = dates_between(start, end)
    for eid in employee_ids:
        for d in days:
            code = classify(
                written.get((eid, d), ""),
                ctx["scans"].get((eid, d)),
                ctx["overrides"].get((eid, d)),
                eid in ctx["exempt"],
                d in ctx["covered"],
            )
            if code:
                out[(eid, d)] = code
    return out


def written_statuses(conn, employee_ids, start, end):
    """What was written for these employees in saved periods (latest period wins on overlap)."""
    ids = list(employee_ids)
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    written = {}
    for r in conn.execute(
        f"""SELECT a.employee_id, a.date, a.status FROM attendance a
            JOIN periods p ON p.id = a.period_id
            WHERE a.employee_id IN ({marks}) AND a.date BETWEEN ? AND ?
            ORDER BY p.created_at, p.id""",
        (*ids, start, end),
    ):
        written[(r["employee_id"], r["date"])] = r["status"] or ""
    # a day saved for the person (day_status) counts too where the sheet has nothing
    for r in conn.execute(
        f"SELECT employee_id, date, status FROM day_status WHERE employee_id IN ({marks}) AND date BETWEEN ? AND ?",
        (*ids, start, end),
    ):
        if not written.get((r["employee_id"], r["date"])):
            written[(r["employee_id"], r["date"])] = r["status"]
    return written
