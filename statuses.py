"""The day statuses - the one place to change them.

Used by the entry grid, the Excel forms (dropdowns), the import checks, the
fingerprint comparison and the payroll report.
"""

# Work days (Sunday-Thursday), in dropdown order. (2026-10: "اجازة" was split into
# ا.امن - security only - and ا.زواج / ا.وفاة for everyone; old days converted in db.py.)
STATUSES = ["حضور", "غياب", "ا.سنوي", "ا.عارضة", "ا.مرضي", "ا.رسمية", "ا.زواج", "ا.وفاة", "مأمورية", "سفر", "اذن"]

# Security only (anyone ticked "بيشتغل الجمعة والسبت" - every أمن job is): extra, on any day.
GUARD_STATUSES = ["ا.امن"]

# Friday/Saturday: blank by default; these only for someone who worked.
WEEKEND_STATUSES = ["اضافى", "سفر", "مأمورية"]

# Friday/Saturday for employees ticked "بيشتغل الجمعة والسبت" (e.g. factory
# security): no blank - حضور by default, like a work day.
WEEKEND_WORKER_STATUSES = ["حضور", "ا.امن", "ا.زواج", "ا.وفاة", "مأمورية", "سفر", "اضافى"]

# Ticked automatically the first time (when the setting is added).
WEEKEND_WORKERS_AT_START = []  # employee names to tick automatically, e.g. ["Name 1"]


def workday_statuses(guard):
    """A work day's choices: everyone's, plus ا.امن for security (works_weekends)."""
    return STATUSES + (GUARD_STATUSES if guard else [])


def is_security(job_title):
    """Security staff (job title with "أمن") always work weekends."""
    t = (job_title or "").replace("أ", "ا").replace("إ", "ا")
    return "امن" in t

# Old names -> current names. Saved sheets are renamed once on startup (db.py),
# and forms filled with the old dropdown are converted on import.
RENAMES = {
    "سنوى": "ا.سنوي",
    "مرضى": "ا.مرضي",
    "مامورية": "مأمورية",
    "عيد": "ا.رسمية",
}

# "تسجيل الحضور من البصمة": the reasons a مشرف picks for someone who didn't scan.
NO_SCAN_REASONS = ["غياب", "ا.سنوي", "ا.عارضة", "ا.مرضي", "ا.رسمية", "ا.زواج", "ا.وفاة", "مأمورية", "سفر", "اذن"]

# Fingerprint comparison: written as present -> needs a scan; away on duty ->
# no scan needed. Every other status with a scan is a contradiction.
PRESENT = {"حضور", "اضافى"}
NO_SCAN_NEEDED = {"مأمورية", "سفر"}

# Payroll report column order.
REPORT_ORDER = ["حضور", "اضافى", "مأمورية", "سفر", "ا.سنوي", "ا.عارضة", "ا.مرضي", "ا.رسمية", "ا.امن", "ا.زواج",
                "ا.وفاة", "اجازة", "اذن", "غياب"]  # اجازة: old days not converted
