"""Terminal account tools, for whoever runs the server.

Run from the project folder (the same folder you start the server from):

    .venv/bin/python backend/manage_users.py create-admin you@company.com Your Name
    .venv/bin/python backend/manage_users.py reset-password someone@company.com
    .venv/bin/python backend/manage_users.py set-email "Your Name" you@company.com

Passwords are typed at a hidden prompt and only their hash is stored.
After the first admin exists, add everyone else from the People screen in the app;
they get an emailed invite and choose their own password.
"""

import argparse
import getpass
import os
import sqlite3
import sys
from contextlib import closing

from app import MIN_PASSWORD, create_user, hash_password, init_db, normalize_email


def ask_password() -> str:
    while True:
        first = getpass.getpass("Password (typing is hidden): ")
        if len(first) < MIN_PASSWORD:
            print(f"Use at least {MIN_PASSWORD} characters.")
            continue
        if getpass.getpass("Type it again: ") != first:
            print("The two passwords did not match. Try again.")
            continue
        return first


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage expense-approval accounts.")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("create-admin", help="create an admin account")
    p.add_argument("email")
    p.add_argument("name", nargs="+")
    sub.add_parser("reset-password", help="set a new password for any account").add_argument("email")
    p = sub.add_parser("set-email", help="give an existing account (found by name) an email address")
    p.add_argument("name")
    p.add_argument("email")
    args = parser.parse_args()

    db_path = os.environ.get("EXPENSES_DB", "expenses.db")
    init_db(db_path)
    with closing(sqlite3.connect(db_path)) as conn:
        try:
            email = normalize_email(args.email)
        except ValueError as e:
            print(e)
            return 1

        if args.command == "create-admin":
            name = " ".join(args.name)
            password = ask_password()
            try:
                create_user(conn, name, email, "admin", password)
            except sqlite3.IntegrityError:
                print(f"There is already an account for {email}.")
                return 1
            print(f"Admin {name} created. Sign in at http://127.0.0.1:8765 with {email}.")

        elif args.command == "reset-password":
            row = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
            if row is None:
                print(f"No account for {email}.")
                return 1
            password = ask_password()
            with conn:
                conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(password), row[0]))
                # Sign them out everywhere and cancel any open invite.
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (row[0],))
                conn.execute("DELETE FROM invites WHERE user_id = ?", (row[0],))
            print(f"Password for {email} changed.")

        else:  # set-email
            rows = conn.execute("SELECT id FROM users WHERE name = ?", (args.name,)).fetchall()
            if len(rows) != 1:
                print(f"Found {len(rows)} accounts named {args.name!r}; need exactly one.")
                return 1
            try:
                with conn:
                    conn.execute("UPDATE users SET email = ? WHERE id = ?", (email, rows[0][0]))
            except sqlite3.IntegrityError:
                print(f"{email} is already used by another account.")
                return 1
            print(f"{args.name} now signs in with {email}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
