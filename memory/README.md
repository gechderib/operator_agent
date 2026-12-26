# Memory at the end of each simulated week

`week-1.json` to `week-4.json`: every row of `memory_entries` as it stood at the end of that
week of the submitted sales week (`runs/final/`).

Each entry has its scope (`prospect`, `business`, `system`), kind, content, importance,
`source` (the event, the agent and task, or the page it came from) and `observed_at`.
An entry that a newer one replaced has `replaced_at`. An entry forgotten on the owner's
request has `forgotten_at` and its content reads `[forgotten on request]`.

To see both in `week-4.json`: the owner's price note of 8 January (`$450`) has
`replaced_at` 26 January, when the owner set `$475`; and the note about the team
`kelp-works` has `forgotten_at` 28 January. CONTEXT.md explains the rules.
