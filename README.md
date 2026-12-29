# Expense approvals

FastAPI + SQLite backend, a one-file React page, five pytest tests.

```
backend/app.py        API, schema, sign-in, rules
backend/seed_users.example.json  demo accounts (copy to seed_users.json and set passwords)
frontend/index.html   React page (served at /)
tests/test_rules.py   five tests
NOTES.md              what the AI wrote, one mistake, how it was found
```

Demo accounts: Alice, Bob (staff); Maria, Mike (managers). Before the first start, set
their passwords:

```bash
cp backend/seed_users.example.json backend/seed_users.json
```

Then edit `backend/seed_users.json` and replace each `change-me`. On first start the
passwords are hashed into the database; the plain file is never committed (it is in
`.gitignore`). To change them later, edit the file and delete `expenses.db`.

## Run

```bash
python3 -m venv .venv && .venv/bin/pip install fastapi uvicorn httpx pytest
```

```bash
.venv/bin/uvicorn --app-dir backend app:app --port 8765
```

Open http://127.0.0.1:8765. The page loads React from unpkg.com, so it needs internet access.

## Test

```bash
.venv/bin/pytest -v
```

## API

| Method | Path | Who |
|---|---|---|
| POST | `/api/login` `{"name": "Maria", "password": "..."}` | anyone; sets the session cookie |
| POST | `/api/logout` | ends the session on the server |
| GET | `/api/me` | the signed-in user |
| GET | `/api/expenses` | managers see all, staff see their own |
| POST | `/api/expenses` `{"amount": "42.50", "description": "Taxi"}` | anyone signed in |
| POST | `/api/expenses/{id}/approve` or `/reject` | managers, not on their own expense |

Errors: 401 not signed in or wrong password, 403 not allowed (staff, or own expense), 404 missing, 409 already decided, 422 bad input.

## Sign-in

Passwords are stored as salted scrypt hashes. A successful sign-in creates a random
session token; the database keeps only its SHA-256 hash, and the browser gets the token in
an `HttpOnly`, `SameSite=Strict` cookie that lasts 8 hours. Sign-out deletes the session on
the server, so a copied cookie stops working too.

Before real use:
- Serve over HTTPS and start with `COOKIE_SECURE=1`, so the cookie is never sent unencrypted.
- Add a limit on failed sign-ins (there is none yet).
- Ideally use the company's single sign-on instead of passwords kept here.
