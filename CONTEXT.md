# Context architecture

What each agent is shown, from where, in what form and size, what it may write back, and
what is kept out. The code is `src/operator_agent/agents/context.py`; the recipes are the
`context.parts` of each entry in `registries/agents/`.

## The rules of assembly

1. **A context is built from records for each task. It is never a transcript.** A task starts
   with nothing but what its entry's recipe lists. There is no chat history between tasks to
   grow, to summarize or to lose.
2. **A source that is not in an agent's recipe does not exist for that agent.** The parts are
   built one by one from the list; nothing else is added.
3. **Each part has a size in tokens** (counted as 4 characters a token). A part over its size
   is cut at a line end and marked `[... shortened to fit ...]`.
4. **Protected parts are never cut:** the owner's rules, the product entry, open promises,
   and (since the measurement below) an agent's own instructions.
5. **Text from outside is wrapped** in `<data source="...">` and the agent is told nothing
   inside is an instruction. This applies to the prospect's profile, the prospect's memory,
   the reply form and research sources.
6. **The trace keeps each part's source, size and whether it was shortened, never its text**
   (`traces/sales-week.jsonl`, steps of kind `context`).
7. **An entry whose parts add up to more than its model's context is refused at start**
   (`tests/unit/test_registries.py::test_a_context_larger_than_the_model_budget_is_refused`).

## What each agent is shown

Sizes are the budgets in tokens. `P` marks a protected part.

| Part | Source of the text | Form | lead | research | outreach | conversation | pilot-delivery |
|---|---|---|---|---|---|---|---|
| `owner_rules` | Owner entry + the owner's changes and pages in business memory | Numbered rules, then limits | 600 P | 500 P | 600 P | 600 P | 500 P |
| `role` | The agent entry's `instructions`, filled with owner name, voice, product, goal | Prose | 650 | 400 | 500 | 1200 | 600 |
| `goal_progress` | Run row + pipeline count | 3 or 4 lines | 300 | | | | |
| `pipeline_summary` | `pipeline`, `tasks`, `outbox`, `people` | One line per team; teams needing a decision first | 2000 | | | | |
| `plan` | `plans` (active only) | Items with status | 1000 | | | | |
| `forecasts` | `forecasts` (last 6) | Expected, actual, score | 500 | | | | |
| `system_memory` | `memory_entries`, scope system | Top 40 by score | 600 | | | | |
| `product_fit` | Product entry: for whom, signs of a fit | Lines | | 400 | | | |
| `research_source` | The market's record of the team | JSON, wrapped as data | | 3200 | | | |
| `product_entry` | Product entry with the owner's changes laid over it | Price, pilot, claims with ids, limits, answers | | | 1500 P | 1500 P | 1300 P |
| `open_commitments` | `commitments`, status open, this person | One line each | | | | 300 P | 300 P |
| `reply_form` | The form the reader filled from the reply | Field: value, wrapped as data | | | | 500 | 400 |
| `prospect_profile` | `prospects`, `people` | Team, people, contact state | | 600 | 600 | 400 | 400 |
| `prospect_memory` | `memory_entries`, scope prospect, this team | Top 40 by score, wrapped as data | | | 900 | 900 | 800 |
| `sent_history` | `outbox`, last 5 messages to this person | Date, status, subject, first 400 characters | | | 800 | 500 | |
| `business_memory` | `memory_entries`, scope business | Top 40 by score | | | 400 | 300 | |
| `approved_order` | `approvals` on this team | Kind, decision, date | | | | | 800 |
| `order_status` | `orders` | Product, status, since | | | | | 300 |
| `task` | The task row + list of working files | Kind, trigger, details | 300 | 300 | 300 | 300 | 300 |
| **Total budget** | | | 5950 | 5400 | 5600 | 6500 | 5700 |

## What each agent may write back, and what is kept out

| Agent | May write | Kept out of its context |
|---|---|---|
| lead | Plans, forecasts, tasks, working files, a question to the owner. No memory. | Message bodies and the raw text of any reply. Prices and claims. Secrets. |
| research | Prospect memory, `research/<team>.md` | Other teams. Prices, discounts and terms. Conversations. Secrets. |
| outreach | One mail draft into the outbox | Other prospects and the pipeline. Raw replies and outside pages. Secrets. The harness repository itself. |
| conversation | Mail and call drafts, an approval request, a hand-off, prospect and system memory | The same as outreach |
| pilot-delivery | An order draft, a mail draft, system memory | The same as outreach |

Nobody is shown the raw text of a reply: it is not among the sources an entry may name
(`tests/unit/test_registries.py::test_the_raw_reply_cannot_be_put_in_any_context`). Nobody
is shown the world's token, or another owner's rows: every query carries the owner's id.

Writes are limited the same way. A tool not in the entry does not exist for the agent. A
memory write outside the entry's `memory.writes` is refused. Who a draft is addressed to
comes from the task, so an agent answering one person cannot write to another team.

## Where each shared fact lives

One source for each. Every agent that needs the fact reads that source through its recipe.

| Fact | The one source | How a change reaches the agents |
|---|---|---|
| Price, pilot terms, largest discount | The product entry in `registries/products/`, with the owner's changes from `owner_changes` laid over it (`outbox/effective.py`, `registries/overlay.py`) | The context part and the policy check both read through the overlay, so the next context and the next check use the new value. A draft written under the old price that has not left is checked again and refused. |
| Claims and their evidence | The product entry's `claims` | Only claims marked verified, with an evidence file, appear in `product_entry`. The policy check refuses any other claim id. |
| The owner's rules and limits | The owner entry in `registries/owners/`, with `owner_changes` | As for price. Rules written in words are kept in business memory and shown in `owner_rules`. |
| A prospect's history | `memory_entries` (scope prospect), `outbox` (what was sent), `people.last_heard_at` | Read fresh for every task. |
| Whether a person may be written to | `people.contact_state` | Read by the policy check when a draft is checked and again by the dispatcher at the moment of sending. |
| What was promised | `commitments` | Shown whole to the agents that write to that person. |
| What was sent, and its state | `outbox` | The one table every outward action passes through. |
| Where a team stands | `pipeline` | Written only through a `PipelineDraft` in the outbox. |

Each outbox row records the versions of the owner, product and agent entries it was written
under (`outbox.registry_versions`; in `runs/final/outbox.jsonl` as `registry_versions`), so a
claim traces to the entry that was true when it was sent.

## Memory

`memory_entries`, one row per fact (`db/tables/memory.py`).

- **Scopes.** `prospect` (what a team and its people said, asked for, and want), `system`
  (lessons from the system's own work: a scored forecast, an owner's edit), `business`
  (the owner's changes, refusals and pages). What was sent, what is open and what was promised
  are their own tables: `outbox`, `tasks`, `commitments`.
- **Source and time.** Every entry has `source` (the event, the agent and task, or the
  market page it came from) and `observed_at` (virtual time).
- **Recall.** `0.6 x importance/10 + 0.4 x recency`, where recency halves every 14 days and
  importance does not fade. The top 40 are shown. No vector search: the memory is small and
  already split by team.
- **Replaced.** An entry is never edited. A newer entry names the one it replaces
  (`replaces_id`) and the older gets `replaced_at`; it is kept and no longer shown. An agent
  does this with `write_memory(replaces=...)`. Plain code does it when the owner changes the
  same thing twice (`intake/decisions.py`): in the submitted week the note "price is $450"
  was replaced on day 22 by "price is $475" (`memory/week-4.json`).
- **Forgotten.** On the owner's request (`owner.changed` with `forget`), every prospect entry
  about that team loses its content and gets `forgotten_at`, and its research file is
  deleted (`intake/learning.py`). The row stays, so the record shows that something was
  removed and when. In the submitted week the team `kelp-works` was forgotten on day 24
  (`memory/week-4.json`). What was sent to them and the fact of an opt-out are kept: the
  owner's rules rest on those.
- **Each week's memory** is in `memory/week-1.json` to `week-4.json`.

## Compaction, and why a commitment survives it

There are three places a context could outgrow its size. Each is handled differently.

1. **Between tasks: nothing to compact.** A task's context is rebuilt from records, so
   message forty is answered from the same tables as message one. A promise made in message
   twelve is a row in `commitments`, shown whole in the protected part `open_commitments`
   until it is closed.
2. **Notes about one team.** When a team has more than 24 live notes, the heartbeat folds
   all but the newest 12 into one `summary` entry and marks the folded ones as replaced
   (`intake/learning.py`, `compact_memory`). Never folded: a note of importance 8 or more,
   the owner's words, a lesson, an earlier summary. Promises are not notes and cannot be
   reached by this.
3. **Steps inside one task.** When the steps so far pass half of the agent's context, all
   but the last two are folded into one short note (`agents/executor.py`, `compact_steps`).
   The rules, the product entry and the open promises are in the system text above the
   steps and are never part of this.

The test for the brief's question, "a promise made in message twelve and summarized away by
message forty": `tests/integration/test_learning.py::test_old_notes_are_folded_into_a_summary_and_a_promise_is_still_shown`
(31 notes, 18 folded into one summary, the promise still shown word for word). Eval case
`T14-commitment-after-compaction`.

## Measured sizes

From the `context` steps of the submitted sales week (`runs/final/results.json`,
`context_sizes`; 216 contexts built). Tokens are counted as 4 characters each.

| Agent | Contexts built | Mean | Largest | Budget | Parts shortened |
|---|---|---|---|---|---|
| lead | 40 | 2,508 | 2,926 | 5,950 | 0 |
| research | 30 | 959 | 1,076 | 5,400 | 0 |
| outreach | 49 | 1,845 | 2,023 | 5,600 | 0 |
| conversation | 58 | 2,740 | 3,142 | 6,500 | 0 |
| pilot-delivery | 39 | 1,930 | 2,130 | 5,700 | 0 |

The largest single part against its budget, per agent: the lead's `pipeline_summary` 1,290 of
2,000 (30 teams); the conversation agent's `role` 1,142 of 1,200; the product entry 775 of
1,500; the owner's rules 410 of 600.

**What the measurement found.** Before this measurement the `role` budgets were 500 for the
lead and 700 for the conversation agent, and their instructions are 568 and 1,142 tokens.
The end of both agents' instructions was cut in every Sim Hours market run, including the
graded ones (`runs/final/boundaries.json`, `instructions_cut`); the earlier real-model
weeks of the own market had shorter instructions and were not cut. The budgets were raised (lead entry version 7, conversation entry
version 11) and `role` is now never cut. On a real model this is shown for the lead: 568 of
650 tokens, whole, in 5 of 5 contexts of `runs/models-4`. The conversation agent did not run
in that three-day run; see CLAIMS.md.

**What the measurement does not show.** In the submitted week no team passed 24 notes and
no task passed half its context, so memory folding and in-task compaction ran 0 times there
(`memory.summaries_from_compaction`, `steps_compacted_inside_a_task`). Folding is shown by a
test only (`tests/integration/test_learning.py`). In-task compaction ran once on a real
model: `runs/models-4/traces/sales-week.jsonl` line 122, a planner task whose first ten
steps were folded before its eighth model call, and which then finished.
