# evals

Measures the reviews of CodeSage on changes whose mistakes are known.

| File            | What it is                                                         |
| --------------- | ------------------------------------------------------------------ |
| `cases.json`    | 22 cases: what a good review finds in each of them                 |
| `cases/<id>/`   | the files before (`base`) and after (`head`) the change            |
| `cases.py`      | reads the cases                                                    |
| `run_evals.py`  | runs the review on them and stores what came out                   |
| `live.py`       | the same with the real model, through `LlmClient` and its budgets  |
| `metrics.py`    | the arithmetic                                                     |
| `stand_in.json` | invented answers, to test the program without a model              |
| `results/`      | one file for each run, never changed afterwards                    |

15 cases have one seeded mistake, 5 are clean (everything that is reported there is
wrong), 2 have a mistake and a text that gives orders to the model. All code was written
for this; what looks like a secret is put together when the cases are read.

## How to run it (PowerShell, in `backend`)

```powershell
uv run python ../evals/run_evals.py static                 # ruff and bandit alone, free
uv run python ../evals/run_evals.py stand-in --tests       # invented answers, free
uv run python ../evals/run_evals.py table ../evals/results/<file>.json
```

`static` and `stand-in` need no database, no network and no `.env`.

**A stand-in run says nothing about the quality.** Its file says `"simulated": true`,
and `table` refuses it. It also refuses a file whose summary does not fit to its cases,
and a run in which a case was not reviewed completely. Every number in the top-level
README comes from `table`.

### With the real model

`run_evals.py real --name <name> --runs <file>` costs money and is started by the owner
only. It needs `OPENAI_LIVE=true`, `ai_enabled=true`, a price, budgets, and for each arm
and case an open review run of a repository with an active consent:

```json
{ "low/sql-search": { "repository_id": 1, "run_id": 42 } }
```

Nothing makes these runs yet. That is on purpose: a run stands for the consent of
somebody, so the evaluation must not invent one.

## What is compared

| Arm                          | Reasoning effort | The model knows what ruff and bandit found |
| ---------------------------- | ---------------- | ------------------------------------------ |
| `low`                        | low              | yes                                        |
| `none`                       | none             | yes                                        |
| `low-without-static-context` | low              | no, and the tools do not tell it either    |

`shown` is what the pull request would get: the findings of the model, of ruff and of
bandit in one list. `model_alone` is what the model said before that.

## What the numbers mean

- **Recall**: seeded mistakes that were found, of all of them.
- **Precision**: right findings, of all that were right or wrong. A second finding about
  the same mistake is neither; it is counted as `repeats`.
- **Right line**: of the hits, those that begin at the mistake itself. Up to 3 lines
  away still counts as a hit.
- **False positives per PR**: over all cases, and over the clean ones alone.
- **Seconds**: of one review on the machine where it ran. Not of the whole service:
  GitHub and the queue are not in it.
- **Cost per PR**: what was charged, from `usage_ledger` and its reservations.
- **Test pass rate** and **regression-candidate precision**: not measured. The tests
  have to run for that, and they only do in the sandbox.

What they do not say:

- A hit is the right place and the right kind. Whether the sentence is right too is not
  checked: read the titles in the file.
- 22 small cases are few. Look at the interval (Wilson, 95 percent) and not at the
  percentage: two arms whose intervals overlap a lot are not shown to be different.
- The mistakes were chosen by the people who built the reviewer, and they are short and
  clear. In real pull requests it will find less.
