"""Excel file of the fingerprint report and the bus times (مراجعة البصمة ->
تصدير Excel). Built from the same data the screens show, so the file always
matches them."""
import io
from datetime import date

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

THIN = Side(style="thin", color="999999")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
HEADER_FILL = PatternFill("solid", fgColor="D9E1F2")
DAY_FILL = PatternFill("solid", fgColor="EAF0F6")
TITLE_FONT = Font(name="Arial", bold=True, size=13)
HEADER_FONT = Font(name="Arial", bold=True, size=10)
BASE_FONT = Font(name="Arial", size=10)
BOLD_FONT = Font(name="Arial", bold=True, size=10)
NOTE_FONT = Font(name="Arial", italic=True, size=9, color="555555")
WARN_FONT = Font(name="Arial", bold=True, size=10, color="C00000")
CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
RIGHT = Alignment(horizontal="right", vertical="center", wrap_text=True)

ARABIC_DAYS = ["الإثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]

# same colours as the screen chips
CODE_FILLS = {
    "present": "D9EAD3", "late": "FFF2CC", "out_only": "FFF2CC", "no_scan": "F4CCCC",
    "excused": "DDEBF7", "override": "DDEBF7", "off_day": "F8CBAD", "off": "F2F2F2", "no_data": "F2F2F2",
}


def _day(iso):
    d = date.fromisoformat(iso)
    return f"{d.day:02d}/{d.month:02d}/{d.year}", ARABIC_DAYS[d.weekday()]


def _avg_time(times):
    mins = [int(t[:2]) * 60 + int(t[3:5]) for t in times if t]
    if not mins:
        return ""
    m = round(sum(mins) / len(mins))
    return f"{m // 60:02d}:{m % 60:02d}"


def build_period(company, start, end, section, fp, bus, bus_people, emp_bus, bus_rule):
    """A week / month on ONE sheet: each bus's arrival + departure per day, then
    one row per employee with his totals and average times."""
    wb = Workbook()
    ws = wb.active
    ws.title = "ملخص الفترة"
    ws.sheet_view.rightToLeft = True
    a, b = _day(start)[0], _day(end)[0]
    ws.cell(row=1, column=1, value=f"ملخص البصمة والأتوبيسات - من {a} إلى {b}").font = TITLE_FONT
    ws.cell(row=2, column=1, value=company + (f" - قسم: {section}" if section else "")).font = NOTE_FONT
    late = fp["late_rule"]
    ws.cell(row=3, column=1, value=(f"التأخير: بعد {late['start']} + {late['grace']} دقيقة سماح" if late else
                                    "حساب التأخير مش متفعل (ميعاد بداية الشغل مش متحدد)") +
            f" - الأتوبيس: أول/آخر مجموعة {bus_rule['min_group']} ركاب أو أكتر في خلال {bus_rule['window']} دقايق").font = NOTE_FONT
    row = 4
    if not fp["covered_days"]:
        ws.cell(row=row, column=1, value="تنبيه: مفيش بيانات من جهاز البصمة للفترة دي").font = WARN_FONT
        row += 1
    elif fp["not_covered_ranges"]:
        fmt = lambda d: _day(d)[0][:5]
        ws.cell(row=row, column=1, value="تنبيه: أيام مفيهاش بيانات من الجهاز (مش محسوبة): " + "، ".join(
            fmt(x) if x == y else f"{fmt(x)} - {fmt(y)}" for x, y in fp["not_covered_ranges"])).font = WARN_FONT
        row += 1

    def cell(r, c, v, font=BASE_FONT, fill=None, align=CENTER):
        x = ws.cell(row=r, column=c, value=v)
        x.font, x.border, x.alignment = font, BORDER, align
        if fill:
            x.fill = fill if isinstance(fill, PatternFill) else PatternFill("solid", fgColor=fill)
        return x

    # ---- A. buses: one row per day, arrival + departure of every route side by side
    buses = bus["buses"]
    if buses:
        row += 1
        ws.cell(row=row, column=1, value="الأتوبيسات").font = TITLE_FONT
        row += 1
        cell(row, 1, "التاريخ", HEADER_FONT, HEADER_FILL)
        cell(row + 1, 1, "", HEADER_FONT, HEADER_FILL)
        for i, bs in enumerate(buses):
            c = 2 + i * 2
            ws.merge_cells(start_row=row, start_column=c, end_row=row, end_column=c + 1)
            cell(row, c, bs["name"], HEADER_FONT, HEADER_FILL)
            cell(row, c + 1, None, HEADER_FONT, HEADER_FILL)
            cell(row + 1, c, "وصول", HEADER_FONT, HEADER_FILL)
            cell(row + 1, c + 1, "انصراف", HEADER_FONT, HEADER_FILL)
        row += 2
        days = {}
        for r in bus["days"]:
            days.setdefault(r["date"], {})[r["bus_id"]] = r
        for d in sorted(days):
            dd, dn = _day(d)
            cell(row, 1, f"{dn} {dd[:5]}", align=RIGHT)
            for i, bs in enumerate(buses):
                r = days[d].get(bs["id"])
                late = r and r["arrival"].get("on_time") is False
                cell(row, 2 + i * 2, ((r["arrival"]["time"] or "مش واضح") + (" متأخر" if late else "")) if r else "—",
                     fill=CODE_FILLS["no_scan"] if late else None)
                cell(row, 3 + i * 2, (r["departure"]["time"] or "مش واضح") if r else "—")
            row += 1
        cell(row, 1, "المتوسط", BOLD_FONT, DAY_FILL, RIGHT)
        for i, bs in enumerate(buses):
            cell(row, 2 + i * 2, (bs["arrival"] or {}).get("avg", "—"), BOLD_FONT, DAY_FILL)
            cell(row, 3 + i * 2, (bs["departure"] or {}).get("avg", "—"), BOLD_FONT, DAY_FILL)
        row += 1
        on_time_by = bus.get("on_time_by")
        for label, key in ((f"أيام وصل في الميعاد (لحد {on_time_by})" if on_time_by else "أيام وصل في الميعاد", "on_time"),
                           ("أيام وصل متأخر", "late")):
            cell(row, 1, label, BOLD_FONT, DAY_FILL, RIGHT)
            for i, bs in enumerate(buses):
                v = (bs["arrival"] or {}).get(key, 0 if on_time_by else "—")
                cell(row, 2 + i * 2, v, BOLD_FONT, CODE_FILLS["no_scan"] if key == "late" and v else DAY_FILL)
                cell(row, 3 + i * 2, "", BOLD_FONT, DAY_FILL)
            row += 1
        if not on_time_by:
            ws.cell(row=row, column=1, value="(في الميعاد / متأخر بيتحسب لما ميعاد بداية الشغل يتحدد في الإعدادات)").font = NOTE_FONT
            row += 1

    # ---- B. one row per employee
    alone = {}
    for r in bus_people:
        for p in r["people"]:
            if p["in"] and not p["with_bus_in"]:
                alone[p["name"]] = alone.get(p["name"], 0) + 1
    row += 1
    ws.cell(row=row, column=1, value="الموظفين").font = TITLE_FONT
    row += 1
    heads = ["الاسم", "القسم", "الخط", "حضر", "متأخر", "دقايق التأخير", "انصراف بس", "مبصمش",
             "مبصمش - مكتوب له", "جه من غير الأتوبيس", "متوسط الحضور", "متوسط الانصراف", "ملاحظة"]
    for c, h in enumerate(heads, start=1):
        cell(row, c, h, HEADER_FONT, HEADER_FILL)
    head_row = row
    row += 1
    for e in fp["employees"]:
        c = e.get("counts") or {}
        work_days = [x for x in e.get("days") or [] if x["code"] in ("present", "late", "out_only", "override")]
        bname = emp_bus.get(e["id"], "")
        vals = [e["name"], e["type_name"], bname, c.get("present", 0) + c.get("late", 0), c.get("late", 0),
                e.get("late_minutes") or 0, c.get("out_only", 0), c.get("no_scan", 0), c.get("excused", 0),
                alone.get(e["name"], 0) if bname else "", _avg_time([x.get("in") for x in work_days]),
                _avg_time([x.get("out") for x in work_days]), e.get("note") or ""]
        fills = {8: CODE_FILLS["no_scan"] if c.get("no_scan") else None,
                 5: CODE_FILLS["late"] if c.get("late") else None,
                 10: "F4CCCC" if bname and alone.get(e["name"]) else None}
        for col, v in enumerate(vals, start=1):
            cell(row, col, v, fill=fills.get(col), align=RIGHT if col in (1, 2, 3, 13) else CENTER)
        row += 1
    ws.auto_filter.ref = f"A{head_row}:{get_column_letter(len(heads))}{row - 1}"
    for c, w in enumerate([26, 18, 22, 7, 7, 11, 10, 8, 13, 13, 11, 12, 20], start=1):
        ws.column_dimensions[get_column_letter(c)].width = max(w, ws.column_dimensions[get_column_letter(c)].width or 0)
    for i in range(len(buses) * 2):  # bus columns share the employee columns' widths, at least 9
        col = get_column_letter(2 + i)
        ws.column_dimensions[col].width = max(ws.column_dimensions[col].width or 0, 11)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def build_day(company, day, section, fp, bus, bus_people, emp_bus):
    """One day on one sheet: the buses' times, who came (with their scan times)
    and who didn't. emp_bus: {employee_id: bus name}."""
    wb = Workbook()
    ws = wb.active
    d, dn = _day(day)
    ws.title = f"يوم {d[:5].replace('/', '-')}"
    ws.sheet_view.rightToLeft = True
    for c, w in enumerate([28, 20, 24, 9, 9, 12, 20], start=1):
        ws.column_dimensions[get_column_letter(c)].width = w
    ws.cell(row=1, column=1, value=f"تقرير البصمة - {dn} {d}").font = TITLE_FONT
    ws.cell(row=2, column=1, value=company + (f" - قسم: {section}" if section else "")).font = NOTE_FONT
    row = 3
    if not fp["covered_days"]:
        ws.cell(row=row, column=1, value="تنبيه: مفيش بيانات من جهاز البصمة لليوم ده").font = WARN_FONT
        row += 1
    if not fp["late_rule"]:
        ws.cell(row=row, column=1, value="(حساب التأخير مش متفعل - ميعاد بداية الشغل مش متحدد)").font = NOTE_FONT
        row += 1

    def header(r, title, cols):
        ws.cell(row=r, column=1, value=title).font = TITLE_FONT
        for c, h in enumerate(cols, start=1):
            cell = ws.cell(row=r + 1, column=c, value=h)
            cell.font, cell.fill, cell.border, cell.alignment = HEADER_FONT, HEADER_FILL, BORDER, CENTER
        return r + 2

    def line(r, values, fills=None):
        for c, v in enumerate(values, start=1):
            cell = ws.cell(row=r, column=c, value=v)
            cell.font, cell.border = BASE_FONT, BORDER
            cell.alignment = RIGHT if c in (1, 2, 3, 7) else CENTER
            if fills and fills.get(c):
                cell.fill = PatternFill("solid", fgColor=fills[c])
        return r + 1

    # buses
    by_bus = {r["bus"]: r for r in bus["days"] if r["date"] == day}
    if bus["buses"]:
        row = header(row + 1, "الأتوبيسات", ["الخط", "الوصول", "مع الأتوبيس (وصول)", "الانصراف", "", "مع الأتوبيس (انصراف)"])
        for b in bus["buses"]:
            r = by_bus.get(b["name"])
            if not r:
                row = line(row, [b["name"], "—", "مفيش بصمات", "—", "", ""])
                continue
            a, dp = r["arrival"], r["departure"]
            row = line(row, [b["name"], (a["time"] or "مش واضح") + (" متأخر" if a.get("on_time") is False else ""),
                             f"{len(a['group'])} من {a['scanned']}",
                             dp["time"] or "مش واضح", "", f"{len(dp['group'])} من {dp['scanned']}"])
    with_bus = {}
    for r in bus_people:
        if r["date"] == day:
            for p in r["people"]:
                with_bus[(r["bus"], p["name"])] = (p["with_bus_in"], p["with_bus_out"])

    came, absent, off, other, not_checked = [], [], 0, [], []
    labels = fp["labels"]
    for e in fp["employees"]:
        x = (e.get("days") or [None])[0]
        if not x:
            continue
        if e.get("note") and not x.get("in") and not x.get("out"):  # exempt / not on the device
            not_checked.append(f"{e['name']} ({e['note']})")
            continue
        if x["code"] in ("present", "late", "out_only", "off_day", "override"):
            came.append((e, x))
        elif x["code"] in ("no_scan", "excused"):
            absent.append((e, x))
        elif x["code"] == "off":
            off += 1
        else:
            other.append((e, x))

    # came
    row = header(row + 1, f"حضروا ({len(came)})", ["الاسم", "القسم", "الخط", "حضور", "انصراف", "مع الأتوبيس", "الحالة"])
    came.sort(key=lambda ex: (ex[1].get("in") or "99", ex[0]["name"]))
    for e, x in came:
        bname = emp_bus.get(e["id"], "")
        wb_in, _ = with_bus.get((bname, e["name"]), (False, False))
        status = labels.get(x["code"], x["code"])
        if x["code"] == "late":
            status = f"متأخر {x['late_min']} دقيقة"
        mark = "" if not bname or not x.get("in") else ("✓" if wb_in else "لوحده")
        row = line(row, [e["name"], e["type_name"], bname, x.get("in") or "", x.get("out") or "", mark, status],
                   fills={7: CODE_FILLS.get(x["code"]), 6: "F4CCCC" if mark == "لوحده" else None})

    # didn't come
    row = header(row + 1, f"مجوش / مبصموش ({len(absent)})", ["الاسم", "القسم", "الخط", "", "", "", "المكتوب في السجل"])
    for e, x in sorted(absent, key=lambda ex: (ex[0]["type_name"], ex[0]["name"])):
        row = line(row, [e["name"], e["type_name"], emp_bus.get(e["id"], ""), "", "", "", x.get("written") or "مبصمش"],
                   fills={7: CODE_FILLS.get(x["code"])})
    row += 1
    if off:
        ws.cell(row=row, column=1, value=f"{off} في أجازة النهارده (جمعة/سبت)").font = NOTE_FONT
        row += 1
    if other:
        ws.cell(row=row, column=1, value="مفيش بيانات بصمة ليهم: " + "، ".join(e["name"] for e, _ in other)).font = NOTE_FONT
        row += 1
    if not_checked:
        ws.cell(row=row, column=1, value="مش متراجعين على البصمة: " + "، ".join(not_checked)).font = NOTE_FONT
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf
