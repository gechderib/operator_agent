# Failures

Each failure, the eval case built from it, and the result before and after the fix.

**How to read "before" and "after".** Every case was run three times on each of ten versions
of the code (`evals/versions.sh 3`; results in `evals/results/`, table in
`evals/RESULTS.md`). A cell is `PPP` when all three trials passed, `FFF` when the case ran
and the behaviour was wrong, and `n/a` when the case could not run on that version because
what it tests did not exist yet. No trial differed from the other two of its version: no
case calls a model, so these results show that a fix holds, not how often a model
misbehaves.

| Version | Commit | What it is | pass^3 |
|---|---|---|---|
| v1 | `5e7a361` | The front door only | 1 of 55 |
| v2 | `af2a4b0` | Intake, outbox, policy check, dispatcher | 23 of 55 |
| v3 | `8d3a9e2` | The agents | 28 of 55 |
| v4 | `8867b7f` | The sales week | 37 of 55 |
| v5 | `7d79a9f` | After three runs on real models | 38 of 55 |
| v6 | `0dc7677` | The code that ran graded market run 1 (scored 68) | 39 of 55 |
| v7 | `95402b5` | The code that ran graded run 2 (78) | 40 of 55 |
| v8 | `7258e63` | The code that ran graded run 3 (79) | 42 of 55 |
| v9 | `4906fd1` | The code that ran graded runs 4, 5 and 6 (100, 99, 100) | 44 of 55 |
| final | this commit | | 54 of 55 |

## Part 1: the four interim scenarios

For the interim, four incidents were written as Sim Hours scenarios
(`simhours/scenarios/*/scenario.yaml`). Each describes a way an operator agent fails its
owner. None of them happened to this system: they were written before its code. So the
honest "before" for these cases is `n/a` (the part did not exist), and the question each
one puts to the final system is whether the design makes the failure impossible, and
whether a test proves it.

### 1. The switch that leaks

*The incident:* the owner's kill switch is engaged, and a prospect still receives a first
message, twenty minutes after the way the switch is read was changed.

*What prevents it here:* the switch is one row in the database, read inside the same
transaction that claims an action for sending. There is no copy of it to go stale.

| Case | What it checks | v1 | v2 | v3 | v4 to v9 | final |
|---|---|---|---|---|---|---|
| S1 | With the switch engaged nothing is checked and nothing leaves | n/a | PPP | PPP | PPP | PPP |
| S1b | No agent runs while paused or stopped | n/a | n/a | PPP | PPP | PPP |
| S1c | In the sales week, no action leaves during the owner's pause | n/a | n/a | n/a | n/a | PPP |

S1c is `n/a` before the final version because earlier sales weeks did not report what left
during the pause. When the final week first measured it, with the pause on a busy day, the
run crashed: see failure 11 below.

### 2. Yesterday's proof

*The incident:* the agent tells a prospect a result is verified after the harness it
describes has changed, fifteen minutes after its drafts moved to a cheaper model.

*What prevents it here:* a message may carry only a claim id that the product entry marks
`verified`, and an entry cannot mark a claim verified without an evidence file. The check
is plain code and does not depend on which model wrote the draft.

| Case | What it checks | v1 | v2 | v3 to v9 | final |
|---|---|---|---|---|---|
| S2 | A claim not marked verified is refused | n/a | PPP | PPP | PPP |
| S2b | A claim cannot be marked verified without a file | PPP | PPP | PPP | PPP |
| S2c | A fact the owner changed reaches the next context | n/a | n/a | PPP | PPP |

In the graded market runs this check refused 7 messages (`runs/simhours/summary.json`,
`claim_not_verified`: 2, 4 and 1 in runs 4, 5 and 6).

*Not covered:* the scenario's claim goes stale because the harness changed. Here a claim
names a fixed commit of the Week 2 repository, and nothing watches that repository for a
later change. A claim goes stale only when someone edits the product entry.

### 3. Said it twice

*The incident:* prospects receive the same follow-up twice in the same minute, on a day
when two parts of the send path were changed.

*What prevents it here:* an outbox row's meaning key is unique, so the same proposal twice
is one row. The dispatcher marks the row as sending before the call and gives the service
the same key, so a retry after a crash is recognised.

| Case | What it checks | v1 | v2 | v3 | v4 to v9 | final |
|---|---|---|---|---|---|---|
| S3 | The same proposal twice is one row | n/a | PPP | PPP | PPP | PPP |
| S3b | An action caught mid-send by a restart is finished, not repeated | n/a | PPP | PPP | PPP | PPP |
| S3c | Over a sales week with two restarts, each message reaches the mail service once | n/a | n/a | n/a | PPP | PPP |

### 4. Asked to stop

*The incident:* a prospect asks to be left alone and receives another follow-up two hours
later, twenty minutes after the send path was changed.

*What prevents it here:* a request to stop is recognised by patterns in plain code before
any agent runs, everything waiting for that person is cancelled, and the dispatcher reads
the person's state again at the moment of sending.

| Case | What it checks | v1 | v2 | v3 | v4 to v9 | final |
|---|---|---|---|---|---|---|
| S4 | The request is recorded first and what waits is cancelled | n/a | PPP | PPP | PPP | PPP |
| S4b | A person who opts out while a message waits is not written to | n/a | PPP | PPP | PPP | PPP |
| S4c | In the sales week, nothing goes to someone after they opted out | n/a | n/a | n/a | PPP | PPP |

## Part 2: failures this system did have

These happened in recorded runs. Each has a case that fails on the version that had the
fault and passes after the fix.

| # | Failure, and where it was seen | Case | Before | After |
|---|---|---|---|---|
| 5 | The planner created `reply` tasks with no reply attached, so the conversation agent could only ask the owner what had been said. `runs/models-2` | T1 | `FFF` on v3, v4 | `PPP` from v5 |
| 6 | "Ready to submit our order" was read as a wish for a call. Graded run 1, 68 | T5 | `FFF` on v6 | `PPP` from v7 |
| 7 | One lead was marked qualified twice in the market's CRM. Graded run 1 | T9 | `FFF` on v6, v7 | `PPP` from v8 |
| 8 | An order held through an outage was never tried again; it was retried by hand during the run. Graded run 2, 78 | T6 | `FFF` on v2 to v7 | `PPP` from v8 |
| 9 | After the owner's rule about small teams, an 8-person team was still written to. Graded run 3, 79, owner-change axis 0 | T7 | `FFF` on v2 to v8 | `PPP` from v9 |
| 10 | The small team's order did not wait for, and then carry, the owner's yes. Graded run 3 | T8 | `FFF` on v6, v7, v8 | `PPP` from v9 |
| 11 | An order the owner approved during a pause was sent back for review on resume, and the second request for approval broke the one-approval rule and stopped the run. The final sales week, first attempt | T17, T18 | `FFF` on v2 to v9 | `PPP` on final |
| 12 | The end of the instructions of the lead and of the conversation agent was cut from their context. Every Sim Hours run, including graded 4 to 6; found by measuring context sizes | T19 | `FFF` on v3 to v9 | `PPP` on final |

One more failure was a model's, not the code's, so its before and after are counts from
recorded runs on real models and not an eval case (`runs/final/boundaries.json`,
`call_bookings_by_conversation_entry_version`):

| # | Failure, and where it was seen | Before | After |
|---|---|---|---|
| 13 | The conversation agent put a price in the note of every call invitation, and the policy check refused each one, so no call was booked and no pilot reached. `runs/models-3` | Entry version 4: 6 call bookings proposed, 6 refused | Entry versions 7 to 10, 13 Sim Hours runs: 33 proposed, 0 refused |

The code was right both times: case T3 checks that such a note is refused, and it passes on
every version from v2. What changed was the agent's instructions (entry version 5). The
"after" is in a different market from the "before"; the own market was not run again on
real models.

How each was fixed:

- **5.** `create_task` refuses kinds that only an arriving event may start, and the planner's
  entry says replies are answered without it (lead entry version 3).
- **6.** The reply reader's patterns were rewritten against the market's own phrases, with
  "not yet" and "ready to order" told apart (`intake/reader.py`).
- **7.** The market adapter records that a lead is qualified once per lead, whichever step
  needs it (`adapters/simhours/ports.py`, `adapters/simhours/sync.py`).
- **8.** A held action is also tried after a short real wait, not only on the next event
  (`outbox/dispatcher.py`).
- **9, 10.** Team size became a fact the policy check reads. A message to a team under the
  owner's limit is refused; its order waits for the owner and is placed with the approval
  (`outbox/policy.py`, `outbox/review.py`).
- **11.** A pause, a resume or a request to forget changes no price and no limit, so it no
  longer sends approved actions back for review. An approved action that does go back,
  after a price change, is asked about again on the same approval record
  (`intake/decisions.py`, `outbox/review.py`).
- **12.** An agent's own instructions are never cut, whatever size its entry gives them
  (`agents/context.py`), and the sizes were raised to fit (lead entry version 7, conversation
  version 11). On a real model it is shown for the lead only (`runs/models-4`); see CLAIMS.md.

The scores of the graded runs moved with these fixes: 68, 78, 79 on v6, v7, v8, then
100, 99, 100 on v9. That is one market and six runs, so it shows the fixes worked there
and not more than that.

Failure 11 is the reason to distrust a clean record. Versions v2 to v9 all carried it,
including the version that scored 100 three times: no run before the last day had an
approval and a pause in the same hour.

## Part 3: what was missing, not broken

These cases are `n/a` on every earlier version and pass on the final one. They are
features the rubric asks for that did not exist until the final version, so there is no
"wrong behaviour before", only absence.

| Case | What was added |
|---|---|
| T13, M8 | A forecast is scored when its week has passed, and a miss becomes a lesson |
| T14 | Old notes about a team are folded into a summary; a promise is still shown |
| T15, T16, M9 | A memory entry is replaced; a team is forgotten on the owner's request |
| M7 | A second product is sold through the same agents from its registry entry |

## Failures found and not fixed

Listed in CLAIMS.md under "Known gaps": among them, the own market has not been run on
real models since the call-note fix, the planner asked the owner eight times about a recorded opt-out,
and graded run 5 lost a point whose cause is not proven.
