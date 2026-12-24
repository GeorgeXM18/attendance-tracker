"""Reading the fingerprint machine's log (الإسم / التاريخ والوقت / نوع الحركه)
and matching its names to app employees."""
import io
import re
from datetime import datetime

import xlrd
from openpyxl import load_workbook


class ScannerFileError(Exception):
    pass


# ---------------------------------------------------------------- parsing

def _kind(value):
    s = str(value or "").strip().replace("إ", "ا").replace("أ", "ا")
    if "حضور" in s:
        return "in"
    if "انصراف" in s:
        return "out"
    return None


_DT_TEXT = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{4})\s+(\d{1,2}):(\d{2})(?::\d{2})?\s*(ص|م|AM|PM|am|pm)?")


def _parse_dt_text(text):
    m = _DT_TEXT.search(str(text))
    if not m:
        return None
    d, mo, y, h, mi, ap = m.groups()
    h = int(h)
    if ap in ("م", "PM", "pm") and h != 12:
        h += 12
    if ap in ("ص", "AM", "am") and h == 12:
        h = 0
    return datetime(int(y), int(mo), int(d), h, int(mi))


def _clean_name(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _find_columns(header):
    """Locate columns by header text, not position, so a reordered export still works."""
    cols = {}
    for i, h in enumerate(header):
        h = str(h or "")
        if "الإسم" in h or "الاسم" in h:
            cols["name"] = i
        elif "التاريخ" in h:
            cols["dt"] = i
        elif "نوع" in h:
            cols["kind"] = i
    return cols if len(cols) == 3 else None


def _rows_from_table(rows, to_datetime):
    """rows: list of cell-value lists; first row containing the 3 headers starts the data."""
    cols = None
    events = []
    for row in rows:
        if cols is None:
            cols = _find_columns(row)
            continue
        if max(cols.values()) >= len(row):
            continue
        name = _clean_name(row[cols["name"]])
        kind = _kind(row[cols["kind"]])
        dt = to_datetime(row[cols["dt"]])
        if not name or not kind or not dt:
            continue
        events.append({"name": name, "date": dt.date().isoformat(), "time": dt.strftime("%H:%M"), "kind": kind})
    if cols is None:
        raise ScannerFileError("لم يتم العثور على أعمدة (الإسم / التاريخ والوقت / نوع الحركه) في الملف.")
    return events


def _parse_xls(data):
    wb = xlrd.open_workbook(file_contents=data)
    sh = wb.sheet_by_index(0)

    def to_dt(v):
        if isinstance(v, float):
            try:
                return xlrd.xldate_as_datetime(v, wb.datemode)
            except Exception:
                return None
        return _parse_dt_text(v)

    return _rows_from_table([sh.row_values(r) for r in range(sh.nrows)], to_dt)


def _parse_xlsx(data):
    ws = load_workbook(io.BytesIO(data), data_only=True, read_only=True).worksheets[0]

    def to_dt(v):
        if isinstance(v, datetime):
            return v
        return _parse_dt_text(v) if v is not None else None

    return _rows_from_table([list(r) for r in ws.iter_rows(values_only=True)], to_dt)


_RTF_CONTROL = re.compile(r"\\([a-zA-Z]+)(-?\d+)? ?")


def _rtf_to_text(raw):
    data = raw.decode("latin-1")
    out = []
    i, n, uc = 0, len(data), 1
    while i < n:
        c = data[i]
        if c == "\\":
            m = _RTF_CONTROL.match(data, i)  # match in place - slicing data[i:] here is O(n^2)
            if m:
                word, num = m.group(1), m.group(2)
                if word == "u" and num is not None:
                    code = int(num)
                    out.append(chr(code + 65536 if code < 0 else code))
                    i = m.end()
                    skip = uc
                    while skip > 0 and i < n:
                        i += 4 if data[i] == "\\" and i + 1 < n and data[i + 1] == "'" else 1
                        skip -= 1
                    continue
                if word == "uc" and num:
                    uc = int(num)
                elif word in ("par", "row", "line"):
                    out.append("\n")
                elif word == "cell":
                    out.append("|")
                i = m.end()
                continue
            if i + 1 < n and data[i + 1] == "'":
                try:
                    out.append(bytes([int(data[i + 2:i + 4], 16)]).decode("cp1256"))
                except (ValueError, UnicodeDecodeError):
                    pass
                i += 4
                continue
            if i + 1 < n:
                out.append(data[i + 1])
            i += 2
            continue
        if c not in "{}\r\n":
            out.append(c)
        i += 1
    return "".join(out)


def _parse_rtf(data):
    rows = []
    for line in _rtf_to_text(data).split("\n"):
        cells = [c.strip() for c in line.split("|")]
        cells = [c for c in cells if c]
        if cells:
            rows.append(cells)
    return _rows_from_table(rows, _parse_dt_text)


def parse_scanner_file(data):
    """Returns deduplicated scan events: [{name, date, time(HH:MM), kind('in'/'out')}]."""
    if data[:4] == b"\xd0\xcf\x11\xe0":
        parser = _parse_xls
    elif data[:2] == b"PK":
        parser = _parse_xlsx
    elif data.lstrip()[:5] == b"{\\rtf":
        parser = _parse_rtf
    else:
        raise ScannerFileError("نوع الملف غير مدعوم - استخدم ملف Excel أو RTF الخاص بماكينة البصمة.")
    try:
        events = parser(data)
    except ScannerFileError:
        raise
    except Exception:
        raise ScannerFileError("تعذّرت قراءة الملف - تأكد إنه ملف ماكينة البصمة.")
    if not events:
        raise ScannerFileError("الملف لا يحتوي على أي حركات بصمة.")
    unique = {(e["name"], e["date"], e["time"], e["kind"]): e for e in events}
    return list(unique.values())


# ---------------------------------------------------------------- name matching

_TITLE_PREFIX = re.compile(r"^(م\s*\.?\s*/\s*|مهندس\s+)")


def normalize_name(name):
    s = _clean_name(name)
    s = _TITLE_PREFIX.sub("", s)
    s = s.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا").replace("ى", "ي").replace("ة", "ه")
    s = re.sub(r"ي+", "ي", s)  # يحيى / يحى
    s = re.sub(r"(^|\s)عبد\s+", r"\1عبد", s)  # join "عبد" with the next word (two spellings of one name)
    return re.sub(r"\s+", " ", s).strip()


def suggest_matches(scanner_names, employees, saved_aliases):
    """employees: [{id, name}] (active only). saved_aliases: {scanner_name: employee_id|None}.
    Returns {scanner_name: (employee_id|None, confidence)} where confidence is one of
    saved / exact / likely / none. Tiers run globally strongest-first so e.g. the
    an exact title-prefixed name claims the engineer before a bare name can."""
    valid_ids = {e["id"] for e in employees}
    result, taken = {}, set()
    for n in scanner_names:
        if n in saved_aliases and (saved_aliases[n] is None or saved_aliases[n] in valid_ids):
            result[n] = (saved_aliases[n], "saved")
            if saved_aliases[n]:
                taken.add(saved_aliases[n])

    norm = {e["id"]: normalize_name(e["name"]) for e in employees}
    tokens = {eid: set(v.split()) for eid, v in norm.items()}

    def run_tier(pick, confidence):
        for n in scanner_names:
            if n in result:
                continue
            free = [e for e in employees if e["id"] not in taken]
            eid = pick(n, free)
            if eid is not None:
                result[n] = (eid, confidence)
                taken.add(eid)

    def raw_exact(n, free):
        hits = [e["id"] for e in free if _clean_name(e["name"]) == n]
        return hits[0] if len(hits) == 1 else None

    def norm_exact(n, free):
        nn = normalize_name(n)
        hits = [e["id"] for e in free if norm[e["id"]] == nn]
        return hits[0] if len(hits) == 1 else None

    def subset(n, free):
        st = set(normalize_name(n).split())
        hits = [(len(st ^ tokens[e["id"]]), e["id"]) for e in free
                if st <= tokens[e["id"]] or tokens[e["id"]] <= st]
        if not hits:
            return None
        hits.sort()
        return hits[0][1] if len(hits) == 1 or hits[0][0] < hits[1][0] else None

    def overlap(n, free):
        st = set(normalize_name(n).split())
        hits = sorted(((len(st & tokens[e["id"]]), e["id"]) for e in free), reverse=True)
        if not hits or hits[0][0] < 2:
            return None
        return hits[0][1] if len(hits) == 1 or hits[0][0] > hits[1][0] else None

    run_tier(raw_exact, "exact")
    run_tier(norm_exact, "exact")
    run_tier(subset, "likely")
    run_tier(overlap, "likely")
    for n in scanner_names:
        result.setdefault(n, (None, "none"))
    return result
