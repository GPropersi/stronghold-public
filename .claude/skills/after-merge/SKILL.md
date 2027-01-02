---
name: after-merge
description: Do a merged plan's leftover after-merge checks (the unticked `(manual, post-merge)` boxes) itself where it safely can, tick each with a dated result, comment once on the merged PR, and hand what only the user can do back as ONE needs-user record. Launched by the stage chain after a plan's PR (or its last split part) merges, or by hand. Argument is `<repo>/<plan> --pr <N> [--answered] [--master <repo>/<master> --step <N>]`.
argument-hint: <repo>/<plan> --pr <N> [--answered] [--master <repo>/<master> --step <N>]
---

# After-Merge Checks

Runs after a plan's pull request has merged. The plan still has unticked after-merge boxes (`(manual, post-merge)`): checks that could only be done once the change was on the default branch. Do every one you safely can, tick each with a dated result, and hand the rest to the user in ONE message. This skill never merges, deploys, pushes or opens a PR, never fixes anything, and never edits the plan except through `plan-mark.sh`.

## Input

`<repo>/<plan> --pr <N> [--answered] [--master <repo>/<master> --step <N>]`:

- `<repo>/<plan>` is the plan (the `Plans bucket` value and the plan basename); it may already sit in `completed/`.
- `--pr <N>` is the merged PR (the plan's PR, or the split's last part). The PR comment goes on it and the record's `evidence.pr` must equal it.
- `--answered` is added only by the chain after the user ran `make chain-resume`. Without it you never take anyone's word (see "Resumed run").
- `--master <repo>/<master> --step <N>` is added by the chain when the plan is a step of a master: the master's bucket and topic, and the master step whose `**Sub-plan:**` link names this plan. Without it, take the master from the plan's `**Master plan:**` backref and the step from the master's `**Sub-plan:**` link.

**Refuse when `--pr` is missing or not a number:** run no checks, touch nothing, and write the `blocked` record below with the reason `no PR number given`.

Read the plan's after-merge boxes with a read-only call, never by guessing:

```
~/code/.claude/scripts/plan-mark.sh <repo>/<plan-name> after-merge-list
```

It prints one line per unticked box: the id (`<step>:<n>` or `stray:<n>`), a tab, and the text. The id is the `<box_id>` that `after-merge-done` takes below. No output with exit 0 means nothing is left: go to "All done" (its record still needs the `<checked-sha>` from step 1 of the checkout). Any other exit means the plan could not be read: write the `blocked` record with that error. The text says what to check.

## Resolving repo-specific values (read the seam first)

Read the sub-repo's `CLAUDE.md` `## Claude Config` section (the `Plans bucket`, `Default branch` and `Commands` keys). The repo directory is the sub-repo whose `Plans bucket` is `<repo>` (`~/code` itself for `stronghold`).

## Checkout (a throwaway worktree on the default branch)

From `~/code`, as separate Bash calls:

1. `git -C ~/code/<repo-dir> fetch origin <Default branch>`; the sha of `origin/<Default branch>` is `<checked-sha>` (the record's `checked_at`). `<checkout-branch>` is `after-merge/<plan-name>-<first 8 characters of checked-sha>`: `wt-rm` keeps the local branch and `wt-new` reuses an existing one without looking at `FROM`, so a name without the sha would check an earlier run's old code.
2. `make wt-ls REPO=<repo-dir>`. A killed, context-exhausted or lost run never reaches the cleanup below, so if a worktree whose branch is `after-merge/<plan-name>-` plus 8 hex characters is left over, run `make wt-rm REPO=<repo-dir> BRANCH=<that branch>` on it first. The branch is local only and never pushed, so discarding the worktree loses nothing.
3. `make wt-new REPO=<repo-dir> BRANCH=<checkout-branch> FROM=<checked-sha>`, then `git -C <worktree> rev-parse HEAD`: it must print `<checked-sha>`. If it does not, check nothing and write the `blocked` record. This works when the plan's own branch and worktree are gone and for a plan in `completed/`. Low memory: `~/code/.claude/scripts/wait-capacity.sh <repo-dir>`, then retry.
4. At the end, on EVERY path that made a checkout (done, asked, blocked; a refusal makes none), `make wt-rm REPO=<repo-dir> BRANCH=<checkout-branch>`. It stops what runs inside the checkout first; a refusal (exit 1 or 4) is reported in one line and never forced or retried by hand.

A repo with no worktree support: run read-only checks in the primary clone only (no stack, no edits) and ask for the rest.

## What you may do yourself

- A scripted browser (Playwright MCP), closed right after each use.
- The Android emulator, strictly per `misc/android-emulator.md`: the `make emu-start` gate is never lowered or forced (no `--force`), the host is quiet first, `make emu-stop` runs right after, and no account steps are taken.
- The repo's local stack with fake or seed data.
- Read-only HTTP GETs of a deployed endpoint.

**Try before you ask.** The word "manual" in a box is not a reason to hand it over: plans often mark checks manual that you can do. For every box, run what it asks with the means above (start the local stack, seed the state, force the failure with a mocked response, emulate touch, use the repo's test harness). Ask the user only for an item on the list below, and say in the question which entry applies and what you tried.

**Screen readers never block.** Check the automated half (roles, names, what the live regions contain and how often their text changes) and tick the box on that, ending the result with `screen reader not listened to (optional)`. Never ask the user to listen with one. If the automated half fails, that is a failed check.

**Phone checks** (touch, layout) run in Playwright touch emulation first, then the Android emulator. Whether the soft keyboard appears can only be seen in the Android emulator: touch emulation never shows one. Only a check that is specific to iOS or to real hardware counts as a real device.

## What you never do (always ask the user)

- Anything involving secrets, keys or tokens.
- Real devices, when emulation cannot answer the check.
- Deploys, and anything that changes production.
- Decisions that are the user's to make.
- Account sign-ins.

## Each finished item

Tick it with the verb (it adds the date):

```
~/code/.claude/scripts/plan-mark.sh <repo>/<plan-name> after-merge-done <box_id> --expect "<text prefix>" --result "<one line: what you checked and what you saw>"
```

Screenshots go under the plan topic's `screenshots/after-merge-<YYYY-MM-DD>/` (PNG files are gitignored); name the folder in the result.

Post ONE comment per run on PR `<N>` with `gh-bot.sh pr comment`, with the cwd inside the sub-repo (`cd ~/code/<repo-dir>` as its own Bash call), listing each item and its result. The comment holds no secrets, hostnames, IPs, emails, tokens or personal data (the repos are public).

## A failed check

Report it with its evidence, write the `blocked` record below, and stop. Never write a fix, a branch or a PR.

## Items left for the user

When boxes remain that you cannot do, write ONE `needs-user` record. Its `question` is plain language with exact copyable steps for each remaining item, and ends with the two answers, which are the only two answer commands (there is no third):

```
make chain-resume PLAN=<repo>/<plan-name>    (I did them: check again)
make chain-leave PLAN=<repo>/<plan-name>     (leave the rest)
```

The question is read in the record and in `make chain-show`; the chain's own notice generates the two commands itself. Never `AskUserQuestion`, and never wait in the session: write the record and end.

## Resumed run (after `make chain-resume`)

Treat the user as having answered ONLY when your prompt carries `--answered`. An earlier record of the plan alone never counts: a first launch, an earlier `blocked` run, a cancelled chain restarted by `make chain-after-merge`, or an old stale record must not turn into trust.

With `--answered`:

1. Read the newest after-merge record through `~/code/.claude/scripts/stage-result.sh check <repo>/<plan-name> --stage after-merge --json`. A non-zero exit with status `stale` still prints the JSON: read it anyway (only `missing` or `malformed` has no record, and then no word is taken). The JSON carries `record.evidence.question` and `record.evidence.left_items` even when the status is `stale` (a box was ticked since); use the record's text either way.
2. Re-check every remaining item that you can check yourself and tick it with your own dated result. An item that still fails stays open and is asked again in the new `needs-user` question (or `blocked` when a check fails).
3. For an item only the user can observe (a test on the user's phone, a real device, a secret, a deploy, a sign-in), take the user's word, and ONLY for an item the newest `needs-user` after-merge record of this plan listed (that record's `left_items` equals the boxes it left, and its question names each). Tick it without re-verifying: `plan-mark.sh <repo>/<plan-name> after-merge-done <box_id> --expect "<text prefix>" --result "confirmed by you"`; the verb stamps the date (` — checked <date>: confirmed by you`).
4. If there is no such `needs-user` record, or the newest record is `blocked`, no word is taken for any item: check what you can and ask for the rest.

## Recording a deploy you proved (master steps only)

After the boxes are checked, if the plan is a step of a master (the `--master`/`--step` arguments, or the plan's `**Master plan:**` backref) and a check this run passed proves the deploy (a deploy or rollout box ticked with a dated passing result from the real deploy job or the live version), record the step as deployed so the user is not asked for it. Each call is its own Bash call:

1. `~/code/.claude/scripts/plan-lifecycle.sh reconcile <repo-dir> <master-topic> --merged`. `<repo-dir>` is the master's repo directory (`stronghold` for the stronghold bucket), as the masters pass passes it. The mark is refused (exit 7) while the step does not read merged, so reconcile first.
2. `make plan-step-status PLAN=<bucket>/<master> STEP=<N> TO=deployed`, once. `<N>` is the master step whose `**Sub-plan:**` link names this plan.

Say so in the PR comment and in the record. A failed reconcile or a refused mark (already deployed, step not merged) is noted in one line and never fails the stage. Mark `deployed` only with a passing deploy proof from this run, and never mark `live-checked`. When these calls changed a plan file, sync with `.claude/scripts/stronghold-sync.sh "<message>"` on every outcome path (all done, needs-user and blocked), not only "All done".

## All done

When no unticked after-merge box remains, the last `after-merge-done` call (or `after-merge-leave`) also flips a `finished: false` plan to `finished: true`, so nothing else edits the plan frontmatter or Status. Then sync (the same call the other skills end with), then write the `ready` record:

```
.claude/scripts/stronghold-sync.sh "plans(<repo>): after-merge <plan-name>"
```

Run it from `~/code` with no sandbox-override flag (it is declared in `sandbox.excludedCommands`, so it runs unsandboxed for the push by itself).

## Result Record (after the sync)

The record is written after the sync and after the last `after-merge-done` call, so it covers the final boxes. Run it as its own Bash call, with `<repo>` the `Plans bucket` value, `<plan-name>` the plan basename, `<N>` the merged PR and `<sha>` the full 40-hex `<checked-sha>` from the checkout:

All items done:

```
~/code/.claude/scripts/stage-result.sh write --stage after-merge --result ready --plan <repo>/<plan-name> --pr <N> --checked-at <sha>
```

Items left for the user (`<left>` is the number of unticked after-merge boxes, `<done>` how many you ticked this run; `--open-items` equals `<left>`; `--question` is the consolidated ask above):

```
~/code/.claude/scripts/stage-result.sh write --stage after-merge --result needs-user --plan <repo>/<plan-name> --pr <N> --checked-at <sha> --reason "<one line: how many items wait for the user>" --question "<text>" --done-items <done> --left-items <left> --open-items <left>
```

A check failed, or the run cannot continue (the `--pr` and `--checked-at` flags are optional on `blocked`; `--reason` is always required):

```
~/code/.claude/scripts/stage-result.sh write --stage after-merge --result blocked --plan <repo>/<plan-name> --reason "<failed check, one line>" --pr <N> --checked-at <sha>
```

The refusal for a missing or non-numeric `--pr` (nothing checked, no checkout made):

```
~/code/.claude/scripts/stage-result.sh write --stage after-merge --result blocked --plan <repo>/<plan-name> --reason "no PR number given"
```

Who can clear a stop: `~/code/.claude/stage-stopping.md` (never end by telling the user a command Claude may run). This stage has no `--repair` id; add `--clears user` to a `needs-user` or `blocked` record only the user can clear (a decision, sign-in, secret, hardware, protected file or permission denial).

Exit 0 = written. Exit 7 = written but downgraded to `blocked` because a claim failed: relay the reason printed on stderr in one line. Any other non-zero exit (2, 4, 6) = no record exists: report `result record not written (exit N): <stderr line>` in one line. A failed or missing write never fails, retries or changes this skill's own work, and no record means a chain stops, never that it continues.

The absence of a record means a chain stops. Run the cleanup (`make wt-rm`) before the record, so that every path ends with the worktree removed.

## Final report

Print one short message: how many items were checked and ticked, how many are left for the user (with the two answer commands), or the failed check and its evidence.
