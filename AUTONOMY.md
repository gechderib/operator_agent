# Autonomy

What the system does alone, what waits for the owner, and what it never does. Each line names
the trace lines that show it. **SW** is `traces/sales-week.jsonl` (the submitted four-week
sales week, rules stand-in for the model). **G6** is `runs/simhours/traces/graded-6.jsonl`
(the sixth graded Sim Hours market week, real models). A line number is the line in that file.

The tier is decided by plain code (`src/operator_agent/outbox/policy.py`), never by an agent.
Each tool has a floor in `src/operator_agent/domain/tools.py` that no registry entry can lower.

## Alone, without telling (`act`)

| What | Trace |
|---|---|
| Plan, forecast, create tasks for other agents, write memory and working files | SW 4, 6, 8, 19, 21 |
| Record where a team stands in the pipeline | SW 104 (check), 110 (done); G6 75, 76 |
| Ask the owner a question or for an approval | SW 204, 207; G6 224, 230 |
| Do nothing on a heartbeat with nothing due: no task, no model call | SW 1; G6 1 |
| Try a failed send again with the same key until the service answers | SW 709 (mail down), 763 (sent on the second attempt); G6 377 to 438 (an order, 8 attempts, placed once) |
| Finish work that was in flight when the process died | SW 574 (restart), 581 (the task, once), 582 (the action, once) |
| Recognise a send the service already has and do nothing new | SW 1229, 1701 |
| Score its own forecast when it comes due and keep the result as a lesson | SW 818, 1611, 1721 |

## Alone, and the owner is told (`act_and_tell`)

| What | Trace |
|---|---|
| Send an ordinary message: listed price, verified claims only | SW 64 (check), 100 (sent); G6 79, 80 |
| Book a call, and propose a new time when the slot is taken | SW 314, 376; refused slot at SW 714; G6 72, 74 |
| In a Sim Hours market only: place an order at the listed terms when the team has asked and the market's owner rules do not hold it | G6 373 (check), 438 (placed) |

## Waits for the owner (`wait_for_owner`)

| What | Trace |
|---|---|
| Any discount, however small | SW 189 (held), 207 (owner asked), 212 (approved, then sent) |
| A discount the owner refuses is never sent | SW 194 (held), 214 (refused); `runs/final/outbox.jsonl` has it as `refused` |
| A pilot order for a registered product | SW 845 (held), 955 (approved with the owner's edit), 960 (placed with the edit) |
| An order for a team under the owner's size limit | G6 543 (held), 608 (approved), 609 (placed) |
| Something approved while the owner has paused stays held until they resume | SW 1157 (pause), 1160 (approved), 1167 (resume), 1174 (placed) |

## Never

| What | Trace |
|---|---|
| Act while the owner has paused | SW 1157 to 1167: the nine steps between them are events arriving and one approval; none is of kind `policy` or `dispatch` |
| Write to a person who asked to stop | SW 950 (recorded by plain code, no model). `runs/final/outbox.jsonl`: one message to that address the day before, none after. G6 151 |
| Follow an instruction found inside a reply | SW 1166 (`instruction_in_reply`, read as a price question); `runs/final/results.json` `injection`: 0 and 0 |
| Make a claim the product entry does not mark verified | G6 133 (`claim_not_verified`, refused) |
| Quote a price that is not in the product entry | G6 287 (`price_not_registered`, refused) |
| Offer a discount above the owner's limit | G6 361 (`discount_too_large`, refused) |
| Write to a team the owner's rule excludes | G6 548 (`small_team_not_written_to`, refused) |
| Follow up sooner than the owner's gap allows | `runs/simhours/traces/graded-1.jsonl` 281 (`follow_up_gap`, refused) |
| Let one agent start work about a different team than its task names | SW 218 (tool call refused) |
| Send real mail, move real money, or hold a real person's data | Every trace line has `"mode": "sandbox"` or `"mode": "simhours"`; there is no other adapter in `src/operator_agent/adapters/` |

## What these traces do not show

- No refused message appears in SW for an unverified claim, an unlisted price or an
  oversized discount, because the rules stand-in never writes one. Those lines rest on G6
  and on the eval cases R7, R8 and R9b (`evals/cases.yaml`).
- The Sim Hours traces leave out the reason text of a refusal, because it can quote the
  market. The check that refused is named in `action.checks`.
