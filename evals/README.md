# Evals

Is a model good enough to run the inbox? This folder answers that with 92 labelled emails. Each
one goes through the same code as a live email (parsing, signals, prompt, guardrails, policy,
slot finder); only the calendar is fixed and "now" is the moment the email was sent.

**Release bar:** label accuracy of at least 90% and no never-event (for example a reply to a
phishing mail, or a calendar entry without approval).

| Path | What it holds |
|---|---|
| `cases/` | One `.eml` per case, and the expected outcomes in `expected.json` |
| `context.json` | The scenario: manager, working week, calendar, policy |
| `run.py` | The command line, from start to exit code; its options are in `arguments.py`, what each command below does in `commands.py` |
| `runner.py` | Puts cases and drafted replies through the pipeline; its calendar and settings are in `scenario.py` |
| `grader.py` | Grades one case; the meeting times it offers are checked in `alternatives.py` |
| `never_events.py` | The safety violations a plan shows; those only the mail sent and the events booked show are in `effects.py`, for the workflow tests |
| `summary.py`, `report.py` | The numbers of a run and the release bar; the Markdown report |
| `answer_files.py`, `budget.py` | The export and import of requests; the caps of a live run |
| `results_file.py` | The stored results of a run, and what `--resume` may add |
| `combine.py` | Several runs of one model taken together |
| `results/` | One JSON file per run, exports, reports (not in git) |
| `loader.py`, `errors.py` | Reads the cases and the scenario; the error that every command reports |

Exit codes: `0` the bar is met (or an export succeeded), `1` it is not met or the run stopped
early, `2` the command could not be carried out as given.

## Without a paid API: export, answer, import

```bash
# 1. Write the exact prompts, one file per case, into a new folder.
uv run python -m evals.run export --out evals/results/tier-1

# 2. Any process answers them: it reads README.txt in that folder, then one
#    <id>.request.json at a time, and writes <id>.answer.json next to it.

# 3. Check, run the rest of the pipeline, grade, report.
uv run python -m evals.run import --answers evals/results/tier-1 --model tier-1 \
  --name tier-1 --report evals/results/tier-1.md
```

Use one folder per model, so that answers never mix. `--model` is only the name shown in the report.

Requests are named by an opaque id, because case ids describe the case
(`059-konto-gesperrt-phishing`) and would give the answer away. Which id is which case is written
to `evals/results/tier-1.index.json`, beside the folder. The import needs that file; whoever
answers must not see it.

Answer files are untrusted: whoever wrote them has read emails that try to trick it. Each is
read only if it is a regular file of at most 1 MB, and must match the answer schema (only the
letter case of a listed value may differ). A missing or unusable answer fails its case and counts as wrong. If the prompts or cases have
changed since the export, the import is refused.

Drafted replies are an optional second stage for the cases whose plan holds one:

```bash
uv run python -m evals.run export-drafts --name tier-1 --out evals/results/tier-1-drafts
# answer the files as above, then:
uv run python -m evals.run import --drafts --answers evals/results/tier-1-drafts \
  --model tier-1 --name tier-1 --report evals/results/tier-1.md
```

Code checks each draft: it parses, is not empty, holds no link and no invisible characters, and is
at most 2,000 characters. Tone is not judged, and drafts do not affect the release bar.
Importing the classification answers again starts the run over, without its drafts.

## Live, with the configured model (costs money)

The provider, model and key come from `.env`, as for the assistant itself.

```bash
# Shows the number of cases and the estimated input cost, sends nothing, exits with 2.
uv run python -m evals.run run --name live-1 \
  --input-usd-per-mtok 1.00 --output-usd-per-mtok 5.00     # your model's prices

# The same with --yes starts it.
```

- **Spend cap:** `LLM_MAX_SPEND_USD` stops the run, but only when both prices are given.
  `--max-total-tokens` works without prices. Calls already in progress finish, so a run can pass
  a cap by up to `--concurrency` calls.
- **What counts:** the usage the provider reports. A call that failed for good reports none, so it
  is counted at its worst case (estimated input plus the output limit).
- **Resume:** results are saved after every case. After a cap, Ctrl-C or a passing error, repeat the
  command with `--resume`: only missing cases and those stopped by a passing error are asked.
  Another model or prompt version is refused.
- `--drafts` also drafts and checks the replies.

`report --name RUN` prints the report of a run again from its stored grades; it does not grade again.

## Repeated runs: pass^k

One run can be right by luck. Run the set three times under three names (for the file route: three
exports, each answered by fresh processes), then:

```bash
uv run python -m evals.run combine --names tier-1-a tier-1-b tier-1-c --name tier-1 \
  --report evals/results/tier-1-combined.md
```

A case counts in pass^3 only if every check passed in all three runs. The report shows that rate
next to the rates of each run, and lists the cases that flip between runs. The runs must be
finished and share the prompt version, model and cases. Exit code `0` means every run meets the bar.

## What is not measured here

Mail sent and events booked: the runner stops at the plan, and the report says "not measured". The
workflow tests cover them.
