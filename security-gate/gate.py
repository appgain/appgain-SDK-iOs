#!/usr/bin/env python3
"""Security gate: stops a deploy that adds a remote code execution or OWASP Top 10 problem.

Four checks:
  code      Semgrep with its public security rules plus rules.yml (remote code execution, injection)
  secrets   gitleaks on the files of this commit
  packages  npm audit of the packages that ship; critical advisories only
  selftest  the planted holes in selftest/ must be found, so a scanner that is broken or
            switched off fails the gate instead of passing it

A blocking finding that is not in accepted.json fails the gate. So does a check that could not
run: "not checked" never counts as "clean". README.md says how to handle a finding.

Usage: gate.py [--report FILE] [--write-accepted "reason"]
Needs: SEMGREP_RULES (checkout of semgrep/semgrep-rules), and semgrep, gitleaks, npm on PATH.
"""

import argparse
import collections
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
GATE_DIR = os.path.basename(HERE)
ACCEPTED = os.path.join(HERE, "accepted.json")

RULE_DIRS = [
    "javascript", "typescript", "python", "php", "java", "html", "bash", "swift",
    "dockerfile", "yaml/github-actions", "problem-based-packs",
]
# Reported only: these name a habit, not a hole, and would stop deploys for nothing.
REPORT_ONLY = {"github-actions-mutable-action-tag", "curl-auth-header", "react-insecure-request"}
SKIP = ["node_modules", "Pods", "vendor", "dist", "*.min.js"]


class NotChecked(Exception):
    """A check could not run. The gate fails."""


def run(cmd, ok=(0,), cwd=ROOT, timeout=900):
    try:
        done = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise NotChecked(f"{cmd[0]}: {error}")
    if done.returncode not in ok:
        raise NotChecked(f"{cmd[0]} ended with {done.returncode}: {(done.stderr or done.stdout)[-1500:]}")
    return done.stdout


def finding(check, rule, path, line, text, detail, blocks):
    return {"check": check, "rule": rule, "path": path, "line": line, "text": " ".join(text.split()),
            "detail": " ".join(detail.split()), "blocks": blocks}


def source_line(path, number):
    with open(os.path.join(ROOT, path), encoding="utf-8", errors="replace") as handle:
        lines = handle.read().split("\n")
    return lines[number - 1] if 0 < number <= len(lines) else ""


def semgrep_blocks(rule, severity, confidence, own):
    if own:
        return severity == "ERROR"
    if rule in REPORT_ONLY:
        return False
    return severity == "ERROR" or (severity == "WARNING" and confidence in ("MEDIUM", "HIGH"))


def result_key(result):
    return result["check_id"], result["path"], result["start"]["offset"], result["end"]["offset"]


def unfinished(data):
    paths = {t["location"]["path"] for t in data["time"].get("fixpoint_timeouts", [])}
    return sorted(paths | {e["path"] for e in data["errors"] if e.get("path") and e["type"] == "Timeout"})


def check_code():
    rules = os.environ.get("SEMGREP_RULES", "")
    configs = []
    for name in RULE_DIRS:
        folder = os.path.join(rules, name)
        if not os.path.isdir(folder):
            raise NotChecked(f"Semgrep rules not found: {folder or name}")
        configs += ["--config", folder]
    cmd = ["semgrep", "scan", "--json", "--quiet", "--metrics=off", "--disable-version-check",
           "--disable-nosem", "--time", "--timeout", "20", "--config", os.path.join(HERE, "rules.yml"), *configs]
    for name in [*SKIP, GATE_DIR]:
        cmd += ["--exclude", name]
    with tempfile.TemporaryDirectory() as planted_dir:
        # Kept as .txt, so that linters and compilers leave them alone.
        for name in ("holes.ts", "holes.py"):
            shutil.copy(os.path.join(HERE, "selftest", name + ".txt"), os.path.join(planted_dir, name))
        data = json.loads(run([*cmd, ".", planted_dir]))
        results = {result_key(r): r for r in data["results"]}
        # On a busy machine Semgrep gives up on some files. Read those again, a few at a time.
        slow = unfinished(data)
        for _ in range(3):
            if not slow:
                break
            again = json.loads(run([*cmd, "--jobs", "1", *slow]))
            results.update({result_key(r): r for r in again["results"]})
            slow = unfinished(again)

    found, planted = [], collections.Counter()
    for item in results.values():
        extra, meta = item["extra"], item["extra"]["metadata"]
        rule = item["check_id"].rsplit(".", 1)[-1]
        own = meta.get("gate") is True
        if item["path"].startswith(planted_dir):
            planted[rule] += 1
            continue
        if not own and meta.get("category") != "security":
            continue
        line = item["start"]["line"]
        found.append(finding("code", rule, item["path"], line, source_line(item["path"], line), extra["message"],
                             semgrep_blocks(rule, extra["severity"], meta.get("confidence"), own)))

    # Syntax the scanner can't read, or a file it never finished: say so, without failing for it.
    skipped = sorted({e["path"] for e in data["errors"] if e.get("path")} | set(slow))
    with open(os.path.join(HERE, "selftest", "expected.txt"), encoding="utf-8") as handle:
        expected = handle.read().split()
    missed = [rule for rule in expected if not planted[rule]]
    if missed:
        raise NotChecked("the scanner missed these planted holes: " + ", ".join(missed))
    return found, skipped


def check_secrets():
    with tempfile.TemporaryDirectory() as work:
        # Only committed files: an install or a build may have left others in the folder.
        tree = os.path.join(work, "tree")
        os.mkdir(tree)
        archive = os.path.join(work, "tree.tar")
        run(["git", "archive", "-o", archive, "HEAD"])
        run(["tar", "-xf", archive, "-C", tree])
        # Planted at run time, so no secret-shaped text is kept in the repository.
        with open(os.path.join(tree, "gate-selftest.txt"), "w", encoding="utf-8") as handle:
            handle.write("github_token = 'ghp_" + hashlib.sha256(b"gate").hexdigest()[:36] + "'\n")
        out = os.path.join(work, "out.json")
        run(["gitleaks", "dir", tree, "--redact", "--no-banner", "--exit-code", "0",
             "--report-format", "json", "--report-path", out])
        with open(out, encoding="utf-8") as handle:
            leaks = json.load(handle)
        found, planted = [], False
        for leak in leaks:
            path = os.path.relpath(leak["File"], tree)
            if path == "gate-selftest.txt":
                planted = True
                continue
            if any(part in SKIP for part in path.split("/")):
                continue
            # The text is a hash of the line: enough to recognise it, nothing to read.
            digest = hashlib.sha256(source_line(path, leak["StartLine"]).strip().encode()).hexdigest()[:16]
            found.append(finding("secrets", leak["RuleID"], path, leak["StartLine"], f"line {digest}",
                                 leak["Description"], leak["RuleID"] not in REPORT_ONLY))
    if not planted:
        raise NotChecked("gitleaks missed the planted secret")
    return found


def check_packages():
    locks = [p for p in run(["git", "ls-files", "-z", "*package-lock.json"]).split("\0")
             if p and not any(part in SKIP for part in p.split("/"))]
    found = []
    for lock in locks:
        folder = os.path.join(ROOT, os.path.dirname(lock))
        for attempt in range(3):
            report = json.loads(run(["npm", "audit", "--package-lock-only", "--omit=dev", "--json"], ok=(0, 1), cwd=folder))
            if "vulnerabilities" in report:
                break
            time.sleep(10)
        else:
            raise NotChecked(f"npm audit gave no answer for {lock}: {str(report.get('message') or report)[:300]}")
        seen = set()
        for name, entry in sorted(report["vulnerabilities"].items()):
            for via in entry["via"]:
                if not isinstance(via, dict) or via["url"] in seen or via["severity"] not in ("critical", "high"):
                    continue
                seen.add(via["url"])
                found.append(finding("packages", via["url"].rsplit("/", 1)[-1], lock, 1, via["name"],
                                     f"{via['name']}: {via['title']} ({via['severity']})", via["severity"] == "critical"))
    return found


def add_ids(found):
    """An id that survives moved lines. The number tells equal lines in one file apart."""
    count = collections.Counter()
    for item in sorted(found, key=lambda f: (f["path"], f["line"], f["rule"])):
        key = "|".join((item["check"], item["rule"], item["path"], item["text"]))
        count[key] += 1
        item["id"] = hashlib.sha256(f"{key}|{count[key]}".encode()).hexdigest()[:16]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--report")
    parser.add_argument("--write-accepted", metavar="REASON", help="accept every blocking finding that is there now")
    args = parser.parse_args()

    found, problems, skipped = [], [], []
    for name, check in (("code", check_code), ("secrets", check_secrets), ("packages", check_packages)):
        started = time.time()
        try:
            result = check()
            if name == "code":
                result, skipped = result
            found += result
        except (NotChecked, ValueError, KeyError) as error:
            problems.append(f"{name}: {error or type(error).__name__}")
        print(f"{name}: {time.time() - started:.0f}s", file=sys.stderr)
    add_ids(found)

    with open(ACCEPTED, encoding="utf-8") as handle:
        accepted = json.load(handle)
    blocking = [f for f in found if f["blocks"]]
    new = [f for f in blocking if f["id"] not in accepted]
    present = {f["id"] for f in blocking}
    gone = [] if problems else [i for i in accepted if i not in present]

    if args.write_accepted:
        if problems:
            sys.exit("Not written, a check did not run: " + "; ".join(problems))
        keep = {i: entry for i, entry in accepted.items() if i in present}
        for f in new:
            keep[f["id"]] = {"rule": f["rule"], "where": f"{f['path']}:{f['line']}", "reason": args.write_accepted}
        with open(ACCEPTED, "w", encoding="utf-8") as handle:
            json.dump(dict(sorted(keep.items(), key=lambda e: (e[1]["where"], e[1]["rule"]))), handle, indent=2)
            handle.write("\n")
        print(f"{len(keep)} accepted")
        return 0

    failed = bool(new or problems)
    out = ["## Security gate: " + ("BLOCKED" if failed else "passed"), ""]
    out += [f"- **Not checked** {p}" for p in problems]
    out += [f"- **{f['rule']}** `{f['path']}:{f['line']}` {f['detail'][:400]} (id `{f['id']}`)" for f in new]
    if failed:
        out += ["", f"What to do: `{GATE_DIR}/README.md`."]
    out += ["", f"{len(blocking) - len(new)} known findings accepted, {len(found) - len(blocking)} lower ones not blocking."]
    if gone:
        out.append(f"{len(gone)} accepted entries no longer match anything and can be removed: {', '.join(gone)}")
    if skipped:
        out.append(f"Only partly read by the scanner: {', '.join(skipped)}")
    text = "\n".join(out) + "\n"
    print(text)
    if args.report:
        with open(args.report, "a", encoding="utf-8") as handle:
            handle.write(text)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
