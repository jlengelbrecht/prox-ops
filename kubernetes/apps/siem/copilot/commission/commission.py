"""One-time adoption of the existing, unused CoPilot pilot administrator before API startup."""
import os
from pathlib import Path
import re


def commission(db, hashed, done):
    if done.is_file():
        return
    if not re.fullmatch(r"\$2[aby]\$10\$[./A-Za-z0-9]{53}", hashed):
        raise ValueError("Invalid bootstrap hash")
    with db.cursor() as cursor:
        cursor.execute(
            "SELECT id, username, email, role_id, disabled_at, last_login_at, "
            "must_change_password, password FROM `user` WHERE username=%s FOR UPDATE",
            ("admin",),
        )
        rows = cursor.fetchall()
        if len(rows) != 1 or rows[0][1:7] != ("admin", "admin@admin.com", 1, None, None, 0):
            raise ValueError("Expected the unused factory admin")
        user_id, *_, current = rows[0]
        # A crash between commit and marking completion can safely repeat this check.
        if current != hashed:
            cursor.execute("UPDATE `user` SET password=%s WHERE id=%s", (hashed, user_id))
            if cursor.rowcount != 1:
                raise RuntimeError("Admin update failed")
    db.commit()
    done.touch(mode=0o600, exist_ok=False)


def main():
    import pymysql

    done = Path("/run/commission/admin-v1.done")
    if done.is_file():
        return
    hashed = Path("/run/admin-hash/hash").read_text(encoding="ascii").strip()
    with pymysql.connect(
        host="127.0.0.1",
        user="copilot",
        password=os.environ["MYSQL_PASSWORD"],
        database="copilot",
        autocommit=False,
        connect_timeout=5,
    ) as db:
        commission(db, hashed, done)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("CoPilot admin commissioning failed. Review the pilot prerequisites.") from None
