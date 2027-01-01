---
name: split-pr
argument-hint: [PR# or branch] [--pre-pr] [--handoff <file>]
description: Decompose one oversized, already-green PR into N smaller PRs that merge sequentially. Use for "split this PR", "this PR is too big". HARD PRECONDITION - only after /git-push opened the PR and its CI is fully green (failing goes to /pr-review-fixer), or as /git-push Step 7e's pre-PR handoff (--pre-pr) for a reviewed branch whose push gate passed at HEAD.
---

# Split a Green PR into Sequential PRs

Plan granularity is PR granularity, 1:1, so a 5-7 step plan lands as one 3,000-7,000-line PR that is
effectively unreviewable. This skill runs *after* the fact: it takes a branch whose CI has already
gone green and decomposes it into N smaller PRs, each cut fresh from the then-current default branch
and merged **sequentially**.

Splitting after green CI is what makes the operation safe. There is a known-good end state to
preserve, so the whole thing reduces to two checkable invariants:

1. **Union** — the parts together must reproduce the original tree exactly (tree-hash equality).
2. **Prefix greenness** — every prefix of the merge order must be independently green.

Neither is knowable before CI runs, which is why this is a post-push skill and not a plan-time one.
**Pre-PR mode (`--pre-pr`):** `/git-push` Step 7e hands off a reviewed branch whose push gate passed at
HEAD; that gate result stands in for green CI and nothing is re-reviewed. The parts still ship one at
a time through Steps 4-5. Its deltas to Steps 1a, 1c, 1e, 5d, 5e, 6a and 6b live in
`references/pre-pr-mode.md`; read it first in that mode. `--handoff <file>` (pre-PR only) names the
`split-handoff.md` that `/git-push` Step 7e wrote so a fresh session can start with no other context;
it supplies the branch, repo-dir and entry evidence (see "Handoff file" in that reference).

> **Repo-agnostic.** This skill reads the working repo's `## Claude Config` section (schema in
> `~/code/CLAUDE.md`) for every repo-specific value — **Repo slug**, **Default branch**, **Token
> generator**, **Bot push script**, **PR reviewer**, and the **Commands** table. Refer to those keys
> by name; never hardcode a repo's literals. If a repo omits a key, degrade gracefully per the
> fallback table below: fall back to the ambient value and note the assumption rather than erroring,
> except where that table says STOP.

> **Central plans store (resolve `<repo>` first).** All plans, reviews, research and this skill's own
> split artifacts live in **one tracked store in the stronghold** (`~/code/plans/`), never inside the
> sub-repos. Before any file path below, resolve `<repo>` = the value of the working repo's **Plans
> bucket** seam key (`## Claude Config` in its `CLAUDE.md`; the directory name under `~/code/plans/`;
> a missing key means STOP and report it, no fallback — it is explicit, never inferred, even though
> it currently equals the Repo slug basename for every repo). `<repo-dir>` = the working repo's
> directory name (the basename of its primary clone under `~/code`), used in `~/code/<repo-dir>`
> paths. `<plan-dir>` = the plan's topic folder, `~/code/plans/<repo>/open/<topic>/` (search
> `completed/<topic>/` as a fallback). This skill's durable artifacts live at `<plan-dir>/split/`.
> Full rules: `~/code/CLAUDE.md` → "Central Plans Store".

> **Precondition: you MUST be inside the working checkout of the SUB-REPO, not the stronghold.**
> Every `gh` call in this skill goes through `.claude/scripts/gh-bot.sh`, which resolves its GitHub
> App installation from **the cwd's git root**, not from a `--repo` flag — so a `gh-bot.sh` call made
> from `~/code` authenticates against the stronghold and fails cryptically. Likewise every `git diff`,
> `git apply`, `git merge` and `git worktree` call runs against the cwd. `cd` into the sub-repo
> checkout as its own Bash call (never compound `cd … && …`) before any such command, and `cd` back
> into `~/code` as its own call before each `.claude/scripts/stronghold-sync.sh` invocation. If
> `git rev-parse --show-toplevel` resolves to `~/code` (equivalently `git remote get-url origin` is
> the stronghold's `OWNER/stronghold`), you are in the stronghold: STOP and target the sub-repo. This
> skill never runs `git checkout <existing-branch>` or `git switch` to reach a branch; the only
> branches it creates are the per-part branches in Skill Step 5, each cut fresh from the
> then-current `origin/<default-branch>`.
>
> **Settled:** `gh-bot.sh` lives only in the stronghold, so the relative spelling the other allow
> entries use does not resolve from a sub-repo cwd. **Always spell it
> `~/code/.claude/scripts/gh-bot.sh`** — it has its own allow entry and still resolves the App from cwd.

> **Scratch namespace (`<scratch>`) — never the bare `/tmp/claude/split/`.** Two splits can run on
> one host at once (different repos, or two branches of one repo), and `/tmp/claude/split/` is shared,
> so un-namespaced `<part>.patch`/`<part>-pr-body.md` names collide and a cleanup `rm` deletes another
> run's files (observed: app-main's `P1.patch` and app-notifs' `p1-pr-body.md`). Resolve once, in 1a:
> `<scratch>` = `/tmp/claude/split/<repo-dir>-<branch-slug>/`, where `<branch-slug>` is the **original**
> branch with `/` replaced by `-` (e.g. `/tmp/claude/split/app-main-feat-url-shortener/`). Create it with
> `mkdir -p <scratch>` as its own Bash call before the first redirect, and use it for every scratch
> file this skill names, gate redirects and PR bodies included. Cleanup deletes **only** files inside
> `<scratch>` (`rm -rf <scratch>` once the split is fully merged), never a glob on `/tmp/claude/split/`.
> Each part's PR body is `<scratch>/<part>-pr-body.md`; never reuse a name from outside `<scratch>`.
> Before writing any file there, if the Write tool reports it already exists unread, it is not yours:
> stop and re-check `<scratch>`.

## Seam keys this skill reads

| Seam key            | Used for                                                                                                   | Fallback when absent                                                                                                                                      |
| ------------------- | ---------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Repo slug**       | `<owner>/<repo>` in every `gh-bot.sh pr`/`api` call and in the cross-links between parts                   | Derive from `git remote get-url origin` and state the assumption                                                                                          |
| **Default branch**  | the protected branch each part branch is cut from — fetched fresh before every part                        | Read `origin/HEAD`'s target; if that is unset, assume `main` and state the assumption                                                                     |
| **Token generator** | the `GH_TOKEN=$(<token-generator>)` prefix on bare `gh pr *` calls, and `GH_TOKEN_GENERATOR=` on log fetch | **STOP and report** — a bare `gh pr *` is hard-blocked by `block-unsafe-push.sh` for an app-token repo, so there is no degraded path                      |
| **Bot push script** | pushing each part branch                                                                                   | `Bot identity: n/a` means personal-collaborator auth: plain `git push` as its own Bash call with `dangerouslyDisableSandbox: true` (SSH), nothing chained |
| **PR reviewer**     | the reviewer requested on every part PR                                                                    | `OWNER` — `~/code/CLAUDE.md` requires that reviewer on every PR in every repo, including OWNER-owned personal ones; never skip it                 |
| **Commands**        | the `make` targets for each part's local green gate (Skill Step 4)                                         | **STOP and report** — per the Makefile-First policy a missing target is created first; the gate must never be faked with raw commands                     |

`<default-branch>`, `<token-generator>`, `<bot-push-script>` and `<Repo slug>` are placeholders below.

## Prerequisite permissions (and what happens without them)

This skill's build pipeline needs five git commands in neither `settings.json`'s allowlist nor
`allow-git-ops.sh`'s safe set: `git apply`, `git merge`, `git format-patch`, bare `git merge-base` and
bare `git rev-parse` (only the `git -C * …` spellings of the last two were ever allowlisted). It also
needs `GH_TOKEN_GENERATOR=…gh-log-fetch.sh`, a `gh-bot.sh api -X DELETE repos/*` shape (the existing
`gh-bot.sh api repos/*` entry's single trailing wildcard does not match `-X DELETE`), and the absolute
`~/code/.claude/scripts/gh-bot.sh` spelling — **eight** `permissions.allow` entries in
`~/code/.claude/settings.json`, the only available lever (`.claude/hooks/*.sh` sit under
`permissions.deny` `Edit(...)`, so a hook's safe set cannot be edited). Changes go through
**`/update-config`**.

**Contingency — if those entries are absent or were declined.** Each of those calls then pauses for
interactive approval *every time it runs*, dozens of times across N parts. So:

- **Never run a step that calls one from inside an unattended `/loop` tick** — nobody is there to
  answer, so it stalls or silently abandons the run mid-split, the worst possible failure point for an
  operation that cuts branches and opens PRs. Prohibited under `/loop`: **Step 1** (provenance +
  base-pinning), **Step 3** (verification build + union invariant), **Step 5** (real build + CI log
  fetch) and the plan's **dry-run verification (9a-9c)**. Run those **interactively** instead.
- Waiting on CI (the Monitor tool or `/loop` dynamic mode) is still fine — the *build* and *log-fetch*
  calls prompt, not the wait.

## Workflow

Every ending of this skill (a STOP and report, a declined split, the finished split) goes to 6f for its result record, once the plan file is known. That includes a rerun on an already fully merged split (every manifest row `merged`, 6a-6d already done): it skips straight to 6f and writes the record, never ending silently.

### 1. Preconditions and provenance capture

Everything that must be recorded **before** any branch is cut, because cutting destroys it. Every
command in this step runs from inside the sub-repo checkout `~/code/<repo-dir>` (see the cd
precondition above) except 1g's stronghold sync.

**1a. Resolve the target.** The argument is a PR number or a branch; with no argument, default to the
**current branch's** PR. `cd ~/code/<repo-dir>` as its own Bash call **first** — `gh-bot.sh` picks its
App installation from **the cwd's git root**, not from `--repo`, so a call made before the `cd`
authenticates against the stronghold and fails cryptically. Then resolve the PR with
`gh-bot.sh pr view <PR#-or-branch> --repo <Repo slug> --json number,headRefName,headRefOid,state`.
Spell the wrapper `~/code/.claude/scripts/gh-bot.sh` (preamble), or use the equally prompt-free,
cwd-independent `GH_TOKEN=$(<token-generator>) gh pr view <PR#> --repo <Repo slug> --json
number,headRefName,headRefOid,state` for this read-only lookup. Record the resolved PR number, head
branch (`<branch>`) and head SHA — 1e archives all three. Then resolve `<repo>`, `<plan-dir>` and the
plan file for `<branch>`. A branch with no plan in the central store is not a blocker, but say so:
Skill Step 2's `plan-steps` column will then read `none` for every part.

**One-PR key read (right after the plan is resolved; a branch with no plan skips it).** Run `~/code/.claude/scripts/plan-mark.sh <repo>/<plan-name> one-pr` as its own Bash call: one JSON line `{"state": ..., "reason": ..., "error": ...}`, exit 0 for `absent` or `valid`, exit 8 for `invalid`. Any other exit, or output that is not that JSON line (a denied or crashed call included), counts as `invalid` with the stderr text as the error. 1b judges it.

**1b. Check for an in-progress split before doing anything else.** If
`<plan-dir>/split/split-manifest.md` already exists, this is a **resume, not a fresh start**: parse it
and resume from the per-part **`status`** column (`planned | built-and-verified | pushed | merged`;
schema in Skill Step 2) rather than re-running the slice planner and re-deriving a split from
scratch. Resume at the first part whose `status` is not `merged`, and skip **exactly** the work that
status value already covers:

| `status`               | What it already proves                                                                                          | Where to resume                                                                                                              |
| ---------------------- | --------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------- |
| `planned`              | nothing has been proven for this part yet                                                                       | run Skill Steps 3, 4 and 5 in full                                                                                           |
| `built-and-verified`   | Step 3's build and Step 4's local gates passed; Step 4's own cleanup already removed that part's worktree/patch | **skip Steps 3 and 4 entirely**; resume at Step 5 (cut the branch, rebuild the patch, commit, push, open PR)                 |
| `pushed`               | the branch is cut and pushed and the PR is open                                                                 | skip Step 5's branch-cut / patch-rebuild / push / PR-open bullets; resume at its CI-wait and merge-confirmation bullets only |
| `merged`               | this part is fully done                                                                                         | skip it entirely; advance to the next part in the sequence                                                                   |

The forward reference is legal: `status` is *defined* in Skill Step 2 but only *read* here on a later
invocation — one where a prior run already reached Step 2 and wrote the manifest — so it always exists.

**Never trust a stale `pushed` row.** A row goes stale when the process was interrupted right after a
human merged the PR but *before* the skill recorded it. For the most recent part whose `status` is
`pushed`, verify programmatically — before deciding whether to advance to Skill Step 5's next-part
cut — with `GH_TOKEN=$(<token-generator>) gh pr view <part-PR#> --json state,mergedAt`. The
`GH_TOKEN=$(...)` prefix is mandatory for the reason given in 1c, not a style choice. Fallback:
`git cherry origin/<default-branch> <part-branch>` (a commit marked `-` is already merged). Write
`merged` into that row **only** once the check confirms it.

**One-PR refusal (judged here, after the stale-row check above has written `merged` for any confirmed merge, and before any part is resumed, built or cut and before 1c).** A plan whose key is `valid` or `invalid` (a failed read included) is refused: write 6f's `blocked` record with `--clears user` and the fixed reason (`plan says one PR so split-pr refuses it, see the one_pr key in the plan` for `valid`, `plan one_pr is invalid, run plan-mark.sh one-pr` for `invalid`; nothing pasted into `--reason`) and end. The final report carries the key's reason or the error. With no manifest the final report also says that this run pushed nothing and that a new `/git-push` of the branch pushes it as one PR (for `invalid`, once the key is fixed). **Exempt** is a `split-manifest.md` whose rows other than the flake-hardening `HP` row are all `merged` at this point (a row still `planned`, `built-and-verified`, `pushed` or `void` is not exempt: fail closed). The `HP` row is exempt too, whatever its status. An exempt manifest continues as today: 5j when `split/flakes.md` is non-empty and `HP` is not yet `merged`, then Step 6's close-out, then 6f (straight to 6f only when 6a-6d are already done). An `absent` key changes nothing. Pre-PR mode runs this unchanged.

A resume still re-runs 1c (green CI) and 1d (pin the base) for idempotent safety — but see 1d's
resume guard: it must never silently recompute and overwrite the recorded base.

**Resume bookkeeping.** A resume of a manifest without the `repo-dir:` and `branch:` lines (2e) adds them under the table, once, from this run's `<repo-dir>` and original branch (the `push-again` repair reads them). A row whose `status` is `void` belongs to a split that was voided: skip it and never resume it; a manifest with `void` rows beside a new git-push handoff is a re-split, planned as in "Moved main" below.

**1c. Hard-gate on green CI** (pre-PR mode: `references/pre-pr-mode.md`'s entry check replaces 1a and 1c). Run `GH_TOKEN=$(<token-generator>) gh pr checks <PR#>`.

- The `GH_TOKEN=$(...)` prefix is **mandatory**. A bare `gh pr checks <PR#>` is *hard-blocked* by
  `block-unsafe-push.sh` on an app-token repo — not merely unapproved — and `settings.json`
  allowlists exactly `Bash(GH_TOKEN=*gh pr checks*)`, so the prefixed form is also the only one that
  runs prompt-free. (`block-command-substitution.sh` exempts a leading `GH_TOKEN=$(` precisely for
  this.) This matches every other `gh pr *` invocation in `git-push/SKILL.md`.
- **Refuse to proceed unless every check has concluded successfully.**
- **Still running** → wait with the **Monitor tool** or **`/loop` dynamic mode**, re-running the same
  command on each tick. **Never a shell poll loop:** `block-polling-loops.sh` denies
  `until`/`while`/`for … do … sleep N … done`, and a foreground `sleep` is blocked outright.
- **Any check failed** → **stop** and direct the user to **`/pr-review-fixer`**. Do not split a red
  PR: the entire safety argument of this skill is that there is a known-good end state to preserve.

**1d. Pin the base.** `git fetch origin` first so the ref is current, then run bare
`git merge-base origin/<default-branch> <branch>` (allowlisted as `Bash(git merge-base:*)`) and read
its plain stdout — a single 40-character SHA. Write that literal SHA as text into the manifest's
`base-SHA` column and into the provenance archive immediately.

**Never assign it to a shell variable.** The harness's Bash tool does not persist shell state between
calls, so a variable set in one call is gone in the next; and `$(...)` command substitution is
hard-blocked by `block-command-substitution.sh` regardless (its only exemptions are `GH_TOKEN=$(`,
`TOKEN=$(`, `BRANCH=$(git branch`, `generate-gh-token.sh`, `gh-app-push.sh`, and the heredoc commit
form). Throughout this skill, every command that needs the base **substitutes the literal recorded
SHA string directly** — written `BASE` in the command examples here, meaning *paste the 40
characters*, never `$BASE`. Every subsequent diff, patch and invariant check is taken at this pinned
literal SHA; **a moving base is the primary source of spurious invariant failures.**

**Resume guard.** If `split-manifest.md` does not exist yet, compute and record `BASE` as above. If it
already exists (a resume), do **not** recompute and overwrite it: read the persisted `base-SHA` from
the manifest as the literal value to use, then *separately* run
`git merge-base origin/<default-branch> <branch>` once more and compare its stdout against that
persisted value **as plain text**. If they differ, **stop and report** rather than silently
overwriting — a mismatched base means `origin/<default-branch>` diverged from what the in-progress
split was built against, and continuing would silently corrupt the union invariant. **On later resumes
1d compares against the base-SHA of the rows that are not `merged`, never a merged row's**, and a manifest with
`void` rows beside a handoff is a new split whose base is pinned again at the current merge-base (the guard does
not apply to it).

**1e. Archive provenance into `<plan-dir>/split/`** — a permanent artifact folder beside the plan,
**not** `tmp/` — because a later part build cannot recover any of it:

| Artifact                 | Source                                                                                                                                                                                                                                   |
| ------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `original-series.patch`  | `git format-patch --stdout BASE..<branch>` — the full original commit series                                                                                                                                                             |
| `original-log.txt`       | `git log --format=fuller BASE..<branch>` — authorship and trailers                                                                                                                                                                       |
| `review-threads.md`      | the original PR's review threads, exported via `gh` **before any branch is cut**                                                                                                                                                         |
| `original-pr.md`         | the original PR number, its head SHA, the pinned literal `BASE`, and the green check-run IDs — `GH_TOKEN=$(<token-generator>) gh api repos/<Repo slug>/commits/<head-SHA>/check-runs` (`gh pr checks` reports names and states, not IDs) |

Export the review threads with the same `reviewThreads` GraphQL query `pr-review-fixer/SKILL.md`
already carries (the REST API does not expose resolution status, so GraphQL is required) — but keep
**all** threads here, resolved included: this is an archive, not a work queue.

**This must happen before any branch is cut.** GitHub anchors each review thread to a
(SHA, path, line) triple in its UI; re-cutting the branch orphans that anchoring **even though the
underlying commits stay fetchable** via the PR's `refs/pull/<N>/*` ref. The commits are recoverable;
the thread anchoring is not. This is a demonstrated, reproduced failure, not a theoretical one.

**1f. Self-check each artifact immediately after writing it, before any branch is cut.**

1. `test -s <file>` on every archived file — confirm it is non-empty.
2. Confirm the archived format-patch applies cleanly, **at the base**. Running `git apply --check`
   against whatever branch happens to be checked out in the primary tree is the **wrong tree** and
   would falsely fail every time — the patch was taken *at* the base, so it must be checked *at* the
   base. Create a scratch worktree pinned at the literal base SHA the same way Skill Step 3 creates its
   per-part ones — **`git worktree add` is hook-denied in every sub-repo**, so it must go through the
   repo's own worktree target with a base-ref override (`references/invariant-checks.md` §2) — one Bash
   call each:
   - `make worktree-new name=split-base-check b=split/base-check from=<literal-base-SHA>` (app-main's
     spelling; substitute the repo's own target). Call the resulting path `<base-check-wt>`.
   - `cd <base-check-wt>`
   - `git apply --check <plan-dir>/split/original-series.patch` — **bare**, not `-C`-prefixed: the
     bare form is what `Bash(git apply:*)` matches, while `git -C <path> apply …` shifts past that
     allow pattern and prompts. That is exactly why the `cd` is its own separate call.
   - `cd ~/code/<repo-dir>` — before the removal below.

   This `cd`-then-check sequence relies on the Bash tool's cwd persisting across calls — confirm it
   does in the running context (**a subagent thread resets cwd between Bash calls**); a check that
   silently ran in the primary tree is exactly the false failure this guards against. If cwd does not
   persist, use `git -C <base-check-wt> apply --check …` and accept the one approval prompt instead.
3. **Remove the worktree and its branch immediately after the check** — `git worktree remove
   <base-check-wt>` (never `--force`) and `git branch -D split/base-check`. This is a cleanup
   obligation of *this* step, alongside the `test -s` checks; never leave it for a later step.

**Fail loudly — stop and report — on any check that does not pass.** Never proceed to Skill Step 2
with an unverified provenance archive.

**1g. Sync to stronghold.** Once the archive is written and self-checked, one Bash call each:

1. `cd ~/code` — never a compound `cd … && …` (`block-compound-commands.sh`). This step's other work
   runs inside the sub-repo, mirroring `git-push/SKILL.md`'s final sync step.
2. `git rev-parse HEAD` — note its literal output.
3. `.claude/scripts/stronghold-sync.sh "<message>"` — **no** `dangerouslyDisableSandbox` (the script is
   allowlisted and sandbox-excluded); keep the message free of `;` `&&` `||` `$(` and backticks.
4. `git rev-parse HEAD` again — compare its literal output against the value noted in (2) **as plain
   text**, never captured into a shell variable (1d's convention). A changed SHA means the sync
   committed. If instead the script's own output explicitly said there was **nothing to commit**,
   confirm that message rather than expecting a SHA change. **Stop and report if neither holds** — an
   unsynced archive is an unprotected archive, and the next steps start cutting branches.
5. `cd ~/code/<repo-dir>` — before Skill Step 2's work resumes.

**Write every artifact this step composes with the Write tool.** `block-bash-writes.sh` blocks
`cat > file`, `cat <<EOF`, `tee <file>`, `echo > file` and `printf > file`, so the manifest,
`review-threads.md` and `original-pr.md` are Write-tool files. The two raw-git captures are ordinary
redirects of git output rather than those blocked shapes, and
`Bash(git format-patch:*)` / `Bash(git log:*)` match regardless of the redirect target; if either
still prompts, redirect into `<scratch>/` (pre-approved by `allow-tmp-access.sh`, which also
pre-approves the `git diff > file` captures used from Skill Step 2 onward) and re-emit the content
into `<plan-dir>/split/` with the Write tool.

### 2. The slice planner

The intellectual core: assign every changed file to a part, in a legal order, and get the user's
acceptance before anything is built. **Delegate the analysis; own the gate and the manifest.**

**2a. Produce the input.** From inside `~/code/<repo-dir>`, substituting the **literal** pinned `BASE`
SHA from 1d (never `$BASE`), one Bash call each:

- `git diff --name-status --no-renames BASE...<branch> > <scratch>/name-status.txt`
- `git diff --no-renames BASE...<branch> > <scratch>/net.diff`
- `git diff --stat --no-renames BASE...<branch> > <scratch>/stat.txt`

`BASE...<branch>` (three dots) is the **net** diff against the merge base, so "a later commit modified
an earlier commit's file" is already collapsed. `--no-renames` is **mandatory**: a one-sided rename in
a path-filtered diff yields a patch that cannot apply. Dump to **`/tmp/claude/`, not the session
scratchpad** — `allow-tmp-access.sh` pre-approves commands matching `/tmp/claude/`, and the scratchpad
path is not in its regex.

**2b. Delegate to the slice planner subagent.** Read
`~/code/.claude/skills/split-pr/references/slice-planner-prompt.md` and hand its §1 prompt to the
subagent together with the three input paths above, the plan file and its per-step file lists, the
repo's `## Claude Config`, and `references/ci-gates.md`. Inject the WORKTREE DISCIPLINE block
(`~/code/CLAUDE.md`). That reference owns the whole analysis: generator-ownership with its worked
counter-examples, the atoms table and each atom's CI enforcer, the three straddler mechanisms in
priority order, the unrelated-changes bucket, the plan step-membership computation, and the output
schema. **Do not restate any of it here and do not re-derive it inline** — a second, paraphrased copy
is how the two drift apart. The planner is read-only over the repo plus one `Write`: it never cuts a
branch, applies a patch, or edits a tracked file.

**2c. Validate the planner's output before showing it to the user.** Each of these is **blocking** —
send it back to the planner with the specific defect; never patch the output silently:

- a file in `name-status.txt` missing from every part, or present in two parts without being declared
  under `HUNK-SPLIT SEAMS`;
- an atom spanning two parts (the reference's §2.4 makes this a blocking finding, not a note);
- a `rule`/`justification` cell left empty, or an ordering argument that asserts a layer convention
  instead of answering the reference's Rule 5 four mechanical questions;
- the unrelated-changes part carrying anything other than the literal `none` in `plan-steps`.

**2d. Present the split via `AskUserQuestion` — before building anything.** State: the parts in merge
order with file and line counts, the verified dependency arrow, each part's plan-step list, the
unrelated-changes part flagged as needing **its own issue**, and — explicitly, not as a footnote —
that there is **one staging deploy per *merged* part** (verified): `dev-build-and-deploy.yml` gates on
`merged == true` — a plain close only fires a `skipped` run — so N parts produce N deploys, and a
backend-only part sits live-but-unreachable on staging until its frontend lands. A deliberate trade
the user must see **here**, not discover after the first merge. Last in the list, show the plan's
**operator checklist** as a final non-PR entry, **R — manual rollout**: every unticked box whose text
starts `(manual` (any qualifier) or `(post-merge)`, from
`grep -n -E '^[[:space:]]*- \[ \] \((manual|post-merge)' <plan-file>` (one line per item; say `none`
when it prints nothing). R has no branch and no PR; Step 6d walks it after the last part merges, except `(manual, post-merge)` after-merge boxes, which it hands to the chain's after-merge stage.
*Why:* the birthdays split merged all five PRs while Step 13's secrets and host-install items sat
unread in the plan, and both surfaced later as production failures. Options: **accept** / **adjust the
boundaries** (re-run 2b with the correction) / **abort**. **Never cut a branch before acceptance.**

**Chain policy for 2d (once, as its own Bash call, before the question).** A stage chain may have launched
this session. Ask it, with `<repo>` the `Plans bucket` value and `<plan-name>` the plan resolved in 1a:

```
~/code/.claude/scripts/stage-chain.sh policy <repo>/<plan-name>
```

Decide from the exit code and stdout only; on any error (timeout, signal, other exit code) run it once
more before concluding. **Exit 0 with one JSON object whose `accept_split` is exactly `true`:** the chain
accepts the parts and nobody is asked. Write the manifest (2e) with the line `accepted by chain` under
the table and go on. **Ask exactly as today** (the `AskUserQuestion` above, unchanged) in every other
case: exit 1 (a manual `/split-pr`), `accept_split` missing or not `true`, or an error after the retry.
Even with exit 0 and `accept_split` true, **ask instead** in these two cases (never for the number of
parts: the user approved every size on 2026-12-27, and a `split_max_parts` key from an older chain means nothing); a
**failed sum check** (2c's file coverage, or the parts' file and line counts not adding up to the
original diff, even after the planner retried); **boundaries changed after the
first push** (a resumed run whose proposed parts differ from the manifest's rows that are already
`pushed` or `merged`).

**Two re-splits need no acceptance question** (the two asks above stay, except that "boundaries changed" is judged as stated here):

- *A re-split after `void` rows* (a manifest with `void` rows beside a handoff), under a chain: new parts for the remainder are accepted without a question. "Boundaries changed" compares only that the `merged` rows are unaltered; it applies only if a merged row was altered.
- *An in-session heal handoff* (no chain launched this session; the handoff carries `in-session-heal: <epoch>` naming the newest `split-void/` folder that holds the `in-session` file): the earlier acceptance stands and the parts-acceptance question is not asked again. Any other run asks as above.

Because nobody saw 2d, the chain's notice must carry what 2d would have shown:
after the manifest is written, print one block with the parts list (merge order, files and lines), the
number of staging deploys it causes (one per merged part), and R's manual rollout items (or `none`), and
write the same three things into the hand-back text of the first part's PR. The chain sends the user a
notice from part 1's `waiting-merge` record, so that record's `--reason` (5h-ui, 6f) is, for part 1 only,
a short plain line (under 150 characters) of the form `<N> parts: <part names>; <N> staging deploys; manual
rollout: <step numbers or none>`.

**2e. Write the accepted split to `<plan-dir>/split/split-manifest.md`** with the Write tool — a
durable record, because this skill spans N CI waits and N human merges and each `/loop` tick is a
fresh, context-free prompt. One row per part, in merge order, with exactly this schema:

| part | pathspec-file-path | branch | base-SHA | PR# | CI-status | merge-status | status | plan-steps |
| ---- | ------------------ | ------ | -------- | --- | --------- | ------------ | ------ | ---------- |

- **Every row starts at `status: planned`** here. `status` (`planned | built-and-verified | pushed |
  merged`) is deliberately **coarser** than `CI-status`/`merge-status`, which keep tracking live
  per-check and per-merge detail: it exists so that 1b's resume never has to *infer* which steps
  already ran. Skill Steps 4, 5 and 6 are the only writers of its later values.
- `plan-steps` holds the step-membership list verbatim (comma-separated step numbers, or the literal
  `none`); Skill Step 5 emits it unchanged in each PR's `Plan-Steps:` header.
- Below the table, add a `## Manual rollout` section listing R's items as `step N (plan line L): <first
  line of the item>`, or `none`. It is an index, not a second checklist: ticks go in the plan only.
  R never gets a table row, so the `status` resume logic is unchanged.
- Add this line under the table, verbatim: `Every part, before its hand-back: 5h-ui judgment, screenshots,
  waiting-merge record, record check (5h).` *Why:* the manifest is re-read after a compaction, the skill text
  is not; a real 4-part split wrote part 1's record and forgot the other three, which stops a live chain.
- Add two lines under the table: `repo-dir: <repo-dir>` and `branch: <the original branch being split>` (plain values, one per line). The `push-again` repair and `stage-chain.sh void-split` read them; a re-split rewrites `branch:` to the branch being split now.
- Write each part's `<part>.paths` pathspec file into the **durable** `<plan-dir>/split/` folder —
  **not** `tmp/`, and not `/tmp/claude/` — so a resumed run can re-locate it after a fresh context
  starts. `pathspec-file-path` records that path.

**2f. Sync to stronghold.** Once the manifest is written and the split accepted, run 1g's five-call
sequence again (`cd ~/code` → `git rev-parse HEAD` → `.claude/scripts/stronghold-sync.sh "<message>"`
→ `git rev-parse HEAD` and compare the two literal outputs as plain text → `cd ~/code/<repo-dir>`),
with the same stop-and-report rule when neither a changed SHA nor an explicit "nothing to commit"
holds. **Then go straight on to Skill Step 3 in the same turn:** a long run, many parts or a manifest that
could be resumed is never a reason to end here. The first normal hand-back is part 1's open PR (5h). *Why:*
an 8-part split stopped here on 2026-12-28 with nothing wrong, wrote no record and stopped its chain.

### 3. Build the parts and prove the union invariant

Build every part at the **pinned literal `BASE`** and prove completeness **before** pushing anything.
**Read `references/invariant-checks.md` first** — it owns every command, the flag rationale, the
spurious-failure catalog, the mismatch protocol and a ledger correcting two assumptions inherited
here (3b, 3c). **Orchestrator-only, like Skill Step 5 — never delegate it:** 3c/3e's `cd`-then-bare
`git apply`/`git merge` need the Bash cwd to persist, and it does **not** in a subagent thread (§6.6),
where the `-C` fallback's prompt has nobody to answer. Nothing here touches `origin` and nothing
writes `status`: **every part stays `planned`**; only Skill Step 4 writes `built-and-verified`.

**3-pre. Moved-main check before each part is built.** Before building a part (and again before cutting each later part's branch, 5a), run the "Moved main" check below with the plan. A conflict stops the build there and then, before any worktree is made for it.

**3a. Partition check — FIRST.** `git diff --name-only --no-renames BASE...<branch> | LC_ALL=C sort`
must equal all `<part>.paths` concatenated and `LC_ALL=C sort`ed: `comm -3` prints nothing (nothing
lost or invented), `uniq -d` nothing but declared hunk-split seams. **`LC_ALL=C` on both is
mandatory** — `comm` needs byte order, a locale sort is not, and a mis-ordered `comm` is silently
wrong either way yet still prints nothing when all is well. Needing only `.paths`, it short-circuits
a doomed split in seconds. A failure is a **planner** defect: back to Skill Step 2. Reference §1.

**3b. One worktree per part pinned at `BASE`**, plus exactly one union worktree for 3e, so the primary
clone is never touched. **`git worktree add` is hook-DENIED in every sub-repo** — not allowlisted, and
a hook deny beats `Bash(git worktree:*)`; `git branch <name>` and `git checkout -b` likewise. Create
them through the repo's **own** worktree target with its base-ref override (app-main:
`make worktree-new name=… b=… from=BASE`); `make wt-new` cannot pin a base, and no override available
⇒ **STOP and report** — verifying at `origin/<default-branch>` instead of `BASE` breaks the invariant
by construction. Run `make -C ~/code wt-capacity REPO=<repo-dir>` first. Reference §2.

**3c. Build each part.** `git diff --binary --full-index --no-renames BASE...<branch> -- <literal
paths> > <scratch>/<part>.patch`, then — a **separate** Bash call, bare, from inside that
part's worktree — `git apply --index --whitespace=nowarn …`. **`git diff` has no
`--pathspec-from-file`** (verified: exit 129), so the `.paths` lines are spliced in literally. **Never
`--3way` on the first pass**: it can synthesize content and silently break the invariant. §3 also
records why `git checkout <head> -- <paths>` was rejected as the build primitive — no deletions.

**3d. Commit each part with its provenance trailers immediately after applying it** — before 3e, which
merges each part's *branch* and so needs every part already committed. One single-line `-m` plus
`--trailer` flags (`Original-Commit:`, `Co-Authored-By:`, `Claude-Session:`); the heredoc message form
is blocked. Reference §4.

**3e. Union invariant (authoritative).** Merge the parts in order into the union worktree with a plain
`git merge` — **never `--ff-only`**, which is structurally impossible past the first part because the
parts are independently rooted at `BASE` rather than stacked; it is safe because 3a already proved
disjointness, so every merge is trivial by construction and a conflict instead *falsifies* 3a. Then
`git rev-parse HEAD^{tree}` must equal `git rev-parse <branch>^{tree}`: tree objects hash paths,
contents and modes recursively, catching a missed file, a stray mode bit or content drift, where a
plain `git diff` would lie (rename detection, whitespace, diff algorithm, textconv). **Abort the whole
operation on mismatch** — never push a partial split. Reference §5-§7.

### 4. Per-part local green gate

Prove each **prefix** of the merge order green in the worktree Skill Step 3 built for that part — kept
until every part has passed — before spending a CI cycle and a human review. **Read
`references/ci-gates.md` before any gate:** it owns the gate tiers, the per-part recipes, the
which-gates-lie analysis, the marker derivation, the local ↔ CI job map, the cleanup forms and a ledger
correcting **seven** assumptions inherited here.

- **4a. Gate the PREFIX, then initialize the worktree — both before any gate.** Merge part branches
  *1…k-1* into part *k*'s worktree first (invariant 2 is *prefix* greenness, and part *k*'s real branch
  is cut **after** they merged, so a part that consumes an earlier part's artifact is red alone at
  `BASE` **by construction** — verified, `tsc` TS2344). Then init that worktree **once**: dep install
  plus one stack start (app-main: `make tools`, then `make up d=1`). `worktree-new` links `.env` only;
  skip either and tier 0 dies on a missing toolchain while a "stackless" container gate run first
  **poisons** the worktree's cached images. §0, §1, §6d-6, §6d-7.
- **4b.** Repo **`Commands`** seam only: `make -C <worktree> <target>`, never raw; output to
  `/tmp/claude/<name>.txt`, read from the file. Cheapest tier first, `-built` **last** and once; derive
  the marker set with the repo's own diff-scoped selector, not by hand. §1, §3, §6.
- **4c.** **One built/full-stack run per part is non-negotiable** — the cheap gates **lie** wherever the
  repo's test setup mocks the seam the split cuts. §2-§3, §6b, §6d.
- **4d.** **A local failure STOPS the run.** Never re-assign files between parts to make a gate pass:
  that changes the manifest the user accepted. §0. **Exception: a flaky pre-existing test.** Investigate
  per `~/code/CLAUDE.md` → "Test Failures" (read the failure artifacts, isolated reruns, same-SHA
  rerun). If the evidence says the failing test is flaky and not a slicing defect, do **not** edit it
  inside a part (that changes the reviewed tree and breaks the union invariant): append it to
  `<plan-dir>/split/flakes.md` (Write tool; test id, which part/run, symptom, evidence, suspected race)
  and continue. Every logged flake is fixed by the **hardening part** (Step 5j). Never dismiss one as
  "will be handled later" without the log entry.
- **4e.** Write **`built-and-verified`** to the manifest `status` column **per part, here and only here**,
  after that part's built run — Skill Step 3 wrote nothing. Skill Step 1b's resume reads it. §4.
- **4f.** Only then clean up: every verification worktree **and its live stack**, its throwaway branch,
  the ephemeral `<scratch>/*.patch` — **never** `<plan-dir>/split/<part>.paths`. `down` a green
  part's stack between parts. §5.

### 5. The sequential push → PR → CI → merge loop

Ship the parts **one at a time**, each on a branch cut fresh from the then-current
`origin/<default-branch>`. **Read `references/pr-loop.md` first** — it owns every exact command, the
manifest writes a resume depends on, and a verified-facts ledger correcting four assumptions inherited
here (5a, 5c, 5g, 5d's GraphQL reuse). **Orchestrator-only — never delegate this step:**
`push-gate.sh`, `<bot-push-script>` and `pr-finish.sh` resolve their target from the Bash cwd, which
does not persist in a subagent.

- **5a. Cut part *k*'s branch from a freshly-fetched `origin/<default-branch>`** (first run the "Moved main" check below, after 1b has recorded any already merged `pushed` row; a conflict there stops the cut) via
  `make wt-new REPO=<repo-dir> BRANCH=<part-branch>` from `~/code` — **`git checkout -b` is
  hook-DENIED** here (allowed only on a default branch that is *ahead* of origin), and `wt.sh` does not
  fetch for you. Cutting **fresh per part**, rather than pre-cutting all N branches, is what keeps
  `push-gate.sh`'s `git cherry` staleness guard satisfied after each squash-merge. §2.
- **5b. Rebuild part *k*'s patch — a fresh rebuild, not a reuse** (Skill Step 4's cleanup deleted the
  verification patches; only `<part>.paths` survived). Read part *k*'s **literal** `base-SHA` from the
  manifest — recorded once in 1d, never recomputed here, never a shell variable — hard-code it into the
  diff, and splice the `.paths` lines in literally after `--` (**`git diff` has no
  `--pathspec-from-file`**: exit 129). Apply **bare** inside the part's worktree, then commit with one
  single-line `-m` plus repeated **`--trailer`** flags (`Original-Commit:` listing the squashed SHAs,
  plus `Co-Authored-By:` and `Claude-Session:`) — a heredoc message is blocked, and repeated `-m` would
  split the trailer block into paragraphs. Delete `<scratch>/<part>.patch` afterwards. **A part patch that
  fails to apply onto the fresh part branch is a conflict** (even when the check said clean): handle it as
  "Moved main" below says. §3.
- **5c. Gate, then push.** `~/code/.claude/scripts/push-gate.sh <part-branch>` is a **hard
  precondition, not `/git-push`'s business**: `<bot-push-script>` exits 6 without a passing result for
  the exact HEAD sha, and `require-push-gate.sh` refuses the call. `git push` runs as **its own Bash call
  with nothing chained or piped** (rule `ops: all`, so even a pipe is denied). The bot script needs **no**
  `dangerouslyDisableSandbox` — it is sandbox-excluded; only the `Bot identity: n/a` SSH fallback does. §4.
  If the gate is killed for low memory, poll `make -C ~/code wt-capacity REPO=<repo-dir>` until
  `suites_ceiling` > 0 and relaunch it without asking (standing authorization, same rule as `/git-push` Step 7d), except exit 90 = too big alone (preempted again while running alone), which is a STOP. **A failed part gate may be a moved `main`:** apply "Part gate that fails on newer `main`" below before deciding; only when every condition holds does it write `push-again` (or heal in-session), otherwise it stops as today.
- **5d. Open the PR** with the part's scope in title and body, a link to the original PR, a
  `Split from #<original>` line, and a **`Plan-Steps:`** header carrying the manifest's `plan-steps`
  cell **verbatim** — a comma-separated list of step numbers, never a contiguous `A-B of N` range, and
  the literal `Plan-Steps: none (unrelated changes)` for the unrelated part. **That is the header plan
  Step 7's companion `/pr-review` change will parse** to scope Plan Conformance. Compose the body with
  the Write tool and pass `--body-file` (a heredoc body is blocked); board, assignee and the **PR
  reviewer** seam's reviewer come from `pr-finish.sh`, which already reuses `git-push`'s
  `references/graphql/*.graphql` — never re-author that GraphQL inline. §5.
- **5d′. Link the part's PR to the plan** (so the plans dashboard shows every part before it merges): once the PR is
  open, run `~/code/.claude/scripts/plan-pr-link.sh add <plan-file> <part-PR-URL>` with the plan file resolved in 1a
  (idempotent; skip for the unrelated-changes part and when the branch has no plan; exit 2/3/6 is a warning to report,
  not a stop; exit 6 = plan file locked, non-fatal, rerun the command). 5i's sync carries the edit.
- **5e. Issue wiring:** only the **last** part in merge order carries `Closes #<issue>`; every earlier
  part carries `Part of #<issue>`; the unrelated-changes part gets its **own** issue, since it is not
  part of the original work. The trap: `/git-push` appends `Closes` automatically, so reused naively all
  parts close the same issue and the *first* merge closes it prematurely. §5. **The umbrella follows the
  same rule:** when the plan is a phase of a master, resolve `<master-issue-number>` and `<is-final-phase>`
  exactly as `/git-push` Step 2c items 3-4 do (the master via the `**Master plan:**` link, final phase =
  every other phase `finished: true`). If it is the final phase, the **last** part also carries
  `Closes #<master-issue-number>`, and every earlier part says "Part of #<umbrella>" in prose, never a
  closing keyword; then include `<master-issue-number>` in that last part's `pr-closing-check.sh --expect`.
  *Why:* a 7-part split's last PR closed only its own sub-issue, so umbrella #828 stayed open after every
  phase had merged. `plan-lifecycle.sh close-issues` now also closes a master's umbrella once all its phases
  are merged, as a backstop.
- **5f. Write `pushed` into the manifest's `status` column** the moment the branch is pushed and the PR
  is open — the write 1b's resume reads to skip 5a-5e and re-enter at 5g. §5-§6.
- **5g. Wait for CI** with `GH_TOKEN=$(<token-generator>) gh pr checks <PR#>`, polled by the **Monitor
  tool or `/loop` dynamic mode — never a shell poll loop**. Fetch failure logs through
  `gh-log-fetch.sh`, which exists to survive the sandbox's `~/.cache/gh` denial — run it from `~/code`
  with a **mandatory** `--repo <Repo slug>`, prefixed `GH_TOKEN_GENERATOR=<token-generator>` only when
  the seam differs from the wrapper's own resolution order. §7.
- **5h-ui. Judge each part's UI change before the hand-back (manual splits too).** Judge the part's
  diff (`git diff origin/<default-branch>...HEAD` in the part worktree) with the one shared question in
  `~/code/.claude/ui-change-check.md` (read it and the diff; judge by meaning, not file type), by one
  read-only subagent (`model: sonnet`) that returns exactly `ui_change: yes|no|unsure` and `ui_reason:
  <one plain sentence: what a person will or will not notice>`; a missing or malformed answer is
  `unsure`, and `unsure` counts as `yes`. A reason that only names files, folders or languages is
  malformed: ask once more, then use `unsure`. For
  `yes` or `unsure`, capture desktop and mobile screenshots per `/git-push` Step 9b and send them per
  Step 11 (`SendUserFile` first; when absent, print the `<plan-dir>/screenshots/` path instead) **before**
  the hand-back. **Reuse approved images, without asking:** when the user already approved images of the
  unsplit branch that show this part's states, and nothing visible changed since that approval, send those
  again instead of capturing, and write `--screenshots "reused:<plans-relative screenshots folder> approved at <sha>"` (never
  `captured`: the writer refuses images older than the head commit). A state the approved images do not show,
  or a visible change since, needs a fresh capture. For `no` the status is `not-ui`. The user's own `/git-push` was the go-ahead for the
  split, so no second wait is added. Then write the part's `waiting-merge` record (the command is in 6f's
  per-part bullet), as its own Bash call, once the PR is open and green and its manifest row is `pushed`.
  A part judged `yes` or `unsure` never gets this record without `captured`, `reused:<where>` or `missing:<reason>` (the
  writer refuses it). The record binds to the part branch and the PR head. A failed write changes
  nothing else; no record means a chain stops, never that it continues.
- **5h. Check the record, then hand back to the user for the merge.** With a plan file, first run
  `~/code/.claude/scripts/stage-result.sh check <repo>/<plan-name> --stage split-pr --json` as its own Bash
  call: the newest record must be `waiting-merge` for **this** part's PR number. If it is not, do 5h-ui now
  and check once more; if it still is not, say so in one line and hand back anyway. Every part needs its
  own record, not only the first. Merging is the human's call; the skill resumes from the
  manifest. Then **confirm the merge programmatically** (`pr-state.sh <repo-dir> <part-PR#>`, read its
  `VERDICT:` line; it also records the PR in the plans' `pr_done:`, which 5i's sync publishes. Fallback
  `git cherry origin/<default-branch> <part-branch>`) and only then write `merged` into
  **both** `merge-status` and `status`: a human's "merged" in chat is **not** evidence. Re-fetch, cut
  part *k+1*, and **never chain it off part *k*'s branch** — the squash-merge makes those commits stale
  duplicates the gate hard-blocks, and a PR based on a part branch runs zero checks. §8.
- **5i. Sync after every part**, once that merge is confirmed: 1g's five-call sequence, same
  stop-and-report rule when neither a changed SHA nor an explicit "nothing to commit" holds. §9.
- **5j. Hardening part (HP) — the final PR, whenever `<plan-dir>/split/flakes.md` is non-empty.** A
  flake found by any gate or CI run of any part (see 4d) is fixed here, never left for "a follow-up".
  Once the last original part is merged and confirmed, add an `HP` row as the manifest's last row (`status:
  planned`, `plan-steps: none (flake hardening)`, branch `split/<topic>-hp-flake-hardening`), cut it
  fresh from the updated `origin/<default-branch>` (5a), and have one subagent fix every logged flake at
  its root cause (explicit readiness wait or deterministic interaction; a timeout bump only when
  profiling shows the real worst case exceeds the default), then repeat the failing test in isolation
  and gate the part (5c) like any other. It gets its **own issue** (5e's unrelated-changes rule, never
  `Closes` the original) and its body lists each flake, the evidence and the fix. Each part's PR body
  already notes the flake it hit, pointing at HP. The split is not finished until HP is merged; Step 6
  runs after it. If a flake's fix is not obvious or large, ask the user via `AskUserQuestion` rather than
  dropping it. The plan's `one_pr` key (1b) does not stop the `HP` part of an exempt manifest: the split
  already happened before the key, and `HP` only hardens tests.

### 6. Disposition, and the downstream skills that assume one PR

Runs only once **every** part (including the hardening part HP when 5j applies) shows `merged` in the manifest, programmatically confirmed (5h). **Read
`references/disposition.md` first** — every exact command, the irreversibility gates, and a ledger
correcting **seven** assumptions inherited here. **Orchestrator-only, like Steps 3 and 5:** every call
resolves its target from the Bash cwd, which does **not** persist in a subagent; else **STOP and report**.

- **6a. Cross-link, then close the original — never `--delete-branch`** (`-d` deletes the branch before
  6b's archive re-check). `gh pr close` takes **only** `-c, --comment` — **no `--body-file`** — so the
  multi-line cross-link goes through a separate `gh-bot.sh pr comment … --body-file` (Write-tool body).
  Closing late keeps the review-thread anchoring and the green-CI evidence alive. §1. **Skip 6a when the original PR is
  already closed** (a `push-again` repair or an in-session heal closed it before the re-split).
- **6b. Delete the branch, without asking when it is safe** (the user's standing answer, 2026-12-28).
  Safe means all four, each checked now: every part PR reads `MERGED` from `pr-state.sh`; `test -s` passes
  on all five `<plan-dir>/split/` artifacts; the branch tip is still the head SHA in `original-pr.md`; its
  worktree has an empty `git status --porcelain`. An empty or missing artifact is STOP and report; any
  other check that fails or cannot be read needs your own `AskUserQuestion` naming it. **Gate it yourself:
  the harness will not prompt** (`allow-git-ops.sh` only *defers* `branch:-D`; `Bash(git branch:*)` then
  allows it). Say in the final report what was deleted. Clear the branch's
  worktree (`make wt-rm`, which stops what runs inside it first; a `wt-rm` refusal is reported in one line, never
  forced or retried by hand) or git refuses; `git branch -D` (`-d` fails "not fully merged"), then
  `gh-bot.sh api -X DELETE repos/<Repo slug>/git/refs/heads/<branch>` — never `git push --delete`. §2.
- **6c. Record, never rewrite.** Leave the plan's `branch:` and its implementation checkboxes alone; add
  `split_into: [<every part PR#, incl. HP>]` (inline list) below the `github_issue*` keys. **This key is
  what lets `make plan-reconcile MERGED=1` mark the master step merged** — a split branch was never pushed,
  so without it the reconcile finds no merged PR and leaves the master at "done — awaiting merge".
  Then close out the manifest and finish the plan's own bookkeeping, **when every plan step is verifiably
  done** (never assume): tick a "split the PR" to-do the plan carries (this split fulfils it), set
  `finished: true` **in the plan's `## Status` section** (the line the lifecycle reads, never a new
  frontmatter key; only after 6d leaves no unticked, undeferred manual item other than the after-merge boxes it hands to the chain), and drop a `worktree:` frontmatter key whose worktree `make wt-rm` removed. Then
  close the topic by which kind of plan it is:
  - **A phase of a master plan:** run `make plan-reconcile REPO=<repo-dir> MERGED=1`
    (it ticks the step's boxes and writes `merged — PRs #A–#B (date, sha)`; a plan not yet `finished: true`
    is skipped; exit 6 = a plan file was locked and skipped: non-fatal, rerun is safe; a status already `deployed` or `live-checked` is kept, never rewritten back to `merged`). Fall back to disposition §3's manual `**Status:**` edit only if it cannot (also fix a stale
    `**Status:**` on an earlier phase this one `Depends on` only if its merge is verifiable).
  - **A standalone plan (no master):** `plan-reconcile` does not apply (it reports `no master step found`).
    From `~/code` run `.claude/scripts/plan-lifecycle.sh complete <repo-dir> <topic>`, which verifies
    `finished: true` and moves the topic to `completed/`, never by a hand-typed `git mv` (exit 3 = not finishable: read its reason).

  Finally **sync** via 1g's five-call sequence. §3-§4.
- **6d. Walk the manual rollout (R) before reporting the split done.** Rerun 2d's `grep` on the plan
  (it is the source of truth for R; the manifest's `## Manual rollout` section is only the index), then take
  the after-merge boxes out of it (next bullet) and walk the rest in plan order:
  - **Hand an after-merge box to the chain; never run or ask it here.** An after-merge box is exactly what
    `plan_parse.after_merge_boxes` returns: an unticked box whose text starts `(manual, post-merge)` and that is
    not `[ci:]`. A bare `(post-merge)` box or a `[ci:]` box is not one (plan-status.sh lists no ids and counts
    both as held; judge each line by this rule, never by 2d's looser `grep`). The
    after-merge stage does them after the last part merges, so 6d does not run them, ask about them or tick
    them. List each in the hand-back as `left for the after-merge stage: step N: <item>`.
  - **Run it yourself** (any other R item) when it is a read-only check, or a non-destructive host command the repo's
    standing rules let you run.
  - **Ask via `AskUserQuestion`** (any other R item) for anything only the user can do or must approve: secrets and
    tokens (always ask before any is set), admin-UI approvals, phone or visual checks, destructive
    commands.
  - **Tick the plan box only with evidence** (command output, a run URL, the user's confirmation),
    citing it on the item. This is the one plan-checkbox edit §3 allows. An item the user postpones
    becomes `- [~]` only with their agreement.
  - Sync, write the 6f result record, then hand back with every item still open listed as `waiting on you: step N: <item>`
    and every after-merge box as `left for the after-merge stage: step N: <item>`. When any after-merge box is
    left and no chain runs this split (2d's `stage-chain.sh policy` exits 1), the hand-back also prints
    `/after-merge <repo>/<plan-name> --pr <last part PR>` to run by hand, since a manual `/split-pr` has no one else
    to start the stage; with a chain, the `split-complete` record starts it and nothing is printed.
    The plan is not `finished: true` while any R item other than an after-merge box is unticked and not deferred.
- **6e. Warn about the one-PR assumptions** when handing back: parts go strictly **one at a time** (one
  fixed-name topic `tmp/`, shared and wiped); `/pr-review` usually lands on a picker where **"Skip plan
  conformance"** is right, and flags every step missed if a plan *is* resolved; `/git-push`'s
  plan-`branch:` prompt gets **"push anyway and update `branch:`"**. Fix: a tracked companion. §5-§6.

- **6f. Result record (after 6d's final sync, just before the hand-back text; also the one place every other ending of this skill is recorded).** The record is written after the sync so it also proves the sync finished. Manual runs write it too; it does nothing without a chain. Run it as its own Bash call, with `<repo>` the `Plans bucket` value and `<plan-name>` the basename of the plan file resolved in 1a. Write the one that matches how the run ended:
  - **A rerun on a fully merged, already closed-out split** (every manifest row `merged`, 6a-6d already done): skip to 6f and write the record with `--result split-complete` using the same command below (or `needs-user` when non-after-merge items remain), exactly as 6f decides; never end without a record when a plan file exists. Exit 7 (downgraded to blocked because a row is not merged) is relayed as today.
  - **Every part merged and Step 6 finished with no manual-rollout item left waiting on the user** (after-merge boxes handed to the chain by 6d do not count: only they left means this case, so the chain launches the after-merge stage):

    ```
    ~/code/.claude/scripts/stage-result.sh write --stage split-pr --result split-complete --plan <repo>/<plan-name> --reason "<one line: every part merged and closed out>" --open-items 0
    ```

  - **Step 6 finished but 6d left `<N>` items `waiting on you`** (`<N>` counts only the items that are not after-merge boxes; a `split-complete` record cannot carry open items):

    ```
    ~/code/.claude/scripts/stage-result.sh write --stage split-pr --result needs-user --plan <repo>/<plan-name> --reason "<one line: N manual rollout items wait on the user>" --open-items <N>
    ```

  - **The user declined the parts in 2d** (chose abort, or left the split unaccepted):

    ```
    ~/code/.claude/scripts/stage-result.sh write --stage split-pr --result needs-user --plan <repo>/<plan-name> --reason "<one line: the user declined the proposed parts>"
    ```

  - **A part that is green and waits for its merge** (written by 5h-ui for every part, in manual splits too, never at the end of the skill; `<part>` is the manifest row's part and the row's `status` is already `pushed`):

    ```
    ~/code/.claude/scripts/stage-result.sh write --stage split-pr --result waiting-merge --plan <repo>/<plan-name> --reason "<one line: part N of M is green and waits for the merge>" --pr <part-PR#> --part <part> --ui-change <yes|no|unsure> --ui-reason "<the one-line reason>" --screenshots "<captured|not-ui|missing:reason|reused:where>"
    ```

  - **One-PR key refusal (1b)**: the fixed reason for a `valid` key, or the fixed one for an `invalid` key; nothing pasted into it (the key's reason or error goes only in the final report):

    ```
    ~/code/.claude/scripts/stage-result.sh write --stage split-pr --result blocked --plan <repo>/<plan-name> --reason "plan says one PR so split-pr refuses it, see the one_pr key in the plan" --clears user
    ~/code/.claude/scripts/stage-result.sh write --stage split-pr --result blocked --plan <repo>/<plan-name> --reason "plan one_pr is invalid, run plan-mark.sh one-pr" --clears user
    ```

  - **Any STOP and report** (a failed check, a red local gate, a sync SHA mismatch, the union invariant not holding, CI not green, a missing seam key) once the plan file is known:

    ```
    ~/code/.claude/scripts/stage-result.sh write --stage split-pr --result blocked --plan <repo>/<plan-name> --reason "<one line: what stopped the run>"
    ```

    Self-clearing blocks: add `--retry outside-check` only when every failing check is in files the plan's own changes did not touch, `--retry low-memory` only after `wait-capacity.sh` itself gave up, `--retry lock-busy` only for a lock another process holds; never for a question, a decision, a failing check in the plan's own changes, or an unclear cause.

    Who can clear it (`~/code/.claude/stage-stopping.md`; never end by telling the user a command Claude may run): add `--clears user` for a decision, sign-in, secret, hardware, protected file or permission denial; `--clears claude --repair push-again` for a moved `main` (the "Moved main" section); `--clears claude --repair rerun-stage` when a plain rerun of this split fixes it; `--clears claude --repair finish-own-work` when this split's own work is left and the same session can finish it. Never with `--retry`.

  A declined 6b branch-delete question is not an end of the split (the split is already complete) and changes nothing here. No record on a split with no plan file, on a STOP before 1a resolved the plan, and on the per-part hand-back for a merge in 5h (that `waiting-merge` record comes with the UI judgment in 5h-ui, not here); the absence of a record means a chain stops. Exit 0 = written. Exit 7 = written but downgraded to `blocked` because a claim failed (for example a manifest row not `merged`): relay the reason printed on stderr in one line. Any other non-zero exit (2, 4, 6) = no record exists: report `result record not written (exit N): <stderr line>` in one line. A failed or missing write never fails, retries or changes this skill's own work, and no record means a chain stops, never that it continues.

## Moved main

`main` can move while a split is under way. This skill checks for it before each part is built and cut, and repairs a conflict by having `/git-push` merge the newer `main` and hand off a new split of what is left (the `push-again` repair). It reads only the unbuilt change: lines a squash-merged part already put on `main` are never a conflict.

**The check.** From `~/code` as its own Bash call, then `cd ~/code/<repo-dir>` again: `make merge-check REPO=<repo-dir> BRANCH=<branch> PLAN=<repo>/<plan-name>` (`<branch>` is the original branch being split; pass `PLAN` whenever there is a plan; `<repo-dir>` is `stronghold` for the stronghold, handled by the same target). Decide from the stdout line, never the exit code (`make` reports 2 for any failed recipe): `merge-check: clean <sha>` goes on; `merge-check: conflict <sha>` is a conflict (below); **no such line means the check failed**: build nothing, cut nothing, and write 6f's `blocked` record with the error text (`--retry outside-check` only where 6f allows it). Run it before building each part (3-pre) and before cutting each later part's branch (5a, after 1b has recorded any already merged `pushed` row).

**What counts as a conflict.** A `merge-check: conflict` line at any of those points; a part patch that fails `git apply` onto the fresh part branch (5b), even when the check said clean; and a part gate that fails only because `main` moved ("Part gate that fails on newer `main`" below).

**Repairing a conflict.**

1. **A part is `pushed` with an open PR:** write no `push-again`. Go on to that part's hand-back (5h-ui, 5h); the existing waiting-merge conflict fixer handles that PR, and the check runs again before the next cut.
2. **Otherwise** run 4f's cleanup first (every verification worktree and its stack, the throwaway branch, the patches; never `--force`), so no part worktree is left behind, then:
   - **A chain session** (`stage-chain.sh policy` exits 0, or any outcome other than the exit 1 below): write this record, as its own Bash call, and stop. The chain voids the unbuilt remainder, closes an open original PR and relaunches `/git-push`. Never add `--retry` to it.

     ```
     ~/code/.claude/scripts/stage-result.sh write --stage split-pr --result blocked --plan <repo>/<plan-name> --reason "<one line: main moved under the split>" --clears claude --repair push-again
     ```
   - **A split no chain launched** (`stage-chain.sh policy` exits 1 with no output, and only then): heal in this session. Run `~/code/.claude/scripts/stage-chain.sh void-split <repo>/<plan-name> --in-session` as its own Bash call; it voids only the unbuilt rows, closes an open original PR and marks the new `split-void/<epoch>/` folder with an `in-session` file. Exit non-zero (it refuses when two marked folders exist: the limit is two heals, so a third conflict) writes the `push-again` record above and stops. Otherwise invoke `/git-push <repo-dir>:<branch> --in-session-heal <epoch>` (`<epoch>` is the name of the newest `split-void/` folder that holds the `in-session` file). That git-push takes Step 7e's handoff path without asking, never invokes `/split-pr` and prints no command; continue from the new handoff (`references/pre-pr-mode.md`), or end if the change went out as one PR. A `chain-launched` or `chain-unclear` session never heals in-session; it only writes the record.

**Part gate that fails on newer `main`.** Only 5c's `push-gate.sh` on the part branch runs on a tree holding a `main` newer than the part's recorded `base-SHA`; Step 4's gates and 3e's union check run at the recorded `BASE`, so their failures keep today's stop. A failed 5c gate is a moved `main` only when **all four** hold: `origin/<default-branch>` differs from the part's `base-SHA`; the gate's result file names the failing suites; the same suite targets **pass** on the recorded `base-SHA` with the patches of parts 1..k applied (those already in that base left out); and they **fail again** on a rerun of the newer tree. Then run 4f's cleanup and repair as "Repairing a conflict" says (`push-again`, or the in-session heal), under the same bounds; git-push merges the newer `main` and its own gate and fix rounds repair the breakage. Anything else (the suite fails at the base too, passes on the rerun, cannot be named, built or run, or the gate gave no verdict) is not a moved `main`: today's handling (4d for a flaky test, otherwise STOP).

**A `void` re-split.** A manifest with `void` rows beside a new `/git-push` handoff is planned again for what remains, as `references/pre-pr-mode.md` ("A re-split after `void` rows") says.

## References

Read one level deep, on demand. All six live in `references/` beside this file; the first five end
with a verified-facts ledger (**LIVE** rows came from the real rehearsal).

- `slice-planner-prompt.md` — the full planner subagent prompt: input format, the generator-ownership
  rule with counter-examples, the atoms table, the inert-superset and amend-in-later-part rules, the
  unrelated-changes bucket, the output schema. **Step 2b**: hand its §1 prompt to the planner.
- `invariant-checks.md` — the exact partition, worktree, build, commit and tree-hash sequences with
  flag-by-flag rationale; the spurious-failure catalog (moving base, rename detection, mode bits,
  CRLF/`.gitattributes`, submodule gitlinks, wrong-tree applies); the mismatch protocol. **Step 3.**
- `ci-gates.md` — the per-repo "what fails on a partial change" catalog: the prefix rule, one-time
  worktree init, gate tiers, per-part recipes, which cheap gates lie, marker derivation, the local ↔ CI
  job map, the `status` write, the cleanup forms. Stack specifics tagged. **Step 4**, before any gate.
- `pr-loop.md` — the per-part push → PR → CI → merge procedure: branch creation (`make wt-new`, not
  `git checkout -b`), the patch rebuild and trailer commit, push gate and push shapes, the PR body
  contract and `pr-finish.sh`, the CI wait and log fetch, the merge confirmation and what the merge
  does on its own (auto-deleted remote ref, one staging deploy), the manifest writes. **Step 5.**
- `disposition.md` — the close + cross-link calls and `gh pr close`'s missing body-file flag, the
  archive re-check and self-gated branch deletion, which branch still needs an explicit remote delete,
  `split_into:`, the sync, and the one-PR assumptions downstream with the right answer. **Step 6.**
- `pre-pr-mode.md` — the `/git-push` Step 7e handoff: the push-gate entry check that replaces green
  CI, why no re-review is needed, and the per-step deltas. **Read first when `--pre-pr` is passed.**

## Status

**Fully verified.** Steps 1-3 by plan 9a/9b, Step 4 by 9c, Steps 5-6 by 9d's **live** rehearsal (PRs
#815/#816: real push gate, bot push, `pr-finish.sh`, 36 green checks, a real merge, then close +
cross-link + branch deletion). Standing caveats, all by design: **the merge is always the human's**
(both `gh-bot.sh pr merge` spellings are harness-denied); **Steps 3, 5 and 6 are orchestrator-only**
(no persistent subagent cwd).
