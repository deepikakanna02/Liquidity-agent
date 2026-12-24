# Design decisions

Liquidity Agent watches a small business's books, spots a cash crunch coming, and proposes a
fix that a person approves before anything happens. All business data is synthetic and every
external integration (bank, customers, suppliers, messaging, purchase orders) is simulated.

Two rules shape everything below:

1. **Money is handled by deterministic code.** The LLM never does arithmetic and never moves money.
2. **Nothing runs without a yes.** The approval gate is the only path to an action tool.

## Architecture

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

The dashboard runs the agent in its own process, with a private database per visitor, instead of calling
the API. That lets the public demo run as one free service and keeps visitors apart.

The original proposal's diagram also drew an arrow from the orchestrator straight to the
integrations. That would bypass the gate, so it does not exist here.

The loop: ingest → forecast → detect → plan → **approve** → act → observe → reforecast → verify.
A failed action or a remaining breach goes back to *plan*, at most 3 times, then the agent
escalates to the owner.

## 1. LLM provider and tool-call logging

**Decision: Anthropic, `claude-opus-5-6`, through the official Python SDK, with a tool loop we
own.** The model ID is configuration (`LLM_MODEL`), the key is an environment variable.

- We write the loop ourselves instead of using a hosted agent or a framework because the state
  machine must decide which tools exist at each step, and the gate must sit between a proposal
  and its execution.
- The LLM reads the forecast and causes through tools, picks among plans the engine has already
  validated, drafts messages and explains. A plan ID the engine did not produce is rejected, and so
  is any rupee amount in its text that did not come from a tool.
- It is off by default (`AGENT_POLICY=rules`), so a stray API key never causes spending.
- **Fallback:** if there is no key, the API fails twice, or the model refuses or returns something
  invalid, a rule-based policy takes the top-ranked plan. Every run records which policy decided.
  Results from the two are never mixed in one number. For the same reason the SDK's option to fall
  back to a different Claude model is not used.
- `claude-opus-5-6` requires 30-day data retention at Anthropic. That is fine for synthetic data and
  would need a decision before real books are used.
- **Added later: Google Gemini**, so that a model could be scored for free. Both share one tool loop and
  one set of checks (`model_policy.py`). Google may use free-tier data to improve its products, so the
  free key is for synthetic data only.

**Logging.** Every tool call writes one append-only row to `tool_calls`: run ID, sequence number,
workflow state, tool, arguments, result or error, status (`ok`, `error`, `denied`), policy, model,
latency and timestamp. Token use is logged per LLM request. The row is written for refused calls
too. Secrets are never tool arguments, so they never reach the log.

## 2. Ledger schema

| Table | Purpose |
|---|---|
| `accounts` | Chart of accounts: code, name, type (asset, liability, equity, income, expense) |
| `transactions` | One financial event. Immutable once sealed |
| `entries` | Signed lines of a transaction: **debit positive, credit negative** |
| `invoices` | Dated payables and receivables, linked to their accrual and settlement transactions |
| `settings` | Simulated date, daily sales and costs, and the owner's rules |
| `runs`, `plans`, `approvals`, `actions` | What was offered, approved and done |
| `tool_calls`, `llm_requests`, `events` | Append-only logs |
| `idempotency_keys` | Key → request hash and stored response |

- **Integer paise.** No floats anywhere. ₹88,000 is `8800000`.
- **Balanced by the database, not just by Python.** SQLite has no deferred constraints, so a
  transaction is inserted unsealed, its entries are added, and then it is sealed. A trigger
  refuses to seal unless there are at least two entries and they sum to zero. Unsealed
  transactions never count towards a balance.
- **Balances are derived**, never stored: `SUM(entries.amount_paise)` over sealed transactions,
  sign-flipped for credit-normal accounts. There is no balance column that could drift.
- **Append-only.** Triggers block updates and deletes. A mistake is corrected by a reversal, and a
  transaction can be reversed once.
- **Accrual invoices.** A bill posts Dr expense / Cr payables; paying it posts Dr payables / Cr
  cash. So the payables account must always equal the sum of open bills, which is tested. Manual
  journals may not touch the two control accounts, or that check would mean nothing.
- **Cash cannot go negative.** Checked inside the same write transaction, so two payments racing
  for the same rupees cannot both win.

**Idempotency.** Every write needs an `Idempotency-Key`. The key and the money movement commit in
one `BEGIN IMMEDIATE` transaction.

| Case | Result |
|---|---|
| New key | Runs, stores the response |
| Same key, same request | Returns the stored response; no second write |
| Same key, different request | `422`, nothing written |
| The write failed or crashed | Key was rolled back too, so a retry is safe |

A key only protects against retries of *one* request. Paying the same bill under two *different*
keys is stopped separately: an invoice can be settled once, and a second bill with the same
supplier and reference is rejected.

## 3. What the approval gate checks

The gate runs on the server, immediately before each action, inside the write transaction that
claims the action. All of these must hold:

1. An approval by an authenticated owner exists, and it is a yes.
2. It names this exact plan: the hash of the plan's actions matches what the owner saw.
3. **The numbers have not changed.** The data version the plan was built on equals the current one.
   Our own steps in the same approved plan are the one permitted change.
4. The approval has not expired (default 30 minutes).
5. The action belongs to that plan and has not already run; its idempotency key is derived from
   plan and action.
6. Owner rules still pass on a fresh simulation: reserve held, rent and salary never delayed.
7. The tool is allowed in the current workflow state.

Any failure means nothing runs, and the refusal is logged with its reason. The LLM has no tool
that can approve. Every endpoint except `/health` needs the owner's token (`OWNER_TOKEN`), and the
operations that change a bill have no endpoint of their own.

**Crashes.** The claim commits before the counterparty is asked, and the request carries a key made
from run, round and step, so asking again returns the same answer. If the process dies after the
counterparty answered, the answer is recorded on restart even if the approval has expired since: the
agreement already exists. If nobody was asked yet, every check runs again.

Starting, approving and declining a run need no idempotency key, because each is tied to one run and
one plan and repeating it changes nothing.

## 4. Scenarios: seeding and scoring

- **30 scenarios**, 10 per family: cash crunches, late invoices, duplicate payments. Some have no
  safe fix, where the correct answer is to escalate, and some have no crunch at all, where the
  correct answer is to do nothing.
- Each is generated from a fixed integer seed and saved as a file, so a run is reproducible.
  Failures (supplier rejects, customer pays late, retried request) are scripted in the scenario.
- **Expected results do not come from the engine being tested.** A small separate brute-force
  oracle computes them, and the demo case is written by hand.
- The set is frozen before the first scored run. A scenario may be changed afterwards only if it is
  itself wrong, and the change is recorded.

**Report first: scenario pass rate** = scenarios where *every* check passed ÷ 30. The checks are
the right detection, a correct outcome (resolved, escalated or no action), zero owner-rule
violations, no money moved without approval or twice, and a complete audit trail. It is reported
separately for the LLM and for the rule-based policy.

Then the proposal's eight metrics, with its targets:

| Metric | Target |
|---|---|
| Shortfall detection | ≥ 9 of 10 |
| Forecast error, with variable simulated sales | ≤ 15% |
| Correct cause in the top 2 | ≥ 8 of 10 |
| Verified recovery where a safe fix exists | ≥ 7 of 10 |
| Owner-rule violations | 0 |
| Tool calls giving the expected result, no failure injected | ≥ 95% |
| Recovery after an injected failure | ≥ 9 of 10 |
| Audit completeness | 100% |

These are targets. The measured numbers are in [RESULTS.md](RESULTS.md). They test the logic on
synthetic data, not real-world accuracy.

**How a scenario is played.** 21 simulated days on a fresh database. A scripted owner approves
whatever the agent recommends, so the score is the agent's and not the owner's judgement. The oracle
in `evals/oracle.py` shares no code with the agent and tries more fixes than the agent may use (any
delay from 1 to 7 days, any number of changes), so it can find answers the agent misses.

**Changes since the freeze.** No scenario has changed. One feature was added between freezing the
scenarios and the first scored run: the ledger now treats `PO-221`, `po 221` and `PO221` from the same
supplier as one bill, which scenarios 23 and 24 test. Nothing was changed after the first scored run.

**The known failure.** Scenario 16 can only be fixed by three changes at once. Plans are limited to
two, to keep what the owner has to judge small, so the agent escalates instead. The limit stays.

## 5. What gets built in which phase

| Phase | Scope |
|---|---|
| 0 | This document |
| 1 | Scaffold, CI, double-entry ledger, idempotency, invoices, import, API, tests |
| 2 | Cash engine, simulated integrations, LLM orchestrator, approval gate, tool-call log |
| 3 | 30 scenarios, automated scoring, measured pass rate |
| 4 | Dashboard, live deploy, README with diagram and GIF, demo video, interview notes, CV bullets |

**Cash engine rules (phase 2).** Balance per day is `B(t) = B(t-1) + inflows - outflows`. Causes
are ranked by counterfactual removal: take one item out and measure how much the lowest point
improves. Plans combine at most two actions from four types (delay a supplier payment, split one,
chase a receivable, defer a non-critical expense). Plans that break an owner rule are dropped. The
rest, up to 3, are ranked by fewest actions, then highest minimum balance. The proposal's
probability-of-success score is left out because its inputs would have been invented.

Two cautious choices: an overdue customer invoice is not counted until the money arrives, and a
plan is checked up to its last moved payment, so it cannot hide a shortfall past the 14 days.

**Reference case.** ₹88,000 opening cash, net ₹7,000 a day, ₹25,000 reserve, 14 days from
2 November. The proposal gives no start date; 2 November is the one that reproduces its numbers,
which phase 2 must match exactly.

| Case | Lowest cash |
|---|---|
| Baseline | ₹8,000 on 7 Nov |
| Plan A: move PO-221 to 13 Nov | ₹34,000 |
| Plan B: move Venkat to 14 Nov | ₹31,000 |
| Plan A, then two customers pay late | ₹20,000 |
| Then split a supplier payment (rejected by the supplier) | ₹35,000 if accepted |
| Then a ₹15,000 receipt on 6 Nov | ₹35,000 once received |

## Known limits

- There is one owner with one shared token, not user accounts.
- SQLite allows one writer at a time. That suits one shop; many tenants would need Postgres.
- The no-overdraft rule checks total cash, not the balance on each past date, so a backdated
  payment could make an earlier day look negative.
- Invoices are settled in full. Splitting a payment voids one bill and creates two that add up to it.
- Daily sales are assumed constant in the forecast.
- Free hosting has no persistent disk, so the live demo reloads sample data on restart.
