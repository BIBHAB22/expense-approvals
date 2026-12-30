"""Password guessing is slowed down: 5 wrong passwords lock that email for 15 minutes."""

import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))
from app import LOGIN_LOCK_MINUTES, LOGIN_MAX_FAILURES, create_app, create_user  # noqa: E402
from db import connect  # noqa: E402

PASSWORD = "test-password-alice"


@pytest.fixture
def client(db_target):
    app = create_app(db_target)
    with closing(connect(db_target)) as conn:
        create_user(conn, "Alice", "alice@example.com", "staff", PASSWORD)
        create_user(conn, "Bob", "bob@example.com", "staff", "test-password-bob")
    c = TestClient(app)
    c.db_target = db_target
    return c


def login(c, email="alice@example.com", password=PASSWORD):
    return c.post("/api/login", json={"email": email, "password": password})


def test_five_wrong_passwords_lock_the_email(client):
    for _ in range(LOGIN_MAX_FAILURES):
        assert login(client, password="guess").status_code == 401
    # Locked now, even with the right password, and the reply says for how long.
    r = login(client)
    assert r.status_code == 429
    assert "15 minutes" in r.json()["detail"] and r.headers["Retry-After"] == "900"
    assert "session" not in r.cookies
    # Case doesn't get round it, and other people can still sign in.
    assert login(client, email="ALICE@example.com").status_code == 429
    assert login(client, email="bob@example.com", password="test-password-bob").status_code == 200


def test_unknown_emails_are_locked_the_same_way(client):
    # So the lock doesn't reveal which emails have accounts.
    for _ in range(LOGIN_MAX_FAILURES):
        assert login(client, email="nobody@example.com", password="guess").status_code == 401
    assert login(client, email="nobody@example.com", password="guess").status_code == 429


def test_a_right_password_clears_earlier_mistakes(client):
    for _ in range(LOGIN_MAX_FAILURES - 1):
        login(client, password="guess")
    assert login(client).status_code == 200
    for _ in range(LOGIN_MAX_FAILURES - 1):
        assert login(client, password="guess").status_code == 401
    assert login(client).status_code == 200


def test_the_lock_ends_after_15_minutes(client):
    for _ in range(LOGIN_MAX_FAILURES):
        login(client, password="guess")
    assert login(client).status_code == 429
    # Move the wrong attempts back in time, as if 15 minutes had passed.
    then = (datetime.now(timezone.utc) - timedelta(minutes=LOGIN_LOCK_MINUTES, seconds=1)).isoformat()
    with closing(connect(client.db_target)) as conn, conn:
        conn.execute("UPDATE login_failures SET failed_at = %s", (then,))
    assert login(client).status_code == 200
