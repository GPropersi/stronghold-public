# CI mode: `/pr-review-fixer --ci <repo-dir>:<branch> --plan <repo>/<plan-name>`

One pass over one PR: find why its checks fail or why it conflicts, fix it, push through `/git-push`, write one result record, stop. Steps 1-7 of `SKILL.md` (comments, the `/loop` monitor, the Log Reader, the Investigator) do not run here. Only the watcher (or the user) watches CI and counts rounds; this session never does. `<repo>` is the Plans bucket, `<plan-name>` the plan's basename (both from `--plan`), `<default-branch>` the repo's **Default branch** seam key.

## Hard rules

- **No wakeup, no loop, no second round.** Never `ScheduleWakeup`, `/loop`, `CronCreate` or a Monitor that watches CI, never wait for a rerun or a new CI run to finish, never start a second fix round. After the record (or the stop) the session ends. The only wait allowed is for free local memory (step 5), and it uses `wait-for.sh` or a Monitor until-loop on `wt-capacity`.
- **Never pass CI by skipping, deleting, loosening or re-timing a test.** No `skip`/`xfail`/`only` markers, weaker or removed assertions, removed cases, longer timeouts without measurements, narrowed or removed CI steps. A test changes only as step 4 allows.
- **The only way code leaves this checkout is `/git-push <repo-dir>:<branch> --no-record --plan <repo>/<plan-name>`** (Skill tool). Never `git push`, the bot push script, a force flag, `rebase`, an amend of pushed commits. Never merge, approve or enable auto-merge, never edit the PR's title or body.
- **This skill judges no UI and captures nothing.** The nested `/git-push` owns the UI judgment (`~/code/.claude/ui-change-check.md`), the screenshots (its Step 9b) and sending them (its Step 11); you only read their result from its final report. A fix that adds UI is pushed, never held for a question.
- **Silence is never consent.** A dismissed or unanswered question pushes nothing.

## 1. Arguments and authority (before anything else)

Both arguments are required; if either is missing or malformed, print the usage line and stop (nothing else runs). Then run, as its own Bash call:

```
~/code/.claude/scripts/stage-chain.sh policy <repo>/<plan-name>
```

Decide from the exit code and stderr only; on a timeout, signal or other error run it once more first:

- **Exit 0 with one JSON object whose `stage` is `pr-review-fixer`:** `chain-launched`. Keys count only when exactly `true`: `push_ci_fixes` (any push of a CI fix or a catch-up merge) and `resolve_conflicts` (a merge with conflicts to resolve). `<round>` is the JSON's `round` (an integer; anything else means authority is lost).
- **Exit 1 with no output at all** (ignore the Bash tool's own "Exit code 1" notice): `typed`. The user typed `--ci` themselves, so no chain grants or withdraws anything: the same diagnosis and fixes run, every question is asked in the session, nothing is held back by a policy key, the record uses `<round>` 0, and a rerun is done at most once in the run. Without a chain the record is harmless.
- **Anything else** (exit 1 with a `stage-chain:` line on stderr, which means a chain session whose authority is withdrawn or unreadable; exit 0 for another stage or without a usable `round`; any other exit code; invalid JSON; a missing script): `lost`. **Authority is lost: change nothing.** No fix, no merge, no rerun, no push. Write the record below with the reason "chain authority withdrawn", print one line saying nothing was changed, and stop. Leave the worktree exactly as it is (never reset or clean it). So that the watcher can match the record, first look the PR number up read-only (`GH_TOKEN=$(<Token-generator>) gh pr list --head <branch> --state open --json number`, never `gh pr view <branch>`, which returns a closed or merged PR when the branch has no open one) and pass `--pr <PR>`; leave `--pr` out when that lookup fails or lists no open PR. A typed run in a session that has no session id, or one an earlier chain still owns, reads as `lost` too: say so and ask the user to retry in a fresh session.

**Allowed actions, decided now.** A `chain-launched` session may edit, merge, rerun or push only when `push_ci_fixes` is exactly `true`, and resolves a conflict only when `resolve_conflicts` is also exactly `true`. Otherwise change nothing, write `needs-user` ("the chain does not allow CI fixes" or "does not allow conflict resolution"), and stop. A `typed` run has no such limit. Every later `policy` re-run below must still be `chain-launched` with the needed key exactly `true`, or `typed`.

Run the same `policy` command again immediately before any rerun of a job (step 6) and before invoking the nested push (step 7); a result other than `chain-launched` or `typed` there means `lost` from that point: stop, push and rerun nothing more. The nested `/git-push` checks again before its own push. If authority is lost after the nested push already landed, the push stands: write its `pr-opened` record as step 8 says, then stop.

## 2. Set up

1. `~/code/.claude/scripts/wt-resolve.sh <repo-dir> --branch <branch> --assert` gives the worktree; `kind=none` or a mismatch means stop and report (never check out, switch or create a branch). Do the work from a standalone `cd` into it, with the WORKTREE DISCIPLINE block of `~/code/.claude/worktree-discipline.md` in any subagent prompt.
2. Plan folder: `find ~/code/plans/<repo>/open ~/code/plans/<repo>/completed -maxdepth 2 -name <plan-name>.md` (open wins). Its folder is `<plan-dir>`. No plan means stop (a record cannot be written either).
3. PR number: `GH_TOKEN=$(<Token-generator>) gh pr view <branch> --json number,state`. Not OPEN: write `needs-user` ("the PR is not open") and stop. When a row of `<plan-dir>/split/split-manifest.md` has this `branch` but its `PR#` is not this PR, write `needs-user` ("the split manifest and the open PR disagree about this part") with `--pr <PR>` and stop: the record could not be bound to the part.
4. State: `~/code/.claude/scripts/pr-state.sh <repo-dir> <PR> --json` (output to `/tmp/claude/prfix-<PR>.json`, then Read). Exit codes 0, 1, 3 and 5 are answers; anything else, or empty output, means write `blocked` ("PR state unreadable") and stop. Keep `head` as `<diagnosed-head>`, plus `merge_state`, `failed[]`, `ci_finished`, `behind`. Also read the PR's base: `GH_TOKEN=$(<Token-generator>) gh pr view <PR> --json baseRefName` is `<base>` (the default branch, or another part's branch in a stacked split).
5. The checkout must be the PR head: `git fetch origin <branch>`; if `git rev-parse HEAD` differs from `head`, fast-forward only (`git merge --ff-only origin/<branch>`). A dirty tracked tree, commits that are not on the PR, or a divergence means write `blocked` and stop (never reset or force). When the branch is a part branch (a row of `<plan-dir>/split/split-manifest.md` has this `branch`), the work is the same; `/git-push` applies its part-branch rule.

## 3. Find the causes (all of them, before editing anything)

A cause exists when: `merge_state` is `DIRTY` (conflicts; do not wait for checks), or `failed[]` is not empty (required or optional alike, at this exact head), or `behind` is true with no failure (catch up only). With none of these (the PR changed since the watcher looked, or checks are still running), change nothing and write the **nothing-to-fix** record of step 8 (reason "nothing to fix at <short head>: no failed check, no conflict, not behind; the PR changed or checks are running"), then stop. That record sends a chain back to watching the PR; it is only for this case with the PR head still `<diagnosed-head>` (a head that moved is an ordinary `needs-user`, step 5/6/7).

For every failed check read the log summary (as its own Bash call): `.claude/scripts/gh-log-fetch.sh --summary run view <RUN_ID> --repo <Repo-slug> --log-failed` (RUN_ID from `GH_TOKEN=$(<Token-generator>) gh run list --branch <branch> --json databaseId,headSha,conclusion,name`, matching `<diagnosed-head>`), plus its failure artifacts for a UI job. Then follow `~/code/CLAUDE.md` → "Test Failures: Investigate, Don't Dismiss" for each failure (read the test, check the branch's and the default branch's recent changes, trace the path, compare a passing test, isolated reruns), and name a specific root cause. Group failures that share a cause; several different causes are all handled in this run, in one push.

## 4. Act by cause

| Cause | What to do |
|---|---|
| **Outdated test** | Update it only when the plan or a commit on the branch shows the new behavior is intended; name that evidence in the commit message. No such evidence: ask (step 5). |
| **Clash with newer code on the default branch, or `DIRTY`, or only `behind`** | Needs `resolve_conflicts` (a conflict) or `push_ci_fixes` (no conflict) when chain-launched. `git fetch origin <base>`, then `git merge origin/<base>` (`<base>` is the PR's base from step 2.4, normally `<default-branch>`; never rebase, never force). Resolve conflicts keeping the intent of both sides; finish with `/git-commit` (git's default merge message). Run the affected suites, then fix what the merge broke. When the two changes truly disagree about what the software should do, ask (step 5); never choose for the user. |
| **Flaky test** | Fix the race (an explicit readiness wait, a deterministic interaction; never a padded timeout as a first resort), and prove it by rerunning in isolation 2-3 times (the same isolated reruns are the proof that a failure is a flake at all; without them it is a real bug). In a split (the branch is a manifest part other than `HP`): do not edit the test; append an entry to `<plan-dir>/split/flakes.md` (Write/Edit; test id, part and run id, symptom, evidence, suspected race) so the `HP` part fixes it (never twice for the same test and run), and rerun the failed job (step 6). On the `HP` part itself the race is fixed here. |
| **Real bug** | Fix it and add a test that fails before the fix and passes after. |
| **Runner or network failure** (no code or test line implicated: lost connection, cancelled runner, registry timeout) | Rerun the failed jobs once (step 6), with the log line as evidence in the record's reason. |

**One rerun per head, for every rerun (runner failure or split flake).** Do not rerun again, and write `needs-user` instead, when you already reran once in this run, or when any earlier fixer record for this PR is a rerun-only record at `<diagnosed-head>` (look through the records of `~/code/.claude/scripts/stage-result.sh check <repo>/<plan-name> --stage pr-review-fixer --json` and the result files for this plan: `evidence.pr` is this PR, `rerun_of` is set, `head` is `<diagnosed-head>`), even if a later `needs-user` record followed it.

When one push is already needed for another cause, it re-runs every job, so skip the rerun and still log a split flake. A rerun is the whole round only when every cause is a runner/network failure or a split flake.

After each fix attempt run the affected suites (`SKILL.md` Step 4a's mapping and its capacity gate; only `wait-for.sh`/Monitor waits, never a wakeup). **Three failed tries at one cause** (the suites still fail after three different fixes) mean: push nothing, write `needs-user` naming the check and what each try changed.

## 5. When to ask

Ask instead of fixing when the fix would: change behavior the plan does not describe; choose between two reasonable behaviors; change a public API, stored data or a migration beyond the plan; touch auth, permissions or secrets; delete, skip or loosen a test, or raise a timeout without measurements; or change CI workflows, required checks or a dependency. Diagnose every cause first, then ask once, before editing and before any push, with `AskUserQuestion`; the question stands alone in plain language (what is failing in the software's terms, what the choices would change for the user, a recommendation first), because the user does not read plans. After the answers, fix everything in one push. A declined, dismissed or unanswered question pushes nothing (not even the fixable causes, which would hide the question): write `needs-user` with the question in one line. A chain-launched session whose `policy` no longer grants `push_ci_fixes` (or `resolve_conflicts` for a conflict) is `lost` for that action: write `needs-user`, change nothing.

**Zero capacity:** read `make -C ~/code wt-capacity REPO=<repo-dir>` (output to `/tmp/claude/wt-capacity-<repo-dir>.txt`, Read, delete) before the first suite. `suites_ceiling` 0 and `capacity_wait` exactly `true`: never ask and never stop; poll the same command with `wait-for.sh` or a Monitor until-loop until it is above 0, re-running `policy` (step 1's rule) at every timeout of the wait and stopping as `lost` when it fails, then continue. A question to the user is asked once; after it returns, re-run `policy` before acting on the answer. Any other case (typed, key not `true`) asks with `AskUserQuestion` as `SKILL.md` Step 4a does.

## 6. Rerun-only round (no commit, no push)

Run `policy` again (step 1's rule), and re-read `pr-state.sh --json`: if `head` is no longer `<diagnosed-head>`, rerun nothing and write `needs-user` ("the branch changed; nothing was rerun"). Then rerun each failed run: `GH_TOKEN=$(<Token-generator>) gh run rerun <RUN_ID> --failed --repo <Repo-slug>` with cwd inside the sub-repo, never waiting for the result. `<run-ids>` is the failed run ids in ascending order joined by commas, no spaces. Next ask whether the record may skip the UI fields: `~/code/.claude/scripts/stage-result.sh rerun-basis <repo>/<plan-name> --pr <PR>`. Exit 0 (`exempt`): pass no UI fields. Any other exit (1 `needs-ui`, 6 unreadable, 2 usage or a crash): judge the PR's complete diff against `<default-branch>` with `~/code/.claude/ui-change-check.md` (read-only sonnet subagent; missing or malformed answer is `unsure`) and pass `--ui-change`, `--ui-reason` and `--screenshots`: `captured` only when images newer than the head commit exist under `<plan-dir>/screenshots/`, `not-ui` for `no`, otherwise `missing:no push this round, nothing recaptured`.

## 7. Push (the only path)

For a fix or a merge: commit with `/git-commit` (one commit per cause; messages name the failing check and, for an outdated test, the evidence). Run `policy` again (step 1's rule), re-read `pr-state.sh --json`: if `head` is no longer `<diagnosed-head>`, push nothing and write `needs-user` ("the branch changed while I was fixing it: the PR head is now <short sha>; nothing was pushed"). Then invoke `/git-push <repo-dir>:<branch> --no-record --plan <repo>/<plan-name>` through the Skill tool. It runs its review and `push-gate.sh` for the exact commit and, for a UI change, captures and sends the screenshots as its last action; you never skip, shorten or answer for any of that, and you never ask whether to push a UI fix. Its final report names the PR number, `ui_change`, `ui_reason` and the screenshots status. Afterwards confirm with `pr-state.sh --json` that the PR `head` equals `git rev-parse HEAD`; if not, nothing was pushed (authority withdrawn, gate failed, push refused): write `needs-user` (or `blocked` for a gate or tool failure) with the reason from its report.

## 8. Record (after the push, as its own Bash call; the last thing before the final report)

`<signature>` is one line, at most 200 characters, built from the causes sorted by name so the same failures give the same text: `<check name> <first error line>` or `merge-conflict <conflicting file names>`; cut the text to fit, never include a token, password or key (write `<masked>`). Write the one that matches how the run ended. `--round` is `<round>` from step 1.

- Pushed a fix or a merge (UI fields copied from the nested `/git-push` final report):

  ```
  ~/code/.claude/scripts/stage-result.sh write --stage pr-review-fixer --result pr-opened --plan <repo>/<plan-name> --reason "<one line: what was fixed and pushed>" --pr <PR> --round <round> --signature "<signature>" --ui-change <yes|no|unsure> --ui-reason "<the nested /git-push's one-line reason>" --screenshots "<captured|not-ui|missing:reason>"
  ```

- Rerun-only round, `rerun-basis` exempt (no UI fields):

  ```
  ~/code/.claude/scripts/stage-result.sh write --stage pr-review-fixer --result pr-opened --plan <repo>/<plan-name> --reason "<one line: the log line showing a runner or network failure, or the logged split flake>" --pr <PR> --round <round> --rerun-of <run-ids> --signature "<signature>"
  ```

- Rerun-only round, not exempt (add the UI fields judged in step 6):

  ```
  ~/code/.claude/scripts/stage-result.sh write --stage pr-review-fixer --result pr-opened --plan <repo>/<plan-name> --reason "<one line: the log line showing a runner or network failure, or the logged split flake>" --pr <PR> --round <round> --rerun-of <run-ids> --signature "<signature>" --ui-change <yes|no|unsure> --ui-reason "<one line from the judgment>" --screenshots "<captured|not-ui|missing:reason>"
  ```

- Nothing to fix (step 3 found no cause; the PR head is still the one you diagnosed). The writer checks the PR is open and its head is this checkout's head; a claim that fails is downgraded to `blocked`:

  ```
  ~/code/.claude/scripts/stage-result.sh write --stage pr-review-fixer --result needs-user --outcome nothing-to-fix --plan <repo>/<plan-name> --reason "<one line: nothing to fix at <short head>, the PR changed or checks are running>" --pr <PR> --round <round>
  ```

- A decision is open, a question was declined, three tries failed, a second runner failure, the head moved, or authority was withdrawn:

  ```
  ~/code/.claude/scripts/stage-result.sh write --stage pr-review-fixer --result needs-user --plan <repo>/<plan-name> --reason "<one line, plain language: what the user must decide or do>" --pr <PR> --round <round> --signature "<signature>"
  ```

- Could not proceed (checkout broken, PR state unreadable, gate or tool failure):

  ```
  ~/code/.claude/scripts/stage-result.sh write --stage pr-review-fixer --result blocked --plan <repo>/<plan-name> --reason "<one line: what stopped the run>" --pr <PR> --round <round> --signature "<signature>"
  ```

Who can clear a stop: `~/code/.claude/stage-stopping.md` (never end by telling the user a command Claude may run). The fixer has no `--repair` id; add `--clears user` to a `needs-user` or `blocked` record that only the user can clear (a decision, sign-in, secret, hardware, protected file or permission denial), and write no `--clears` for anything else.

Leave out `--pr`, `--round` or `--signature` only when not yet known (an early stop). When a split flake was logged in `flakes.md` and no nested push ran, sync it before the record, as two separate Bash calls: `cd ~/code`, then `.claude/scripts/stronghold-sync.sh "plans(<repo>): ci fixer flake log for <branch>"` (no `dangerouslyDisableSandbox`).

Exit 0 = written. Exit 7 = written but downgraded to `blocked` because a claim failed (for example a PR head that is not the recorded head, a gate result that is not pass, or UI fields missing): relay the reason printed on stderr in one line. Any other non-zero exit (2, 4, 6) = no record exists: report `result record not written (exit N): <stderr line>` in one line. A failed or missing write never fails, retries or changes this skill's own work, and no record means a chain stops, never that it continues. The absence of a record means a chain stops.

## 8b. Red main form: `--ci --main-run <run-id> <repo-dir> --plan <repo>/<plan-name>`

The stage chain launches this form when a plan's merge commit on the default branch has a push run that failed, failed again after one rerun, and the chain's main watch owes a fix. There is no PR to fix: the failure is on the default branch itself. Steps 1 (authority), 3 (causes, for the run `<run-id>`: `.claude/scripts/gh-log-fetch.sh --summary run view <run-id> --repo <Repo-slug> --log-failed`), 4 (act by cause), 5 (when to ask) and 7 (the push) apply unchanged; the differences are:

- **Worktree (an exception to "never check out, switch or create a branch").** Step 2.1 does not apply. Create the worktree with `make -C ~/code wt-new REPO=<repo-dir> BRANCH=fix/main-ci-<run-id>` (as its own Bash call; it branches from the current default branch) and work only from a standalone `cd` into it. This is the one place this skill creates a branch, and only through that target.
- **Push.** `/git-push <repo-dir>:fix/main-ci-<run-id> --no-record --plan <repo>/<plan-name>` opens a new PR for the fix (its Step 7 create path). The PR number comes from its final report. No rerun round (step 6) runs here: the chain already reran the failed run once.
- **Record.** After the push and the PR exist, write the record with `--main-run`. The writer checks that the PR belongs to `fix/main-ci-<run-id>`, is open, and that its head has a passing push gate; a claim that fails is downgraded to `blocked`. The machine accepts it only when `--main-run` equals the run it launched this fixer for:

  ```
  ~/code/.claude/scripts/stage-result.sh write --stage pr-review-fixer --result pr-opened --plan <repo>/<plan-name> --reason "<one line: what was fixed>" --pr <PR> --round <round> --main-run <run-id> --signature "<signature>"
  ```

  A `needs-user` or `blocked` record in this form also carries `--main-run <run-id>`; any of them (and `nothing-to-fix`) ends the watch as "fixer ended without a PR". A second fixer is never started for the same commit: `make chain-resume` on a chain in `main-watch` is refused as nothing to resume, and an ended watch never leads to another fixer.
- **Worktree removal.** After the push, the PR and the record all succeeded, remove the worktree with `make -C ~/code wt-rm REPO=<repo-dir> BRANCH=fix/main-ci-<run-id>`. On any other ending (a stop, a refusal, a lost authority, a failed record) keep it. A refused removal is left as it is, never forced.

## 9. Final report

One short paragraph in plain language: what failed, what you did, what was pushed or rerun, and the PR URL. When the UI judgment is `yes` or `unsure`: name `ui_change`, `ui_reason`, the screenshots status and the `<plan-dir>/screenshots/` folder (the nested `/git-push` sent the images; if it printed that `SendUserFile` was unavailable, say so and give the folder). Do not start another round, schedule anything or print a next command to run.
