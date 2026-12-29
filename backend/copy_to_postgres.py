"""Copy everything from the local SQLite file into the PostgreSQL database.

Run once, from the project folder, after putting DATABASE_URL in .env:

    .venv/bin/python backend/copy_to_postgres.py            # copies expenses.db
    .venv/bin/python backend/copy_to_postgres.py other.db   # or another file

It copies accounts (with their password hashes, so everyone keeps their
password), pending invites, expenses and receipts, keeping every id. Sessions are
not copied: everyone signs in again once. It refuses to run if the PostgreSQL
database already has accounts, so it can't mix two sets of data, and it copies in
one transaction: either everything arrives or nothing does.
"""

import sys
from contextlib import closing

import db as dbmod
from app import init_db, load_env

TABLES = {   # in an order that keeps every reference valid
    "users": ["id", "name", "email", "role", "password_hash"],
    "invites": ["token_hash", "user_id", "expires_at"],
    "expenses": ["id", "submitter_id", "amount_cents", "description", "status",
                 "decided_by", "decided_at", "created_at"],
    "receipts": ["expense_id", "content_type", "data", "uploaded_at"],
}


def main() -> int:
    load_env()
    source = sys.argv[1] if len(sys.argv) > 1 else "expenses.db"
    target = dbmod.default_target()
    if not dbmod.is_postgres(target):
        print("Set DATABASE_URL (in .env) to the PostgreSQL connection string first.")
        return 1
    if dbmod.is_postgres(source):
        print("The source must be a SQLite file.")
        return 1

    init_db(source)   # brings an older file up to date
    init_db(target)   # creates the tables in PostgreSQL
    print(f"Copying {dbmod.describe(source)} -> {dbmod.describe(target)}")
    with closing(dbmod.connect(source)) as src, closing(dbmod.connect(target)) as dst:
        if dst.execute("SELECT count(*) AS n FROM users").fetchone()["n"]:
            print("The PostgreSQL database already has accounts. Nothing copied.")
            return 1
        with dst:
            for table, cols in TABLES.items():
                rows = src.execute(f"SELECT {', '.join(cols)} FROM {table}").fetchall()
                sql = (f"INSERT INTO {table} ({', '.join(cols)})"
                       f" VALUES ({', '.join('?' for _ in cols)})")
                for r in rows:
                    values = [r[c] for c in cols]
                    if table == "users" and values[2]:
                        values[2] = values[2].lower()
                    dst.execute(sql, values)
                print(f"  {table}: {len(rows)}")
            # New rows must get ids after the copied ones.
            for table in ("users", "expenses"):
                dst.execute(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'),"
                            f" COALESCE((SELECT max(id) FROM {table}), 0) + 1, false)")
    print("Done. Start the server with DATABASE_URL set and sign in as before.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
