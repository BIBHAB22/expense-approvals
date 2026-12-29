"""Five tests, one per rule. Run with:  .venv/bin/pytest -v"""

import socket
import sys
import threading
import time
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

BACKEND = Path(__file__).resolve().parent.parent / "backend"
sys.path.insert(0, str(BACKEND))
import app as app_module  # noqa: E402
from app import create_app, create_user  # noqa: E402
from db import IntegrityError, connect  # noqa: E402

# Test accounts, created fresh for each test (in this order, so the ids are known):
# Alice, Bob (staff); Maria, Mike (managers); Ada (admin).
USERS = [("Alice", "staff"), ("Bob", "staff"), ("Maria", "manager"), ("Mike", "manager"), ("Ada", "admin")]
PASSWORDS = {name: f"test-password-{name.lower()}" for name, _ in USERS}
EMAILS = {name: f"{name.lower()}@example.com" for name, _ in USERS}
MARIA_ID, MIKE_ID = 3, 4


@pytest.fixture
def db_path(db_target):
    return db_target   # a new SQLite file, or a clean PostgreSQL database (see conftest.py)


@pytest.fixture
def app(db_path):
    application = create_app(db_path)
    with closing(connect(db_path)) as conn:
        for name, role in USERS:
            create_user(conn, name, EMAILS[name], role, PASSWORDS[name])
    return application


@pytest.fixture
def signed_in(app):
    """signed_in("Maria") -> a client holding Maria's session cookie."""
    def make(name):
        c = TestClient(app)
        r = c.post("/api/login", json={"email": EMAILS[name], "password": PASSWORDS[name]})
        assert r.status_code == 200, r.text
        return c
    return make


def submit(client, amount="42.50", description="Taxi to client"):
    r = client.post("/api/expenses", json={"amount": amount, "description": description})
    assert r.status_code == 201, r.text
    return r.json()


# 1. Staff enter an expense, a manager approves or rejects it.
def test_staff_submits_and_manager_decides(signed_in, app, monkeypatch):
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

    # Only an admin adds people, by email; the person gets an invite and picks a password.
    outbox = []
    monkeypatch.setattr(app_module, "send_email", lambda to, subject, body: outbox.append((to, body)) or True)
    ada = signed_in("Ada")
    new = {"name": "Priya", "email": "Priya@Example.com", "role": "staff"}
    assert alice.post("/api/users", json=new).status_code == 403
    assert maria.post("/api/users", json=new).status_code == 403
    r = ada.post("/api/users", json=new)
    assert r.status_code == 201 and r.json()["email_sent"] and "invite_link" not in r.json()
    assert ada.post("/api/users", json=new).status_code == 409                          # email taken
    assert ada.post("/api/users", json={**new, "email": "not-an-email"}).status_code == 422
    to, body = outbox[0]
    assert to == "priya@example.com"
    token = body.split("#invite=")[1].split()[0]

    priya = TestClient(app)
    assert priya.post("/api/login", json={"email": to, "password": "anything-at-all"}).status_code == 401  # not yet
    # A guessed token is refused even while Priya's real invite is still open.
    assert priya.post("/api/invites/accept", json={"token": "made-up", "password": "hijack-pw-1"}).status_code == 400
    assert priya.post("/api/invites/accept", json={"token": token, "password": "priya-own-pw"}).status_code == 200
    assert priya.post("/api/invites/accept", json={"token": token, "password": "again-pw-1"}).status_code == 400  # one use
    assert priya.post("/api/login", json={"email": to, "password": "priya-own-pw"}).status_code == 200
    submit(priya)                                                                         # Priya can submit

    # Admins do not submit or review expenses.
    assert ada.post(f"/api/expenses/{e3['id']}/approve").status_code == 403
    assert ada.post("/api/expenses", json={"amount": 5, "description": "x"}).status_code == 403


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
        r = httpx.post(f"{base}/api/login", json={"email": EMAILS["Maria"], "password": "guess"})
        assert r.status_code == 401 and "session" not in r.cookies

        maria = httpx.Client(base_url=base)
        assert maria.post("/api/login", json={"email": EMAILS["Maria"], "password": PASSWORDS["Maria"]}).status_code == 200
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
        mike.post("/api/login", json={"email": EMAILS["Mike"], "password": PASSWORDS["Mike"]})
        listed = mike.get("/api/expenses").json()
        assert [x["status"] for x in listed if x["id"] == mine["id"]] == ["pending"]
        assert mike.post(f"/api/expenses/{mine['id']}/approve").status_code == 200  # another manager may

        # A session past its expiry time is refused.
        with closing(connect(db_path)) as conn, conn:
            conn.execute("UPDATE sessions SET expires_at = '2000-01-01T00:00:00+00:00'")
        assert mike.get("/api/expenses").status_code == 401
    finally:
        server.should_exit = True
        thread.join(timeout=5)

    # And even code that skips the API entirely is stopped by the database.
    with closing(connect(db_path)) as conn, pytest.raises(IntegrityError):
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
        {"amount": "0.99", "description": "Below the ₹1 minimum"},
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
