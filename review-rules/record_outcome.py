#!/usr/bin/env python3
"""Record what happened to one learned-rule finding, for the rule lifecycle and resolution rate.

    record_outcome.py --repo-name sis --rule R012 --result kept|dropped|rejected|fixed
                      --ref <branch or pr-<n>> --file F [--quote "line text"] [--drop-class C]

Appends one line to rule-outcomes.jsonl. Runs no git, so every repo's /pr-review can call it.
  kept      Step 3 or 3b verified it and it was reported
  dropped   Step 3 or 3b dropped it as a verification verdict (drop_class refuted or decision)
  rejected  the user judged the reported finding no_change_needed
  fixed     the user judged it fixed
A later row for the same repo, ref, rule, file and quote replaces the earlier one when read.
Cost cuts (drop_class budget, cap, duplicate, preexisting) say nothing about the rule: skip them.
"""
import argparse
import datetime as dt
import fcntl
import json
from pathlib import Path

LOG = Path(__file__).resolve().parent / "rule-outcomes.jsonl"
REPOS = ("hr", "sis", "admin", "iam")
RESULTS = ("kept", "dropped", "rejected", "fixed")
VERDICT_DROPS = ("refuted", "decision")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo-name", required=True, choices=REPOS)
    parser.add_argument("--rule", required=True)
    parser.add_argument("--result", required=True, choices=RESULTS)
    parser.add_argument("--ref", required=True)
    parser.add_argument("--file", required=True)
    parser.add_argument("--quote", default="")
    parser.add_argument("--drop-class", default="")
    parser.add_argument("--log", default=str(LOG))
    args = parser.parse_args()

    rule = args.rule.removeprefix("learned:")
    if args.result == "dropped" and args.drop_class not in VERDICT_DROPS:
        print(f"not recorded: drop_class '{args.drop_class}' is a cost cut, not a verdict on {rule}")
        return
    row = {"date": dt.date.today().isoformat(), "repo": args.repo_name, "rule": rule,
           "result": args.result, "ref": args.ref, "file": args.file, "quote": args.quote.strip()}
    if args.drop_class:
        row["drop_class"] = args.drop_class
    with open(args.log, "a", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"recorded {rule} {args.result} ({args.repo_name} {args.ref})")


if __name__ == "__main__":
    main()
