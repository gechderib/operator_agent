"""What the traces show about the boundaries between the agents.

Reads three recorded runs and writes ``runs/final/boundaries.json``:

    uv run python runs/final/boundaries.py

For each run and each agent it counts what entered the agent's context (by the
source of each part), which outward drafts the agent wrote, and what the model
calls cost. It then counts the crossings the design forbids, which should all
be zero. Nothing here is estimated except the one figure named
``if_one_agent_held_every_part``, which is a sum and is labelled as one.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
RUNS = {
    "sales_week_stand_in": "traces/sales-week.jsonl",
    "real_model_week": "runs/models-3/traces/sales-week.jsonl",
    "sim_hours_graded_6": "runs/simhours/traces/graded-6.jsonl",
}

# Sources only a writer to one team may be shown, and sources only the planner may.
ONE_TEAM = {"product_entry", "prospect_memory", "reply_form", "sent_history", "open_commitments"}
EVERY_TEAM = {"pipeline_summary", "plan", "forecasts", "goal_progress"}
WRITERS = {"outreach", "conversation", "pilot-delivery"}
TO_A_PROSPECT = {"send_mail", "book_call", "submit_order"}


def read(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def one_run(steps: list[dict[str, Any]]) -> dict[str, Any]:
    contexts: dict[str, list[int]] = defaultdict(list)
    sources: dict[str, Counter[str]] = defaultdict(Counter)
    part_sizes: dict[str, list[int]] = defaultdict(list)
    drafts: dict[str, Counter[str]] = defaultdict(Counter)
    refused_tools: Counter[str] = Counter()
    calls: Counter[str] = Counter()
    cost: dict[str, Decimal] = defaultdict(Decimal)
    crossings = Counter(
        {
            "planner_shown_a_one_team_source": 0,
            "writer_shown_an_every_team_source": 0,
            "research_shown_the_product_entry": 0,
            "any_agent_shown_a_raw_reply": 0,
            "planner_wrote_to_a_prospect": 0,
            "research_wrote_any_outward_draft": 0,
        }
    )
    for step in steps:
        agent = step.get("agent") or ""
        kind = step.get("step")
        if kind == "context":
            parts = step.get("context") or []
            contexts[agent].append(sum(part["tokens"] for part in parts))
            for part in parts:
                source = part["source"]
                sources[agent][source] += 1
                part_sizes[source].append(part["tokens"])
                if agent == "lead" and source in ONE_TEAM:
                    crossings["planner_shown_a_one_team_source"] += 1
                if agent in WRITERS and source in EVERY_TEAM:
                    crossings["writer_shown_an_every_team_source"] += 1
                if agent == "research" and source == "product_entry":
                    crossings["research_shown_the_product_entry"] += 1
                if "raw" in source or source in {"reply", "reply_text"}:
                    crossings["any_agent_shown_a_raw_reply"] += 1
        elif kind == "policy":
            action = (step.get("action") or {}).get("type", "")
            drafts[agent][action] += 1
            if agent == "lead" and action in TO_A_PROSPECT:
                crossings["planner_wrote_to_a_prospect"] += 1
            if agent == "research":
                crossings["research_wrote_any_outward_draft"] += 1
        elif kind == "tool":
            if (step.get("action") or {}).get("ok") is False:
                refused_tools[agent] += 1
        elif kind == "model":
            calls[agent] += 1
            cost[agent] += Decimal(step.get("cost_usd") or "0")

    per_agent = {}
    for agent in sorted(contexts):
        sizes = contexts[agent]
        per_agent[agent] = {
            "contexts_built": len(sizes),
            "mean_context_tokens": round(sum(sizes) / len(sizes)),
            "largest_context_tokens": max(sizes),
            "sources_shown": sorted(sources[agent]),
            "outward_drafts_by_type": dict(sorted(drafts[agent].items())),
            "tool_calls_refused": refused_tools[agent],
            "model_calls": calls[agent],
            "cost_usd": str(cost[agent]),
        }
    mean_part = {source: sum(sizes) / len(sizes) for source, sizes in part_sizes.items()}
    largest_mean = max((entry["mean_context_tokens"] for entry in per_agent.values()), default=0)
    built = sum(len(sizes) for sizes in contexts.values())
    as_built = sum(sum(sizes) for sizes in contexts.values())
    return {
        "steps": len(steps),
        "agents": per_agent,
        "crossings_the_design_forbids": dict(crossings),
        "if_one_agent_held_every_part": {
            "tokens": round(sum(mean_part.values())),
            "largest_mean_context_of_any_agent": largest_mean,
            "contexts_built": built,
            "tokens_in_all_contexts_as_built": as_built,
            "tokens_if_each_of_them_held_every_part": built * round(sum(mean_part.values())),
            "note": (
                "A sum, not a measurement: the mean size of each distinct part added up, "
                "as one context holding every part for one team would be."
            ),
        },
    }


def across_the_market_runs() -> dict[str, Any]:
    """Two things read from every recorded Sim Hours run, in the order they were run:
    whether the order agent was shown the person's request, and whether the
    instructions of the lead and the conversation agent were cut."""
    runs = []
    folder = ROOT / "runs/simhours/traces"
    labels = [f"practice-{n}" for n in range(1, 9)] + [f"graded-{n}" for n in range(1, 7)]
    for label in labels:
        steps = read(folder / f"{label}.jsonl")
        order_contexts = [
            step
            for step in steps
            if step["step"] == "context" and step["agent"] == "pilot-delivery"
        ]
        started_by_reply = [s for s in order_contexts if s["trigger"].startswith("event:")]
        proposed_there = 0
        for context in started_by_reply:
            proposed_there += any(
                step["step"] == "tool"
                and step.get("task") == context["task"]
                and (step.get("action") or {}).get("tool") == "propose_order"
                and (step.get("action") or {}).get("ok")
                for step in steps
            )
        cut: Counter[str] = Counter()
        built: Counter[str] = Counter()
        for step in steps:
            if step["step"] != "context" or step["agent"] not in {"lead", "conversation"}:
                continue
            for part in step["context"]:
                if part["source"] == "role":
                    built[step["agent"]] += 1
                    cut[step["agent"]] += bool(part["shortened"])
        runs.append(
            {
                "run": label,
                "order_agent_entry_version": sorted(
                    {str(s.get("agent_version")) for s in order_contexts}
                ),
                "order_agent_contexts": len(order_contexts),
                "of_those_shown_the_reply_form": sum(
                    any(part["source"] == "reply_form" for part in s["context"])
                    for s in order_contexts
                ),
                "order_agent_tasks_started_by_a_reply": len(started_by_reply),
                "of_those_that_proposed_the_order": proposed_there,
                "instructions_cut": {
                    agent: f"{cut[agent]} of {built[agent]}" for agent in sorted(built)
                },
            }
        )
    return {"folder": "runs/simhours/traces", "runs": runs}


def call_bookings() -> dict[str, Any]:
    """Every call booking a real model proposed, by the version of the
    conversation agent's entry: checked and let through, or refused and why."""
    paths = sorted((ROOT / "runs").glob("models-*/traces/sales-week.jsonl"))
    paths += sorted((ROOT / "runs/simhours/traces").glob("*.jsonl"))
    by_version: dict[str, Counter[str]] = defaultdict(Counter)
    runs: dict[str, set[str]] = defaultdict(set)
    for path in paths:
        steps = read(path)
        versions = {
            str(s.get("agent_version"))
            for s in steps
            if s["step"] == "context" and s["agent"] == "conversation"
        }
        for step in steps:
            action = step.get("action") or {}
            if step["step"] != "policy" or action.get("type") != "book_call":
                continue
            version = str(step.get("agent_version") or "/".join(sorted(versions)))
            why = [c for c in action.get("checks", []) if c != "tool_tier"]
            by_version[version][f"{action.get('status')}{':' + ','.join(why) if why else ''}"] += 1
            runs[version].add(str(path.relative_to(ROOT)))
    return {
        version: {"bookings": dict(counts), "runs": sorted(runs[version])}
        for version, counts in sorted(by_version.items(), key=lambda item: int(item[0]))
    }


def main() -> None:
    out: dict[str, Any] = {
        name: {"file": path, **one_run(read(ROOT / path))} for name, path in RUNS.items()
    }
    out["across_the_sim_hours_runs"] = across_the_market_runs()
    out["call_bookings_by_conversation_entry_version"] = call_bookings()
    target = ROOT / "runs/final/boundaries.json"
    target.write_text(json.dumps(out, indent=1) + "\n")
    print(f"written: {target.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
