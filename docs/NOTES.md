# CV bullets and measured numbers

## CV bullets

Pick three or four. Every number is in the table below.

**Fintech SDE**
- Built a double-entry ledger in Python and SQLite with idempotent writes; 200 concurrent retries of one
  payment moved the money exactly once.
- Designed an approval gate that re-checks every action against the approved plan and live balances; 24
  simultaneous approvals of one plan executed it once.
- Fixed a startup race that failed 115 of 900 concurrent database opens, bringing it to 0 of 900.

**AI/ML**
- Built a cash-flow agent that passed 29 of 30 synthetic scenarios (96.7%, rule-based policy), graded by
  an independent brute-force oracle fixed before the first run.
- Integrated Claude tool calling with guardrails that reject invented plans and amounts and fall back to
  rules after two failures, tested through the real SDK against a mock server.

**Backend**
- Shipped a FastAPI service with 216 automated tests, 98% coverage and CI that fails if the
  scenario score drops.
- Verified the safety logic by breaking 31 rules one at a time; the tests caught all 31.

Do not write "LLM agent passed 29 of 30" unless the Claude policy has been scored.

## Every number measured

Measured on the development machine unless noted.

| What | Result |
|---|---|
| **Scenarios passed, rule-based policy** | **29 of 30 (96.7%)** |
| Shortfalls found with the right day and amount | 25 of 25 |
| False alarms on healthy shops | 0 of 5 |
| 14-day forecast error, sales varying ±30% | 9.1% |
| Main cause in the agent's top 2 | 25 of 25 |
| Fixable shortfalls fixed | 24 of 25 |
| Owner rules broken | 0 |
| Tool calls that worked, no failure injected | 603 of 604 |
| Recovered after an injected failure | 6 of 6 |
| Complete audit trail | 30 of 30 |
| Books correct, nothing paid twice | 30 of 30 |
| Engine compared with a separate calculation | agreed on 300 of 300 random shops |
| 200 concurrent retries of one payment | paid once |
| 50 different keys on one bill | paid once |
| 24 retries from separate processes | paid once |
| 24 parallel approvals of one plan | acted once |
| Concurrent database opens that failed | 115 of 900 before the fix, 0 of 900 after |
| Safety rules broken on purpose and caught by tests | 31 of 31 (8 ledger, 7 engine, 16 agent) |
| Dashboard load time on the development machine | 1.4 s before the SDK split, 0.6 s after |
| Automated tests | 216 passing |
| Coverage of the core package | 98% |

The one tool call of 604 that did not work was a duplicate approval arriving at the same instant. The
gate refused it, as it should. Between one and two are refused per run, depending on timing.

**Not measured:** the Claude policy's score and cost, and anything on real businesses.
