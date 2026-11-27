#!/usr/bin/env python3
"""Match the shared review rules against a branch diff, for /pr-review Step 2 check 13.

    match_rules.py [--repo DIR] [--base dev] [--rules FILE] [--head REF]
    match_rules.py --repo-name sis --patch A.patch [--patch B.patch]   (no git at all)

Read-only: runs git diff, git ls-files and git rev-parse only, never anything that moves a ref.
With --patch it runs no git and reads the given diff files, for repos whose review forbids git.
Prints one JSON object:
  hits       mechanical rules whose regex matched an added or removed line (file, line, text)
  checklist  non-mechanical rules whose paths match a SCOPE file (and whose `when` regex, if set,
             matches an added or removed line there); the main session checks them
Rules with status "disabled" and rules for another repo are skipped.
"""
import argparse
import fnmatch
import json
import re
import subprocess
import sys
from pathlib import Path

RULES_FILE = Path(__file__).resolve().parent / "rules.jsonl"
REPO_NAMES = {"ums-v2-hr": "hr", "ums-v2-sis": "sis", "ums-v2-admin": "admin", "ums-v2-iam": "iam"}
SKIP_PREFIXES = ("vendor/", "node_modules/", "public/build/", ".claude/", "storage/")
CODE_SUFFIXES = (".php",)
HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def git(repo, *args):
    out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if out.returncode != 0:
        sys.exit(f"git {' '.join(args)} failed: {out.stderr.strip()}")
    return out.stdout


def load_rules(path, repo_short):
    rules = []
    for n, raw in enumerate(Path(path).read_text().splitlines(), 1):
        if not raw.strip():
            continue
        rule = json.loads(raw)
        if rule["status"] == "disabled":
            continue
        if repo_short not in rule["repos"]:
            continue
        for key in ("added", "removed", "when"):
            if rule.get(key):
                rule[f"_{key}"] = re.compile(rule[key])
        rules.append(rule)
    return rules


def changed_lines(patch):
    """Yield (path, sign, line_no, text) for every added or removed line in a unified diff."""
    path = None
    old = new = 0
    in_header = False
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            in_header, path = True, None
            continue
        if in_header and line.startswith("--- "):
            path = None if line[4:] == "/dev/null" else line[6:]
            continue
        if in_header and line.startswith("+++ "):
            if line[4:] != "/dev/null":
                path = line[6:]
            continue
        match = HUNK.match(line)
        if match:
            in_header = False
            old, new = int(match.group(1)), int(match.group(2))
            continue
        if in_header:
            continue
        if path is None or not line or line[0] not in "+- ":
            continue
        if line[0] == "+":
            yield path, "+", new, line[1:]
            new += 1
        elif line[0] == "-":
            yield path, "-", old, line[1:]
            old += 1
        else:
            old += 1
            new += 1


def untracked_lines(repo, files):
    for name in files:
        try:
            text = (Path(repo) / name).read_text(errors="replace")
        except OSError:
            continue
        for n, line in enumerate(text.splitlines(), 1):
            yield name, "+", n, line


def in_scope(path):
    return not path.startswith(SKIP_PREFIXES)


def path_matches(rule, path):
    globs = rule.get("paths") or []
    if not globs:
        return path.endswith(CODE_SUFFIXES)
    return any(fnmatch.fnmatch(path, g) for g in globs)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", default=".")
    parser.add_argument("--base", default="dev")
    parser.add_argument("--rules", default=str(RULES_FILE))
    parser.add_argument("--head", help="diff base...REF only (a branch or commit), ignoring the working tree")
    parser.add_argument("--patch", action="append", help="read this unified diff instead of running git (repeatable)")
    parser.add_argument("--repo-name", choices=sorted(REPO_NAMES.values()), help="repo short name, required with --patch")
    args = parser.parse_args()

    if args.patch:
        if not args.repo_name:
            sys.exit("--patch needs --repo-name")
        repo, repo_short = None, args.repo_name
        untracked = []
        patch = "".join(Path(p).read_text(errors="replace") for p in args.patch)
    else:
        repo = Path(git(args.repo, "rev-parse", "--show-toplevel").strip())
        repo_short = REPO_NAMES.get(repo.name, repo.name)
    rules = load_rules(args.rules, repo_short)

    if args.patch:
        pass
    elif args.head:
        untracked = []
        patch = git(repo, "diff", "--no-color", f"{args.base}...{args.head}")
    else:
        untracked = [f for f in git(repo, "ls-files", "--others", "--exclude-standard").splitlines() if in_scope(f)]
        patch = git(repo, "diff", "--no-color", f"{args.base}...HEAD") + git(repo, "diff", "--no-color", "HEAD")
    lines = [row for row in changed_lines(patch) if in_scope(row[0])]
    lines += list(untracked_lines(repo, untracked))
    scope = sorted({row[0] for row in lines})
    hits, checklist = evaluate(rules, lines)

    print(json.dumps({
        "repo": repo_short,
        "base": args.base,
        "rules_loaded": len(rules),
        "scope_files": len(scope),
        "hits": hits,
        "checklist": checklist,
    }, indent=1))


def evaluate(rules, lines):
    """Return (hits, checklist) for rules over (path, sign, line_no, text) changed lines."""
    scope = sorted({row[0] for row in lines})
    hits, checklist = [], []
    for rule in rules:
        files = [p for p in scope if path_matches(rule, p)]
        if not files:
            continue
        base = {k: rule[k] for k in ("id", "title", "severity", "status", "check")}
        if rule.get("mechanical"):
            for path, sign, num, text in lines:
                regex = rule.get("_added") if sign == "+" else rule.get("_removed")
                if regex and path in files and regex.search(text):
                    hits.append({**base, "file": path, "line": num, "sign": sign, "text": text.strip()[:200]})
        else:
            when = rule.get("_when")
            if when:
                files = sorted({p for p, _, _, text in lines if p in files and when.search(text)})
            if files:
                checklist.append({**base, "files": files})
    return hits, checklist


if __name__ == "__main__":
    main()
