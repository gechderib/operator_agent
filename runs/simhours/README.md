# The Sim Hours market weeks

Six graded and eight practice runs of the Sim Hours market week, on real models.

- `summary.json`: one entry per run. The score and axes are Sim Hours' own figures, copied
  from its debrief. Everything else is counted from this system's trace of the run.
- `traces/<run>.jsonl`: every recorded step of the run, in order, with the same fields as
  `traces/README.md` describes.
- `export.py`: the script that wrote both from the local database, and the list of what it
  leaves out.

**What is left out, and why.** The market belongs to Sim Hours. Message bodies, recipients,
tool arguments that quote a message, and the reason text of a policy refusal are not
exported; a refusal keeps the names of the checks that refused it (`action.checks`). Run
ids are shortened. No token or key was ever written to a trace.

**Manual steps.** Graded runs 2 and 3 each had one retry made by hand in the local database
during the run; `summary.json` says so in `note`, and CLAIMS.md gives the detail.
