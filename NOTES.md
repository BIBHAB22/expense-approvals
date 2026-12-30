# How this was built

**What the AI wrote.** Claude (an AI coding assistant) wrote all of it: the FastAPI backend
(`backend/app.py`), the database schema, the one-file React page (`frontend/index.html`) and
the five pytest tests (`tests/test_rules.py`). Each rule is enforced in up to three places.
The page hides buttons that would break a rule. The API checks role, amount and
description. The database refuses a non-positive amount or a self-approval even if the
API is skipped. "Approve twice counts once" is one atomic SQL statement:
`UPDATE ... WHERE status = 'pending' AND submitter_id <> me`. Only the first click can
change the row. Every later click, including 20 clicks fired at the same moment in a test,
gets `409 Already approved`.

**One mistake it made.** In the first version, the AI let the browser say who the user
is. The page sent an `X-User-Id` header and the server believed it. The self-approval check ran on the server,
as asked, but it compared two values the caller controls. Maria (a manager) submitted a
900.00 hotel expense. Approving it as herself was refused, as intended. Sending the same
request with `X-User-Id: 4` (Mike's id) went through: the expense then read "approved by
Mike". Rule 2 held against honest users but not against anyone who edits a header.

**How it was found.** The tests could not catch it, because they also picked their user by
header. It came out of reading the code with one question: *who decides who the caller
is?* The answer was the browser. A one-line `curl` with a forged header then proved it.

**The fix.** The header is gone. Users now sign in with a password. The server creates a
session and gives the browser an `HttpOnly` cookie, and works out the user from that
session alone. The same forged request is now refused ("Please sign in"). Test 2 tries the
forged header, a made-up cookie, a wrong password, a signed-out cookie and an expired
session, and all five are refused.

**How we know the tests are real.** All five passed on the first run, which on its own
proves little. Each rule was then broken on purpose (no self-approval check, no "still
pending" guard, no manager check, no amount > 0 check, and after the fix: any password
accepted, sign-out leaving the session alive, expiry ignored). Each time a test failed.
