-- Wrong sign-in attempts, to slow down password guessing: after 5 wrong passwords
-- for one email within 15 minutes, that email is blocked for 15 minutes.
-- Kept per email (lower case) whether or not an account exists, so the answer
-- doesn't reveal which emails have accounts. Old rows are deleted as new ones arrive.

CREATE TABLE IF NOT EXISTS login_failures (
    id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    email      TEXT NOT NULL,
    failed_at  TEXT NOT NULL      -- ISO-8601 UTC, like the other times
);

CREATE INDEX IF NOT EXISTS login_failures_email ON login_failures (email, failed_at);

-- Like the other tables: closed to Supabase's public web API.
ALTER TABLE login_failures ENABLE ROW LEVEL SECURITY;
