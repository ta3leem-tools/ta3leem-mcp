# Shared review rules

One rule store read by the `/pr-review` skill in HR, SIS and Admin (IAM when it gets one). Each rule
records a defect shape a human reviewer caught that our automated review missed, so the next review
checks for it.

## Files

- `rules.jsonl`: one rule per line.
- `match_rules.py`: reads the rules, diffs the current branch against `dev` (committed, uncommitted
  and untracked), and prints JSON. `/pr-review` Step 2 runs it as the "Learned rules" check.

```bash
python3 /var/www/html/ta3leem-mcp/review-rules/match_rules.py --repo . --base dev
```

- `record_outcome.py`: `/pr-review` Step 4 appends what happened to each learned-rule finding
  (`kept`, `dropped` as a refuted or decision verdict, `rejected` or `fixed` by the user) to
  `rule-outcomes.jsonl`. It runs no git.
- `ingest_harvest.py`: applies the daily harvest and the status lifecycle below.
- `recall.py`: trigger recall (does each rule fire on its evidence PRs). `--resolution` is the
  outcome metric: of the kept findings whose branch has merged, how many had the quoted line gone
  from the merged file.
- `review_runs.py`: `/pr-review` Step 4 records each finished review (`record`: repo, branch, head sha,
  tier, tally) in `review-runs.jsonl`; the `pr` skill runs `check` before drafting a PR body and stops
  when the branch was never reviewed (exit 1) or moved since the review (exit 2). It runs no git.
- `human_recall.py`: of the defects a human reviewer raised (`human-findings.jsonl`, filled by the
  harvest's `human` rows), how many our `/pr-review` raised first (`caught`), raised and then dropped
  on verification (`dropped`), or never raised (`missed`). A row with no file is `unsure` until
  judged with `--judge`; judgments live in `human-judgments.jsonl`. `--list missed|dropped|unsure`
  prints the rows behind each count.

## Rule schema

| Key | Meaning |
|---|---|
| `id` | `R001` upward. Never reused. |
| `class` | Defect class (`query-correctness`, `env-guard`, `test-missing`, ...). |
| `title` | One line. |
| `check` | What the reviewer looks for and what makes it a defect, in one or two imperative sentences. |
| `severity` | `P1`, `P2` or `P3`. |
| `repos` | Any of `hr`, `sis`, `admin`, `iam`. A rule runs only in the repos it lists. |
| `paths` | fnmatch globs. The rule fires when a changed file matches one. `[]` means any changed PHP file. |
| `added`, `removed` | Python regex matched against each added or removed line (without the `+`/`-`). Only used when `mechanical` is true. |
| `when` | Optional, non-mechanical rules only: a Python regex over added and removed lines. The rule fires only on matched files with a changed line that matches, so a broad `app/**` rule stays quiet on unrelated diffs. An inline flag such as `(?i)` goes at the very start. |
| `mechanical` | `true`: the regex alone finds it, and each hit becomes a review candidate. `false`: the reviewing session reads the matched files against `check`. |
| `status` | `candidate`, `active` or `disabled`. |
| `evidence` | `<repo>#<pr>` list of the PRs where a human reviewer raised it. |
| `source` | Where the rule came from (`rawand-corpus`, `harvest`, `manual`). |
| `disabled_reason` | Set by `ingest_harvest.py` when outcomes disabled the rule. |

## Status lifecycle

- **candidate**: seen in one PR. It runs, but its findings cap at P2 and are labelled as candidates.
- **active**: seen in 2 or more distinct PRs, or approved by hand. Findings keep the rule's severity.
- **disabled**: it produced only false positives, or the code it guards is gone. Kept in the file so
  the id is not reused; the matcher skips it. `ingest_harvest.py` disables any rule with 3 or more
  `dropped` or `rejected` findings in the last 90 days and more of those than `kept` or `fixed`
  (latest row per finding wins). A candidate with no new evidence in 90 days also goes here.

Evidence counts whether or not the PR merged: a reviewer comment that blocked a PR is still proof
of the defect class.

To promote, demote or disable a rule, edit its `status` field. Add evidence by appending to
`evidence`. A new rule needs `id`, `check`, `severity`, `repos` and a tight `paths` glob; prefer
`mechanical: false` unless the regex has almost no false positives.
