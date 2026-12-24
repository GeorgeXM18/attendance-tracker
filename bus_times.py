"""Company bus arrival / departure times, worked out from the riders' fingerprints.

For each bus and day:
  arrival   = each rider's first حضور scan -> the EARLIEST group of at least
              `min_group` scans within `window` minutes -> its FIRST scan.
  departure = each rider's last انصراف scan -> the LATEST such group -> its
              LAST scan.
Riders outside the group came/left on their own (outliers) and are listed
separately. A group smaller than `min_group` isn't trusted: the time is left
empty ("مش واضح") rather than guessed.
"""
from datetime import date

import scan_check


def _minutes(hhmm):
    return int(hhmm[:2]) * 60 + int(hhmm[3:5])


def _hhmm(minutes):
    minutes = int(round(minutes))
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def best_group(items, window, min_group, prefer_late=False):
    """items: [(HH:MM, employee_id)]. Arrival: the earliest run of at least
    `min_group` scans within `window` minutes, taking everyone within `window`
    of its first scan. Departure (prefer_late): the latest such run, taking
    everyone within `window` before its last scan. Returns (group, outliers);
    group = [] when no run is big enough."""
    items = sorted(items)
    mins = [_minutes(t) for t, _ in items]
    need = max(min_group, 1)
    n = len(items)
    if prefer_late:
        for j in range(n - 1, -1, -1):
            i = j
            while i > 0 and mins[j] - mins[i - 1] <= window:
                i -= 1
            if j - i + 1 >= need:
                return items[i:j + 1], items[:i] + items[j + 1:]
    else:
        for i in range(n):
            j = i
            while j + 1 < n and mins[j + 1] - mins[i] <= window:
                j += 1
            if j - i + 1 >= need:
                return items[i:j + 1], items[:i] + items[j + 1:]
    return [], items


def report(conn, start, end, window, min_group, only_bus=None, on_time_by=None):
    """Per day per bus (only days the fingerprint data covers and the bus has
    scans), plus a summary per bus over the range. only_bus: just that bus, with
    every rider's own arrival/departure on each day ("people"). on_time_by:
    minutes after midnight (work start + grace); a bus arriving by then is on
    time. None = not set up, so on time / late isn't counted."""
    buses = [dict(r) for r in conn.execute("SELECT id, name FROM buses ORDER BY sort_order, id")
             if only_bus is None or r["id"] == only_bus]
    riders = {}
    names = {}
    for r in conn.execute("SELECT id, name, bus_id FROM employees WHERE active=1 AND bus_id IS NOT NULL ORDER BY sort_order, id"):
        riders.setdefault(r["bus_id"], []).append(r["id"])
        names[r["id"]] = r["name"]
    covered = scan_check.load_context(conn, [], start, end)["covered"]
    first_in, last_out = {}, {}
    ids = list(names)
    if ids:
        marks = ",".join("?" * len(ids))
        for r in conn.execute(
            f"""SELECT employee_id, date, kind, MIN(time) first, MAX(time) last FROM scan_events
                WHERE employee_id IN ({marks}) AND date BETWEEN ? AND ? GROUP BY employee_id, date, kind""",
            (*ids, start, end),
        ):
            if r["kind"] == "in":
                first_in[(r["employee_id"], r["date"])] = r["first"]
            else:
                last_out[(r["employee_id"], r["date"])] = r["last"]

    def side(day, members, source, prefer_late):
        items = [(source[(e, day)], e) for e in members if (e, day) in source]
        group, outliers = best_group(items, window, min_group, prefer_late)
        person = lambda t, e: {"time": t, "name": names[e]}
        return {
            "time": (group[-1][0] if prefer_late else group[0][0]) if group else None,
            "scanned": len(items),
            "group": [person(t, e) for t, e in group],
            "outliers": [person(t, e) for t, e in outliers],
        }

    rows = []
    summary = {b["id"]: {"arrivals": [], "departures": []} for b in buses}
    for d in scan_check.dates_between(start, end):
        if d not in covered:
            continue
        for b in buses:
            members = riders.get(b["id"], [])
            arr = side(d, members, first_in, False)
            dep = side(d, members, last_out, True)
            if not arr["scanned"] and not dep["scanned"]:
                continue  # bus didn't run / nobody scanned (e.g. Friday)
            row = {"date": d, "weekday": date.fromisoformat(d).weekday(), "bus_id": b["id"],
                   "bus": b["name"], "riders": len(members), "arrival": arr, "departure": dep}
            if only_bus is not None:
                in_arr = {p["name"] for p in arr["group"]}
                in_dep = {p["name"] for p in dep["group"]}
                row["people"] = sorted(
                    ({"name": names[e], "in": first_in.get((e, d)), "out": last_out.get((e, d)),
                      "with_bus_in": names[e] in in_arr, "with_bus_out": names[e] in in_dep} for e in members),
                    key=lambda p: (p["in"] is None, p["in"] or ""))
            arr["on_time"] = (_minutes(arr["time"]) <= on_time_by) if arr["time"] and on_time_by is not None else None
            rows.append(row)
            if arr["time"]:
                summary[b["id"]]["arrivals"].append(_minutes(arr["time"]))
            if dep["time"]:
                summary[b["id"]]["departures"].append(_minutes(dep["time"]))

    def stats(values, count_on_time=False):
        if not values:
            return None
        out = {"days": len(values), "avg": _hhmm(sum(values) / len(values)),
               "earliest": _hhmm(min(values)), "latest": _hhmm(max(values))}
        if count_on_time and on_time_by is not None:
            out["on_time"] = sum(1 for v in values if v <= on_time_by)
            out["late"] = len(values) - out["on_time"]
        return out

    return {
        "buses": [{**b, "riders": len(riders.get(b["id"], [])),
                   "arrival": stats(summary[b["id"]]["arrivals"], count_on_time=True),
                   "departure": stats(summary[b["id"]]["departures"])} for b in buses],
        "days": rows,
        "covered_days": len([d for d in scan_check.dates_between(start, end) if d in covered]),
        "on_time_by": _hhmm(on_time_by) if on_time_by is not None else None,
    }
