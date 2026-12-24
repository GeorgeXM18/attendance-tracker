"""Pull scans straight from the ZKTeco fingerprint device over the network.

Only reads (connect, serial number, users, attendance log) - never clears,
disables or writes anything on the device, so ZKTime keeps working as before.

Every punch is kept raw in device_punches (even for people not linked to an
employee yet), then turned into scan_events for linked people - the same table
the Excel/RTF import fills, so the grid marks, the review, the export and the
summaries all use device data with no other change. Device names link through
scanner_aliases, so names already linked from ZKTime files link by themselves.
"""
import re
import threading
from datetime import date, datetime, timedelta

SOURCE_NAME = "جهاز البصمة (سحب تلقائي)"

DEFAULTS = {
    "device_ip": "",
    "device_port": "4370",
    "device_comm_key": "0",
    "device_serial": "",
    "device_encoding": "UTF-8",
    "sync_time": "23:00",
    "work_start": "",        # "" = lateness not checked
    "late_grace_min": "15",
    "out_after": "12:00",    # a lone punch after this counts as leaving
    "bus_window_min": "10",  # bus riders scanning within this many minutes = one bus
    "bus_min_group": "3",    # fewer riders together than this -> bus time "مش واضح"
    "last_sync_at": "",
    "last_sync_ok": "",
    "last_sync_message": "",
    "last_ok_at": "",        # last successful pull (automatic or manual)
}
EDITABLE = ("device_ip", "device_port", "device_comm_key", "device_serial", "device_encoding",
            "sync_time", "work_start", "late_grace_min", "out_after", "bus_window_min", "bus_min_group")
ENCODINGS = {"UTF-8": "UTF-8 (الافتراضي)", "cp1256": "Windows-1256 (عربي قديم)"}

# ZKTeco punch state -> in/out (0 check-in, 1 check-out, 2 break-out, 3 break-in, 4 OT-in, 5 OT-out)
STATE_KIND = {0: "in", 1: "out", 2: "out", 3: "in", 4: "in", 5: "out"}

_TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_HOST = re.compile(r"^[A-Za-z0-9.\-]{1,253}$")
_pull_lock = threading.Lock()


class SettingsError(ValueError):
    pass


def get_settings(conn):
    s = dict(DEFAULTS)
    s.update({r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings")})
    return s


def _put(conn, values):
    conn.executemany(
        "INSERT INTO settings(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        [(k, "" if v is None else str(v)) for k, v in values.items()],
    )


def save_settings(conn, data):
    """Validates and saves the مدير-editable settings. device_comm_key None = keep."""
    out = {}
    for key in EDITABLE:
        if key not in data or (key == "device_comm_key" and data[key] in (None, "")):
            continue
        v = str(data[key]).strip()
        if key == "device_ip" and v and not _HOST.match(v):
            raise SettingsError("عنوان الجهاز (IP) غير صحيح - مثال: 192.168.1.50")
        if key == "device_port" and not (v.isdigit() and 0 < int(v) < 65536):
            raise SettingsError("رقم البورت غير صحيح (الافتراضي 4370)")
        if key == "device_comm_key" and not (v.isdigit() and int(v) <= 999999):
            raise SettingsError("كلمة سر الاتصال (Comm Key) لازم تكون أرقام بس (الافتراضي 0)")
        if key in ("sync_time", "out_after") and not _TIME.match(v):
            raise SettingsError("الوقت لازم يكون بالشكل 23:00")
        if key == "work_start" and v and not _TIME.match(v):
            raise SettingsError("ميعاد بداية الشغل لازم يكون بالشكل 08:00 (أو فاضي لو مش عايز حساب تأخير)")
        if key == "late_grace_min" and not (v.isdigit() and int(v) <= 180):
            raise SettingsError("دقايق السماح لازم تكون رقم من 0 لـ 180")
        if key == "bus_window_min" and not (v.isdigit() and 1 <= int(v) <= 60):
            raise SettingsError("مدة تجمّع الأتوبيس لازم تكون من 1 لـ 60 دقيقة")
        if key == "bus_min_group" and not (v.isdigit() and 1 <= int(v) <= 50):
            raise SettingsError("أقل عدد لركاب الأتوبيس لازم يكون من 1 لـ 50")
        if key == "device_encoding" and v not in ENCODINGS:
            raise SettingsError("ترميز الأسماء غير معروف")
        out[key] = v
    _put(conn, out)


def device_key(pin, name):
    """The name a device user is linked by (scanner_aliases.scanner_name)."""
    name = (name or "").strip()
    return name if name else f"رقم {pin} (على الجهاز)"


def read_device(s):
    """Talks to the device. Returns (serial, {pin: name}, [(pin, datetime, state)])."""
    from zk import ZK  # imported here so the rest of the app works without the library
    zk = ZK(s["device_ip"], port=int(s["device_port"] or 4370), timeout=20,
            password=int(s["device_comm_key"] or 0), ommit_ping=True, encoding=s["device_encoding"] or "UTF-8")
    dev = zk.connect()
    try:
        serial = (dev.get_serialnumber() or "").strip()
        users = {str(u.user_id).strip(): u.name for u in dev.get_users()}
        punches = [(str(a.user_id).strip(), a.timestamp, a.punch) for a in dev.get_attendance()]
    finally:
        try:
            dev.disconnect()
        except Exception:
            pass
    return serial, users, punches


def _friendly(e, s):
    text = str(e)
    kind = type(e).__name__
    if "Unauth" in text:
        return "الجهاز رفض الاتصال: كلمة سر الاتصال (Comm Key) غلط - صححها في الإعدادات"
    if kind in ("ZKNetworkError", "timeout", "TimeoutError", "ConnectionRefusedError", "OSError") or \
            "timed out" in text or "unreachable" in text.lower() or "can't reach" in text:
        return (f"مش قادر أوصل للجهاز على {s['device_ip']}:{s['device_port']} - اتأكد إن الجهاز شغال "
                "ومتوصل بالشبكة، وإن الـ IP صح")
    if kind == "ModuleNotFoundError":
        return "مكتبة الاتصال بالجهاز (pyzk) مش متثبتة في النسخة دي"
    return f"حصلت مشكلة أثناء القراءة من الجهاز: {text or kind}"


def pull(conn, reader=None, now=None, trigger="manual", user_name=None):
    """Reads the device and saves what's new. Never raises - the result (also
    stored as last_sync_* and in device_pulls) is a dict with ok + an Arabic message."""
    s = get_settings(conn)
    now = now or datetime.now()
    if not s["device_ip"]:
        return {"ok": False, "message": "لسه متحددش عنوان جهاز البصمة (IP) في الإعدادات"}
    if not _pull_lock.acquire(blocking=False):
        return {"ok": False, "message": "في سحب شغال دلوقتي من الجهاز - استنى دقيقة"}
    try:
        stamp = now.strftime("%Y-%m-%d %H:%M")
        pull_id = conn.execute("INSERT INTO device_pulls(at, trigger, user_name) VALUES (?,?,?)",
                               (stamp, trigger, user_name)).lastrowid
        try:
            serial, users, punches = (reader or read_device)(s)
        except Exception as e:  # noqa: BLE001 - any device/network failure is reported, never raised
            result = {"ok": False, "message": _friendly(e, s)}
        else:
            if s["device_serial"] and serial and serial.upper() != s["device_serial"].strip().upper():
                result = {"ok": False, "message": f"الجهاز اللي رد رقمه التسلسلي {serial} مش {s['device_serial']} "
                                                  "- مسحبتش حاجة (اتأكد من الـ IP)"}
            else:
                result = _store(conn, users, punches, pull_id)
                result["serial"] = serial
        conn.execute("UPDATE device_pulls SET ok=?, message=?, new_punches=?, first_date=?, last_date=? WHERE id=?",
                     (1 if result["ok"] else 0, result["message"], result.get("new_punches", 0),
                      result.get("first_date"), result.get("last_date"), pull_id))
        values = {"last_sync_at": stamp, "last_sync_ok": "1" if result["ok"] else "0",
                  "last_sync_message": result["message"]}
        if result["ok"]:
            values["last_ok_at"] = stamp
        _put(conn, values)
        conn.commit()
        return result
    finally:
        _pull_lock.release()


def _store(conn, users, punches, pull_id):
    for pin, name in users.items():
        conn.execute(
            """INSERT INTO device_users(pin, name) VALUES (?,?)
               ON CONFLICT(pin) DO UPDATE SET name=excluded.name""",
            (pin, (name or "").strip()),
        )
    new, new_dates = 0, set()
    for pin, ts, state in punches:
        day = ts.date().isoformat()
        if conn.execute(
            "INSERT OR IGNORE INTO device_punches(pin, date, time, state, pull_id) VALUES (?,?,?,?,?)",
            (pin, day, ts.strftime("%H:%M:%S"), int(state or 0), pull_id),
        ).rowcount:
            new += 1
            new_dates.add(day)
        if pin not in users:  # punch from a user deleted from the device
            conn.execute("INSERT OR IGNORE INTO device_users(pin, name) VALUES (?, '')", (pin,))
    added = materialize(conn)
    rebuild_coverage(conn)
    import sheet_fill
    fill = sheet_fill.fill_from_scans(conn)  # the sheets fill themselves, day by day
    unlinked = len(unlinked_users(conn))
    msg = f"تم ✓ - {new} بصمة جديدة من الجهاز ({len(punches)} على الجهاز كله، {len(users)} مستخدم)"
    if added:
        msg += f"، {added} اتضافت للمراجعة"
    if fill["recorded"] or fill["filled"]:
        msg += f"، اتسجل حضور {fill['recorded']} يوم" + (f" ({fill['filled']} منهم في السجلات)" if fill["filled"] else "")
    if unlinked:
        msg += f" - {unlinked} اسم على الجهاز لسه محتاج ربط بموظف"
    return {"ok": True, "message": msg, "new_punches": new, "added_scans": added,
            "first_date": min(new_dates) if new_dates else None, "last_date": max(new_dates) if new_dates else None,
            "device_punches": len(punches), "device_users": len(users), "unlinked": unlinked}


def rebuild_coverage(conn):
    """The device covers the days it has scans for (anyone's). Rebuilt after every
    pull and delete, so a deleted pull's days go back to "no data" instead of
    everyone looking absent."""
    import scan_check
    conn.execute("DELETE FROM scan_imports WHERE source_name=?", (SOURCE_NAME,))
    days = {r[0] for r in conn.execute("SELECT DISTINCT date FROM device_punches")}
    for a, b in scan_check.to_ranges(days):
        conn.execute("INSERT INTO scan_imports(start_date, end_date, source_name) VALUES (?,?,?)", (a, b, SOURCE_NAME))


def _minutes(hhmm):
    h, m = hhmm[:5].split(":")
    return int(h) * 60 + int(m)


def day_kinds(times_states, uses_states, out_after):
    """[(time, state)] of one person on one day -> [(HH:MM, 'in'|'out')].
    Devices set up with in/out keys record the state; many record every punch the
    same. Then: first punch = حضور, last = انصراف (when an hour or more later);
    a lone punch counts as انصراف only after `out_after`."""
    rows = sorted(times_states)
    if uses_states:
        return [(t[:5], STATE_KIND.get(st, "in")) for t, st in rows]
    first, last = rows[0][0], rows[-1][0]
    if len(rows) == 1:
        return [(first[:5], "out" if _minutes(first) >= _minutes(out_after) else "in")]
    out = [(first[:5], "in")]
    if _minutes(last) - _minutes(first) >= 60:
        out.append((last[:5], "out"))
    return out


def user_names(conn):
    """{pin: name} for every device user - the ZKTime name from device_names.json
    when there is one, else the name stored on the device."""
    return {r["pin"]: r["name"] for r in conn.execute(
        """SELECT u.pin, COALESCE(m.name, u.name) AS name FROM device_users u
           LEFT JOIN device_name_map m ON m.pin = u.pin""")}


_PIN = re.compile(r"^[0-9A-Za-z]{1,20}$")


def mapping_rows(conn):
    """Every device number with its name and the employee it's linked to:
    state = linked / ignored ("مش موظف عندنا") / unlinked."""
    zk_names = {r[0]: r[1] for r in conn.execute("SELECT pin, name FROM device_name_map")}
    dev_names = {r[0]: r[1] for r in conn.execute("SELECT pin, name FROM device_users")}
    stats = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT pin, COUNT(*), MAX(date) FROM device_punches GROUP BY pin")}
    aliases = {r[0]: r[1] for r in conn.execute("SELECT scanner_name, employee_id FROM scanner_aliases")}
    rows = []
    for pin in sorted(set(zk_names) | set(dev_names), key=lambda p: (not p.isdigit(), int(p) if p.isdigit() else 0, p)):
        name = zk_names.get(pin) or (dev_names.get(pin) or "").strip()
        key = device_key(pin, name)
        rows.append({
            "pin": pin, "name": name, "device_name": dev_names.get(pin, ""),
            "employee_id": aliases.get(key),
            "state": "unlinked" if key not in aliases else ("ignored" if aliases[key] is None else "linked"),
            "punches": stats.get(pin, (0, None))[0], "last_date": stats.get(pin, (0, None))[1],
        })
    return rows


def _unmaterialize(conn, pin, employee_id):
    """Removes the scans this device number put on an employee (when relinking it
    to someone else, so they don't stay on the wrong person)."""
    s = get_settings(conn)
    uses_states = conn.execute("SELECT 1 FROM device_punches WHERE state IN (1,2,5) LIMIT 1").fetchone() is not None
    days = {}
    for r in conn.execute("SELECT date, time, state FROM device_punches WHERE pin=?", (pin,)):
        days.setdefault(r["date"], []).append((r["time"], r["state"]))
    for d, rows in days.items():
        for t, kind in day_kinds(rows, uses_states, s["out_after"]):
            conn.execute("DELETE FROM scan_events WHERE employee_id=? AND date=? AND time=? AND kind=?",
                         (employee_id, d, t, kind))


def set_mapping(conn, pin, name, link):
    """pin -> name (blank = use the name stored on the device) and link:
    an employee id, "ignore" (not one of ours) or None (not linked).
    Returns how many scans were added to the (new) employee."""
    pin = str(pin).strip()
    if not _PIN.match(pin):
        raise SettingsError("رقم الجهاز لازم يكون أرقام (أو حروف إنجليزي) من غير مسافات")
    name = " ".join(str(name or "").split())
    if len(name) > 100:
        raise SettingsError("الاسم طويل زيادة")
    old = next((r for r in mapping_rows(conn) if r["pin"] == pin), None)
    if name:
        conn.execute("INSERT INTO device_name_map(pin, name) VALUES (?,?) ON CONFLICT(pin) DO UPDATE SET name=excluded.name",
                     (pin, name))
    else:
        conn.execute("DELETE FROM device_name_map WHERE pin=?", (pin,))
    dev_name = conn.execute("SELECT name FROM device_users WHERE pin=?", (pin,)).fetchone()
    key = device_key(pin, name or (dev_name[0] if dev_name else ""))
    new_eid = link if isinstance(link, int) else None
    if old and old["employee_id"] and (old["employee_id"] != new_eid or device_key(pin, old["name"]) != key):
        _unmaterialize(conn, pin, old["employee_id"])
    if link is None:
        conn.execute("DELETE FROM scanner_aliases WHERE scanner_name=?", (key,))
    else:
        conn.execute("""INSERT INTO scanner_aliases(scanner_name, employee_id) VALUES (?,?)
                        ON CONFLICT(scanner_name) DO UPDATE SET employee_id=excluded.employee_id""", (key, new_eid))
    return materialize(conn, only_pins={pin})


def delete_mapping(conn, pin):
    """Removes a number that was only in the list (not seen on the device)."""
    if conn.execute("SELECT 1 FROM device_users WHERE pin=?", (pin,)).fetchone():
        raise SettingsError("الرقم ده موجود على الجهاز نفسه - مينفعش يتشال، غيّر ربطه بس")
    conn.execute("DELETE FROM device_name_map WHERE pin=?", (pin,))


def _pin_employees(conn):
    """{device number: employee id} for linked numbers."""
    links = {r["scanner_name"]: r["employee_id"] for r in
             conn.execute("SELECT scanner_name, employee_id FROM scanner_aliases WHERE employee_id IS NOT NULL")}
    existing = {r[0] for r in conn.execute("SELECT id FROM employees")}
    out = {}
    for pin, name in user_names(conn).items():
        eid = links.get(device_key(pin, name))
        if eid in existing:
            out[pin] = eid
    return out


def pulls_list(conn, limit=60):
    return [dict(r) for r in conn.execute("SELECT * FROM device_pulls ORDER BY id DESC LIMIT ?", (limit,))]


def delete_pull(conn, pull_id):
    """Removes the scans this pull brought (and what they put in the review).
    The device still has them, so the next pull brings them back."""
    row = conn.execute("SELECT * FROM device_pulls WHERE id=?", (pull_id,)).fetchone()
    if not row:
        raise SettingsError("السحب ده مش موجود")
    if row["deleted_at"]:
        raise SettingsError("السحب ده اتمسح قبل كده")
    s = get_settings(conn)
    uses_states = conn.execute("SELECT 1 FROM device_punches WHERE state IN (1,2,5) LIMIT 1").fetchone() is not None
    pin_emp = _pin_employees(conn)
    affected = {(r[0], r[1]) for r in conn.execute("SELECT DISTINCT pin, date FROM device_punches WHERE pull_id=?", (pull_id,))}
    removed_scans = 0
    for pin, d in affected:
        eid = pin_emp.get(pin)
        if not eid:
            continue
        rows = [(r[0], r[1]) for r in conn.execute("SELECT time, state FROM device_punches WHERE pin=? AND date=?", (pin, d))]
        for t, kind in day_kinds(rows, uses_states, s["out_after"]):
            removed_scans += conn.execute("DELETE FROM scan_events WHERE employee_id=? AND date=? AND time=? AND kind=?",
                                          (eid, d, t, kind)).rowcount
    removed = conn.execute("DELETE FROM device_punches WHERE pull_id=?", (pull_id,)).rowcount
    # other pulls' scans on the same days go back in (their day may now read differently)
    materialize(conn, only_pins={pin for pin, _ in affected})
    rebuild_coverage(conn)
    conn.execute("UPDATE device_pulls SET deleted_at=datetime('now','localtime') WHERE id=?", (pull_id,))
    return {"punches": removed, "scans": removed_scans}


def materialize(conn, only_pins=None):
    """Turns stored punches of linked device users into scan_events. Returns how
    many new scan_events were added (re-running adds nothing twice)."""
    s = get_settings(conn)
    pin_emp = {pin: eid for pin, eid in _pin_employees(conn).items() if only_pins is None or pin in only_pins}
    if not pin_emp:
        return 0
    uses_states = conn.execute("SELECT 1 FROM device_punches WHERE state IN (1,2,5) LIMIT 1").fetchone() is not None
    days = {}
    for r in conn.execute("SELECT pin, date, time, state FROM device_punches ORDER BY pin, date, time"):
        if r["pin"] in pin_emp:
            days.setdefault((r["pin"], r["date"]), []).append((r["time"], r["state"]))
    added = 0
    for (pin, d), rows in days.items():
        for t, kind in day_kinds(rows, uses_states, s["out_after"]):
            added += conn.execute(
                "INSERT OR IGNORE INTO scan_events(employee_id, date, time, kind) VALUES (?,?,?,?)",
                (pin_emp[pin], d, t, kind),
            ).rowcount
    return added


def unlinked_users(conn):
    """Device users whose name isn't linked (nor marked "not ours") yet, with punch counts."""
    known = {r[0] for r in conn.execute("SELECT scanner_name FROM scanner_aliases")}
    out = []
    for r in conn.execute(
        """SELECT u.pin, COALESCE(m.name, u.name) AS name, COUNT(p.pin) punches, MAX(p.date) last_date
           FROM device_users u LEFT JOIN device_name_map m ON m.pin = u.pin
           LEFT JOIN device_punches p ON p.pin = u.pin GROUP BY u.pin"""
    ):
        key = device_key(r["pin"], r["name"])
        if key not in known:
            out.append({"pin": r["pin"], "name": r["name"], "key": key,
                        "punches": r["punches"], "last_date": r["last_date"]})
    return sorted(out, key=lambda u: (-u["punches"], u["key"]))


def status(conn):
    s = get_settings(conn)
    row = conn.execute("SELECT COUNT(*) n, MIN(date) a, MAX(date) b FROM device_punches").fetchone()
    return {
        "configured": bool(s["device_ip"]),
        "device_ip": s["device_ip"],
        "sync_time": s["sync_time"],
        "last_sync_at": s["last_sync_at"],
        "last_sync_ok": s["last_sync_ok"] == "1",
        "last_sync_message": s["last_sync_message"],
        "punches": row["n"], "first_date": row["a"], "last_date": row["b"],
        "name_map": conn.execute("SELECT COUNT(*) FROM device_name_map").fetchone()[0],
        "unlinked": len(unlinked_users(conn)),
        "work_start": s["work_start"], "late_grace_min": int(s["late_grace_min"] or 0),
        "server_now": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "next_pull": next_pull(s, datetime.now()).strftime("%Y-%m-%d %H:%M") if s["device_ip"] else None,
    }


def _last_ok(s):
    for key in ("last_ok_at", "last_sync_at"):
        if key == "last_sync_at" and s["last_sync_ok"] != "1":
            continue
        try:
            return datetime.strptime(s[key], "%Y-%m-%d %H:%M")
        except ValueError:
            pass
    return None


def last_scheduled(s, now):
    """The most recent moment the nightly pull was due (today's time if it passed, else yesterday's)."""
    h, m = (int(x) for x in (s["sync_time"] or "23:00").split(":"))
    at = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return at if now >= at else at - timedelta(days=1)


def due(conn, now):
    """Pull when the nightly time has passed and there was no successful pull
    since - at the time itself, or later (server was asleep/off/busy then, or the
    device didn't answer). A failed try is repeated every 30 minutes."""
    s = get_settings(conn)
    if not s["device_ip"]:
        return False
    try:
        last_try = datetime.strptime(s["last_sync_at"], "%Y-%m-%d %H:%M")
    except ValueError:
        last_try = None
    if last_try and s["last_sync_ok"] != "1" and timedelta(0) <= now - last_try < timedelta(minutes=30):
        return False
    last_ok = _last_ok(s)
    return last_ok is None or last_ok < last_scheduled(s, now)


def next_pull(s, now):
    sched = last_scheduled(s, now)
    last_ok = _last_ok(s)
    return now if (last_ok is None or last_ok < sched) else sched + timedelta(days=1)


def run_scheduled(conn, now=None):
    now = now or datetime.now()
    if not due(conn, now):
        return None
    return pull(conn, now=now, trigger="auto")


def work_start_minutes(s):
    """(start, grace) in minutes, or None when lateness isn't set up."""
    if not s["work_start"]:
        return None
    return _minutes(s["work_start"]), int(s["late_grace_min"] or 0)


def today_iso():
    return date.today().isoformat()
