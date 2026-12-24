-- Agent runs: what was offered, who approved it, what ran, and a log of every tool call.

CREATE TABLE runs (
    id               INTEGER PRIMARY KEY,
    state            TEXT NOT NULL CHECK (state IN ('verifying', 'planning', 'awaiting_approval',
        'acting', 'awaiting_receipt', 'resolved', 'escalated', 'no_action')),
    round            INTEGER NOT NULL DEFAULT 0,
    replans          INTEGER NOT NULL DEFAULT 0,
    reason           TEXT NOT NULL DEFAULT '',
    expected_version TEXT,
    created_at       TEXT NOT NULL
) STRICT;

CREATE TABLE plans (
    run_id      INTEGER NOT NULL REFERENCES runs (id),
    round       INTEGER NOT NULL,
    rank        INTEGER NOT NULL,
    plan_id     TEXT NOT NULL,
    body        TEXT NOT NULL,
    recommended INTEGER NOT NULL CHECK (recommended IN (0, 1)),
    explanation TEXT NOT NULL,
    messages    TEXT NOT NULL,
    policy      TEXT NOT NULL,
    PRIMARY KEY (run_id, round, plan_id)
) STRICT;

CREATE TABLE approvals (
    run_id     INTEGER NOT NULL,
    round      INTEGER NOT NULL,
    plan_id    TEXT NOT NULL,
    owner      TEXT NOT NULL,
    decided_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY (run_id, round),
    FOREIGN KEY (run_id, round, plan_id) REFERENCES plans (run_id, round, plan_id)
) STRICT;

CREATE TABLE actions (
    run_id INTEGER NOT NULL,
    round  INTEGER NOT NULL,
    seq    INTEGER NOT NULL,
    body   TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'running', 'done', 'rejected', 'failed')),
    reply  TEXT,
    PRIMARY KEY (run_id, round, seq),
    FOREIGN KEY (run_id, round) REFERENCES approvals (run_id, round)
) STRICT;

CREATE TABLE tool_calls (
    id         INTEGER PRIMARY KEY,
    run_id     INTEGER NOT NULL REFERENCES runs (id),
    state      TEXT NOT NULL,
    tool       TEXT NOT NULL,
    arguments  TEXT NOT NULL,
    status     TEXT NOT NULL CHECK (status IN ('ok', 'error', 'denied')),
    result     TEXT NOT NULL,
    policy     TEXT NOT NULL,
    latency_ms INTEGER NOT NULL,
    at         TEXT NOT NULL
) STRICT;

CREATE TABLE llm_requests (
    id            INTEGER PRIMARY KEY,
    run_id        INTEGER NOT NULL REFERENCES runs (id),
    model         TEXT NOT NULL,
    outcome       TEXT NOT NULL,
    input_tokens  INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    latency_ms    INTEGER NOT NULL,
    at            TEXT NOT NULL
) STRICT;

CREATE TABLE events (
    id     INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs (id),
    kind   TEXT NOT NULL,
    detail TEXT NOT NULL,
    at     TEXT NOT NULL
) STRICT;

-- The simulated outside world. Replies are stored by key, so asking twice cannot act twice.
CREATE TABLE sim_script (
    id   INTEGER PRIMARY KEY CHECK (id = 1),
    body TEXT NOT NULL
) STRICT;

CREATE TABLE sim_replies (
    key     TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    target  TEXT NOT NULL,
    reply   TEXT NOT NULL,
    PRIMARY KEY (key, attempt)
) STRICT;

CREATE TRIGGER plans_no_update BEFORE UPDATE ON plans
BEGIN SELECT RAISE(ABORT, 'offered plans cannot be changed'); END;
CREATE TRIGGER plans_no_delete BEFORE DELETE ON plans
BEGIN SELECT RAISE(ABORT, 'offered plans cannot be deleted'); END;
CREATE TRIGGER approvals_no_update BEFORE UPDATE ON approvals
BEGIN SELECT RAISE(ABORT, 'approvals cannot be changed'); END;
CREATE TRIGGER approvals_no_delete BEFORE DELETE ON approvals
BEGIN SELECT RAISE(ABORT, 'approvals cannot be deleted'); END;
CREATE TRIGGER actions_only_progress BEFORE UPDATE ON actions
WHEN OLD.status IN ('done', 'rejected', 'failed') OR NEW.body <> OLD.body
    OR NEW.run_id <> OLD.run_id OR NEW.round <> OLD.round OR NEW.seq <> OLD.seq
BEGIN SELECT RAISE(ABORT, 'a finished action cannot be changed'); END;
CREATE TRIGGER actions_no_delete BEFORE DELETE ON actions
BEGIN SELECT RAISE(ABORT, 'actions cannot be deleted'); END;
CREATE TRIGGER tool_calls_no_update BEFORE UPDATE ON tool_calls
BEGIN SELECT RAISE(ABORT, 'the tool log cannot be changed'); END;
CREATE TRIGGER tool_calls_no_delete BEFORE DELETE ON tool_calls
BEGIN SELECT RAISE(ABORT, 'the tool log cannot be deleted'); END;
CREATE TRIGGER llm_requests_no_update BEFORE UPDATE ON llm_requests
BEGIN SELECT RAISE(ABORT, 'the request log cannot be changed'); END;
CREATE TRIGGER llm_requests_no_delete BEFORE DELETE ON llm_requests
BEGIN SELECT RAISE(ABORT, 'the request log cannot be deleted'); END;
CREATE TRIGGER events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'events cannot be changed'); END;
CREATE TRIGGER events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'events cannot be deleted'); END;
