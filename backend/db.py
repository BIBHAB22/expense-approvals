"""One small layer over the two databases the app can use.

- PostgreSQL, when DATABASE_URL is set (for example a free Supabase project).
- SQLite otherwise: a single file, expenses.db, which is what the tests use.

The rest of the code writes SQL once, with ? placeholders, and reads rows by
column name (row["id"]); this layer turns ? into %s for PostgreSQL.
"""

import os
import sqlite3

try:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool
except ImportError:   # SQLite-only installs don't need the PostgreSQL driver
    psycopg = None

IntegrityError = (sqlite3.IntegrityError,) + ((psycopg.IntegrityError,) if psycopg else ())


def is_postgres(target: str) -> bool:
    return target.startswith(("postgres://", "postgresql://"))


def default_target() -> str:
    return os.environ.get("DATABASE_URL") or os.environ.get("EXPENSES_DB", "expenses.db")


def describe(target: str) -> str:
    """Where the data lives, for messages, without the password."""
    if not is_postgres(target):
        return f"SQLite file {target}"
    host = target.split("@")[-1].split("/")[0]
    return f"PostgreSQL at {host}"


class Connection:
    """`with conn:` is one transaction (committed, or rolled back on an error)."""

    def __init__(self, raw, postgres: bool):
        self.raw = raw
        self.postgres = postgres
        self._tx = []

    def execute(self, sql: str, params: tuple | list = ()):
        if self.postgres:
            return self.raw.execute(sql.replace("?", "%s"), params or None)
        return self.raw.execute(sql, params)

    def __enter__(self):
        if self.postgres:
            tx = self.raw.transaction()
            tx.__enter__()
            self._tx.append(tx)
        else:
            self.raw.__enter__()
        return self

    def __exit__(self, *exc):
        if self.postgres:
            return self._tx.pop().__exit__(*exc)
        return self.raw.__exit__(*exc)

    def close(self):
        self.raw.close()


def _pg_kwargs() -> dict:
    # autocommit: a read never leaves a transaction open; writes use `with conn:`.
    # prepare_threshold=None: works through Supabase's connection pooler too.
    return {"autocommit": True, "row_factory": dict_row, "prepare_threshold": None}


def _need_driver():
    if psycopg is None:
        raise RuntimeError("DATABASE_URL is set but the PostgreSQL driver is missing: "
                           ".venv/bin/pip install -r requirements.txt")


def connect(target: str) -> Connection:
    """A single connection, for scripts and tests. Close it when done."""
    if is_postgres(target):
        _need_driver()
        return Connection(psycopg.connect(target, **_pg_kwargs()), postgres=True)
    raw = sqlite3.connect(target, timeout=10)
    raw.row_factory = sqlite3.Row
    raw.execute("PRAGMA foreign_keys = ON")
    return Connection(raw, postgres=False)


class Database:
    """Hands out connections to the web app: pooled for PostgreSQL, so a request
    doesn't pay for a new connection to a server that may be far away."""

    def __init__(self, target: str):
        self.target = target
        self.postgres = is_postgres(target)
        self.pool = None
        if self.postgres:
            _need_driver()
            self.pool = ConnectionPool(target, kwargs=_pg_kwargs(), min_size=1,
                                       max_size=int(os.environ.get("DB_POOL_SIZE", "5")), open=True)

    def connection(self):
        """A FastAPI dependency: yields a Connection for one request."""
        if self.pool:
            with self.pool.connection() as raw:
                yield Connection(raw, postgres=True)
        else:
            conn = connect(self.target)
            try:
                yield conn
            finally:
                conn.close()

    def close(self):
        if self.pool:
            self.pool.close()
