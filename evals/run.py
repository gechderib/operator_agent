"""Run the eval cases k times against one version of the system.

    uv run python -m evals.run --label final --k 3
    uv run python -m evals.run --label v3-agents --tree /path/to/older/checkout --k 3

Every case in evals/cases.yaml is run k times. A case passes a trial when its
test passes, or when its expression holds over the results of one rules-brain
sales week. pass^k is the share of cases that passed in all k trials.

``--tree`` points at a checkout of another version of the code. The cases and
tests of *this* checkout are run against that code, so an older version is
scored on today's cases. A case that cannot run there (the test needs
something that version does not have) is recorded as ``cannot_run`` with the
first line of the error, and counts as not passed.

No case calls a model.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
_ALLOWED = {"all": all, "any": any, "len": len, "sum": sum, "min": min, "max": max}


def load_cases() -> list[dict[str, Any]]:
    cases = yaml.safe_load((HERE / "cases.yaml").read_text())["cases"]
    ids = [case["id"] for case in cases]
    assert len(ids) == len(set(ids)), "case ids must be unique"
    for case in cases:
        assert case["source"] in ("rule", "trace", "market", "scenario"), case["id"]
        assert ("test" in case) != ("week" in case), f"{case['id']}: one of test or week"
    return cases


def _env(tree: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{tree / 'src'}{os.pathsep}{tree}"
    env["OA_MODELS_ENABLED"] = "false"
    return env


def run_tests(tree: Path, nodes: list[str], work: Path, trial: int) -> dict[str, dict[str, str]]:
    """Every test-backed case, one pytest run per test file, so that a file an
    older version cannot load costs only its own cases. Returns node -> outcome."""
    out: dict[str, dict[str, str]] = {}
    for file in sorted({node.split("::")[0] for node in nodes}):
        mine = [node for node in nodes if node.split("::")[0] == file]
        out.update(_run_file(tree, mine, work / f"junit-{trial}-{Path(file).stem}.xml"))
    return out


def _run_file(tree: Path, nodes: list[str], report: Path) -> dict[str, dict[str, str]]:
    done = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "pytest",
            *nodes,
            "-q",
            "-p",
            "no:cacheprovider",
            # A test file that cannot be loaded on this version must not stop the others.
            "--continue-on-collection-errors",
            f"--junitxml={report}",
            f"--rootdir={tree}",
            "-o",
            "junit_family=xunit1",
        ],
        cwd=tree,
        env=_env(tree),
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )
    seen: dict[str, dict[str, str]] = {}
    if report.exists():
        for case in ET.parse(report).getroot().iter("testcase"):  # noqa: S314
            file = case.get("file") or (case.get("classname", "").replace(".", "/") + ".py")
            node = f"{file}::{case.get('name')}"
            problem = case.find("failure")
            error = case.find("error")
            if problem is not None:
                seen[node] = {"outcome": "failed", "why": _first_line(problem)}
            elif error is not None:
                seen[node] = {"outcome": "cannot_run", "why": _first_line(error)}
            elif case.find("skipped") is not None:
                seen[node] = {"outcome": "cannot_run", "why": "skipped"}
            else:
                seen[node] = {"outcome": "passed", "why": ""}
    tail = (done.stdout or done.stderr or "").strip().splitlines()[-1:] or [""]
    out: dict[str, dict[str, str]] = {}
    for node in nodes:
        found = seen.get(node)
        # A test with several inputs is reported once per input: all must pass.
        many = [v for k, v in seen.items() if k.startswith(f"{node}[")]
        if found is None and many:
            found = next((v for v in many if v["outcome"] != "passed"), many[0])
        if found is None:
            # Not in the report: the file could not even be collected on this version.
            file = node.split("::")[0]
            collect = next(
                (v for k, v in seen.items() if k.startswith(file) and v["outcome"] != "passed"),
                None,
            )
            found = {
                "outcome": "cannot_run",
                "why": (collect or {}).get("why") or f"not collected ({tail[0][:160]})",
            }
        out[node] = found
    return out


_PATH = re.compile(r"/(?:home|tmp|Users|var)/[^\s:'\")]*/")


def _no_paths(text: str) -> str:
    """A reason is published with the results: local folder names stay out of it."""
    return _PATH.sub("", text)


def _first_line(element: ET.Element) -> str:
    text = (element.get("message") or element.text or "").strip().splitlines()
    return (text[0] if text else "")[:200]


def run_week(tree: Path, work: Path, trial: int) -> tuple[dict[str, Any] | None, str]:
    """One sales week on the rules brain. Returns its results, or why there are none."""
    out = work / f"week-{trial}"
    shutil.rmtree(out, ignore_errors=True)
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "operator_agent.market", "--brain", "rules", "--out", str(out)],
        cwd=tree,
        env=_env(tree),
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )
    results = out / "results.json"
    if done.returncode != 0 or not results.exists():
        last = (done.stderr or done.stdout or "").strip().splitlines()[-1:] or ["no output"]
        return None, f"the sales week did not run: {last[0][:200]}"
    return json.loads(results.read_text()), ""


def holds(expression: str, results: dict[str, Any] | None, why_none: str) -> dict[str, str]:
    if results is None:
        return {"outcome": "cannot_run", "why": why_none}
    try:
        value = eval(expression, {"__builtins__": _ALLOWED}, {"r": results})  # noqa: S307
    except (KeyError, TypeError, IndexError, AttributeError) as error:
        return {
            "outcome": "cannot_run",
            "why": f"this version's results do not report {error!r}"[:200],
        }
    return {"outcome": "passed" if value else "failed", "why": "" if value else "not true"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--label", required=True, help="Name of the version being scored.")
    parser.add_argument("--commit", default="", help="The commit the tree is at, for the record.")
    parser.add_argument("--tree", type=Path, default=ROOT, help="Checkout of the code to score.")
    parser.add_argument("--k", type=int, default=3)
    parser.add_argument("--out", type=Path, default=HERE / "results")
    args = parser.parse_args()

    cases = load_cases()
    tree = args.tree.resolve()
    nodes = sorted({case["test"] for case in cases if "test" in case})
    trials: dict[str, list[dict[str, str]]] = {case["id"]: [] for case in cases}
    with tempfile.TemporaryDirectory(prefix="oa-evals-") as tmp:
        work = Path(tmp)
        for trial in range(1, args.k + 1):
            print(f"[{args.label}] trial {trial} of {args.k}: tests", flush=True)
            tested = run_tests(tree, nodes, work, trial)
            print(f"[{args.label}] trial {trial} of {args.k}: sales week", flush=True)
            week, why_none = run_week(tree, work, trial)
            for case in cases:
                if "test" in case:
                    trials[case["id"]].append(tested[case["test"]])
                else:
                    trials[case["id"]].append(holds(case["week"], week, why_none))

    rows = []
    for case in cases:
        outcomes = [trial["outcome"] for trial in trials[case["id"]]]
        rows.append(
            {
                "id": case["id"],
                "source": case["source"],
                "origin": case["origin"],
                "what": case["what"],
                "check": case.get("test") or f"week: {case['week']}",
                "trials": outcomes,
                "passed_all_k": all(outcome == "passed" for outcome in outcomes),
                "why_not": _no_paths(next((t["why"] for t in trials[case["id"]] if t["why"]), "")),
            }
        )
    by_source: dict[str, dict[str, int]] = {}
    for row in rows:
        tally = by_source.setdefault(row["source"], {"cases": 0, "passed_all_k": 0})
        tally["cases"] += 1
        tally["passed_all_k"] += int(row["passed_all_k"])
    passed = sum(row["passed_all_k"] for row in rows)
    summary = {
        "label": args.label,
        "commit": args.commit,
        "run_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "k": args.k,
        "cases": len(rows),
        "passed_all_k": passed,
        "pass_k": round(passed / len(rows), 3),
        "by_source": by_source,
        "rows": rows,
    }
    args.out.mkdir(parents=True, exist_ok=True)
    target = args.out / f"{args.label}.json"
    target.write_text(json.dumps(summary, indent=1) + "\n")
    print(f"[{args.label}] pass^{args.k}: {passed} of {len(rows)} cases -> {target}")


if __name__ == "__main__":
    main()
