# Held-out emails

20 emails that act as an exam for the assistant: 13 in English, 7 in German, all six labels. They
were written by someone who had not seen the prompts, from the assignment (`docs/TASK.md`) and the
policy in the code.

**Do not use this set for tuning.** Report its results as they are. Once a prompt, an example or a
label definition has been changed because of a mail in this folder, the set is no longer blind and
a new one is needed.

The file formats are those of `evals/cases/`, and so is the scenario (`evals/context.json`). All
people, companies and addresses are invented, including the four `gmail.com` senders. Never send
mail to them.

## Running it

Add `--cases evals/heldout` to every command of a run and use a name and folder of its own:

```bash
uv run python -m evals.run export --cases evals/heldout --out evals/results/heldout-1
# another process answers the files, see evals/README.md, then:
uv run python -m evals.run import --cases evals/heldout --name heldout-1 \
  --answers evals/results/heldout-1 --model tier-1 --report evals/results/heldout-1.md
```

The live command `run` takes `--cases` as well. Whoever answers the exported files must not see
this folder.

## Reading the result

- `h05` asks to move an existing meeting by half an hour. The assistant sees the old booking as a
  conflict and offers other times, so its slot and action checks fail even with a perfect answer
  from the model. The expectation stays as the assignment implies it. The label still counts.
- `h20` accepts two labels.
- Each mail's intent and the signals it should produce are in the `notes` of `expected.json`.

`tests/unit/evals/test_heldout_set.py` runs the set through the pipeline with a scripted perfect
model, so an expectation the code cannot meet shows up there and not in an exam.
