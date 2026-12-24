import base64
import socket
import threading
import time

import webview

from app import app
from db import init_db

HOST = "127.0.0.1"
PORT = 5000

window = None  # set in main(), used by Api to open the save dialog


def port_is_open():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex((HOST, PORT)) == 0


def start_server():
    init_db()
    app.run(host=HOST, port=PORT, debug=False, use_reloader=False)


class Api:
    """Exposed to the page as window.pywebview.api. The page downloads the Excel
    file itself (so it carries the login session) and hands the bytes here,
    to be saved with pywebview's own Save dialog (Excel-only filter) - WebView2's
    native download dialog uses an "All files" filter, so renaming the file
    there drops the .xlsx extension and it won't open in Excel anymore."""

    def save_bytes(self, data_b64, suggested_name):
        try:
            data = base64.b64decode(data_b64)
        except Exception as e:
            return {"ok": False, "error": str(e)}

        name = suggested_name or "تصدير.xlsx"
        if not name.lower().endswith(".xlsx"):
            name += ".xlsx"

        result = window.create_file_dialog(
            webview.FileDialog.SAVE,
            save_filename=name,
            file_types=("Excel Files (*.xlsx)",),
        )
        if not result:
            return {"ok": False, "cancelled": True}
        path = result if isinstance(result, str) else result[0]
        if not path.lower().endswith(".xlsx"):
            path += ".xlsx"

        with open(path, "wb") as f:
            f.write(data)
        return {"ok": True, "path": path}


def main():
    global window

    t = threading.Thread(target=start_server, daemon=True)
    t.start()

    for _ in range(50):
        if port_is_open():
            break
        time.sleep(0.1)

    # Without this, the desktop window silently blocks every file download
    # (Excel export/template) - WebView2 cancels downloads unless explicitly allowed.
    webview.settings["ALLOW_DOWNLOADS"] = True

    window = webview.create_window(
        "سجل حضور الموظفين - شركة نموذجية",
        f"http://{HOST}:{PORT}",
        width=1300,
        height=850,
        min_size=(900, 600),
        js_api=Api(),
    )
    webview.start()


if __name__ == "__main__":
    main()
