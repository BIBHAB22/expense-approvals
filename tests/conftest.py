"""Where the tests keep their data.

By default each test gets a new SQLite file. To run the same tests on PostgreSQL,
point TEST_DATABASE_URL at an empty, throwaway database; every table in it is
dropped before each test, and the migrations run again:

    TEST_DATABASE_URL=postgresql://localhost/expenses_test .venv/bin/pytest
"""

import os
import sys
from contextlib import closing
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))
import db as dbmod  # noqa: E402


@pytest.fixture
def db_target(tmp_path):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        return str(tmp_path / "test.db")
    with closing(dbmod.connect(url)) as conn:
        conn.execute("DROP TABLE IF EXISTS receipts, expenses, invites, sessions, users CASCADE")
        conn.execute("DROP SCHEMA IF EXISTS supabase_migrations CASCADE")   # so the migrations run again
    return url
