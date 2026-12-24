"""Payroll report: what each employee worked in a date range, from APPROVED
sheets only (a sheet still being filled or reviewed can still change, so it
must never feed payroll). Everything left out is reported, never silently
skipped: sheets waiting for approval, and days with no approved sheet.

Counting rules (the same as the employee summary):
- each day counts once - if two approved sheets cover a day, the newest wins;
- خصم/حافز/مواصلات are one amount per sheet, counted in the range where that
  sheet ENDS, so a sheet spanning two pay periods is never paid twice.
"""
from collections import Counter

import scan_check
from statuses import REPORT_ORDER

# Column order in the report (statuses.py); any other status still found is added after these.
STATUS_ORDER = REPORT_ORDER
MONEY = ("khasm", "hafez", "transport")


def _in(ids):
    return ",".join("?" * len(ids))


def _blocks(sections):
    """What the report shows, in order: a section on its own, or a group's
    sections (المهندسين...) as one block - all their people in one table with
    one group total. The sections (and their sheets) themselves are unchanged."""
    blocks = []
    for s in sections:
        if s["group"] and blocks and blocks[-1]["group"] == s["group"]:
            b = blocks[-1]
        else:
            b = {"name": s["group"] or s["name"], "group": s["group"], "sections": [], "employees": [],
                 "totals": {"counts": Counter(), "sahar": 0, **{m: 0 for m in MONEY}, "no_scan": 0}}
            blocks.append(b)
        b["sections"].append({k: s[k] for k in ("id", "name", "kind", "start_date", "approved_sheets")})
        b["employees"] += [{**e, "section": s["name"]} for e in s["employees"]]
        b["totals"]["counts"].update(s["totals"]["counts"])
        for k in ("sahar", "no_scan", *MONEY):
            b["totals"][k] += s["totals"][k]
    for b in blocks:
        b["totals"]["counts"] = dict(b["totals"]["counts"])
        b["starts"] = sorted({(x["kind"], x["start_date"]) for x in b["sections"]})
        b["approved_count"] = sum(len(x["approved_sheets"]) for x in b["sections"])
    return blocks


def build(conn, starts, end, sections, status_labels, scan_flags=None):
    """starts: {"biweekly": date, "monthly": date} - each section is counted from
    the start of its kind (e.g. "second period": monthly from the 1st, 2-week
    sections from the 15th) up to the one end date.
    sections: logbook_types rows. scan_flags(emp_types, written, start) ->
    {(emp, day): code}, or None when the user has no fingerprint access."""
    found_statuses = set()
    out_sections = []
    for t in sections:
        start = starts[t["period_kind"]]
        days = scan_check.dates_between(start, end)
        periods = conn.execute(
            """SELECT * FROM periods WHERE logbook_type_id=? AND NOT (end_date < ? OR start_date > ?)
               ORDER BY start_date, id""", (t["id"], start, end)).fetchall()
        approved = [p for p in periods if p["status"] == "approved"]
        covered = set()
        for p in approved:
            covered.update(scan_check.dates_between(max(p["start_date"], start), min(p["end_date"], end)))

        best = {}  # (employee, day) -> attendance row, newest approved sheet wins
        extras = {}  # employee -> [extra rows of approved sheets ending in the range]
        if approved:
            ids = [p["id"] for p in approved]
            for r in conn.execute(
                f"""SELECT a.* FROM attendance a JOIN periods p ON p.id = a.period_id
                    WHERE a.period_id IN ({_in(ids)}) AND a.date BETWEEN ? AND ?
                    AND a.date BETWEEN p.start_date AND p.end_date""", (*ids, start, end)):
                key = (r["employee_id"], r["date"])
                if key not in best or r["period_id"] > best[key]["period_id"]:
                    best[key] = r
            ending = [p["id"] for p in approved if start <= p["end_date"] <= end]
            if ending:
                for r in conn.execute(
                        f"SELECT * FROM period_employee_extra WHERE period_id IN ({_in(ending)}) ORDER BY period_id", ending):
                    extras.setdefault(r["employee_id"], []).append(r)

        with_data = {e for e, _ in best} | set(extras)
        emps = [e for e in conn.execute(
            "SELECT * FROM employees WHERE logbook_type_id=? ORDER BY sort_order, id", (t["id"],))
            if e["active"] or e["id"] in with_data]

        by_emp = {}
        for (eid, _), r in best.items():
            by_emp.setdefault(eid, []).append(r)
        no_scan = Counter()
        if scan_flags and emps:
            written = {k: r["status"] or "" for k, r in best.items()}
            for (eid, _), code in scan_flags([(e["id"], t["id"]) for e in emps], written, start).items():
                if code == "no_scan":
                    no_scan[eid] += 1

        rows = []
        totals = {"counts": Counter(), "sahar": 0, **{m: 0 for m in MONEY}, "no_scan": 0}
        for e in emps:
            recs = by_emp.get(e["id"], [])
            counts = Counter(r["status"] for r in recs if r["status"])
            found_statuses.update(counts)
            money = {m: sum(x[m] or 0 for x in extras.get(e["id"], [])) for m in MONEY}
            row = {
                "id": e["id"], "name": e["name"], "job_title": e["job_title"], "active": bool(e["active"]),
                "counts": dict(counts),
                "sahar": sum(r["sahar_hours"] or 0 for r in recs),
                **money,
                "no_scan": no_scan.get(e["id"], 0),
                "notes": " | ".join(x["notes"] for x in extras.get(e["id"], []) if x["notes"]),
            }
            rows.append(row)
            totals["counts"].update(counts)
            totals["sahar"] += row["sahar"]
            totals["no_scan"] += row["no_scan"]
            for m in MONEY:
                totals[m] += money[m]
        totals["counts"] = dict(totals["counts"])

        out_sections.append({
            "id": t["id"], "name": t["name"], "kind": t["period_kind"], "start_date": start,
            "group": t["group_name"] or "",
            "approved_sheets": [{"id": p["id"], "start_date": p["start_date"], "end_date": p["end_date"],
                                 "title": p["title"] or ""} for p in approved],
            "pending": [{"id": p["id"], "start_date": p["start_date"], "end_date": p["end_date"],
                         "title": p["title"] or "", "status": p["status"],
                         "status_label": status_labels.get(p["status"], p["status"])}
                        for p in periods if p["status"] != "approved"],
            "uncovered": scan_check.to_ranges(set(days) - covered),
            "employees": rows,
            "totals": totals,
        })

    # A section with no approved sheet in the range has nothing to pay from - it's
    # left out of the report (and the Excel file) and only named in "skipped".
    skipped = [{"id": s["id"], "name": s["name"], "pending": s["pending"]}
               for s in out_sections if not s["approved_sheets"]]
    out_sections = [s for s in out_sections if s["approved_sheets"]]

    columns = STATUS_ORDER + sorted(found_statuses - set(STATUS_ORDER))
    grand = {"counts": Counter(), "sahar": 0, **{m: 0 for m in MONEY}, "no_scan": 0, "employees": 0}
    for s in out_sections:
        grand["counts"].update(s["totals"]["counts"])
        grand["employees"] += len(s["employees"])
        for k in ("sahar", "no_scan", *MONEY):
            grand[k] += s["totals"][k]
    grand["counts"] = dict(grand["counts"])
    used = {t["period_kind"]: starts[t["period_kind"]] for t in sections}
    return {
        "start_date": min(used.values()), "end_date": end, "starts": used, "columns": columns,
        "has_scan": scan_flags is not None, "sections": out_sections, "blocks": _blocks(out_sections),
        "totals": grand, "skipped": skipped,
        "warnings": sum(1 for s in out_sections if s["pending"] or s["uncovered"]),
    }
