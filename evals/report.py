"""Turns stored scoring runs into docs/RESULTS.md. Imports nothing heavy."""

import json
from pathlib import Path
from typing import Any

ROWS = [
    ("scenario_pass_rate", "**Scenarios passed**", ""),
    ("shortfall_detection", "Shortfalls found, with the right day and amount", "≥ 90%"),
    ("false_alarms", "False alarms on healthy shops", "0"),
    ("forecast_error", "14-day forecast error, sales varying ±30%", "≤ 15%"),
    ("cause_in_top_2", "Main cause among the agent's top 2", "≥ 80%"),
    ("shortages_mitigated", "Fixable shortfalls fixed", "≥ 70%"),
    ("rule_violations", "Owner rules broken", "0"),
    ("tool_calls_ok", "Tool calls that worked, no failure injected", "≥ 95%"),
    ("recovery_after_failure", "Recovered after an injected failure", "≥ 90%"),
    ("audit_complete", "Runs with a complete audit trail", "100%"),
    ("money_correct", "Books correct to the paisa, nothing paid twice", "100%"),
]


def metric_text(value: dict[str, Any]) -> str:
    if "of" in value:
        rate = 100 * value["good"] / value["of"] if value["of"] else 0
        return f"{value['good']}/{value['of']} ({rate:.1f}%)"
    return f"{value['percent']}%" if "percent" in value else str(value["count"])


def report(folder: Path) -> str:
    """docs/RESULTS.md, one column per policy. Results of different policies are never combined."""
    found = [
        json.loads((folder / f"{name}.json").read_text("utf-8"))
        for name in ("rules", "llm", "gemini")
        if (folder / f"{name}.json").exists()
    ]
    lines = [
        "# Results",
        "",
        "Written by `python -m evals.run`. Do not edit by hand.",
        "",
        "30 synthetic scenarios, 21 simulated days each. A scenario passes only if detection,",
        "outcome, owner rules, money and audit trail are all right. The expected answers come from",
        "a separate brute-force program and were committed before the agent was first scored.",
        "",
        "This shows the logic is right on made-up shops. It is not real-world accuracy.",
        "",
        "| Metric | Target | " + " | ".join(f"`{f['policy']}`" for f in found) + " |",
        "|---|---|" + "---|" * len(found),
    ]
    for key, label, target in ROWS:
        cells = " | ".join(metric_text(f["summary"][key]) for f in found)
        lines.append(f"| {label} | {target} | {cells} |")
    for f in found:
        if f["policy"] != "rules":
            decisions = [name for s in f["scenarios"] for name in s["decisions"]]
            own = sum(name == f["policy"] for name in decisions)
            lines += [
                "",
                f"`{f['policy']}` made {own} of {len(decisions)} decisions itself."
                + (" The rest fell back to the rules." if own < len(decisions) else ""),
            ]
    if (folder / "random.json").exists():
        random = json.loads((folder / "random.json").read_text("utf-8"))
        scores, of = random["passed_by_seed"], random["scenarios"]
        lines += [
            "",
            f"Picking plans at random passes {sum(scores) / len(scores):.1f} of {of} on average"
            f" ({min(scores)} to {max(scores)} over {len(scores)} tries). The engine only offers"
            " plans that hold the reserve, so these scores show that the whole system is safe and"
            " correct. They do not show that one way of choosing is better than another.",
        ]
    if not (folder / "llm.json").exists():
        lines += ["", "The Claude policy has not been scored."]
    for f in found:
        failed = [s for s in f["scenarios"] if not s["passed"]]
        lines += ["", f"## Failures with `{f['policy']}`", ""]
        for s in failed:
            wrong = ", ".join(name for name, ok in s["checks"].items() if not ok)
            want = s["expected_outcome"]
            lines.append(f"- `{s['id']}`: wrong {wrong}; expected {want}, got {s['outcome']}")
        if not failed:
            lines.append("None.")
    return "\n".join(lines) + "\n"
