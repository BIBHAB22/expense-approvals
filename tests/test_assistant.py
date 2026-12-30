"""The voice assistant: it turns a sentence into a draft and never saves anything itself."""

from contextlib import closing
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))
from app import create_app, create_user  # noqa: E402
from db import connect  # noqa: E402
from assistant import parse_expense  # noqa: E402


@pytest.mark.parametrize("said, amount, description", [
    ("I spent 450 rupees on a taxi to the airport", "450", "Taxi to the airport"),
    ("please add an expense of ₹ 799.50 for printer ink", "799.5", "Printer ink"),
    ("four hundred and fifty rupees taxi", "450", "Taxi"),
    ("2.5k for flight tickets", "2500", "Flight tickets"),
    ("I paid 1 lakh rupees for the conference booth", "100000", "Conference booth"),
    ("taxi for 2 people 600 rupees", "600", "Taxi for 2 people"),
    ("₹4 50 for food", "450", "Food"),           # how speech writes "four fifty"
    ("4:50 for food", "450", "Food"),
    ("twelve fifty for dinner", "1250", "Dinner"),
    ("Hi can you add ₹7\u00a083 for taxi", "783", "Taxi"),   # speech can put a no-break space in
    ("783 4 taxi", "783", "Taxi"),                              # and hear "for" as 4
])
def test_understands_spoken_expenses(said, amount, description):
    assert parse_expense(said) == {"amount": amount, "description": description, "message": None}


def test_asks_again_when_unsure():
    assert parse_expense("lunch 200 and taxi 300")["amount"] is None      # two amounts
    assert parse_expense("Food") == {"amount": None, "description": "Food", "message": "How much was it?"}
    assert parse_expense("450") == {"amount": "450", "description": None, "message": "What was it for?"}
    assert parse_expense("500 rupees")["description"] is None             # nothing to describe
    assert parse_expense("spent 0.5 rupees on a stamp")["message"]        # below ₹1, warned


def test_endpoint_only_drafts(db_target):
    db = db_target
    app = create_app(db)
    with closing(connect(db)) as conn:
        create_user(conn, "Alice", "alice@example.com", "staff", "test-password-alice")
        create_user(conn, "Ada", "ada@example.com", "admin", "test-password-ada")
    c = TestClient(app)
    assert c.post("/api/assistant/parse", json={"text": "100 for tea"}).status_code == 401

    c.post("/api/login", json={"email": "alice@example.com", "password": "test-password-alice"})
    r = c.post("/api/assistant/parse", json={"text": "100 rupees for tea"})
    assert r.status_code == 200 and r.json()["amount"] == "100"
    assert c.get("/api/expenses").json() == []                            # nothing was saved

    c.post("/api/login", json={"email": "ada@example.com", "password": "test-password-ada"})
    assert c.post("/api/assistant/parse", json={"text": "100 for tea"}).status_code == 403
