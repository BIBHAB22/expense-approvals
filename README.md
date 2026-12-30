# Expense approvals

FastAPI backend on PostgreSQL (a free Supabase project works), a one-file React page, pytest tests.

```
backend/app.py           API, schema, sign-in, rules
backend/db.py            PostgreSQL connection (DATABASE_URL)
backend/manage_users.py  terminal tool: create the first admin, reset passwords, set emails
supabase/migrations/     PostgreSQL tables: one .sql file per change
frontend/index.html   React page (served at /)
tests/                pytest tests (rules, assistant, receipts)
NOTES.md              what the AI wrote, one mistake, how it was found
```

## Run

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

`requirements.txt` pins exact versions, so a new release of a package can't change the app
by itself. To upgrade one, change its version, run the tests, then merge.

Set up the database first (see Database below), then:

Create your admin account (once). It asks for a password at a hidden prompt:

```bash
.venv/bin/python backend/manage_users.py create-admin you@company.com Your Name
```

```bash
.venv/bin/uvicorn --app-dir backend app:app --port 8765
```

Open http://127.0.0.1:8765. The page loads React from unpkg.com, so it needs internet access.

## Database

The data lives in PostgreSQL, for example a free [Supabase](https://supabase.com) project.

1. In Supabase, create a project, click **Connect** and copy the **Session pooler**
   connection string (its host ends in `pooler.supabase.com`). Put your database
   password in place of `[YOUR-PASSWORD]`. Use a password of letters and numbers only:
   `@`, `:` or `/` in it break the string.
2. Make a file named `.env` in the project folder with that string on one line:

   ```
   DATABASE_URL=postgresql://postgres.<project-ref>:<password>@aws-1-<region>.pooler.supabase.com:5432/postgres
   ```

   `.env` is in `.gitignore`: never commit it, it holds the database password. Email
   settings (`SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `MAIL_FROM`) can go
   in it too.
3. Start the server. It reads `.env`, creates or updates the tables (see Migrations)
   and prints `[db] Using PostgreSQL at ...`.

On a host such as Render, set `DATABASE_URL` in the host's environment settings instead
of a `.env` file. Supabase's free plan pauses a project after a week without use;
resume it from the Supabase dashboard (the data is kept). The tables have row level
security on with no policies, so Supabase's public web API can't read them; the app
connects as the database owner and isn't affected.

## Migrations

The PostgreSQL tables are defined by the files in `supabase/migrations/`, one file
per change, named `<YYYYMMDDHHMMSS>_<what_it_does>.sql`. When the server starts it
runs, in name order, each file that hasn't run yet, and records it in
`supabase_migrations.schema_migrations`. Supabase's dashboard (Database → Migrations)
and the Supabase CLI read the same table, so all three agree on what has run.

To change a table, add a new file; never edit one that has already run:

```sql
-- supabase/migrations/20270115093000_add_expense_category.sql
ALTER TABLE expenses ADD COLUMN category TEXT;
```

## Accounts

There is no public sign-up. Everyone signs in with their **email** and password.

1. Sign in as the admin. On the People screen, enter a person's name, email and role
   (staff, manager or admin) and click **Send invite**.
2. They get an email with a link. The link works once, for 3 days. They open it, choose
   their own password and are signed in. The admin never sees their password.
3. The People list shows each person as *Invite sent* until they do this, then *Active*.

Admins only manage accounts; they do not submit or approve expenses.

If anyone forgets a password, the person running the server can set a new one (this also
signs them out everywhere):

```bash
.venv/bin/python backend/manage_users.py reset-password their@email.com
```

Accounts made before emails were added can be given one with
`backend/manage_users.py set-email "Their Name" their@email.com`.

Run these commands from the project folder, the same one you start the server from.

## Sending email

Invites go out through an SMTP mail server, set with environment variables when you
start the app. For example, with a Gmail account (use a Google *app password*, not your
normal password):

```bash
SMTP_HOST=smtp.gmail.com SMTP_PORT=587 SMTP_USER=you@gmail.com SMTP_PASSWORD='your-app-password' MAIL_FROM=you@gmail.com .venv/bin/uvicorn --app-dir backend app:app --port 8765
```

Port 587 uses STARTTLS and port 465 uses SSL. Set `APP_URL` (for example
`https://expenses.yourcompany.com`) if people reach the app at a different address than
the one the admin uses, so the invite links point to the right place.

Without these settings nothing is emailed: the People screen shows the invite link for the
admin to send by hand, and the server window prints it too.

## Voice assistant

Click the 💬 button in the bottom-right corner. It opens by itself on someone's first
sign-in and says hi. Speak (🎤) or type something like "I spent 450 rupees on a taxi to
the airport". The assistant shows the expense with one Submit button and fills in the form
too. It never saves an expense by itself.

It understands digits, number words ("four hundred and fifty"), "₹", "rs", "rupees",
"2.5k" and "1 lakh". If it hears two amounts, or none, it asks you to say it again.
It uses no AI service and needs no key (`backend/assistant.py`).

The microphone works in Chrome, Edge and Safari, on `localhost` or an `https://` address.
Browsers block it on a plain `http://` network address such as `http://10.0.0.5:8765`.
There, type the sentence instead, or share the app through an HTTPS tunnel.

## Receipt scanning

Click **Scan receipt** in the New expense box (or the camera in the assistant chat) and
take a photo or choose a photo or PDF. PDF bills that contain text (most emailed bills) are
read directly with [PDF.js](https://mozilla.github.io/pdf.js/); scanned PDFs and photos are
read with [Tesseract.js](https://tesseract.projectnaptha.com/). Both are free and run in the
browser, so no key is needed and the receipt isn't sent anywhere to be read. The assistant then picks the total ("Grand Total", "Net Amount",
"Total"; not "Sub Total") and the shop name, and fills in the form. Check both, then Submit.

The photo or PDF is attached to the expense: the submitter and managers can open it from the
receipt icon in the list; other staff and the admin cannot. Photos are shrunk to about
1600 px before upload. Receipts must be a PDF, JPEG, PNG or WebP of at most 5 MB, and can't be changed
once the expense is decided. The first scan downloads the reader (about 10 MB), so it
needs internet and takes a little longer. Clear printed receipts work best.

## Test

```bash
.venv/bin/pytest -v
```

The tests need a local PostgreSQL with an empty, throwaway database. Every table in it
is dropped before each test, so they refuse to run against anything but `localhost`
(never your Supabase project). Make it once:

```bash
createdb expenses_test
```

To use a different local database, set `TEST_DATABASE_URL`, for example
`TEST_DATABASE_URL=postgresql://localhost:5433/expenses_test .venv/bin/pytest -v`.

On GitHub the tests run by themselves on every pull request and every push to `main`
(`.github/workflows/tests.yml`), against a fresh PostgreSQL that exists only for that
run. The result shows on the pull request: merge only when it's green.

## API

| Method | Path | Who |
|---|---|---|
| POST | `/api/login` `{"email": "maria@company.com", "password": "..."}` | anyone; sets the session cookie |
| POST | `/api/invites/accept` `{"token": "...", "password": "..."}` | invited person; sets their password and signs them in |
| POST | `/api/logout` | ends the session on the server |
| GET | `/api/me` | the signed-in user |
| GET | `/api/users` | admins: list accounts and whether their invite is pending |
| POST | `/api/users` `{"name": "Priya", "email": "priya@company.com", "role": "staff"}` | admins: add an account and send the invite |
| GET | `/api/expenses` | managers see all, staff see their own |
| POST | `/api/expenses` `{"amount": "42.50", "description": "Taxi"}` | staff and managers |
| POST | `/api/expenses/{id}/approve` or `/reject` | managers, not on their own expense |
| POST | `/api/assistant/receipt` `{"text": "...receipt text..."}` | staff and managers: finds the total and shop name, saves nothing |
| PUT | `/api/expenses/{id}/receipt` (body: the photo) | the submitter, while the expense is pending |
| GET | `/api/expenses/{id}/receipt` | the submitter and managers |
| POST | `/api/assistant/parse` `{"text": "450 rupees for a taxi"}` | staff and managers: returns a draft amount and description, saves nothing |

Errors: 401 not signed in or wrong password, 403 not allowed (wrong role, or own expense), 404 missing, 409 already decided or email taken, 422 bad input, 429 too many wrong passwords (try again later).

## Sign-in

Passwords are stored as salted scrypt hashes. A successful sign-in creates a random
session token; the database keeps only its SHA-256 hash, and the browser gets the token in
an `HttpOnly`, `SameSite=Strict` cookie that lasts 8 hours. Sign-out deletes the session on
the server, so a copied cookie stops working too.

Password guessing is slowed down: after 5 wrong passwords for one email within 15 minutes,
that email can't sign in for 15 minutes (the page says how long). It works the same for
emails with no account, so it doesn't reveal who has one. Resetting the password with
`manage_users.py reset-password` lifts the block at once. The trade-off: someone who knows
an email can lock that person out for 15 minutes at a time.

Before real use:
- Serve over HTTPS and start with `COOKIE_SECURE=1`, so the cookie is never sent unencrypted.
- Ideally use the company's single sign-on instead of passwords kept here.
