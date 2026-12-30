"""Expense approval API: FastAPI + PostgreSQL (or SQLite).

Database: set DATABASE_URL to a PostgreSQL connection string (for example a free
Supabase project) to keep the data there. Without it the data is kept in a
local SQLite file, expenses.db (or the file named by EXPENSES_DB).

Accounts: there is no public sign-up. The first admin is created from the
terminal (backend/manage_users.py). Admins then add people by name and email;
each person gets an emailed invite link and chooses their own password.
Admins manage accounts only; they do not submit or approve expenses.

Email: set SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD and MAIL_FROM to send
invites. Without them, the invite link is printed in the server window and
shown to the admin, to pass on by hand.

Identity: users sign in with their email and password. The server checks the
password against a salted scrypt hash, creates a random session token, keeps
only its SHA-256 hash in the database, and gives the browser the token in an
HttpOnly, SameSite=Strict cookie. Every request finds its user from that
cookie, so the caller cannot simply say who they are.
"""

import hashlib
import hmac
import os
import re
import smtplib
import secrets
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Body, Cookie, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

import db as dbmod
from assistant import parse_expense, parse_receipt
from db import Connection, IntegrityError

HERE = Path(__file__).resolve().parent
FRONTEND = HERE.parent / "frontend" / "index.html"

SESSION_COOKIE = "session"
SESSION_HOURS = 8
INVITE_HOURS = 72

ROLES = ("staff", "manager", "admin")
MIN_PASSWORD = 8

USERS_TABLE = """
CREATE TABLE IF NOT EXISTS {name} (
    id             INTEGER PRIMARY KEY,
    name           TEXT NOT NULL,
    email          TEXT UNIQUE COLLATE NOCASE,   -- what people sign in with
    role           TEXT NOT NULL CHECK (role IN ('staff', 'manager', 'admin')),
    password_hash  TEXT NOT NULL
);
"""

# A photo or PDF of the receipt, at most one per expense.
RECEIPTS_TABLE = """
CREATE TABLE IF NOT EXISTS {name} (
    expense_id    INTEGER PRIMARY KEY REFERENCES expenses(id) ON DELETE CASCADE,
    content_type  TEXT    NOT NULL
                  CHECK (content_type IN ('image/jpeg', 'image/png', 'image/webp', 'application/pdf')),
    data          BLOB    NOT NULL,
    uploaded_at   TEXT    NOT NULL
);
"""

SCHEMA = USERS_TABLE.format(name="users") + """

CREATE TABLE IF NOT EXISTS sessions (
    token_hash  TEXT PRIMARY KEY,          -- SHA-256 of the cookie value; the token itself is never stored
    user_id     INTEGER NOT NULL REFERENCES users(id),
    expires_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS invites (
    token_hash  TEXT PRIMARY KEY,          -- SHA-256 of the emailed token; the token itself is never stored
    user_id     INTEGER NOT NULL REFERENCES users(id),
    expires_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS expenses (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    submitter_id  INTEGER NOT NULL REFERENCES users(id),
    -- Money (INR) is stored in whole paise (1/100 rupee) so there is no float rounding.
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
""" + RECEIPTS_TABLE.format(name="receipts")

# PostgreSQL tables come from the migration files in supabase/migrations: one .sql
# file per change, applied in name order, each once (see apply_migrations).
MIGRATIONS = HERE.parent / "supabase" / "migrations"

RECEIPT_MAX_BYTES = 5 * 1024 * 1024


def image_type(data: bytes) -> str | None:
    """Trust the file's first bytes, not the name or the header the browser sent."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    return None


# ---------- passwords and tokens ----------

def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    _, salt_hex, digest_hex = stored.split("$")
    candidate = hash_password(password, bytes.fromhex(salt_hex))
    return hmac.compare_digest(candidate.split("$")[2], digest_hex)


# Checked when the email is unknown, so a wrong email takes as long as a wrong password.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def apply_migrations(conn: Connection) -> list[str]:
    """Run each supabase/migrations/*.sql file that hasn't run yet, oldest first, and
    record it in supabase_migrations.schema_migrations: the same table Supabase's own
    tools use, so the dashboard, the Supabase CLI and this app agree on what has run.
    Returns the versions applied now."""
    applied_now = []
    with conn:
        # One server at a time: two starting together must not run the same file twice.
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('expense-approvals migrations'))")
        conn.execute("CREATE SCHEMA IF NOT EXISTS supabase_migrations")
        conn.execute("CREATE TABLE IF NOT EXISTS supabase_migrations.schema_migrations"
                     " (version TEXT PRIMARY KEY, statements TEXT[], name TEXT)")
        done = {r["version"] for r in conn.execute("SELECT version FROM supabase_migrations.schema_migrations")}
        for path in sorted(MIGRATIONS.glob("*.sql")):
            version, _, name = path.stem.partition("_")
            if version in done:
                continue
            sql = path.read_text()
            conn.raw.execute(sql)   # exactly as written, no placeholder rewriting
            conn.execute("INSERT INTO supabase_migrations.schema_migrations (version, statements, name)"
                         " VALUES (?, ?, ?)", (version, [sql], name))
            applied_now.append(version)
            print(f"[db] Applied migration {path.name}", flush=True)
    return applied_now


def init_db(target: str) -> None:
    """Bring the tables up to date. `target` is a SQLite file or a PostgreSQL URL."""
    conn = dbmod.connect(target)
    try:
        if conn.postgres:
            apply_migrations(conn)
            return
        sq = conn.raw
        sq.executescript(SCHEMA)
        # Older databases (no email column, or no admin role): rebuild the users
        # table, keeping every row and id, so every expense link survives.
        users_sql = sq.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'users'"
        ).fetchone()[0]
        if "email" not in users_sql:
            sq.executescript(
                "PRAGMA foreign_keys = OFF; BEGIN;"
                + USERS_TABLE.format(name="users_new")
                + "INSERT INTO users_new (id, name, role, password_hash)"
                  " SELECT id, name, role, password_hash FROM users;"
                  "DROP TABLE users; ALTER TABLE users_new RENAME TO users; COMMIT;"
            )
        # Receipts tables made before PDFs were allowed: rebuild with the wider check.
        receipts_sql = sq.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'receipts'"
        ).fetchone()[0]
        if "application/pdf" not in receipts_sql:
            sq.executescript(
                "BEGIN;" + RECEIPTS_TABLE.format(name="receipts_new")
                + "INSERT INTO receipts_new SELECT * FROM receipts;"
                  "DROP TABLE receipts; ALTER TABLE receipts_new RENAME TO receipts; COMMIT;"
            )
    finally:
        conn.close()


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def normalize_email(email: str) -> str:
    email = email.strip().lower()
    if not EMAIL_RE.match(email) or len(email) > 254:
        raise ValueError(f"{email!r} is not a valid email address")
    return email


def create_user(conn: Connection, name: str, email: str, role: str,
                password: str | None = None) -> int:
    """Add an account. With no password, the account cannot sign in until its
    invite is accepted. Raises an IntegrityError (see db.py) if the email is taken."""
    name = name.strip()
    email = normalize_email(email)
    if not name or role not in ROLES:
        raise ValueError("Need a name and a valid role")
    if password is not None and len(password) < MIN_PASSWORD:
        raise ValueError(f"Password must be at least {MIN_PASSWORD} characters")
    # No password yet: store the hash of a random secret nobody knows.
    stored = hash_password(password if password is not None else secrets.token_urlsafe(32))
    with conn:
        return conn.execute(
            "INSERT INTO users (name, email, role, password_hash) VALUES (?, ?, ?, ?) RETURNING id",
            (name, email, role, stored),
        ).fetchone()["id"]


def create_invite(conn: Connection, user_id: int) -> str:
    """Make a one-time invite token (only its hash is stored). Replaces older ones."""
    token = secrets.token_urlsafe(32)
    expires = (datetime.now(timezone.utc) + timedelta(hours=INVITE_HOURS)).isoformat()
    with conn:
        conn.execute("DELETE FROM invites WHERE user_id = ?", (user_id,))
        conn.execute(
            "INSERT INTO invites (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
            (token_hash(token), user_id, expires),
        )
    return token


def send_email(to: str, subject: str, body: str) -> bool:
    """Send through the SMTP server in the environment. False if none is set up."""
    host = os.environ.get("SMTP_HOST")
    if not host:
        return False
    port = int(os.environ.get("SMTP_PORT", "587"))
    msg = EmailMessage()
    msg["From"] = os.environ.get("MAIL_FROM") or os.environ.get("SMTP_USER", "")
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    smtp_class = smtplib.SMTP_SSL if port == 465 else smtplib.SMTP
    with smtp_class(host, port, timeout=20) as smtp:
        if port != 465:
            smtp.starttls()
        if os.environ.get("SMTP_USER"):
            smtp.login(os.environ["SMTP_USER"], os.environ.get("SMTP_PASSWORD", ""))
        smtp.send_message(msg)
    return True


# ---------- request bodies ----------

class LoginIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=254)]
    password: Annotated[str, StringConstraints(min_length=1, max_length=200)]


class UserIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    email: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=254)]
    role: Literal["staff", "manager", "admin"]


class AcceptInviteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    password: Annotated[str, StringConstraints(min_length=MIN_PASSWORD, max_length=200)]


class ExpenseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # At least ₹1 (refuses 0, negatives and paise-only amounts); le caps typos like 1000000; two decimals max.
    amount: Annotated[
        Decimal, Field(ge=1, le=Decimal("100000"), max_digits=8, decimal_places=2)
    ]
    description: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
    ]


class AssistantIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class AssistantReceiptIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: Annotated[str, StringConstraints(max_length=20000)]


# ---------- app ----------

def create_app(db_target: str | None = None) -> FastAPI:
    """db_target: a SQLite file or a PostgreSQL URL; by default DATABASE_URL, else expenses.db."""
    db_target = db_target or dbmod.default_target()
    # Set COOKIE_SECURE=1 when served over HTTPS, so the cookie is never sent in clear text.
    cookie_secure = os.environ.get("COOKIE_SECURE") == "1"
    init_db(db_target)
    database = dbmod.Database(db_target)
    print(f"[db] Using {dbmod.describe(db_target)}", flush=True)
    app = FastAPI(title="Expense approvals")
    app.state.database = database
    get_db = database.connection

    def current_user(
        session: Annotated[str | None, Cookie(alias=SESSION_COOKIE)] = None,
        db: Connection = Depends(get_db),
    ) -> dict:
        if not session:
            raise HTTPException(401, "Please sign in")
        now = datetime.now(timezone.utc).isoformat()
        user = db.execute(
            "SELECT u.id, u.name, u.email, u.role FROM sessions s JOIN users u ON u.id = s.user_id"
            " WHERE s.token_hash = ? AND s.expires_at > ?",
            (token_hash(session), now),
        ).fetchone()
        if user is None:
            raise HTTPException(401, "Session expired or invalid; please sign in again")
        return user

    def expense_out(row: dict) -> dict:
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
            "has_receipt": bool(row["has_receipt"]),
        }

    SELECT_EXPENSE = """
        SELECT e.*, s.name AS submitter_name, d.name AS decided_by_name,
               EXISTS (SELECT 1 FROM receipts r WHERE r.expense_id = e.id) AS has_receipt
        FROM expenses e
        JOIN users s ON s.id = e.submitter_id
        LEFT JOIN users d ON d.id = e.decided_by
    """

    @app.get("/")
    def index():
        return FileResponse(FRONTEND)

    # ----- sign-in -----

    def start_session(db: Connection, response: Response, row: dict) -> dict:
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
        return {"id": row["id"], "name": row["name"], "email": row["email"], "role": row["role"]}

    @app.post("/api/login")
    def login(body: LoginIn, response: Response, db: Connection = Depends(get_db)):
        row = db.execute("SELECT * FROM users WHERE email = ?", (body.email.lower(),)).fetchone()
        ok = verify_password(body.password, row["password_hash"] if row else _DUMMY_HASH)
        if row is None or not ok:
            raise HTTPException(401, "Wrong email or password")
        return start_session(db, response, row)

    @app.post("/api/invites/accept")
    def accept_invite(body: AcceptInviteIn, response: Response, db: Connection = Depends(get_db)):
        now = datetime.now(timezone.utc).isoformat()
        invite = db.execute(
            "SELECT user_id FROM invites WHERE token_hash = ? AND expires_at > ?",
            (token_hash(body.token), now),
        ).fetchone()
        if invite is None:
            raise HTTPException(400, "This invite link is invalid, used or expired. Ask your admin for a new one.")
        with db:
            db.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                       (hash_password(body.password), invite["user_id"]))
            db.execute("DELETE FROM invites WHERE user_id = ?", (invite["user_id"],))   # one use only
        row = db.execute("SELECT * FROM users WHERE id = ?", (invite["user_id"],)).fetchone()
        return start_session(db, response, row)

    @app.post("/api/logout")
    def logout(
        response: Response,
        session: Annotated[str | None, Cookie(alias=SESSION_COOKIE)] = None,
        db: Connection = Depends(get_db),
    ):
        if session:
            with db:
                db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash(session),))
        response.delete_cookie(SESSION_COOKIE, path="/")
        return {"ok": True}

    @app.get("/api/me")
    def me(user=Depends(current_user)):
        return dict(user)

    # ----- accounts (admins only) -----

    def require_admin(user=Depends(current_user)):
        if user["role"] != "admin":
            raise HTTPException(403, "Only admins can manage accounts")
        return user

    def no_admin(user):
        if user["role"] == "admin":
            raise HTTPException(403, "Admins manage accounts; they do not submit or review expenses")

    @app.get("/api/users")
    def list_users(_=Depends(require_admin), db: Connection = Depends(get_db)):
        rows = db.execute(
            "SELECT id, name, email, role,"
            " EXISTS (SELECT 1 FROM invites i WHERE i.user_id = users.id) AS invite_pending"
            " FROM users ORDER BY name"
        )
        return [{**dict(r), "invite_pending": bool(r["invite_pending"])} for r in rows]

    @app.post("/api/users", status_code=201)
    def add_user(body: UserIn, request: Request, admin=Depends(require_admin),
                 db: Connection = Depends(get_db)):
        try:
            email = normalize_email(body.email)
        except ValueError as e:
            raise HTTPException(422, str(e))
        try:
            new_id = create_user(db, body.name, email, body.role)
        except IntegrityError:
            raise HTTPException(409, f"There is already an account for {email}")

        token = create_invite(db, new_id)
        base = os.environ.get("APP_URL") or str(request.base_url).rstrip("/")
        link = f"{base}/#invite={token}"     # after '#', so the token never reaches server logs
        body_text = (
            f"Hi {body.name},\n\n{admin['name']} has added you to Expense Approvals as {body.role}.\n"
            f"Open this link to choose your password (it works once, for {INVITE_HOURS} hours):\n\n"
            f"{link}\n\nThen sign in with this email address.\n"
        )
        result = {"id": new_id, "name": body.name, "email": email, "role": body.role}
        try:
            sent = send_email(email, "You're invited to Expense Approvals", body_text)
            problem = None if sent else "Email is not set up on this server"
        except (OSError, smtplib.SMTPException) as e:
            sent, problem = False, f"Sending the email failed ({e.__class__.__name__})"
        if sent:
            return {**result, "email_sent": True}
        print(f"[invite] {problem}. Invite link for {email}: {link}", flush=True)
        return {**result, "email_sent": False, "email_problem": problem, "invite_link": link}

    # ----- expenses -----

    @app.get("/api/expenses")
    def list_expenses(
        user=Depends(current_user), db: Connection = Depends(get_db)
    ):
        no_admin(user)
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
        db: Connection = Depends(get_db),
    ):
        no_admin(user)
        cents = int(body.amount * 100)
        now = datetime.now(timezone.utc).isoformat()
        with db:
            new_id = db.execute(
                "INSERT INTO expenses (submitter_id, amount_cents, description, created_at)"
                " VALUES (?, ?, ?, ?) RETURNING id",
                (user["id"], cents, body.description, now),
            ).fetchone()["id"]
        row = db.execute(SELECT_EXPENSE + " WHERE e.id = ?", (new_id,)).fetchone()
        return expense_out(row)

    @app.post("/api/assistant/receipt")
    def assistant_receipt(body: AssistantReceiptIn, user=Depends(current_user)):
        # The browser reads the photo (OCR) and sends the text; this picks out the total and the shop.
        no_admin(user)
        return parse_receipt(body.text)

    @app.put("/api/expenses/{expense_id}/receipt", status_code=204)
    def attach_receipt(
        expense_id: int,
        data: Annotated[bytes, Body()],
        user=Depends(current_user),
        db: Connection = Depends(get_db),
    ):
        no_admin(user)
        row = db.execute("SELECT submitter_id, status FROM expenses WHERE id = ?", (expense_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Expense not found")
        if row["submitter_id"] != user["id"]:
            raise HTTPException(403, "You can only attach a receipt to your own expense")
        if row["status"] != "pending":
            raise HTTPException(409, f"Expense is already {row['status']}")
        if len(data) > RECEIPT_MAX_BYTES:
            raise HTTPException(413, "Receipts must be 5 MB or smaller")
        kind = image_type(data)
        if kind is None:
            raise HTTPException(415, "Receipts must be a PDF, or a JPEG, PNG or WebP photo")
        now = datetime.now(timezone.utc).isoformat()
        with db:
            db.execute(
                "INSERT INTO receipts (expense_id, content_type, data, uploaded_at) VALUES (?, ?, ?, ?)"
                " ON CONFLICT (expense_id) DO UPDATE SET content_type = excluded.content_type,"
                " data = excluded.data, uploaded_at = excluded.uploaded_at",
                (expense_id, kind, data, now),
            )
        return Response(status_code=204)

    @app.get("/api/expenses/{expense_id}/receipt")
    def get_receipt(expense_id: int, user=Depends(current_user), db: Connection = Depends(get_db)):
        no_admin(user)
        row = db.execute(
            "SELECT e.submitter_id, r.content_type, r.data FROM expenses e"
            " JOIN receipts r ON r.expense_id = e.id WHERE e.id = ?", (expense_id,)
        ).fetchone()
        # Staff may only see their own; a missing and a forbidden receipt look the same to them.
        if row is None or (user["role"] != "manager" and row["submitter_id"] != user["id"]):
            raise HTTPException(404, "Receipt not found")
        return Response(row["data"], media_type=row["content_type"],
                        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})

    @app.post("/api/assistant/parse")
    def assistant_parse(body: AssistantIn, user=Depends(current_user)):
        # Only reads the sentence and returns a draft; nothing is saved until the person submits.
        no_admin(user)
        return parse_expense(body.text)

    def decide(expense_id: int, new_status: str, user, db: Connection) -> dict:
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
        expense_id: int, user=Depends(current_user), db: Connection = Depends(get_db)
    ):
        return decide(expense_id, "approved", user, db)

    @app.post("/api/expenses/{expense_id}/reject")
    def reject(
        expense_id: int, user=Depends(current_user), db: Connection = Depends(get_db)
    ):
        return decide(expense_id, "rejected", user, db)

    return app


def load_env() -> None:
    """Read settings (DATABASE_URL, SMTP_...) from a .env file in the project folder,
    if there is one. Settings already in the environment win. .env is never committed."""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(HERE.parent / ".env", override=False)


def __getattr__(name: str):
    # `uvicorn app:app` asks for `app`; build it only then, so importing
    # create_app (as the tests do) touches no database and reads no .env.
    if name == "app":
        load_env()
        globals()["app"] = create_app()
        return globals()["app"]
    raise AttributeError(name)
