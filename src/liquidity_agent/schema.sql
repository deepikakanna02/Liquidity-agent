-- Money is integer paise. Entries are signed: debit positive, credit negative.

CREATE TABLE accounts (
    id           INTEGER PRIMARY KEY,
    code         TEXT NOT NULL UNIQUE,
    name         TEXT NOT NULL,
    type         TEXT NOT NULL CHECK (type IN ('asset', 'liability', 'equity', 'income', 'expense')),
    is_control   INTEGER NOT NULL DEFAULT 0 CHECK (is_control IN (0, 1)),
    no_overdraft INTEGER NOT NULL DEFAULT 0 CHECK (no_overdraft IN (0, 1)),
    CHECK (no_overdraft = 0 OR type = 'asset')
) STRICT;

CREATE TABLE transactions (
    id          INTEGER PRIMARY KEY,
    occurred_on TEXT NOT NULL,
    description TEXT NOT NULL,
    reverses_id INTEGER UNIQUE REFERENCES transactions (id),
    created_at  TEXT NOT NULL,
    sealed      INTEGER NOT NULL DEFAULT 0 CHECK (sealed IN (0, 1))
) STRICT;

CREATE TABLE entries (
    id             INTEGER PRIMARY KEY,
    transaction_id INTEGER NOT NULL REFERENCES transactions (id),
    account_id     INTEGER NOT NULL REFERENCES accounts (id),
    amount_paise   INTEGER NOT NULL CHECK (amount_paise <> 0)
) STRICT;

CREATE INDEX entries_by_account ON entries (account_id);
CREATE INDEX entries_by_transaction ON entries (transaction_id);

CREATE TABLE invoices (
    id                INTEGER PRIMARY KEY,
    kind              TEXT NOT NULL CHECK (kind IN ('payable', 'receivable')),
    counterparty      TEXT NOT NULL,
    reference         TEXT NOT NULL,
    category          TEXT NOT NULL,
    amount_paise      INTEGER NOT NULL CHECK (amount_paise > 0),
    issued_on         TEXT NOT NULL,
    due_on            TEXT NOT NULL,
    accrual_txn_id    INTEGER NOT NULL UNIQUE REFERENCES transactions (id),
    settlement_txn_id INTEGER UNIQUE REFERENCES transactions (id),
    UNIQUE (kind, counterparty, reference)
) STRICT;

CREATE TABLE idempotency_keys (
    key          TEXT PRIMARY KEY,
    operation    TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    response     TEXT NOT NULL,
    created_at   TEXT NOT NULL
) STRICT;

-- A transaction starts sealed = 0 and only counts once it is sealed.
CREATE TRIGGER transactions_start_unsealed BEFORE INSERT ON transactions
WHEN NEW.sealed <> 0
BEGIN
    SELECT RAISE(ABORT, 'transactions must start unsealed');
END;

CREATE TRIGGER transactions_seal BEFORE UPDATE ON transactions
BEGIN
    SELECT RAISE(ABORT, 'sealed transactions are immutable') WHERE OLD.sealed = 1;
    SELECT RAISE(ABORT, 'only the seal may change')
    WHERE NEW.sealed <> 1 OR NEW.id <> OLD.id OR NEW.occurred_on <> OLD.occurred_on
        OR NEW.description <> OLD.description OR NEW.reverses_id IS NOT OLD.reverses_id
        OR NEW.created_at <> OLD.created_at;
    SELECT RAISE(ABORT, 'a transaction needs at least two entries')
    WHERE (SELECT COUNT(*) FROM entries WHERE transaction_id = OLD.id) < 2;
    SELECT RAISE(ABORT, 'entries do not balance')
    WHERE (SELECT SUM(amount_paise) FROM entries WHERE transaction_id = OLD.id) <> 0;
    SELECT RAISE(ABORT, 'insufficient funds')
    WHERE EXISTS (
        SELECT 1
        FROM entries e
        JOIN accounts a ON a.id = e.account_id AND a.no_overdraft = 1
        JOIN transactions t ON t.id = e.transaction_id
        WHERE (t.sealed = 1 OR t.id = OLD.id)
            AND e.account_id IN (SELECT account_id FROM entries WHERE transaction_id = OLD.id)
        GROUP BY e.account_id
        HAVING SUM(e.amount_paise) < 0
    );
END;

CREATE TRIGGER transactions_no_delete BEFORE DELETE ON transactions
BEGIN
    SELECT RAISE(ABORT, 'transactions cannot be deleted');
END;

CREATE TRIGGER entries_only_while_unsealed BEFORE INSERT ON entries
WHEN (SELECT sealed FROM transactions WHERE id = NEW.transaction_id) = 1
BEGIN
    SELECT RAISE(ABORT, 'sealed transactions are immutable');
END;

CREATE TRIGGER entries_no_update BEFORE UPDATE ON entries
BEGIN
    SELECT RAISE(ABORT, 'entries cannot be changed');
END;

CREATE TRIGGER entries_no_delete BEFORE DELETE ON entries
BEGIN
    SELECT RAISE(ABORT, 'entries cannot be deleted');
END;

-- The meaning of an account must not change under entries that already use it.
CREATE TRIGGER accounts_no_update BEFORE UPDATE ON accounts
BEGIN
    SELECT RAISE(ABORT, 'accounts cannot be changed');
END;

CREATE TRIGGER accounts_no_delete BEFORE DELETE ON accounts
BEGIN
    SELECT RAISE(ABORT, 'accounts cannot be deleted');
END;

CREATE TRIGGER invoices_settle_once BEFORE UPDATE OF settlement_txn_id ON invoices
WHEN OLD.settlement_txn_id IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'invoice is already settled');
END;

CREATE TRIGGER invoices_immutable BEFORE UPDATE OF
    id, kind, counterparty, reference, category, amount_paise, issued_on, accrual_txn_id ON invoices
BEGIN
    SELECT RAISE(ABORT, 'invoice terms cannot be changed');
END;

CREATE TRIGGER invoices_no_delete BEFORE DELETE ON invoices
BEGIN
    SELECT RAISE(ABORT, 'invoices cannot be deleted');
END;

CREATE TRIGGER idempotency_keys_no_update BEFORE UPDATE ON idempotency_keys
BEGIN
    SELECT RAISE(ABORT, 'idempotency keys cannot be changed');
END;

CREATE TRIGGER idempotency_keys_no_delete BEFORE DELETE ON idempotency_keys
BEGIN
    SELECT RAISE(ABORT, 'idempotency keys cannot be deleted');
END;

INSERT INTO accounts (code, name, type, is_control, no_overdraft) VALUES
    ('1000', 'Cash and bank', 'asset', 0, 1),
    ('1100', 'Accounts receivable', 'asset', 1, 0),
    ('2000', 'Accounts payable', 'liability', 1, 0),
    ('3000', 'Owner equity', 'equity', 0, 0),
    ('4000', 'Sales', 'income', 0, 0),
    ('5000', 'Stock purchases', 'expense', 0, 0),
    ('5100', 'Rent', 'expense', 0, 0),
    ('5200', 'Salaries', 'expense', 0, 0),
    ('5300', 'Utilities', 'expense', 0, 0),
    ('5900', 'Other expenses', 'expense', 0, 0);
