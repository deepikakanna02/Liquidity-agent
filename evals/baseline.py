"""What the scenarios score when plans are picked at random.

    uv run python -m evals.baseline

A model's score means little without this. The engine only offers plans that hold the reserve, so
even a careless choice usually works.
"""

import json
import random
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from liquidity_agent.engine import Plan
from liquidity_agent.models import Position
from liquidity_agent.policy import Choice, LogRequest, RulePolicy
from liquidity_agent.tools import Registry

from . import run
from .report import report

SEEDS = 20


class RandomPolicy(RulePolicy):
    def __init__(self, seed: int) -> None:
        self._random = random.Random(seed)  # noqa: S311

    def choose(
        self, position: Position, plans: list[Plan], tools: Registry, log: LogRequest
    ) -> Choice:
        return super().choose(position, [self._random.choice(plans)], tools, log)


def passed(seed: int) -> int:
    policy = RandomPolicy(seed)
    return sum(run.play(scenario, policy)["passed"] for scenario in run.load())


def main(folder: Path = run.HERE / "results", seeds: int = SEEDS) -> None:
    with ProcessPoolExecutor() as pool:
        scores = list(pool.map(passed, range(seeds)))
    body = {"scenarios": len(run.load()), "passed_by_seed": scores}
    (folder / "random.json").write_text(json.dumps(body) + "\n", "utf-8")
    if folder == run.HERE / "results":
        run.REPORT.write_text(report(folder), "utf-8")
    print(scores, file=sys.stderr)


if __name__ == "__main__":
    main()
