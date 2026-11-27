#!/usr/bin/env python3
"""Which branch heads has /pr-review covered? Written by /pr-review Step 4, read by the pr skill.

    review_runs.py record --repo-name sis --ref <branch or pr-<n>> --head <sha or unknown>
                          --tier quick|standard|deep [--findings "1 P1, 2 P2, 0 P3"]
    review_runs.py check  --repo-name sis --ref <branch> [--head <sha>]

record appends one line to review-runs.jsonl. check reads the newest run for the branch:
  exit 0  reviewed, and at this head when --head was given (or either head is unknown)
  exit 1  no /pr-review run recorded for the branch
  exit 2  the last run reviewed another head: the branch moved since
Runs no git, so every repo can call it.
"""
import argparse
import datetime as dt
import fcntl
import json
import sys
from pathlib import Path

LOG = Path(__file__).resolve().parent / "review-runs.jsonl"
REPOS = ("hr", "sis", "admin", "iam")


def same_head(a, b):
    return a.startswith(b) or b.startswith(a)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("record", "check"))
    parser.add_argument("--repo-name", required=True, choices=REPOS)
    parser.add_argument("--ref", required=True)
    parser.add_argument("--head", default="unknown")
    parser.add_argument("--tier", default="")
    parser.add_argument("--findings", default="")
    parser.add_argument("--log", default=str(LOG))
    args = parser.parse_args()

    if args.action == "record":
        row = {"date": dt.date.today().isoformat(), "repo": args.repo_name, "ref": args.ref,
               "head": args.head, "tier": args.tier, "findings": args.findings}
        with open(args.log, "a", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        print(f"review run recorded: {args.repo_name} {args.ref} at {args.head}")
        return

    last = None
    if Path(args.log).exists():
        for raw in Path(args.log).read_text().splitlines():
            if raw.strip():
                row = json.loads(raw)
                if row["repo"] == args.repo_name and row["ref"] == args.ref:
                    last = row
    if not last:
        print(f"no /pr-review run recorded for {args.repo_name} {args.ref}")
        sys.exit(1)
    summary = f"{last['date']}, {last.get('tier') or 'tier not recorded'}, {last.get('findings') or 'no tally'}"
    if "unknown" in (args.head, last["head"]) or same_head(args.head, last["head"]):
        print(f"reviewed at {last['head']} ({summary})")
        return
    print(f"stale: last /pr-review ran at {last['head']} ({summary}), the branch head is now {args.head}")
    sys.exit(2)


if __name__ == "__main__":
    main()
