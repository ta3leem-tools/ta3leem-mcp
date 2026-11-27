#!/usr/bin/env python3
"""Human recall: of the defects a human reviewer raised, how many did /pr-review raise first?

    human_recall.py [--human FILE] [--root /var/www/html/sad] [--json] [--list missed|dropped|unsure]
    human_recall.py --judge sis#1694 "<claim start>" caught|dropped|missed [--ours <outcome id>]

Reads human-findings.jsonl (one human review point per line, written by ingest_harvest.py from the
harvest's `human` rows) and every `<root>/ums-v2-*/.claude/agent-memory/pr-review/outcomes.jsonl`.
A human row needs `repo` and `pr`; `branch` is looked up from the PR's merge commit in the local
clone when absent. For each row, the outcome rows of the same branch decide:
  caught       a reported finding is on the same file, line within 10
  dropped      only a dropped finding matches: the review saw it and verification threw it away
  missed       the branch was reviewed and no finding shares a file or a code name with it
  unsure       no file on the human row, and our findings share a code name with it; `--list unsure`
               prints the candidates and `--judge` records the call in human-judgments.jsonl
  not_reviewed no outcome row for the branch, so the human row says nothing about our recall
A judgment overrides the computed verdict. Recall = caught / (caught + dropped + missed); unsure
rows stay out of it. Read-only apart from --judge: runs git log only.
"""
import argparse
import json
import re
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_DIRS = {"hr": "ums-v2-hr", "sis": "ums-v2-sis", "admin": "ums-v2-admin", "iam": "ums-v2-iam"}
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{5,}")
COMMON = {"should", "before", "after", "missing", "column", "record", "records", "return", "returns",
          "string", "student", "students", "employee", "employees", "because", "without", "permission",
          "existing", "change", "changes", "public", "function", "private", "protected", "global", "filter"}
LINE_NEAR = 10


def git(repo, *args):
    out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    return out.stdout if out.returncode == 0 else ""


def branch_of(root, repo_short, pr, cache):
    key = (repo_short, str(pr))
    if key not in cache:
        repo = Path(root) / REPO_DIRS.get(repo_short, repo_short)
        msg = git(repo, "log", "--all", "--merges", "--format=%s", "--fixed-strings", f"--grep=(#{pr})")
        m = re.search(r"\(#%s\) from (\S+) into" % re.escape(str(pr)), msg)
        cache[key] = m.group(1) if m else None
    return cache[key]


def names(text):
    return {n.lower() for n in NAME.findall(text or "")} - COMMON


def matches(human, row):
    if human.get("file"):
        if not (row.get("file") or "").endswith(human["file"]) and not human["file"].endswith(row.get("file") or "\0"):
            return None
        if human.get("line") and row.get("line"):
            return "exact" if abs(int(human["line"]) - int(row["line"])) <= LINE_NEAR else None
        return "exact"
    ours = names(row.get("claim")) | names(Path(row.get("file") or "").stem)
    theirs = names(human.get("claim")) | names(human.get("location"))
    return "fuzzy" if ours & theirs else None


def judge_key(repo, pr, claim):
    return f"{repo}#{pr}", " ".join((claim or "").split())[:60]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--human", default=str(HERE / "human-findings.jsonl"))
    parser.add_argument("--root", default="/var/www/html/sad")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--list", choices=("missed", "dropped", "unsure"))
    parser.add_argument("--judgments", default=str(HERE / "human-judgments.jsonl"))
    parser.add_argument("--judge", nargs=3, metavar=("REPO#PR", "CLAIM_START", "VERDICT"))
    parser.add_argument("--ours", default="")
    args = parser.parse_args()

    if args.judge:
        ref, claim, verdict = args.judge
        if verdict not in ("caught", "dropped", "missed"):
            parser.error("verdict must be caught, dropped or missed")
        with open(args.judgments, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ref": ref, "claim": " ".join(claim.split())[:60], "verdict": verdict,
                                 "ours": args.ours}, ensure_ascii=False) + "\n")
        print(f"judged {ref} {verdict}")
        return
    judged_map = {}
    if Path(args.judgments).exists():
        for raw in Path(args.judgments).read_text().splitlines():
            if raw.strip():
                j = json.loads(raw)
                judged_map[(j["ref"], j["claim"])] = j

    by_branch = {}
    for log in sorted(Path(args.root).glob("ums-v2-*/.claude/agent-memory/pr-review/outcomes.jsonl")):
        for raw in log.read_text().splitlines():
            if raw.strip():
                row = json.loads(raw)
                by_branch.setdefault(row.get("branch"), []).append(row)

    humans = [json.loads(x) for x in Path(args.human).read_text().splitlines() if x.strip()] \
        if Path(args.human).exists() else []
    cache, rows = {}, []
    for h in humans:
        branch = h.get("branch") or branch_of(args.root, h["repo"], h["pr"], cache)
        ours = by_branch.get(branch, []) if branch else []
        verdict, how, ids = "not_reviewed", None, []
        ref, claim_key = judge_key(h["repo"], h["pr"], h.get("claim"))
        if ours:
            hits = [(r, matches(h, r)) for r in ours]
            hits = [(r, m) for r, m in hits if m]
            kept = [(r, m) for r, m in hits if r["outcome"] != "dropped"]
            if hits and hits[0][1] == "fuzzy":
                verdict, how, ids = "unsure", "fuzzy", [r["id"] for r, _ in hits]
            elif kept:
                verdict, how, ids = "caught", "exact", [r["id"] for r, _ in kept]
            elif hits:
                verdict, how, ids = "dropped", "exact", [r["id"] for r, _ in hits]
            else:
                verdict = "missed"
            if (ref, claim_key) in judged_map:
                j = judged_map[(ref, claim_key)]
                verdict, how, ids = j["verdict"], "judged", [j["ours"]] if j.get("ours") else []
        rows.append({"repo": h["repo"], "pr": h["pr"], "branch": branch, "claim": h.get("claim"),
                     "verdict": verdict, "match": how, "ours": ids})

    judged = [r for r in rows if r["verdict"] in ("caught", "dropped", "missed")]
    count = {v: sum(r["verdict"] == v for r in rows) for v in ("caught", "dropped", "missed", "unsure", "not_reviewed")}
    if args.list:
        for r in rows:
            if r["verdict"] == args.list:
                print(f"{r['repo']}#{r['pr']} {r['verdict']} {r['ours'] or ''} {r['claim']}")
        return
    summary = {
        "human_findings": len(rows),
        **count,
        "judged_by_hand": sum(r["match"] == "judged" for r in rows),
        "human_recall": round(count["caught"] / len(judged), 3) if judged else None,
        "reviewed_prs": sorted({f"{r['repo']}#{r['pr']}" for r in judged}),
    }
    print(json.dumps(rows if args.json else summary, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
