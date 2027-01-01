---
name: run-plan
description: Execute all remaining steps of a plan autonomously - each step runs /next-step-taker in a Sonnet subagent while the orchestrator commits and loops, stopping only on blockers or when finished, then prints the /git-push command. Use for "run the plan", "execute all steps", "keep going until done". Argument is the plan name or <repo>/<plan-name>.
argument-hint: plan-name
---

# Run Plan Skill

Autonomously execute all remaining steps of a plan. The **main agent is an orchestrator only** — it reads the plan, delegates each step to a subagent running `/next-step-taker`, commits, and loops. It never directly edits implementation files, runs tests, or runs build/container commands.

## Repo Config (seam)

This skill is repo-agnostic. Read the **working repo's `## Claude Config`** section (schema in `~/code/CLAUDE.md`; filled-in reference example in `~/code/app-main/CLAUDE.md`) for every repo-specific value, and refer to those keys below rather than hardcoded commands, paths, or ports:

- **Default branch** — the protected trunk the Branch Guard and diff-scope checks use.
- **Container runtime** — how to run containerized/build commands and any shell setup they need.
- **Commands** table — the **Integration tests**, **UI tests**, **JS/unit tests**, and **Build** rows used for validation and the final suite.
- **App URL** — the running-app URL used for the UI verification screenshot.
- **Test login** — the login mechanism used to reach an authenticated view for the screenshot; `n/a` is never a reason to skip it (for app-main this is a scoped `login-with-playwright` skill + seeded creds; that helper stays per-repo — reference it via this key, don't inline any repo's credentials).
- **Plans store (central)** — `~/code/plans/<repo>/{open,completed}/<topic>/`, where `<repo>` is the value of the working repo's `Plans bucket` seam key (a missing key means STOP and report it; plans about `~/code` itself use the literal bucket `stronghold`) and `<repo-dir>` is the working repo's directory name (the basename of its primary clone under `~/code`), which is what is passed to `wt-resolve.sh` and `plan-folder.sh` and used in `~/code/<repo-dir>` paths. Active plans live under `open/<topic>/`; finished topics under `completed/<topic>/`. Per-plan `reviews/`, `research/`, `mocks/`, `screenshots/`, and transient `tmp/` are subfolders of the plan's `<topic>/` dir.

If a key is absent (seam not fully rolled out for that repo), degrade gracefully: fall back to the ambient value and note the assumption rather than erroring.

## Chained choices: policy

Before the first design question, run `~/code/.claude/scripts/stage-chain.sh policy <repo>/<plan-name>` as its own Bash call; an early denial is retried up to 5 times about 15 s apart, then every question is asked as today. When it exits 0 and prints `technical_choices` exactly `"claude"`, a design question about how to build something follows `~/code/.claude/chained-choices.md`: take the recommended option and write the choice, reason and alternatives into the plan's "Decisions made while planning"; a question in an ask category (looks or behaviour, cost, security or access, losing data, a protected file, a self-contradicting request, one PR versus split when parts deploy separately; unsure counts as ask) is still asked. Any other answer: ask every question as today.

## Branch Guard

Resolve `<worktree>` and `<plan-branch>` **once**, before delegating any step, by running `~/code/.claude/scripts/wt-resolve.sh <repo-dir> --plan <plan-file> [--assert]` (~/code/.claude/worktree-discipline.md → Worktree Discipline, part (1); it reads the plan's `branch:` and `worktree:` frontmatter, verifies them against `git worktree list --porcelain`, and prints JSON with `kind`, `worktree_abs`, `worktree_rel` and `problems`; the script header documents the rules). This skill never runs `git checkout` or `git switch`.

1. **Plan has `branch:`:** use the script's `<worktree>` (`kind=linked` gives the worktree path; `kind=primary` the primary clone `~/code/<repo-dir>`; a Default-branch plan never gets a worktree, so `<worktree>` is `~/code/<repo-dir>`; a `repo: stronghold` plan with `branch:` resolves like any sub-repo plan (`kind=linked`, a stronghold worktree), and only a stronghold plan with no `branch:` (plans and notes only) works in `~/code` itself). If `kind=none` (the branch is checked out nowhere), create it via `make wt-new REPO=<repo-dir> BRANCH=<plan-branch>` (`REPO=stronghold` for a stronghold plan) from `~/code` (own Bash call, orchestrator only), then re-run the script; `has no worktree support` means silently fall back to the primary clone, any other failure means STOP and report. Write `worktree:` back into the plan frontmatter when found or created.
2. **Plan has no `branch:` (older plan)** and the primary clone is on the repo's **Default branch** (`main`/`master`): the plan has no feature branch yet. Follow `/plan-creator`'s Branch Guard (fetch `origin/<default>`, confirm via `AskUserQuestion`, `make wt-new`, the `has no worktree support` fallback) before delegating, then write `branch:` and `worktree:` into the frontmatter. This also holds for a `repo: stronghold` plan with no `branch:` that still has code steps: create the worktree with `make wt-new REPO=stronghold BRANCH=stronghold/<topic>` and write `branch:` and `worktree: stronghold/.claude/worktrees/<slug>` (a stronghold plan with no code steps stays branchless). If the primary is on a feature branch, `<plan-branch>` is that branch and `<worktree>` is `~/code/<repo-dir>`; backfill `branch:`.
3. **After resolving (any case), assert** with `git -C <worktree> branch --show-current` (use bare `git ...` instead when `<worktree>` is already the cwd (e.g. `~/code` for stronghold plans) — a redundant `-C` is blocked by a hook) that it equals `<plan-branch>`; on a mismatch STOP and report back (`wt-resolve.sh --assert` does the same check; it exits 3 on a mismatch). Never check out. A stale `worktree:` value (the script reports `stale-worktree`) is overwritten with the script's `worktree_rel`, or dropped when the plan has no worktree.

Expand `~` in `<worktree>` to the full absolute home path before injecting it into any prompt (Edit/Write do not expand `~`).

## Sandbox Rules

- **Git commands** (`git add`, `git commit`, `git status`, `git diff`, etc.): run in **default sandbox** — never use `dangerouslyDisableSandbox`
- **Container runtime commands** (the repo's docker/container/build/`make`-style targets): use `dangerouslyDisableSandbox: true` (the Docker socket / container runtime requires it)
- **`grep`**: read-only — run **bare and sandboxed** (`grep ...` as the first token, no compounding/`awk`/`sed` wrapper); **never** set `dangerouslyDisableSandbox` on grep (it forces an un-suppressible prompt; the bare form is allowlisted via `Bash(grep:*)`)
- Subagent prompts must include these rules so subagents follow them too

## Workflow

Every ending of this skill, a blocker report, a Branch Guard STOP or a declined question included, runs Step 4's sync and then Step 5's result record before the final text is printed; only the handoff block is COMPLETE-only.

### Step 1: Locate and Read the Plan

- **Argument forms:** `<plan-name>` or `<repo>/<plan-name>`. A `<repo>/` prefix (a `Plans bucket` value, e.g. `app-main/soft-delete-trash-api`) fixes the working repo regardless of session context: it is the `~/code/<dir>` whose `Plans bucket` equals the prefix (identical to the directory name in every current repo), or `~/code` for `stronghold`. Match only the part after the slash as the plan name below.
- Resolve the plan in the central **Plans store**: take `<repo>` from the working repo's `## Claude Config` `Plans bucket` key (plans about `~/code` itself use `stronghold`). Then find the plan matching **$ARGUMENTS** at `~/code/plans/<repo>/open/<topic>/<name>.md` — search `open/` FIRST, then `~/code/plans/<repo>/completed/<topic>/<name>.md`
- Derive `<topic>` from the plan file's parent directory name (e.g., if the plan is at `~/code/plans/<repo>/open/auth/login-flow.md`, `<topic>` is `auth`)
- Get scope and progress with `~/code/.claude/scripts/plan-status.sh <repo>/<plan-name>` (plan path, frontmatter, steps with checkbox progress, next incomplete step). The orchestrator does not read the whole plan: each executor reads its own step.
- Total steps and complete-vs-remaining come from that output's `progress:` line and per-step `done` column
- **Resolve `<plan-branch>` and `<worktree>`** per the Branch Guard above, **before** delegating any step. Subagents must never create a branch or worktree.
- Report to user: "Found N remaining steps out of M total. Starting from Phase/Step X (branch `<plan-branch>`, worktree <worktree-or-primary>)."

### Step 2: Execution Loop

For each remaining incomplete step, the main agent orchestrates:

#### 2a. Spawn Execution Subagent

Launch a subagent via the Agent tool with `model: "sonnet"` and this prompt pattern (the executor's own validation, review and fix sub-subagents inherit that model unless `/next-step-taker` pins one):

```
Run /next-step-taker for the plan "<plan-name>".

The next incomplete step is Step N: <step name>.

WORKTREE DISCIPLINE (critical): The working branch for this plan is `<plan-branch>`, checked out at `<worktree>`. Before reading or editing any file, running a build/test, or committing, run `git -C <worktree> branch --show-current` (bare `git branch --show-current` when `<worktree>` is already the cwd, e.g. `~/code` for stronghold plans — a redundant `-C` is blocked by a hook). Bash cwd does not persist between calls: use `git -C <worktree>` for every git command and absolute paths under `<worktree>` for everything else (builds/tests: `make -C <worktree> <target>` or `--project-directory <worktree>`, never a prior `cd`). If it is **not** `<plan-branch>`, **STOP and report back** to the orchestrator. **NEVER** run `git checkout`, `git switch`, or any command that creates a branch or worktree (`git checkout -b`, `git branch <name>`, `git worktree add`) to fix it. Edit sub-repo files only by absolute path under `<worktree>`; plans, reviews and the changelog stay under `~/code/plans` and `~/code/changelog`. Whatever the reason the branch is wrong (including `<plan-branch>` being checked out in another worktree), STOP and report back; never retry, force, or create a new branch. (Canonical rule: ~/code/.claude/worktree-discipline.md → Worktree Discipline.)

Important overrides for this run:
- Do NOT pause at the end to ask the user — complete the full workflow (execute, validate, review, fix, update tracking) and return your final report.
- Follow all CLAUDE.md guidelines.
- Context budget (every turn re-reads your whole context): read the plan ONLY via `~/code/.claude/scripts/plan-status.sh <repo>/<plan-name> --step N --with-context`, then `Read` with offset/limit on your step's lines before ticking checkboxes; never `cat`/`sed`/`Read` the whole plan. Send any command output you expect to exceed ~50 lines to a `/tmp/claude/...` file and read it with a limit or `grep -m`; batch independent reads into one message.
- Use dangerouslyDisableSandbox: true for the repo's Container-runtime commands only (docker/container/build/make-style targets). Never for git commands.
- CRITICAL: Never dismiss a test failure as "pre-existing" or "flaky" because the test file wasn't modified on this branch. Current changes can break tests indirectly (shared fixtures, CSS/selector changes, templates, timing, imports). For every failure: (1) read the traceback, (2) check if branch changes could affect the failing path, (3) fix if related, (4) if unrelated to the branch, rerun in isolation 2-3 times to characterize it, then HARDEN the test against the most plausible race (readiness wait, deterministic interaction) even when it won't reproduce or the cause is uncertain — never stop at "report" or re-run-and-hope.
- Test fixtures: build a token-shaped value at run time from parts (a prefix plus a generated tail); never commit a literal (the pre-commit hook refuses it).
```

The subagent handles the entire next-step-taker workflow internally:
1. Execute the step (read files, implement changes)
2. Validate (build, tests via its own sub-subagents)
3. Review pipeline (2 parallel review subagents + fix subagent)
4. Update plan tracking (checkmarks, dates)
5. Return its final report (what changed, validation results, review findings)

#### 2b. Evaluate Subagent Result

The main agent reads the subagent's report and decides:

**Auto-continue** when ALL of these are true:
- Validation passed (build clean, tests green)
- Review pipeline returned all PASS or all findings were fixed
- No unresolved items requiring user decisions

**Stop and ask** when ANY of these are true:
- Test failures that couldn't be auto-fixed
- Review has UNRESOLVED findings (require user decision)
- Fix subagent returned `VALIDATION: FAIL`
- The step's plan instructions were ambiguous
- The plan's `finished` flag was set to `true` (all steps done)

**Protected files.** Before you offer the user a fix that edits an existing file under `~/code/.claude`, look the file up in the `Edit(...)` entries of `permissions.deny` in `~/code/.claude/settings.json`: never offer an edit no session can make. When an edit is refused for that reason, never work around it (no Bash rewrite, no settings change). Look for a design that leaves the protected file alone: if it stays within what the plan and the user already decided, use it; if it changes a choice the user made, ask again with `AskUserQuestion`, that design first. Write the `blocked` record only when no such design exists. *Why:* a chained build offered an edit to `plan-status.sh`, the user picked it, it was refused, and the chain stopped although `plan-mark.sh` could take the same change (2026-12-29).

#### 2c. Smoke Test After UI-Affecting Steps

If the completed step changed frontend code (JS, templates, CSS) or test locators/selectors, run a quick UI smoke test against built assets before committing, directly from the orchestrator (no subagent): `~/code/.claude/scripts/run-suite.sh --expect-branch <plan-branch> <worktree> <make target of the repo's UI tests command> [VAR=value ...]`, scoped to a small subset (a marker or low worker count; Commands table → UI tests). It prints a compact PASS/FAIL result with the failing test ids and keeps the full output file only on failure.

If the smoke test fails, enter the **Test Fix Loop** (Section 2e) before committing. If it passes, proceed to commit.

#### 2d. Commit (via subagent)

Spawn a **commit subagent** (Agent tool with `model: "sonnet"`: staging, a commit message and hook-fix loops are mechanical, and unpinned commit agents otherwise inherit the session's Opus) to handle the entire commit workflow. The main agent must never load or execute `/git-commit` itself — doing so pulls staging, diff analysis, message drafting, and pre-commit hook fix loops into the main context window.

```
Commit the current changes using /git-commit.

WORKTREE DISCIPLINE (critical): The working branch for this plan is `<plan-branch>`, checked out at `<worktree>`. Before reading or editing any file, running a build/test, or committing, run `git -C <worktree> branch --show-current` (bare `git branch --show-current` when `<worktree>` is already the cwd, e.g. `~/code` for stronghold plans — a redundant `-C` is blocked by a hook). Bash cwd does not persist between calls: use `git -C <worktree>` for every git command and absolute paths under `<worktree>` for everything else (builds/tests: `make -C <worktree> <target>` or `--project-directory <worktree>`, never a prior `cd`). If it is **not** `<plan-branch>`, **STOP and report back** to the orchestrator. **NEVER** run `git checkout`, `git switch`, or any command that creates a branch or worktree (`git checkout -b`, `git branch <name>`, `git worktree add`) to fix it. Edit sub-repo files only by absolute path under `<worktree>`; plans, reviews and the changelog stay under `~/code/plans` and `~/code/changelog`. Whatever the reason the branch is wrong (including `<plan-branch>` being checked out in another worktree), STOP and report back; never retry, force, or create a new branch.

Commit ONLY the sub-repo source changes; do NOT stage stronghold files under ~/code/plans or ~/code/changelog.

Follow all CLAUDE.md guidelines.
Never use dangerouslyDisableSandbox for git commands.
```

**Why a subagent:** `/git-commit` involves reading diffs, generating messages, and potentially multiple pre-commit fix iterations — all of which pollute the orchestrator's context if run inline. The subagent absorbs this work and returns only a short summary.

#### 2e. Test Fix Loop (when tests fail)

When any test run (smoke test, final suite, or step validation) reports failures:

1. **`run-suite.sh`** (run by the orchestrator) keeps the full output in `/tmp/claude/suite-*.txt` when a run fails and prints the failing test ids
2. **Main agent reads that output file** (the path is printed) to understand failure count and patterns
3. **Fix subagent** is spawned with:
   ```
   WORKTREE DISCIPLINE (critical): The working branch for this plan is `<plan-branch>`, checked out at `<worktree>`. Before reading or editing any file, running a build/test, or committing, run `git -C <worktree> branch --show-current` (bare `git branch --show-current` when `<worktree>` is already the cwd, e.g. `~/code` for stronghold plans — a redundant `-C` is blocked by a hook). Bash cwd does not persist between calls: use `git -C <worktree>` for every git command and absolute paths under `<worktree>` for everything else (builds/tests: `make -C <worktree> <target>` or `--project-directory <worktree>`, never a prior `cd`). If it is **not** `<plan-branch>`, **STOP and report back** to the orchestrator. **NEVER** run `git checkout`, `git switch`, or any command that creates a branch or worktree (`git checkout -b`, `git branch <name>`, `git worktree add`) to fix it. Edit sub-repo files only by absolute path under `<worktree>`; plans, reviews and the changelog stay under `~/code/plans` and `~/code/changelog`. Whatever the reason the branch is wrong (including `<plan-branch>` being checked out in another worktree), STOP and report back; never retry, force, or create a new branch.

   Fix the following UI/integration test failures. The full test output is at:
     <path-to-temp-file>
   Read this file to understand all failures, then fix them.
   <include user decisions if any were provided>
   CRITICAL: Never dismiss a failure as "pre-existing" — check if branch changes could affect the failing path indirectly (shared fixtures, CSS, templates, timing, imports). If unrelated, rerun in isolation 2-3 times to characterize it, then harden the test against the most plausible race even if it won't reproduce or the cause is uncertain.
   After fixing, run the repo's Build command and JS/unit tests command (from its Commands table) to verify JS changes.
   Do NOT run the full test suite — just implement fixes.

   CRITICAL: Every Bash call that runs a Container-runtime command (docker/container/build/make-style target) MUST set dangerouslyDisableSandbox: true.
   Example:
     Bash(command: "<repo Build command> > \"/tmp/claude/build.txt\" 2>&1", dangerouslyDisableSandbox: true)
   ```
4. **Re-run the same `run-suite.sh` command** (a new output file is written on failure)
5. **Repeat** up to 3 iterations. If failures persist after 3 rounds, stop and report to user.
6. **Clean up temp files** — delete all temp test output files once tests pass or the loop exits.

### Step 3: Completion

When all steps are done or the plan is marked finished:

1. **Determine frontend scope.** Run `git -C <worktree> diff origin/<default-branch>...HEAD --name-only` (bare `git` when `<worktree>` is the cwd, per the Branch Guard; using the repo's **Default branch**) to check whether the branch touched any JS, template, or CSS files. Store this as `<touched-frontend>` — it gates both the UI subagent below and the screenshot step.
2. **Run the full test suite via `run-suite.sh`** — sequentially, never simultaneously:
   - Read capacity first (`make -C ~/code wt-capacity REPO=<repo-dir>`, its own Bash call, output redirected to `/tmp/claude/wt-capacity-<repo-dir>.txt`, then Read it and delete it); if `suites_ceiling` is 0, AskUserQuestion (never a sleep loop) before the final suite; if `suites_ceiling` is `n/a` there is no gate, proceed.
   - Run the integration suite directly: `~/code/.claude/scripts/run-suite.sh --expect-branch <plan-branch> <worktree> <make target of the repo's **Integration tests** command> [VAR=value ...]` (no subagent: it prints a compact result and keeps the full output file only on failure).
   - After it completes, if `<touched-frontend>` is true, run the UI suite the same way (the make target of the repo's **UI tests** command). If `<touched-frontend>` is false, skip this and note "UI suite skipped — no frontend files changed" in the final report.
   - **Always use the repo's declared UI tests command** when the UI subagent runs — for some stacks this must run against pre-built assets, never a dev server (use whatever "built" UI target the repo's Commands table specifies).
   - `run-suite.sh` is declared in `sandbox.excludedCommands`, so no `dangerouslyDisableSandbox` is needed. A Commands-table entry that is not a single `make` target (for example `a && b`) is run as separate `run-suite.sh` calls.
   - Read the printed result to decide pass/fail; Read the kept output file only for the failures it names.
   - **Investigate every failure** — never dismiss a failure as "pre-existing" or "flaky" because the test file wasn't modified on this branch. Current changes can break tests indirectly (shared fixtures, CSS/selector changes, templates, timing, imports). For each failure: read the traceback, check if branch changes could affect the failing path, and fix it. If it's unrelated to the branch (isolation reruns 2-3 times), still harden the flaky test (see CLAUDE.md → Test Failures) — never leave it as-is.
3. If failures exist, enter the **Test Fix Loop** (Section 2e). Stamp the verify step: before running the suites (item 2), run `~/code/.claude/scripts/plan-mark.sh <repo>/<plan-name> start <N>` for the "Verify All Tests Pass" step `<N>` and re-Read the step's line range afterwards (plan-mark replaced the file). Once the final suite passes, tick the plan's "Verify All Tests Pass" boxes (and any Finished Flag edit), then run `~/code/.claude/scripts/plan-mark.sh <repo>/<plan-name> done <N>` after the last plan edit (no plan Edit follows without a re-Read), and run `~/code/.claude/scripts/plan-status.sh <repo>/<plan-name> --verify` (exit 5 means unticked boxes remain: fix them before reporting) and `~/code/.claude/scripts/plan-mark.sh <repo>/<plan-name> box-check` (exit 8 means a ticked `(gap: ...)` box, a bad `(not possible|not needed: ...)` marker, or an invalid one_pr key (ask the user; never remove it): fix it before `finished: true`). Planned tests or behaviour not done are done now, or the box stays open as `- [ ] ... (gap: <what is left>)` and the step is not complete; work that is impossible or pointless is `[~] ... (not possible: <reason>)` or `(not needed: <reason>)`. A check only the PR's CI can make is not a reason to leave the plan unfinished: record it as `next-step-taker` → "Tick the Step's Body Boxes" says, then finish. A stamp failure never blocks: plan-mark exit 6 is retried once, exits 3 and 5 are reported in one line without retry, any other non-zero is reported, then continue (same handling as `next-step-taker`). **`done N` exit 8 is not a stamp failure and blocks:** write the missing work, or leave the step open with the box marked `(gap: ...)`, before continuing; never report it and pass over it.
4. **UI Verification Screenshot.** If `<touched-frontend>` is true, do the following before the final report; otherwise skip to the next item. Capture and provide a Playwright screenshot of the **actual built feature** so the user sees the rendered result, not just a green suite. This catches what tests miss (e.g. CSS that compiles and passes assertions but renders invisibly).
   - The UI-tests run above already rebuilt and brought up the stack with built assets, so the app is live at the repo's **App URL** — capture against that state.
   - Use the repo's **Test login** mechanism to reach an authenticated view (for app-main this is the scoped `login-with-playwright` skill). `n/a` or "behind Access" is never a reason to skip: follow `/git-push` Step 9b's recipe (the key's own note, the Makefile's `dev-*`/`local-up` targets, a dev identity, an e2e mock layer, a throwaway database) and seed the data the change needs. Capture the key state(s) of the change (e.g. open AND closed for a toggle/sheet) at **both a desktop viewport (1280px wide) and a mobile viewport (420px wide), always** — never desktop only, even when the feature is not mobile-specific.
   - Save under `~/code/plans/<repo>/open/<topic>/screenshots/` (gitignored), named `<state>-desktop.png` / `<state>-mobile.png`. Do NOT send them yet: Step 5's UI approval sends them (a branchless `stronghold` plan's are sent in Step 6).
   - Stop any dev server you started for the capture (the repo's `make dev-web-stop`-style Commands target) before the stage ends; the chain watcher stops a closed session's leftovers only as a backstop.
   - The image MUST be of the implemented feature, NOT the upfront design mock. If the app cannot be brought up after trying all of these, the build is **blocked**, not complete: write Step 5's `blocked` record naming what was tried.
5. **Clean up** all temp test output files.
6. **Delete all files in the plan topic's `tmp/`** — this is the subagent communication directory created during the run; it is not needed after completion. Note: when the final step set the plan `finished: true`, next-step-taker performs the lifecycle move by running `.claude/scripts/plan-lifecycle.sh complete <repo> <topic>` (never a hand-typed `git mv`), which moves the WHOLE `~/code/plans/<repo>/open/<topic>/` → `~/code/plans/<repo>/completed/<topic>/` (topic-as-unit) and closes the topic's issues. Expect the topic dir (and its `tmp/`) to now live under `completed/<topic>/`; resolve the `tmp/` path accordingly.
7. Report final summary:

```
Plan "<name>" — COMPLETE

Steps completed this run: X
Total steps: Y
Test results: integration PASS/FAIL, UI PASS/FAIL/SKIPPED (no frontend changes)

All changes committed.
```

The exact `/git-push` command follows this report in the final Handoff block (after Step 4's sync).

If failures persist after the fix loop, report them and stop for user guidance.

### Step 3b: Final Review (only a COMPLETE `repo: stronghold` plan with no `branch:`)

A sub-repo plan, and a stronghold plan with `branch:`, gets its whole-change review in `/git-push`: skip this step for them. A branchless stronghold plan (plans and notes only) has no push stage, so it gets the same review here, after the suites pass and before Step 4. The per-step syncs may already have put the work on `main`: this review finds problems after they land, and fixes go in as new commits.

1. **List the changed files.** The union of the files each step's subagent reported as changed; for steps done in an earlier session, take them from the plan's steps and `git log --name-only` since the plan's first `**Started:**` stamp, keeping only files a step names. Files only, stronghold-relative, deleted ones included; leave out `changelog/` and files only another session changed. A plan that changed no code lists its plan file.
2. **Save the diff.** `<base>` = `git rev-list -1 --before="<first Started stamp>" main`. Write `git diff <base> -- <files>` to `<plan-dir>/tmp/final-review.diff` (`<plan-dir>` = the plan's current folder, usually `completed/<topic>/` by now). `main` is shared, so the diff can hold another session's edits to the same files: tell the reviewers what the plan was for and to judge only its work.
3. **Review** with `/git-push`'s panel: launch the 5 subagents of `~/code/.claude/skills/git-push/SKILL.md` Step 3 (same table, prompts, `subagent_type: "reviewer"`, `model: sonnet`), giving them the diff file and `<plan-dir>/tmp/` as their output folder. Then merge the findings with `python3 ~/code/.claude/scripts/lib/review_tools.py coordinate <plan-dir>/tmp --out /tmp/claude/coordinator-<plan-name>.json`.
4. **Fix.** One fix subagent applies the mechanical findings. Ask design decisions with `AskUserQuestion`, recommendation first; one the user declines ends the run as `needs-user`. Rerun the affected suites through `run-suite.sh`, commit (Section 2d), then re-run only the reviewers that failed on the new diff. At most 2 fix rounds; a critical or major finding left after that is a blocker.
5. **Write `<plan-dir>/reviews/<plan-name>-final-review.md`**, replacing an older one, in exactly this shape (`stage-result.sh` reads it). `Verdict: CLEAN` only when no critical or major finding is open, otherwise `Verdict: BLOCKED`. Include files the fixes changed.

   ```markdown
   # Final review: <plan-name>

   Verdict: CLEAN

   ## Files changed

   - `<path of a changed file>`

   ## Findings

   - <finding>: fixed in <short sha>, or "none"
   ```

6. **Judge the UI** on the final diff, as in Step 5's "any other plan" bullet but with the diff command `git diff <base> -- <files>`. For `yes` or `unsure`, run Step 4's sync first, then capture the affected screen at 1280px and 420px wide into `<plan-dir>/screenshots/` (images must be newer than the last commit of the changed files; Step 3.4 images that are older are taken again). Step 6 sends them.

### Step 4: Sync to Stronghold (final step — always run)

After the execution loop finishes (all steps done or plan marked finished) and the completion report is produced, commit + push the stronghold plans-store / changelog changes to `main` via the central sync script (see `~/code/CLAUDE.md` → "Stronghold Auto-Sync (`.claude/scripts/stronghold-sync.sh`)"):

- Run `.claude/scripts/stronghold-sync.sh "<MESSAGE>"` — it is declared in `sandbox.excludedCommands`, so it runs unsandboxed for the SSH push automatically. Do **not** pass `dangerouslyDisableSandbox` (the DDS flag forces an un-suppressible permission prompt; the exclusion achieves the same unsandboxed run silently).
- `<MESSAGE>` = `plans(<repo>): run-plan <plan-name> tracking update` — fill in the resolved `<repo>` (the `Plans bucket` value) and the `<plan-name>` run this session.
- The script operates on the stronghold (`~/code`) regardless of your current working directory, stages only docs paths (`plans/ changelog/ misc/*.md` and root `*.md` except `CLAUDE.md`; never a blanket add; it lists any changed code it leaves behind), and **skips cleanly if nothing changed** — so it is always safe to call even if this run wrote nothing to the stronghold.
- This runs **once at the very end**, not per step. Each delegated `/next-step-taker` may itself call this same sync as its own final step; because the script is idempotent (it skips when nothing is staged), that redundancy is intentional and this end-of-run call is a cheap no-op if the per-step syncs already pushed everything.
- Do NOT open a PR or feature branch for this — the docs sync pushes direct to `main`. (This syncs only stronghold docs; code changes committed during the run, in a sub-repo or in a stronghold worktree, keep their own git-commit/`/git-push` flow, and stronghold code lands through `/git-push stronghold:<branch>`.)

### Step 5: Result Record, then Handoff (the record is written on every ending; the handoff is the final text output — always the last thing printed, only when the run completed; Step 6 then sends the screenshot files)

**Result record first.** It is written after Step 4's sync (so it also proves the sync finished) and just before the final text. Manual runs write it too; it does nothing without a chain. Run it as its own Bash call with `<repo>` the `Plans bucket` value and `<plan-name>` the plan basename. Write exactly one:

- **COMPLETE, a `stronghold` plan with no `branch:`** (after Step 3b and Step 4's sync; the script checks the final review and that every listed file is on GitHub's `main`):

  ```
  ~/code/.claude/scripts/stage-result.sh write --stage run-plan --result ready --plan <repo>/<plan-name> --ui-change <ui_change> --ui-reason "<ui_reason>" --screenshots <captured|not-ui|missing:reason>
  ```

  When it is downgraded with `not on GitHub's main`, run Step 4's sync once more and write the record again. If it is refused a second time, report it as a blocker; never drop a file from the list to get past the check.

- **COMPLETE, any other plan** (every sub-repo plan and every stronghold plan with `branch:`, the latter judged and screenshotted against its worktree branch head, and its record written with the branch). First judge the complete diff against `origin/<default-branch>` with the one shared question in `~/code/.claude/ui-change-check.md` (read it and the actual diff; judge by meaning, not file type). Delegate that read to one read-only subagent (`model: sonnet`) given the diff command (`git -C <worktree> diff origin/<default-branch>...HEAD`) and the file path, and ask it to return exactly two lines: `ui_change: yes|no|unsure` and `ui_reason: <one plain sentence: what a person will or will not notice>`. A missing or malformed answer, or a diff command that fails, counts as `unsure`. A reason that only names files, folders or languages is malformed: ask once more, then use `unsure`. For `yes` or `unsure`, get the **UI approval** below first. Then write (after an approval, append ` --ui-approved`; the script refuses a `yes` or `unsure` record without it):

  ```
  ~/code/.claude/scripts/stage-result.sh write --stage run-plan --result ready --plan <repo>/<plan-name> --ui-change <ui_change> --ui-reason "<ui_reason>" --screenshots <captured|not-ui>
  ```

  **UI approval** (this session shows what it built and the user approves it here; chained or not):
  1. **Capture after the last commit, yourself.** This orchestrator always takes its own screenshots of every changed state, desktop and mobile, after the last commit, into `<plan-dir>/screenshots/` (`<plan-dir>` = the plan's current folder); a subagent's screenshots are not relied on, and a capture older than the last commit is retaken, whatever `<touched-frontend>` says. Look at each one yourself first: a broken screen is fixed before it is shown. Capture first, then send, then ask (steps 2 and 3), then write the record. When the capture fails (the app cannot be run), write `needs-user --asked <declined|dismissed|unanswered> --screenshots missing:<reason>` when the user was asked anyway, otherwise `blocked` with the error; never a bare `needs-user`.
  2. Send them with `SendUserFile`, one call per image, and next to each state the plan's mock of it when there is one (a render of the tracked `.html`), captioned "built" or "mock". Without that tool, print the folder path.
  3. In plain language, say what changed on screen and anything that differs from the mock, then ask with `AskUserQuestion` (`header: "UI approval"`): **Approve and push** or **Change something**. Put your honest recommendation first.
  4. **Change something:** have a fix subagent make the change, rerun the affected suites, commit (Section 2d), judge the UI again, then start over at 1 with new images. There is no limit on rounds.
  5. **Approve and push:** make no commit after this (the approval belongs to this commit), run Step 4's sync, then write the record with `--screenshots captured --ui-approved`. Never pass `--ui-approved` without this answer from the user in this session. A dismissed or unanswered question is not an approval: write the `needs-user` record with `--asked <declined|dismissed|unanswered>`, `--ui-change`/`--ui-reason` (without them the build is treated as `unsure`) and `--screenshots captured`.

- **A blocker report** (every case that prints one: failures left after the Test Fix Loop, UNRESOLVED review findings, a `VALIDATION: FAIL`, an ambiguous step, `finished` already `true`, a Branch Guard STOP) writes, once the plan file is known:

  ```
  ~/code/.claude/scripts/stage-result.sh write --stage run-plan --result blocked --plan <repo>/<plan-name> --reason "<one line: the blocker>"
  ```

  Say who can clear it (`~/code/.claude/stage-stopping.md`): add `--clears user` for a decision, sign-in, secret, hardware, protected file or permission denial, or `--clears claude --repair <id>` when Claude can finish it itself, with `<id>` = `finish-own-work` (the plan's own work is left) or `rerun-stage` (a plain rerun fixes it), e.g.:

  ```
  ~/code/.claude/scripts/stage-result.sh write --stage run-plan --result blocked --plan <repo>/<plan-name> --reason "<one line: the work left>" --clears claude --repair finish-own-work
  ```

  Self-clearing blocks: add `--retry outside-check` only when every failing check is in files the plan's own changes did not touch, `--retry low-memory` only after `wait-capacity.sh` itself gave up, `--retry lock-busy` only for a lock another process holds; never for a question, a decision, a failing check in the plan's own changes, or an unclear cause.

- **A question the user declined or dismissed** (the capacity question in Step 3, any other stop-and-ask the user does not answer with a go-ahead) writes:

  ```
  ~/code/.claude/scripts/stage-result.sh write --stage run-plan --result needs-user --plan <repo>/<plan-name> --reason "<one line: the open question>" --asked <declined|dismissed|unanswered> --clears user
  ```

  A `needs-user` that names only Claude's own work (screenshots, tests, boxes) is refused once every step is done: do the work (`~/code/.claude/stage-stopping.md`), never tell the user a command to run for it.

A STOP before the plan is located (a missing `Plans bucket` key, no matching plan) writes no record: there is nothing to bind it to, and the absence of a record means a chain stops.

Exit 0 = written. Exit 7 = written but downgraded to `blocked` because a claim failed (for example unticked steps or a dirty checkout): relay the reason printed on stderr in one line. Any other non-zero exit (2, 4, 6) = no record exists: report `result record not written (exit N): <stderr line>` in one line. A failed or missing write never fails, retries or changes this skill's own work, and no record means a chain stops, never that it continues.

**No chain runs this session and the record is `ready` (every plan but a branchless `stronghold` plan)?** Run the policy command of the next paragraph first. If it does not answer exit 0, hand the push to a chain yourself when the record was written with `--ui-change no`, or with `--ui-approved` (the user already said to push): run `~/code/.claude/scripts/stage-chain.sh start <repo>/<plan-name> --from git-push` and, on exit 0, print the same "Nothing for you to do" line. On any other exit print its reason in one line, then the block. A `yes`/`unsure` record without `--ui-approved` never starts a chain. *Why:* a non-UI run finished by hand (for example after `chain-start` refused with exit 14 because a step was already ticked) used to end with a pasted `/git-push`, though the push stage is the chain's job (2026-12-28).

**A chain runs this session?** Just before printing the block, run `~/code/.claude/scripts/stage-chain.sh policy <repo>/<plan-name>` as its own Bash call. On exit 0 with valid JSON, when the result record was written as `ready`, print this one line **instead of** the block, with no command, no "fresh session" and no `/clear` tip: `Nothing for you to do: the chain starts <the next stage, in plain words> by itself, in a new session, as soon as there is room.` *Why:* a printed command reads as a request, and running it by hand would start the stage twice (2026-12-28). Any other answer: print the block.

**Then the handoff.** When the run ended COMPLETE (not on a blocker — then print the blocker report instead), print this block from values resolved this run (no extra tool calls):

```
Next step — plan executed and committed. Copy/paste:

  /git-push <repo-dir>:<plan-branch>

Repo: <repo-dir> · Branch: <plan-branch> · Worktree: <worktree-or-primary-clone> · Plan: ~/code/plans/<repo>/<open|completed>/<topic>/<plan-name>.md
Tip: /clear first — the commits and the plan file hold all state, so a fresh context loses nothing and cuts token spend.
```

`<repo-dir>` is the working repo's directory, `<plan-branch>` the branch resolved by the Branch Guard (never the Default branch), `<worktree-or-primary-clone>` the resolved `<worktree>` (as `~/code/...`), `<repo>` the `Plans bucket` value, and the plan path reflects the plan's final location (`completed/<topic>/` when next-step-taker moved the topic after `finished: true`). For a stronghold plan with `branch:` the block is the same (`<repo-dir>` is `stronghold`, so `/git-push stronghold:<plan-branch>`, which reviews, gates and lands it on `main`). For a branchless `repo: stronghold` plan there is no `/git-push` (its docs went to `main` via the sync above) — print `Done: reviewed, and the stronghold changes are on main.` instead, only when the record was written as `ready`.

### Step 6: Send UI Screenshots (the very last action — only for a branchless `stronghold` plan with screenshots, when the run completed)

Any other plan's images (a stronghold plan with `branch:` included) were already sent for the UI approval in Step 5: send nothing again. After the closing line is printed, send every desktop and mobile screenshot saved in Step 3.4 or Step 3b with `SendUserFile`, one call per image (desktop then mobile for each state). Nothing else is printed or run after this step. If Step 3.4 could not capture them, the final report already said so; send nothing.

## Key Differences from next-step-taker

| Behavior | next-step-taker | run-plan |
|---|---|---|
| Pause after each step | Always | Only on blockers |
| Auto-commit | No | Yes, via commit subagent |
| Final test suite | No | Yes, runs all tests at end |
| Scope | Single step | All remaining steps |
| Main agent edits code | Never | Never — delegates to subagent |

## Important Notes

- **Main agent is orchestrator only** — never directly edit implementation files, run tests, run container/build commands, or make code changes. ALL execution (code changes, builds, container targets) MUST be delegated to subagents. The one exception is `run-suite.sh`: the orchestrator runs test, lint, typecheck and build targets through it directly, because it returns only a compact result (this includes the final suite in Step 3).
- **Main agent CAN**: read the plan, read temp test output files, run `git -C <worktree> status --short -uall` (bare `git` when `<worktree>` is the cwd) to list changed files, including new untracked ones (`XY path` entries: strip the status prefix, use the new path for a rename), spawn subagents (including commit subagents), re-read the plan between steps, and report progress. **Main agent CANNOT** invoke `/git-commit` directly — it must always be delegated to a subagent.
- **Tests run via `run-suite.sh`, a synchronous Bash call.** It blocks until the make target exits and prints the compact result (an executor subagent running its own validation uses it the same way). For any subagent the orchestrator launched, the Agent-tool reply IS the completion signal. Do not poll the subagent's result file while the subagent is still in flight, do not arm a Monitor on it, and do not reach into a container to inspect process state (`docker compose exec ... pgrep`, raw `ps`, etc.). After the subagent replies, the orchestrator may read `/tmp/claude/test-*.txt` for full output.
- **Each subagent runs the full /next-step-taker workflow** — including its own validation and review sub-subagents. The main agent does not duplicate that work.
- **Test output goes to temp files** — test runner subagents write output to `/tmp/claude/<name>.txt`. The main agent or fix subagent reads from these files. Clean up temp files when no longer needed.
- **Sandbox discipline** — see Sandbox Rules above; include in all subagent prompts.
- If a step modifies the plan itself (e.g., adds sub-steps), the main agent re-runs `plan-status.sh` before continuing.
- When stopping on a blocker, report: which step failed, what was tried, what needs user input.
- **Investigate every test failure** — see the Step 3.1 rule above (never dismiss as "pre-existing"/"flaky"; trace, fix, or confirm unrelated via isolation reruns). Include this rule in all subagent prompts that run or evaluate tests.
