"""Login, roles and per-section access.

Every request passes through check_request() (registered as a before_request
hook in app.py). The permission each endpoint needs lives in one table below,
so the rules can be reviewed in one place instead of hunting through handlers.

Capabilities:
  view            any logged-in user (limited to their sections; حسابات only
                  ever sees approved sheets)
  enter           import / fix / save a sheet and send it on   -> all but حسابات
                  (what they may change also depends on the sheet's status,
                  see workflow.py)
  edit            type a sheet by hand, bulk forms, review      -> مشرف, مدير
  report          Excel export, summaries, payroll report       -> مشرف, مدير, حسابات
  approve         approve / return / reopen sheets              -> مدير
  manage          sections, employees, deleting, users          -> مدير
  scanner         fingerprint review and manual confirmations   -> مدير, or مشرف with "صلاحية البصمة"
  scanner_import  import the machine file (covers every section, so it also
                  needs access to all sections)
"""
from flask import g, jsonify, redirect, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

ROLES = {"admin": "مدير", "general": "مشرف عام", "supervisor": "مشرف", "worker": "عامل", "accountant": "حسابات"}
REVIEWERS = ("admin", "general", "supervisor")  # review/edit others' sheets, reports, fingerprint (if given)

PUBLIC_ENDPOINTS = {"static", "login", "logout", "setup", "app_version",
                    "backup_pull"}  # backup_pull checks its own key (the copy to another computer)

PERMISSIONS = {
    "index": {"GET": "view"},
    "me": {"GET": "view"},
    "change_own_password": {"POST": "view"},
    "mark_seen": {"POST": "view"},
    # sections & employees: مدير and مشرف عام ("people"); adding / deleting a whole
    # section needs every section ("sections"). The section check below limits the rest.
    "logbook_types": {"GET": "view", "POST": "sections"},
    "logbook_type_detail": {"PUT": "people", "DELETE": "sections"},
    "employees": {"GET": "view", "POST": "people"},
    "employee_detail": {"PUT": "people", "DELETE": "people"},
    "period_defaults": {"GET": "view"},
    "month_periods": {"GET": "view"},
    "month_period_detail": {"PUT": "periods", "DELETE": "periods"},  # مدير / مشرف عام
    "periods": {"GET": "view", "POST": "enter"},
    "period_workflow": {"POST": "enter"},
    # delete: مدير any sheet, مشرف only unsent ones (checked per sheet in app.py)
    "period_detail": {"GET": "view", "DELETE": "edit"},
    "periods_delete": {"POST": "edit"},
    "save_attendance": {"POST": "enter"},
    "save_extra": {"POST": "enter"},
    "save_sheet": {"POST": "enter"},
    "employee_summary": {"GET": "report"},
    "export_period": {"GET": "report"},
    "export_periods_zip": {"GET": "report"},  # each sheet checked in app.py
    # Excel forms (tab "التسجيل والنماذج"): مدير / مشرف عام only. عامل and مشرف make
    # their سراكى from "عرض قسم لأي فترة" (حفظ كسجل جديد).
    "download_template": {"GET": "forms"},
    "import_filled_template": {"POST": "forms"},
    "bulk_template": {"GET": "forms"},
    "bulk_import_preview": {"POST": "forms"},
    "bulk_import_save": {"POST": "forms"},
    "scanner_preview": {"POST": "scanner_import"},
    "scanner_save": {"POST": "scanner_import"},
    "scanner_imports": {"GET": "scanner"},
    "scanner_import_detail": {"DELETE": "scanner_import"},
    "scan_status": {"GET": "scanner"},
    "scan_review": {"GET": "scanner"},
    "scan_overrides": {"POST": "scanner", "DELETE": "scanner"},
    "set_scanner_exempt": {"PUT": "scanner"},
    "device_settings": {"GET": "manage", "PUT": "manage"},
    # the fingerprint device's setup (card "جهاز البصمة") is مدير only
    "device_status": {"GET": "manage"},
    "device_pull": {"POST": "pull"},  # "سحب الآن": مدير + مشرف عام (the device's setup stays مدير only)
    "device_unlinked": {"GET": "manage"},
    "device_link": {"POST": "manage"},
    "bus_report": {"GET": "scanner"},
    "fingerprint_export": {"GET": "scanner"},
    "section_view": {"GET": "view"},
    # تسجيل الحضور من البصمة (saving also needs "edit" - checked in app.py)
    "resolve_list": {"GET": "scanner"},
    "resolve_save": {"POST": "scanner"},
    "buses": {"GET": "scanner", "POST": "manage"},
    "bus_detail": {"PUT": "manage", "DELETE": "manage"},
    "bus_rider": {"PUT": "manage"},
    "device_pulls": {"GET": "manage"},
    "device_pull_delete": {"DELETE": "manage"},
    "device_mapping": {"GET": "manage", "PUT": "manage"},
    "device_mapping_delete": {"DELETE": "manage"},
    "fingerprint_report": {"GET": "scanner"},
    # users: مدير any; مشرف عام only عامل / مشرف / حسابات in his sections (checked in app.py)
    "users": {"GET": "people", "POST": "people"},
    "user_detail": {"PUT": "people"},
    "user_password": {"POST": "people"},
    "payroll_report": {"GET": "report"},
}


def hash_password(password):
    return generate_password_hash(password)


def verify_password(password_hash, password):
    return check_password_hash(password_hash, password)


def user_caps(user):
    caps = {"view"}
    if user["role"] != "accountant":
        caps.add("enter")
    if user["role"] in REVIEWERS:
        caps.add("edit")
    if user["role"] in REVIEWERS + ("accountant",):
        caps.add("report")
    if user["role"] in ("admin", "general"):
        caps.add("people")  # sections, employees and users (مشرف عام: limited, see app.py)
        caps.add("periods")  # فترات الشهور (everyone else only uses them)
        caps.add("forms")  # Excel forms - download and import
        caps.add("pull")  # pull the scans from the fingerprint device now
        if sees_all_sections(user):
            caps.add("sections")
    if user["role"] == "admin":
        caps.update({"approve", "manage", "scanner", "scanner_import"})
    if user["can_scanner"] and user["role"] in REVIEWERS:
        caps.add("scanner")
        if user["all_sections"]:
            caps.add("scanner_import")
    return caps


def sees_all_sections(user):
    return user["role"] == "admin" or bool(user["all_sections"])


def allowed_type_ids(conn, user):
    """None = every section; otherwise the set of section ids this user may see."""
    if sees_all_sections(user):
        return None
    return {r["logbook_type_id"] for r in
            conn.execute("SELECT logbook_type_id FROM user_sections WHERE user_id=?", (user["id"],))}


def can_see_type(conn, user, type_id):
    allowed = allowed_type_ids(conn, user)
    return allowed is None or type_id in allowed


def _sections_in_request(conn):
    """Section(s) a request touches, worked out from its URL / query / body."""
    types = set()
    args = request.view_args or {}
    if "type_id" in args:
        types.add(args["type_id"])
    if "emp_id" in args:
        r = conn.execute("SELECT logbook_type_id FROM employees WHERE id=?", (args["emp_id"],)).fetchone()
        if r:
            types.add(r["logbook_type_id"])
    if "period_id" in args:
        r = conn.execute("SELECT logbook_type_id FROM periods WHERE id=?", (args["period_id"],)).fetchone()
        if r:
            types.add(r["logbook_type_id"])
    tid = request.args.get("logbook_type_id", type=int)
    if tid:
        types.add(tid)
    body = request.get_json(silent=True) if request.is_json else None
    if isinstance(body, dict):
        if isinstance(body.get("logbook_type_id"), int):
            types.add(body["logbook_type_id"])
        if isinstance(body.get("employee_id"), int):
            r = conn.execute("SELECT logbook_type_id FROM employees WHERE id=?", (body["employee_id"],)).fetchone()
            if r:
                types.add(r["logbook_type_id"])
    return types


ID_KEYS = ("logbook_type_id", "employee_id", "period_id")


def _bad_ids(body):
    """An id sent as text or a decimal ("2", 2.0) would still match in SQLite but
    slip past the section check below, so ids must be real whole numbers."""
    return isinstance(body, dict) and any(
        body.get(k) is not None and (not isinstance(body[k], int) or isinstance(body[k], bool)) for k in ID_KEYS)


def _deny(status, message):
    if request.path.startswith("/api/"):
        return jsonify({"error": message}), status
    return redirect(url_for("login", next=request.path))


def check_request(conn):
    """Returns a response to short-circuit the request, or None to let it through.
    Sets g.user for handlers."""
    g.user = None
    if request.endpoint in PUBLIC_ENDPOINTS or request.endpoint is None:
        return None
    if not conn.execute("SELECT 1 FROM users LIMIT 1").fetchone():
        return _deny(401, "لازم تعمل حساب المدير الأول") if request.path.startswith("/api/") else redirect(url_for("setup"))

    uid = session.get("user_id")
    user = conn.execute("SELECT * FROM users WHERE id=? AND active=1", (uid,)).fetchone() if uid else None
    if not user or session.get("session_version") != user["session_version"]:
        session.clear()
        return _deny(401, "انتهت الجلسة - سجّل الدخول تاني")
    g.user = user

    # Every change made by the page comes from its own script, which adds this
    # header. A form or link on another site can't add it - so another page
    # open in the same browser can't make changes in the user's name.
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.path.startswith("/api/")             and request.headers.get("X-Requested-With") != "fetch":
        return jsonify({"error": "طلب غير مسموح - حدّث الصفحة وجرّب تاني"}), 403

    needed = PERMISSIONS.get(request.endpoint, {}).get(request.method)
    if needed is None:
        return jsonify({"error": "غير مسموح"}), 403  # unlisted endpoint: closed by default
    if needed not in user_caps(user):
        return jsonify({"error": "مش مسموح لك بالعملية دي"}), 403
    if request.is_json and _bad_ids(request.get_json(silent=True)):
        return jsonify({"error": "بيانات الطلب غير صحيحة"}), 400
    allowed = allowed_type_ids(conn, user)
    if allowed is not None and not _sections_in_request(conn) <= allowed:
        return jsonify({"error": "القسم ده مش ضمن الأقسام المسموحة لك"}), 403
    # حسابات works from final numbers only: a sheet that isn't approved yet can
    # still change, so it can't be opened, exported or looked into.
    if user["role"] == "accountant" and "period_id" in (request.view_args or {}):
        p = conn.execute("SELECT status FROM periods WHERE id=?", (request.view_args["period_id"],)).fetchone()
        if p and p["status"] != "approved":
            return jsonify({"error": "السجل ده لسه متعتمدش - الحسابات بتشوف السجلات المعتمدة بس"}), 403
    return None


def public_user(conn, user):
    caps = user_caps(user)
    allowed = allowed_type_ids(conn, user)
    return {
        "id": user["id"],
        "username": user["username"],
        "display_name": user["display_name"],
        "role": user["role"],
        "role_label": ROLES[user["role"]],
        "all_sections": sees_all_sections(user),
        "section_ids": None if allowed is None else sorted(allowed),
        "can": sorted(caps),
        "seen_until": user["seen_until"],
    }
