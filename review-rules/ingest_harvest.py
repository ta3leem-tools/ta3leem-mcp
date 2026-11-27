#!/usr/bin/env python3
"""Apply a buddyx-learner harvest log to the shared review rules.

    ingest_harvest.py LOG [--rules FILE] [--ledger FILE] [--dry-run]

Reads the last ```harvest-jsonl block in LOG. Each line is one of:
  {"type": "rule", "class", "title", "check", "severity", "repos", "paths", "added", "removed",
   "mechanical", "evidence"}                       new rule, stored as status candidate
  {"type": "evidence", "id": "R012", "evidence": ["sis#1800"]}   more evidence for a rule
  {"type": "ledger", "repo": "sis", "through": "<ISO time>", "complete": true}
  {"type": "human", "repo": "sis", "pr": 1758, "branch", "file", "line", "location", "claim"}
                                                   one human review point, for human_recall.py
Then promotes, expires and disables rules (README "Status lifecycle") and advances the ledger for
every repo the harvest finished. A rule whose title matches an existing one (case-insensitive)
becomes evidence. Disabling reads rule-outcomes.jsonl (record_outcome.py); with no harvest block
the script still applies the lifecycle and leaves the ledger alone.
"""
import argparse
import datetime as dt
import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
BLOCK = re.compile(r"```harvest-jsonl\n(.*?)```", re.S)
RULE_KEYS = ("class", "title", "check", "severity", "repos", "paths", "added", "removed", "mechanical")
VETO_DAYS = 7
EXPIRE_DAYS = 90
DISABLE_MIN_NEGATIVE = 3
REPOS = ("hr", "sis", "admin", "iam")


def load_jsonl(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def write_atomic(path, text):
    tmp = Path(f"{path}.tmp")
    tmp.write_text(text)
    tmp.replace(path)


def validate_rule(row):
    missing = [k for k in RULE_KEYS if k not in row]
    if missing:
        return f"missing {', '.join(missing)}"
    if row["severity"] not in ("P1", "P2", "P3"):
        return f"bad severity {row['severity']}"
    if not set(row["repos"]) <= set(REPOS):
        return f"bad repos {row['repos']}"
    for key in ("added", "removed", "when"):
        if row.get(key):
            try:
                re.compile(row[key])
            except re.error as exc:
                return f"bad {key} regex: {exc}"
    if row["mechanical"] and not (row.get("added") or row.get("removed")):
        return "mechanical rule without a regex"
    return None


def distinct_prs(rule):
    return len(set(rule.get("evidence", [])))


def age_days(date_text, today):
    if not date_text:
        return 0
    return (today - dt.date.fromisoformat(date_text)).days


def outcome_counts(path, today):
    """Per rule: (positive, negative) over the last EXPIRE_DAYS, latest row per finding."""
    if not Path(path).exists():
        return {}
    latest = {}
    for row in load_jsonl(path):
        if age_days(row.get("date"), today) > EXPIRE_DAYS:
            continue
        key = (row["repo"], row["ref"], row["rule"], row["file"], row.get("quote", ""))
        latest[key] = row
    counts = {}
    for row in latest.values():
        pos, neg = counts.get(row["rule"], (0, 0))
        if row["result"] in ("kept", "fixed"):
            pos += 1
        else:
            neg += 1
        counts[row["rule"]] = (pos, neg)
    return counts


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("log")
    parser.add_argument("--rules", default=str(HERE / "rules.jsonl"))
    parser.add_argument("--ledger", default=str(HERE / "harvest-ledger.json"))
    parser.add_argument("--outcomes", default=str(HERE / "rule-outcomes.jsonl"))
    parser.add_argument("--human", default=str(HERE / "human-findings.jsonl"))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    blocks = BLOCK.findall(Path(args.log).read_text())
    if not blocks:
        print(f"no harvest-jsonl block in {args.log}; ledger not moved")
    rows = [json.loads(line) for line in blocks[-1].splitlines() if line.strip()] if blocks else []

    rules = load_jsonl(args.rules)
    ledger = json.loads(Path(args.ledger).read_text())
    by_id = {r["id"]: r for r in rules}
    by_title = {r["title"].strip().lower(): r for r in rules}
    next_id = max((int(r["id"][1:]) for r in rules), default=0) + 1
    today = dt.date.today()
    report = []
    humans = load_jsonl(args.human) if Path(args.human).exists() else []
    human_keys = {(h["repo"], str(h["pr"]), (h.get("claim") or "")[:80]) for h in humans}
    new_humans = []

    for row in rows:
        kind = row.get("type")
        if kind == "rule":
            error = validate_rule(row)
            if error:
                report.append(f"skipped rule '{row.get('title')}': {error}")
                continue
            existing = by_title.get(row["title"].strip().lower())
            if existing:
                row = {"type": "evidence", "id": existing["id"], "evidence": row.get("evidence", [])}
                kind = "evidence"
            else:
                rule = {"id": f"R{next_id:03d}", **{k: row[k] for k in RULE_KEYS}, "when": row.get("when"),
                        "status": "candidate", "evidence": sorted(set(row.get("evidence", []))),
                        "source": "harvest", "created": today.isoformat(), "updated": today.isoformat()}
                next_id += 1
                rules.append(rule)
                by_id[rule["id"]] = rule
                by_title[rule["title"].strip().lower()] = rule
                report.append(f"added {rule['id']} candidate: {rule['title']}")
                continue
        if kind == "evidence":
            rule = by_id.get(row.get("id"))
            if not rule:
                report.append(f"skipped evidence for unknown id {row.get('id')}")
                continue
            new = sorted(set(row.get("evidence", [])) - set(rule["evidence"]))
            if new:
                rule["evidence"] = sorted(set(rule["evidence"]) | set(new))
                rule["updated"] = today.isoformat()
                report.append(f"evidence {rule['id']} += {', '.join(new)}")
        elif kind == "human":
            if row.get("repo") not in REPOS or not row.get("pr") or not row.get("claim"):
                report.append(f"skipped human row {row}")
                continue
            key = (row["repo"], str(row["pr"]), row["claim"][:80])
            if key not in human_keys:
                human_keys.add(key)
                keep = ("repo", "pr", "branch", "file", "line", "location", "claim")
                new_humans.append({**{k: row.get(k) for k in keep}, "source": "harvest", "date": today.isoformat()})
        elif kind == "ledger":
            repo, through = row.get("repo"), row.get("through")
            if repo not in REPOS or not through:
                report.append(f"skipped ledger row {row}")
            elif row.get("complete"):
                ledger[repo] = through
                report.append(f"ledger {repo} -> {through}")
            else:
                report.append(f"ledger {repo} held at {ledger.get(repo)} (harvest incomplete)")

    counts = outcome_counts(args.outcomes, today)
    for rule in rules:
        pos, neg = counts.get(rule["id"], (0, 0))
        if rule["status"] != "disabled" and neg >= DISABLE_MIN_NEGATIVE and neg > pos:
            rule["status"] = "disabled"
            rule["disabled_reason"] = f"{neg} dropped or rejected vs {pos} kept or fixed by {today.isoformat()}"
            report.append(f"disabled {rule['id']} ({rule['disabled_reason']})")
            continue
        if rule["status"] == "candidate":
            if distinct_prs(rule) >= 2 and age_days(rule.get("created"), today) >= VETO_DAYS:
                rule["status"] = "active"
                report.append(f"promoted {rule['id']} to active ({distinct_prs(rule)} PRs)")
            elif age_days(rule.get("updated") or rule.get("created"), today) >= EXPIRE_DAYS:
                rule["status"] = "disabled"
                report.append(f"expired {rule['id']} (no new evidence in {EXPIRE_DAYS} days)")

    if new_humans:
        report.append(f"human findings += {len(new_humans)}")
    print("\n".join(report) or "nothing to apply")
    if args.dry_run:
        print("dry run: nothing written")
        return
    write_atomic(args.rules, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rules))
    write_atomic(args.ledger, json.dumps(ledger, indent=1) + "\n")
    if new_humans:
        with open(args.human, "a", encoding="utf-8") as fh:
            fh.write("".join(json.dumps(h, ensure_ascii=False) + "\n" for h in new_humans))


if __name__ == "__main__":
    main()
