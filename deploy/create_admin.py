"""Create an administrator without replacing an existing account or logging secrets."""

import argparse
import getpass
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import db
from pwdlib import PasswordHash


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--username", default="admin")
    parser.add_argument("--password-stdin", action="store_true")
    args = parser.parse_args()
    username = args.username.strip()
    if not 1 <= len(username) <= 80:
        parser.error("Username must contain 1 to 80 characters")
    if args.password_stdin:
        password = sys.stdin.readline().rstrip("\r\n")
    else:
        password = getpass.getpass("Administrator password (12+ characters): ")
        if password != getpass.getpass("Confirm password: "):
            parser.error("Passwords do not match")
    if not 12 <= len(password) <= 256:
        parser.error("Password must contain 12 to 256 characters")
    db.init()
    with db.connect() as connection:
        if connection.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
            parser.error("Account already exists; no changes made")
        connection.execute(
            "INSERT INTO users(username,password_hash,role) VALUES(?,?,'admin')",
            (username, PasswordHash.recommended().hash(password)),
        )
    print("Administrator created")


if __name__ == "__main__":
    main()
