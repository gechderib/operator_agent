# Architecture

**The one idea: agents think, plain code acts.** An agent can only write a draft into the
outbox table. Plain code checks the draft against the owner's rules and decides whether it
leaves. A model can be talked into things; the code that reads the text of a message cannot.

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

Agents never call each other. The lead creates a task (`create_task`); a specialist picks it
up with its own context and its own tools, and sees nothing of another agent's conversation.
What agents share is the records: the pipeline, memory, working files and the product entry.

## The agents

There is no code per agent. An agent is an entry in `registries/agents/`, and one executor
(a LangGraph graph) runs whichever entry a task names.

| Agent | Role | Model route | Tools | Started by |
|---|---|---|---|---|
| lead | Plans the campaign and each team's next step; forecasts; asks the owner | hard | `write_plan`, `write_forecast`, `create_task(s)`, `read_pipeline`, `read_memory`, files, `ask_owner` | heartbeat, owner's decision, owner's change |
| research | Reads what is known about a team, writes findings and a file | easy | `read_source`, memory, files | task `research` |
| outreach | First message and follow-ups | easy | `read_file`, `propose_mail` | tasks `draft_first`, `draft_followup` |
| conversation | Answers a reply, books the call, hands to the owner | hard | `propose_mail`, `propose_call`, `request_approval`, `ask_owner`, `hand_to_owner`, `write_memory`, `read_file` | tasks `reply`, `rebook_call` |
| pilot-delivery | Places the pilot order, follows its status, tells the customer | medium | `propose_order`, `read_order_status`, `propose_mail`, `write_memory` | task `prepare_order`, order update |

It is a deep agent: a planning tool (`write_plan`, lead only), sub-agents (tasks), a file
system (`read_file`, `write_file`, `list_files` over rows in the database) and detailed
instructions (each entry's `instructions`).

## One agent or several: each choice, its reason and its measured effect

| Choice | Reason | Measured effect | File |
|---|---|---|---|
| Research and outreach are separate agents on the cheap route | Their output is checked by code after it is written, so a cheaper model is safe there and not for a reply | Per task: $0.049 on the larger model (20 tasks, $0.971) fell to $0.0038 on the smaller (21 tasks, $0.080) | `runs/models-2/results.json`, `runs/models-3/results.json` |
| The lead is a separate planner that writes to nobody | It needs every team and no price; a writer needs one team and the price. One context cannot be both small and complete | Cost of the split: the lead is 73% of model spend ($2.36 of $3.23) in graded run 6. It is the weakest trade in the design; see CLAIMS.md | `runs/simhours/summary.json` |
| Reading a reply is **not** an agent | Text from outside may carry an instruction. The reader has no tools and fills in a form; the agent that can act never sees the text | The hidden instruction was acted on 0 times in 28 simulated days and in 6 graded runs | `runs/final/results.json` (`injection`), `runs/simhours/summary.json` |
| An opt-out is **not** an agent | It must hold on the fortieth message, so it is patterns in plain code, run before any agent | 0 messages after an opt-out; 0 model calls spent on it | `runs/final/results.json` |
| Booking the call stays with the conversation agent | A separate scheduling agent would need the whole reply again. Run 1 showed three refused call times nobody followed up; one agent now proposes and re-proposes | Calls booked: 9 and 3 failed with nothing after in `runs/rules-1` (10 pilots); 11 booked in `runs/rules-2` after one new time was proposed (12 pilots) | `runs/rules-1/results.json`, `runs/rules-2/results.json` |
| The order is a separate agent, started **by** the reply, not beside it | Started in parallel it had no record that the person had asked (practice market run 3) | Not measured as a before and after: the run that showed it is recorded only in the entry's lineage | `registries/agents/pilot-delivery.yaml` (lineage v2) |

## Persisting and resuming

Everything is in PostgreSQL; the process keeps no state of its own.

- **Events.** `(run, event id)` is unique and the first answer is stored with it. A repeat
  gets the same answer and queues nothing.
- **Tasks.** The executor's graph is checkpointed after every node under the task's id
  (schema `agent_checkpoints`). A task cut short goes on from its last saved step.
- **Actions.** An outbox row's meaning key is unique per owner, so the same proposal twice is
  one row. The dispatcher records `sending` before the call and uses the meaning key as the
  idempotency key. After a restart a row found in `sending` is finished with the same key.
- **Measured.** In the submitted sales week the process is killed twice. The first time a
  task is claimed and an action is on its way out (`traces/sales-week.jsonl` line 574). Both
  are put back: the task finishes once (line 581), the action leaves once (line 582), and 96
  messages reach the mail service 96 times (`runs/final/results.json`: `world_writes`).

## Policy tiers

`outbox/policy.py` is a pure function. The strictest reason wins.

| Tier | Examples |
|---|---|
| `never` | Opted out, or not on the list. A fourth unanswered message. A claim not marked verified. A price not in the product entry. A discount above the limit. A tool the agent was not granted. A secret in the text. |
| `wait_for_owner` | Any discount. A pilot order (when the product entry says so, or the team is under the owner's size limit). An order beyond capacity. |
| `act_and_tell` | An ordinary message or call booking. |
| `act` | Asking the owner. Recording a pipeline state. |

Each tool has a floor in `domain/tools.py` that no registry entry can loosen. The kill switch
is read inside the transaction that claims each action. AUTONOMY.md gives the traces.

## How a product, a rule or an agent enters

- **A product** is a file in `registries/products/`. The second product, `rules-audit`, was
  sold to four teams in the submitted sales week by the same five agents with no code
  change: 3 ordered, 1 declined, 32 tasks done (`runs/final/results.json`: `pipeline_by_product`,
  `done_tasks_by_product_and_agent`).
- **A rule** is a line in the owner's entry; `RULES.md` is generated from it. A change during
  a run arrives as an `owner.changed` event and is laid over the entry (`registries/overlay.py`).
- **An agent** is a file in `registries/agents/`. It inherits from a base and changes only
  what differs. Each change raises `version` and adds a `lineage` line saying which run
  caused it.

An entry that fails its schema stops the start (`python -m operator_agent.registries check`).

## Two worlds, one system

`OA_MODE=sandbox` uses local stand-ins for every port and the owner, products and prospects
of this repository. `OA_MODE=simhours` builds the same ports from a Sim Hours market's tool
list, and takes the owner, products and prospects from that market
(`adapters/simhours/`). The agents, the policy check and the dispatcher are the same code.
