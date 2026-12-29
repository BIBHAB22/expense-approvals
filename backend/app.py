"""Expense approval API: FastAPI + SQLite.

Identity: users sign in with a name and password. The server checks the
password against a salted scrypt hash, creates a random session token, keeps
only its SHA-256 hash in the database, and gives the browser the token in an
HttpOnly, SameSite=Strict cookie. Every request finds its user from that
cookie, so the caller cannot simply say who they are.
"""

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Annotated

from fastapi import Cookie, Depends, FastAPI, HTTPException, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

HERE = Path(__file__).resolve().parent
FRONTEND = HERE.parent / "frontend" / "index.html"
SEED_FILE = HERE / "seed_users.json"

SESSION_COOKIE = "session"
SESSION_HOURS = 8

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id             INTEGER PRIMARY KEY,
    name           TEXT NOT NULL UNIQUE COLLATE NOCASE,
    role           TEXT NOT NULL CHECK (role IN ('staff', 'manager')),
    password_hash  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash  TEXT PRIMARY KEY,          -- SHA-256 of the cookie value; the token itself is never stored
    user_id     INTEGER NOT NULL REFERENCES users(id),
    expires_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS expenses (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    submitter_id  INTEGER NOT NULL REFERENCES users(id),
    -- Money is stored as whole cents so there is no float rounding.
    amount_cents  INTEGER NOT NULL CHECK (amount_cents > 0 AND amount_cents <= 10000000),
    description   TEXT    NOT NULL CHECK (length(trim(description)) > 0),
    status        TEXT    NOT NULL DEFAULT 'pending'
                  CHECK (status IN ('pending', 'approved', 'rejected')),
    decided_by    INTEGER REFERENCES users(id),
    decided_at    TEXT,
    created_at    TEXT    NOT NULL,
    -- Last line of defence: the database itself refuses a self-approval.
    CHECK (decided_by IS NULL OR decided_by <> submitter_id),
    CHECK ((status = 'pending') = (decided_by IS NULL))
);
"""


# ---------- passwords and tokens ----------

def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    _, salt_hex, digest_hex = stored.split("$")
    candidate = hash_password(password, bytes.fromhex(salt_hex))
    return hmac.compare_digest(candidate.split("$")[2], digest_hex)


# Checked when the name is unknown, so a wrong name takes as long as a wrong password.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def init_db(db_path: str, seed_path: Path) -> None:
    if not seed_path.exists():
        raise SystemExit(
            f"{seed_path} not found. Copy backend/seed_users.example.json to "
            "backend/seed_users.json and set a password for each user."
        )
    seed = json.loads(seed_path.read_text())
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.executescript(SCHEMA)
        for u in seed:
            exists = conn.execute("SELECT 1 FROM users WHERE id = ?", (u["id"],)).fetchone()
            if not exists:
                conn.execute(
                    "INSERT INTO users (id, name, role, password_hash) VALUES (?, ?, ?, ?)",
                    (u["id"], u["name"], u["role"], hash_password(u["password"])),
                )


# ---------- request bodies ----------

class LoginIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    password: Annotated[str, StringConstraints(min_length=1, max_length=200)]


class ExpenseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # gt=0 refuses 0 and negatives; le caps typos like 1000000; two decimals max.
    amount: Annotated[
        Decimal, Field(gt=0, le=Decimal("100000"), max_digits=8, decimal_places=2)
    ]
    description: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
    ]


# ---------- app ----------

def create_app(db_path: str | None = None, seed_path: str | Path | None = None) -> FastAPI:
    db_path = db_path or os.environ.get("EXPENSES_DB", "expenses.db")
    seed_path = Path(seed_path or os.environ.get("EXPENSES_SEED", SEED_FILE))
    # Set COOKIE_SECURE=1 when served over HTTPS, so the cookie is never sent in clear text.
    cookie_secure = os.environ.get("COOKIE_SECURE") == "1"
    init_db(db_path, seed_path)
    app = FastAPI(title="Expense approvals")

    def get_db():
        conn = sqlite3.connect(db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
        finally:
            conn.close()

    def current_user(
        session: Annotated[str | None, Cookie(alias=SESSION_COOKIE)] = None,
        db: sqlite3.Connection = Depends(get_db),
    ) -> sqlite3.Row:
        if not session:
            raise HTTPException(401, "Please sign in")
        now = datetime.now(timezone.utc).isoformat()
        user = db.execute(
            "SELECT u.id, u.name, u.role FROM sessions s JOIN users u ON u.id = s.user_id"
            " WHERE s.token_hash = ? AND s.expires_at > ?",
            (token_hash(session), now),
        ).fetchone()
        if user is None:
            raise HTTPException(401, "Session expired or invalid; please sign in again")
        return user

    def expense_out(row: sqlite3.Row) -> dict:
        return {
            "id": row["id"],
            "submitter_id": row["submitter_id"],
            "submitter_name": row["submitter_name"],
            "amount": f"{Decimal(row['amount_cents']) / 100:.2f}",
            "description": row["description"],
            "status": row["status"],
            "decided_by": row["decided_by"],
            "decided_by_name": row["decided_by_name"],
            "decided_at": row["decided_at"],
            "created_at": row["created_at"],
        }

    SELECT_EXPENSE = """
        SELECT e.*, s.name AS submitter_name, d.name AS decided_by_name
        FROM expenses e
        JOIN users s ON s.id = e.submitter_id
        LEFT JOIN users d ON d.id = e.decided_by
    """

    @app.get("/")
    def index():
        return FileResponse(FRONTEND)

    # ----- sign-in -----

    @app.post("/api/login")
    def login(body: LoginIn, response: Response, db: sqlite3.Connection = Depends(get_db)):
        row = db.execute("SELECT * FROM users WHERE name = ?", (body.name,)).fetchone()
        ok = verify_password(body.password, row["password_hash"] if row else _DUMMY_HASH)
        if row is None or not ok:
            raise HTTPException(401, "Wrong name or password")

        token = secrets.token_urlsafe(32)
        now = datetime.now(timezone.utc)
        with db:
            db.execute("DELETE FROM sessions WHERE expires_at <= ?", (now.isoformat(),))
            db.execute(
                "INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
                (token_hash(token), row["id"], (now + timedelta(hours=SESSION_HOURS)).isoformat()),
            )
        response.set_cookie(
            SESSION_COOKIE, token, max_age=SESSION_HOURS * 3600, path="/",
            httponly=True,        # page scripts cannot read it
            samesite="strict",    # other sites cannot make the browser send it
            secure=cookie_secure,
        )
        return {"id": row["id"], "name": row["name"], "role": row["role"]}

    @app.post("/api/logout")
    def logout(
        response: Response,
        session: Annotated[str | None, Cookie(alias=SESSION_COOKIE)] = None,
        db: sqlite3.Connection = Depends(get_db),
    ):
        if session:
            with db:
                db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash(session),))
        response.delete_cookie(SESSION_COOKIE, path="/")
        return {"ok": True}

    @app.get("/api/me")
    def me(user=Depends(current_user)):
        return dict(user)

    # ----- expenses -----

    @app.get("/api/expenses")
    def list_expenses(
        user=Depends(current_user), db: sqlite3.Connection = Depends(get_db)
    ):
        # Managers see everything; staff see only their own.
        if user["role"] == "manager":
            rows = db.execute(SELECT_EXPENSE + " ORDER BY e.id DESC")
        else:
            rows = db.execute(
                SELECT_EXPENSE + " WHERE e.submitter_id = ? ORDER BY e.id DESC",
                (user["id"],),
            )
        return [expense_out(r) for r in rows]

    @app.post("/api/expenses", status_code=201)
    def create_expense(
        body: ExpenseIn,
        user=Depends(current_user),
        db: sqlite3.Connection = Depends(get_db),
    ):
        cents = int(body.amount * 100)
        now = datetime.now(timezone.utc).isoformat()
        with db:
            cur = db.execute(
                "INSERT INTO expenses (submitter_id, amount_cents, description, created_at)"
                " VALUES (?, ?, ?, ?)",
                (user["id"], cents, body.description, now),
            )
        row = db.execute(SELECT_EXPENSE + " WHERE e.id = ?", (cur.lastrowid,)).fetchone()
        return expense_out(row)

    def decide(expense_id: int, new_status: str, user, db: sqlite3.Connection) -> dict:
        if user["role"] != "manager":
            raise HTTPException(403, "Only managers can approve or reject expenses")

        now = datetime.now(timezone.utc).isoformat()
        with db:
            # One atomic statement: it only changes a row that is still pending
            # and was not submitted by this manager. A second click, or two
            # managers clicking at once, finds no pending row and changes nothing.
            cur = db.execute(
                "UPDATE expenses SET status = ?, decided_by = ?, decided_at = ?"
                " WHERE id = ? AND status = 'pending' AND submitter_id <> ?",
                (new_status, user["id"], now, expense_id, user["id"]),
            )
        if cur.rowcount == 1:
            row = db.execute(SELECT_EXPENSE + " WHERE e.id = ?", (expense_id,)).fetchone()
            return expense_out(row)

        # Nothing changed: work out why, for a clear error.
        row = db.execute("SELECT * FROM expenses WHERE id = ?", (expense_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Expense not found")
        if row["submitter_id"] == user["id"]:
            raise HTTPException(403, "You cannot approve or reject your own expense")
        raise HTTPException(409, f"Expense is already {row['status']}")

    @app.post("/api/expenses/{expense_id}/approve")
    def approve(
        expense_id: int, user=Depends(current_user), db: sqlite3.Connection = Depends(get_db)
    ):
        return decide(expense_id, "approved", user, db)

    @app.post("/api/expenses/{expense_id}/reject")
    def reject(
        expense_id: int, user=Depends(current_user), db: sqlite3.Connection = Depends(get_db)
    ):
        return decide(expense_id, "rejected", user, db)

    return app


def __getattr__(name: str):
    # `uvicorn app:app` asks for `app`; build it only then, so importing
    # create_app (as the tests do) touches no database or seed file.
    if name == "app":
        globals()["app"] = create_app()
        return globals()["app"]
    raise AttributeError(name)
