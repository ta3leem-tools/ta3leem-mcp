#!/usr/bin/env python3
"""Trigger recall: does each rule fire on the PRs that are its evidence?

    recall.py [--rules FILE] [--root /var/www/html/sad] [--json]
    recall.py --resolution [--outcomes FILE] [--root /var/www/html/sad] [--json]

For every `<repo>#<pr>` in a rule's evidence, find the PR's merge commit in the local clone
(`git log --all --merges --grep "(#<pr>)"`), diff its first parent against the PR head
(`M^1...M^2`) and run the matcher on that diff. A rule that stays silent on its own evidence has
paths or regexes that are too tight. Read-only; a PR not merged locally is reported as missing.

The diff is the merged version of the PR, after review fixes, so a mechanical regex can miss a line
the author already removed; those rows are reported as `fixed-before-merge?` rather than misses.

--resolution is the outcome side: for every `kept` or `fixed` learned-rule finding in
rule-outcomes.jsonl, find the merge of its branch (`from <branch> into`) or PR (`(#<n>)`) and check
whether the quoted line is still in the merged file. Gone (or the file deleted) is resolved, still
there is unresolved, no merge yet is pending. A finding recorded without a quote is unjudged.
"""
import argparse
import json
import re
import subprocess
from pathlib import Path

from match_rules import RULES_FILE, changed_lines, evaluate, in_scope, path_matches

REPO_DIRS = {"hr": "ums-v2-hr", "sis": "ums-v2-sis", "admin": "ums-v2-admin", "iam": "ums-v2-iam"}


def git(repo, *args):
    out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    return out.stdout if out.returncode == 0 else ""


def merge_commit(repo, pr):
    shas = git(repo, "log", "--all", "--merges", "--format=%H", f"--grep=(#{pr})", "--fixed-strings").split()
    return shas[-1] if shas else None


def merge_for_ref(repo, ref):
    if ref.startswith("pr-") and ref[3:].isdigit():
        return merge_commit(repo, ref[3:])
    shas = git(repo, "log", "--all", "--merges", "--format=%H", f"--grep=from {ref} into", "--fixed-strings").split()
    return shas[-1] if shas else None


def resolution(outcomes, root):
    latest = {}
    for raw in Path(outcomes).read_text().splitlines() if Path(outcomes).exists() else []:
        if raw.strip():
            row = json.loads(raw)
            latest[(row["repo"], row["ref"], row["rule"], row["file"], row.get("quote", ""))] = row
    rows = []
    for row in latest.values():
        if row["result"] not in ("kept", "fixed"):
            continue
        repo = Path(root) / REPO_DIRS.get(row["repo"], row["repo"])
        sha = merge_for_ref(repo, row["ref"]) if repo.is_dir() else None
        if not row.get("quote"):
            verdict = "unjudged"
        elif not sha:
            verdict = "pending"
        else:
            merged = git(repo, "show", f"{sha}:{row['file']}")
            present = any(line.strip() == row["quote"] for line in merged.splitlines())
            verdict = "unresolved" if present else "resolved"
        rows.append({"rule": row["rule"], "repo": row["repo"], "ref": row["ref"], "file": row["file"],
                     "merge": sha[:10] if sha else None, "verdict": verdict})
    judged = [r for r in rows if r["verdict"] in ("resolved", "unresolved")]
    resolved = sum(r["verdict"] == "resolved" for r in judged)
    per_rule = {}
    for r in judged:
        done, total = per_rule.get(r["rule"], (0, 0))
        per_rule[r["rule"]] = (done + (r["verdict"] == "resolved"), total + 1)
    summary = {
        "findings": len(rows),
        "judged": len(judged),
        "resolution_rate": round(resolved / len(judged), 3) if judged else None,
        "per_rule": {k: f"{d}/{t}" for k, (d, t) in sorted(per_rule.items())},
        "pending": sum(r["verdict"] == "pending" for r in rows),
        "unjudged": sum(r["verdict"] == "unjudged" for r in rows),
    }
    return rows, summary


def load_all_rules(path):
    rules = []
    for raw in Path(path).read_text().splitlines():
        if not raw.strip():
            continue
        rule = json.loads(raw)
        if rule["status"] == "disabled":
            continue
        for key in ("added", "removed", "when"):
            if rule.get(key):
                rule[f"_{key}"] = re.compile(rule[key])
        rules.append(rule)
    return rules


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--rules", default=str(RULES_FILE))
    parser.add_argument("--root", default="/var/www/html/sad")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--resolution", action="store_true")
    parser.add_argument("--outcomes", default=str(Path(RULES_FILE).parent / "rule-outcomes.jsonl"))
    args = parser.parse_args()

    if args.resolution:
        rows, summary = resolution(args.outcomes, args.root)
        print(json.dumps(rows if args.json else summary, indent=1))
        return

    rules = load_all_rules(args.rules)
    cache = {}
    rows = []
    for rule in rules:
        for ref in rule.get("evidence", []):
            repo_short, _, pr = ref.partition("#")
            repo = Path(args.root) / REPO_DIRS.get(repo_short, repo_short)
            if (repo_short, pr) not in cache:
                sha = merge_commit(repo, pr) if repo.is_dir() else None
                patch = git(repo, "diff", "--no-color", f"{sha}^1...{sha}^2") if sha else ""
                cache[(repo_short, pr)] = (sha, [r for r in changed_lines(patch) if in_scope(r[0])])
            sha, lines = cache[(repo_short, pr)]
            if not sha:
                verdict = "missing"
            else:
                hits, checklist = evaluate([rule], lines)
                if hits or checklist:
                    verdict = "fires"
                elif rule.get("mechanical") and any(path_matches(rule, r[0]) for r in lines):
                    verdict = "fixed-before-merge?"
                else:
                    verdict = "silent"
            rows.append({"rule": rule["id"], "status": rule["status"], "evidence": ref,
                         "merge": sha[:10] if sha else None, "verdict": verdict})

    counted = [r for r in rows if r["verdict"] != "missing"]
    fired = sum(r["verdict"] == "fires" for r in counted)
    summary = {
        "evidence_rows": len(rows),
        "merged_locally": len(counted),
        "fires": fired,
        "trigger_recall": round(fired / len(counted), 3) if counted else None,
        "silent": [f"{r['rule']} on {r['evidence']}" for r in rows if r["verdict"] == "silent"],
        "fixed_before_merge": [f"{r['rule']} on {r['evidence']}" for r in rows if r["verdict"] == "fixed-before-merge?"],
        "missing": sorted({r["evidence"] for r in rows if r["verdict"] == "missing"}),
    }
    print(json.dumps(rows if args.json else summary, indent=1))


if __name__ == "__main__":
    main()
