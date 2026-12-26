# Offer

<!-- Generated from registries/ by `python -m operator_agent.registries render`. Do not edit by hand. -->

What each owner sells, at what price, with the evidence for every claim.

## Harness Studio

### Verified delivery harness

`delivery-harness`, version 2, status live.

**What it delivers.** A small business app built from a team's written rules, checked before release, with later rule changes built and switched in while the old version keeps serving.

**For whom.** Small software teams with a backlog of rule changes they do not have time to build and check.

**Signs of a fit**

- The team's behaviour is governed by written rules, such as refund, return or approval policies.
- Rule changes are waiting in a backlog.
- Each change has to be checked or signed off before release.

**Price**

- 400 USD per accepted change.
- Pilot: 3 x accepted change for 900 USD, 2 weeks. Pay only for changes you accept.
- Largest discount: 10%, and only with the owner's approval.

**What it can be said to do, and the evidence**

| Claim | Status | Measured | Evidence |
|---|---|---|---|
| A side effect happens once whatever is repeated, including a retried call, a duplicate event, a repeated request or a restart. | verified | 2026-12-17 | `tests/integration/test_generated_live.py` in gechderib/delivery-harness at `8e5f1c2` |
| The checks a release must pass are written by a different model from the one that builds the app, and the builder never sees them. | verified | 2026-12-17 | `CLAIMS.md` in gechderib/delivery-harness at `8e5f1c2` |
| A version is released only by the gate, each round is recorded, and checks that move money are run three times. | verified | 2026-12-17 | `examiner/halden-trail-e387b442/gate.1.0.0.json` in gechderib/delivery-harness at `8e5f1c2` |
| Planted bugs are run against the checks at each release and the result is recorded. The checks caught 12 of 12 on two products and 4 of 12 on a third. | verified | 2026-12-17 | `examiner/halden-trail-e387b442/planted-bugs.1.0.0.json` in gechderib/delivery-harness at `8e5f1c2` |
| A change is built, gated and switched in while the old version keeps serving, and every delivery records the version that served it. | verified | 2026-12-17 | `tests/integration/test_generated_live.py` in gechderib/delivery-harness at `8e5f1c2` |
| Every build stage is recorded with its agent, model, calls, tokens, seconds, outcome and commit. | verified | 2026-12-17 | `RESULTS.md` in gechderib/delivery-harness at `8e5f1c2` |
| In its graded run, an app the harness built and then changed while serving scored 95 out of 100 across a full shift of service desk cases. Three cases were still wrong. | verified | 2026-12-20 | `CLAIMS.md` in gechderib/delivery-harness at `8e5f1c2` |
| How long a change order takes from order to release. | unmeasured | not measured | none |

Only a claim marked verified may be made to a prospect.

**What it does not do**

- It has only been shown on small rule-based service desk apps. Other kinds of software have not been tried.
- The release gate is 85% of a version's checks, not 100%. The failing checks are listed with each release. The graded run scored 95 out of 100, and three of its cases were still wrong.
- Weak checks are recorded and do not block a release.
- No dollar cost per build is recorded, only tokens and seconds.
- There is no measured figure for how long a change order takes, so none may be quoted.

**Delivery.** factory_contract_v1: Orders go to the harness front door with submit_order and are tracked with order_status. Capacity: 1 at a time, lead time 2 days.

### Rules audit

`rules-audit`, version 2, status live.

**What it delivers.** A written review of a team's business rules that lists gaps, contradictions and rules that cannot be checked.

**For whom.** Teams whose rules live in documents and tickets and who are not sure the rules agree with each other.

**Signs of a fit**

- The team's rules are spread over several documents.
- Staff give different answers to the same case.
- The team is not ready to have software built from its rules.

**Price**

- 500 USD per audit.
- Pilot: 1 x audit for 500 USD, 1 weeks. One audit of the rules the team sends, written by the owner. Paid on delivery.
- Largest discount: 10%, and only with the owner's approval.

**What it can be said to do, and the evidence**

No capability claim is registered, so none may be made to a prospect.

**What it does not do**

- It is a document, not software. Nothing is built or changed.
- It covers the rules the team sends. It does not find rules nobody wrote down.
- No result from an earlier audit exists to show.

**Delivery.** owner: The owner carries out the audit. An order is handed to the owner. Capacity: 2 at a time, lead time 5 days.
