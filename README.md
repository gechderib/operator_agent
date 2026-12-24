# Operator Agent

A persistent, multi-agent operator agent that sells the products its owner registers, under the
owner's rules. Built for TRP2 Week 3. The first registered product is the Week 2 verified delivery
harness.

**Status: foundation, registries, the front door and the road out.** The database, the settings,
the six ports with their sandbox versions, the three registries, the operator contract's five
tools, and the path every outward action takes (policy check, outbox, approvals, dispatcher, kill
switch) exist and are tested. Nothing reads incoming events yet and no model is called. See
"Build status".

## The one idea

Agents think. Plain code acts. An agent can only propose an action by writing a row in the
outbox. Plain code checks the owner's rules and decides whether that row leaves the system.

## Stack

Python 3.12, PostgreSQL 16, SQLAlchemy 2 (async, psycopg 3), Alembic, Pydantic 2, YAML registries,
FastAPI, MCP (streamable HTTP). Coming with the parts that use them: LangGraph, a model router.

Test mode only. No real prospect is contacted and no real money moves.

## Layout

```
src/operator_agent/
  settings.py        typed settings, read once from the environment
  domain/            pure vocabulary: enums, data shapes, meaning keys. No input or output.
  ports/             the six interfaces to the outside: clock, mail, pipeline, calendar,
                     approvals, delivery
  adapters/
    sandbox/         local stand-ins for every outside service (the default mode)
    factory.py       picks the adapters for the configured mode
  db/
    base.py          what every table shares, including the owner on every row
    tables/          sessions, market, work, memory, outbound, evidence
    engine.py        engine, session factory, unit of work
  registries/        schemas, loader and renderer for the three registries
  outbox/            the road out: the one path anything takes to leave
    drafts.py        what an agent may hand over
    propose.py       write a draft into the outbox (all an agent can do)
    policy.py        the policy check: act, act and tell, wait for owner, never
    money.py         finds prices and discounts in text a model wrote
    review.py        gathers the facts and applies the policy to what was proposed
    approvals.py     the owner's decision on what was held
    control.py       the kill switch
    dispatcher.py    carries out what is allowed, exactly once
  door/              the front door: the operator contract's five tools
    service.py       the tools as plain methods; every decision is here
    shapes.py        what each tool takes and returns
    tools.py         the tool table and the one way to run a tool
    mcp_server.py    the tools on the wire, for a caller that connects in
    relay.py         the relay: connect out to Sim Hours and collect the calls
    signing.py       the signature check for an HTTPS endpoint
    app.py           the web application
registries/
  owners/            who the agents work for: goal, rules, what waits for approval
  products/          what is sold: offer, price, claims with evidence, limits
  agents/            one record per agent; a file starting with _ is a base, never run
OFFER.md, RULES.md   generated from registries/, never edited by hand
migrations/          Alembic migrations
tests/
  unit/              no database needed
  integration/       against the PostgreSQL from docker compose
simhours/            the interim Sim Hours world and public scenario halves
```

Each layer depends only on the ones above it in that list: `domain` on nothing, `ports` on
`domain`, `adapters` on `ports`.

## Start

```bash
cp .env.example .env
uv sync
docker compose up -d postgres        # PostgreSQL on port 5434
uv run alembic upgrade head          # create the tables
uv run pytest
```

Browse the database with Adminer at http://localhost:8089 after `docker compose up -d adminer`
(system PostgreSQL, server `postgres`, and the user, password and database from `.env`).

To run the migrations inside the project image instead:

```bash
docker compose --profile tools run --rm migrate
```

## Configuration

Values that change per machine or per run are in `.env`; every name starts with `OA_` and is
listed in `.env.example`. A missing or wrong value stops the start.

Business facts (owners, rules, products, prices, agents) are not settings. They live in
`registries/`, where they have a schema and a version history.

## The front door

Sim Hours reaches the agent through five MCP tools: `describe`, `start_session`, `deliver`,
`status` and `stop` (operator contract v1).

The agent is registered in Sim Hours with the **relay** transport: this machine connects out with
its relay key and collects its calls, so it needs no public address. Set `OA_RELAY_URL` and
`OA_RELAY_KEY` in `.env`.

`OA_TRANSPORT=http` serves the same tools as an MCP endpoint at `http://127.0.0.1:8090/mcp`
instead, for local use and tests.

```bash
uv run python -m operator_agent.door                      # starts whichever OA_TRANSPORT names
docker compose --profile app up -d --build door           # the same, in a container
```

Both run every call through the same `run_tool`, so the door behaves the same either way. Over the
relay, an item not acknowledged within 30 seconds is offered again; that is safe because of the
saved answers below. The first relay item of each kind is kept in `records/relay_samples/` with
secrets removed (the folder is git-ignored), so the real form of what Sim Hours sends is on file.

**Stop the relay as soon as a run ends** (Ctrl+C), as Sim Hours asks.

- **The door checks, saves and answers. It never thinks.** No tool calls a model or writes to the
  world, so each answers in milliseconds whatever the agents are doing. `deliver` saves the event
  and answers `accepted`; the work it needs is done afterwards.
- **A repeat returns the first answer.** The first answer is kept beside the run id, event id or
  stop id it was given for, in the same transaction as the work. A retry cannot open a run, queue
  an event or stop a run twice.
- **`stop` holds every unsent action** in the same transaction that closes the run, and reports
  how many are open. An event that arrives afterwards is recorded and ignored.
- **One run is open at a time**, because a delivery carries no run id. A new run ends the one left
  open and withdraws the actions it wrote but never sent.
- **The world token is a secret.** It is stored for the adapters and appears in no log, trace,
  error message or agent context.
- **Who may call.** The endpoint answers only to this machine and the hosts in `OA_PUBLIC_HOSTS`.
  When `OA_WEBHOOK_SECRET` is set, every request must carry a valid Standard Webhooks signature
  no more than five minutes old.

## The road out

An agent cannot send anything. It can only write a draft into the outbox. From there:

```
propose  ->  policy check  ->  ready            ->  dispatcher  ->  the world
                           ->  waiting_owner    ->  the owner says yes or no
                           ->  refused
```

**The policy check is plain code** (`outbox/policy.py`), a pure function with a table of tests.
It gives one of four outcomes, and the strictest reason wins:

| Outcome | When |
|---|---|
| `never` | The person opted out or is not on the prospect list (R1, R4). A fourth unanswered message (R2). A claim not marked verified (R7). A price that is not in the product entry, another currency, or something offered free (R8). A discount above the limit (R9). An agent without the tool. A secret in the text. |
| `wait_for_owner` | Any discount within the limit (R9). Every pilot order (R10). An order beyond capacity. A tool the owner has tightened. |
| `act_and_tell` | An ordinary message or call booking. |
| `act` | Asking the owner, recording a pipeline state. |

A follow-up that comes too soon is allowed but held: it stays in the outbox until the gap in the
owner's entry has passed (R3).

**It reads the text, not only what the agent declares.** The body is searched for amounts of
money, discount percentages and offers of something free, and each amount is compared with the
product entry. Amounts written in words ("forty dollars", "ten percent off") are read as figures
first. This is a net with a known mesh: it does not catch a price that is only implied ("the same
as last time"), or a claim made in prose without its id, and it refuses a reply that repeats a
prospect's own figure ("your budget of $40").

**The dispatcher sends exactly once.** It records `sending` before the call, calls the service
with the action's meaning key as the idempotency key, and records the outcome. No answer is never
read as "it did not happen": the retry uses the same key, so a service that did the work and lost
the reply does nothing new. An action found in `sending` after a restart is finished the same way.
An order or a booking gets its own row before the call.

**The kill switch is read at the moment of acting.** The owner's pause (for one owner, or for
all) and the state of the run are read inside the transaction that claims each action. A person
who opts out while a message waits is checked once more at that moment, and the message is
cancelled.

**Every decision is recorded** in `traces`: what the policy decided and which checks fired, what
the owner decided, and what the dispatcher did on each attempt.

## Registries

```bash
uv run python -m operator_agent.registries check            # validate every entry
uv run python -m operator_agent.registries render           # rewrite OFFER.md and RULES.md
uv run python -m operator_agent.registries render --check   # fail if either is out of date
```

To change a price or a rule: edit the entry, raise its `version`, add a line to its `lineage`,
run `render`. To add a product, an owner or an agent: add a file. No code changes.

- **An entry that is wrong stops the start.** Every problem in every file is reported at once.
- **A limit set in code cannot be loosened by an entry.** Each tool has a floor tier in
  `domain/tools.py`; a pilot order waits for the owner whatever an agent's or owner's entry says.
  An owner may make a tool stricter for their own business.
- **The raw text of a reply cannot be put in any agent's context.** It is not among the context
  sources an entry may name.
- **Only a claim marked verified, with its evidence file, may be sent.** The rules audit has no
  claim, so nothing may be claimed for it.
- **Agents inherit.** A record names a base and changes only what differs.

## Design rules already enforced

- **Every row has an owner.** Each table carries `owner_id`, so the system can serve any number
  of owners and one owner's data never reaches another's agents.
- **The same action cannot be written twice.** An outbox row's key is built from who, what and
  which step. The database refuses a second row with the same key for the same owner.
- **An event is saved once.** The pair (run, event id) is unique, and the answer given is kept, so
  a repeated delivery gets the first answer.
- **A lost answer is not a failed action.** A port raises `PortUnavailable` when the outside
  service may still have done the work. The sandbox services can reproduce exactly that.
- **Time comes from the clock port.** Nothing reads the computer's clock to decide what is due.

## Build status

| Step | What | State |
|---|---|---|
| 1 | Database, settings, domain vocabulary, six ports, sandbox adapters | Done |
| 2 | Registries and their schemas: owners, products, agents; generated offer and rules | Done |
| 3 | The front door: the five operator contract tools over MCP and over the relay, saved answers, signature check | Done |
| 4 | The road out: policy check, outbox, approvals, dispatcher, kill switch | Done |
| 5 | The road in: intake, reply reader | Not started |
| 6 | Executor, context assembly, model router, the five agents | Not started |
| 7 | Sim Hours adapters, own market simulator, evals, documents | Not started |

## Credits

No outside code is reused yet. This section will list every reused library and technique, with
our own parts marked, as the brief requires.
