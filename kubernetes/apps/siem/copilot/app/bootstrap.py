"""Consume backend output privately. Only the first administrator password survives."""
import ast
import os
from pathlib import Path
import sys


def capture(lines, path):
    marker = "Admin user password:"
    for line in lines:
        if marker not in line or " plain=" not in line:
            continue
        try:
            password = ast.literal_eval(line.split(marker, 1)[1].split(" plain=", 1)[1].strip())
            if not isinstance(password, str) or len(password) != 24 or not password.isprintable():
                continue
            with path.open("x", encoding="utf-8") as handle:
                handle.write(password + "\n")
        except (OSError, ValueError, SyntaxError):
            # Never echo a malformed record or overwrite an existing password.
            continue


if __name__ == "__main__":
    os.umask(0o077)
    capture(sys.stdin, Path("/run/first-login/admin"))
