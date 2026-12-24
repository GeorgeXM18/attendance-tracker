"""Approval path of a saved sheet (period).

    عامل -> sends to مشرف -> مشرف reviews/fixes ("تحت المراجعة") and sends it to
    the مشرف عام -> مشرف عام reviews/fixes and sends it for approval ("مرسل
    للاعتماد") -> مدير approves -> حسابات can see it.
       ^ مشرف returns to عامل   ^ مشرف عام returns to مشرف   ^ مدير returns to مشرف عام (or مشرف)

Once a sheet is sent on, it's out of the sender's hands until it comes back.
مدير can approve at any step (e.g. the مشرف عام is away). Approved sheets are
locked for everyone; only مدير can reopen one. حسابات only sees approved sheets.
"""

STATUS_LABELS = {
    "draft": "مسودة عند العامل",
    "submitted": "تحت المراجعة عند المشرف",
    "returned_worker": "مرتجع للعامل",
    "general_review": "تحت المراجعة عند المشرف العام",
    "returned_general": "عند المشرف العام - رجّعه المدير",
    "reviewed": "مرسل للاعتماد (عند المدير)",
    "returned_supervisor": "مرتجع للمشرف",
    "approved": "معتمد",
}

# Where a new sheet starts, by who saved it first. A sheet مشرف saves himself
# is "under review" until he sends it; مدير still has to press "اعتماد" on his
# own sheets so nothing is approved by accident.
INITIAL_STATUS = {"worker": "draft", "supervisor": "submitted", "general": "general_review", "admin": "reviewed"}

EDITABLE = {
    "worker": {"draft", "returned_worker"},
    "supervisor": {"draft", "submitted", "returned_worker", "returned_supervisor"},
    "general": {"general_review", "returned_general"},
    "admin": set(STATUS_LABELS) - {"approved"},
    "accountant": set(),
}

# Statuses waiting on each role - the "المطلوب مني" list. (حسابات gets the
# newly approved sheets instead, worked out from when they last looked.)
TODO = {
    "worker": {"draft", "returned_worker"},
    "supervisor": {"submitted", "returned_supervisor"},
    "general": {"general_review", "returned_general"},
    "admin": {"reviewed"},
}

# Actions that ask for a reason (optional - may be left empty), shown on the sheet.
ASK_NOTE = {"return_worker", "return_supervisor", "return_general", "reopen"}

# action -> (roles allowed, statuses it can start from, new status, note required, label)
ACTIONS = {
    "send": ({"worker"}, {"draft", "returned_worker"}, "submitted", False, "إرسال للمشرف"),
    "forward": ({"supervisor"}, {"draft", "submitted", "returned_worker", "returned_supervisor"},
                "general_review", False, "إرسال للمشرف العام"),
    "return_worker": ({"supervisor"}, {"submitted", "returned_supervisor"},
                      "returned_worker", False, "إرجاع للعامل"),
    "forward_admin": ({"general"}, {"general_review", "returned_general"},
                      "reviewed", False, "إرسال للاعتماد"),
    # مشرف عام: what's with him; مدير: from any step (like approving, he can skip the مشرف عام)
    "return_supervisor": ({"general", "admin"}, {"general": {"general_review", "returned_general"},
                                                 "admin": {"general_review", "returned_general", "reviewed",
                                                           "submitted", "returned_worker", "draft"}},
                          "returned_supervisor", False, "إرجاع للمشرف"),
    "return_general": ({"admin"}, {"reviewed"}, "returned_general", False, "إرجاع للمشرف العام"),
    "approve": ({"admin"}, set(STATUS_LABELS) - {"approved"}, "approved", False, "اعتماد"),
    "reopen": ({"admin"}, {"approved"}, "reviewed", False, "إلغاء الاعتماد"),
}


def can_edit(role, status):
    return status in EDITABLE.get(role, set())


def can_delete(role, status):
    """مدير: any sheet, approved included. مشرف عام: any sheet that isn't approved,
    at any step (in his sections - checked by the caller). مشرف: only one not sent
    on yet (the same sheets he can still edit). Nobody else deletes."""
    if role == "admin":
        return True
    if role == "general":
        return status != "approved"
    return role == "supervisor" and can_edit(role, status)


def froms_for(action, role):
    """The statuses `role` may start `action` from (a set, or one set per role)."""
    froms = ACTIONS[action][1]
    return froms.get(role, set()) if isinstance(froms, dict) else froms


def actions_for(role, status):
    return [a for a, (roles, *_rest) in ACTIONS.items() if role in roles and status in froms_for(a, role)]


def locked_message(status):
    if status == "approved":
        return "السجل ده معتمد ومقفول - لازم المدير يعيد فتحه الأول"
    return f"السجل ده حالته \"{STATUS_LABELS.get(status, status)}\" ومش مسموح لك تعدله دلوقتي"


class StatusChanged(Exception):
    """The sheet's status changed since it was read (someone else acted on it)."""


def record(conn, period_id, from_status, to_status, action, note, user):
    # only changes the sheet if it's still in the status we checked
    cur = conn.execute(
        """UPDATE periods SET status=?, status_note=?, status_by=?, status_at=datetime('now','localtime')
           WHERE id=? AND (? IS NULL OR status=?)""",
        (to_status, note or None, user["display_name"], period_id, from_status, from_status),
    )
    if cur.rowcount != 1:
        raise StatusChanged()
