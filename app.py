import hashlib
import hmac
import io
import json
import math
import os
import re
import secrets
import sqlite3
import threading
import time
import zipfile
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

from flask import Flask, g, jsonify, redirect, render_template, request, send_file, session, url_for
from werkzeug.exceptions import HTTPException

import auth
import bus_times
import report_export
import db
import device_sync
import payroll
import scan_check
import sheet_fill
import statuses
import workflow
from db import init_db
from export import build_payroll_workbook, build_template, build_workbook
from importer import MAX_PERIOD_DAYS, ImportError_, extract_data, read_meta
from scanner_import import ScannerFileError, parse_scanner_file, suggest_matches

app = Flask(__name__)

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _load_secret_key():
    """Kept in the data folder so logins survive an app update/restart."""
    path = db.DATA_DIR / "secret_key"
    db.DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text(secrets.token_hex(32))
    return path.read_text().strip()


app.secret_key = _load_secret_key()
app.config.update(
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_HTTPONLY=True,
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
)


def get_conn():
    """One connection per request, cached on Flask's request-scoped `g`.
    Paired with the teardown handler below, this guarantees the connection is
    always closed - even if a handler raises before reaching its own
    conn.close() - so a bad request (missing field, deleted id, etc.) can
    never leave a write-lock open that blocks the NEXT request's save with
    "database is locked"."""
    if "conn" not in g:
        g.conn = db.connect()
    return g.conn


@app.teardown_appcontext
def _close_conn(exception=None):
    conn = g.pop("conn", None)
    if conn is not None:
        if exception is not None:
            conn.rollback()
        conn.close()


@app.before_request
def _check_access():
    return auth.check_request(get_conn())


def bad_request(message):
    return jsonify({"error": message}), 400


def not_found(message="العنصر غير موجود"):
    return jsonify({"error": message}), 404


class BadInput(Exception):
    """Request data of the wrong shape or type -> 400 with an Arabic message.
    Nothing is committed: the request's connection is closed without commit."""


@app.errorhandler(BadInput)
def _bad_input(e):
    return bad_request(str(e) or "بيانات الطلب غير صحيحة")


@app.errorhandler(workflow.StatusChanged)
def _status_changed(e):
    return jsonify({"error": "حد تاني غيّر حالة السجل ده دلوقتي - حدّث الصفحة وشوف حالته الجديدة"}), 409


@app.errorhandler(Exception)
def _unexpected(e):
    if isinstance(e, HTTPException):
        return e
    app.logger.exception("unexpected error")
    if request.path.startswith("/api/"):
        return jsonify({"error": "حدث خطأ غير متوقع - متسجلش أي حاجة. جرّب تاني، ولو اتكرر بلّغ المسؤول."}), 500
    return "حدث خطأ غير متوقع", 500


@app.context_processor
def _asset_version():
    """?v=... on app.js/style.css so browsers load the new files after an update
    (no more Ctrl+F5). The build stamps APP_VERSION; locally the file times do."""
    v = os.environ.get("APP_VERSION")
    if not v:
        static = Path(app.static_folder)
        v = str(int(max((static / f).stat().st_mtime for f in ("app.js", "style.css"))))
    return {"asset_version": v}


def _json(kind=dict):
    data = request.get_json(silent=True)
    if data is None:
        data = kind()
    if not isinstance(data, kind):
        raise BadInput("بيانات الطلب غير صحيحة")
    return data


def _is_id(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _iso(value, label="التاريخ"):
    """'YYYY-MM-DD' (always zero-padded, so text comparisons in SQL stay right)."""
    if not isinstance(value, str):
        raise BadInput(f"{label} غير صحيح")
    try:
        d = parse_date(value.strip())
    except ValueError:
        raise BadInput(f"{label} غير صحيح")
    if not 2000 <= d.year <= 2100:  # a typo'd year (0001 / 9999) would make sheets nobody can reach
        raise BadInput(f"{label} غير صحيح")
    return d.isoformat()


def _check_range(start, end):
    if end < start:
        raise BadInput("تاريخ النهاية لازم يكون بعد تاريخ البداية")
    if (date.fromisoformat(end) - date.fromisoformat(start)).days + 1 > MAX_PERIOD_DAYS:
        raise BadInput(f"الفترة مينفعش تكون أطول من {MAX_PERIOD_DAYS} يوم")


def clean_name(raw):
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise BadInput("بيانات الطلب غير صحيحة")
    return raw.strip()

COMPANY_NAME = "شركة نموذجية"

STATUSES, WEEKEND_STATUSES = statuses.STATUSES, statuses.WEEKEND_STATUSES
WEEKEND_WORKER_STATUSES = statuses.WEEKEND_WORKER_STATUSES

WEEKEND_WEEKDAYS = {4, 5}  # Friday=4, Saturday=5 (python .weekday())


def parse_date(s):
    return datetime.strptime(s, "%Y-%m-%d").date()


def add_months(d, months):
    month = d.month - 1 + months
    year = d.year + month // 12
    month = month % 12 + 1
    day = min(d.day, [31, 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28,
                       31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1])
    return date(year, month, day)


def monthly_end(start):
    """Last day of a month-long period from `start`. When the next month is too
    short for the same day (Jan 30/31 -> February) it runs to that month's end,
    so no day is ever left between two periods."""
    nxt = add_months(start, 1)
    return nxt if nxt.day < start.day else nxt - timedelta(days=1)


@app.route("/")
def index():
    return render_template("index.html", statuses=STATUSES, weekend_statuses=WEEKEND_STATUSES,
                           weekend_worker_statuses=WEEKEND_WORKER_STATUSES, guard_statuses=statuses.GUARD_STATUSES,
                           scan_rules={"present": sorted(statuses.PRESENT), "no_scan": sorted(statuses.NO_SCAN_NEEDED)},
                           me=auth.public_user(get_conn(), g.user), workflow=_workflow_for(g.user["role"]))


def _workflow_for(role):
    return {
        "labels": workflow.STATUS_LABELS,
        "todo": sorted(workflow.TODO.get(role, ())),
        # "note": ask for an (optional) reason - sending back / reopening
    "actions": {a: {"label": v[4], "note": a in workflow.ASK_NOTE} for a, v in workflow.ACTIONS.items() if role in v[0]},
    }


def _period_state(p):
    """Status info the page needs to show a sheet and its buttons."""
    role = g.user["role"]
    return {
        "status_label": workflow.STATUS_LABELS.get(p["status"], p["status"]),
        "can_edit": workflow.can_edit(role, p["status"]),
        "can_delete": workflow.can_delete(role, p["status"]),
        "actions": workflow.actions_for(role, p["status"]),
    }


def _new_period(conn, type_id, title, start_date, end_date):
    kind = conn.execute("SELECT period_kind FROM logbook_types WHERE id=?", (type_id,)).fetchone()[0]
    _check_worker_dates(conn, kind, start_date, end_date)
    status = workflow.INITIAL_STATUS[g.user["role"]]
    pid = conn.execute(
        "INSERT INTO periods(logbook_type_id, title, start_date, end_date, status) VALUES (?,?,?,?,?)",
        (type_id, title, start_date, end_date, status),
    ).lastrowid
    workflow.record(conn, pid, None, status, "create", None, g.user)
    return pid


def _sheet_employees(conn, p):
    """Who belongs on a sheet: everyone with saved values on it (even if since
    removed from the section - a past sheet must never lose people), plus the
    section's current employees unless the sheet is approved (an approved
    sheet shows exactly what was approved)."""
    saved = {r[0] for r in conn.execute(
        "SELECT employee_id FROM attendance WHERE period_id=? UNION SELECT employee_id FROM period_employee_extra WHERE period_id=?",
        (p["id"], p["id"]))}
    include_current = p["status"] != "approved" or not saved
    rows = conn.execute(
        "SELECT * FROM employees WHERE logbook_type_id=? OR id IN (SELECT employee_id FROM attendance WHERE period_id=?) "
        "ORDER BY sort_order, id", (p["logbook_type_id"], p["id"])).fetchall()
    return [r for r in rows if r["id"] in saved or (include_current and r["active"] and r["logbook_type_id"] == p["logbook_type_id"])]


def _overlapping(conn, type_id, start, end, title):
    """Another sheet of the same section covering any of these days (the exact
    same sheet doesn't count). Two sheets for one day would count it twice."""
    return conn.execute(
        """SELECT * FROM periods WHERE logbook_type_id=? AND NOT (end_date < ? OR start_date > ?)
           AND NOT (start_date=? AND end_date=? AND title=?) LIMIT 1""",
        (type_id, start, end, start, end, title)).fetchone()


def _overlap_message(o):
    return (f"في سجل تاني لنفس القسم بيغطي نفس الأيام (من {o['start_date']} إلى {o['end_date']}"
            f"{' - ' + o['title'] if o['title'] else ''}). افتحه وعدّل فيه بدل ما تعمل سجل جديد، "
            f"أو اطلب من المدير يمسحه لو غلط.")


def _clean_attendance(conn, p, entries, allowed_ids):
    """Validate day entries before saving: the sheet's own people, days inside the
    sheet, allowed statuses (weekend list on Fri/Sat) and sahar 0-24. An old
    status already saved on that cell may stay (sheets from before a status was
    removed from the list)."""
    if not isinstance(entries, list):
        raise BadInput("بيانات الطلب غير صحيحة")
    days = set(scan_check.dates_between(p["start_date"], p["end_date"]))
    existing = {(r["employee_id"], r["date"]): r["status"] for r in
                conn.execute("SELECT employee_id, date, status FROM attendance WHERE period_id=?", (p["id"],))}
    weekenders = {r[0] for r in conn.execute("SELECT id FROM employees WHERE works_weekends=1")}
    out = []
    for e in entries:
        if not isinstance(e, dict) or not _is_id(e.get("employee_id")):
            raise BadInput("بيانات الطلب غير صحيحة")
        if e["employee_id"] not in allowed_ids:
            raise BadInput("في موظفين مش من قسم السجل ده")
        d = e.get("date")
        if not isinstance(d, str) or d not in days:
            raise BadInput(f"اليوم {d} مش جوه فترة السجل")
        status = e.get("status")
        if _worker_status_locked():
            if status not in (None, ""):
                raise BadInput("الحالة بيكتبها المشرف - العامل بيكتب السهر والخصم والحافز والمواصلات والملاحظات بس")
            status = None
        if status is not None and not isinstance(status, str):
            raise BadInput("بيانات الطلب غير صحيحة")
        status = (status or "").strip() or None
        if status is not None:
            if date.fromisoformat(d).weekday() not in WEEKEND_WEEKDAYS:
                ok = statuses.workday_statuses(e["employee_id"] in weekenders)
            else:
                ok = WEEKEND_WORKER_STATUSES if e["employee_id"] in weekenders else WEEKEND_STATUSES
            if status not in ok and status != existing.get((e["employee_id"], d)):
                raise BadInput(f"\"{status}\" مش حالة مسموحة يوم {d}")
        hours = e.get("sahar_hours")
        if hours in ("", None):
            hours = None
        elif isinstance(hours, bool) or not isinstance(hours, (int, float)) or not math.isfinite(hours) or not 0 <= hours <= 24:
            raise BadInput("ساعات السهر لازم تكون رقم من 0 لـ 24")
        # a field left out of the entry is kept as it is (the grid sends only what was changed,
        # so someone else's edit to the other field / other cells isn't overwritten)
        out.append({"employee_id": e["employee_id"], "date": d, "status": status, "sahar_hours": hours,
                    "keep_status": "status" not in e, "keep_sahar": "sahar_hours" not in e})
    return out


def _clean_extra(entries, allowed_ids):
    if not isinstance(entries, list):
        raise BadInput("بيانات الطلب غير صحيحة")
    out = []
    for e in entries:
        if not isinstance(e, dict) or not _is_id(e.get("employee_id")):
            raise BadInput("بيانات الطلب غير صحيحة")
        if e["employee_id"] not in allowed_ids:
            raise BadInput("في موظفين مش من قسم السجل ده")
        row = {"employee_id": e["employee_id"]}
        for field, label in (("khasm", "الخصم"), ("hafez", "الحافز"), ("transport", "المواصلات")):
            v = e.get(field)
            if v in ("", None):
                v = None
            elif isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
                raise BadInput(f"{label} لازم يكون رقم صفر أو أكبر")
            row[field] = v
        notes = e.get("notes")
        if notes is not None and not isinstance(notes, str):
            raise BadInput("بيانات الطلب غير صحيحة")
        row["notes"] = (notes or "").strip()[:500] or None
        out.append(row)
    return out


def _locked(conn, period_id):
    """Error response if the current user may not change this sheet now, else None."""
    p = conn.execute("SELECT status FROM periods WHERE id=?", (period_id,)).fetchone()
    if not p:
        return not_found("هذا السجل لم يعد موجوداً")
    if not workflow.can_edit(g.user["role"], p["status"]):
        return jsonify({"error": workflow.locked_message(p["status"])}), 409
    return None


# ---------------------------------------------------------------- login / users

MIN_PASSWORD_LEN = 6


def _start_session(user):
    session.clear()
    session.permanent = True
    session["user_id"] = user["id"]
    session["session_version"] = user["session_version"]


@app.route("/setup", methods=["GET", "POST"])
def setup():
    """First run only: create the first مدير account (no default password to leak)."""
    conn = get_conn()
    if conn.execute("SELECT 1 FROM users LIMIT 1").fetchone():
        return redirect(url_for("login"))
    error = None
    if request.method == "POST":
        username = clean_name(request.form.get("username"))
        display_name = clean_name(request.form.get("display_name")) or username
        password = request.form.get("password") or ""
        if not username:
            error = "اكتب اسم المستخدم"
        elif len(password) < MIN_PASSWORD_LEN:
            error = f"كلمة السر لازم تكون {MIN_PASSWORD_LEN} حروف/أرقام على الأقل"
        elif password != request.form.get("password2"):
            error = "كلمتين السر مش متطابقين"
        else:
            cur = conn.execute(
                """INSERT INTO users(username, display_name, password_hash, role, all_sections, can_scanner)
                   VALUES (?,?,?,'admin',1,1)""",
                (username, display_name, auth.hash_password(password)),
            )
            conn.commit()
            _start_session(conn.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone())
            return redirect(url_for("index"))
    return render_template("setup.html", error=error)


# Wrong-password limit per computer: after LOGIN_MAX_FAILS tries in LOGIN_WINDOW
# seconds, that computer waits until the window passes (stops password guessing).
LOGIN_MAX_FAILS, LOGIN_WINDOW = 8, 15 * 60
_login_fails, _login_lock = {}, threading.Lock()
_SAFE_NEXT = re.compile(r"/[A-Za-z0-9_\-./]*")
_DUMMY_HASH = auth.hash_password(secrets.token_hex(8))


def _recent_fails(ip):
    now = time.time()
    with _login_lock:
        fails = [t for t in _login_fails.get(ip, []) if now - t < LOGIN_WINDOW]
        _login_fails[ip] = fails
        return fails


@app.route("/login", methods=["GET", "POST"])
def login():
    conn = get_conn()
    if not conn.execute("SELECT 1 FROM users LIMIT 1").fetchone():
        return redirect(url_for("setup"))
    error = None
    if request.method == "POST":
        ip = request.remote_addr or "?"
        if len(_recent_fails(ip)) >= LOGIN_MAX_FAILS:
            return render_template("login.html", error="محاولات دخول غلط كتير - استنى ربع ساعة وجرّب تاني"), 429
        username = clean_name(request.form.get("username"))
        user = conn.execute("SELECT * FROM users WHERE username=? AND active=1", (username,)).fetchone()
        password = request.form.get("password") or ""
        # always check a hash, so a wrong username takes as long as a wrong password
        if auth.verify_password(user["password_hash"] if user else _DUMMY_HASH, password) and user:
            with _login_lock:
                _login_fails.pop(ip, None)
            _start_session(user)
            nxt = request.args.get("next") or ""
            return redirect(nxt if _SAFE_NEXT.fullmatch(nxt) and not nxt.startswith("//") else url_for("index"))
        with _login_lock:
            _login_fails.setdefault(ip, []).append(time.time())
        error = "اسم المستخدم أو كلمة السر غلط"
    return render_template("login.html", error=error)


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/api/version")
def app_version():
    """Public: which build is running (build_for_server.bat waits for this to change)."""
    return jsonify({"version": os.environ.get("APP_VERSION", "dev")})


@app.route("/api/me")
def me():
    return jsonify(auth.public_user(get_conn(), g.user))


@app.route("/api/me/seen", methods=["POST"])
def mark_seen():
    """حسابات: everything approved up to now has been looked at (clears the
    "new approvals" list and badge)."""
    conn = get_conn()
    conn.execute("UPDATE users SET seen_until=datetime('now','localtime') WHERE id=?", (g.user["id"],))
    conn.commit()
    return jsonify({"seen_until": conn.execute("SELECT seen_until FROM users WHERE id=?",
                                               (g.user["id"],)).fetchone()[0]})


@app.route("/api/me/password", methods=["POST"])
def change_own_password():
    data = _json(dict)
    if not isinstance(data.get("current_password") or "", str) or not isinstance(data.get("new_password") or "", str):
        raise BadInput("بيانات الطلب غير صحيحة")
    if not auth.verify_password(g.user["password_hash"], data.get("current_password") or ""):
        return bad_request("كلمة السر الحالية غلط")
    new = data.get("new_password") or ""
    if len(new) < MIN_PASSWORD_LEN:
        return bad_request(f"كلمة السر لازم تكون {MIN_PASSWORD_LEN} حروف/أرقام على الأقل")
    conn = get_conn()
    conn.execute("UPDATE users SET password_hash=?, session_version=session_version+1 WHERE id=?",
                 (auth.hash_password(new), g.user["id"]))
    conn.commit()
    _start_session(conn.execute("SELECT * FROM users WHERE id=?", (g.user["id"],)).fetchone())
    return jsonify({"ok": True})


def _user_json(conn, u):
    return {
        "id": u["id"], "username": u["username"], "display_name": u["display_name"],
        "role": u["role"], "all_sections": bool(u["all_sections"]), "can_scanner": bool(u["can_scanner"]),
        "active": bool(u["active"]),
        "section_ids": [r["logbook_type_id"] for r in
                        conn.execute("SELECT logbook_type_id FROM user_sections WHERE user_id=?", (u["id"],))],
    }


# مشرف عام manages these roles only (never مدير or another مشرف عام)
GENERAL_MANAGES = ("worker", "supervisor", "accountant")


def _may_manage_user(conn, target):
    """مدير: anyone. مشرف عام: a عامل / مشرف / حسابات whose sections are all his own."""
    if g.user["role"] == "admin":
        return True
    if target["role"] not in GENERAL_MANAGES:
        return False
    allowed = auth.allowed_type_ids(conn, g.user)
    if allowed is None:
        return True
    if target["all_sections"]:
        return False
    return {r[0] for r in conn.execute("SELECT logbook_type_id FROM user_sections WHERE user_id=?", (target["id"],))} <= allowed


def _validate_user_fields(conn, data):
    role = data.get("role")
    if not isinstance(role, str) or role not in auth.ROLES:
        return None, "الصلاحية غير صحيحة"
    section_ids = data.get("section_ids") or []
    valid = {r["id"] for r in conn.execute("SELECT id FROM logbook_types")}
    if not isinstance(section_ids, list) or not all(_is_id(s) and s in valid for s in section_ids):
        return None, "قسم غير موجود"
    if g.user["role"] != "admin":  # مشرف عام
        if role not in GENERAL_MANAGES:
            return None, "المشرف العام يقدر يضيف أو يعدّل عامل أو مشرف أو حسابات بس"
        allowed = auth.allowed_type_ids(conn, g.user)
        if allowed is not None:
            if data.get("all_sections"):
                return None, "مينفعش تدي \"كل الأقسام\" - انت نفسك مش معاك كل الأقسام"
            if not set(section_ids) <= allowed:
                return None, "في قسم مش ضمن أقسامك"
        if data.get("can_scanner") and not g.user["can_scanner"]:
            return None, "مينفعش تدي صلاحية البصمة - انت نفسك مش معاك"
    return {
        "role": role,
        "display_name": clean_name(data.get("display_name")),
        "all_sections": 1 if data.get("all_sections") else 0,
        "can_scanner": 1 if data.get("can_scanner") and role in auth.REVIEWERS else 0,
        "section_ids": section_ids,
    }, None


def _set_user_sections(conn, user_id, section_ids):
    conn.execute("DELETE FROM user_sections WHERE user_id=?", (user_id,))
    for s in section_ids:
        conn.execute("INSERT INTO user_sections(user_id, logbook_type_id) VALUES (?,?)", (user_id, s))


@app.route("/api/users", methods=["GET", "POST"])
def users():
    conn = get_conn()
    if request.method == "GET":
        return jsonify([_user_json(conn, u) for u in conn.execute("SELECT * FROM users ORDER BY active DESC, id")
                        if _may_manage_user(conn, u)])
    data = _json(dict)
    fields, error = _validate_user_fields(conn, data)
    if error:
        return bad_request(error)
    username = clean_name(data.get("username"))
    password = data.get("password") or ""
    if not isinstance(password, str):
        raise BadInput("بيانات الطلب غير صحيحة")
    if not username:
        return bad_request("اكتب اسم المستخدم")
    if len(password) < MIN_PASSWORD_LEN:
        return bad_request(f"كلمة السر لازم تكون {MIN_PASSWORD_LEN} حروف/أرقام على الأقل")
    if conn.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
        return bad_request("اسم المستخدم ده موجود بالفعل")
    try:
        cur = conn.execute(
            """INSERT INTO users(username, display_name, password_hash, role, all_sections, can_scanner)
               VALUES (?,?,?,?,?,?)""",
            (username, fields["display_name"] or username, auth.hash_password(password),
             fields["role"], fields["all_sections"], fields["can_scanner"]),
        )
    except sqlite3.IntegrityError:
        return bad_request("اسم المستخدم ده موجود بالفعل")
    _set_user_sections(conn, cur.lastrowid, fields["section_ids"])
    conn.commit()
    return jsonify(_user_json(conn, conn.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone())), 201


def _other_active_admins(conn, user_id):
    return conn.execute("SELECT COUNT(*) c FROM users WHERE role='admin' AND active=1 AND id!=?",
                        (user_id,)).fetchone()["c"]


@app.route("/api/users/<int:user_id>", methods=["PUT"])
def user_detail(user_id):
    conn = get_conn()
    data = _json(dict)
    # locked for the whole check-and-change, so two managers demoting each
    # other at the same moment can't leave nobody with مدير rights
    conn.execute("BEGIN IMMEDIATE")
    u = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if not u:
        return not_found("المستخدم غير موجود")
    if not _may_manage_user(conn, u):
        return jsonify({"error": "مش مسموح لك تعدّل المستخدم ده"}), 403
    fields, error = _validate_user_fields(conn, data)
    if error:
        return bad_request(error)
    active = 1 if data.get("active", True) else 0
    losing_admin = u["role"] == "admin" and (fields["role"] != "admin" or not active)
    if losing_admin and not _other_active_admins(conn, user_id):
        return bad_request("لازم يفضل مدير واحد نشط على الأقل")
    if user_id == g.user["id"] and not active:
        return bad_request("مينفعش توقف حسابك انت")
    # the login name (اسم المستخدم) can be changed too; sent only when edited
    if "username" in data:
        username = clean_name(data.get("username"))
        if not username:
            return bad_request("اكتب اسم المستخدم")
        if len(username) > 50:
            return bad_request("اسم المستخدم طويل أوي")
        if conn.execute("SELECT 1 FROM users WHERE username=? AND id<>?", (username, user_id)).fetchone():
            return bad_request("اسم المستخدم ده موجود بالفعل")
        conn.execute("UPDATE users SET username=? WHERE id=?", (username, user_id))
    conn.execute(
        """UPDATE users SET display_name=?, role=?, all_sections=?, can_scanner=?, active=?,
           session_version = session_version + CASE WHEN ? != active THEN 1 ELSE 0 END WHERE id=?""",
        (fields["display_name"] or u["username"], fields["role"], fields["all_sections"],
         fields["can_scanner"], active, active, user_id),
    )
    _set_user_sections(conn, user_id, fields["section_ids"])
    conn.commit()
    return jsonify(_user_json(conn, conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()))


@app.route("/api/users/<int:user_id>/password", methods=["POST"])
def user_password(user_id):
    conn = get_conn()
    target = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if not target:
        return not_found("المستخدم غير موجود")
    if not _may_manage_user(conn, target) and target["id"] != g.user["id"]:
        return jsonify({"error": "مش مسموح لك تغيّر كلمة سر المستخدم ده"}), 403
    password = _json(dict).get("password") or ""
    if not isinstance(password, str):
        raise BadInput("بيانات الطلب غير صحيحة")
    if len(password) < MIN_PASSWORD_LEN:
        return bad_request(f"كلمة السر لازم تكون {MIN_PASSWORD_LEN} حروف/أرقام على الأقل")
    conn.execute("UPDATE users SET password_hash=?, session_version=session_version+1 WHERE id=?",
                 (auth.hash_password(password), user_id))
    conn.commit()
    return jsonify({"ok": True})


@app.route("/api/logbook_types", methods=["GET", "POST"])
def logbook_types():
    conn = get_conn()
    if request.method == "POST":
        data = _json(dict)
        name = clean_name(data.get("name"))
        period_kind = data.get("period_kind")
        group = clean_name(data.get("group_name"))
        if not name:
            return bad_request("اكتب اسم القسم")
        if period_kind not in ("biweekly", "monthly"):
            return bad_request("نوع الفترة غير صحيح")
        cur = conn.execute(
            "INSERT INTO logbook_types(name, period_kind, sort_order, group_name) VALUES (?,?,?,?)",
            (name, period_kind, 999, group),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM logbook_types WHERE id=?", (cur.lastrowid,)).fetchone()
        return jsonify(dict(row)), 201
    rows = db.in_group_order(conn.execute("SELECT * FROM logbook_types ORDER BY sort_order, id"))
    allowed = auth.allowed_type_ids(conn, g.user)
    return jsonify([dict(r) for r in rows if allowed is None or r["id"] in allowed])


@app.route("/api/logbook_types/<int:type_id>", methods=["PUT", "DELETE"])
def logbook_type_detail(type_id):
    conn = get_conn()
    existing = conn.execute("SELECT * FROM logbook_types WHERE id=?", (type_id,)).fetchone()
    if not existing:
        return not_found("هذا القسم لم يعد موجوداً")
    if request.method == "DELETE":
        if conn.execute("SELECT 1 FROM periods WHERE logbook_type_id=? AND status='approved'", (type_id,)).fetchone():
            return jsonify({"error": "القسم ده فيه سجلات معتمدة - مينفعش يتمسح (السجلات المعتمدة لازم تفضل موجودة)"}), 409
        conn.execute("DELETE FROM logbook_types WHERE id=?", (type_id,))
        conn.commit()
        return "", 204
    data = _json(dict)
    name = clean_name(data.get("name"))
    period_kind = data.get("period_kind")
    # the group is only for picking and reports - the section's sheets don't change
    group = clean_name(data["group_name"]) if "group_name" in data else existing["group_name"]
    if not name:
        return bad_request("اكتب اسم القسم")
    if period_kind not in ("biweekly", "monthly"):
        return bad_request("نوع الفترة غير صحيح")
    conn.execute(
        "UPDATE logbook_types SET name=?, period_kind=?, group_name=? WHERE id=?",
        (name, period_kind, group, type_id),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM logbook_types WHERE id=?", (type_id,)).fetchone()
    return jsonify(dict(row))


@app.route("/api/logbook_types/<int:type_id>/employees", methods=["GET", "POST"])
def employees(type_id):
    conn = get_conn()
    type_row = conn.execute("SELECT * FROM logbook_types WHERE id=?", (type_id,)).fetchone()
    if not type_row:
        return not_found("هذا القسم لم يعد موجوداً")
    if request.method == "POST":
        data = _json(dict)
        name = clean_name(data.get("name"))
        job_title = clean_name(data.get("job_title")) or None
        if not name:
            return bad_request("اكتب اسم الموظف")
        dup = conn.execute(
            "SELECT id FROM employees WHERE logbook_type_id=? AND active=1 AND name=?",
            (type_id, name),
        ).fetchone()
        if dup:
            return bad_request("يوجد موظف بنفس الاسم في هذا القسم بالفعل")
        max_order = conn.execute(
            "SELECT COALESCE(MAX(sort_order), -1) m FROM employees WHERE logbook_type_id=?",
            (type_id,),
        ).fetchone()["m"]
        cur = conn.execute(
            "INSERT INTO employees(logbook_type_id, name, job_title, sort_order, active, works_weekends) VALUES (?,?,?,?,1,?)",
            (type_id, name, job_title, max_order + 1,
             1 if data.get("works_weekends") or statuses.is_security(job_title) else 0),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM employees WHERE id=?", (cur.lastrowid,)).fetchone()
        return jsonify(dict(row)), 201
    rows = conn.execute(
        "SELECT * FROM employees WHERE logbook_type_id=? AND active=1 ORDER BY sort_order, id",
        (type_id,),
    ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/employees/<int:emp_id>", methods=["PUT", "DELETE"])
def employee_detail(emp_id):
    conn = get_conn()
    existing = conn.execute("SELECT * FROM employees WHERE id=?", (emp_id,)).fetchone()
    if not existing:
        return not_found("هذا الموظف لم يعد موجوداً")
    if request.method == "DELETE":
        # soft delete so history keeps referring to a name
        conn.execute("UPDATE employees SET active=0 WHERE id=?", (emp_id,))
        conn.commit()
        return "", 204
    data = _json(dict)
    name = clean_name(data.get("name"))
    job_title = clean_name(data.get("job_title")) or None
    if not name:
        return bad_request("اكتب اسم الموظف")
    dup = conn.execute(
        "SELECT id FROM employees WHERE logbook_type_id=? AND active=1 AND name=? AND id!=?",
        (existing["logbook_type_id"], name, emp_id),
    ).fetchone()
    if dup:
        return bad_request("يوجد موظف بنفس الاسم في هذا القسم بالفعل")
    conn.execute("UPDATE employees SET name=?, job_title=? WHERE id=?", (name, job_title, emp_id))
    if "works_weekends" in data or statuses.is_security(job_title):
        # security (job title with أمن) always works weekends; anyone else by the tick box
        works = bool(data.get("works_weekends")) or statuses.is_security(job_title)
        conn.execute("UPDATE employees SET works_weekends=? WHERE id=?", (1 if works else 0, emp_id))
    conn.commit()
    row = conn.execute("SELECT * FROM employees WHERE id=?", (emp_id,)).fetchone()
    return jsonify(dict(row))


# ---------------------------------------------------------------- month periods

def _month_period_row(r):
    p2_start = (date.fromisoformat(r["p1_end"]) + timedelta(days=1)).isoformat()
    return {"month": r["month"], "p1_start": r["p1_start"], "p1_end": r["p1_end"], "p2_start": p2_start,
            "p2_end": r["p2_end"], "set_by": r["set_by"], "set_at": r["set_at"]}


def _month_periods(conn):
    return [_month_period_row(r) for r in conn.execute("SELECT * FROM month_periods ORDER BY month DESC")]


def _set_periods_dates(conn, kind):
    """Every (start, end) the مشرف set for this kind of section."""
    out = set()
    for m in _month_periods(conn):
        if kind == "biweekly":
            out |= {(m["p1_start"], m["p1_end"]), (m["p2_start"], m["p2_end"])}
        else:
            out.add((m["p1_start"], m["p2_end"]))
    return out


def _check_worker_dates(conn, kind, start, end):
    """العامل only uses the periods the مشرف set for the month. And for everyone:
    a monthly section is paid in الفترة التانية only, so no sheet / form of it may
    end where a month's الفترة الأولى ends (a half-month sheet by mistake)."""
    if kind == "monthly":
        for m in _month_periods(conn):
            if end == m["p1_end"]:
                raise BadInput("الأقسام الشهرية بتتقبض في الفترة التانية بس - مينفعش سجل أو نموذج ليها للفترة الأولى "
                               f"(من {m['p1_start']} إلى {m['p1_end']}). اختار \"الفترة الثانية\" (الشهر كله).")
    if g.user["role"] == "worker" and (start, end) not in _set_periods_dates(conn, kind):
        raise BadInput("التواريخ دي مش فترة من \"فترات الشهور\" - اختار الشهر والفترة"
                       " (لو الشهر لسه ملوش فترات اطلب من المشرف العام أو المدير يحددها)")


@app.route("/api/month_periods", methods=["GET"])
def month_periods():
    return jsonify(_month_periods(get_conn()))


@app.route("/api/month_periods/<month>", methods=["PUT", "DELETE"])
def month_period_detail(month):
    if not re.fullmatch(r"20\d\d-(0[1-9]|1[0-2])", month):
        raise BadInput("الشهر غير صحيح")
    conn = get_conn()
    if request.method == "DELETE":
        conn.execute("DELETE FROM month_periods WHERE month=?", (month,))
        conn.commit()
        return jsonify({"ok": True})
    data = _json(dict)
    p1s = _iso(data.get("p1_start"), "بداية الفترة الأولى")
    p1e = _iso(data.get("p1_end"), "نهاية الفترة الأولى")
    p2e = _iso(data.get("p2_end"), "نهاية الفترة التانية")
    if not p1s <= p1e < p2e:
        raise BadInput("التواريخ لازم تكون بالترتيب: بداية الأولى، نهاية الأولى، وبعدين نهاية التانية")
    if (date.fromisoformat(p2e) - date.fromisoformat(p1s)).days + 1 > MAX_PERIOD_DAYS:
        raise BadInput(f"الشهر كله (من بداية الأولى لنهاية التانية) مينفعش يكون أطول من {MAX_PERIOD_DAYS} يوم")
    clash = conn.execute("SELECT month FROM month_periods WHERE month<>? AND NOT (p2_end < ? OR p1_start > ?)",
                         (month, p1s, p2e)).fetchone()
    if clash:
        raise BadInput(f"التواريخ دي داخلة في فترات شهر {clash['month']} - عدّلهم الأول")
    conn.execute("""INSERT INTO month_periods(month, p1_start, p1_end, p2_end, set_by) VALUES (?,?,?,?,?)
                    ON CONFLICT(month) DO UPDATE SET p1_start=excluded.p1_start, p1_end=excluded.p1_end,
                    p2_end=excluded.p2_end, set_by=excluded.set_by, set_at=datetime('now','localtime')""",
                 (month, p1s, p1e, p2e, g.user["display_name"] or g.user["username"]))
    conn.commit()
    return jsonify(_month_periods(conn))


@app.route("/api/period_defaults")
def period_defaults():
    """Given a logbook_type_id and start_date, compute the suggested end_date and the day list."""
    try:
        type_id = int(request.args["logbook_type_id"])
        start = parse_date(request.args["start_date"])
    except (KeyError, ValueError):
        return bad_request("بيانات الطلب غير صحيحة")
    conn = get_conn()
    t = conn.execute("SELECT * FROM logbook_types WHERE id=?", (type_id,)).fetchone()
    if not t:
        return not_found("هذا القسم لم يعد موجوداً")
    if t["period_kind"] == "biweekly":
        end = start + timedelta(days=13)
    else:
        end = monthly_end(start)
    return jsonify({"start_date": start.isoformat(), "end_date": end.isoformat()})


@app.route("/api/periods", methods=["GET", "POST"])
def periods():
    conn = get_conn()
    if request.method == "POST":
        data = _json(dict)
        type_id = data.get("logbook_type_id")
        if not _is_id(type_id):
            return bad_request("اختر القسم وتاريخ البداية والنهاية")
        title = clean_name(data.get("title"))
        start_date, end_date = _iso(data.get("start_date"), "تاريخ البداية"), _iso(data.get("end_date"), "تاريخ النهاية")
        _check_range(start_date, end_date)
        if not conn.execute("SELECT 1 FROM logbook_types WHERE id=?", (type_id,)).fetchone():
            return not_found("هذا القسم لم يعد موجوداً")
        conn.execute("BEGIN IMMEDIATE")
        # Find-or-create: saving twice for the same type+dates+title (e.g. once
        # by hand, later again after importing an edited version of the same
        # sheet) must update that one period, not spawn a duplicate.
        existing = conn.execute(
            "SELECT * FROM periods WHERE logbook_type_id=? AND start_date=? AND end_date=? AND title=?",
            (type_id, start_date, end_date, title),
        ).fetchone()
        if existing:
            if not workflow.can_edit(g.user["role"], existing["status"]):
                return jsonify({"error": workflow.locked_message(existing["status"])}), 409
            row = existing
        else:
            overlap = _overlapping(conn, type_id, start_date, end_date, title)
            if overlap:
                return jsonify({"error": _overlap_message(overlap)}), 409
            pid = _new_period(conn, type_id, title, start_date, end_date)
            sheet_fill.apply_to_sheets(conn, period_ids=[pid])
            conn.commit()
            row = conn.execute("SELECT * FROM periods WHERE id=?", (pid,)).fetchone()
        return jsonify({**dict(row), **_period_state(row)}), 201
    rows = conn.execute(
        """SELECT p.*, lt.name as type_name, lt.period_kind FROM periods p
           JOIN logbook_types lt ON lt.id = p.logbook_type_id
           ORDER BY p.created_at DESC"""
    ).fetchall()
    allowed = auth.allowed_type_ids(conn, g.user)
    rows = [r for r in rows if allowed is None or r["logbook_type_id"] in allowed]
    if g.user["role"] == "accountant":
        # final numbers only, latest approval first
        rows = sorted((r for r in rows if r["status"] == "approved"),
                      key=lambda r: (r["status_at"] or "", r["id"]), reverse=True)
    return jsonify([{**dict(r), **_period_state(r)} for r in rows])


def _describe_period(p):
    return (f"{p['type_name']} {p['start_date']} إلى {p['end_date']}"
            f"{' - ' + p['title'] if p['title'] else ''} ({workflow.STATUS_LABELS.get(p['status'], p['status'])})")


def _delete_periods(conn, ids):
    """مدير deletes any sheet (approved included); مشرف عام any sheet in his sections
    that isn't approved; مشرف only sheets in his sections not sent on yet (workflow.can_delete).
    All or nothing. Permanent - the daily backup is the way back."""
    conn.execute("BEGIN IMMEDIATE")  # status can't change between the check and the delete
    rows = conn.execute(
        f"""SELECT p.*, lt.name AS type_name FROM periods p JOIN logbook_types lt ON lt.id = p.logbook_type_id
            WHERE p.id IN ({",".join("?" * len(ids))})""", ids).fetchall()
    if not rows:
        return not_found("السجلات المختارة مش موجودة")
    for r in rows:
        if not auth.can_see_type(conn, g.user, r["logbook_type_id"]):
            return jsonify({"error": "في سجل مش ضمن الأقسام المسموحة لك"}), 403
        if not workflow.can_delete(g.user["role"], r["status"]):
            return jsonify({"error": f"مينفعش تمسح سجل {_describe_period(r)} - "
                                     + ("السجل المعتمد المدير بس يقدر يمسحه" if r["status"] == "approved"
                                        else "اتبعت خلاص، المدير أو المشرف العام بس يقدر يمسحه")}), 403
    conn.executemany("DELETE FROM periods WHERE id=?", [(r["id"],) for r in rows])
    conn.commit()
    return jsonify({"ok": True, "deleted": len(rows)})


@app.route("/api/periods/delete", methods=["POST"])
def periods_delete():
    ids = _json(dict).get("period_ids")
    if not isinstance(ids, list) or not ids or not all(_is_id(i) for i in ids):
        return bad_request("اختر سجل واحد على الأقل")
    return _delete_periods(get_conn(), list(dict.fromkeys(ids)))


@app.route("/api/periods/<int:period_id>", methods=["GET", "DELETE"])
def period_detail(period_id):
    conn = get_conn()
    if request.method == "DELETE":
        return _delete_periods(conn, [period_id])
    p = conn.execute(
        """SELECT p.*, lt.name as type_name, lt.period_kind FROM periods p
           JOIN logbook_types lt ON lt.id = p.logbook_type_id WHERE p.id=?""",
        (period_id,),
    ).fetchone()
    if not p:
        return not_found("هذا السجل لم يعد موجوداً")
    employees_rows = _sheet_employees(conn, p)
    attendance_rows = conn.execute(
        "SELECT * FROM attendance WHERE period_id=?", (period_id,)
    ).fetchall()
    extra_rows = conn.execute(
        "SELECT * FROM period_employee_extra WHERE period_id=?", (period_id,)
    ).fetchall()
    attendance = {}
    for r in attendance_rows:
        attendance.setdefault(r["employee_id"], {})[r["date"]] = {
            "status": r["status"],
            "sahar_hours": r["sahar_hours"],
        }
    extra = {
        r["employee_id"]: {
            "khasm": r["khasm"],
            "hafez": r["hafez"],
            "transport": r["transport"],
            "notes": r["notes"],
        }
        for r in extra_rows
    }
    return jsonify(
        {
            "period": {**dict(p), **_period_state(p)},
            "employees": [dict(e) for e in employees_rows],
            "attendance": attendance,
            "extra": extra,
        }
    )


def _worker_status_locked():
    """العامل doesn't write حالة: it comes from the fingerprint and the مشرف. He
    writes سهر and خصم/حافز/مواصلات/ملاحظات only (forms: the حالة column is ignored)."""
    return g.user["role"] == "worker"


def _remember_grid_edits(conn, period_id, entries):
    """A cell changed by hand in the grid is the مشرف's choice from now on: it's kept
    as a manual day (day_status), so the automatic fill (fingerprint / saved days)
    never puts something else back - an emptied cell stays empty (kept as "").
    Only cells that actually changed; the عامل doesn't write حالة."""
    if _worker_status_locked():
        return
    old = {(r[0], r[1]): r[2] or "" for r in conn.execute(
        "SELECT employee_id, date, status FROM attendance WHERE period_id=?", (period_id,))}
    for e in entries:
        if e.get("keep_status"):
            continue
        new = e.get("status") or ""
        if new != old.get((e["employee_id"], e["date"]), ""):
            sheet_fill.record(conn, e["employee_id"], e["date"], new, "manual", g.user["display_name"])


def upsert_attendance(conn, period_id, entries):
    worker = _worker_status_locked()
    for entry in entries:
        keep_status = worker or entry.get("keep_status")
        keep_sahar = entry.get("keep_sahar")
        sets = ([] if keep_status else ["status=excluded.status"]) + ([] if keep_sahar else ["sahar_hours=excluded.sahar_hours"])
        if not sets:
            continue
        conn.execute(
            """INSERT INTO attendance(period_id, employee_id, date, status, sahar_hours)
               VALUES (?,?,?,?,?)
               ON CONFLICT(period_id, employee_id, date)
               DO UPDATE SET """ + ", ".join(sets),
            (
                period_id,
                entry["employee_id"],
                entry["date"],
                None if keep_status else (entry.get("status") or None),
                None if keep_sahar else (entry.get("sahar_hours") if entry.get("sahar_hours") not in ("", None) else None),
            ),
        )


def upsert_extra(conn, period_id, entries):
    for entry in entries:
        conn.execute(
            """INSERT INTO period_employee_extra(period_id, employee_id, khasm, hafez, transport, notes)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(period_id, employee_id)
               DO UPDATE SET khasm=excluded.khasm, hafez=excluded.hafez,
                             transport=excluded.transport, notes=excluded.notes""",
            (
                period_id,
                entry["employee_id"],
                entry.get("khasm") if entry.get("khasm") not in ("", None) else None,
                entry.get("hafez") if entry.get("hafez") not in ("", None) else None,
                entry.get("transport") if entry.get("transport") not in ("", None) else None,
                entry.get("notes") or None,
            ),
        )


@app.route("/api/periods/<int:period_id>/attendance", methods=["POST"])
def save_attendance(period_id):
    data = _json(list)  # list of {employee_id, date, status, sahar_hours}
    conn = get_conn()
    conn.execute("BEGIN IMMEDIATE")  # status check and write as one step
    locked = _locked(conn, period_id)
    if locked:
        return locked
    p = conn.execute("SELECT * FROM periods WHERE id=?", (period_id,)).fetchone()
    allowed = {e["id"] for e in _sheet_employees(conn, p)}
    entries = _clean_attendance(conn, p, data, allowed)
    _remember_grid_edits(conn, period_id, entries)
    upsert_attendance(conn, period_id, entries)
    conn.commit()
    return jsonify({"ok": True})


@app.route("/api/periods/<int:period_id>/extra", methods=["POST"])
def save_extra(period_id):
    data = _json(list)  # list of {employee_id, khasm, hafez, transport, notes}
    conn = get_conn()
    conn.execute("BEGIN IMMEDIATE")
    locked = _locked(conn, period_id)
    if locked:
        return locked
    p = conn.execute("SELECT * FROM periods WHERE id=?", (period_id,)).fetchone()
    allowed = {e["id"] for e in _sheet_employees(conn, p)}
    upsert_extra(conn, period_id, _clean_extra(data, allowed))
    conn.commit()
    return jsonify({"ok": True})


@app.route("/api/sheets", methods=["POST"])
def save_sheet():
    """Save a whole sheet in one step - the sheet itself, every day and the
    خصم/حافز/مواصلات - all or nothing, so a failure never leaves half a sheet.

    period_id: the grid came from an opened saved sheet.
    mode "new": a blank grid typed by hand - refused when this section + dates +
    title is already saved (saving would overwrite it with the blank defaults).
    mode "import": a filled form - updates the saved sheet if there is one (the
    page already warned and asked)."""
    data = _json(dict)
    type_id = data.get("logbook_type_id")
    if not _is_id(type_id):
        raise BadInput("اختر القسم")
    start, end = _iso(data.get("start_date"), "تاريخ البداية"), _iso(data.get("end_date"), "تاريخ النهاية")
    _check_range(start, end)
    title = clean_name(data.get("title"))
    mode, period_id = data.get("mode"), data.get("period_id")
    conn = get_conn()
    t = conn.execute("SELECT period_kind FROM logbook_types WHERE id=?", (type_id,)).fetchone()
    if not t:
        return not_found("هذا القسم لم يعد موجوداً")
    # "حفظ كسجل جديد" from عرض قسم لأي فترة: only الفترة الأولى / التانية (monthly: التانية = the whole month)
    if data.get("from_view") and (start, end) not in _set_periods_dates(conn, t["period_kind"]):
        raise BadInput("من \"عرض قسم لأي فترة\" الحفظ بيكون للفترة الأولى أو التانية بس - اختار الشهر والفترة")
    conn.execute("BEGIN IMMEDIATE")
    if period_id is not None:
        p = conn.execute("SELECT * FROM periods WHERE id=?", (period_id,)).fetchone()
        if not p:
            return not_found("هذا السجل لم يعد موجوداً")
        if (p["logbook_type_id"], p["start_date"], p["end_date"]) != (type_id, start, end):
            raise BadInput("بيانات السجل اتغيرت - افتحه تاني من السجل المحفوظ")
    else:
        p = conn.execute(
            "SELECT * FROM periods WHERE logbook_type_id=? AND start_date=? AND end_date=? AND title=?",
            (type_id, start, end, title)).fetchone()
        if p and mode == "new":
            return jsonify({"error": "في سجل محفوظ بالفعل لنفس القسم والفترة - افتحه من \"السجل المحفوظ\" "
                                     "وعدّل فيه (الجدول الفاضي كان هيمسح اللي فيه).", "period_id": p["id"]}), 409
        if not p:
            overlap = _overlapping(conn, type_id, start, end, title)
            if overlap:
                return jsonify({"error": _overlap_message(overlap)}), 409
            p = conn.execute("SELECT * FROM periods WHERE id=?",
                             (_new_period(conn, type_id, title, start, end),)).fetchone()
    if not workflow.can_edit(g.user["role"], p["status"]):
        return jsonify({"error": workflow.locked_message(p["status"])}), 409
    allowed = {e["id"] for e in _sheet_employees(conn, p)}
    entries = _clean_attendance(conn, p, data.get("attendance", []), allowed)
    _remember_grid_edits(conn, p["id"], entries)
    upsert_attendance(conn, p["id"], entries)
    upsert_extra(conn, p["id"], _clean_extra(data.get("extra", []), allowed))
    sheet_fill.apply_to_sheets(conn, period_ids=[p["id"]])  # saved days (fingerprint / مشرف) into empty cells
    conn.commit()
    p = conn.execute("SELECT * FROM periods WHERE id=?", (p["id"],)).fetchone()
    return jsonify({**dict(p), **_period_state(p)})


@app.route("/api/employees/<int:emp_id>/summary")
def employee_summary(emp_id):
    """Totals for one employee. Each day counts once: if two sheets cover the
    same day, the approved one wins, then the newest. خصم/حافز/مواصلات are one
    amount per sheet, counted in the range where that sheet ENDS - so a sheet
    spanning two months is never counted in both."""
    start = _iso(request.args["start"], "تاريخ البداية") if request.args.get("start") else None
    end = _iso(request.args["end"], "تاريخ النهاية") if request.args.get("end") else None
    lo, hi = start or "0000-01-01", end or "9999-12-31"
    # حسابات counts final (approved) numbers only
    only_approved = " AND p.status='approved'" if g.user["role"] == "accountant" else ""
    conn = get_conn()
    emp = conn.execute(
        """SELECT e.*, lt.name as type_name FROM employees e
           JOIN logbook_types lt ON lt.id = e.logbook_type_id WHERE e.id=?""",
        (emp_id,),
    ).fetchone()
    if not emp:
        return not_found("هذا الموظف لم يعد موجوداً")

    best = {}
    for r in conn.execute(
        """SELECT a.date, a.status, a.sahar_hours, p.status AS pstatus, p.id AS pid
           FROM attendance a JOIN periods p ON p.id = a.period_id
           WHERE a.employee_id=? AND a.date BETWEEN ? AND ? AND a.date BETWEEN p.start_date AND p.end_date"""
        + only_approved,
        (emp_id, lo, hi),
    ):
        rank = (r["pstatus"] == "approved", r["pid"])
        if r["date"] not in best or rank > best[r["date"]][0]:
            best[r["date"]] = (rank, r)
    status_counts = Counter(r["status"] for _, r in best.values() if r["status"])
    total_sahar_hours = sum(r["sahar_hours"] or 0 for _, r in best.values())

    extra_rows = conn.execute(
        """SELECT pee.*, p.start_date, p.end_date FROM period_employee_extra pee
           JOIN periods p ON p.id = pee.period_id
           WHERE pee.employee_id=? AND p.end_date BETWEEN ? AND ?""" + only_approved + """
           ORDER BY p.start_date DESC""",
        (emp_id, lo, hi),
    ).fetchall()
    total_khasm = sum(r["khasm"] or 0 for r in extra_rows)
    total_hafez = sum(r["hafez"] or 0 for r in extra_rows)
    total_transport = sum(r["transport"] or 0 for r in extra_rows)
    entries = [
        {
            "period_id": r["period_id"],
            "start_date": r["start_date"],
            "end_date": r["end_date"],
            "khasm": r["khasm"],
            "hafez": r["hafez"],
            "transport": r["transport"],
            "notes": r["notes"],
        }
        for r in extra_rows
        if r["khasm"] or r["hafez"] or r["transport"] or r["notes"]
    ]

    scan_counts = None
    if "scanner" in auth.user_caps(g.user):
        bounds = conn.execute(
            "SELECT MIN(start_date) s, MAX(end_date) e FROM periods WHERE logbook_type_id=?",
            (emp["logbook_type_id"],),
        ).fetchone()
        s_start = max(lo, bounds["s"]) if bounds["s"] else None
        s_end = min(hi, bounds["e"]) if bounds["e"] else None
        if s_start and s_end and s_start <= s_end:
            found, _ = _scan_flags(conn, [(emp_id, emp["logbook_type_id"])], s_start, s_end)
            scan_counts = {code: 0 for code in scan_check.LABELS}
            for code in found.values():
                scan_counts[code] += 1

    return jsonify(
        {
            "employee": {"id": emp["id"], "name": emp["name"], "type_name": emp["type_name"], "job_title": emp["job_title"],
                         "scanner_exempt": bool(emp["scanner_exempt"])},
            "status_counts": dict(status_counts),
            "total_sahar_hours": total_sahar_hours,
            "total_khasm": total_khasm,
            "total_hafez": total_hafez,
            "total_transport": total_transport,
            "entries": entries,
            "scan_counts": scan_counts,
        }
    )


@app.route("/api/periods/<int:period_id>/export")
def export_period(period_id):
    conn = get_conn()
    p = _export_row(conn, period_id)
    if not p:
        return not_found("هذا السجل لم يعد موجوداً")
    return send_file(_period_workbook(conn, p), as_attachment=True, download_name=_export_name(p), mimetype=XLSX_MIME)


@app.route("/api/periods/export_zip")
def export_periods_zip():
    """السجلات -> "تصدير Excel (المحدد)": the ticked sheets, each as its own
    Excel (same as its تصدير button), in one ZIP."""
    try:
        ids = list(dict.fromkeys(int(x) for x in request.args.get("ids", "").split(",") if x.strip()))
    except ValueError:
        return bad_request("بيانات الطلب غير صحيحة")
    if not ids:
        return bad_request("علّم على السجلات الأول")
    if len(ids) > 200:
        return bad_request("كتير أوي مرة واحدة - اختار لحد 200 سجل")
    conn = get_conn()
    rows = [_export_row(conn, i) for i in ids]
    if any(r is None for r in rows):
        return not_found("في سجل من المحدد لم يعد موجوداً - حدّث الصفحة")
    if not all(auth.can_see_type(conn, g.user, r["logbook_type_id"]) for r in rows):
        return jsonify({"error": "في سجل مش ضمن الأقسام المسموحة لك"}), 403
    if g.user["role"] == "accountant" and any(r["status"] != "approved" for r in rows):
        return jsonify({"error": "في سجل لسه متعتمدش - الحسابات بتشوف السجلات المعتمدة بس"}), 403
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for n, r in enumerate(rows, start=1):
            z.writestr(f"{n:02d}_{_export_name(r)}".translate(_FILENAME_BAD), _period_workbook(conn, r).getvalue())
    buf.seek(0)
    return send_file(buf, as_attachment=True, mimetype="application/zip",
                     download_name=f"سجلات_{len(rows)}_{date.today().isoformat()}.zip")


def _export_row(conn, period_id):
    return conn.execute(
        """SELECT p.*, lt.name as type_name FROM periods p
           JOIN logbook_types lt ON lt.id = p.logbook_type_id WHERE p.id=?""",
        (period_id,),
    ).fetchone()


def _period_workbook(conn, p):
    """One saved sheet as the filled Excel (fingerprint marks only for users with fingerprint access)."""
    period_id = p["id"]
    employees_rows = _sheet_employees(conn, p)
    attendance_rows = conn.execute(
        "SELECT * FROM attendance WHERE period_id=?", (period_id,)
    ).fetchall()
    extra_rows = conn.execute(
        "SELECT * FROM period_employee_extra WHERE period_id=?", (period_id,)
    ).fetchall()

    attendance = {(r["employee_id"], r["date"]): {"status": r["status"], "sahar_hours": r["sahar_hours"]} for r in attendance_rows}
    extra = {
        r["employee_id"]: {
            "khasm": r["khasm"],
            "hafez": r["hafez"],
            "transport": r["transport"],
            "notes": r["notes"],
        }
        for r in extra_rows
    }
    title = p["type_name"] + (f" - {p['title']}" if p["title"] else "")
    approved = p["status"] == "approved"
    approval_note = None if approved else         f"غير معتمد - حالة السجل: {workflow.STATUS_LABELS.get(p['status'], p['status'])}"
    if "scanner" not in auth.user_caps(g.user):
        found, scan_note = None, None
        buf = build_workbook(COMPANY_NAME, title, parse_date(p["start_date"]), parse_date(p["end_date"]),
                             employees_rows, attendance, extra, approval_note=approval_note)
        return buf
    found, scan_ctx = _scan_flags(
        conn, [(e["id"], p["logbook_type_id"]) for e in employees_rows], p["start_date"], p["end_date"],
        written={k: v["status"] or "" for k, v in attendance.items()},
    )
    missing = scan_check.to_ranges(set(scan_check.dates_between(p["start_date"], p["end_date"])) - scan_ctx["covered"])
    if not scan_ctx["covered"]:
        scan_note = "تنبيه: هذا السجل لم يُراجَع على البصمة - لا توجد بيانات بصمة لأيامه."
    elif missing:
        fmt = lambda d: f"{d[8:10]}/{d[5:7]}"
        scan_note = "تنبيه: لا توجد بيانات بصمة لأيام (لم تُراجَع): " + "، ".join(
            fmt(a) if a == b else f"من {fmt(a)} إلى {fmt(b)}" for a, b in missing)
    else:
        scan_note = None
    buf = build_workbook(
        COMPANY_NAME,
        title,
        parse_date(p["start_date"]),
        parse_date(p["end_date"]),
        employees_rows,
        attendance,
        extra,
        scan_flags=found,
        scan_note=scan_note,
        approval_note=approval_note,
    )
    return buf


def _export_name(p):
    prefix = "" if p["status"] == "approved" else "غير_معتمد_"
    return f"{prefix}{p['type_name']}_{p['start_date']}_الى_{p['end_date']}.xlsx"


@app.route("/api/template")
def download_template():
    try:
        type_id = int(request.args["logbook_type_id"])
        start = request.args["start_date"]
        end = request.args["end_date"]
        start_d, end_d = parse_date(start), parse_date(end)
    except (KeyError, ValueError):
        return bad_request("بيانات الطلب غير صحيحة")
    title = clean_name(request.args.get("title"))
    _check_range(start_d.isoformat(), end_d.isoformat())

    conn = get_conn()
    t = conn.execute("SELECT * FROM logbook_types WHERE id=?", (type_id,)).fetchone()
    if not t:
        return not_found("نوع السجل غير موجود")
    _check_worker_dates(conn, t["period_kind"], start_d.isoformat(), end_d.isoformat())
    made = _make_template(conn, t, start_d, end_d, title)
    if not made:
        return bad_request("لا يوجد موظفون في هذا القسم لإنشاء نموذج لهم")
    buf, fname = made
    return send_file(buf, as_attachment=True, download_name=fname, mimetype=XLSX_MIME)



def _make_template(conn, t, start_d, end_d, title):
    """One section's blank form -> (buffer, filename), or None if it has no employees."""
    employees_rows = conn.execute(
        "SELECT * FROM employees WHERE logbook_type_id=? AND active=1 ORDER BY sort_order, id",
        (t["id"],),
    ).fetchall()
    if not employees_rows:
        return None
    display_title = t["name"] + (f" - {title}" if title else "")
    buf = build_template(COMPANY_NAME, display_title, start_d, end_d, employees_rows,
                         t["id"], title, STATUSES, WEEKEND_STATUSES, WEEKEND_WORKER_STATUSES,
                         status_locked=_worker_status_locked())
    return buf, f"نموذج_{t['name']}_{start_d.isoformat()}_الى_{end_d.isoformat()}.xlsx"


class _ImportProblem(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _parse_filled(conn, file_obj):
    """Read one filled form. Raises _ImportProblem with a user-facing message.

    Rows are read by the employee list stored inside the form itself (so removing
    someone from the app after the form went out can't shift the rows), every
    employee must belong to the form's section, and every cell is validated."""
    try:
        wb, type_id, start_date, end_date, title, meta_emps = read_meta(file_obj)
    except ImportError_ as e:
        raise _ImportProblem(str(e))
    t = conn.execute("SELECT * FROM logbook_types WHERE id=?", (type_id,)).fetchone()
    if not t:
        raise _ImportProblem("نوع السجل المرتبط بهذا الملف لم يعد موجوداً في البرنامج", 404)
    if not auth.can_see_type(conn, g.user, type_id):
        raise _ImportProblem("الملف ده لقسم مش ضمن الأقسام المسموحة لك", 403)

    ids = [e["id"] for e in meta_emps]
    known = {r["id"]: r for r in conn.execute(
        "SELECT id, name, logbook_type_id, active FROM employees WHERE id IN ({})".format(",".join("?" * len(ids))), ids)}
    if any(r["logbook_type_id"] != type_id for r in known.values()):
        raise _ImportProblem("الملف فيه موظفين مش من القسم ده - نزّل نموذج جديد من البرنامج.")
    # removed (or deleted) since the form went out: their rows are skipped, not saved
    keep = [e for e in meta_emps if e["id"] in known and known[e["id"]]["active"]]
    skipped = [e["name"] or str(e["id"]) for e in meta_emps if e not in keep]
    if not keep:
        raise _ImportProblem("كل الموظفين في هذا الملف لم يعودوا موجودين في البرنامج")
    try:
        attendance_entries, extra_entries = extract_data(
            wb, parse_date(start_date), parse_date(end_date), meta_emps, {e["id"] for e in keep},
            STATUSES, WEEKEND_STATUSES, WEEKEND_WORKER_STATUSES,
            {r[0] for r in conn.execute("SELECT id FROM employees WHERE works_weekends=1")},
            guard_statuses=statuses.GUARD_STATUSES,
            read_status=not _worker_status_locked())
    except ImportError_ as e:
        raise _ImportProblem(str(e))
    # added to the section after the form went out - not in this file
    in_file = {e["id"] for e in meta_emps}
    missing = [r["name"] for r in conn.execute(
        "SELECT id, name FROM employees WHERE logbook_type_id=? AND active=1 ORDER BY sort_order, id", (type_id,))
        if r["id"] not in in_file]
    existing = conn.execute(
        "SELECT * FROM periods WHERE logbook_type_id=? AND start_date=? AND end_date=? AND title=?",
        (type_id, start_date, end_date, title)).fetchone()
    return {
        "type": t, "start_date": start_date, "end_date": end_date, "title": title,
        "employees": [{"id": e["id"], "name": known[e["id"]]["name"]} for e in keep],
        "attendance_entries": attendance_entries, "extra_entries": extra_entries,
        "skipped": skipped, "missing": missing, "existing": existing,
    }


@app.route("/api/import", methods=["POST"])
def import_filled_template():
    """Read-only: parses the uploaded file and hands the data back to the
    browser to show in the grid. Nothing is written to the database here -
    only pressing "حفظ البيانات" afterwards saves it, same as typing it in by
    hand. This also means re-importing a file never silently overwrites
    anything already saved without the admin reviewing and pressing save.
    """
    if "file" not in request.files:
        return jsonify({"error": "لم يتم إرسال ملف"}), 400
    try:
        parsed = _parse_filled(get_conn(), request.files["file"])
    except _ImportProblem as e:
        return jsonify({"error": str(e)}), e.status
    ex = parsed["existing"]
    if ex and not workflow.can_edit(g.user["role"], ex["status"]):
        return jsonify({"error": "الفترة دي محفوظة قبل كده و" + workflow.locked_message(ex["status"])}), 409

    attendance = {}
    for e in parsed["attendance_entries"]:
        attendance.setdefault(e["employee_id"], {})[e["date"]] = {
            "status": e["status"], "sahar_hours": e["sahar_hours"]
        }
    extra = {
        e["employee_id"]: {
            "khasm": e["khasm"], "hafez": e["hafez"], "transport": e["transport"], "notes": e["notes"]
        }
        for e in parsed["extra_entries"]
    }
    return jsonify(
        {
            "ok": True,
            "logbook_type_id": parsed["type"]["id"],
            "type_name": parsed["type"]["name"],
            "start_date": parsed["start_date"],
            "end_date": parsed["end_date"],
            "title": parsed["title"],
            "employees": parsed["employees"],
            "attendance": attendance,
            "extra": extra,
            "skipped": parsed["skipped"],
            "missing": parsed["missing"],
            "existing_period": {**dict(ex), **_period_state(ex)} if ex else None,
        }
    )


# ---------------------------------------------------------------- bulk forms

_FILENAME_BAD = str.maketrans({c: "_" for c in '\\/:*?"<>|'})


def _bulk_upload_files():
    """Every uploaded file, with any .zip opened up -> [(name, bytes)]."""
    out = []
    for f in request.files.getlist("files"):
        data = f.read()
        if data[:2] == b"PK" and f.filename.lower().endswith(".zip"):
            try:
                with zipfile.ZipFile(io.BytesIO(data)) as z:
                    for info in z.infolist():
                        base = info.filename.rsplit("/", 1)[-1]
                        if not info.is_dir() and base.lower().endswith(".xlsx") and not base.startswith("~$"):
                            out.append((base, z.read(info)))
            except zipfile.BadZipFile:
                out.append((f.filename, b""))
        elif not f.filename.rsplit("/", 1)[-1].startswith("~$"):  # skip Excel's temporary lock files
            out.append((f.filename.rsplit("/", 1)[-1], data))
    return out


def _bulk_parse(conn):
    """Parse every uploaded form. One section+dates can only come from one file -
    a second copy is reported instead of silently overwriting the first."""
    results, seen = [], {}
    for name, data in _bulk_upload_files():
        item = {"file": name, "ok": False}
        try:
            p = _parse_filled(conn, io.BytesIO(data))
        except _ImportProblem as e:
            item["error"] = str(e)
            results.append(item)
            continue
        key = (p["type"]["id"], p["start_date"], p["end_date"], p["title"])
        if key in seen:
            item["error"] = f"نفس القسم والفترة موجودين في ملف تاني ({seen[key]})"
            results.append(item)
            continue
        seen[key] = name
        existing = p["existing"]
        if existing and not workflow.can_edit(g.user["role"], existing["status"]):
            item["error"] = workflow.locked_message(existing["status"])
            results.append(item)
            continue
        overlap = None if existing else _overlapping(conn, *key)
        if overlap:
            item["error"] = _overlap_message(overlap)
            results.append(item)
            continue
        if not existing:
            try:
                _check_worker_dates(conn, p["type"]["period_kind"], p["start_date"], p["end_date"])
            except BadInput as e:
                item["error"] = str(e)
                results.append(item)
                continue
        item.update({
            "ok": True, "section": p["type"]["name"], "logbook_type_id": p["type"]["id"],
            "start_date": p["start_date"], "end_date": p["end_date"], "title": p["title"],
            "employees": len(p["employees"]),
            "filled_days": sum(1 for e in p["attendance_entries"] if e["status"]),
            "total_days": len(p["employees"]) * len(scan_check.dates_between(p["start_date"], p["end_date"])),
            "extra_rows": len(p["extra_entries"]),
            "updates_existing": existing is not None,
            "skipped": p["skipped"], "missing": p["missing"],
            "_parsed": p,
        })
        results.append(item)
    return results


@app.route("/api/bulk_template")
def bulk_template():
    """Blank forms for many sections at once, as one ZIP (one Excel per section).
    2-week and monthly sections can start on different dates but share one end date."""
    try:
        ids = [int(x) for x in request.args.get("section_ids", "").split(",") if x]
        end_d = parse_date(request.args["end"])
        starts = {k: parse_date(request.args[f"{k}_start"]) if request.args.get(f"{k}_start") else None
                  for k in ("biweekly", "monthly")}
    except (KeyError, ValueError):
        return bad_request("بيانات الطلب غير صحيحة")
    title = clean_name(request.args.get("title"))
    if not ids:
        return bad_request("اختر قسم واحد على الأقل")
    conn = get_conn()
    types = [conn.execute("SELECT * FROM logbook_types WHERE id=?", (i,)).fetchone() for i in ids]
    if any(t is None for t in types):
        return not_found("قسم غير موجود")
    if not all(auth.can_see_type(conn, g.user, t["id"]) for t in types):
        return jsonify({"error": "في قسم مش ضمن الأقسام المسموحة لك"}), 403
    for kind, label in (("biweekly", "الأسبوعين"), ("monthly", "الشهرية")):
        if any(t["period_kind"] == kind for t in types):
            if not starts[kind]:
                return bad_request(f"اختر تاريخ بداية الأقسام {label}")
            if end_d < starts[kind]:
                return bad_request(f"تاريخ النهاية لازم يكون بعد تاريخ بداية الأقسام {label}")
            _check_range(starts[kind].isoformat(), end_d.isoformat())
            _check_worker_dates(conn, kind, starts[kind].isoformat(), end_d.isoformat())

    buf, skipped, count = io.BytesIO(), [], 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for n, t in enumerate(types, start=1):
            made = _make_template(conn, t, starts[t["period_kind"]], end_d, title)
            if not made:
                skipped.append(t["name"])
                continue
            form, fname = made
            z.writestr(f"{n:02d}_{fname}".translate(_FILENAME_BAD), form.getvalue())
            count += 1
        if skipped:
            z.writestr("اقرأني - أقسام بدون موظفين.txt",
                       "الأقسام دي ملهاش موظفين فمتعملش لها نموذج:\r\n" + "\r\n".join(skipped))
    if not count:
        return bad_request("الأقسام المختارة مفيهاش موظفين")
    buf.seek(0)
    return send_file(buf, as_attachment=True, mimetype="application/zip",
                     download_name=f"نماذج_{count}_قسم_حتى_{end_d.isoformat()}.zip")


@app.route("/api/bulk_import/preview", methods=["POST"])
def bulk_import_preview():
    """Read-only: what each uploaded form contains. Nothing is saved here."""
    results = _bulk_parse(get_conn())
    if not results:
        return bad_request("اختر ملفات النماذج المعبأة (Excel) أو ملف مضغوط فيه النماذج")
    for r in results:
        r.pop("_parsed", None)
    return jsonify({"files": results})


@app.route("/api/bulk_import/save", methods=["POST"])
def bulk_import_save():
    """Save every valid uploaded form in one go. Each file is authoritative for
    its section + dates: a cell left blank in the file is saved blank, exactly
    like pressing Save on the grid."""
    # "selected": positions (in the preview table's order) of the files ticked to save;
    # missing = all of them
    try:
        selected = json.loads(request.form["selected"]) if "selected" in request.form else None
    except ValueError:
        raise BadInput("بيانات الطلب غير صحيحة")
    if selected is not None and (not isinstance(selected, list) or not all(_is_id(i) for i in selected)):
        raise BadInput("بيانات الطلب غير صحيحة")
    conn = get_conn()
    conn.execute("BEGIN IMMEDIATE")  # checks and writes of every file as one step
    results = _bulk_parse(conn)
    saved = []
    for i, r in enumerate(results):
        p = r.pop("_parsed", None)
        if not r["ok"]:
            continue
        if selected is not None and i not in selected:
            r["not_selected"] = True
            continue
        tid = p["type"]["id"]
        row = p["existing"]
        pid = row["id"] if row else _new_period(conn, tid, p["title"], p["start_date"], p["end_date"])
        filled = {(e["employee_id"], e["date"]): e for e in p["attendance_entries"]}
        days = scan_check.dates_between(p["start_date"], p["end_date"])
        upsert_attendance(conn, pid, [
            filled.get((emp["id"], d), {"employee_id": emp["id"], "date": d, "status": None, "sahar_hours": None})
            for emp in p["employees"] for d in days
        ])
        extra = {e["employee_id"]: e for e in p["extra_entries"]}
        upsert_extra(conn, pid, [
            extra.get(emp["id"], {"employee_id": emp["id"], "khasm": None, "hafez": None, "transport": None, "notes": None})
            for emp in p["employees"]
        ])
        sheet_fill.apply_to_sheets(conn, period_ids=[pid])
        r["period_id"] = pid
        r["saved"] = True
        saved.append(r)
    conn.commit()
    return jsonify({"saved": len(saved), "files": results})


# ---------------------------------------------------------------- approval path

@app.route("/api/periods/workflow", methods=["POST"])
def period_workflow():
    """Send / forward / return / approve / reopen one or more sheets.
    All-or-nothing: if any sheet can't take the action, nothing changes."""
    data = _json(dict)
    action = data.get("action")
    ids = data.get("period_ids")
    note = clean_name(data.get("note"))
    spec = workflow.ACTIONS.get(action) if isinstance(action, str) else None
    if not spec or g.user["role"] not in spec[0]:
        return jsonify({"error": "مش مسموح لك بالعملية دي"}), 403
    roles, _, to_status, note_required, label = spec
    froms = workflow.froms_for(action, g.user["role"])
    if not isinstance(ids, list) or not ids or not all(_is_id(i) for i in ids):
        return bad_request("اختر سجل واحد على الأقل")
    if note_required and not note:
        return bad_request(f"اكتب السبب / الملاحظة ({label})")
    conn = get_conn()
    # locked from the checks to the change: an approve and a send-back pressed
    # at the same moment can't both "win"
    conn.execute("BEGIN IMMEDIATE")
    rows = []
    for pid in dict.fromkeys(ids):
        p = conn.execute(
            "SELECT p.*, lt.name type_name FROM periods p JOIN logbook_types lt ON lt.id=p.logbook_type_id WHERE p.id=?",
            (pid,),
        ).fetchone()
        if not p:
            return not_found("سجل من السجلات المختارة لم يعد موجوداً")
        if not auth.can_see_type(conn, g.user, p["logbook_type_id"]):
            return jsonify({"error": "القسم ده مش ضمن الأقسام المسموحة لك"}), 403
        if p["status"] not in froms:
            return jsonify({"error": f"سجل {p['type_name']} ({p['start_date']} - {p['end_date']}) حالته "
                                     f"\"{workflow.STATUS_LABELS.get(p['status'], p['status'])}\" ومينفعش \"{label}\""}), 409
        rows.append(p)
    for p in rows:
        workflow.record(conn, p["id"], p["status"], to_status, action, note, g.user)
    conn.commit()
    return jsonify({"ok": True, "changed": len(rows), "status": to_status,
                    "status_label": workflow.STATUS_LABELS[to_status]})


# ---------------------------------------------------------------- payroll report

PAYROLL_MAX_DAYS = 93


@app.route("/api/payroll")
def payroll_report():
    """What to pay, from approved sheets only (see payroll.py). Like the forms:
    biweekly_start / monthly_start (each section counts from its kind's start)
    and one end; "start" alone sets both. format=xlsx downloads Excel."""
    end = _iso(request.args.get("end"), "تاريخ النهاية")
    starts = {}
    for kind in ("biweekly", "monthly"):
        raw = request.args.get(f"{kind}_start") or request.args.get("start")
        if raw:
            starts[kind] = _iso(raw, "تاريخ البداية")
            if end < starts[kind]:
                raise BadInput("تاريخ النهاية لازم يكون بعد تاريخ البداية")
            if (date.fromisoformat(end) - date.fromisoformat(starts[kind])).days + 1 > PAYROLL_MAX_DAYS:
                raise BadInput(f"التقرير مينفعش يكون أطول من {PAYROLL_MAX_DAYS} يوم")
    try:
        ids = {int(x) for x in request.args.get("section_ids", "").split(",") if x.strip()}
    except ValueError:
        raise BadInput("بيانات الطلب غير صحيحة")
    conn = get_conn()
    allowed = auth.allowed_type_ids(conn, g.user)
    types = db.in_group_order(conn.execute("SELECT * FROM logbook_types ORDER BY sort_order, id"))
    if ids:
        if not ids <= {t["id"] for t in types}:
            return not_found("قسم غير موجود")
        if allowed is not None and not ids <= allowed:
            return jsonify({"error": "في قسم مش ضمن الأقسام المسموحة لك"}), 403
        types = [t for t in types if t["id"] in ids]
    else:
        types = [t for t in types if allowed is None or t["id"] in allowed]
    if not types:
        raise BadInput("اختر قسم واحد على الأقل")
    for kind, label in (("biweekly", "الأسبوعين"), ("monthly", "الشهرية")):
        if kind not in starts and any(t["period_kind"] == kind for t in types):
            raise BadInput(f"اختر تاريخ بداية الأقسام {label}")

    scan = None
    if "scanner" in auth.user_caps(g.user):
        def scan(emp_types, written, start):
            return _scan_flags(conn, emp_types, start, end, written=written)[0]
    report = payroll.build(conn, starts, end, types, workflow.STATUS_LABELS, scan)
    start = report["start_date"]
    if request.args.get("format") == "xlsx":
        if not report["sections"]:
            raise BadInput("مفيش ولا قسم من المختارين ليه سجل معتمد في الفترة دي - مفيش حاجة تتصدّر")
        return send_file(build_payroll_workbook(COMPANY_NAME, report), as_attachment=True,
                         download_name=f"مرتبات_{start}_الى_{end}.xlsx", mimetype=XLSX_MIME)
    return jsonify(report)


# ---------------------------------------------------------------- backup copies
#
# A copy of the database on another computer (the server's own backups sit on
# the same disk as the data). backup_copy.ps1 on the other computer pulls one
# from /api/backup/pull, authorised by the backup key - shown to مدير only and
# sent in a header, never in the URL. مدير can also download one by hand.

def _backup_key():
    """The weekly copy's key. It's made on the development PC by
    build_for_server.bat and dropped into the server's backups folder by
    update_server.bat - never shown in the app. None = copy not set up yet."""
    path = Path(os.environ.get("ATTENDANCE_BACKUP_DIR") or db.DATA_DIR / "backups") / "backup_key"
    try:
        key = path.read_text().strip()
    except OSError:
        return None
    return key if len(key) >= 32 else None


def _backup_response():
    data = db.snapshot_bytes()
    resp = send_file(io.BytesIO(data), as_attachment=True, mimetype="application/octet-stream",
                     download_name=f"attendance-{datetime.now():%Y-%m-%d_%H%M}.db")
    resp.headers["X-Backup-SHA256"] = hashlib.sha256(data).hexdigest()  # lets the copy be verified
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/backup/pull")
def backup_pull():
    """Public route for the automatic copy; the key in the X-Backup-Key header is
    the only way in. Wrong keys count toward the same limit as wrong passwords."""
    ip = request.remote_addr or "?"
    if len(_recent_fails(ip)) >= LOGIN_MAX_FAILS:
        return jsonify({"error": "محاولات كتير غلط - استنى ربع ساعة"}), 429
    given = request.headers.get("X-Backup-Key", "")
    expected = _backup_key()
    if not expected:
        return jsonify({"error": "النسخ الاحتياطي على جهاز تاني لسه متجهزش على السيرفر"}), 503
    if not given or not hmac.compare_digest(given, expected):
        with _login_lock:
            _login_fails.setdefault(ip, []).append(time.time())
        return jsonify({"error": "مفتاح النسخ الاحتياطي غلط"}), 403
    return _backup_response()


# ---------------------------------------------------------------- fingerprint machine

def _period_dates(conn, type_id, start, end):
    days = set()
    for r in conn.execute(
        "SELECT start_date, end_date FROM periods WHERE logbook_type_id=? AND NOT (end_date < ? OR start_date > ?)",
        (type_id, start, end),
    ):
        days.update(scan_check.dates_between(max(r["start_date"], start), min(r["end_date"], end)))
    return days


def _scan_flags(conn, emp_types, start, end, written=None):
    """emp_types: [(employee_id, logbook_type_id)]. Only days inside a saved period of
    the employee's section are judged - before a sheet is saved there's nothing
    written to compare against, so every scan would falsely look "unrecorded"."""
    ids = [eid for eid, _ in emp_types]
    ctx = scan_check.load_context(conn, ids, start, end)
    if written is None:
        written = scan_check.written_statuses(conn, ids, start, end)
    found, period_days = {}, {}
    for eid, tid in emp_types:
        if tid not in period_days:
            period_days[tid] = _period_dates(conn, tid, start, end)
        sub = dict(ctx, covered=ctx["covered"] & period_days[tid])
        found.update(scan_check.flags(sub, [eid], start, end, written))
    return found, ctx


def _active_employees(conn, type_id=None):
    sql = """SELECT e.id, e.name, e.logbook_type_id, e.scanner_exempt, lt.name AS type_name
             FROM employees e JOIN logbook_types lt ON lt.id = e.logbook_type_id WHERE e.active=1"""
    params = ()
    if type_id:
        sql += " AND e.logbook_type_id=?"
        params = (type_id,)
    sql += " ORDER BY lt.sort_order, lt.id, e.sort_order, e.id"
    allowed = auth.allowed_type_ids(conn, g.user)
    return [dict(r) for r in conn.execute(sql, params) if allowed is None or r["logbook_type_id"] in allowed]


def _date_range_args():
    try:
        start, end = request.args["start"], request.args["end"]
        a, b = parse_date(start), parse_date(end)
        if b < a or not (2000 <= a.year and b.year <= 2100):  # a typo'd year (0001 / 9999) must not loop or overflow
            return None
        return start, end
    except (KeyError, ValueError):
        return None


def _read_scanner_upload():
    if "file" not in request.files:
        raise ScannerFileError("لم يتم إرسال ملف")
    return parse_scanner_file(request.files["file"].read())


@app.route("/api/scanner/preview", methods=["POST"])
def scanner_preview():
    """Read-only: parse the machine file and suggest a name match for each machine
    name. Nothing is saved until /api/scanner/save."""
    try:
        events = _read_scanner_upload()
    except ScannerFileError as e:
        return bad_request(str(e))
    conn = get_conn()
    emps = _active_employees(conn)
    aliases = {r["scanner_name"]: r["employee_id"] for r in conn.execute("SELECT * FROM scanner_aliases")}

    per_name = {}
    for e in events:
        s = per_name.setdefault(e["name"], {"events": 0, "in": set(), "out": set()})
        s["events"] += 1
        s[e["kind"]].add(e["date"])
    names = sorted(per_name)
    suggestions = suggest_matches(names, emps, aliases)
    matched = {eid for eid, _ in suggestions.values() if eid}
    dates = sorted(e["date"] for e in events)

    return jsonify({
        "start_date": dates[0],
        "end_date": dates[-1],
        "total_events": len(events),
        "names": [
            {
                "scanner_name": n,
                "events": per_name[n]["events"],
                "days": len(per_name[n]["in"] | per_name[n]["out"]),
                "out_only_days": len(per_name[n]["out"] - per_name[n]["in"]),
                "employee_id": suggestions[n][0],
                "confidence": suggestions[n][1],
            }
            for n in names
        ],
        "employees": [{"id": e["id"], "name": e["name"], "type_name": e["type_name"]} for e in emps],
        "unscanned_employees": [
            {"id": e["id"], "name": e["name"], "type_name": e["type_name"], "scanner_exempt": bool(e["scanner_exempt"])}
            for e in emps if e["id"] not in matched
        ],
    })


@app.route("/api/scanner/save", methods=["POST"])
def scanner_save():
    try:
        events = _read_scanner_upload()
        mapping = json.loads(request.form.get("mapping") or "{}")
        exempt_ids = json.loads(request.form.get("exempt") or "[]")
    except ScannerFileError as e:
        return bad_request(str(e))
    except ValueError:
        return bad_request("بيانات الطلب غير صحيحة")
    if not isinstance(mapping, dict) or not isinstance(exempt_ids, list) or \
            not all(v is None or _is_id(v) for v in mapping.values()):
        return bad_request("بيانات الطلب غير صحيحة")

    conn = get_conn()
    valid_ids = {e["id"] for e in _active_employees(conn)}
    for name, eid in mapping.items():
        if eid is not None and eid not in valid_ids:
            return bad_request(f"الموظف المختار لـ \"{name}\" لم يعد موجوداً")

    for name, eid in mapping.items():
        conn.execute(
            """INSERT INTO scanner_aliases(scanner_name, employee_id) VALUES (?,?)
               ON CONFLICT(scanner_name) DO UPDATE SET employee_id=excluded.employee_id""",
            (name, eid),
        )
    inserted = 0
    for e in events:
        eid = mapping.get(e["name"])
        if eid:
            cur = conn.execute(
                "INSERT OR IGNORE INTO scan_events(employee_id, date, time, kind) VALUES (?,?,?,?)",
                (eid, e["date"], e["time"], e["kind"]),
            )
            inserted += cur.rowcount
    for eid in exempt_ids:
        if eid in valid_ids:
            conn.execute("UPDATE employees SET scanner_exempt=1 WHERE id=?", (eid,))
    dates = sorted(e["date"] for e in events)
    conn.execute(
        "INSERT INTO scan_imports(start_date, end_date, source_name) VALUES (?,?,?)",
        (dates[0], dates[-1], request.files["file"].filename),
    )
    sheet_fill.fill_from_scans(conn)  # the sheets fill themselves (حضور for who scanned)
    conn.commit()
    mapped = sum(1 for e in events if mapping.get(e["name"]))
    return jsonify({
        "ok": True,
        "inserted": inserted,
        "already_saved": mapped - inserted,
        "ignored_names": sorted(n for n, eid in mapping.items() if eid is None),
        "start_date": dates[0],
        "end_date": dates[-1],
    })


def _import_days_alone(conn, imp):
    """Days of this machine file that no OTHER imported file covers - deleting
    the file removes the scans of exactly these days."""
    others = set()
    for r in conn.execute("SELECT start_date, end_date FROM scan_imports WHERE id != ?", (imp["id"],)):
        others.update(scan_check.dates_between(r["start_date"], r["end_date"]))
    return [d for d in scan_check.dates_between(imp["start_date"], imp["end_date"]) if d not in others]


@app.route("/api/scanner/imports")
def scanner_imports():
    """The machine files imported so far, newest first, with how many scans each
    one alone holds (what deleting it would remove)."""
    conn = get_conn()
    out = []
    for imp in conn.execute("SELECT * FROM scan_imports WHERE source_name IS NOT ? ORDER BY id DESC",
                            (device_sync.SOURCE_NAME,)):
        alone = _import_days_alone(conn, imp)
        n = 0
        for i in range(0, len(alone), 500):
            chunk = alone[i:i + 500]
            n += conn.execute(f"SELECT COUNT(*) FROM scan_events WHERE date IN ({','.join('?' * len(chunk))})",
                              chunk).fetchone()[0]
        out.append({**dict(imp), "days": len(scan_check.dates_between(imp["start_date"], imp["end_date"])),
                    "days_alone": len(alone), "scans_alone": n})
    return jsonify(out)


@app.route("/api/scanner/imports/<int:import_id>", methods=["DELETE"])
def scanner_import_detail(import_id):
    """Delete an imported machine file: its scans go, except on days another
    imported file also covers (those scans still belong to that file). Name
    links and manual confirmations are kept."""
    conn = get_conn()
    conn.execute("BEGIN IMMEDIATE")
    imp = conn.execute("SELECT * FROM scan_imports WHERE id=?", (import_id,)).fetchone()
    if not imp:
        return not_found("الملف ده اتمسح قبل كده")
    if imp["source_name"] == device_sync.SOURCE_NAME:
        return bad_request("ده مش ملف - دي بيانات جهاز البصمة نفسه وبتتحدث لوحدها كل ليلة")
    alone = _import_days_alone(conn, imp)
    removed = 0
    for d in alone:
        removed += conn.execute("DELETE FROM scan_events WHERE date=?", (d,)).rowcount
    conn.execute("DELETE FROM scan_imports WHERE id=?", (import_id,))
    conn.commit()
    return jsonify({"ok": True, "scans_removed": removed, "days_removed": len(alone)})


# ---------------------------------------------------------------- fingerprint device (automatic pull)

def _device_settings_json(conn):
    s = device_sync.get_settings(conn)
    out = {k: s[k] for k in device_sync.EDITABLE if k != "device_comm_key"}
    out["has_comm_key"] = s["device_comm_key"] not in ("", "0")
    out["encodings"] = device_sync.ENCODINGS
    return out


@app.route("/api/device/settings", methods=["GET", "PUT"])
def device_settings():
    conn = get_conn()
    if request.method == "PUT":
        try:
            device_sync.save_settings(conn, _json())
        except device_sync.SettingsError as e:
            return bad_request(str(e))
        conn.commit()
    return jsonify(_device_settings_json(conn))


@app.route("/api/device/status")
def device_status():
    return jsonify(device_sync.status(get_conn()))


@app.route("/api/device/pull", methods=["POST"])
def device_pull():
    """"سحب الآن" - read the device now (the same thing the nightly pull does)."""
    conn = get_conn()
    result = device_sync.pull(conn, trigger="manual", user_name=g.user["display_name"])
    return jsonify({**result, "status": device_sync.status(conn)}), (200 if result["ok"] else 502)


@app.route("/api/device/unlinked")
def device_unlinked():
    """Names on the device not linked to an employee yet, with a suggested match."""
    conn = get_conn()
    users = device_sync.unlinked_users(conn)
    linked = {r[0] for r in conn.execute("SELECT employee_id FROM scanner_aliases WHERE employee_id IS NOT NULL")}
    emps = _active_employees(conn)
    free = [e for e in emps if e["id"] not in linked]
    suggestions = suggest_matches([u["key"] for u in users], free, {})
    for u in users:
        u["employee_id"], u["confidence"] = suggestions.get(u["key"], (None, "none"))
    return jsonify({
        "users": users,
        "employees": [{"id": e["id"], "name": e["name"], "type_name": e["type_name"],
                       "linked": e["id"] in linked} for e in emps],
    })


@app.route("/api/device/link", methods=["POST"])
def device_link():
    """{links: {device name: employee_id | null}} - null = "not one of ours, ignore".
    The person's stored punches show up in the review right away."""
    data = _json()
    links = data.get("links")
    if not isinstance(links, dict) or not links or not all(v is None or _is_id(v) for v in links.values()):
        return bad_request("بيانات الطلب غير صحيحة")
    conn = get_conn()
    valid = {e["id"] for e in _active_employees(conn)}
    known = {u["key"] for u in device_sync.unlinked_users(conn)}
    for name, eid in links.items():
        if name not in known:
            return bad_request(f"الاسم \"{name}\" مش موجود في الأسماء اللي محتاجة ربط (يمكن اتربط خلاص)")
        if eid is not None and eid not in valid:
            return bad_request(f"الموظف المختار لـ \"{name}\" مش موجود أو مش ضمن أقسامك")
    for name, eid in links.items():
        conn.execute(
            """INSERT INTO scanner_aliases(scanner_name, employee_id) VALUES (?,?)
               ON CONFLICT(scanner_name) DO UPDATE SET employee_id=excluded.employee_id""",
            (name, eid),
        )
    pins = {pin for pin, name in device_sync.user_names(conn).items()
            if device_sync.device_key(pin, name) in links}
    added = device_sync.materialize(conn, only_pins=pins)
    sheet_fill.fill_from_scans(conn)  # their scanned days -> حضور in the sheets
    conn.commit()
    return jsonify({"ok": True, "linked": sum(1 for v in links.values() if v), "added_scans": added})


@app.route("/api/device/mapping", methods=["GET", "PUT"])
def device_mapping():
    """Device number -> name -> employee, to view and fix by hand."""
    conn = get_conn()
    if request.method == "PUT":
        data = _json()
        link = data.get("link")
        if not (link is None or link == "ignore" or _is_id(link)):
            return bad_request("بيانات الطلب غير صحيحة")
        if _is_id(link) and link not in {e["id"] for e in _active_employees(conn)}:
            return bad_request("الموظف المختار مش موجود أو مش ضمن أقسامك")
        try:
            added = device_sync.set_mapping(conn, data.get("pin", ""), data.get("name", ""), link)
        except device_sync.SettingsError as e:
            return bad_request(str(e))
        sheet_fill.fill_from_scans(conn)
        conn.commit()
        return jsonify({"ok": True, "added_scans": added})
    emps = _active_employees(conn)
    return jsonify({
        "rows": device_sync.mapping_rows(conn),
        "employees": [{"id": e["id"], "name": e["name"], "type_name": e["type_name"]} for e in emps],
    })


@app.route("/api/device/mapping/<pin>", methods=["DELETE"])
def device_mapping_delete(pin):
    conn = get_conn()
    try:
        device_sync.delete_mapping(conn, pin)
    except device_sync.SettingsError as e:
        return bad_request(str(e))
    conn.commit()
    return jsonify({"ok": True})


@app.route("/api/device/pulls")
def device_pulls():
    """Every pull from the device: when, automatic or by whom, what it brought."""
    return jsonify(device_sync.pulls_list(get_conn()))


@app.route("/api/device/pulls/<int:pull_id>", methods=["DELETE"])
def device_pull_delete(pull_id):
    conn = get_conn()
    try:
        result = device_sync.delete_pull(conn, pull_id)
    except device_sync.SettingsError as e:
        return bad_request(str(e))
    conn.commit()
    return jsonify({"ok": True, **result})


# ---------------------------------------------------------------- company buses

@app.route("/api/bus_report")
def bus_report():
    """When each bus arrived / left each day, from its riders' fingerprints."""
    rng = _date_range_args()
    if not rng:
        return bad_request("اختر تاريخ البداية والنهاية")
    start, end = rng
    if (date.fromisoformat(end) - date.fromisoformat(start)).days > 62:
        return bad_request("التقرير لحد شهرين بس في المرة")
    conn = get_conn()
    s = device_sync.get_settings(conn)
    window, min_group = int(s["bus_window_min"] or 10), int(s["bus_min_group"] or 3)
    only = request.args.get("bus_id", type=int)
    return jsonify({**bus_times.report(conn, start, end, window, min_group, only_bus=only,
                                       on_time_by=_bus_on_time_by(s)),
                    "window": window, "min_group": min_group})


def _bus_on_time_by(s):
    """A bus is on time when it arrives by the work start + grace (the lateness setting)."""
    rule = device_sync.work_start_minutes(s)
    return rule[0] + rule[1] if rule else None


@app.route("/api/buses", methods=["GET", "POST"])
def buses():
    conn = get_conn()
    if request.method == "POST":
        name = clean_name(_json().get("name"))
        if not name:
            return bad_request("اكتب اسم الخط")
        n = conn.execute("SELECT COALESCE(MAX(sort_order), -1) + 1 FROM buses").fetchone()[0]
        conn.execute("INSERT INTO buses(name, sort_order) VALUES (?,?)", (name, n))
        conn.commit()
    return jsonify({
        "buses": [dict(r) for r in conn.execute("SELECT id, name FROM buses ORDER BY sort_order, id")],
        "employees": [{"id": e["id"], "name": e["name"], "type_name": e["type_name"], "bus_id": e["bus_id"]}
                      for e in conn.execute(
                          """SELECT e.id, e.name, e.bus_id, lt.name type_name FROM employees e
                             JOIN logbook_types lt ON lt.id = e.logbook_type_id WHERE e.active=1
                             ORDER BY e.bus_id IS NULL, e.bus_id, lt.sort_order, e.sort_order, e.id""")],
    })


@app.route("/api/buses/<int:bus_id>", methods=["PUT", "DELETE"])
def bus_detail(bus_id):
    conn = get_conn()
    if not conn.execute("SELECT 1 FROM buses WHERE id=?", (bus_id,)).fetchone():
        return not_found("الخط ده مش موجود")
    if request.method == "DELETE":
        conn.execute("UPDATE employees SET bus_id=NULL WHERE bus_id=?", (bus_id,))
        conn.execute("DELETE FROM buses WHERE id=?", (bus_id,))
    else:
        name = clean_name(_json().get("name"))
        if not name:
            return bad_request("اكتب اسم الخط")
        conn.execute("UPDATE buses SET name=? WHERE id=?", (name, bus_id))
    conn.commit()
    return jsonify({"ok": True})


@app.route("/api/buses/rider", methods=["PUT"])
def bus_rider():
    """{employee_id, bus_id | null} - which bus an employee comes on."""
    data = _json()
    emp_id, bus_id = data.get("employee_id"), data.get("bus_id")
    if not _is_id(emp_id) or not (bus_id is None or _is_id(bus_id)):
        return bad_request("بيانات الطلب غير صحيحة")
    conn = get_conn()
    if bus_id is not None and not conn.execute("SELECT 1 FROM buses WHERE id=?", (bus_id,)).fetchone():
        return not_found("الخط ده مش موجود")
    if not conn.execute("UPDATE employees SET bus_id=? WHERE id=? AND active=1", (bus_id, emp_id)).rowcount:
        return not_found("الموظف ده مش موجود")
    conn.commit()
    return jsonify({"ok": True})


# ---------------------------------------------------------------- sheets filled from the fingerprint

_sheet_for = sheet_fill.sheet_for


@app.route("/api/resolve")
def resolve_list():
    """"يتسجل" in تقرير البصمة: every work day of every employee with what the
    fingerprint says, what's written now (the sheet, else the day saved in
    day_status) and what will be saved (حضور for whoever scanned, if nothing is
    written). "pending" = saved in the database, no sheet has it yet."""
    start, end = _report_range()
    conn = get_conn()
    type_id = request.args.get("logbook_type_id", type=int)
    return jsonify(_resolve_data(conn, start, end, _fingerprint_data(conn, start, end, type_id, every_day=True)))


def _resolve_data(conn, start, end, fp):
    """The "يتسجل" rows from the every-day fingerprint data (see resolve_list)."""
    types = {r["id"]: r for r in conn.execute("SELECT * FROM logbook_types")}
    emp_type = {r["id"]: r["logbook_type_id"] for r in conn.execute("SELECT id, logbook_type_id FROM employees")}
    weekenders = {r[0] for r in conn.execute("SELECT id FROM employees WHERE works_weekends=1")}
    sheets, rows, skipped, sheet_cells = {}, [], [], {}
    saved_days = {(r[0], r[1]): r[2] for r in conn.execute(
        "SELECT employee_id, date, status FROM day_status WHERE date BETWEEN ? AND ?", (start, end))}
    for e in fp["employees"]:
        if e.get("note"):  # exempt / not on the device: nothing to judge
            skipped.append(f"{e['name']} ({e['note']})")
            continue
        tid = emp_type[e["id"]]
        for x in e.get("days") or []:
            weekend = date.fromisoformat(x["date"]).weekday() in WEEKEND_WEEKDAYS
            # Fri/Sat are listed even with no fingerprint: someone may have worked and
            # forgotten to scan (اضافى / سفر / مأمورية picked by hand)
            if x["code"] in ("off", "no_data") and not weekend:
                continue
            key = (tid, x["date"])
            if key not in sheets:
                sheets[key] = _sheet_for(conn, tid, x["date"])
            p = sheets[key]
            # scanned, or confirmed by hand (تأكيد يدوي) -> present
            scanned = bool(x.get("in") or x.get("out")) or x["code"] == "override"
            written = x.get("written") or ""  # sheet value, else the saved day (written_statuses)
            if p and p["id"] not in sheet_cells:
                sheet_cells[p["id"]] = {(r[0], r[1]): r[2] for r in conn.execute(
                    "SELECT employee_id, date, status FROM attendance WHERE period_id=?", (p["id"],))}
            pending = bool(written) and saved_days.get((e["id"], x["date"])) == written and not (
                p and sheet_cells[p["id"]].get((e["id"], x["date"])) == written)
            if weekend and e["id"] not in weekenders:  # his day off: اضافى if he scanned
                choices, auto = list(WEEKEND_STATUSES), "اضافى"
            elif weekend:
                choices, auto = list(statuses.WEEKEND_WORKER_STATUSES), "حضور"
            else:
                choices, auto = ["حضور"] + statuses.NO_SCAN_REASONS + (
                    statuses.GUARD_STATUSES if e["id"] in weekenders else []), "حضور"
            rows.append({
                "employee_id": e["id"], "name": e["name"], "section": types[tid]["name"], "logbook_type_id": tid,
                "date": x["date"], "code": x["code"], "in": x.get("in"), "out": x.get("out"),
                "late_min": x.get("late_min"), "written": written,
                "suggested": written or (auto if scanned else ""),
                "choices": choices if written in choices or not written else choices + [written],
                "period_id": p["id"] if p else None,
                "pending": pending,  # saved in the database, no sheet has it yet
                "locked": (workflow.locked_message(p["status"]) if p and not workflow.can_edit(g.user["role"], p["status"])
                           else None),
            })
    return {"rows": rows, "skipped": skipped,
            "covered_days": fp["covered_days"], "not_covered_ranges": fp["not_covered_ranges"],
            "late_rule": fp["late_rule"], "reasons": statuses.NO_SCAN_REASONS}


WEEKEND_FORGOT = "اشتغل يوم الجمعة/السبت ونسي البصمة (من تقرير البصمة)"


def _weekend_forgot_scan(conn, emp_id, day, status):
    """Fri/Sat picked in تقرير البصمة as worked (اضافى / حضور) with no fingerprint:
    confirmed by hand, so it isn't shown red as "مكتوب حضور بدون بصمة". Changing
    or undoing the pick removes only this automatic confirmation."""
    if date.fromisoformat(day).weekday() not in WEEKEND_WEEKDAYS:
        return
    scanned = conn.execute("SELECT 1 FROM scan_events WHERE employee_id=? AND date=?", (emp_id, day)).fetchone()
    if status in scan_check.PRESENT_STATUSES and not scanned:
        conn.execute("""INSERT INTO scan_overrides(employee_id, date, reason, created_by) VALUES (?,?,?,?)
                        ON CONFLICT(employee_id, date) DO NOTHING""", (emp_id, day, WEEKEND_FORGOT, g.user["display_name"]))
    else:
        conn.execute("DELETE FROM scan_overrides WHERE employee_id=? AND date=? AND reason=?", (emp_id, day, WEEKEND_FORGOT))


@app.route("/api/resolve", methods=["POST"])
def resolve_save():
    """{entries: [{employee_id, date, status}]} - status "" = undo (the saved
    day is forgotten and that day's cell in the sheet emptied). Each day is saved in the
    database (day_status) and, when a sheet already covers that day, written
    into it too. Never creates a sheet: a sheet made later picks the saved days
    up in its empty cells. Only the status (sahar etc. stay). All or nothing."""
    if "edit" not in auth.user_caps(g.user):
        return jsonify({"error": "التسجيل في السجل للمشرف والمدير بس"}), 403
    entries = _json(dict).get("entries")
    if not isinstance(entries, list) or not entries:
        raise BadInput("مفيش تغييرات تتحفظ")
    conn = get_conn()
    conn.execute("BEGIN IMMEDIATE")
    emps = {r["id"]: r for r in conn.execute("SELECT id, logbook_type_id, works_weekends FROM employees")}
    in_sheets = pending = undone = 0
    for en in entries:
        if not isinstance(en, dict) or not _is_id(en.get("employee_id")) or en["employee_id"] not in emps:
            raise BadInput("بيانات الطلب غير صحيحة")
        emp = emps[en["employee_id"]]
        if not auth.can_see_type(conn, g.user, emp["logbook_type_id"]):
            return jsonify({"error": "في موظف مش ضمن الأقسام المسموحة لك"}), 403
        d = _iso(en.get("date"))
        status = en.get("status")
        if status is not None and not isinstance(status, str):
            raise BadInput("بيانات الطلب غير صحيحة")
        status = (status or "").strip()
        p = _sheet_for(conn, emp["logbook_type_id"], d)
        if p and not workflow.can_edit(g.user["role"], p["status"]):
            return jsonify({"error": workflow.locked_message(p["status"]) + f" (يوم {d})"}), 409
        if not status:  # undo: forget the saved day and empty that day's cell in the sheet
            conn.execute("DELETE FROM day_status WHERE employee_id=? AND date=?", (emp["id"], d))
            _weekend_forgot_scan(conn, emp["id"], d, "")
            if p:
                conn.execute("UPDATE attendance SET status=NULL WHERE period_id=? AND employee_id=? AND date=?",
                             (p["id"], emp["id"], d))
            undone += 1
            continue
        if date.fromisoformat(d).weekday() not in WEEKEND_WEEKDAYS:
            allowed = statuses.workday_statuses(emp["works_weekends"])
        else:
            allowed = statuses.WEEKEND_WORKER_STATUSES if emp["works_weekends"] else WEEKEND_STATUSES
        if status not in allowed:
            raise BadInput(f"\"{status}\" مش حالة مسموحة يوم {d}")
        sheet_fill.record(conn, emp["id"], d, status, "manual", g.user["display_name"])
        _weekend_forgot_scan(conn, emp["id"], d, status)
        if p:
            conn.execute(
                """INSERT INTO attendance(period_id, employee_id, date, status) VALUES (?,?,?,?)
                   ON CONFLICT(period_id, employee_id, date) DO UPDATE SET status=excluded.status""",
                (p["id"], emp["id"], d, status))
            in_sheets += 1
        else:
            pending += 1
    conn.commit()
    return jsonify({"ok": True, "saved": in_sheets + pending, "in_sheets": in_sheets, "pending": pending,
                    "undone": undone})


# ---------------------------------------------------------------- one section, any dates, as a logsheet

@app.route("/api/section_view")
def section_view():
    """السجلات -> "عرض قسم لأي فترة": a section's days for any dates, laid out
    like the sheet grid (view only). Each day = the sheet's cell (newest sheet
    if two cover it), else the day saved in the program (day_status). حسابات
    only sees approved sheets. Fingerprint colors only with fingerprint access."""
    type_id = request.args.get("logbook_type_id", type=int)
    if not type_id:
        raise BadInput("اختر القسم")
    start, end = _report_range()
    conn = get_conn()
    t = conn.execute("SELECT * FROM logbook_types WHERE id=?", (type_id,)).fetchone()
    if not t:
        return not_found("هذا القسم لم يعد موجوداً")
    accountant = g.user["role"] == "accountant"
    sheets = [dict(r) for r in conn.execute(
        """SELECT * FROM periods WHERE logbook_type_id=? AND NOT (end_date < ? OR start_date > ?)
           ORDER BY created_at, id""", (type_id, start, end)) if not accountant or r["status"] == "approved"]
    ids = [p_["id"] for p_ in sheets]
    cells, extra = {}, {}
    if ids:
        marks = ",".join("?" * len(ids))
        order = {pid: i for i, pid in enumerate(ids)}  # later sheets win on overlap
        rows = sorted(conn.execute(
            f"SELECT * FROM attendance WHERE period_id IN ({marks}) AND date BETWEEN ? AND ?", (*ids, start, end)),
            key=lambda r: order[r["period_id"]])
        for r in rows:
            if r["status"] or r["sahar_hours"] is not None:
                cells.setdefault(r["employee_id"], {})[r["date"]] = {
                    "status": r["status"] or "", "sahar": r["sahar_hours"], "from": "sheet"}
        for r in conn.execute(f"SELECT * FROM period_employee_extra WHERE period_id IN ({marks})", ids):
            x = extra.setdefault(r["employee_id"], {"khasm": 0, "hafez": 0, "transport": 0, "notes": []})
            for k in ("khasm", "hafez", "transport"):
                x[k] += r[k] or 0
            if r["notes"]:
                x["notes"].append(r["notes"])
    if not accountant:
        for r in conn.execute(
            """SELECT ds.* FROM day_status ds JOIN employees e ON e.id = ds.employee_id
               WHERE e.logbook_type_id=? AND ds.date BETWEEN ? AND ?""", (type_id, start, end)):
            c = cells.setdefault(r["employee_id"], {}).get(r["date"])
            if r["status"] and (not c or not c["status"]):
                cells[r["employee_id"]][r["date"]] = {"status": r["status"], "sahar": c["sahar"] if c else None,
                                                      "from": "saved"}
    emps = [dict(r) for r in conn.execute(
        """SELECT id, name, job_title, works_weekends, scanner_exempt FROM employees
           WHERE logbook_type_id=? AND (active=1 OR id IN (SELECT employee_id FROM attendance a
                 JOIN periods p ON p.id=a.period_id WHERE p.logbook_type_id=? AND a.date BETWEEN ? AND ?))
           ORDER BY sort_order, id""", (type_id, type_id, start, end))]
    eids = [e["id"] for e in emps]
    ctx = scan_check.load_context(conn, eids, start, end) if eids else None
    hidden = 0
    if ctx and not accountant:
        # Didn't scan, nobody resolved it, and the sheet only says حضور/اضافى (e.g. the
        # old default) -> shown empty. Only on days with fingerprint data, for people
        # on the fingerprint; anything else written (غياب, إجازة...) is shown as is.
        manual = {(r[0], r[1]) for r in conn.execute(
            "SELECT employee_id, date FROM day_status WHERE source='manual' AND date BETWEEN ? AND ?", (start, end))}
        linked = _linked_employee_ids(conn)
        for e in emps:
            if e["scanner_exempt"] or e["id"] not in linked:
                continue
            for d, c in (cells.get(e["id"]) or {}).items():
                if (c["status"] in scan_check.PRESENT_STATUSES and d in ctx["covered"]
                        and not ctx["scans"].get((e["id"], d)) and (e["id"], d) not in ctx["overrides"]
                        and (e["id"], d) not in manual):
                    c["status"] = ""
                    hidden += 1
    flags = {}
    if "scanner" in auth.user_caps(g.user) and ctx:
        written = {(eid, d): c["status"] for eid, days in cells.items() for d, c in days.items()}
        for (eid, d), code in scan_check.flags(ctx, eids, start, end, written).items():
            flags.setdefault(eid, {})[d] = code
    return jsonify({
        "section": t["name"], "type_id": type_id, "start": start, "end": end,
        "employees": emps, "cells": cells, "extra": {k: {**v, "notes": " / ".join(v["notes"])} for k, v in extra.items()},
        "flags": flags,
        "hidden_present": hidden,  # days shown empty: the sheet says حضور but there's no scan
        "sheets": [{"id": p_["id"], "start_date": p_["start_date"], "end_date": p_["end_date"], "title": p_["title"],
                    "status_label": workflow.STATUS_LABELS.get(p_["status"], p_["status"])} for p_ in sheets],
    })


# Fingerprint report codes (per person per day)
REPORT_LABELS = {
    "present": "حضر",
    "late": "متأخر",
    "out_only": "بصمة انصراف بس",
    "no_scan": "مبصمش",
    "excused": "مبصمش - مكتوب له",
    "override": "مؤكد يدوياً",
    "off_day": "بصم يوم أجازة",
    # only in one person's day-by-day view
    "off": "أجازة",
    "no_data": "مفيش بيانات من الجهاز",
}


def _report_range():
    rng = _date_range_args()
    if not rng:
        raise BadInput("اختر تاريخ البداية والنهاية")
    start, end = rng
    if (date.fromisoformat(end) - date.fromisoformat(start)).days > 62:
        raise BadInput("التقرير لحد شهرين بس في المرة")
    return start, end


@app.route("/api/fingerprint_report")
def fingerprint_report():
    """What the machine says, per employee: one day (times) or a week/month
    (counts). Works from the scans alone - no saved sheet needed. Days with no
    machine data are reported as such, never counted as absence."""
    start, end = _report_range()
    one = request.args.get("employee_id", type=int)  # one person's day-by-day view
    type_id = request.args.get("logbook_type_id", type=int)
    conn = get_conn()
    if request.args.get("with_resolve") == "1" and not one:
        # the screen's one request: the report and (مشرف / مدير) the "يتسجل" rows, computed once
        full = _fingerprint_data(conn, start, end, type_id, every_day=True)
        data = _report_view(full)
        if "edit" in auth.user_caps(g.user):
            data["resolve"] = _resolve_data(conn, start, end, full)
        return jsonify(data)
    data = _fingerprint_data(conn, start, end, type_id, one=one)
    if data is None:
        return not_found("الموظف ده مش موجود أو مش ضمن أقسامك")
    return jsonify(data)


def _fingerprint_data(conn, start, end, type_id=None, one=None, every_day=False):
    """The fingerprint report's numbers. one: a single employee (None if not
    allowed). one / every_day: list every day of the range, days off and days
    with no device data included (the day-by-day views and the Excel file)."""
    full = bool(one) or every_day
    s = device_sync.get_settings(conn)
    late_rule = device_sync.work_start_minutes(s)
    emps = _active_employees(conn, type_id)
    if one:
        emps = [e for e in emps if e["id"] == one]
        if not emps:
            return None
    ids = [e["id"] for e in emps]
    ctx = scan_check.load_context(conn, ids, start, end)
    written = scan_check.written_statuses(conn, ids, start, end)
    weekenders = {r[0] for r in conn.execute("SELECT id FROM employees WHERE works_weekends=1")}
    all_times = {}
    if one:
        for r in conn.execute("SELECT date, time, kind FROM scan_events WHERE employee_id=? AND date BETWEEN ? AND ? ORDER BY time",
                              (one, start, end)):
            all_times.setdefault(r["date"], []).append({"time": r["time"], "kind": r["kind"]})
    linked = _linked_employee_ids(conn)
    times = {}
    if ids:
        marks = ",".join("?" * len(ids))
        for r in conn.execute(
            f"""SELECT employee_id, date, kind, MIN(time) first, MAX(time) last FROM scan_events
                WHERE employee_id IN ({marks}) AND date BETWEEN ? AND ? GROUP BY employee_id, date, kind""",
            (*ids, start, end),
        ):
            t = times.setdefault((r["employee_id"], r["date"]), {})
            t["in" if r["kind"] == "in" else "out"] = r["first"] if r["kind"] == "in" else r["last"]
    days = scan_check.dates_between(start, end)
    covered = [d for d in days if d in ctx["covered"]]

    def minutes(hhmm):
        return int(hhmm[:2]) * 60 + int(hhmm[3:5])

    rows = []
    for e in emps:
        eid = e["id"]
        if (e["scanner_exempt"] or eid not in linked) and not full:
            rows.append({"id": eid, "name": e["name"], "type_name": e["type_name"],
                         "skipped": "مستثنى من البصمة" if e["scanner_exempt"] else "مش مربوط بالجهاز"})
            continue
        counts = {code: 0 for code in REPORT_LABELS}
        late_minutes, out_days = 0, []
        for d in (days if full else covered):
            t = times.get((eid, d), {})
            off = date.fromisoformat(d).weekday() in (4, 5) and eid not in weekenders
            status = written.get((eid, d), "")
            late = None
            if d not in ctx["covered"]:  # (only in the every-day views)
                code = "off" if off and not all_times.get(d) else "no_data"
                out_days.append({"date": d, "code": code, "written": status, "times": all_times.get(d, [])})
                continue
            if (eid, d) in ctx["overrides"] and not t.get("in"):
                code = "override"
            elif t.get("in"):
                code = "off_day" if off else "present"
                if not off and late_rule and minutes(t["in"]) > late_rule[0] + late_rule[1]:
                    code, late = "late", minutes(t["in"]) - late_rule[0]
                    late_minutes += late
            elif t.get("out"):
                code = "off_day" if off else "out_only"
            elif off:
                if full:
                    out_days.append({"date": d, "code": "off", "written": status, "times": []})
                continue
            elif status and status not in scan_check.PRESENT_STATUSES:
                code = "excused"
            else:
                code = "no_scan"
            counts[code] += 1
            out_days.append({"date": d, "code": code, "in": t.get("in"), "out": t.get("out"),
                             "late_min": late, "written": status, "times": all_times.get(d, []),
                             "override_reason": ctx["overrides"].get((eid, d))})
        rows.append({"id": eid, "name": e["name"], "type_name": e["type_name"], "counts": counts,
                     "late_minutes": late_minutes, "days": out_days,
                     "note": ("مستثنى من البصمة" if e["scanner_exempt"] else
                              "مش مربوط بجهاز البصمة" if eid not in linked else None)})
    return {
        "start": start, "end": end, "labels": REPORT_LABELS, "employees": rows,
        "covered_days": len(covered), "days": len(days),
        "not_covered_ranges": scan_check.to_ranges(set(days) - set(covered)),
        "late_rule": {"start": s["work_start"], "grace": int(s["late_grace_min"] or 0)} if late_rule else None,
        # just the last pull (the full device status - unlinked numbers etc. - is the device card's job)
        "last_sync_at": s["last_sync_at"], "last_sync_ok": s["last_sync_ok"] == "1",
    }


def _report_view(fp):
    """The report as fingerprint_report sends it, made from the every-day data
    (so one calculation serves the report and "يتسجل"): people not on the
    fingerprint are listed as skipped, and days off / days with no machine data
    are left out - exactly what _fingerprint_data(every_day=False) returns."""
    rows = []
    for e in fp["employees"]:
        if e.get("note"):
            rows.append({"id": e["id"], "name": e["name"], "type_name": e["type_name"],
                         "skipped": "مستثنى من البصمة" if e["note"] == "مستثنى من البصمة" else "مش مربوط بالجهاز"})
            continue
        rows.append({**e, "days": [x for x in e["days"] if x["code"] not in ("off", "no_data")]})
    return {**fp, "employees": rows}


@app.route("/api/fingerprint_export")
def fingerprint_export():
    """Excel of the fingerprint report + bus times (the same numbers as the
    screens): one day -> who came / didn't with times; longer -> one summary sheet."""
    start, end = _report_range()
    conn = get_conn()
    type_id = request.args.get("logbook_type_id", type=int)
    fp = _fingerprint_data(conn, start, end, type_id, every_day=True)
    s = device_sync.get_settings(conn)
    window, min_group = int(s["bus_window_min"] or 10), int(s["bus_min_group"] or 3)
    on_time_by = _bus_on_time_by(s)
    bus = bus_times.report(conn, start, end, window, min_group, on_time_by=on_time_by)
    bus_people = []
    for b in bus["buses"]:
        bus_people += bus_times.report(conn, start, end, window, min_group, only_bus=b["id"],
                                       on_time_by=on_time_by)["days"]
    section = None
    if type_id:
        row = conn.execute("SELECT name FROM logbook_types WHERE id=?", (type_id,)).fetchone()
        section = row["name"] if row else None
    emp_bus = {r["id"]: r["name"] for r in conn.execute(
        "SELECT e.id, b.name FROM employees e JOIN buses b ON b.id = e.bus_id WHERE e.active=1")}
    if start == end:  # one day: buses, who came (with times), who didn't
        buf = report_export.build_day(COMPANY_NAME, start, section, fp, bus, bus_people, emp_bus)
        name = f"تقرير_البصمة_يوم_{start}.xlsx"
        return send_file(buf, as_attachment=True, download_name=name, mimetype=XLSX_MIME)
    # week / month: one summary sheet - buses per day + one row per employee
    buf = report_export.build_period(COMPANY_NAME, start, end, section, fp, bus, bus_people, emp_bus,
                                     {"window": window, "min_group": min_group})
    name = f"ملخص_البصمة_والأتوبيسات_{start}_الى_{end}.xlsx"
    return send_file(buf, as_attachment=True, download_name=name, mimetype=XLSX_MIME)


def _linked_employee_ids(conn):
    """Employees the machine knows (a confirmed name link, or any scan on record).
    Anyone else would show every day as "no scan" - which really means "not
    linked yet", so it's reported separately."""
    linked = {r["employee_id"] for r in
              conn.execute("SELECT employee_id FROM scanner_aliases WHERE employee_id IS NOT NULL")}
    linked |= {r["employee_id"] for r in conn.execute("SELECT DISTINCT employee_id FROM scan_events")}
    return linked


@app.route("/api/scan_status")
def scan_status():
    """Raw machine data for the entry grid - classification happens in the browser
    so it reacts live to unsaved edits."""
    rng = _date_range_args()
    if not rng:
        return bad_request("بيانات الطلب غير صحيحة")
    start, end = rng
    conn = get_conn()
    emps = _active_employees(conn, request.args.get("logbook_type_id", type=int))
    ctx = scan_check.load_context(conn, [e["id"] for e in emps], start, end)
    out = {e["id"]: {"exempt": e["id"] in ctx["exempt"], "days": {}, "overrides": {}} for e in emps}
    for (eid, d), s in ctx["scans"].items():
        out[eid]["days"][d] = s
    for (eid, d), reason in ctx["overrides"].items():
        out[eid]["overrides"][d] = reason
    linked = _linked_employee_ids(conn)
    for eid in out:
        out[eid]["linked"] = eid in linked
    return jsonify({"covered": sorted(ctx["covered"]), "employees": out})


# Days the comparison can't judge, shown only in the "كل الأيام" view.
REVIEW_EXTRA_LABELS = {
    "no_data": "مفيش بيانات بصمة لليوم ده",
    "off": "أجازة",
    "off_day": "بصم يوم أجازة",
    "no_sheet": "مفيش سجل مكتوب لليوم ده",
}


@app.route("/api/scan_review")
def scan_review():
    rng = _date_range_args()
    if not rng:
        return bad_request("اختر تاريخ البداية والنهاية")
    start, end = rng
    if (date.fromisoformat(end) - date.fromisoformat(start)).days > 400:
        return bad_request("الفترة طويلة أوي - اختار لحد سنة في المرة")
    conn = get_conn()
    emps = _active_employees(conn, request.args.get("logbook_type_id", type=int))
    found, ctx = _scan_flags(conn, [(e["id"], e["logbook_type_id"]) for e in emps], start, end)
    written = scan_check.written_statuses(conn, [e["id"] for e in emps], start, end)

    # What was actually compared. A day is only judged when it's both in a saved
    # log sheet AND covered by a machine file - anything else must be reported,
    # never silently skipped (otherwise mismatched dates look like "all good").
    sheet_days = set()
    for tid in {e["logbook_type_id"] for e in emps}:
        sheet_days |= _period_dates(conn, tid, start, end)
    covered = ctx["covered"]
    scanned_days = {d for (_, d) in ctx["scans"]}
    linked = _linked_employee_ids(conn)
    all_days = request.args.get("all") == "1"  # every day with its times, not only the problems

    # arrival (first حضور) / departure (last انصراف) per person per day, and lateness
    ids = [e["id"] for e in emps]
    times = {}
    if ids:
        marks = ",".join("?" * len(ids))
        for r in conn.execute(
            f"""SELECT employee_id, date, kind, MIN(time) first, MAX(time) last FROM scan_events
                WHERE employee_id IN ({marks}) AND date BETWEEN ? AND ? GROUP BY employee_id, date, kind""",
            (*ids, start, end),
        ):
            times.setdefault((r["employee_id"], r["date"]), {})[r["kind"]] = r["first"] if r["kind"] == "in" else r["last"]
    late_rule = device_sync.work_start_minutes(device_sync.get_settings(conn))
    weekenders = {r[0] for r in conn.execute("SELECT id FROM employees WHERE works_weekends=1")}

    def day_row(eid, d, code):
        t = times.get((eid, d), {})
        late = None
        if late_rule and t.get("in"):
            m = int(t["in"][:2]) * 60 + int(t["in"][3:5])
            if m > late_rule[0] + late_rule[1]:
                late = m - late_rule[0]
        return {
            "date": d, "status": written.get((eid, d), ""), "code": code,
            "label": REVIEW_EXTRA_LABELS.get(code) or scan_check.LABELS[code],
            "scan_in": "in" in t, "scan_out": "out" in t, "in": t.get("in"), "out": t.get("out"), "late_min": late,
            "override_reason": ctx["overrides"].get((eid, d)), "override_by": ctx["override_by"].get((eid, d)),
        }

    result = []
    for e in emps:
        days = []
        counts = {code: 0 for code in scan_check.LABELS}
        for (eid, d), code in sorted(found.items()):
            if eid != e["id"]:
                continue
            counts[code] += 1
            if code == "ok" and not all_days:
                continue
            if not all_days:
                days.append(day_row(eid, d, code))
        if all_days:
            for d in scan_check.dates_between(start, end):
                code = found.get((e["id"], d))
                if not code:
                    off = date.fromisoformat(d).weekday() in (4, 5) and e["id"] not in weekenders
                    has_scan = bool(times.get((e["id"], d)))
                    code = ("off" if off and not has_scan else
                            "no_data" if d not in covered else
                            "off_day" if off else "no_sheet")
                days.append(day_row(e["id"], d, code))
        result.append({
            "id": e["id"], "name": e["name"], "type_name": e["type_name"],
            "exempt": bool(e["scanner_exempt"]), "linked": e["id"] in linked,
            "counts": counts, "days": days,
        })
    ranges = [dict(r) for r in conn.execute(
        "SELECT start_date, end_date, source_name, imported_at FROM scan_imports ORDER BY id DESC LIMIT 5")]
    return jsonify({
        "employees": result, "labels": scan_check.LABELS, "scan_imports": ranges,
        "covered_days": len(covered),
        "sheet_days": len(sheet_days),
        "checked_days": len(sheet_days & covered),
        # sheet saved, but no machine data for these days
        "no_scan_data_ranges": scan_check.to_ranges(sheet_days - covered),
        # machine has scans, but no saved sheet for these days
        "no_sheet_ranges": scan_check.to_ranges((covered & scanned_days) - sheet_days),
    })


@app.route("/api/scan_overrides", methods=["POST", "DELETE"])
def scan_overrides():
    data = _json(dict)
    eid, day = data.get("employee_id"), data.get("date")
    try:
        parse_date(day)
    except (TypeError, ValueError):
        return bad_request("تاريخ غير صحيح")
    conn = get_conn()
    if not conn.execute("SELECT 1 FROM employees WHERE id=?", (eid,)).fetchone():
        return not_found("هذا الموظف لم يعد موجوداً")
    if request.method == "DELETE":
        conn.execute("DELETE FROM scan_overrides WHERE employee_id=? AND date=?", (eid, day))
    else:
        reason = clean_name(data.get("reason"))
        if not reason:
            return bad_request("اكتب سبب التأكيد (مثال: حضر ونسي البصمة)")
        conn.execute(
            """INSERT INTO scan_overrides(employee_id, date, reason, created_by) VALUES (?,?,?,?)
               ON CONFLICT(employee_id, date) DO UPDATE SET reason=excluded.reason,
               created_by=excluded.created_by, created_at=datetime('now')""",
            (eid, day, reason, g.user["display_name"]),
        )
    conn.commit()
    return jsonify({"ok": True})


@app.route("/api/employees/<int:emp_id>/scanner_exempt", methods=["PUT"])
def set_scanner_exempt(emp_id):
    conn = get_conn()
    if not conn.execute("SELECT 1 FROM employees WHERE id=?", (emp_id,)).fetchone():
        return not_found("هذا الموظف لم يعد موجوداً")
    exempt = 1 if _json(dict).get("exempt") else 0
    conn.execute("UPDATE employees SET scanner_exempt=? WHERE id=?", (exempt, emp_id))
    conn.commit()
    return jsonify({"ok": True, "scanner_exempt": bool(exempt)})


if __name__ == "__main__":
    init_db()
    app.run(host="0.0.0.0", port=5000, debug=False)
