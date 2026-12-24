import math
from datetime import date, datetime, time, timedelta

from openpyxl import load_workbook

from export import COL_NAME, FIRST_DAY_COL, META_SHEET_NAME, WEEKEND_WEEKDAYS, compute_layout
from statuses import RENAMES

MAX_PERIOD_DAYS = 62
MAX_PROBLEMS_SHOWN = 15


class ImportError_(Exception):
    pass


def _as_iso(value):
    """A date from the hidden sheet as 'YYYY-MM-DD' - whether Excel kept it as
    text or someone's edit turned it into a real date."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%d").date().isoformat()
    except ValueError:
        raise ImportError_("تواريخ الفترة داخل الملف غير صحيحة - نزّل نموذج جديد من البرنامج.")


def read_meta(file_obj):
    """First pass: which section + period this file describes and which employee
    each row was made for (id + name, in sheet order), before we touch the DB."""
    try:
        wb = load_workbook(file_obj, data_only=True)
    except Exception:
        raise ImportError_("الملف ليس ملف Excel صالح.")

    if META_SHEET_NAME not in wb.sheetnames or "سجل الحضور" not in wb.sheetnames:
        raise ImportError_(
            "هذا الملف لم يتم إنشاؤه من هذا البرنامج (لا يحتوي على بيانات داخلية للتعرف عليه). "
            "استخدم زر \"تحميل نموذج Excel للتعبية\" لإنشاء نموذج صحيح أولاً."
        )
    ws_meta = wb[META_SHEET_NAME]
    raw_type, raw_start, raw_end = ws_meta["B1"].value, ws_meta["B2"].value, ws_meta["B3"].value
    title = ws_meta["B4"].value or ""
    if not raw_type or not raw_start or not raw_end:
        raise ImportError_("الملف لا يحتوي على بيانات الفترة الداخلية بشكل كامل.")
    try:
        logbook_type_id = int(raw_type)
    except (TypeError, ValueError):
        raise ImportError_("بيانات القسم داخل الملف غير صحيحة - نزّل نموذج جديد من البرنامج.")
    start_date, end_date = _as_iso(raw_start), _as_iso(raw_end)
    if end_date < start_date:
        raise ImportError_("تاريخ النهاية داخل الملف قبل تاريخ البداية - نزّل نموذج جديد من البرنامج.")
    if (date.fromisoformat(end_date) - date.fromisoformat(start_date)).days + 1 > MAX_PERIOD_DAYS:
        raise ImportError_(f"الفترة داخل الملف أطول من {MAX_PERIOD_DAYS} يوم.")

    employees = []
    row = 6
    while ws_meta.cell(row=row, column=1).value is not None:
        try:
            emp_id = int(ws_meta.cell(row=row, column=1).value)
        except (TypeError, ValueError):
            raise ImportError_("قائمة الموظفين داخل الملف غير صحيحة - نزّل نموذج جديد من البرنامج.")
        name = ws_meta.cell(row=row, column=2).value
        employees.append({"id": emp_id, "name": str(name).strip() if name is not None else None})
        row += 1
    if not employees:
        raise ImportError_("الملف مفيهوش موظفين.")

    return wb, logbook_type_id, start_date, end_date, str(title), employees


def _problem(problems, emp_name, day, what):
    where = f"{emp_name}" + (f" - يوم {day.day:02d}/{day.month:02d}" if day else "")
    problems.append(f"{where}: {what}")


def _number(value, problems, emp_name, label, lo=0.0, hi=None, day=None):
    """A number >= lo (and <= hi), or None when blank. Anything else is reported,
    never silently dropped - a typo in a deduction must not vanish from payroll."""
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        _problem(problems, emp_name, day, f"{label} \"{value}\" مش رقم")
        return None
    if isinstance(value, time):  # sahar typed as 2:30
        value = value.hour + value.minute / 60
    elif isinstance(value, timedelta):
        value = value.total_seconds() / 3600
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            value = float(text)
        except ValueError:
            _problem(problems, emp_name, day, f"{label} \"{text}\" مش رقم (اكتب الرقم بس)")
            return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        _problem(problems, emp_name, day, f"{label} \"{value}\" مش رقم")
        return None
    if not math.isfinite(num) or num < lo or (hi is not None and num > hi):
        limit = f"من {lo:g} لـ {hi:g}" if hi is not None else f"{lo:g} أو أكبر"
        _problem(problems, emp_name, day, f"{label} \"{value}\" لازم يكون {limit}")
        return None
    return num


def extract_data(wb, start_date, end_date, meta_employees, keep_ids, statuses, weekend_statuses,
                 weekend_worker_statuses=(), weekend_workers=frozenset(), read_status=True, guard_statuses=()):
    """Second pass: read the filled values at the exact positions compute_layout()
    gives for the file's OWN employee list (so an employee removed from the app
    after the form went out can't shift everyone below them).

    Every row's name is checked against the name the form was made with - if a
    row was deleted, moved or retyped in Excel, the file is refused rather than
    reading one person's days into another's. Rows whose id isn't in keep_ids
    (e.g. employee since removed) are read for the check but not returned.
    Raises ImportError_ listing every bad cell."""
    ws = wb["سجل الحضور"]
    layout = compute_layout(start_date, end_date, len(meta_employees))
    allowed = set(statuses) | set(weekend_statuses)
    weekend_allowed = set(weekend_statuses)
    weekend_worker_allowed = set(weekend_worker_statuses)

    attendance_entries, extra_entries, problems, moved = [], [], [], []
    status_written = []  # names whose حالة was filled in a worker's form
    for block_idx, pos in enumerate(layout["block_positions"]):
        days = pos["days"]
        first_data_row = pos["first_data_row"]
        for r, emp in enumerate(meta_employees, start=1):
            row = first_data_row + r - 1
            name = emp["name"] or ""
            sheet_name = ws.cell(row=row, column=COL_NAME).value
            if emp["name"] is not None and str(sheet_name or "").strip() != name:
                moved.append(f"الصف {row}: المفروض \"{name}\" لكن مكتوب \"{sheet_name or ''}\"")
                continue
            keep = emp["id"] in keep_ids
            probs = problems if keep else []  # a removed employee's typos don't block the file

            if block_idx == 0:
                # خصم/حافز/مواصلات/ملاحظات: one value per employee per period, on block 1
                khasm = _number(ws.cell(row=row, column=layout["extra_col_khasm"]).value, probs, name, "الخصم")
                hafez = _number(ws.cell(row=row, column=layout["extra_col_hafez"]).value, probs, name, "الحافز")
                transport = _number(ws.cell(row=row, column=layout["extra_col_transport"]).value, probs, name, "المواصلات")
                notes_val = ws.cell(row=row, column=layout["extra_col_notes"]).value
                notes = str(notes_val).strip() if notes_val not in (None, "") else None
                if keep and (khasm is not None or hafez is not None or transport is not None or notes):
                    extra_entries.append(
                        {"employee_id": emp["id"], "khasm": khasm, "hafez": hafez, "transport": transport, "notes": notes}
                    )

            for i, day in enumerate(days):
                col = FIRST_DAY_COL + i * 2
                status_val = ws.cell(row=row, column=col).value
                status = (str(status_val).strip() if status_val is not None else "") or None
                status = RENAMES.get(status, status)  # a form filled with the old dropdown names
                if not read_status:  # العامل's form: حالة isn't his to set (fingerprint + مشرف)
                    if status is not None and keep:
                        status_written.append(name)
                    status = None
                works_weekend_day = day.weekday() in WEEKEND_WEEKDAYS and emp["id"] in weekend_workers
                if works_weekend_day and status is None and read_status:
                    _problem(probs, name, day, "فاضي - الموظف ده بيشتغل الجمعة والسبت، اختر حالة")
                if status is not None:
                    if works_weekend_day:
                        ok_set = weekend_worker_allowed
                    elif day.weekday() in WEEKEND_WEEKDAYS:
                        ok_set = weekend_allowed
                    else:  # security (weekend workers) also get ا.امن on work days
                        ok_set = allowed | set(guard_statuses) if emp["id"] in weekend_workers else allowed
                    if status not in ok_set:
                        choices = "، ".join(sorted(ok_set))
                        _problem(probs, name, day, f"\"{status}\" مش حالة صحيحة (المسموح: {choices})")
                        status = None
                hours = _number(ws.cell(row=row, column=col + 1).value, probs, name, "ساعات السهر", 0, 24, day)
                if keep and (status is not None or hours is not None):
                    attendance_entries.append(
                        {"employee_id": emp["id"], "date": day.isoformat(), "status": status, "sahar_hours": hours}
                    )

    if moved:
        raise ImportError_(
            "ترتيب الأسماء في الملف اتغير (صف اتمسح أو اتنقل أو اسم اتعدل)، فمش هنقدر نعرف "
            "أنهي بيانات لمين. رجّع الصفوف زي ما كانت أو نزّل نموذج جديد. " + " | ".join(moved[:5])
        )
    if status_written:
        who = "، ".join(dict.fromkeys(status_written))
        raise ImportError_(
            f'الملف فيه حالات مكتوبة في خانات "حضور" ({len(status_written)} خانة - {who}). الحالة بيكتبها المشرف بس: '
            "نزّل النموذج من حسابك (خانات الحالة فيه فاضية ومقفولة) واكتب السهر والخصم والحافز والمواصلات والملاحظات بس."
        )
    if problems:
        more = f" ... و{len(problems) - MAX_PROBLEMS_SHOWN} غيرهم" if len(problems) > MAX_PROBLEMS_SHOWN else ""
        raise ImportError_(
            f"في {len(problems)} خانة مكتوبة غلط - صلّحها في الملف واستورده تاني: "
            + " | ".join(problems[:MAX_PROBLEMS_SHOWN]) + more
        )
    return attendance_entries, extra_entries
