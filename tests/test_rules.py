"""Five tests, one per rule. Run with:  .venv/bin/pytest -v"""

import json
import socket
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

BACKEND = Path(__file__).resolve().parent.parent / "backend"
sys.path.insert(0, str(BACKEND))
from app import create_app  # noqa: E402

# Test accounts, written to a temporary seed file for each test:
# Alice, Bob (staff); Maria, Mike (managers).
USERS = [(1, "Alice", "staff"), (2, "Bob", "staff"), (3, "Maria", "manager"), (4, "Mike", "manager")]
PASSWORDS = {name: f"test-password-{name.lower()}" for _, name, _ in USERS}
MARIA_ID, MIKE_ID = 3, 4


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "test.db")


@pytest.fixture
def app(db_path, tmp_path):
    seed = tmp_path / "seed_users.json"
    seed.write_text(json.dumps([{"id": i, "name": n, "role": r, "password": PASSWORDS[n]} for i, n, r in USERS]))
    return create_app(db_path, seed)


@pytest.fixture
def signed_in(app):
    """signed_in("Maria") -> a client holding Maria's session cookie."""
    def make(name):
        c = TestClient(app)
        r = c.post("/api/login", json={"name": name, "password": PASSWORDS[name]})
        assert r.status_code == 200, r.text
        return c
    return make


def submit(client, amount="42.50", description="Taxi to client"):
    r = client.post("/api/expenses", json={"amount": amount, "description": description})
    assert r.status_code == 201, r.text
    return r.json()


# 1. Staff enter an expense, a manager approves or rejects it.
def test_staff_submits_and_manager_decides(signed_in):
    alice, bob, maria, mike = (signed_in(n) for n in ("Alice", "Bob", "Maria", "Mike"))
    e1 = submit(alice, "42.50")
    e2 = submit(bob, "15.00", "Lunch")
    assert e1["status"] == "pending" and e1["amount"] == "42.50"

    r = maria.post(f"/api/expenses/{e1['id']}/approve")
    assert r.status_code == 200 and r.json()["status"] == "approved"
    assert r.json()["decided_by"] == MARIA_ID

    r = mike.post(f"/api/expenses/{e2['id']}/reject")
    assert r.status_code == 200 and r.json()["status"] == "rejected"

    # Staff cannot decide anything, not even someone else's expense.
    e3 = submit(bob)
    assert alice.post(f"/api/expenses/{e3['id']}/approve").status_code == 403


# 2. Nobody approves their own expense, and nobody can pretend to be someone
#    else to get round that. Tested straight against the API over real HTTP,
#    with no page involved, as an attacker would call it.
def test_manager_cannot_approve_own_expense_via_raw_http(app, db_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        while not server.started:
            time.sleep(0.02)
        base = f"http://127.0.0.1:{port}"

        # A wrong password gets no session.
        r = httpx.post(f"{base}/api/login", json={"name": "Maria", "password": "guess"})
        assert r.status_code == 401 and "session" not in r.cookies

        maria = httpx.Client(base_url=base)
        assert maria.post("/api/login", json={"name": "Maria", "password": PASSWORDS["Maria"]}).status_code == 200
        mine = maria.post("/api/expenses", json={"amount": 900, "description": "Hotel"}).json()

        for action in ("approve", "reject"):
            r = maria.post(f"/api/expenses/{mine['id']}/{action}")
            assert r.status_code == 403, r.text

        # The old trick - claiming to be Mike in a header - no longer works,
        # with or without Maria's own cookie, and neither does a made-up cookie.
        url = f"{base}/api/expenses/{mine['id']}/approve"
        assert httpx.post(url, headers={"X-User-Id": str(MIKE_ID)}).status_code == 401
        assert maria.post(url, headers={"X-User-Id": str(MIKE_ID)}).status_code == 403
        assert httpx.post(url, cookies={"session": "made-up-token"}).status_code == 401

        # After signing out, the old cookie value is dead on the server too.
        old_token = maria.cookies["session"]
        maria.post("/api/logout")
        assert httpx.get(f"{base}/api/expenses", cookies={"session": old_token}).status_code == 401

        mike = httpx.Client(base_url=base)
        mike.post("/api/login", json={"name": "Mike", "password": PASSWORDS["Mike"]})
        listed = mike.get("/api/expenses").json()
        assert [x["status"] for x in listed if x["id"] == mine["id"]] == ["pending"]
        assert mike.post(f"/api/expenses/{mine['id']}/approve").status_code == 200  # another manager may

        # A session past its expiry time is refused.
        with sqlite3.connect(db_path) as conn:
            conn.execute("UPDATE sessions SET expires_at = '2000-01-01T00:00:00+00:00'")
        assert mike.get("/api/expenses").status_code == 401
    finally:
        server.should_exit = True
        thread.join(timeout=5)

    # And even code that skips the API entirely is stopped by the database.
    with sqlite3.connect(db_path) as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE expenses SET decided_by = submitter_id WHERE id = ?", (mine["id"],))


# 3. Clicking Approve twice counts once.
def test_double_approve_counts_once(signed_in):
    alice, bob, maria, mike = (signed_in(n) for n in ("Alice", "Bob", "Maria", "Mike"))
    e = submit(alice)
    first = maria.post(f"/api/expenses/{e['id']}/approve")
    second = maria.post(f"/api/expenses/{e['id']}/approve")
    assert first.status_code == 200
    assert second.status_code == 409
    after = [x for x in maria.get("/api/expenses").json() if x["id"] == e["id"]][0]
    assert after["decided_at"] == first.json()["decided_at"]  # untouched by the second click

    # Twenty simultaneous clicks from two managers: exactly one wins.
    e2 = submit(bob)
    def click(i):
        client = maria if i % 2 else mike
        action = "approve" if i % 3 else "reject"
        return client.post(f"/api/expenses/{e2['id']}/{action}").status_code
    with ThreadPoolExecutor(max_workers=20) as pool:
        codes = list(pool.map(click, range(20)))
    assert codes.count(200) == 1 and codes.count(409) == 19


# 4. Wrong entries are refused and nothing is stored.
def test_invalid_entries_refused(app, signed_in):
    alice = signed_in("Alice")
    bad = [
        {"amount": -500, "description": "Refund to myself"},
        {"amount": 0, "description": "Nothing"},
        {"amount": "12.345", "description": "Fractions of a cent"},
        {"amount": 1_000_000, "description": "Typo, too big"},
        {"amount": "NaN", "description": "Not a number"},
        {"amount": "abc", "description": "Text"},
        {"amount": True, "description": "Boolean"},
        {"amount": 10, "description": "   "},
        {"amount": 10, "description": "x" * 201},
        {"amount": 10},
        {"amount": 10, "description": "ok", "status": "approved"},  # cannot self-set status
    ]
    for body in bad:
        r = alice.post("/api/expenses", json=body)
        assert r.status_code == 422, (body, r.status_code, r.text)

    # Not signed in at all: refused.
    assert TestClient(app).post("/api/expenses", json={"amount": 5, "description": "x"}).status_code == 401
    assert signed_in("Maria").get("/api/expenses").json() == []


# 5. Deciding something that is already decided, or does not exist, is refused.
def test_cannot_flip_a_decision_or_decide_missing(signed_in):
    alice, maria, mike = (signed_in(n) for n in ("Alice", "Maria", "Mike"))
    e = submit(alice)
    assert maria.post(f"/api/expenses/{e['id']}/reject").status_code == 200
    r = mike.post(f"/api/expenses/{e['id']}/approve")
    assert r.status_code == 409 and "rejected" in r.json()["detail"]
    assert maria.post("/api/expenses/9999/approve").status_code == 404
