# Liquidity Agent

A cash-flow agent for small businesses. It watches the books, spots a cash crunch coming, and
proposes a fix that a person approves before anything happens.

**Measured:** 29 of 30 seeded scenarios pass (96.7%) with the rule-based policy. The Claude policy has
not been scored yet. All numbers: [docs/RESULTS.md](docs/RESULTS.md).

**Status:** the ledger, cash engine, agent, approval gate and scenario scoring and dashboard
work. Hosting is next; see [docs/DESIGN.md](docs/DESIGN.md) for the design and phases.

All data is synthetic and every external integration is simulated.

## Run it

Needs [uv](https://docs.astral.sh/uv/). The dashboard, with its own copy of the sample shop:

```sh
uv sync
uv run streamlit run app.py
```

The API:

```sh
export OWNER_TOKEN=$(openssl rand -hex 32)
uv run liquidity-import data/lakshmi.json --invoices data/lakshmi_invoices.csv
uv run uvicorn --factory liquidity_agent.api:create_app
```

In another terminal with the same `OWNER_TOKEN`:

```sh
auth="Authorization: Bearer $OWNER_TOKEN"
curl -H "$auth" localhost:8000/forecast            # cash falls to ₹8,000 on 7 November
curl -H "$auth" -X POST localhost:8000/runs        # the agent offers plans; nothing has run yet
curl -H "$auth" -X POST localhost:8000/runs/1/approval \
  -H 'Content-Type: application/json' -d '{"plan_id": "<an id from the offers>"}'
```

<http://127.0.0.1:8000/docs> lists every endpoint. Writes to the ledger also need an
`Idempotency-Key` header: sending the same request again with the same key returns the first response
and moves no money.

By default plans are chosen by rule, which is free. Set `AGENT_POLICY=llm` and `ANTHROPIC_API_KEY` to
have Claude choose, explain and draft the messages; that costs money per run. See
[.env.example](.env.example).

## Check it

```sh
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest -n auto --cov
uv run python -m evals.run   # plays and scores the 30 scenarios, free
```
