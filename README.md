# Liquidity Agent

A cash-flow agent for small businesses. It watches the books, spots a cash crunch coming, and
proposes a fix that a person approves before anything happens.

**[Live demo](https://liquidity-agent.onrender.com)** · [Two-minute video](docs/demo/demo.mp4) · [Results](docs/RESULTS.md) ·
[Design](docs/DESIGN.md)

![The agent spots a shortfall, proposes a fix, and replans when a supplier refuses](docs/demo/demo.gif)

The live demo is on free hosting, so the first visit can take a minute to wake it up.

## What it does

- Forecasts 14 days of cash and ranks what is causing a shortfall.
- Offers up to three plans. Rent and salaries are never delayed.
- Does nothing until the owner approves, and checks that approval again before every step.
- Plans again when a supplier refuses or a customer pays late, then hands over after three tries.
- Keeps double-entry books in which a retried payment cannot move money twice.

## Results

**29 of 30 seeded scenarios pass (96.7%)**, both with the rule-based policy and with Google Gemini
(`gemini-3.5-flash-lite`) choosing the plans. A separate program that shares no
code with the agent worked out the right answers before the first run. The scenarios are synthetic, so
this is not real-world accuracy.

Picking plans at random passes 28.2 on average, because the engine only offers plans that work. So the
score shows that the whole system is safe and correct, not that Gemini chooses better than a rule. The
Claude policy is built but has not been scored. Details: [docs/RESULTS.md](docs/RESULTS.md).

## How it works

```mermaid
flowchart LR
    Owner([Owner]) --> UI[Streamlit dashboard]
    Client([API client]) --> API[FastAPI<br/>owner token]
    UI --> Agent
    API --> Agent[Agent<br/>saved state machine]
    Agent --> Policy[Policy<br/>rules, Gemini or Claude]
    Policy -->|reads, picks a plan| Engine[Cash engine<br/>forecast, causes, plans]
    Agent -->|approved plan| Gate{Approval gate}
    Gate --> Sim[[Simulated suppliers<br/>and customers]]
    Engine --> DB[(SQLite<br/>double-entry ledger<br/>and audit log)]
    Agent --> DB
    Gate --> DB
```

Code does all the money maths. A model, when switched on, can only pick one of the plans the engine has
already checked, explain it and draft the messages. All data is synthetic and every supplier, customer
and bank is simulated.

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
have Claude choose, explain and draft the messages; that costs money per run. `AGENT_POLICY=gemini`
uses Google Gemini, which is free within the limits of a key without billing. See
[.env.example](.env.example).

## Check it

```sh
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest -n auto --cov
uv run python -m evals.run   # plays and scores the 30 scenarios, free
uv run python -m evals.baseline   # scores random choices, for comparison
```
