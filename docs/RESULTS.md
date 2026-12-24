# Results

Written by `python -m evals.run`. Do not edit by hand.

30 synthetic scenarios, 21 simulated days each. A scenario passes only if detection,
outcome, owner rules, money and audit trail are all right. The expected answers come from
a separate brute-force program and were committed before the agent was first scored.

This shows the logic is right on made-up shops. It is not real-world accuracy.

| Metric | Target | `rules` | `llm:gemini-3.5-flash-lite` |
|---|---|---|---|
| **Scenarios passed** |  | 29/30 (96.7%) | 29/30 (96.7%) |
| Shortfalls found, with the right day and amount | ≥ 90% | 25/25 (100.0%) | 25/25 (100.0%) |
| False alarms on healthy shops | 0 | 0/5 (0.0%) | 0/5 (0.0%) |
| 14-day forecast error, sales varying ±30% | ≤ 15% | 9.1% | 9.1% |
| Main cause among the agent's top 2 | ≥ 80% | 25/25 (100.0%) | 25/25 (100.0%) |
| Fixable shortfalls fixed | ≥ 70% | 24/25 (96.0%) | 24/25 (96.0%) |
| Owner rules broken | 0 | 0 | 0 |
| Tool calls that worked, no failure injected | ≥ 95% | 603/604 (99.8%) | 601/602 (99.8%) |
| Recovered after an injected failure | ≥ 90% | 6/6 (100.0%) | 6/6 (100.0%) |
| Runs with a complete audit trail | 100% | 30/30 (100.0%) | 30/30 (100.0%) |
| Books correct to the paisa, nothing paid twice | 100% | 30/30 (100.0%) | 30/30 (100.0%) |

`llm:gemini-3.5-flash-lite` made 30 of 30 decisions itself.

Picking plans at random passes 28.2 of 30 on average (27 to 29 over 20 tries). The engine only offers plans that hold the reserve, so these scores show that the whole system is safe and correct. They do not show that one way of choosing is better than another.

The Claude policy has not been scored.

## Failures with `rules`

- `16-chase-needed`: wrong outcome; expected resolved, got escalated

## Failures with `llm:gemini-3.5-flash-lite`

- `16-chase-needed`: wrong outcome; expected resolved, got escalated
