# Liquidity Agent

A cash-flow agent for small businesses. It watches the books, spots a cash crunch coming, and
proposes a fix that a person approves before anything happens.

**Status:** the ledger and the cash engine work. The agent, scenarios and dashboard are next; see
[docs/DESIGN.md](docs/DESIGN.md) for the design and phases.

All data is synthetic and every external integration is simulated.

## Run it

Needs [uv](https://docs.astral.sh/uv/).

```sh
uv sync
uv run liquidity-import data/lakshmi.json --invoices data/lakshmi_invoices.csv
uv run uvicorn --factory liquidity_agent.api:create_app
```

Then open <http://127.0.0.1:8000/docs>. `/forecast`, `/causes` and `/plans` show the coming
shortfall, what drives it, and the fixes that respect the owner's rules.

Every write needs an `Idempotency-Key` header. Sending the
same request again with the same key returns the first response and moves no money:

```sh
curl -i localhost:8000/invoices/3/settlement -H 'Idempotency-Key: pay-po-221' \
  -H 'Content-Type: application/json' -d '{"occurred_on": "2026-11-06"}'
```

The API has no login yet. Do not expose it to a network.

## Check it

```sh
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest --cov
```
