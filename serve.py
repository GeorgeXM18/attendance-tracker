"""Server entry point (used by the Docker container).

- Serves the app with waitress (a production web server) on all interfaces.
- First start: if there's no database yet but backups/restore-me.db exists,
  that file becomes the database - this is how existing data is moved onto
  the server.
- Backs the database up at startup and then every day into BACKUP_DIR. The
  newest KEEP_BACKUPS daily copies are kept, and separately the newest
  KEEP_OTHER startup/update/manual copies - so frequent restarts or updates
  can never push the daily history out.
- Pulls the fingerprint device every night at the time set in the app
  (device_sync.py), retrying every 30 minutes if the device doesn't answer.
"""
import os
import shutil
import sqlite3
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import db

BACKUP_DIR = Path(os.environ.get("ATTENDANCE_BACKUP_DIR") or db.DATA_DIR / "backups")
KEEP_BACKUPS = int(os.environ.get("KEEP_BACKUPS") or 30)
KEEP_OTHER = int(os.environ.get("KEEP_OTHER_BACKUPS") or 20)
PORT = int(os.environ.get("PORT") or 5000)


def restore_initial_db():
    seed = BACKUP_DIR / "restore-me.db"
    if not db.DB_PATH.exists() and seed.exists():
        db.DATA_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copy2(seed, db.DB_PATH)
        seed.rename(seed.with_name(f"restore-me.used-{datetime.now():%Y%m%d-%H%M%S}.db"))
        print(f"restored initial database from {seed}", flush=True)


def backup(label="daily"):
    """Consistent copy via SQLite's backup API (safe while users are saving)."""
    if not db.DB_PATH.exists():
        return None
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    target = BACKUP_DIR / f"attendance-{datetime.now():%Y-%m-%d_%H%M}-{label}.db"
    src = sqlite3.connect(db.DB_PATH)
    dst = sqlite3.connect(target)
    src.backup(dst)
    # plain single-file mode, so the backup never depends on a -wal side file
    dst.execute("PRAGMA journal_mode=DELETE")
    src.close()
    dst.close()
    daily = sorted(BACKUP_DIR.glob("attendance-*-daily.db"))
    other = sorted(f for f in BACKUP_DIR.glob("attendance-*.db") if not f.name.endswith("-daily.db"))
    for f in daily[:-KEEP_BACKUPS] + other[:-KEEP_OTHER]:
        f.unlink()
    return target


def _backup_loop():
    while True:
        time.sleep(24 * 3600)
        try:
            backup("daily")
        except Exception as e:  # a failed backup must never take the server down
            print(f"backup failed: {e}", flush=True)


def _device_loop():
    import device_sync
    time.sleep(30)  # let the server finish starting first
    while True:
        conn = None
        try:
            conn = db.connect()
            result = device_sync.run_scheduled(conn)
            if result:
                print(f"fingerprint device pull: {result['message']}", flush=True)
        except Exception as e:  # a failed pull must never take the server down
            print(f"fingerprint device pull failed: {e}", flush=True)
        finally:
            if conn is not None:
                conn.close()
        time.sleep(60)


def reset_password(username, password):
    """Recovery when a manager is locked out - only runnable on the server
    machine itself, so it needs physical/admin access, not a web login."""
    import auth
    if len(password) < 6:
        return "password must be at least 6 characters"
    conn = db.connect()
    cur = conn.execute(
        "UPDATE users SET password_hash=?, active=1, session_version=session_version+1 WHERE username=?",
        (auth.hash_password(password), username),
    )
    conn.commit()
    users = [r["username"] for r in conn.execute("SELECT username FROM users ORDER BY id")]
    conn.close()
    if not cur.rowcount:
        return f"no user named '{username}'. Existing users: {', '.join(users) or '(none)'}"
    return f"password reset for '{username}'"


def restore(path):
    """Replace the database with a backup file (the app must be stopped - see
    restore_backup.bat). The current database is backed up first, so a restore
    can itself be undone."""
    src_path = Path(path)
    if not src_path.is_file():
        return f"file not found: {src_path}"
    with open(src_path, "rb") as f:
        if f.read(16) != b"SQLite format 3\x00":
            return f"not a database file: {src_path.name}"
    try:
        check = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
        ok = check.execute("PRAGMA integrity_check").fetchone()[0] == "ok" and             check.execute("SELECT 1 FROM sqlite_master WHERE name='users'").fetchone()
        check.close()
    except sqlite3.DatabaseError:
        ok = False
    if not ok:
        return f"damaged or not an attendance database: {src_path.name} - nothing changed"
    before = backup("pre-restore")
    db.DATA_DIR.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(src_path)
    dst = sqlite3.connect(db.DB_PATH)
    src.backup(dst)
    dst.close()
    src.close()
    db.init_db()  # bring an older backup up to the current tables
    return f"restored {src_path.name}" + (f" (previous data saved as {before.name})" if before else "")


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "backup":
        print(backup(sys.argv[2] if len(sys.argv) > 2 else "manual"))
        return
    if len(sys.argv) == 4 and sys.argv[1] == "reset-password":
        print(reset_password(sys.argv[2], sys.argv[3]))
        return
    if len(sys.argv) == 2 and sys.argv[1] == "pull":
        import device_sync
        db.init_db()
        conn = db.connect()
        print(device_sync.pull(conn)["message"])
        conn.close()
        return
    if len(sys.argv) == 3 and sys.argv[1] == "restore":
        print(restore(sys.argv[2]))
        return
    if len(sys.argv) == 2 and sys.argv[1] == "reset-password-stdin":
        # username and password on two lines (used by reset_password.bat)
        sys.stdin.reconfigure(encoding="utf-8-sig")
        lines = sys.stdin.read().splitlines()
        if len(lines) < 2:
            print("need a username and a password")
            return
        print(reset_password(lines[0].strip(), lines[1]))
        return
    restore_initial_db()
    db.init_db()
    try:
        backup("startup")
    except Exception as e:  # e.g. disk full - the app must still start
        print(f"startup backup failed: {e}", flush=True)
    threading.Thread(target=_backup_loop, daemon=True).start()
    threading.Thread(target=_device_loop, daemon=True).start()

    from waitress import serve
    from app import app
    print(f"serving on port {PORT}", flush=True)
    serve(app, host="0.0.0.0", port=PORT, threads=8)


if __name__ == "__main__":
    main()
