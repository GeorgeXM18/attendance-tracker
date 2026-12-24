from datetime import timedelta
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Protection, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.page import PageMargins

ARABIC_DAYS = {
    0: "الإثنين",
    1: "الثلاثاء",
    2: "الأربعاء",
    3: "الخميس",
    4: "الجمعة",
    5: "السبت",
    6: "الأحد",
}

WEEKEND_WEEKDAYS = {4, 5}  # Friday, Saturday (python weekday numbers)

THIN = Side(style="thin", color="999999")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
HEADER_FILL = PatternFill("solid", fgColor="D9E1F2")
WEEKEND_FILL = PatternFill("solid", fgColor="FCE4D6")
BANNER_FILL = PatternFill("solid", fgColor="2D5F8A")
NAME_FONT = Font(name="Arial", bold=True, size=11)
HEADER_FONT = Font(name="Arial", bold=True, size=10)
BASE_FONT = Font(name="Arial", size=10)
TITLE_FONT = Font(name="Arial", bold=True, size=14)
BANNER_FONT = Font(name="Arial", bold=True, size=11, color="FFFFFF")
CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
RIGHT = Alignment(horizontal="right", vertical="center")
WRAP_RIGHT = Alignment(horizontal="right", vertical="center", wrap_text=True)

META_SHEET_NAME = "_meta"

# م/الاسم, then the day columns immediately after - matching the on-screen
# attendance grid. خصم/حافز/مواصلات/ملاحظات sit at the END of the sheet,
# right after the LAST day column, instead of beside الاسم - see
# compute_layout's extra_col_* (dynamic, since it depends on how many day
# columns the widest block needs).
COL_NUM, COL_NAME = 1, 2
FIRST_DAY_COL = 3


def daterange(start_date, end_date):
    days = []
    d = start_date
    while d <= end_date:
        days.append(d)
        d += timedelta(days=1)
    return days


def split_into_blocks(days):
    """Mirror the on-screen entry grid: periods under 20 days (e.g. the
    14-day biweekly sheet) split into 2 stacked blocks per employee; periods
    of 20+ days (a full month) split into 3 stacked blocks of about 10 days
    each, so every employee's row stays a readable width regardless of how
    many days are in the month. Short custom periods (a week or less - e.g.
    a one-off mission report) stay a single block; splitting them could
    otherwise produce an empty block (crashes the "الجزء الأول/الثاني"
    caption, which indexes days[0])."""
    n = len(days)
    if n <= 7:
        return [days]
    if n < 20:
        mid = -(-n // 2)  # ceil
        return [days[:mid], days[mid:]]
    parts = 3
    base, rem = divmod(n, parts)
    sizes = [base + (1 if i < rem else 0) for i in range(parts)]
    blocks = []
    idx = 0
    for size in sizes:
        blocks.append(days[idx:idx + size])
        idx += size
    return blocks


def compute_layout(start_date, end_date, n_employees):
    """Single source of truth for where everything sits on the sheet, shared by
    the Excel export, the fillable template, and the importer that reads a
    filled-in template back — all three must agree on cell positions."""
    all_days = daterange(start_date, end_date)
    blocks = split_into_blocks(all_days)
    last_col = FIRST_DAY_COL - 1 + max(len(b) for b in blocks) * 2

    row_cursor = 5
    block_positions = []
    for block_idx, days in enumerate(blocks):
        if len(blocks) > 1:
            row_cursor += 1  # caption banner row
        header_row = row_cursor
        date_row = row_cursor + 1
        subhead_row = row_cursor + 2
        first_data_row = row_cursor + 3
        block_positions.append(
            {
                "days": days,
                "header_row": header_row,
                "date_row": date_row,
                "subhead_row": subhead_row,
                "first_data_row": first_data_row,
            }
        )
        row_cursor = first_data_row + n_employees + 1  # blank gap row before next block

    # خصم/حافز/مواصلات/ملاحظات get 4 dedicated columns right after the last
    # day column - sized to the WIDEST block, so there's one fixed position
    # for the whole sheet regardless of how many blocks the period splits
    # into. Dedicated (never a day column) so widening one never affects the
    # other, and "after the last column" per the requested layout.
    extra_col_hafez = last_col + 1
    extra_col_khasm = last_col + 2
    extra_col_transport = last_col + 3
    extra_col_notes = last_col + 4

    return {
        "blocks": blocks,
        "last_col": last_col,
        "block_positions": block_positions,
        "extra_col_khasm": extra_col_khasm,
        "extra_col_hafez": extra_col_hafez,
        "extra_col_transport": extra_col_transport,
        "extra_col_notes": extra_col_notes,
    }


def _write_header(ws, company_name, type_name, start_date, end_date, last_col):
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=last_col)
    ws["A1"] = company_name
    ws["A1"].font = TITLE_FONT
    ws["A1"].alignment = CENTER

    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=last_col)
    ws["A2"] = type_name
    ws["A2"].font = Font(name="Arial", bold=True, size=12)
    ws["A2"].alignment = CENTER

    ws.merge_cells(start_row=3, start_column=1, end_row=3, end_column=last_col)
    ws["A3"] = f"المدة من {start_date.strftime('%d/%m/%Y')} الى {end_date.strftime('%d/%m/%Y')}"
    ws["A3"].font = Font(name="Arial", bold=True, size=11)
    ws["A3"].alignment = CENTER


BLOCK_ORDINALS = ["الأول", "الثاني", "الثالث", "الرابع", "الخامس"]


def _write_block_headers(ws, layout, last_col):
    multi = len(layout["blocks"]) > 1
    for block_idx, pos in enumerate(layout["block_positions"]):
        days = pos["days"]
        if multi:
            ordinal = BLOCK_ORDINALS[block_idx] if block_idx < len(BLOCK_ORDINALS) else str(block_idx + 1)
            caption = (
                f"الجزء {ordinal} : "
                f"من {days[0].strftime('%d/%m')} الى {days[-1].strftime('%d/%m')}"
            )
            cap_row = pos["header_row"] - 1
            ws.merge_cells(start_row=cap_row, start_column=1, end_row=cap_row, end_column=last_col)
            cap_cell = ws.cell(row=cap_row, column=1, value=caption)
            cap_cell.font = BANNER_FONT
            cap_cell.alignment = RIGHT
            cap_cell.fill = BANNER_FILL

        header_row, date_row, subhead_row = pos["header_row"], pos["date_row"], pos["subhead_row"]

        fixed_cols = [
            (COL_NUM, "م"),
            (COL_NAME, "الاسم"),
        ]
        for col, label in fixed_cols:
            ws.merge_cells(start_row=header_row, start_column=col, end_row=subhead_row, end_column=col)
            cell = ws.cell(row=header_row, column=col, value=label)
            cell.font = HEADER_FONT
            cell.alignment = CENTER
            cell.fill = HEADER_FILL
            cell.border = BORDER

        for i, day in enumerate(days):
            col = FIRST_DAY_COL + i * 2
            is_weekend = day.weekday() in WEEKEND_WEEKDAYS
            ws.merge_cells(start_row=header_row, start_column=col, end_row=header_row, end_column=col + 1)
            day_cell = ws.cell(row=header_row, column=col, value=ARABIC_DAYS[day.weekday()])
            date_cell = ws.cell(row=date_row, column=col, value=day.strftime("%d/%m"))
            ws.merge_cells(start_row=date_row, start_column=col, end_row=date_row, end_column=col + 1)
            h_cell = ws.cell(row=subhead_row, column=col, value="حضور")
            s_cell = ws.cell(row=subhead_row, column=col + 1, value="سهر")
            for c in (day_cell, date_cell, h_cell, s_cell):
                c.font = HEADER_FONT
                c.alignment = CENTER
                c.border = BORDER
                c.fill = WEEKEND_FILL if is_weekend else HEADER_FILL


def _write_extra_headers_once(ws, layout):
    """خصم/حافز/مواصلات/ملاحظات headers, written once (not per block), lined
    up with the first block's header/subhead rows but positioned after the
    last day column."""
    pos = layout["block_positions"][0]
    header_row, subhead_row = pos["header_row"], pos["subhead_row"]
    for col, label in (
        (layout["extra_col_khasm"], "خصم"),
        (layout["extra_col_hafez"], "حافز"),
        (layout["extra_col_transport"], "مواصلات"),
        (layout["extra_col_notes"], "ملاحظات"),
    ):
        ws.merge_cells(start_row=header_row, start_column=col, end_row=subhead_row, end_column=col)
        cell = ws.cell(row=header_row, column=col, value=label)
        cell.font = HEADER_FONT
        cell.alignment = CENTER
        cell.fill = HEADER_FILL
        cell.border = BORDER


def fit_width(values, lo, hi, pad=1.5):
    """Column width that fits the longest value (Excel width is roughly one
    character), kept between lo and hi - wide enough to read, no wider."""
    longest = max((len(str(v)) for v in values if v not in (None, "")), default=0)
    return max(lo, min(hi, round(longest * 1.1 + pad, 1)))


# Day columns: a status is at most 7 letters (مأمورية، ا.عارضة), سهر a short number.
STATUS_COL_WIDTH, SAHAR_COL_WIDTH = 8, 5


def _set_column_widths(ws, layout, names=(), notes=(), notes_min=12):
    """Sized to what's in them, so more days fit on the screen and the page."""
    ws.column_dimensions[get_column_letter(COL_NUM)].width = 4
    ws.column_dimensions[get_column_letter(COL_NAME)].width = fit_width(names, 12, 30)
    for i in range(max(len(b) for b in layout["blocks"]) if layout["blocks"] else 0):
        col = FIRST_DAY_COL + i * 2
        ws.column_dimensions[get_column_letter(col)].width = STATUS_COL_WIDTH
        ws.column_dimensions[get_column_letter(col + 1)].width = SAHAR_COL_WIDTH
    ws.column_dimensions[get_column_letter(layout["extra_col_khasm"])].width = 7
    ws.column_dimensions[get_column_letter(layout["extra_col_hafez"])].width = 7
    ws.column_dimensions[get_column_letter(layout["extra_col_transport"])].width = 8
    # notes wrap onto more lines, so this only needs to be comfortably wide
    ws.column_dimensions[get_column_letter(layout["extra_col_notes"])].width = fit_width(notes, notes_min, 30)


def _freeze(ws, layout):
    # Freeze only the columns (م/الاسم) so they stay visible while scrolling
    # right through the days and on to خصم/حافز/مواصلات/ملاحظات at the far
    # end. Deliberately freeze zero rows - the company header/period-info
    # rows must scroll away normally, not stay pinned while browsing a later
    # block.
    ws.freeze_panes = f"{get_column_letter(FIRST_DAY_COL)}1"


def _set_print_setup(ws):
    # Landscape A4, scaled to fit every column on one page width (never splits
    # a day's حضور/سهر pair across pages) without limiting page height - that
    # keeps column widths (and therefore the print font) at their normal
    # readable size instead of Excel auto-shrinking everything to cram a long
    # employee list onto a single page too.
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_margins = PageMargins(left=0.25, right=0.25, top=0.4, bottom=0.4, header=0.2, footer=0.2)
    ws.print_options.horizontalCentered = True
    ws.print_title_rows = "1:3"


# Leading characters Excel treats as "start of a formula" if a cell's text
# happens to begin with one (=HYPERLINK(...), +CMD|... etc.) - free-text
# ملاحظات comes from whatever a worker hand-wrote on a paper form, so it must
# never be allowed to execute as a formula when the manager opens the file.
_FORMULA_TRIGGER_CHARS = ("=", "+", "-", "@")


def _set_text(cell, text):
    """Store text as plain text even when it starts with = + - @, so it shows
    exactly as written and can never run as a formula."""
    cell.value = text
    if text and text[0] in _FORMULA_TRIGGER_CHARS:
        cell.data_type = "s"


def _write_name_cols_for_row(ws, row, r, name):
    # a very long name wraps onto a 2nd line instead of being cut off
    for col, val, align in ((COL_NUM, r, CENTER), (COL_NAME, name, WRAP_RIGHT)):
        cell = ws.cell(row=row, column=col, value=val)
        cell.font = NAME_FONT if col == COL_NAME else BASE_FONT
        cell.alignment = align
        cell.border = BORDER


def _write_extra_values_for_row(ws, layout, row, khasm, hafez, transport, notes):
    values = [
        (layout["extra_col_khasm"], khasm, CENTER),
        (layout["extra_col_hafez"], hafez, CENTER),
        (layout["extra_col_transport"], transport, CENTER),
        (layout["extra_col_notes"], notes or "", WRAP_RIGHT),
    ]
    for col, val, align in values:
        cell = ws.cell(row=row, column=col)
        if isinstance(val, str):
            _set_text(cell, val)
        else:
            cell.value = val
        cell.font = BASE_FONT
        cell.alignment = align
        cell.border = BORDER
    # Deliberately not setting an explicit row height here: with wrap_text on
    # and no fixed/"custom" height, Excel auto-expands the row to fit however
    # many lines a note needs when the file is opened or printed - a manually
    # picked height would either look cramped for short notes or, worse, cap
    # and clip a long one.


SCAN_FILLS = {
    "no_scan": PatternFill("solid", fgColor="FFC7CE"),
    "partial": PatternFill("solid", fgColor="FFEB9C"),
    "contradiction": PatternFill("solid", fgColor="F8CBAD"),
    "unrecorded": PatternFill("solid", fgColor="F8CBAD"),
    "override": PatternFill("solid", fgColor="DDEBF7"),
}
SCAN_LEGEND = ("تلوين البصمة: أحمر = مكتوب حضور بدون بصمة، أصفر = بصمة انصراف فقط (نسي بصمة الحضور)، "
               "برتقالي = تناقض مع البصمة (مكتوب إجازة/غياب وهو بصم، أو بصم ومكتوبش حاجة)، أزرق = مؤكد يدوياً")


def build_workbook(company_name, type_name, start_date, end_date, employees, attendance, extra=None,
                   scan_flags=None, scan_note=None, approval_note=None):
    """
    employees: list of sqlite3.Row with id, name
    attendance: dict[(employee_id, iso_date)] -> {"status": str, "sahar_hours": float}
    extra: dict[employee_id] -> {"khasm": float, "hafez": float, "transport": float, "notes": str}
    scan_flags: dict[(employee_id, iso_date)] -> scan_check code. When given (the
    period has fingerprint data), flagged day cells are tinted and a "أيام بدون
    بصمة" count column is added right after ملاحظات.
    scan_note: warning printed in row 4 when some/all days have no fingerprint data.
    approval_note: "غير معتمد ..." printed first in row 4 when the sheet isn't approved yet.
    """
    extra = extra or {}
    wb = Workbook()
    ws = wb.active
    ws.title = "سجل الحضور"
    ws.sheet_view.rightToLeft = True

    layout = compute_layout(start_date, end_date, len(employees))
    last_col = layout["last_col"]
    scan_col = layout["extra_col_notes"] + 1 if scan_flags else None
    sheet_last_col = max(last_col, scan_col or layout["extra_col_notes"])

    _write_header(ws, company_name, type_name, start_date, end_date, sheet_last_col)
    _write_block_headers(ws, layout, last_col)
    _write_extra_headers_once(ws, layout)
    if scan_col:
        pos = layout["block_positions"][0]
        ws.merge_cells(start_row=pos["header_row"], start_column=scan_col, end_row=pos["subhead_row"], end_column=scan_col)
        cell = ws.cell(row=pos["header_row"], column=scan_col, value="أيام بدون بصمة")
        cell.font = HEADER_FONT
        cell.alignment = CENTER
        cell.fill = HEADER_FILL
        cell.border = BORDER
        ws.column_dimensions[get_column_letter(scan_col)].width = 11
    warning = " - ".join(t for t in (approval_note, scan_note) if t)
    legend_text = " - ".join(t for t in (warning, SCAN_LEGEND if scan_col else None) if t)
    if legend_text:
        ws.merge_cells(start_row=4, start_column=1, end_row=4, end_column=sheet_last_col)
        legend = ws.cell(row=4, column=1, value=legend_text)
        # a missing-data warning is shown in red so a printed sheet can't be
        # mistaken for one that was fully checked against the machine
        legend.font = Font(name="Arial", italic=not warning, bold=bool(warning), size=9 if not approval_note else 11,
                           color="C00000" if warning else "555555")
        legend.alignment = WRAP_RIGHT

    for block_idx, pos in enumerate(layout["block_positions"]):
        days = pos["days"]
        first_data_row = pos["first_data_row"]
        for r, emp in enumerate(employees, start=1):
            row = first_data_row + r - 1
            _write_name_cols_for_row(ws, row, r, emp["name"])
            if block_idx == 0:
                # خصم/حافز/مواصلات/ملاحظات are per-period, not per-block - write
                # them once (first block) so they don't look duplicated/repeated
                # when a period splits into multiple stacked blocks.
                rec = extra.get(emp["id"], {})
                _write_extra_values_for_row(
                    ws, layout, row, rec.get("khasm"), rec.get("hafez"), rec.get("transport"), rec.get("notes")
                )
                if scan_col:
                    n = sum(1 for (eid, _), code in scan_flags.items() if eid == emp["id"] and code == "no_scan")
                    cell = ws.cell(row=row, column=scan_col, value=n)
                    cell.font = Font(name="Arial", size=10, bold=bool(n), color="C00000" if n else "000000")
                    cell.alignment = CENTER
                    cell.border = BORDER
            for i, day in enumerate(days):
                col = FIRST_DAY_COL + i * 2
                is_weekend = day.weekday() in WEEKEND_WEEKDAYS
                attn = attendance.get((emp["id"], day.isoformat()), {})
                status_cell = ws.cell(row=row, column=col, value=attn.get("status") or "")
                hours_cell = ws.cell(row=row, column=col + 1, value=attn.get("sahar_hours"))
                for c in (status_cell, hours_cell):
                    c.font = BASE_FONT
                    c.alignment = CENTER
                    c.border = BORDER
                    if is_weekend:
                        c.fill = WEEKEND_FILL
                code = (scan_flags or {}).get((emp["id"], day.isoformat()))
                if code in SCAN_FILLS:
                    status_cell.fill = SCAN_FILLS[code]

    _freeze(ws, layout)
    _set_column_widths(ws, layout, [e["name"] for e in employees],
                       [(extra.get(e["id"]) or {}).get("notes") for e in employees])
    _set_print_setup(ws)

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


UNLOCKED = Protection(locked=False)
LOCKED_FILL = PatternFill("solid", fgColor="EDEDED")


def build_template(company_name, type_name, start_date, end_date, employees, logbook_type_id, title, statuses,
                   weekend_statuses, weekend_worker_statuses=(), status_locked=False):
    """A blank, fillable version of build_workbook: same layout, but with
    dropdown validation on every حضور cell (limited to weekend_statuses on
    Friday/Saturday) so workers unfamiliar with the app can fill it by hand
    and it still comes back readable. A hidden `_meta` sheet stores the
    logbook type, date range and the exact employee order so the importer can
    find-or-create the matching period and map rows back to the right
    records - deliberately NOT a period row id, since that row might not
    exist yet (the template can be generated before anything is saved) or
    might get deleted later; the type+dates+title triple is what identifies
    "the same sheet" on both sides.
    """
    wb = Workbook()
    ws = wb.active
    ws.title = "سجل الحضور"
    ws.sheet_view.rightToLeft = True

    layout = compute_layout(start_date, end_date, len(employees))
    last_col = layout["last_col"]
    sheet_last_col = max(last_col, layout["extra_col_notes"])

    _write_header(ws, company_name, type_name, start_date, end_date, sheet_last_col)
    _write_block_headers(ws, layout, last_col)
    _write_extra_headers_once(ws, layout)

    instr_row = 4
    ws.merge_cells(start_row=instr_row, start_column=1, end_row=instr_row, end_column=sheet_last_col)
    instr_cell = ws.cell(
        row=instr_row, column=1,
        value="تعليمات: اختر الحالة من القائمة المنسدلة في خانة \"حضور\"، واكتب عدد ساعات السهر إن وجد. "
              "الجمعة/السبت خانتهم فاضية افتراضياً - اختر \"اضافى\" أو \"سفر\" أو \"مأمورية\" فقط لمن اشتغل "
              "(اللي بيشتغلوا الجمعة والسبت زي الأمن: حضور أو ا.امن أو ا.زواج أو ا.وفاة أو مأمورية أو سفر أو اضافى - مكتوب لهم حضور ومينفعش تفضل فاضية). "
              "أعمدة خصم/حافز/مواصلات/ملاحظات (بعد آخر عمود أيام) أرقام تخص الفترة كلها لكل موظف مش لكل يوم - "
              "تُملأ مرة واحدة فقط لكل موظف.",
    )
    if status_locked:  # العامل's form: حالة is the مشرف's (and the fingerprint's) - locked and empty
        instr_cell.value = ('تعليمات: خانات "حضور" (الحالة) بيكتبها المشرف ومن البصمة - مقفولة ومينفعش تتكتب. '
                            "اكتب عدد ساعات السهر إن وجد، والخصم/الحافز/المواصلات/الملاحظات (بعد آخر عمود أيام) "
                            "مرة واحدة لكل موظف للفترة كلها.")
    instr_cell.font = Font(name="Arial", italic=True, size=9, color="555555")
    instr_cell.alignment = RIGHT

    dv_full = DataValidation(type="list", formula1='"' + ",".join(statuses) + '"', allow_blank=True)
    # security rows: the work-day list + ا.امن (the weekend-worker list holds it)
    guard_extra = [s for s in (weekend_worker_statuses or ()) if s not in statuses and s not in ("اضافى",)]
    dv_full_guard = DataValidation(type="list", formula1='"' + ",".join(list(statuses) + guard_extra) + '"', allow_blank=True)
    dv_weekend = DataValidation(type="list", formula1='"' + ",".join(weekend_statuses) + '"', allow_blank=True)
    dv_hours = DataValidation(type="decimal", operator="between", formula1=0, formula2=24, allow_blank=True)
    dv_hours.error = "ادخل عدد ساعات بين 0 و 24"
    dv_hours.errorTitle = "قيمة غير صحيحة"
    dv_number = DataValidation(type="decimal", operator="greaterThanOrEqual", formula1=0, allow_blank=True)
    dv_number.error = "ادخل رقم أكبر من أو يساوي صفر"
    dv_number.errorTitle = "قيمة غير صحيحة"
    # employees who work weekends (e.g. security): حضور allowed, no blank
    dv_weekend_worker = DataValidation(type="list", formula1='"' + ",".join(weekend_worker_statuses or weekend_statuses) + '"',
                                       allow_blank=False)
    dv_weekend_worker.error = "اختر حالة - اليوم ده مينفعش يفضل فاضي"
    dv_weekend_worker.errorTitle = "قيمة غير صحيحة"
    ws.add_data_validation(dv_full)
    ws.add_data_validation(dv_full_guard)
    ws.add_data_validation(dv_weekend)
    ws.add_data_validation(dv_weekend_worker)
    ws.add_data_validation(dv_hours)
    ws.add_data_validation(dv_number)

    for block_idx, pos in enumerate(layout["block_positions"]):
        days = pos["days"]
        first_data_row = pos["first_data_row"]
        for r, emp in enumerate(employees, start=1):
            row = first_data_row + r - 1
            _write_name_cols_for_row(ws, row, r, emp["name"])
            if block_idx == 0:
                # Only offer these as fillable in the first block - they're
                # per-period, not per-block, so a second fillable copy would
                # just invite confusion about which one "counts" (only the
                # first block's values are read back on import).
                _write_extra_values_for_row(ws, layout, row, None, None, None, "")
                for col in (layout["extra_col_khasm"], layout["extra_col_hafez"], layout["extra_col_transport"]):
                    dv_number.add(ws.cell(row=row, column=col))
                for col in (layout["extra_col_khasm"], layout["extra_col_hafez"], layout["extra_col_transport"],
                            layout["extra_col_notes"]):
                    ws.cell(row=row, column=col).protection = UNLOCKED
            works_weekends = bool(emp["works_weekends"]) if "works_weekends" in emp.keys() else False
            for i, day in enumerate(days):
                col = FIRST_DAY_COL + i * 2
                is_weekend = day.weekday() in WEEKEND_WEEKDAYS
                status_cell = ws.cell(row=row, column=col, value=None if status_locked else
                                      ("" if is_weekend and not works_weekends else "حضور"))
                hours_cell = ws.cell(row=row, column=col + 1, value=None)
                hours_cell.protection = UNLOCKED
                for c in (status_cell, hours_cell):
                    c.font = BASE_FONT
                    c.alignment = CENTER
                    c.border = BORDER
                    if is_weekend:
                        c.fill = WEEKEND_FILL
                if status_locked:
                    if not is_weekend:
                        status_cell.fill = LOCKED_FILL
                elif not is_weekend:
                    (dv_full_guard if works_weekends else dv_full).add(status_cell)
                else:
                    (dv_weekend_worker if works_weekends else dv_weekend).add(status_cell)
                dv_hours.add(hours_cell)

    if status_locked:
        # everything locked except سهر and the extras (unlocked above); columns/rows can still be resized
        ws.protection.sheet = True
        ws.protection.formatColumns = False
        ws.protection.formatRows = False
    _freeze(ws, layout)
    _set_column_widths(ws, layout, [e["name"] for e in employees], notes_min=16)
    _set_print_setup(ws)

    ws_meta = wb.create_sheet(META_SHEET_NAME)
    ws_meta["A1"] = "logbook_type_id"
    ws_meta["B1"] = logbook_type_id
    ws_meta["A2"] = "start_date"
    ws_meta["B2"] = start_date.isoformat()
    ws_meta["A3"] = "end_date"
    ws_meta["B3"] = end_date.isoformat()
    ws_meta["A4"] = "title"
    ws_meta["B4"] = title or ""
    ws_meta["A5"] = "employee_ids_in_order"
    for i, emp in enumerate(employees, start=6):
        ws_meta.cell(row=i, column=1, value=emp["id"])
        ws_meta.cell(row=i, column=2, value=emp["name"])
    ws_meta.sheet_state = "hidden"

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


PAYROLL_SECTION_FILL = PatternFill("solid", fgColor="DDEBF7")
PAYROLL_TOTAL_FILL = PatternFill("solid", fgColor="F2F2F2")
PAYROLL_WARN_FONT = Font(name="Arial", bold=True, size=10, color="C00000")


def _fmt_dm(iso):
    return f"{iso[8:10]}/{iso[5:7]}"


def _fmt_ranges(ranges):
    return "، ".join(_fmt_dm(a) if a == b else f"{_fmt_dm(a)} - {_fmt_dm(b)}" for a, b in ranges)


def build_payroll_workbook(company_name, report):
    """The payroll report (payroll.build output) as one printable sheet: a
    block per section with a total row, then a grand total. Anything the report
    left out (sheets not approved yet, days with no approved sheet) is listed in
    red at the top so the printout can't be mistaken for a complete one."""
    from datetime import date as _date

    wb = Workbook()
    ws = wb.active
    ws.title = "المرتبات"
    ws.sheet_view.rightToLeft = True

    status_cols = report["columns"]
    head = ["م", "الاسم", "الوظيفه"] + status_cols + ["ساعات السهر", "الخصم", "الحافز", "المواصلات"]
    if report["has_scan"]:
        head.append("حضور بدون بصمة")
    head.append("ملاحظات")
    last_col = len(head)

    _write_header(ws, company_name, "تقرير المرتبات - السجلات المعتمدة فقط",
                  _date.fromisoformat(report["start_date"]), _date.fromisoformat(report["end_date"]), last_col)
    starts = report.get("starts") or {}
    if len(set(starts.values())) > 1:  # 2-week and monthly sections start on different days
        dmy = lambda iso: f"{iso[8:10]}/{iso[5:7]}/{iso[0:4]}"
        ws["A3"] = (f"أقسام الأسبوعين من {dmy(starts['biweekly'])} - الأقسام الشهرية من {dmy(starts['monthly'])}"
                    f" - إلى {dmy(report['end_date'])}")

    row = 4
    for s in report["sections"]:
        problems = []
        if s["pending"]:
            problems.append("سجلات لسه مش معتمدة ومش محسوبة: " + "، ".join(
                f"{_fmt_dm(p['start_date'])}-{_fmt_dm(p['end_date'])} ({p['status_label']})" for p in s["pending"]))
        if s["uncovered"]:
            problems.append("أيام مفيهاش سجل معتمد: " + _fmt_ranges(s["uncovered"]))
        for text in problems:
            ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=last_col)
            cell = ws.cell(row=row, column=1, value=f"تنبيه - {s['name']}: {text}")
            cell.font = PAYROLL_WARN_FONT
            cell.alignment = WRAP_RIGHT
            row += 1
    row += 1

    def money_cells(values, r, bold=False):
        for i, v in enumerate(values):
            cell = ws.cell(row=r, column=4 + len(status_cols) + i, value=v if v else None)
            cell.border = BORDER
            cell.alignment = CENTER
            cell.font = HEADER_FONT if bold else BASE_FONT

    header_row = row
    for col, text in enumerate(head, start=1):
        cell = ws.cell(row=row, column=col, value=text)
        cell.font = HEADER_FONT
        cell.fill = HEADER_FILL
        cell.alignment = CENTER
        cell.border = BORDER
    row += 1

    def totals_row(label, totals, r):
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=3)
        cell = ws.cell(row=r, column=1, value=label)
        cell.font = HEADER_FONT
        cell.alignment = RIGHT
        for col in range(1, last_col + 1):
            ws.cell(row=r, column=col).fill = PAYROLL_TOTAL_FILL
            ws.cell(row=r, column=col).border = BORDER
        for i, st in enumerate(status_cols):
            c = ws.cell(row=r, column=4 + i, value=totals["counts"].get(st) or None)
            c.font = HEADER_FONT
            c.alignment = CENTER
        vals = [totals["sahar"], totals["khasm"], totals["hafez"], totals["transport"]]
        if report["has_scan"]:
            vals.append(totals["no_scan"])
        money_cells(vals, r, bold=True)

    kind_name = {"biweekly": "أسبوعين", "monthly": "شهري"}
    # a block is one section, or a group (المهندسين...) with all its people in one table
    for b in report.get("blocks") or [{**s, "group": "", "sections": [s]} for s in report["sections"]]:
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=last_col)
        if b["group"]:
            starts_txt = "، ".join(f"{kind_name[k]} من {_fmt_dm(d)}" for k, d in b["starts"])
            banner = f"{b['name']} ({len(b['sections'])} أقسام - {starts_txt}) - السجلات المعتمدة: {b['approved_count']}"
        else:
            s = b["sections"][0]
            sheets = "، ".join(f"{_fmt_dm(p['start_date'])}-{_fmt_dm(p['end_date'])}" for p in s["approved_sheets"]) or "لا يوجد"
            banner = f"{s['name']} ({kind_name[s['kind']]}، من {_fmt_dm(s['start_date'])}) - السجلات المعتمدة: {sheets}"
        cell = ws.cell(row=row, column=1, value=banner)
        cell.font = BANNER_FONT
        cell.fill = BANNER_FILL
        cell.alignment = WRAP_RIGHT
        row += 1
        for n, e in enumerate(b["employees"], start=1):
            name = e["name"] + ("" if e["active"] else " (اتشال من القسم)")
            for col, val, align in ((1, n, CENTER), (2, name, WRAP_RIGHT), (3, e["job_title"] or "", WRAP_RIGHT)):
                cell = ws.cell(row=row, column=col)
                if isinstance(val, str):
                    _set_text(cell, val)
                else:
                    cell.value = val
                cell.font = NAME_FONT if col == 2 else BASE_FONT
                cell.alignment = align
                cell.border = BORDER
            for i, st in enumerate(status_cols):
                cell = ws.cell(row=row, column=4 + i, value=e["counts"].get(st) or None)
                cell.alignment = CENTER
                cell.border = BORDER
                cell.font = BASE_FONT
            vals = [e["sahar"], e["khasm"], e["hafez"], e["transport"]]
            if report["has_scan"]:
                vals.append(e["no_scan"])
            money_cells(vals, row)
            notes = ws.cell(row=row, column=last_col)
            _set_text(notes, e["notes"] or "")
            notes.alignment = WRAP_RIGHT
            notes.border = BORDER
            notes.font = BASE_FONT
            row += 1
        totals_row(f"إجمالي {b['name']}", b["totals"], row)
        row += 2

    if len(report.get("blocks") or report["sections"]) > 1:
        totals_row(f"الإجمالي العام ({report['totals']['employees']} موظف)", report["totals"], row)

    # each column as wide as its title/values need; long titles wrap onto 2 lines
    everyone = [e for sec in report["sections"] for e in sec["employees"]]
    ws.column_dimensions["A"].width = 4
    ws.column_dimensions["B"].width = fit_width([e["name"] + ("" if e["active"] else " (اتشال من القسم)")
                                                 for e in everyone], 12, 30)
    ws.column_dimensions["C"].width = fit_width([e["job_title"] for e in everyone], 8, 20)
    for col in range(4, last_col):
        title = head[col - 1]
        values = [ws.cell(row=r, column=col).value for r in range(header_row + 1, row + 1)]
        ws.column_dimensions[get_column_letter(col)].width = max(
            fit_width(values, 5, 12), min(9, fit_width([title], 5, 9)))
    ws.column_dimensions[get_column_letter(last_col)].width = fit_width([e["notes"] for e in everyone], 12, 35)
    ws.row_dimensions[header_row].height = 30  # titles like "حضور بدون بصمة" on 2 lines
    ws.freeze_panes = f"C{header_row + 1}"  # keep the column titles and names in view
    _set_print_setup(ws)
    ws.print_title_rows = f"{header_row}:{header_row}"

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf
