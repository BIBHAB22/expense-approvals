"""The PostgreSQL connection, for the app, the terminal tools and the tests.

DATABASE_URL is the connection string (for example a free Supabase project's
Session pooler string). It comes from the environment or the .env file.
"""

import os

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

IntegrityError = psycopg.IntegrityError


def default_target() -> str:
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is not set. Put the PostgreSQL connection string in .env "
                           "(see the README, Database).")
    return url


def describe(url: str) -> str:
    """Where the data lives, for messages, without the password."""
    host = url.split("@")[-1].split("/")[0]
    return f"PostgreSQL at {host}"


class Connection:
    """Rows come back as dicts (row["id"]). `with conn:` is one transaction:
    committed at the end, or rolled back on an error."""

    def __init__(self, raw: psycopg.Connection):
        self.raw = raw
        self._tx = []

    def execute(self, sql: str, params: tuple | list | None = None):
        return self.raw.execute(sql, params)

    def __enter__(self):
        tx = self.raw.transaction()
        tx.__enter__()
        self._tx.append(tx)
        return self

    def __exit__(self, *exc):
        return self._tx.pop().__exit__(*exc)

    def close(self):
        self.raw.close()


# autocommit: a read never leaves a transaction open; writes use `with conn:`.
# prepare_threshold=None: works through Supabase's connection pooler too.
_SETTINGS = {"autocommit": True, "row_factory": dict_row, "prepare_threshold": None}


def connect(url: str) -> Connection:
    """A single connection, for scripts and tests. Close it when done."""
    return Connection(psycopg.connect(url, **_SETTINGS))


class Database:
    """Hands out pooled connections to the web app, so a request doesn't pay for a
    new connection to a server that may be far away."""

    def __init__(self, url: str):
        self.pool = ConnectionPool(url, kwargs=_SETTINGS, min_size=1,
                                   max_size=int(os.environ.get("DB_POOL_SIZE", "5")), open=True)

    def connection(self):
        """A FastAPI dependency: yields a Connection for one request."""
        with self.pool.connection() as raw:
            yield Connection(raw)

    def close(self):
        self.pool.close()
