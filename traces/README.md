# Traces

`sales-week.jsonl`: every step of the submitted four-week sales week (`runs/final/`), one
JSON object per line, in the order the steps happened. 1,807 lines.

| Field | What it holds |
|---|---|
| `at` | Virtual time of the step |
| `step` | `intake` (an event handled), `context` (a context built), `model` (one model call), `tool` (one tool call by an agent), `finish` (a task ended), `policy` (a draft checked), `approval` (the owner's decision applied), `dispatch` (an action sent, retried or failed), `restart` (the process died and started again) |
| `trigger` | What caused the step: the event, the task, or the outbox row's meaning key |
| `agent`, `agent_version` | Which agent, and the version of its registry entry |
| `task` | The task's id |
| `context` | For a `context` step: each part with its source, size in tokens and whether it was shortened. Never the text |
| `model`, `tokens_in`, `tokens_out`, `cost_usd` | The model and what the call cost. This run uses a rule-following stand-in, so the cost is 0; see `runs/models-3/` and `runs/simhours/traces/` for runs on real models |
| `action` | What was done: the tool and its arguments, the verdict, the outcome |
| `reason` | Why, in words |
| `mode` | `sandbox` or `simhours`. There is no live mode |

AUTONOMY.md cites these lines by number.
