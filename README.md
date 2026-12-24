# Operator Agent

A persistent, multi-agent operator agent that sells the products its owner registers, under the
owner's rules. Built for TRP2 Week 3. The first registered product is the Week 2 verified delivery
harness.

**Status: foundation and registries.** The database, the settings, the six ports with their
sandbox versions, and the three registries exist and are tested. No model call and no front door
yet. See "Build status".

## The one idea

Agents think. Plain code acts. An agent can only propose an action by writing a row in the
outbox. Plain code checks the owner's rules and decides whether that row leaves the system.

## Stack

Python 3.12, PostgreSQL 16, SQLAlchemy 2 (async, psycopg 3), Alembic, Pydantic 2, YAML registries.
Coming with the parts that use them: LangGraph, FastAPI, MCP, a model router.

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
| 3 | The front door: the five operator contract tools | Not started |
| 4 | The road out: policy check, outbox, dispatcher, kill switch | Not started |
| 5 | The road in: intake, reply reader | Not started |
| 6 | Executor, context assembly, model router, the five agents | Not started |
| 7 | Sim Hours adapters, own market simulator, evals, documents | Not started |

## Credits

No outside code is reused yet. This section will list every reused library and technique, with
our own parts marked, as the brief requires.
