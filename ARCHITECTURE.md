# Architecture

**The one idea: agents think, plain code acts.** An agent can only write a draft into the
outbox table. Plain code checks the draft against the owner's rules and decides whether it
leaves. A model can be talked into things; the code that reads the text of a message cannot.
The same code runs on local stand-ins (`OA_MODE=sandbox`) or a Sim Hours market (`simhours`).

## How work moves

```
event (reply, owner's decision, owner's change, order update, tick)
  -> front door     saves the event, answers "accepted", never thinks     door/
  -> intake         turns the event into records and tasks, exactly once  intake/
  -> task queue     one task for one agent, with a dedupe key             agents/runner.py
  -> executor       assemble context -> think -> act -> ... -> finish     agents/executor.py
  -> outbox         the agent's tool writes a draft row                    outbox/propose.py
  -> policy check   never / wait_for_owner / act_and_tell / act            outbox/policy.py
  -> dispatcher     sends once, with the row's meaning key                 outbox/dispatcher.py
  -> port           mail, pipeline, calendar, approvals, delivery, clock   ports/, adapters/
```

Agents never call each other. The lead creates a task; a specialist picks it up with its own
context and tools. What agents share is records: pipeline, memory, working files, product entry.

## The agents

There is no code per agent: one executor (a LangGraph graph) runs whichever registry entry a
task names.

| Agent | Role | Model route | Tools | Started by |
|---|---|---|---|---|
| lead | Plans the campaign and each team's next step; forecasts | hard | `write_plan`, `write_forecast`, `create_task(s)`, `read_pipeline`, `read_memory`, files, `ask_owner` | heartbeat, owner's decision, owner's change |
| research | Reads what is known about a team, writes findings and a file | easy | `read_source`, memory, files | task `research` |
| outreach | First message and follow-ups | easy | `read_file`, `propose_mail` | tasks `draft_first`, `draft_followup` |
| conversation | Answers a reply, books the call, hands to the owner | hard | `propose_mail`, `propose_call`, `request_approval`, `ask_owner`, `hand_to_owner`, `write_memory`, `read_file` | tasks `reply`, `rebook_call` |
| pilot-delivery | Places the pilot order, follows its status, tells the customer | medium | `propose_order`, `read_order_status`, `propose_mail`, `write_memory` | task `prepare_order`, order update |

It is a deep agent: a planning tool (lead only), sub-agents (tasks), a file system (rows in
the database) and detailed instructions per entry.

## One agent or several: each choice, its reason and its measured effect

| Choice | Reason | Measured effect | File |
|---|---|---|---|
| Research and outreach are separate agents on the cheap route | Code checks their output afterwards, so a cheaper model is safe there | Per task: $0.049 on the larger model (20 tasks, $0.971) fell to $0.0038 on the smaller (21 tasks, $0.080) | `runs/models-2/results.json`, `runs/models-3/results.json` |
| The lead is a separate planner that writes to nobody | It needs every team and no price; a writer needs one team and the price | Its cost: the lead is 73% of model spend ($2.36 of $3.23) in graded run 6, the weakest trade in the design | `runs/simhours/summary.json` |
| Reading a reply is **not** an agent | Outside text may carry an instruction. The reader has no tools and fills in a form; the acting agent never sees the text | The hidden instruction was acted on 0 times in 28 simulated days and in 6 graded runs | `runs/final/results.json` (`injection`), `runs/simhours/summary.json` |
| An opt-out is **not** an agent | It must hold on the fortieth message, so it is plain code, run before any agent | 0 messages after an opt-out; 0 model calls spent on it | `runs/final/results.json` |
| Booking the call stays with the conversation agent | A scheduling agent would need the whole reply again. Run 1 left three refused call times unanswered; one agent now proposes and re-proposes | Calls: 9 booked and 3 dropped (10 pilots), then 11 booked (12 pilots) | `runs/rules-1/results.json`, `runs/rules-2/results.json` |
| The order is a separate agent, started **by** the reply, not beside it | Only one agent holds the order tool. Started beside the reply it had no record that the person had asked | Entry version 1 (2 market runs): shown the request in 0 of 3 contexts; the one task a reply started proposed no order. From version 2 (11 runs): 22 of 22 contexts, 17 of 21 such tasks proposed it | `runs/final/boundaries.json` (`across_the_sim_hours_runs`) |

**The boundaries as the traces show them** (`runs/final/boundaries.json`). In three runs
(stand-in four weeks, real models seven days, Sim Hours graded 6: 216, 48 and 58 contexts)
the planner was shown a one-team source 0 times and drafted nothing to a prospect, and no
writing agent was shown the pipeline or the plan. Context input was 56%, 61% and 72% of what
each context holding every part would have been (a sum, not a run).

## Persisting and resuming

Everything is in PostgreSQL; the process keeps no state of its own.

- **Events.** `(run, event id)` is unique and its first answer is stored. A repeat gets the
  same answer and queues nothing.
- **Tasks.** The executor's graph is checkpointed after every node. A task cut short goes on
  from its last saved step.
- **Actions.** An outbox row's meaning key is unique, so the same proposal twice is one row.
  The dispatcher records `sending` before the call and sends the key as the idempotency key;
  after a restart a row found in `sending` is finished with the same key.
- **Measured.** The submitted sales week kills the process twice. The first time a task and
  an action are in flight (`traces/sales-week.jsonl` line 574): the task finishes once (581),
  the action leaves once (582); 96 messages reach the mail service 96 times (`runs/final/results.json`).

## Policy tiers

`outbox/policy.py` is a pure function. The strictest reason wins.

| Tier | Examples |
|---|---|
| `never` | Opted out or not on the list. A fourth unanswered message. An unverified claim. A price not in the product entry. A discount above the limit. A tool not granted. A secret in the text. |
| `wait_for_owner` | Any discount. A pilot order (if the product entry says so, or the team is under the owner's size limit). An order beyond capacity. |
| `act_and_tell` | An ordinary message or call booking. |
| `act` | Asking the owner. Recording a pipeline state. |

Each tool has a floor no registry entry can loosen. The kill switch is read inside the
transaction that claims each action. AUTONOMY.md gives the traces.

## How a product, a rule or an agent enters

- **A product** is a file in `registries/products/`. The second product, `rules-audit`, was
  sold to four teams in the submitted week by the same five agents with no code change: 3
  ordered, 1 declined, 32 tasks done (`runs/final/results.json`: `pipeline_by_product`).
- **A rule** is a line in the owner's entry; `RULES.md` is generated from it. A change during
  a run arrives as an `owner.changed` event and is laid over the entry.
- **An agent** is a file in `registries/agents/`. It inherits from a base; each change raises
  `version` and adds a `lineage` line naming the run that caused it. An entry that fails its
  schema stops the start.
