# Security gate

Runs on every pull request, on the main branch, and before a deploy where this repository has a
deploy workflow. It fails when the code has a **new** problem of these kinds:

| Check | Finds | Blocks on |
|---|---|---|
| Code (Semgrep) | remote code execution, SQL and command injection, unsafe HTML, calls to an address the visitor chose, weak crypto | severity error, or a warning the rule is fairly sure of |
| Secrets (gitleaks) | keys and tokens in the files of this commit, not in older history | any, except sample `curl` commands |
| Packages (npm audit) | known holes in packages that ship | critical |

Lower findings are counted, not blocking. A check that could not run blocks too, and every run must
find the holes planted in `selftest/`, so a broken scanner cannot pass.

It reads code. It does not test the running site, and it can't judge who may see what (broken access
control), so the Claude review and a person still matter. Objective-C is only checked for secrets.

## When it blocks

1. Fix the code. The report names the file, the line and the rule.
2. If the finding is wrong or can wait, add it to `accepted.json` in the same pull request, so the
   reviewer sees it:

   ```json
   "<id from the report>": { "rule": "...", "where": "...", "reason": "why this is safe, or who fixes it and when" }
   ```

`nosemgrep` comments are ignored on purpose: `accepted.json` is the only list.
A new critical hole in a package can block a deploy whose code did not change. Update the package, or
accept it with a reason.

`accepted.json` started with what was in the code on the day the gate was added. An entry there means
"known", not "safe". Entries that no longer match are named in the report; remove them.
