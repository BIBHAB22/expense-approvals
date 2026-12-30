"""The tests run against a local, throwaway PostgreSQL database.

Every table in it is dropped before each test and the migrations run again, so
never point it at a database with data you want to keep. By default it is
postgresql://localhost/expenses_test; set TEST_DATABASE_URL to use another one.
Make it once with:  createdb expenses_test
"""

import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))
import db as dbmod  # noqa: E402

TEST_URL = os.environ.get("TEST_DATABASE_URL", "postgresql://localhost/expenses_test")
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", None}


@pytest.fixture
def db_target():
    if urlsplit(TEST_URL).hostname not in LOCAL_HOSTS:
        pytest.exit("TEST_DATABASE_URL must be a local database: the tests delete every table in it.")
    try:
        conn = dbmod.connect(TEST_URL)
    except Exception as e:
        pytest.exit(f"Can't reach the test database {TEST_URL} ({e.__class__.__name__}). "
                    "Start PostgreSQL and run: createdb expenses_test")
    try:
        conn.execute("DROP TABLE IF EXISTS login_failures, receipts, expenses, invites, sessions, users CASCADE")
        conn.execute("DROP SCHEMA IF EXISTS supabase_migrations CASCADE")   # so the migrations run again
    finally:
        conn.close()
    return TEST_URL
