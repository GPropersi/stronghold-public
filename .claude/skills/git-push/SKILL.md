---
name: git-push
description: Review unpushed code on the current branch with 5 parallel subagents, auto-fix mechanical findings via /run-review, ask about design decisions, re-review, then push and create or update the GitHub PR. Use to push, review-and-push, or create a PR. Optional argument is `<branch>` or `<repo-dir>:<branch>`.
---

# Git Push with Multi-Agent Review

Review all code not yet on the remote branch, then push if approved or output findings.

## Config resolution (read the working repo's `## Claude Config`)

This skill is repo-agnostic. It reads every repo-specific value from the working repo's `## Claude Config`
section (schema in `~/code/CLAUDE.md`). Throughout this file, these placeholders resolve to
seam keys:

- `<default-branch>` = the repo's **Default branch** (protected branch; e.g. `main`).
- `<repo>` = the value of the working repo's `Plans bucket` seam key (the directory under `~/code/plans/`).
- `<repo-dir>` = the working repo's directory name (the basename of its primary clone under `~/code`); the value passed to the scripts and used in `~/code/<repo-dir>` paths.
- `<Repo slug>` = the repo's **Repo slug** as `<owner>/<repo>`.
- `<token-generator>` = the repo's **Token generator** script path (used only via the `GH_TOKEN=$(...)` prefix).
- `<bot-push-script>` = the repo's **Bot push script**.

The project board, bot identity and PR reviewer seam keys are consumed by `pr-finish.sh` (Step 9).
Account-specific GraphQL IDs (project-board node, Status-field, "In progress" option, bot node) are **never
inlined** — `pr-finish.sh` resolves them at runtime by name. If a repo omits a seam key, degrade gracefully:
fall back to the ambient value and note the assumption rather than erroring.

## Branch Guard

**Precondition: you MUST be inside the working checkout of the SUB-REPO (`<worktree>`), not the stronghold.** Every command in this skill (`git diff`, `git branch --show-current`, `push-gate.sh`, the bot push) runs against the current working directory. The cwd (`$CLAUDE_PROJECT_DIR`) defaults to `~/code` (the stronghold, remote `OWNER/stronghold`), which sits on `main` *by design*; running git-push from there would review and push the stronghold's workflow files instead of your sub-repo code.

**Argument forms:** none, `<branch>`, or `<repo-dir>:<branch>` (e.g. `app-main:feat/soft-delete-trash-api`, the form `/run-plan` prints). A `<repo-dir>:` prefix names the working repo (the directory under `~/code`) regardless of session context; a `:` never appears in a git branch name, so the split is unambiguous. Any form may be followed by `--no-record` (only `/pr-review-fixer` passes it): Step 10b then writes no record and the final report carries the UI judgment instead. `/pr-review-fixer --ci` also passes `--plan <repo>/<plan-name>`: Step 1b (part branch of a split) and Steps 7d, 9 and 10b use it. Without `--plan` Step 1b is skipped and nothing here changes.

Resolve `<worktree>` **once** with `~/code/.claude/scripts/wt-resolve.sh <repo-dir> --branch <branch> [--assert]` (`<branch>` = the branch you were asked to push, else, with no argument, the branch of the sub-repo checkout you are already in via `git branch --show-current`; an empty result means detached HEAD, so STOP and report; the script's header documents the rules and it prints JSON with `kind`, `worktree_abs` and `problems`). Consequences: `kind=none` means the branch is checked out nowhere, so there is nothing to push from a worktree: STOP and report (a new worktree is `make wt-new REPO=<repo-dir> BRANCH=<branch>` from `~/code`, orchestrator only; `has no worktree support` means use the primary clone `~/code/<repo-dir>`); `kind=primary` means `<worktree>` is the primary clone; an `--assert` mismatch (the checkout is not on the branch you were asked to push) means STOP and report. Never check out, switch or invent a branch. Use bare `git ...` instead of `git -C ~/code/<repo-dir> ...` when that path is already the cwd, because a redundant `-C` is blocked by a hook.

**Orchestrator-only cwd rule:** Steps 0, 7d, 8 and 9 (`push-gate.sh`, the bot push script and `pr-finish.sh`) run ONLY at orchestrator level, each after a standalone `cd` into `<worktree>` as its own Bash call (never compound `cd … && …`), never from a subagent: the review subagents, `/run-review` and the design-decision implementations stay subagents and never call them. If the orchestrator cannot set the cwd to the checkout, STOP and report. Every other git command can run as `git -C <worktree> …`, because Bash cwd does not persist between calls in subagents. If `git rev-parse --show-toplevel` resolves to `~/code` (equivalently, `git remote get-url origin` is the stronghold's `OWNER/stronghold`) and the checkout is the primary clone, you are in the stronghold's primary clone: STOP and target `<worktree>`. A stronghold CODE branch in its own worktree is the one stronghold case this skill handles (see "Stronghold mode" below); documents (`plans/`, `changelog/`, `misc/*.md`, root `*.md`) still go direct to `main` via `stronghold-sync.sh`.

Then check the current branch (now the sub-repo checkout's). This skill never runs `git checkout` or `git switch` to reach a branch:
1. If on the repo's **Default branch** (or another protected/`master` branch):
   - **Single documented exception** (~/code/.claude/worktree-discipline.md → Worktree Discipline part (3)): this is the one place a branch may be created from the current checkout, because `wt-new` bases on `origin/<default-branch>` and cannot carry already-committed local commits. It is confirm-gated and orchestrator-only (never a subagent).
   - Suggest a branch name based on the task context (e.g., `refactor/splash-validation`, `fix/login-error`)
   - Ask the user: "You're on `<default-branch>` with already-committed local commits. Want me to create and switch to `<suggested-branch>` from this HEAD?"
   - Do NOT proceed until the user confirms and the branch is created. With no already-committed local commits, there is nothing to push: STOP and point to Worktree Discipline (`make wt-new REPO=<repo-dir> BRANCH=<branch>` creates a worktree + branch).
2. If already on a feature branch: proceed normally

## Stronghold mode (plans bucket `stronghold`, branch `stronghold/<slug>`)

Entered when the working repo is the stronghold (`<repo-dir>` is `stronghold`, or the plan's `repo:` is `stronghold`) and `<worktree>` is a linked worktree under `~/code/.claude/worktrees/`. There is no PR and no remote branch: the branch lands on `main` through the gate and `stronghold-land.sh`. Every step below that is not named here runs as written, with the full 5-reviewer panel.

- **Orchestrator rule.** The gate and land calls run at orchestrator level after a standalone `cd` into `<worktree>`, never from a subagent, and always as `~/code/.claude/scripts/stronghold-gate.sh` and `~/code/.claude/scripts/stronghold-land.sh` (the live copies).
- **Step 0 is** `git fetch origin main`, then `git merge --no-edit origin/main` in `<worktree>`, then `stronghold-gate.sh precheck <branch>` (exit 0 proceeds; exit 5 goes to "Scan finding in unpushed history" below; any other exit is a STOP with a `needs-user` record).
- **Scan finding in unpushed history (exit 5 from `precheck`, from the gate run, or in a moved-main round).** `stronghold-gate.sh` prints one `<commit12>:<path>:<line>: <message>` per finding. Never answer it with an allowlist entry, path glob or weaker scan. A commit already pushed (reachable from `origin/<branch>` or any remote ref): `needs-user` as for any other stop. Otherwise repair it without asking:
  1. A fixture or obvious placeholder: rebuild it at run time (a prefix plus a generated tail), re-review (Step 7c) as for any code change, and commit the fix.
  2. A value that may be real: remove it the same way and never push it. Send exactly ONE message (`stage-chain-alert.sh`, or the chain's own alert route when the run is chained; read which exists) naming the file and the pattern kind only, never the value, and saying the key should be replaced.
  3. Run `~/code/.claude/scripts/history-repair.sh <worktree> --base origin/main`. It backs up the branch (`refs/backup/history-repair/<branch>/<epoch>`, local only), squashes the unpushed commits onto their merge-base with the same tree and rescans. It prints `HEAD <sha> backup <ref>` on success, then re-run the review check (`review-check`) and the gate on the new HEAD. Any nonzero exit of `history-repair.sh` (3 refused, 4 failed and restored, 5 a finding still present) is a STOP with a `needs-user` record that names the backup ref when one was written.
  4. After the branch lands, run `~/code/.claude/scripts/history-repair.sh <worktree> --drop-backup <branch>`.
  Write the proof for a false positive into the changelog line (what was removed and why it is no secret).
- **Moved-main rounds (at most 3 per run).** `review-record` runs right after the last clean review, on the reviewed HEAD, **before any fetch or merge**. When `origin/main` moved after the review, merge it again; `stronghold-gate.sh review-check <branch>` exit 0 keeps the review (patch id unchanged), otherwise re-review (Step 7c) and `stronghold-gate.sh review-record <branch> --review <file>` again. When the merge already happened without a record, or `review-check` exits 3, re-review the current HEAD without asking; never edit the reviewed-HEAD by hand to a commit the reviewers did not see. A moved main where `review-check` exits 0 does not count toward the 3 rounds, with its own bound of 20 per run so it cannot loop forever. A merge conflict in Step 0 or in a round is resolved in the worktree, keeping the intent of both sides, then re-reviewed as `review-check` requires and re-gated, within the 3 rounds; ask (`AskUserQuestion`) only when the two sides truly disagree about what the software should do, and a declined, dismissed or unanswered question writes `needs-user` with the question in one line and `--cause merge-conflict`. A resolution that does not pass, or a fourth "main moved", runs `git merge --abort` where a merge is open and writes `blocked --clears claude --repair rerun-stage` (never `needs-user`), so the chain starts a fresh run. **Merge first for a STALE branch:** merge `origin/main`, run `stronghold-gate.sh precheck <branch>` again, and only a branch still stale moves to `stronghold/<slug>-r<N>` (the recipe in Step 0's STALE path, with no question). Step 0 already merges before its precheck, and `stronghold-gate.sh` reports no STALE result today. Any other exit 1 or 3 STOPs with `needs-user`. Exit 4 is retried once.
- **Step 1 range is always `origin/main...HEAD`** (log `origin/main..HEAD`), never `origin/<branch>`. Steps 1b and 2d are skipped. Steps 2, 2c and 3-7c run as written.
- **Verdict block.** The push-review file always ends with the Contract's block, also when there are no findings (template below, filled with the reviewed `HEAD` sha, each line on its own line). `lib/stronghold_gate.py` parses it.
- **Re-review rule.** When a re-review is needed and no reviewer returned FAIL, all 5 reviewers run. Any commit after `review-record` other than a merge that `review-check` accepts is re-reviewed and recorded again before the gate.
- **Chain authority.** Step 7d's Chain check (`stage-chain.sh policy`) runs unchanged. A `chain-launched` run re-runs `policy` immediately before every `land` call. Anything but exit 0 with valid JSON means no `land`: run Step 10 (sync) and write Step 10b's `needs-user` record with the reason "chain authority withdrawn". Step 8's PR-state comparison is skipped.
- **Step 7d:** `stronghold-gate.sh review-record <branch> --review <file>` right after the last clean review, then `stronghold-gate.sh run <branch>` in the background (exit 75 retry, exit 90 STOP). A gate run that printed `gate: merged main, HEAD now <sha>` merged a moved `origin/main` itself before its suites: treat that sha as the gated head for the UI judgment comparison and for `land`. Merges the gate makes itself do not count toward the 3 moved-main rounds. Its exit 3 after such a merge (a conflict, or a review-check that no longer holds) is handled as in the moved-main rounds above; exit 5 is a scan finding, handled as above.
- **Step 7d-ii:** the same UI judgment and approval before landing. There is no PR, so PR and remote-branch lookups are skipped; `ui_approved_head` is reused.
- **Steps 7e and 9 are skipped.** Step 8 is `stronghold-land.sh land <branch> --plan <repo>/<plan>`, run in the background; it also closes the plan's issue (a failed close warns with the retry command and does not fail the landing). When main gained notes, `land` reruns the checks that read them through the queue before it pushes: exit 75 (a rerun check is queued): run `land` again and write nothing; exit 90 (too big alone under host memory pressure): STOP, as for the gate; killed for low memory: wait for capacity (the low-memory reap rule), then run `land` again; a failed rerun check is exit 3 as for any precondition. A chain run re-runs `policy` before each retry.
- **Chain-owned session refused by `land`.** When `land` exits 2 with the planless-chain-land refusal, or exits 1 with "policy denied for a chain session", this session is chain-owned and its authority is gone or never covered a bare land. Do not retry or work around it (no env tricks). Print the exact copyable `stronghold-land.sh land <branch> --plan <repo>/<plan>` command for the user to run in their own terminal (one with no chain session id), run Step 10 (sync), write Step 10b's `needs-user` record with that reason, and stop.
- **Steps 9b, 10, 10b and 11 run as written.** The `ready` record is written only after `land` exits 0, with `--landed-sha <the landed commit>` as evidence. The final report states the count of unticked after-merge boxes.

Verdict block template (the push-review file's last lines):

```
## Stronghold verdict
Verdict: CLEAN
Reviewed-HEAD: <40-char sha>
```

## Workflow

Every run ends by writing a result record at Step 10b, after the sync: each STOP below, the `**BLOCKED**` verdict and a user abort go to Step 10b to find out whether they get a record (the sync of Step 10 first where the step says so), and so do the "Split in a new session" choice of Step 7e, the UI stop of Step 7d-ii and a pushed PR. A chain's authority is read at Step 7d ("Chain check") and read again before a chain-launched split (7e) and before a chain-launched push (8); with no chain every step below asks and does exactly what it always did. A gate exit 75 (queued), an INTERRUPTED result or a low-memory reap relaunch is not an end: rerun, write nothing. A `**BLOCKED**` run still runs Step 10's sync before its record.

### 0. Squash-Merge Staleness Precheck (MANDATORY)

**This check is REQUIRED before any other step. Never skip it.**

**Find the plan and its split state first (no question).** Resolve the plan folder with `~/code/.claude/scripts/plan-folder.sh <repo-dir> <branch>` as its own Bash call, `match` only: use its `plan_dir` when `decision` is `match`, and never ask here (`ambiguous` and `no_match` leave Step 0 exactly as it is below, and Step 2 still asks as today). With a match, read `<plan-dir>/split/split-manifest.md` and list `<plan-dir>/split-void/` **before** deciding STALE or merging: the manifest's `merged` rows and the `split-void/` folder are what the two rules below read.

**Merge first when a split was partly merged or voided.** When `<plan-dir>/split-void/` exists or the manifest holds a `merged` row, run `git fetch origin <default-branch>` and `git merge --no-edit origin/<default-branch>` in the branch's worktree before the precheck, **whatever** `make merge-check` or the precheck would say, so the review, the gate and the UI judgment all cover the head that holds the merged parts. A conflict is resolved keeping the intent of both sides ("Merge conflicts" below). A stop from this merge (a conflict not resolved, or a merge that fails) writes Step 10b's record, since the plan is known: `blocked` for a failure, `needs-user` only for the declined question below; the "No record on these paths" list in Step 10b does not cover it.

**Merge conflicts (here, in Step 7e's check and after any moved `main`).** Resolve them keeping the intent of both sides, then go back through review, the gate and the UI judgment for the merged head. Ask (`AskUserQuestion`) **only** when the two sides truly disagree about what the software should do; a declined, dismissed or unanswered question writes `needs-user` with the question in one line. Run `git merge --abort` before a stop that leaves a merge open.

Run, alone and at orchestrator level (see the Branch Guard cwd rule), from the sub-repo checkout:

```bash
~/code/.claude/scripts/push-gate.sh --precheck <branch>
```

It fetches, detects commits already squash-merged into the default branch (by `git cherry` plus the merged-PR lookup), maps the changed paths onto the repo's `Push gate` rows, runs NO suites and writes NO result file, and prints one JSON report on stdout. A dirty working tree does NOT stop `--precheck` (only the full gate in Step 7d refuses one), so proceed to Step 1 whenever it exits 0. Read the exit code and the JSON, never judge staleness yourself:

- **Exit 0** (`stale.status` is `CLEAN`): proceed to Step 1.
- **Exit 3 with `STALE` and the manifest holds `merged` rows (also for a STALE reported by the gate in Step 7d): ask nothing.** Merge `origin/<default-branch>` into the branch first (already done above when `split-void/` exists or a row is `merged`) and run `push-gate.sh --precheck <branch>` again: `CLEAN` goes on with the **same branch name**. Only a branch still STALE after that merge runs the "Move to a fresh branch" recipe of item 4 below (backup, `make wt-new`, two-dot diff, commit) onto `<branch>-r<N>` (`<branch>` without an earlier `-r<N>`; `N` the next free number, from 2), with no question. Before any record, write the plan's `branch:` frontmatter to the new branch and its `worktree:` to the new worktree (the latter only once `wt-resolve.sh` or porcelain confirms it). The handoff names the new branch and worktree; the old branch and the backup are kept. With no `merged` row the question below is asked as today.
- **Exit 3 with `STALE`** (no `merged` row), or any other non-zero exit: **STOP.** Do not proceed to Step 1 or any other step. Relay the printed reason. For `STALE`:
  1. Inform the user: *"Found N commits on this branch that are already in the default branch (likely squash-merged via a prior PR). This branch must be moved onto a fresh branch from the default branch before pushing, otherwise the PR will contain duplicate/stale changes."*
  2. List the stale commits from the JSON (`stale.commits`).
  3. Use `AskUserQuestion` to offer the fix:
     - question: "This branch has N commits already squash-merged into the default branch. Move the net changes onto a fresh branch? No force-push is needed."
     - header: "Stale branch"
     - options: `[{"label": "Move to a fresh branch (Recommended)", "description": "Create a backup branch, then recreate the net diff on a new branch from the default branch"}, {"label": "Abort push", "description": "Stop here, I'll handle it manually"}]`
  4. If the user selects the fix: create the backup with `git branch backup/<branch-name>` (the one creating form the branch-switching hook allows), then:
     - **In a repo WITH worktree support**: create the fresh branch with `make wt-new REPO=<repo-dir> BRANCH=<new-branch>` (run from `~/code` as its own Bash call, orchestrator only; never raw `git checkout -b` or `git branch`), then, in a standalone `cd` into the new worktree, apply the net diff with `git diff origin/<default-branch> backup/<branch-name> | git apply` (the two-dot form against the fetched default branch, so the already-squash-merged changes are not re-applied), commit it there, and re-run `push-gate.sh --precheck <new-branch>`. NO force-push.
     - **In a repo WITHOUT worktree support** (`make wt-new` reports "has no worktree support"): the agent NEVER creates the branch (the registered hook denies it). STOP, and print these exact manual commands for the user to run in their own terminal: `git checkout <default-branch>`, `git pull --ff-only`, `git checkout -b <new-branch>`, `git diff origin/<default-branch> backup/<branch-name> | git apply`, then commit. Tell the user to re-invoke `/git-push` on the new branch afterward. This is the only no-worktree path.
  5. **Only proceed to Step 1 after a re-run of `push-gate.sh --precheck` exits 0.**

### 1. Gather the Diff

Determine what code exists locally but not on the remote (substitute the repo's **Default branch** for `main` below):

```bash
# Get branch name and remote tracking info
BRANCH=$(git branch --show-current)

# Check if remote branch exists
if git rev-parse --verify origin/$BRANCH >/dev/null 2>&1; then
  # Diff against remote branch
  git diff origin/$BRANCH...HEAD
  git diff origin/$BRANCH...HEAD --stat
  git log origin/$BRANCH..HEAD --oneline
else
  # New branch — diff against the default branch
  git diff origin/main...HEAD
  git diff origin/main...HEAD --stat
  git log origin/main..HEAD --oneline
fi

# Also include uncommitted staged/unstaged changes
git diff HEAD
git status --short
```

If the diff is empty (nothing to push), inform the user and stop.

### 1b. Part branch of a split (only when `--plan <repo>/<plan-name>` was given)

Find the plan file with `find ~/code/plans/<repo>/open ~/code/plans/<repo>/completed -maxdepth 2 -name <plan-name>.md` (open wins) and read `<plan-dir>/split/split-manifest.md` beside it. The branch is a **part branch** when a row's `branch` column equals it; then `<plan-dir>` is that folder, `<plan-name>` is the argument's name for Steps 7d and 10b, and the plan's `branch:` frontmatter is never edited. Run the Chain check of Step 7d now, once, and reuse its answer there. **A part branch whose row `PR#` is not its existing PR** (or the branch has no open PR) is a STOP, however the session was launched: push nothing, report that the split manifest and the PR disagree (Step 10b's `needs-user` record), because Step 9 would rewrite a part PR's body. **Only when it is `chain-launched`** (`policy` exit 0 with valid JSON) and the row's `PR#` is the existing PR for the branch: skip Step 2's plan-folder questions, Step 2c's plan-branch mismatch STOP and Step 2d. **Otherwise** (`typed`, `chain-unclear`, no manifest, no matching row) Steps 2 and 2c ask exactly as today, except that a part branch's mismatch question never offers to update the plan's `branch:` and a part branch never creates an issue in Step 2d. Whoever runs it, a part branch whose row `PR#` is its existing PR uses the **Step 9 part rule** (a part PR's title, body and closing lines are `/split-pr`'s); read the PR's current closing issues now, before any push: `GH_TOKEN=$(<token-generator>) gh pr view <PR_NUMBER> --json closingIssuesReferences --jq '[.closingIssuesReferences[].number]|join(",")'` (empty means `none`), and keep them as `<current-closing>`.

### 2. Resolve Plan Folder

Pick the plan topic folder in the **central stronghold store** `~/code/plans/<repo>/{open,completed}/<topic>/`, where `<repo>` is the value of the working repo's `Plans bucket` seam key (see the repo's **Plans store (central)** seam) and `<repo-dir>` is the working repo's directory name, where this branch's push review belongs. The app branch/PR does NOT contain its own plan; the plan lives in the central store, so the script searches `open/` then `completed/` there, never the working sub-repo's tree. The scoring is deterministic code, not a model judgment: run

```bash
~/code/.claude/scripts/plan-folder.sh <repo-dir> <branch>
```

from the sub-repo cwd. It prints JSON on stdout (`decision`, `plan_dir`, `candidates`, `suggested_new_folder`); exit 4 means the repo's seam has no `Plans bucket` key (STOP and report). Branch on `decision`:

- **`match`**: Set `<plan-dir>` to the returned `plan_dir`. Skip to "Set tmp directory" below.
- **`ambiguous`** or **`no_match`**: Present `AskUserQuestion` with:
  - One option per entry in `candidates` (label = bare topic folder name, description = `summary` from the entry, falling back to `"(no plan file)"` if `summary` is null).
  - One option labeled `"Create ~/code/plans/<repo>/completed/<suggested_new_folder>/"` with description `"New review-only topic folder for this branch (no plan, so nothing to track as open)"`.
  - The user may also pick "Other" to type a custom folder name.
  - `multiSelect: false`. `header: "Plan folder"`.
  After the user answers: if they chose "Create …" (or typed a custom name that is not an existing topic), run `~/code/.claude/scripts/plan-lifecycle.sh review-topic <repo-dir> <name>` and set `<plan-dir>` to the path it prints (it creates `completed/<name>/{reviews,tmp}` or reuses an existing topic of that name; a plan-less push review never goes under `open/`, where it would sit forever with no plan to finish). Otherwise set `<plan-dir>` to the chosen folder path.

**Set tmp directory:**
- Set `<tmp-dir>` to `<plan-dir>/tmp/` and `mkdir -p` it.

**CRITICAL: A topic's `tmp/` in the central store (e.g. `~/code/plans/<repo>/open/<topic>/tmp/`) must never be used as the final storage location for plans, reviews, or any persistent document.** `<tmp-dir>` (`<plan-dir>/tmp/`) is for transient subagent output only — files are deleted after evaluation. Final documents (push reviews, plans) always go under `<plan-dir>/` in the central store.

Store `<plan-dir>` and `<tmp-dir>` for use in all subagent prompts below.

### 2c. Read Issue Link from Plan Frontmatter

The plan file's YAML frontmatter (written by `/plan-creator` Step 4e) carries the GitHub issue number used to close the issue on PR merge.

1. Locate the canonical plan file: glob `<plan-dir>/*.md`, excluding `*-master.md` and anything under `<plan-dir>/reviews/`. If exactly one match, that's `<plan-file>`. If multiple, pick the one whose name most closely matches `$BRANCH`. If zero matches, skip to Step 2d.
2. Read the first ~20 lines of `<plan-file>`. Capture, unconditionally:
   - **`<plan-branch>`** — from the `branch:` line, if present. If it is set and does **not** equal `$BRANCH` (the branch you are about to push), STOP and surface it via `AskUserQuestion`: the plan expects branch `<plan-branch>` but you are on `$BRANCH` — this usually means a branch drifted mid-run (work landed on a stray/renamed branch). Offer: (a) push `$BRANCH` anyway and update the plan's `branch:` to match, (b) switch to the plan's worktree (`git -C <worktree> …`) and push `<plan-branch>` from there (offer this only when a `worktree:` frontmatter value exists and is verified against `git -C ~/code/<repo> worktree list --porcelain`; use bare `git ...` instead when `~/code/<repo>` is already the cwd — a redundant `-C` is blocked by a hook), or (c) abort. Never check out `<plan-branch>` to resolve the mismatch. Do not silently push the mismatched branch. (Canonical rule: ~/code/.claude/worktree-discipline.md → Worktree Discipline.)

   Issue capture is numeric-only: only a numeric `github_issue:` value is an issue. When it is numeric, capture `<plan-issue-number>` (the integer) and `<plan-issue-url>` (from the `github_issue_url:` line). `github_issue: none` is the explicit waiver: capture nothing, add no `Closes` line, do NOT trigger Step 2d, and print no warning. An empty, `null` or other non-numeric value also captures nothing and surfaces the same final-report warning as a missing key, also without Step 2d.

   Also capture **`<also-closes>`** from an optional `also_closes: [N, N, …]` line: the extra issues a bundled plan fixes (e.g. one plan for three small pre-filed issues). Keep only numeric entries, drop any equal to `<plan-issue-number>`, and print a warning for each non-numeric entry. Absent key = empty list.
3. Locate the master (`<master-file>`): first glob `<plan-dir>/*-master.md`; if none, follow the `**Master plan:**` markdown link in `<plan-file>`'s Summary (a relative path, often into a sibling topic folder such as `../<master-topic>/<master>.md`). A sub-plan routinely lives in its own topic folder, so a same-folder glob alone misses the master and the umbrella issue never gets closed (hold-and-release #152 stayed open after its final PR for this reason). If `<master-file>` exists and its frontmatter has a numeric `github_issue:` (never `none`), capture `<master-issue-number>`. Otherwise skip the umbrella check.
4. If `<master-issue-number>` was captured, determine whether this is the **final phase**:
   - Read the master plan. For each `**Branch:**` line (excluding the verification phase), find the corresponding sub-plan file in the central store (`~/code/plans/<repo>/{open,completed}/<topic>/`, resolving the master's `**Sub-plan:**` links relative to `<master-file>`; the master and its sub-plans may sit in different topic folders). Read each sub-plan's `## Status` block.
   - If every phase except the current one has `finished: true`, set `<is-final-phase>=true`. Otherwise `<is-final-phase>=false`.

These values feed into the PR body in Step 9. If 2c found a `<plan-file>` with no `github_issue:` line (or an empty/`null`/non-numeric value), do NOT trigger Step 2d — the plan exists but was created before this convention (or the issue creation failed in `/plan-creator`); surface a warning in the final report instead. `github_issue: none` needs no warning.

### 2d. Auto-Create Issue for No-Plan PRs

Skip this step if 2c found a `<plan-file>`. Trigger only when no plan file exists in `<plan-dir>` (a fresh folder or hotfix branch).

1. Draft a title and body from branch + commits:
   - Title: title-case the branch name with `/` stripped (e.g., `hotfix/login-timeout` → `Hotfix: Login timeout`)
   - Body: condensed bullets from `git log origin/<default-branch>..HEAD --pretty=format:"- %s"`, wrapped in a single `## Why` section
2. Present via `AskUserQuestion` (`header: "No-plan PR"`):
   - **Create as drafted** — proceed with the title and body shown
   - **Edit title** — orchestrator follows up with a free-text prompt for the new title, body stays
   - **Link to existing #** — orchestrator follows up with a free-text prompt for the issue number; validate via `GH_TOKEN=$(<token-generator>) gh issue view <N> --repo <Repo slug>` before accepting
   - **Skip** — no issue, PR will not include `Closes #`. Surface a warning in the final report.
3. On **Create** / **Edit**: call `gh issue create` (with `--repo <Repo slug>`) with the title/body and a single inferred label (resolved from the repo's label set — see the label judgment in Step 9). **Do not add the issue to the project board** — hotfixes are not roadmap items. Skip the bot assignment for the issue (the self-assignee is cosmetic and `pr-finish.sh` handles PRs only).
4. Capture the result as `<plan-issue-number>` and `<plan-issue-url>` (same vars as 2c) so Step 9's body construction stays uniform.

### 3. Launch 5 Parallel Review Subagents

Read `~/code/.claude/skills/git-push/references/subagent-prompts.md` for the full prompt definitions and expected response format.

Launch **all 5 subagents in parallel** using the Agent tool with **`subagent_type: "reviewer"`** (`.claude/agents/reviewer.md`: Read/Grep/Glob/Bash/Write only, so it starts at ~15k tokens instead of ~36k; NEVER use `subagent_type: "Explore"`, which cannot use the Write tool). Each subagent:
- Receives the full diff output from Step 1
- Receives its specific review focus area from the reference file
- Receives `<tmp-dir>` and its assigned output filename(s) (see table below)
- Writes its JSON response to `<tmp-dir>/<role>.md` and returns only: `Written to <path>`
- Uses `model: sonnet` for speed
- Issues independent reads (the diff, source files, `CLAUDE.md`) together in one message as parallel tool calls instead of one per turn

Subagents (all launched in a single message):

| # | Name | Focus | Output file |
|---|---|---|---|
| 1 | Safety & Security | XSS, injection, secrets, OWASP, destructive ops | `<tmp-dir>/safety-security.md` |
| 2 | Correctness | Logic errors, edge cases, type issues, wrong APIs | `<tmp-dir>/correctness.md` |
| 3 | Hygiene (Simplicity, Completeness, Consistency) | Over-engineering and dead code; debug artifacts, TODOs, stubs; project conventions, naming, imports | THREE files, one per checklist: `<tmp-dir>/simplicity.md`, `<tmp-dir>/completeness.md`, `<tmp-dir>/consistency.md` |
| 4 | Test Coverage | Missing tests, untested new behavior, coverage gaps | `<tmp-dir>/test-coverage.md` |
| 5 | Integration Risk | Breaking changes, missing migrations, cross-module impact | `<tmp-dir>/integration-risk.md` |

The Hygiene agent evaluates its three checklists separately and writes a complete schema-valid JSON file for each, so the coordinator (Step 4a) and the review file still list all 7 reviewer roles (`#### 3.` Simplicity, `#### 5.` Completeness, `#### 6.` Consistency); only the agent count changed. *Why:* 4 weeks of push reviews (127 review blocks) showed Simplicity and Completeness as the sole failing reviewer in 1 and 0 reviews, so a separate agent for each paid a full diff read and context start-up for almost no unique findings.

### 4a. Coordinate the Findings (script)

After all 7 reviewer files are written (by the 5 agents), deduplicate and conflict-detect them with code, not a model (`<branch-slug>` = the branch with `/` replaced by `-`):

```bash
python3 ~/code/.claude/scripts/lib/review_tools.py coordinate <tmp-dir> --out /tmp/claude/coordinator-<branch-slug>.json
```

It groups findings by file and line proximity, classifies each group as `unique`, `duplicate` or `conflict` (differing suggestions at one location are ALWAYS a conflict, escalated to `fix_type: "design_decision"`), treats a missing or unusable reviewer file as that reviewer's FAIL, and prints only the output path. The model only Reads that JSON file; it never merges or relabels findings.

### 4b. Evaluate and Classify Results

Read `/tmp/claude/coordinator-<branch-slug>.json` written by Step 4a.

Parse:
- `reviewer_verdicts` — per-reviewer PASS/FAIL map (used for Step 7c re-review targeting)
- `findings` — deduplicated, conflict-annotated finding list

Evaluate:

- **ALL PASS, no findings at all**: Proceed to Step 7d (test gate), Step 7d-ii (UI judgment), Step 7e (size check), then Step 8 (push).
- **ALL PASS, only minor findings**: Write findings (Step 5), classify. If any findings exist (mechanical or design), proceed to Step 6. Otherwise proceed to Step 7d (test gate), Step 7d-ii (UI judgment), Step 7e (size check), then Step 8 (push).
- **ANY FAIL**: Write findings (Step 5), classify, proceed to Step 6.

Partition all findings into two lists:
- `mechanical_fixes[]` — all findings with `fix_type: "mechanical"`
- `design_decisions[]` — all findings with `fix_type: "design_decision"` (includes escalated conflicts)

Track which reviewers returned FAIL from `reviewer_verdicts` (needed for re-review in Step 7c).

Track `fix_round = 1` (used in Step 7c to cap fix-review loops).

Capture `PRE_FIX_SHA = $(git rev-parse HEAD)` — the commit hash before any fix rounds begin. This anchor is captured **once** and reused across all re-review passes in Step 7c to scope the fix diff.

### 5. Write Findings

Push review file lives at `<plan-dir>/reviews/push-review-<branch>.md` in the central store, where `<plan-dir>` (`~/code/plans/<repo>/{open,completed}/<topic>`) was resolved in Step 2. `mkdir -p <plan-dir>/reviews/` if it does not exist. A topic's `tmp/` must never contain final review documents.

#### File and Review Numbering

The numbering and the skeleton come from code: `python3 ~/code/.claude/scripts/lib/review_tools.py section-number <plan-dir>/reviews/push-review-<branch>.md` prints the next `N` (1 for a missing file), and `python3 ~/code/.claude/scripts/lib/review_tools.py scaffold <branch> <N> origin/<default-branch> <verdict>` prints the header (only for review 1) and the section skeleton with the exact headings the downstream skills count (`--verdicts k=PASS,...` fills the reviewer lines). Append that skeleton to `<plan-dir>/reviews/push-review-<branch>.md` (creating the file for review 1) and fill in the findings below it. The shapes it produces are:

The file header (written only on first creation):
```markdown
# Push Review: <branch>
```

Each review section appended to the file:
```markdown
## Review <N>
Generated: <YYYY-MM-DD HH:MM>
Comparison: <base>...HEAD
Verdict: **BLOCKED** or **PUSHED WITH MINOR FINDINGS**

### Results by Reviewer

#### 1. Safety & Security — <PASS/FAIL>
<summary + findings bullet list>

#### 2. Correctness — <PASS/FAIL>
...

#### 3. Simplicity & Conciseness — <PASS/FAIL>
...

#### 4. Test Coverage — <PASS/FAIL>
...

#### 5. Completeness & Cleanup — <PASS/FAIL>
...

#### 6. Consistency & Style — <PASS/FAIL>
...

#### 7. Integration Risk — <PASS/FAIL>
...

### To-Do: Mechanical Fixes

- [ ] **<Imperative action>** — <file(s) to change> — <what to do specifically>
- [ ] ...

### To-Do: Design Decisions

#### DD-1: <Decision title>
**Context:** <Why this needs a decision — what the review found and why it can't be fixed mechanically.>

| # | Option | Trade-off |
|---|---|---|
| 1 | <Option A> | <Pro/con> |
| 2 | <Option B> | <Pro/con> |

**Chosen:** _(pending)_
```

Omit `### To-Do: Mechanical Fixes` if there are no mechanical findings. Omit `### To-Do: Design Decisions` if there are no design decisions. Each DD must have at least 2 options with trade-offs.

#### Verdict Labels

| Verdict | Meaning |
|---|---|
| **PUSHED WITH MINOR FINDINGS** | All PASS, minor findings recorded but no fixes needed |
| **RESOLVED — PUSHED** | Had FAILs, all fixed (mechanical + DDs), re-review passed, pushed |
| **BLOCKED** | FAILs remain after 2 fix rounds, or re-review still fails |

**No review file at all** is the outcome for "ALL PASS, no findings" (per Step 4b) — that case proceeds straight to Steps 7d, 7e and 8 and never reaches Step 5, so no verdict label is written.

#### TO-DO Item Guidelines

Each mechanical fix TO-DO item must be:
- **Self-contained**: Include the file path(s), what to change, and why. The implementer should not need to read the reviewer results above.
- **Imperative**: Start with a verb (Add, Update, Extract, Fix, Remove, Replace).
- **Concrete**: Name the exact file, function, variable, or line to change. Avoid vague items like "fix style issues."
- **One logical change**: Each item should be implementable and verifiable independently.

**Include all findings in the TO-DO list regardless of severity** — minor findings must also be actionable items.

For findings with `classification: "duplicate"` (flagged by multiple reviewers), append a `*(flagged by: Reviewer A, Reviewer B)*` attribution after the item description — this explains why a minor finding appears without inflating its severity.

For findings with `classification: "conflict"` that were escalated to `design_decision`, the DD context must name the disagreeing reviewers and their positions explicitly.

Example:
```markdown
### To-Do: Mechanical Fixes

- [ ] **Fix import ordering in `test_api_route_decorator.py`** — line 13: move `ErrorResponse` import after `ContactResponseSchema` import to maintain alphabetical ordering *(flagged by: Correctness, Consistency)*
- [ ] **Remove dead `None` default from `getattr`** — `tests/unit/schemas/test_schema_descriptions.py` line 20: change `getattr(module, name, None)` to `getattr(module, name)` since `name` comes from `__all__` and is guaranteed to exist

### To-Do: Design Decisions

#### DD-1: Replace `HealthDbResponseSchema` with `StatusMessageResponseSchema`?
**Context:** `HealthDbResponseSchema` duplicates `StatusMessageResponseSchema` — identical status + message fields. But the health endpoint might diverge later.

| # | Option | Trade-off |
|---|---|---|
| 1 | Replace with `StatusMessageResponseSchema` | Eliminates duplication now; easy to split later if needed |
| 2 | Keep separate | Explicit coupling to health domain; minor duplication |

**Chosen:** _(pending)_

#### DD-2: Inline helper vs keep separate — reviewer conflict
**Context:** Simplicity and Test Coverage disagree on `backend/utils/health.py:67`. Simplicity flags the helper as single-use and suggests inlining. Test Coverage flags the same function as lacking test coverage and suggests keeping it separate so it can be unit-tested directly.

| # | Option | Trade-off |
|---|---|---|
| 1 | Inline the helper (Simplicity) | Removes indirection; function no longer independently testable |
| 2 | Keep separate and add unit test (Test Coverage) | Preserves testability; minor extra indirection |

**Chosen:** _(pending)_
```

(The examples above are illustrative — file paths and language reflect one repo; substitute the working repo's own layout.)

After writing the review file, inform the user:
- Which reviewers failed and why (brief)
- Path to the full review file and review number (e.g., "Review 2 appended")
- Count of mechanical fixes and design decisions: `"Found N findings (M mechanical, K design decisions)."`
- Then proceed automatically to Step 6 — do NOT ask the user to run `/run-review` manually.

### 6. Auto-Fix Mechanical Findings via /run-review

If `mechanical_fixes[]` is empty, skip to Step 7.

Inform the user: `"Launching /run-review for M mechanical fixes..."`

Launch `/run-review` as a **subagent** (using the Agent tool) targeting the push review file. The subagent processes all unchecked mechanical fix items through the standard `/run-review` pipeline (each item gets `/next-step-taker` with validation, 3-subagent review, tests, and commit).

Subagent prompt:

```
Run /run-review for "push-review-<branch>".

Process ONLY the items under "### To-Do: Mechanical Fixes" — skip any items
under "### To-Do: Design Decisions".

Important overrides:
- Do NOT pause at the end to ask the user — complete the full workflow and return your final report.
- Follow all CLAUDE.md guidelines, including the repo's conventions for running its
  build/test commands (some stacks require running them unsandboxed for container access —
  follow the working repo's CLAUDE.md). Never disable the sandbox for plain git commands.
```

After the subagent returns:
1. Read the review file to confirm mechanical items are crossed off
2. Report to user: `"Applied N of M mechanical fixes."`
3. If any mechanical items were NOT crossed off, report which ones and why
4. Proceed to Step 7

### 7. Present and Apply Design Decisions

If `design_decisions[]` is empty, proceed to Step 7c (re-review).

#### Step 7a: Present via AskUserQuestion

**Chained technical choices:** in a chain, first run `stage-chain.sh policy <bucket>/<plan-name>` (its own Bash call, same retry rule as the other policy calls). Only when it exits 0 and prints `technical_choices` exactly `"claude"` (read `.claude/chained-choices.md`): a DD about internal code (how to build it) is not asked; take its recommended option, record it in the review file as `**<choice>** (chosen by Claude under the chain, <date>): <reason>. Alternatives: <A>; <B>.` and apply it through Step 7b and the normal Step 7c re-review. Every DD on the always-ask list in `chained-choices.md` (user-visible look or behaviour, cost, security or access, data loss, a protected file, a self-contradicting request) and every unsure one is still asked below. A missing key, `"user"`, any other exit or an error: ask every DD as today.

Present each design decision using the `AskUserQuestion` tool (max 4 questions per call, max 4 options each):

- `question`: `"DD-N: <finding title>?"` — include enough context for the user to decide without reading the review file
- `header`: `"DD-N"` (max 12 chars)
- `options`: Each option from the DD table
  - `label`: Short name (1-5 words)
  - `description`: Trade-off text
- `multiSelect`: `false`

**All design decisions must be resolved before pushing.** Do not include a "skip" option. The user can always select "Other" to provide a custom approach.

If there are more than 4 DDs, batch across multiple `AskUserQuestion` calls (4 at a time).

#### Step 7b: Apply Design Decisions via /run-review

After the user answers all DDs:

1. Update the review file: fill in `**Chosen:** <user's choice>` for each DD
2. Rewrite each DD's chosen option as an actionable to-do item (imperative, self-contained, concrete) and add it as an unchecked `- [ ]` item under that DD's section in the review file
3. Launch `/run-review` as a **subagent** to process the newly-added DD items

Subagent prompt:

```
Run /run-review for "push-review-<branch>".

Process ONLY the unchecked items under "### To-Do: Design Decisions" —
the mechanical fixes are already complete.

For each design decision, the user has chosen a specific approach. The chosen
option is recorded in the **Chosen:** field above each item. Implement exactly
what the user chose.

Important overrides:
- Do NOT pause at the end to ask the user — complete the full workflow and return your final report.
- Follow all CLAUDE.md guidelines, including the repo's conventions for running its
  build/test commands (some stacks require running them unsandboxed for container access —
  follow the working repo's CLAUDE.md). Never disable the sandbox for plain git commands.
```

After the subagent returns:
1. Read the review file to confirm DD items are crossed off
2. Report to user: `"Applied N of M design decisions."`

#### Fix-Round Policy (shared by Steps 7c and 7d)

`fix_round` starts at 1 (set in Step 4b) and is shared across re-review (7c) and test-gate (7d) failures — either can increment it, and both cap at the same total. On a failure in either step, ask the code for the verdict instead of doing the arithmetic: `python3 ~/code/.claude/scripts/lib/review_tools.py next-round <fix_round>` prints `proceed` or `blocked` (`next_round`, with `MAX_FIX_ROUNDS = 2`):
- `proceed`: increment `fix_round`, write the new findings to the review file (append as next `## Review N+1` section), classify into mechanical/design, loop back to Step 6 (mechanical fixes) / Step 7a (design decisions), then retry whichever step failed.
- `blocked`: **BLOCK**. Update review file verdict to `**BLOCKED**`. Inform user with review file path. Do NOT push.

#### Step 7c: Re-Review (verification pass)

After all fixes (mechanical + design decisions) are applied and committed:

**Generate two diffs for re-review subagents:**

1. **Full branch diff** (`origin/<default-branch>...HEAD`) — provides overall context of what the branch does
2. **Fix-only diff** (`<PRE_FIX_SHA>..HEAD`) — shows only the changes made during fix rounds

`PRE_FIX_SHA` was captured once in Step 4b before any fixes began. Because it is never updated, each re-review pass sees the cumulative fix diff (all prior fix rounds), which lets later passes verify that earlier fixes weren't regressed.

Save both diffs to `<tmp-dir>/` (e.g., `re-review-full.diff` and `re-review-fixes.diff`).

**Re-run only the subagents that originally returned FAIL** (not all 5; if any of Simplicity, Completeness or Consistency failed, re-run the one Hygiene agent for just the failed checklists and write only those files). Use the same review focus areas from Step 3, but modify the prompt to include both diffs and the following instruction:

```
You are re-reviewing after fixes were applied. You receive two diffs:

1. Full branch diff (full-diff file): the complete branch vs the default branch — use for context only.
2. Fix-only diff (fix-diff file): changes made since the original review — this is your PRIMARY review target.

Your job:
- Verify that the fixes in the fix-only diff correctly address the issues from the original review.
- Check for any NEW issues introduced by the fix commits themselves.
- Do NOT re-flag issues from the original branch code that are resolved in the fix diff.
  If the full branch diff shows problematic code but the fix diff changes that same code,
  the issue is resolved — do not flag it.

When in doubt, read the actual source file at the flagged location to confirm whether
the issue still exists in the current code.
```

Write results to the same `<tmp-dir>/<role>.md` files.

Evaluate re-review results:
- **All now PASS**: Update review file verdict to `**RESOLVED — PUSHED**`. Proceed to Step 7d (test gate), Step 7d-ii (UI judgment), Step 7e (size check), then Step 8 (push).
- **Still FAIL with new findings**: apply the **Fix-Round Policy** above.

### 7d. Mandatory Push Gate (NEVER SKIP)

**This gate runs on every `/git-push` before Step 8, in BOTH the no-findings path and the post-fix path. It runs at orchestrator level (see the Branch Guard cwd rule) and NEVER accepts a subagent's self-reported test result as evidence.** A subagent's "N passed" is a claim; the gate's result file is the proof, and the push hook refuses the bot push without a passing result for the pushed sha.

Rationale: `/git-push` mutates code (mechanical fixes in Step 6, design-decision implementations in Step 7b), frequently adding new test code. The moment it does, any upstream green run is stale and cannot have covered the new code. The gate re-establishes green over the actual pushed tree.

**Chain check (once per run, as its own Bash call, before the capacity read; a plan-less push skips it and is `typed`; when Step 1b already ran it, reuse that answer and do not run it again).** A stage chain may have launched this session. Ask it, with `<plan-name>` as in Step 10b (the `--plan` argument's name when given):

```
~/code/.claude/scripts/stage-chain.sh policy <repo>/<plan-name>
```

Decide from the exit code and stderr only; on any error (timeout, signal, other exit code) run it once more before concluding:

- **Exit 0 with one JSON object on stdout:** `chain-launched`. Its keys `ui_push_refusal`, `accept_split` and `capacity_wait` each count only when exactly `true`; a missing or other value means "ask as today" for that case. `ui_approved_head`, when present, is the commit whose screenshots the user already approved (Step 7d-ii).
- **Exit 1 with no output at all** (stderr empty; ignore only the Bash tool's own "Exit code 1" notice, which is not the script's output; any other line from the script is not this case): `typed` (the user ran this). Every question and step stays exactly as written here; nothing is stopped and nothing new is asked.
- **Anything else** (exit 1 with a `stage-chain:` line on stderr, which means a chain session whose authority was withdrawn or whose state cannot be read; any other exit code; empty or invalid JSON; a missing script): `chain-unclear`. It may be a chain session whose authority was withdrawn (the user turned chaining off or cancelled the chain), so it never pushes or splits on its own: Step 7d-ii asks the "Chain check" question once, before any push or split, UI work or not.

Remember the answer for the capacity read below and for Steps 7d-ii, 7e and 8; do not run the check again except as Steps 7e and 8 say. Any result other than exit 0 with valid JSON never grants anything.

**Capacity read (orchestrator-level Bash call, made immediately before the push-gate.sh launch):** run `make -C ~/code wt-capacity REPO=<repo-dir>` as its own Bash call (`<repo-dir>` = the working repo's directory name; output redirected to `/tmp/claude/wt-capacity-<repo-dir>.txt`, then Read it and delete it). If `suites_ceiling` is 0 and the run is `chain-launched` with `capacity_wait` `true`, never ask and never write `needs-user` for capacity: use the low-memory-reap recipe below (poll the same command until `suites_ceiling` is above 0, waiting with `wait-for.sh` or a Monitor until-loop; never `ScheduleWakeup` when called with `--no-record`), then loop again on every timeout. Otherwise, if `suites_ceiling` is 0, AskUserQuestion before launching the gate (never a sleep loop); if `suites_ceiling` is `n/a` there is no gate, proceed. The read-only review subagents are exempt.

**1. Run the FULL gate** after the last fix commit, from the sub-repo checkout (standalone `cd` first), with `run_in_background`:

```bash
~/code/.claude/scripts/push-gate.sh <branch>
```

The script reads the repo's `Push gate` seam key, maps the changed paths to suites (when in doubt, the whole matched suite runs, never an under-scoped one), runs the suites sequentially and writes `<git-common-dir>/push-gate/<sha>.json` (status `running`, then `pass`, `fail` or `na`). It refuses a dirty tracked tree (commit or `git stash` first; untracked files are ignored). Wait for the completion notification, then Read the result file (`push-gate.sh --status <branch>` prints its path and JSON). Per the amended CLAUDE.md "Background job completions" rule, this gate was launched by this skill under the user's explicit `/git-push` request, so a `pass` or `na` result continues straight to Step 7d-ii (then Step 7e and Step 8) WITHOUT asking the user again; the hook still refuses the push unless the result passed for the pushed sha. Any other background completion still waits for the user.

The gate runs through `hostq.sh` (host-wide FIFO queue, detached systemd unit): it may print `QUEUED pos N … behind: …` while other heavy jobs hold the slots, and it survives its launching shell being killed. **Exit 75 means the gate was still queued when the wait limit ran out: it never started and is NOT a failure.** Report "queued behind <labels>", check `hostq.sh status`, and rerun the gate (or ask the user) rather than treating it as a failed suite. A result whose `--status` says `INTERRUPTED` (its hostq job is gone) is likewise not a verdict: rerun `push-gate.sh <branch>`, unless the gate's hostq job shows rc 90 (too big alone; preempted again while running alone under host memory pressure): STOP and check the host before rerunning; this STOP follows the same record behaviour as the Evaluate too-big-alone STOP (exit 2/3/4 bullet), overriding the "INTERRUPTED result ... (not an end)" no-record wording for the rc-90 case only. Look the job up with `hostq.sh status --all --json` (without `--all` the listing never includes finished jobs), matching the id recorded in the gate result file and falling back to the label `push-gate <slug> <branch>` (only the newest 20 finished jobs are visible). If the job is still `waiting` or `running`, the governor requeued it: do not rerun. (Interim text until the Step 8 protected patch.)

**Low-memory reap (standing user authorization, overrides the reaper note's "do not start it again on your own").** If the gate's background task is killed "because the system is running low on memory", that is not a failure and not a reason to stop or hand back. Do this without asking, except exit 90 = too big alone (preempted again while running alone), which is a STOP, not a relaunch: (1) say in one line that it was reaped; (2) poll `make -C ~/code wt-capacity REPO=<repo-dir>` (output to `/tmp/claude/…`, read `live_usable_gb` and `suites_ceiling`) until `suites_ceiling` is above 0, waiting with a `wait-for.sh`/Monitor until-loop or, except when called with `--no-record`, a `ScheduleWakeup` of 1200s+ (a `--no-record` run never schedules a wakeup), never echo/sleep turns; (3) relaunch `push-gate.sh <branch>` with `run_in_background`; (4) carry on to Step 7d-ii, then Step 7e and Step 8. The reaper note means "check memory first", not "wait for a prompt".

**2. Evaluate** by the exit code and the result file:

- **Too big alone** (checked before the Exit 1 and running/fail bullets, so a result file reading `running`/`fail` alongside rc 90 cannot fall into the fix-round bullet): gate exit 90, or `hostq.sh status --all --json` showing `rc` 90 for the gate's job (matched by the id in the gate result file, falling back to the label `push-gate <slug> <branch>`): preempted again while running alone under host memory pressure; check the host before rerunning. STOP: no fix round, no rerun, same record behaviour as the Exit 2/3/4 STOP bullet below.
- **Exit 0** (`pass` or `na`): record `Test gate: PASS` (or `N/A`) with each suite and its counts in the review file, then proceed to Step 7d-ii (UI judgment) before Step 7e.
- **Exit 1**, or (no exit code available after a killed run) a result file whose status is `running` or `fail` (red): **do NOT push.** Append the failing tests to the review file as a new `## Review N+1` section, classify into mechanical/design (Step 4b rules), then apply the **Fix-Round Policy** above (Step 7c); on the retry path, re-run this gate rather than Step 7c.
- **Exit 2, 3 or 4, or a missing result file**: this is not a fix round. STOP, relay the printed reason to the user and do not push (the hook would refuse anyway); retry once after the user resolves it (dirty tree, stale branch, unmatched path or missing `Push gate` key, a suite that cannot run, a failed fetch).

### 7d-ii. UI judgment (right after Step 7d passes, before Step 7e)

Review fixes may have changed the diff, so judge the final one now with the shared question and answer format in `~/code/.claude/ui-change-check.md` (judge by meaning, never by file type). Delegate the read to one read-only subagent (`model: sonnet`) given the diff command (`git -C <worktree> diff origin/<default-branch>...HEAD`) and that file path, asking for exactly two lines: `ui_change: yes|no|unsure` and `ui_reason: <one plain sentence: what a person will or will not notice>`. A missing or malformed answer, or a failed diff command, is `unsure`, and `unsure` counts as `yes`. A reason that only names files, folders or languages is malformed: ask once more, then use `unsure`. Keep `ui_change` and `ui_reason` for Step 9b, Step 10b and the final report. Make no commit after this (it would invalidate the gate and this judgment). When `chain-launched` or `chain-unclear`, also save whether an open PR exists for the branch (`GH_TOKEN=$(<token-generator>) gh pr list --head <branch> --state open --json number`) and `git rev-parse origin/<branch>` (empty when the branch is not on the remote yet) for Step 8. Retry a failed PR lookup once. If it still fails, the PR state is `unknown`: it counts as "no open PR" for the UI stop below (fail closed: it never exempts a branch), the `ui-push` record is replaced by the plain `needs-user` record (the writer refuses a `ui-push` wait when a PR exists), and Step 8 treats `unknown` as "stop" (do not push) for a chain-launched run.

**Handle `chain-unclear` first, unconditionally** (the last bullet below, whatever the UI answer or PR state): it is asked before anything else in this step and before Steps 7e and 8. For `chain-launched` and `typed` the rest of this paragraph applies.

**UI stop** (for `chain-launched` and `typed`). When the answer is `yes` or `unsure` **and no open PR exists for the branch** (a branch whose PR exists is exempt: that is a CI fix):

- `chain-launched`: the user must have approved screenshots of what is pushed.
  1. **Already approved?** Yes when `ui_approved_head` is an ancestor of or equal to `HEAD` (`git merge-base --is-ancestor <ui_approved_head> HEAD`) and `git diff <ui_approved_head> HEAD` is empty or changes nothing a person sees (one more read-only judgment of that diff with the shared file; `unsure` counts as `yes`). Then continue to Step 7e, asking nothing.
  2. **Otherwise ask here.** Capture the built feature as Step 9b says, send the images with `SendUserFile` (`/run-plan` Step 5's UI approval has the full recipe), say in plain language what differs from what was approved, and ask with `AskUserQuestion` (`header: "UI approval"`): **Approve and push** or **Change something**. On an approval continue to Step 7e. On a change: make it through a fix subagent, commit, rerun Step 7d's gate and start this step again.
  3. **No approval** (the question is dismissed, or the app cannot be captured): **no push, no split, no Steps 7e, 8, 9 or 9b**. Run Step 10 (sync), then Step 10b's `ui-push` record, then say in one line why nothing was pushed and that `/git-push <repo-dir>:<branch>` pushes it.
- `typed`: never stopped. Continue to Step 7e.
- `chain-unclear`: **asked once, before any push or split, whatever the UI answer or PR state** (the other rules of this list about the UI answer do not apply to it). Ask with `AskUserQuestion` (`header: "Chain check"`): "I could not confirm that you ran this push yourself: it may belong to a chain that was turned off or cancelled. The branch (changes the UI / does not change the UI: <ui_reason>). Push it?" with **Stop, nothing is pushed (Recommended)** and **Push, I typed this**. No answer or a dismissed question pushes nothing: treat it as Stop. On **Push, I typed this** the run is `typed` for the rest of the run and no second question is asked. On Stop: run Step 10 (sync), then write Step 10b's record (the `ui-push` record when the answer is `yes` or `unsure`, no open PR exists and the PR state is not `unknown`, otherwise the plain `needs-user` record with the reason "chain authority could not be confirmed", which adds `--cause chain-check`), print one line saying nothing was pushed and that `/git-push <repo-dir>:<branch>` can be run again, and stop (no 7e, 8, 9 or 9b).

### 7e. PR Size Check (after reviews and the gate, right before push)

Runs only after Step 7d passes, so it measures the final diff including every review fix (measuring earlier is premature: fixes change the size). Skip it when an **open** PR for this branch already exists (`GH_TOKEN=$(<token-generator>) gh pr list --head <branch> --state open --json number`; a closed or merged PR does not count: a re-split closes the original PR first): an open PR is past the split point, and `/split-pr` covers that case. CI-fix and conflict pushes to an open PR skip this step for that reason, so the `one_pr` key below does not affect them.

**One-PR key check (first, whenever Step 7e runs; it overrides every paragraph below).** A plan can say it must ship as one PR (`one_pr: "<reason>"` in its frontmatter). Read it with `~/code/.claude/scripts/plan-mark.sh <repo>/<plan-name> one-pr` as its own Bash call (a plan-less push skips the read: no plan, no key). It prints one JSON line `{"state": ..., "reason": ..., "error": ...}`: exit 0 with `absent` or `valid`, exit 8 with `invalid`. Any other exit, or output that is not that JSON line (a denied or crashed call included), counts as `invalid` with the stderr text as the error. Take the line total from the numstat command further down. "Existing split" means a split manifest for the plan (in `split/` or under `split-void/`), a `merged` row, an accepted split or the in-session heal below. Then:

- `absent`: everything as today.
- `valid` with no existing split: this overrides every split and ask rule below, including the ceiling, `accept_split` and "never choose \"Split now\" or \"Push as one PR anyway\" for the user", because it is the user's recorded choice. Over the ceiling, choose **Push as one PR anyway** without asking, for a typed run and a chain run alike, and note the size and the reason in the PR body's Summary. At or under the ceiling, continue as today. A chain-launched run still runs the Chain check's `policy` command again first, exactly as the ceiling paragraph says (anything but exit 0 with valid JSON stops with "chain authority withdrawn"); the key only replaces the split-or-ask choice.
- `valid` with an existing split, at any size: stop (no push, no PR: skip Steps 8, 9 and 9b). Run Step 10 (sync), then write Step 10b's one-PR `blocked` record (fixed reason `plan says one PR but a split of this branch exists, see the one_pr key in the plan`, `--clears user`). The final report names the key's reason and the split. Never push the rest whole and never split silently.
- `invalid` with an existing split at any size, or over the ceiling: stop the same way (no push, no PR: skip Steps 8, 9 and 9b) with the fixed `invalid` reason (`plan one_pr is invalid, run plan-mark.sh one-pr`, `--clears user`); the final report carries `plan one_pr is invalid: <error>`.
- `invalid` otherwise (at or under the ceiling, no existing split): the push goes ahead and the final report carries one line `plan one_pr is invalid: <error>`.

The key's reason and the read error go only in the final report, never into a `--reason` value (the writer refuses a reason over 300 characters or with a newline).

**Moved-main check, only on a split outcome and before the handoff is written.** A branch is handed to a split only if it still merges cleanly into the latest default branch. Run `make merge-check REPO=<repo-dir> BRANCH=<branch> PLAN=<repo>/<plan-name>` from `~/code` as its own Bash call (then `cd` back; `<repo-dir>` is `stronghold` for a stronghold branch, handled by the same target; omit `PLAN=` only for a plan-less push). Decide from the stdout line, never the exit code (`make` reports 2 for any failed recipe):

- `merge-check: clean <sha>`: go on to the handoff.
- `merge-check: conflict <sha>` (one `conflict: <path>` line per file): `git fetch origin <default-branch>`, `git merge --no-edit origin/<default-branch>`, resolve ("Merge conflicts" in Step 0), then go back through review (Steps 3 to 7c as the changes need), the gate (7d) and the UI judgment (7d-ii) for the merged head before writing the handoff; the stronghold moved-main loop above is the model. Make no commit after the gate other than the merge.
- No such line (the check itself failed): stop before the handoff and write Step 10b's `blocked` record with the error text (add `--retry outside-check` only where Step 10b allows it). Nothing is handed off.

**Merged rows.** When the plan's `split/split-manifest.md` holds `merged` rows, merge `origin/<default-branch>` into the branch whatever the check says (the re-split needs the merged parts in its base) and hand off a split of what remains **whatever its size**: the size ceiling below does not apply to a re-split.

**Accepted split stands.** When a split manifest exists for the plan, in `split/` or under `split-void/` (it is written only after the split was accepted, split-pr 2e), never ask "PR size", whatever `accept_split` says: over the ceiling, or with `merged` rows, choose **Split in a new session**. The chain-launched authority re-check below is unchanged.

**Invoked in-session by `/split-pr` (heal).** When the prompt that started this run carries `--in-session-heal <epoch>` and `<epoch>` is the name of the newest `<plan-dir>/split-void/<epoch>/` folder that holds an `in-session` file, take the **Split in a new session** handoff path without asking, do not invoke `/split-pr`, print no command and no `cd`, write the handoff with one extra line `in-session-heal: <epoch>`, run Step 10's sync and Step 10b's `split-handoff` record, and end with one line that the handoff is written: `/split-pr` continues from it in its own session. A different or missing epoch is an ordinary run.

A reviewer cannot meaningfully review a huge PR (a 12k-line PR once shipped as one unit). Measure what the **PR** will contain, i.e. the diff against the default branch, not against a previously pushed remote branch, excluding lockfiles and generated files (substitute the **Default branch** for `main`):

```bash
git diff origin/main...HEAD --numstat -- . ':(exclude)*.lock' ':(exclude)package-lock.json' ':(exclude)go.sum' ':(exclude)*.snap' ':(exclude)*.min.js' ':(exclude)*.pb.go' ':(exclude)*.generated.*'
```

Sum the added and deleted columns (changed lines). **Ceiling: 1500 changed lines.** At or under it: continue silently to Step 8. **Over it, splitting is the default and nobody is asked** (user decision 2026-12-27): choose **Split in a new session** and say so in one line with the line total and the themes you can see (largest directories and commit subjects). File count is not a limit. A `typed` run departs from the default only when the user's own request for this push already said otherwise ("one PR", "don't split": **Push as one PR anyway**; "split it here": **Split now**); never offer those yourself. When `chain-launched`, first run the Chain check's `policy` command again (a chain-launched run may have lost its authority since 7d): anything other than exit 0 with valid JSON means no split and no question: run Step 10 (sync), write Step 10b's plain `needs-user` record with the reason "chain authority withdrawn", report it in one line and stop. When the fresh answer is exit 0 and `accept_split` is `true`, do not ask: choose **Split in a new session** (a chain-launched run only gets here when Step 7d-ii answered `no`, or when a PR existed and Step 7e was skipped above); never choose "Split now" or "Push as one PR anyway" for the user. When `accept_split` is not `true`, the chain may not split: ask with `AskUserQuestion` (`header: "PR size"`), first option recommended. The three outcomes:

- **Split in a new session (Recommended)** — skip Steps 8, 9 and 9b (no push, no PR for the whole branch), write the handoff file below, run Step 10 (sync) so the review file and the handoff are kept, then Step 10b's `split-handoff` record, then STOP and print the exact command from "Handoff file" for the user to run in a fresh session (`chain-launched`: the one line given there instead, never a command). Do not invoke `/split-pr` yourself: this session's context is already full of review rounds, and a split is a long multi-part run that deserves a clean one.
- **Split now, in this session** — same skips, same handoff file and Step 10 sync (so a crash is resumable), then invoke `/split-pr --pre-pr --handoff <handoff-path>` and let it run.
- **Push as one PR anyway** — continue to Step 8 and note the size and the user's decision in the PR body's Summary.

A split only moves already-reviewed code (its union invariant proves the parts reproduce the reviewed tree exactly), so it never re-runs this skill's reviews; it re-proves the tests instead, with a full gate per part (each prefix of the merge order) plus `push-gate.sh` and CI on every part PR, then ships the parts one at a time, each squash-merged before the next is cut. This step's gate result for HEAD is its entry evidence, so make no commit between Step 7d and the handoff.

**Handoff file.** Both split options write `<plan-dir>/split/split-handoff.md` (`<plan-dir>` = the same folder the review file lives under, including a plan-less push's `review-topic` folder; create `split/` if absent). It is a stronghold-tracked write, so it goes out with Step 10's sync. It is NOT `split-manifest.md` (whose existence makes `/split-pr` resume instead of start). It must let a session with zero context from this one start the split, so write it self-contained:

- `Run:` the literal command, `/split-pr --pre-pr --handoff ~/code/plans/<repo>/<open|completed>/<topic>/split/split-handoff.md` (absolute-from-`~` path; the branch is read from the file, so no branch argument)
- Identity: `repo-dir`, `branch`, `worktree` (absolute path; or "primary clone" in the fallback), `head SHA` (literal 40 characters), `base` (default branch plus the `origin/<default>` SHA the size check diffed against), plan path, issue number if any
- Entry evidence: push-gate result file path, status and suites with counts for exactly that head SHA; the push-review file path, final verdict and round count
- Size: changed-line total, file and commit counts, the themes you saw (largest directories, commit subjects) and any suggested part boundaries, labelled **advisory — the slice planner decides**
- `in-session-heal: <epoch>` only for an in-session heal (see "Invoked in-session by `/split-pr`" above); never otherwise
- `Do not:` commit anything to the branch, push it, or open a PR for it before the split (any new commit invalidates the gate evidence)

**`chain-launched`: print neither the command nor the `cd`.** The chain starts the split itself. Once Step 10b has written the `split-handoff` record, end with one line instead: `Nothing for you to do: the branch is <N> changed lines, so the chain splits it by itself, in a new session, as soon as there is room.` If that record was not written (Step 10b), print the command as below. *Why:* a printed command reads as a request, and running it by hand would start the split twice (2026-12-28).

Otherwise print to the user, as its own copyable code block: `cd ~/code` (the fresh session's cwd), and the `Run:` line. Never rely on this conversation's context being available to the split session.

A single coherent theme (a migration, a mechanical rename, a large test suite) over the ceiling still goes to `/split-pr`, whose planner finds the boundaries. A PR well under it that mixes unrelated themes is worth one line in the final report. Never split, reorder or rewrite commits yourself in this step; `/split-pr` owns that.

### 8. Push

**CRITICAL: Never use bare `git push`.** The repo remote may use SSH, which attributes the push to the user's personal account. This breaks branch protection rules that block self-approval from the last pusher.

**Always push via the repo's Bot push script** (`<bot-push-script>`; after the adoption this is the central `gh-app-push.sh` in the stronghold's scripts directory for every bot-pushing repo). The script:
- Generates a fresh GitHub App installation token on every invocation.
- Stores the token in a locally-scoped variable (not `GH_TOKEN`), avoiding any chance of a stale env-var PAT shadowing it at URL-expansion time.
- Refuses to push to the default/`master` branch and refuses force-push flags.
- Sets upstream tracking after a successful push.

**Chain-launched only: check again right before the push** (a `typed` run skips this). (1) Run the Chain check's `policy` command again: anything other than exit 0 with valid JSON means the chain withdrew its authority, so do not push. (2) Fetch (`git fetch origin <branch>`; "no remote branch" is fine, any other fetch failure means do not push) and compare with what Step 7d-ii saved: a saved PR state of `unknown`, an open PR that was not there before, or `git rev-parse origin/<branch>` different from the saved value, means another run pushed this branch first, so do not push. Either way run Step 10 (sync), write Step 10b's `needs-user` record with the reason ("chain authority withdrawn" or "another push of this branch happened first: PR #N or a newer remote head"), report it in one line and stop. What remains: another process can still push in the seconds between this check and the push below. Git rejects a non-fast-forward push and the push script refuses force flags, so that second push fails instead of overwriting, and Step 9 updates an existing PR rather than opening a second one.

Run it from the sub-repo checkout (standalone `cd` first), passing the literal branch name:

```bash
<bot-push-script> feat/example-branch
```

(Substitute the real branch name for `feat/example-branch`; if the branch name has characters outside `[A-Za-z0-9._/-]`, STOP and report instead of pushing. Any commit made after Step 7d invalidates the gate result, so re-run Step 7d before pushing.) The hook refuses this command without the passing Step 7d result for the pushed sha. The command must carry the LITERAL branch name: never `$BRANCH`, `HEAD`, a refspec or a `refs/` form, because shell variables do not persist between Bash calls and the hook denies those forms.

**Run it WITHOUT `dangerouslyDisableSandbox`.** The bot push script is declared in `sandbox.excludedCommands`, so it runs unsandboxed automatically — its `.git/config` write (persisting upstream tracking) succeeds without the flag. Do **not** add `dangerouslyDisableSandbox`: the flag forces an un-suppressible permission prompt on every push, while the exclusion achieves the same unsandboxed run silently. (Why the unsandboxed run matters at all: the sandbox blocks `.git/config` writes, so otherwise `git push -u`'s upstream tracking won't stick, breaking `gmas` / `git cleanup`'s reliance on `git fetch -p` to detect merged branches.)

After a successful push, proceed to Step 9 (PR creation).

After a successful push, delete all files in `<tmp-dir>/` (i.e., `<plan-dir>/tmp/`).

### 9. Create or Update PR

After a successful push, create or update a PR targeting the repo's **Default branch**.

Run this step at orchestrator level from the sub-repo cwd (see the Branch Guard cwd rule). The PR itself is created or edited with `gh` below; the label, milestone, project-board, assignee and reviewer plumbing collapses to `~/code/.claude/scripts/pr-finish.sh <PR_NUMBER> --labels ... --milestone ...` (see "Labels, Milestone, Board, Assignee and Reviewer" below), and the model keeps the judgment: which labels, which milestone, the PR title tag and the body.

#### Environment Requirements

All `gh` commands must use the inline `GH_TOKEN=$(...)` prefix — this pattern is exempted from the command substitution hook:

```bash
GH_TOKEN=$(<token-generator>) gh pr ...
```

Run these sandboxed by default (no `dangerouslyDisableSandbox`) — with `sandbox.network.allowMachLookup: ["com.apple.trustd.agent"]` set, `gh`'s TLS handshake to `api.github.com` completes fine inside the sandbox, and matching `permissions.allow` rules auto-approve them via `autoAllowBashIfSandboxed`. Only fall back to `dangerouslyDisableSandbox: true` if a sandboxed attempt actually fails with a TLS/network error — that fallback always triggers a manual approval prompt with no way to pre-allow it, so treat it as a last resort, not the default.

**CRITICAL:** Never resolve the token in a separate call and inline the raw value — that leaks secrets into logs and is blocked by the raw token hook. Always use the `GH_TOKEN=$(...)` prefix form.

#### Check for Existing PR

```bash
GH_TOKEN=$(<token-generator>) gh pr list --head <branch> --state open --json number,url 2>&1
```

Only an **open** PR counts: a closed or merged PR for this branch (a split's original PR, closed before a re-split) is not one.

- **If an open PR exists**: use `gh pr edit` to update title/body if the changes warrant it.
- **If no open PR exists**: create one with `gh pr create`.
- **Part rule (a part branch from Step 1b with its existing PR):** never `gh pr create` or `gh pr edit`: leave the PR's title and body untouched, add no `Closes` line and skip "PR Title Format", "PR Body Format", the labels/milestone call and the plan link below. `/split-pr` 5e owns a part PR's wording, and only the **last** part may close an issue. After the push run `~/code/.claude/scripts/pr-closing-check.sh <repo-dir> <PR_NUMBER> --expect <current-closing>` (the list read in Step 1b, set before the push) **without `--fix`** (so it can never edit the body); exit 1 or 4 is a STOP (report; Step 10b's `blocked` record). Review and `push-gate.sh` apply as for any push. On a part push the one-PR key below is not read, no line is added and an `invalid` key is not reported: the part rule wins.
- **One-PR key (in both cases above, before `gh pr create` or `gh pr edit`, for every other push with a plan; plan-less pushes skip the read).** Step 7e is skipped when an open PR exists, so run `~/code/.claude/scripts/plan-mark.sh <repo>/<plan-name> one-pr` here yourself, as its own Bash call, and read it as Step 7e does (exit 0 `absent` or `valid`, exit 8 `invalid`; any other exit or output that is not the JSON line counts as `invalid`, with the stderr text as the error). `valid`: the body carries the "One PR on purpose" line from "PR Body Format", on create and on update. `invalid` (a failed read included): add no line and put `plan one_pr is invalid: <error>` in the final report, once (Step 7e may already have noted it).

#### PR Title Format

```
[SUBJECT] Title content
```

Where `SUBJECT` is a short tag naming the dominant change area, adapted to the repo's own conventions. Common tags:
- `refactor` — code restructuring without behavior change
- `frontend` — UI/JS/CSS changes
- `backend` — server/API changes
- `database` — migrations, model changes
- `tests` — test-only changes

Use the most dominant category. If changes span multiple areas, pick the primary one.

#### PR Body Format

**First, honor the repo's PR template if one exists.** `gh pr create --body`/`--body-file` does **not** auto-apply `.github/PULL_REQUEST_TEMPLATE.md` — GitHub only injects that template in the web-UI compose flow, so a scripted PR silently bypasses it. Before composing the body, look for a template at these locations, first match wins:

1. `.github/PULL_REQUEST_TEMPLATE.md`
2. `.github/pull_request_template.md`
3. `PULL_REQUEST_TEMPLATE.md` (repo root)
4. `docs/PULL_REQUEST_TEMPLATE.md`
5. any `*.md` under `.github/PULL_REQUEST_TEMPLATE/` (a directory of named templates — pick the one that best fits the change, else the first)

```bash
ls .github/PULL_REQUEST_TEMPLATE.md .github/pull_request_template.md PULL_REQUEST_TEMPLATE.md docs/PULL_REQUEST_TEMPLATE.md 2>/dev/null
```

If a template exists, **use its section structure as the body skeleton**: keep its exact headings and order, replace each placeholder comment with real content, and tick only the checklist items you actually verified (leave genuinely-inapplicable ones unchecked with a note rather than deleting the line). Then append the `Closes` line(s) below it — if the template already carries a `Closes #<issue>` line, fill it in-place instead of duplicating. Richer detail is fine, but it goes *inside* the template's sections, not in a parallel structure that ignores them. Only fall back to the **default structure** below when the repo has **no** template.

**One PR on purpose line.** When the plan's `one_pr` key is `valid` (see "One-PR key" under "Check for Existing PR"), the body's first line, above the template's first heading or the default `# Summary`, is `**One PR on purpose:** <reason>` (the reader has already refused an `@` in the reason, so the line never notifies an account). When the plan mandates a body opening (such as a do-not-merge block), that block stays first and the line directly follows it. On update, when the existing body lacks the line, edit the body to add it even if nothing else warrants an edit; never add it twice. A part PR is excepted (the part rule).

In both cases, append the `Closes` lines when applicable (sourced from Step 2c / 2d):

- Always append `Closes #<plan-issue-number>` if it was captured.
- Append one `Closes #<N>` line per `<also-closes>` entry (Step 2c), on its own line, whether or not `<plan-issue-number>` was captured.
- Also append `Closes #<master-issue-number>` if `<master-issue-number>` was captured AND `<is-final-phase>=true`. This closes the umbrella issue when the final phase merges.
- If none was captured (Step 2d "Skip" path), append nothing and include a note in the final report that the PR has no linked issue.
- **Never put a closing keyword before an issue reference anywhere else in the body.** GitHub closes `#N` for `close`/`closes`/`closed`/`fix`/`fixes`/`fixed`/`resolve`/`resolves`/`resolved` followed by `#N`, even inside a negation ("so it does not close #39" closed an umbrella issue with five phases left). In prose write "umbrella #39" or "Part of #39". The check under "Closing references (script)" below enforces this.

**Default structure (only when the repo has no PR template):**

```bash
GH_TOKEN=$(<token-generator>) gh pr create \
  --base <default-branch> \
  --head "<branch>" \
  --title "[SUBJECT] Title" \
  --body "$(cat <<'EOF'
# Summary

Brief overview of what this PR does.

## Problem

What issue or need motivated this change.

## Solutions

What was done to address the problem. Reference key files/functions changed.

## Verification Steps

- Tests added/modified and their markers
- How to manually verify (if applicable)
- Build verification status

Closes #<plan-issue-number>
Closes #<master-issue-number>
EOF
)"
```

The trailing `Closes #` lines are how GitHub auto-closes the linked issue(s) on merge. Omit either line if the corresponding number wasn't captured — do not leave the literal `<plan-issue-number>` placeholder in the body.

#### Labels, Milestone, Board, Assignee and Reviewer (script)

The label, milestone, project-board, assignee and reviewer plumbing is code. After creating or updating the PR, choose the labels and the milestone (the judgment below), then run, from the sub-repo cwd:

```bash
~/code/.claude/scripts/pr-finish.sh <PR_NUMBER> --labels "label1,label2" --milestone "<milestone title>"
```

The script checks every name against the repo's real label and milestone sets BEFORE changing anything (an unknown name exits 3 and lists the valid names; re-run with valid ones), applies the labels and milestone (skipping any already present), adds the PR to the seam's `GitHub project board` with Status "In progress", assigns the seam's Bot identity (the documented FORBIDDEN response for App installation tokens is a logged skip, not a failure), and requests the seam's `PR reviewer` (skipped on `n/a`). A repo with no board, bot or reviewer skips that part with a note. Exit 4 means it could not run (no seam, no origin, or a `gh` call failed): STOP and report.

Judgment the model keeps:
- **Labels:** base them on **all changes on the branch** (the full `origin/<default-branch>...HEAD` diff, not just the latest push); add **all labels that apply**. Map the changed paths using the repo's **own module layout**, not a hardcoded `backend/`/`frontend/`: server-side code → a backend/server label; JS/HTML/CSS → a frontend label; migrations/model changes → a database label; test files → a testing label; Docker/CI/build config → an infrastructure label; docs → a documentation label; plus intent labels (`bug`/`enhancement`) inferred from the branch, commits and PR context. Only labels that exist in the repo's set are accepted, so list them first with `GH_TOKEN=$(<token-generator>) gh label list --repo <Repo slug>` if unsure.
- **Milestone:** choose **one**, by the nature and motivation of all changes on the branch: a bug fix or broken-behavior correction → a bug/maintenance milestone; new features, enhancements, refactors and architectural improvements → a feature/roadmap milestone. Use commit messages, branch name and PR context. If the repo declares no milestones, omit `--milestone` and note it in the final report.

#### Closing references (script)

After creating or updating the PR, verify GitHub's own parse of the body, from `~/code` or the sub-repo cwd:

```bash
~/code/.claude/scripts/pr-closing-check.sh <repo-dir> <PR_NUMBER> --expect <plan-issue-number>[,<also-closes>…][,<master-issue-number>] --fix
```

`--expect` lists exactly the issues this PR should close: `<plan-issue-number>`, every `<also-closes>` entry, plus `<master-issue-number>` only when `<is-final-phase>=true`, or `none` when no `Closes` line was added. Leaving an `<also-closes>` entry out of `--expect` makes `--fix` rewrite its `Closes` to `reference`. The script compares the PR's `closingIssuesReferences` with that set; for an unexpected issue it rewrites the closing keyword in the body to `reference` and re-checks. Exit 0 = exact match. Exit 1 = still wrong (a `MISSING` line means the `Closes` line was not written: fix the body and rerun; an unfixable `UNEXPECTED` is linked by hand or by a commit message: report it, never merge). Exit 4 = could not check: STOP and report.

#### Link the PR to the plan (script)

Right after the PR is created or updated, record its URL in the plan so the plans dashboard shows it before the PR merges. When Step 2c found a `<plan-file>`, run (any cwd; idempotent, so run it on every push):

```bash
~/code/.claude/scripts/plan-pr-link.sh add <plan-file> <PR_URL>
```

It adds the URL to the plan's `pr_urls:` frontmatter key. Exit 3 (no frontmatter), 2 (not a GitHub PR URL) or 6 (plan file locked or unwritable; non-fatal, rerun the command) is a warning to report, never a reason to stop the push. Skip when the PR has no plan (Step 2d no-plan PRs). Step 10's stronghold sync carries the plan edit.

#### After PR Creation

Output:
- The PR URL
- Branch name and number of commits
- One-line summary from each review subagent
- The UI judgment: `ui_change`, `ui_reason` and the screenshots status (`captured`, `not-ui` or `missing:<reason>`), plus the `<plan-dir>/screenshots/` folder path when images were captured (so they can be viewed locally if `SendUserFile` is unavailable). A `--no-record` caller reads these from here.

### 9b. UI Verification Screenshots (capture only; orchestrator level)

Images Step 7d-ii captured in this run, or `/run-plan`'s when they are newer than the head commit, are reused, not taken again. Run this step only when Step 7d-ii's answer is `yes` or `unsure` (the shared question in `~/code/.claude/ui-change-check.md`, judged by meaning, including admin-only pages). When it is `no`, skip it: the record passes `--screenshots not-ui`.

Capture the **implemented, built feature** with Playwright MCP, at **both a desktop viewport (1280px wide) and a mobile viewport (420px wide), always** — never desktop only, even when the feature is not mobile-specific:
- The Step 7d gate's UI suite already brought up the built stack for `<worktree>`; read its URL from the repo's **App URL** key (a worktree's port comes from the repo's stack-info command). If the stack is down, bring it up with the repo's built-UI start command; if it cannot be brought up, say so in the final report rather than skipping silently.
- Reach an authenticated view with the repo's **Test login** key (for app-main, the scoped `login-with-playwright` skill; an admin page needs an admin login). **`n/a` is never a reason to skip.** It usually means no login is needed locally: read the rest of that key's value for a local UI recipe, then the repo's Makefile (`dev-web*`, `local-up`, `dev-*` targets) and e2e config (a `page.route` mock layer such as `web/e2e/support/*Mocks.ts` can drive the UI with no stack). Seed any data the feature needs (an empty select or list means seed it, not give up), capture against the real local stack when one exists, and check the backend effects (`curl` the local API) as well as the pixels. Only when none of these work, say which of them you tried in the final report (a skipped capture was once reported as "no test login" without ever reading the Makefile).
- Capture each key state of the change (e.g. closed AND open for a modal, toggle or sheet). Use the final built UI, never a design mock.
- Stop any dev server you started for the capture (the repo's `make dev-web-stop`-style Commands target) before the stage ends; the chain watcher stops a closed session's leftovers only as a backstop.
- Save under `<plan-dir>/screenshots/` (gitignored in the stronghold; never commit images to the sub-repo), named `<state>-desktop.png` / `<state>-mobile.png`. Do NOT send them here: they are sent in Step 11.

### 10. Sync to stronghold

Steps 1–9 wrote the **push review file** (`<plan-dir>/reviews/push-review-<branch>.md`) and a **changelog** entry into the **stronghold** (`~/code`, remote `OWNER/stronghold`) — not the sub-repo. Persist them with the auto-sync script as the final action. **Do NOT improvise a raw `git push` / `git --git-dir=… push` for this, and do NOT pass `dangerouslyDisableSandbox`.**

Because Steps 1–9 run from inside the working sub-repo, first return to the stronghold root **as its own Bash call** (never compound `cd … && …`):

```bash
cd ~/code
```

Then run:

```bash
.claude/scripts/stronghold-sync.sh "<MESSAGE>"
```

- `stronghold-sync.sh` is declared in `sandbox.excludedCommands`, so it runs unsandboxed for the SSH push automatically — **no `dangerouslyDisableSandbox`** needed (the DDS flag forces an un-suppressible permission prompt; the exclusion achieves the same unsandboxed run silently).
- The script path-scopes its own staging and its safety guard refuses unless origin is `OWNER/stronghold` on `main`, so it only ever syncs the stronghold, never the sub-repo — safe to run from the `~/code` cwd even though the sub-repo work happened elsewhere.
- Keep `<MESSAGE>` free of `;` `&&` `||` `$(` and backticks (the compound-command / substitution guard hooks inspect the whole invocation). Use a scoped message, e.g. `plans(<repo>): git-push <branch> push review + PR #<N>`.
- End the final report with one line (not when `chain-launched`): `Tip: /clear before the next skill (e.g. /gmas after merge) — the PR, commits and review file hold all state, so a fresh context loses nothing and cuts token spend.`

### 10b. Result record (after Step 10's sync, just before the final report or handoff text)

The record is written after the sync so it also proves the sync finished. Manual runs write it too; it does nothing without a chain. Run it as its own Bash call (the absolute path works from any cwd), with `<repo>` the `Plans bucket` value and `<plan-name>` the basename of the `<plan-file>` found in Step 2c. Write the one that matches how the run ended:

- **"Split in a new session"** (Step 7e), after the handoff file exists and Step 10's sync finished:

  ```
  ~/code/.claude/scripts/stage-result.sh write --stage git-push --result split-handoff --plan <repo>/<plan-name> --reason "<one line: PR over the size ceiling, split handed to a new session>" --handoff ~/code/plans/<repo>/<open|completed>/<topic>/split/split-handoff.md
  ```

- **PR created or updated** (Step 9 finished), unless the run was called with `--no-record`:

  ```
  ~/code/.claude/scripts/stage-result.sh write --stage git-push --result pr-opened --plan <repo>/<plan-name> --reason "<one line: PR opened or updated>" --pr <PR_NUMBER> --ui-change <yes|no|unsure> --ui-reason "<the one-line Step 7d-ii reason>" --screenshots "<captured|not-ui|missing:reason>"
  ```

  Pass Step 7d-ii's answer as `--ui-change` and `--ui-reason`. `--screenshots` is `captured` when Step 9b saved images, `not-ui` when the answer was `no`, and `missing:<one-line reason>` when the answer was `yes` or `unsure` and the capture failed (say why in the final report too). Never pass `--branch`, `--repo-dir` or `--head`: the writer fills `branch`, `repo_dir` and `head` itself from the plan and the checkout, for typed and chain-launched pushes alike, and checks that the PR head is that `head`. A `--no-record` caller (`/pr-review-fixer`) writes none and reads the PR number, `ui_change`, `ui_reason` and screenshots status from the final report, which therefore always names all four (also for a typed run).

- **Stronghold landed** (Stronghold mode, only after `stronghold-land.sh land` exited 0), unless `--no-record`:

  ```
  ~/code/.claude/scripts/stage-result.sh write --stage git-push --result ready --plan <repo>/<plan-name> --landed-sha <landed-sha>
  ```

  `<repo>` is `stronghold` and `<landed-sha>` is the 40-hex commit `stronghold-land.sh` put on `main` (it prints it). A stronghold run never writes `pr-opened` (there is no PR); a sub-repo run never writes `ready`. The writer refuses `ready` unless a landing record names this branch, this plan and the sha, and the sha is on `origin/main`.

- **UI stop** (Step 7d-ii, `chain-launched` or the `chain-unclear` stop), after Step 10's sync, with the judgment and reason from Step 7d-ii (`yes` or `unsure`):

  ```
  ~/code/.claude/scripts/stage-result.sh write --stage git-push --result needs-user --plan <repo>/<plan-name> --reason "<one line: the branch changes the UI, so the user must run /git-push>" --wait ui-push --ui-change <yes|unsure> --ui-reason "<the one-line Step 7d-ii reason>"
  ```

- **One-PR key stop (Step 7e)**: the reason is one of these two fixed lines with nothing pasted into it; the key's reason or error goes only in the final report. Use the first for a `valid` key with an existing split and the second for an `invalid` key:

  ```
  ~/code/.claude/scripts/stage-result.sh write --stage git-push --result blocked --plan <repo>/<plan-name> --reason "plan says one PR but a split of this branch exists, see the one_pr key in the plan" --clears user
  ~/code/.claude/scripts/stage-result.sh write --stage git-push --result blocked --plan <repo>/<plan-name> --reason "plan one_pr is invalid, run plan-mark.sh one-pr" --clears user
  ```

- **`**BLOCKED**` verdict, or any STOP once `<plan-file>` is known** (fix rounds exhausted, a gate exit 2, 3 or 4 or a missing result file, a STOP in Steps 2c to 9 such as a failed `pr-finish.sh` or `pr-closing-check.sh`):

  ```
  ~/code/.claude/scripts/stage-result.sh write --stage git-push --result blocked --plan <repo>/<plan-name> --reason "<one line: what stopped the run>"
  ```

  Self-clearing blocks: add `--retry outside-check` only when every failing check is in files the plan's own changes did not touch, `--retry low-memory` only after `wait-capacity.sh` itself gave up, `--retry lock-busy` only for a lock another process holds; never for a question, a decision, a failing check in the plan's own changes, or an unclear cause.

  A stop Claude can clear in a fresh run (a Stronghold-mode conflict that does not resolve or a fourth "main moved", or a merge made at Step 0 that fails) adds `--clears claude --repair rerun-stage` (never with `--retry`); everything that needs the user keeps the plain record (add `--clears user` for a decision, sign-in, secret, hardware, protected file or permission denial). Work of this push that is left and the same session can finish (a review fix, a missing record, an unsynced file) adds `--clears claude --repair finish-own-work`. The shared rule, `~/code/.claude/stage-stopping.md`: never end by telling the user a command Claude may run.

  ```
  ~/code/.claude/scripts/stage-result.sh write --stage git-push --result blocked --plan <repo>/<plan-name> --reason "<one line: the work left>" --clears claude --repair finish-own-work
  ```

- **A question the user declines or dismisses once `<plan-file>` is known** (the plan-branch mismatch question in Step 2c, a design-decision question, the default-branch confirmation, the capacity question of Step 7d; "Abort push" in Step 0 comes before the plan is known and writes none):

  ```
  ~/code/.claude/scripts/stage-result.sh write --stage git-push --result needs-user --plan <repo>/<plan-name> --reason "<one line: which question the user declined>"
  ```

  Two of these stops add `--cause`, so the chain can answer them with a fresh push (`chain-resume`) once the cause is gone. The merge-conflict question above (the two sides truly disagree and the user declines, dismisses or leaves it unanswered):

  ```
  ~/code/.claude/scripts/stage-result.sh write --stage git-push --result needs-user --plan <repo>/<plan-name> --reason "<one line: the merge conflict question the user declined>" --cause merge-conflict
  ```

  And the Chain check stop (`chain-unclear`, reason "chain authority could not be confirmed"):

  ```
  ~/code/.claude/scripts/stage-result.sh write --stage git-push --result needs-user --plan <repo>/<plan-name> --reason "chain authority could not be confirmed" --cause chain-check
  ```

  The same record (no `--wait`) is written when Step 8's last check stops a chain-launched run, with the reason "chain authority withdrawn" or "another push of this branch happened first".

No record on these paths: a STOP before the plan file is known (the Branch Guard STOPs such as `kind=none` or an `--assert` mismatch, Step 0's STALE or other precheck failure (a stop from the merge Step 0 makes once the plan folder matched is not one: it writes its record), an empty diff in Step 1, and Step 2's `plan-folder.sh` failure all happen before `<plan-file>` exists), a plan-less push (no `<plan-file>`), "Split now, in this session" (the `/split-pr` run it starts writes its own records), a gate exit 75, INTERRUPTED result or reap relaunch (not an end), and a `--no-record` call. The absence of a record means a chain stops.

Exit 0 = written. Exit 7 = written but downgraded to `blocked` because a claim failed (for example a handoff file that does not name the head commit, or a PR head that is not the recorded head): relay the reason printed on stderr in one line. Any other non-zero exit (2, 4, 6) = no record exists: report `result record not written (exit N): <stderr line>` in one line. A failed or missing write never fails, retries or changes this skill's own work, and no record means a chain stops, never that it continues.

### 11. Send UI Screenshots (the very last action — only when Step 9b captured any)

After the final report and the `/clear` tip line are printed, send every desktop and mobile screenshot saved in Step 9b with `SendUserFile` (the main path; it exists only in a session launched with Remote Control), one call per image (desktop then mobile for each state). When the tool is absent or not connected, send nothing and print one line: `Screenshots not sent (SendUserFile unavailable); view them in <plan-dir>/screenshots/.` Nothing else is printed or run after this step.

## Important Notes

Novel rules not stated elsewhere in this file:
- If there are uncommitted changes, warn the user and require them to commit, or `git stash`, the changes before the full gate runs (Step 7d refuses a dirty tracked tree, so the push could never pass the hook; untracked files are ignored by the gate).
- All subagent launches must be in a single message for true parallelism.
- **Orchestrator turn discipline** (this main context routinely reaches 270k+ tokens and every turn re-reads it): keep status lines to one sentence; do not re-narrate findings that already sit in the coordinator JSON or the push-review file; Read the diff and review artifacts once and reuse them; wait for background jobs by completion notification or `wait-for.sh`, never with `echo` or sleep turns; batch independent Bash/Read calls into one message. None of the review, fix, gate or push steps are skipped or shortened.
- If a subagent fails to return valid JSON (or its output file is missing/unreadable), treat it as FAIL with a note about the parse error.

Everything else governing this workflow is fully specified at its point of use — see: reviewer-vs-gate trust boundary (Step 7d), never push to the default/`master` branch / never force-push (Step 8), push review file location (Step 5), DD resolution requirement (Step 7a), the shared `fix_round` cap (Steps 7c/7d, via `next-round`), `/run-review` subagent delegation (Steps 6/7b), and the coordinator's conflict escalation (Step 4a).
