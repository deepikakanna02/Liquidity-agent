-- Forecast settings, and the ways an open invoice can change: moved, promised, or split.

CREATE TABLE settings (
    id   INTEGER PRIMARY KEY CHECK (id = 1),
    body TEXT NOT NULL
) STRICT;

ALTER TABLE invoices ADD COLUMN original_due_on TEXT;  -- set the first time due_on moves
ALTER TABLE invoices ADD COLUMN promised_on TEXT;      -- a promise is not cash
ALTER TABLE invoices ADD COLUMN void_txn_id INTEGER REFERENCES transactions (id);

CREATE TRIGGER invoices_closed_are_final BEFORE UPDATE ON invoices
WHEN OLD.settlement_txn_id IS NOT NULL OR OLD.void_txn_id IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'invoice is closed');
END;

CREATE TRIGGER invoices_close_one_way BEFORE UPDATE ON invoices
WHEN NEW.settlement_txn_id IS NOT NULL AND NEW.void_txn_id IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'an invoice is either settled or void');
END;

CREATE TRIGGER invoices_keep_original_date BEFORE UPDATE OF original_due_on ON invoices
WHEN OLD.original_due_on IS NOT NULL AND NEW.original_due_on IS NOT OLD.original_due_on
BEGIN
    SELECT RAISE(ABORT, 'the original due date cannot be changed');
END;
