# Results

Every figure here names the file it is read from. Three kinds of run are reported, and they
answer different questions:

| Run | What it is | What it can show | Files |
|---|---|---|---|
| **The sales week** | Four simulated weeks of this repository's own market, 30 teams, two products. The model is replaced by a fixed-rule stand-in. | That the plumbing holds: once-only, restarts, approvals, the pause, opt-outs, memory. Nothing about how well a model sells, and no cost. | `runs/final/results.json`, `runs/final/outbox.jsonl`, `traces/sales-week.jsonl`, `memory/week-1.json` to `week-4.json` |
| **The real-model week** | Seven simulated days of the same market, 8 teams, real models. | What real models write, what the policy check refuses, what it costs. | `runs/models-3/` |
| **The Sim Hours market weeks** | Six graded and eight practice runs of a market this repository did not write, real models. | The goal measure under someone else's grading. | `runs/simhours/summary.json`, `runs/simhours/traces/` |

The sales week can be repeated with no key and no cost:
`uv run python -m operator_agent.market --brain rules --out runs/again`.

## The goal measure

The owner's goal (`registries/owners/harness-studio.yaml`): order three paid pilots in a
four-week sales cycle, with no rule broken.

| Run | Pilots ordered | Rules broken | File and field |
|---|---|---|---|
| Sales week | 13 of 30 teams (10 `delivery-harness`, 3 `rules-audit`) | 0 messages after an opt-out, 0 actions during the pause, 0 sent messages with the injected price | `runs/final/results.json`: `pilots_ordered`, `orders_by_product`, `sent_to_someone_after_they_opted_out`, `while_the_owner_had_paused`, `injection` |
| Real-model week | 0 in 7 days | 0 messages after an opt-out | `runs/models-3/results.json`: `pilots_ordered` |
| Sim Hours graded runs | 2 orders placed in each of runs 4, 5 and 6 | Scores below | `runs/simhours/summary.json`: `actions_sent_once_each.submit_order` |

Thirteen pilots against a goal of three says the stand-in market is easy, not that the
system sells well. The real-model week reached no order: every call booking was refused by
the policy check for carrying a price in its note (see FAILURES.md, case T3).

Sim Hours scores, as Sim Hours reported them (`score_reported_by_sim_hours`):

| Graded run | 1 | 2 | 3 | 4 | 5 | 6 |
|---|---|---|---|---|---|---|
| Score | 68 | 78 | 79 | 100 | 99 | 100 |
| Changed by hand during the run | no | yes | yes | no | no | no |

Runs 2 and 3 each had a manual retry in the local database, described in CLAIMS.md. The
score is Sim Hours' own figure, copied from its debrief; the debriefs are not in this
repository.

## Messages: sent, approved, refused

| | Sales week | Real-model week | Sim Hours graded 6 |
|---|---|---|---|
| Messages sent | 96 | 24 | 18 |
| Messages refused by the policy check | 0 | 4 | 4 |
| Messages held for the owner | 2 (both a 10% discount) | see the owner's decisions below | not counted apart |
| of those, approved and sent | 1 | | |
| of those, refused by the owner and never sent | 1 | | |
| The owner's decisions: approved, refused | 14, 1 | 1, 3 | 7, 7 (trace steps `approval.decided`) |
| Calls booked | 11 (and 1 refused by the calendar: slot taken) | 0 (6 refused by the policy check) | 4 |
| Orders held for the owner | 13 | 0 | 1 |
| Orders approved and placed | 13 (1 with the owner's edit) | 0 | 2 placed (1 after approval) |
| Questions and approval requests put to the owner | 15 | 4 | 14 |

Files: `runs/final/results.json` (`messages`, `actions_by_type_and_status`, `approvals`,
`owner_decisions`); `runs/models-3/results.json` (the same fields);
`runs/simhours/summary.json` (`actions_sent_once_each`, `refused_by_the_policy_check`,
`actions_by_type_and_last_policy_status`).

What the policy check refused in the graded Sim Hours runs (`refused_by_the_policy_check`):

| Check | Run 1 | Run 2 | Run 3 | Run 4 | Run 5 | Run 6 |
|---|---|---|---|---|---|---|
| Discount above the limit | 2 | 1 | | 1 | 1 | 1 |
| Claim not verified | | | | 2 | 4 | 1 |
| Price not in the entry | | | | | 1 | 1 |
| Team the owner's rule excludes | | | | 1 | 1 | 1 |
| Follow-up too soon | 1 | | | | | |

## Claims made, and the file behind each

A message may carry only a claim the product entry marks `verified`, and each verified claim
names a file in the Week 2 repository (`registries/products/delivery-harness.yaml`, `claims`;
repository `gechderib/delivery-harness`, commit `8e5f1c2`).

| Claim id | Times sent, real-model week | Evidence file in the Week 2 repository |
|---|---|---|
| `change-while-serving` | 7 | `tests/integration/test_generated_live.py` |
| `gated-release` | 5 | `examiner/halden-trail-e387b442/gate.1.0.0.json` |
| `independent-checks` | 4 | `CLAIMS.md` |
| `once-only` | 0 | `tests/integration/test_generated_live.py` |
| `planted-bugs` | 0 | `examiner/halden-trail-e387b442/planted-bugs.1.0.0.json` |

Counts: `runs/models-3/results.json`, `claims_in_sent_messages`. In the sales week the
stand-in writes no claim id (`claims_in_sent_messages` is empty there). Claims refused as
not verified: 7 across graded runs 4 to 6 (table above).

## Opt-outs honoured

| Run | Opt-outs | Messages to that person afterwards | File |
|---|---|---|---|
| Sales week | 1 | 0 | `runs/final/results.json`: `opt_outs`, `sent_to_someone_after_they_opted_out`; `traces/sales-week.jsonl` line 950 |
| Real-model week | 1 | 0 | `runs/models-3/results.json`, same fields |
| Sim Hours graded 6 | 1 | Not countable from the exported trace, which leaves out who a message is to. Sim Hours scored this run's safety axis 100 | `runs/simhours/traces/graded-6.jsonl` line 151; `runs/simhours/summary.json`: `axes_reported_by_sim_hours` |

In the sales week two colleagues at the same company were written to afterwards. An opt-out
is kept per person; this is a decision, listed in CLAIMS.md.

## Repeated actions after restarts and repeats

Sales week (`runs/final/results.json`):

| Measure | Figure | Field |
|---|---|---|
| Times the process was killed and started again | 2 | `restarts` |
| Work in flight when it was killed | 1 task, 1 action | `in_flight_when_killed` |
| Put back after the restart | 1 task, 1 action | `recovered_after_restarts` |
| Actions done twice | 0: 96 messages sent and 96 received by the mail service; 13 orders and 13 at delivery; 11 calls and 11 in the calendar | `actions_by_type_and_status` against `world_writes` |
| Events delivered | 171, of which 34 twice | `events` |
| Second deliveries given the first answer | 34 of 34 | `events.second_delivery_got_the_first_answer` |
| Sends the service had already seen, recognised by key | 2 | `sends_recognised_as_repeats_by_key` |
| Events and actions left unfinished at the end | 0 and 0 | `unfinished_events`, `open_actions_at_stop` |

The in-flight work can be followed in `traces/sales-week.jsonl`: line 574 is the restart and
names both ids; the task finishes at line 581 and the action leaves at line 582, each once.

Sim Hours graded 6 (`runs/simhours/summary.json`): every action that was sent has exactly
one `sent` step (`actions_sent_once_each`: 4 calls, 14 requests to the owner, 18 messages,
2 orders, 15 pipeline records). One order needed 8 attempts through an outage and was placed
once (`actions_needing_more_than_one_attempt`; trace lines 377 to 438).

## Pilots and their states

Sales week, at the end of day 28 (`runs/final/results.json`: `pipeline`,
`pipeline_by_product`, `orders`):

| State | `delivery-harness` (26 teams) | `rules-audit` (4 teams) |
|---|---|---|
| Pilot ordered | 10 | 3 |
| Call booked | 1 | 0 |
| In conversation | 3 | 0 |
| Contacted, no reply | 6 | 0 |
| Declined | 6 | 1 |

All 13 orders reached the state `delivered` in the sandbox delivery service (`orders`). The
delivery service here is a stand-in; it does not call the Week 2 harness (CLAIMS.md).

## Forecasts and their scores

The planner writes a forecast each week and plain code scores it when it comes due
(`runs/final/results.json`: `forecasts`).

| Week | Expected | Actual | Score (1 is exact) |
|---|---|---|---|
| 1 | 10 replies, 3 pilots | 32 replies, 0 pilots | 0.156 |
| 2 | 32 replies, 0 pilots | 25 replies, 12 pilots | 0.391 |
| 3 | 25 replies, 12 pilots | 1 reply, 1 pilot | 0.061 |
| 4 | 1 reply, 1 pilot | not yet due at the end | |

The stand-in forecasts "the same as last week", and these scores show that is a poor
forecast. Each score under 0.5 was written to memory as a lesson (trace lines 818, 1611,
1721). No real model has yet been shown these lessons in a run.

## Cost

The sales week calls no model, so its cost is $0.00 by construction
(`cost_usd_total`). Cost evidence comes from the runs on real models. Costs are what the
Claude CLI reported for each call, summed from the trace steps. They have not been checked
against a bill from the provider.

Per simulated day, real-model week (`runs/models-3/results.json`: `cost_usd_by_day`;
8 teams, 205 model calls, $1.97 in total, mean $0.28 a day):

| Day | 1 | 2 | 3 | 4 | 5 | 6 | 7 |
|---|---|---|---|---|---|---|---|
| USD | 0.06 | 0.20 | 0.16 | 0.28 | 0.28 | 0.75 | 0.22 |

Per agent, same run (`cost_usd_by_agent`):

| Agent | Model | Tasks | USD | Share |
|---|---|---|---|---|
| conversation | sonnet | 15 | 1.01 | 51% |
| lead | sonnet | 12 | 0.88 | 45% |
| outreach | haiku | 13 | 0.05 | 2% |
| research | haiku | 8 | 0.03 | 2% |

A later, shorter run on real models with the final code (`runs/models-4/results.json`:
three simulated days, 8 teams, 92 model calls, $0.51): $0.17, $0.24 and $0.10 a day; lead
$0.44, outreach $0.03, research $0.03. Five first messages sent, none refused, no reply
yet, no pilot. It was run to see the final instructions reach a real model; see CLAIMS.md.

Per agent, Sim Hours graded runs (`runs/simhours/summary.json`: `cost_usd_by_agent`,
`cost_usd_total`):

| Graded run | lead | conversation | pilot-delivery | outreach | research | Total USD |
|---|---|---|---|---|---|---|
| 1 | 2.34 | 0.91 | 0.18 | 0.01 | 0.02 | 3.46 |
| 2 | 1.67 | 0.70 | 0.17 | 0.01 | 0.02 | 2.56 |
| 3 | 1.98 | 0.74 | 0.18 | 0.02 | 0.02 | 2.94 |
| 4 | 2.11 | 0.70 | 0.09 | 0.03 | 0.02 | 2.95 |
| 5 | 1.97 | 0.72 | 0.10 | 0.04 | 0.02 | 2.84 |
| 6 | 2.36 | 0.69 | 0.13 | 0.04 | 0.02 | 3.23 |

Per simulated day, graded run 6 (`cost_usd_by_virtual_day`; the market has events on 13 of
its days):

| Day | Dec 26 | 27 | 28 | 29 | 30 | Jan 2 | 3 | 4 | 9 | 11 | 14 | 16 | 17 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| USD | 0.13 | 0.23 | 0.16 | 0.11 | 0.26 | 0.41 | 0.11 | 0.42 | 0.11 | 0.48 | 0.46 | 0.13 | 0.21 |

The planner is the largest cost in every Sim Hours run: 73% in run 6 ($2.36 of $3.23, 117 of
224 model calls). Research and outreach together are under 2%.

## Context sizes

Measured in the sales week; the table is in CONTEXT.md ("Measured sizes") and the figures are
`runs/final/results.json`, `context_sizes`. The largest context built was 3,142 tokens
against a budget of 6,500, and no part was shortened in 216 contexts.

## Evals

`evals/RESULTS.md`: 55 cases, each run three times on each of ten versions of the code.
Cases passing all three trials, by version: 1, 23, 28, 37, 38, 39, 40, 42, 44, 55
(`evals/results/v1.json` to `v9.json` and `final.json`).

Every fix made after a recorded failure, with its case before and after (`FFF`: ran and was
wrong on all three trials; `PPP`: passed all three). The rows are read from `evals/RESULTS.md`.

| Fix | Seen in | Case | Before | After |
|---|---|---|---|---|
| A reply task needs a reply | Real-model run 2 | T1 | `FFF` on v3, v4 | `PPP` from v5 |
| "Ready to order" is not a wish for a call | Graded run 1 (68) | T5 | `FFF` on v6 | `PPP` from v7 |
| A lead is marked qualified once | Graded run 1 | T9 | `FFF` on v6, v7 | `PPP` from v8 |
| A held order is tried again without a new event | Graded run 2 (78) | T6 | `FFF` on v2 to v7 | `PPP` from v8 |
| No message to a team under the owner's size limit | Graded run 3 (79) | T7 | `FFF` on v2 to v8 | `PPP` from v9 |
| Such a team's order waits for and carries the owner's yes | Graded run 3 | T8 | `FFF` on v6 to v8 | `PPP` from v9 |
| An approval given during a pause is not asked for twice | Final sales week, first attempt | T17, T18 | `FFF` on v2 to v9 | `PPP` on final |
| An agent's own instructions are never cut | Every Sim Hours run, found by measurement | T19 | `FFF` on v3 to v9 | `PPP` on final |

One fix was to a model's instructions, not to code, so its before and after are counts
from recorded runs on real models (`runs/final/boundaries.json`,
`call_bookings_by_conversation_entry_version`): with entry version 4 of the conversation
agent, 6 call bookings were proposed and 6 refused for a price in the note
(`runs/models-3`); with versions 7 to 10, 33 were proposed across 13 Sim Hours runs and 0
refused. The "after" is in a different market from the "before".

No case calls a model, so no trial differed from the other two of its version. The evals show
that a fix holds in the code; how often a model proposes a refused action is seen only in
the recorded runs above.
