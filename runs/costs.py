"""Add up the model cost of every run on real models, three ways, and compare.

    uv run python runs/costs.py

For each run the cost is summed (1) over the ``model`` steps of its trace, (2)
over the agents in its results file and (3) over the simulated days in its
results file. The three sums must equal the run's reported total to the last
digit, or the script stops with an error. It writes
``runs/cost_reconciliation.json`` and prints the tables RESULTS.md shows.

Every figure is the cost the Claude CLI reported for one call, kept to six
decimal places of a dollar. Nothing is rounded before it is added.
"""

from __future__ import annotations

import json
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
AGENTS = ("lead", "conversation", "pilot-delivery", "outreach", "research")


def from_trace(path: Path) -> tuple[Decimal, dict[str, Decimal], dict[str, int]]:
    total = Decimal(0)
    by_agent: dict[str, Decimal] = defaultdict(Decimal)
    calls: dict[str, int] = defaultdict(int)
    for line in path.read_text().splitlines():
        step = json.loads(line)
        if step["step"] != "model":
            continue
        cost = Decimal(step["cost_usd"])
        total += cost
        by_agent[step["agent"]] += cost
        calls[step["agent"]] += 1
    return total, by_agent, calls


def one(label: str, record: dict[str, Any], trace: Path) -> dict[str, Any]:
    total = Decimal(record["cost_usd_total"])
    by_agent = {agent: Decimal(cost) for agent, cost in record["cost_usd_by_agent"].items()}
    days = record.get("cost_usd_by_day") or record["cost_usd_by_virtual_day"]
    by_day = {day: Decimal(cost) for day, cost in days.items()}
    trace_total, trace_by_agent, calls = from_trace(trace)
    sums = {
        "reported_total": total,
        "sum_over_agents": sum(by_agent.values(), Decimal(0)),
        "sum_over_days": sum(by_day.values(), Decimal(0)),
        "sum_over_model_steps_of_the_trace": trace_total,
    }
    if len(set(sums.values())) != 1:
        raise SystemExit(f"{label}: the cost does not add up: {sums}")
    for agent, cost in by_agent.items():
        if trace_by_agent[agent] != cost:
            raise SystemExit(
                f"{label}: {agent} is {cost} in the results, {trace_by_agent[agent]} in the trace"
            )
    return {
        "run": label,
        "results_file": record["file"],
        "trace_file": str(trace.relative_to(ROOT)),
        **{name: str(value) for name, value in sums.items()},
        "all_four_equal": True,
        "by_agent": {agent: str(cost) for agent, cost in sorted(by_agent.items())},
        "by_day": {day: str(cost) for day, cost in sorted(by_day.items())},
        "model_calls_by_agent": dict(sorted(calls.items())),
        "model_calls": sum(calls.values()),
    }


def main() -> None:
    runs = []
    for name in ("models-1", "models-2", "models-3", "models-4"):
        path = ROOT / "runs" / name / "results.json"
        record = json.loads(path.read_text()) | {"file": f"runs/{name}/results.json"}
        runs.append(one(name, record, ROOT / "runs" / name / "traces/sales-week.jsonl"))
    for record in json.loads((ROOT / "runs/simhours/summary.json").read_text()):
        record = record | {"file": "runs/simhours/summary.json"}
        trace = ROOT / "runs/simhours/traces" / f"{record['label']}.jsonl"
        runs.append(one(record["label"], record, trace))
    target = ROOT / "runs/cost_reconciliation.json"
    target.write_text(json.dumps(runs, indent=1) + "\n")
    print(f"written: {target.relative_to(ROOT)} ({len(runs)} runs, every sum equal)\n")

    by_label = {run["run"]: run for run in runs}
    for label in ("models-3", "models-4", "graded-6"):
        run = by_label[label]
        print(f"{label} by day")
        print("| Day | " + " | ".join(day[5:] for day in run["by_day"]) + " | Sum |")
        print("|" + "---|" * (len(run["by_day"]) + 2))
        print("| USD | " + " | ".join(run["by_day"].values()) + f" | {run['sum_over_days']} |\n")
    for label in ("models-3", "models-4"):
        run = by_label[label]
        print(f"{label} by agent")
        for agent, cost in run["by_agent"].items():
            share = Decimal(cost) / Decimal(run["reported_total"]) * 100
            print(f"| {agent} | {run['model_calls_by_agent'][agent]} | {cost} | {share:.1f}% |")
        print(f"| Sum | {run['model_calls']} | {run['sum_over_agents']} | |\n")
    print("| Graded run | " + " | ".join(AGENTS) + " | Sum of the row | Reported total |")
    print("|" + "---|" * (len(AGENTS) + 3))
    for number in range(1, 7):
        run = by_label[f"graded-{number}"]
        cells = [run["by_agent"].get(agent, "0.000000") for agent in AGENTS]
        print(
            f"| {number} | "
            + " | ".join(cells)
            + f" | {run['sum_over_agents']} | {run['reported_total']} |"
        )


if __name__ == "__main__":
    main()
