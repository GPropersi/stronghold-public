#!/usr/bin/env bash
#
# stronghold-sync.sh — commit + push stronghold DOCUMENTS (plans, reviews, research, changelog, notes) to main.
#
# Called as the FINAL step of any central skill that writes to the stronghold
# plans store / changelog (plan-creator, master-plan-creator,
# master-plan-orchestrator, design-doc, plan-reviewer, apply-plan-review,
# run-plan, run-review, next-step-taker). The stronghold (~/code, origin
# OWNER/stronghold) tracks workflow/skills/plans — not app source — and pushes
# docs DIRECT to main with no PR/review gate (see ~/code/CLAUDE.md "Git Workflow"
# and "Stronghold Auto-Sync"). CODE (.claude/**, Makefile, CLAUDE.md, ...) never goes
# through this script: it lands only through a stronghold branch (stronghold-land.sh).
#
# Behavior (everything below runs under the land lock, so a sync and a landing never overlap):
#   * Takes ~/.local/state/stronghold/land.lock (flock; $SL_STATE_DIR overrides the folder), waiting
#     $STRONGHOLD_SYNC_LOCK_WAIT seconds (default 120); exit 4 with nothing committed on timeout.
#   * `git fetch origin main` (timeout $STRONGHOLD_SYNC_FETCH_TIMEOUT, default 60; failure exit 4,
#     nothing committed). A local main that is only behind origin/main is fast-forwarded (never a
#     merge commit; if that cannot apply, exit 3).
#   * Refuses (exit 3) when local main holds unpushed commits that touch a code path.
#   * Unpushed docs-only commits (an earlier failed push) that diverged from origin/main are replayed
#     onto it in a scratch worktree (a conflict exits 3 and changes nothing), then pushed even when
#     nothing new is staged. Other sessions' staged/unstaged files end up as they were.
#   * Records new plan activity: runs `plan-activity.sh --reconcile` (appends events to the append-only
#     plans/activity.jsonl), bounded by $PLAN_ACTIVITY_SYNC_TIMEOUT seconds (default 60). A failure or
#     timeout only warns; the sync continues.
#   * Stages ONLY the docs class (lib/stronghold_paths.py): plans/, changelog/, misc/*.md and root-level
#     *.md except CLAUDE.md — never a blanket `git add -A`. Changed code paths are left alone and listed
#     ("left behind"). The commit uses an explicit pathspec, so anything another session staged stays
#     staged and uncommitted. A staged rename or removal of a docs path (old file gone from disk) is
#     committed as it is. A staged rename from a docs path to a code path commits the docs-side
#     removal only, and the code side is listed as left behind.
#   * The plans lint runs over the whole tree before anything is staged. A plan topic that is new or
#     changed and not yet committed, and whose files carry a plans-lint error, is left behind whole
#     (plan, reviews, research; unstaged changes and all), named with its errors; everything else is
#     committed and pushed. An error the script cannot tie to such a topic (a committed plan, a loose
#     file) still refuses (exit 1).
#   * Hygiene lint (secrets, mock PNGs, changelog format) runs on the staged docs only, in a scratch
#     checkout built from HEAD plus those docs, so code lint errors never block a docs sync.
#   * Range secret scan over origin/main..HEAD before every push (a token added and removed again in
#     two commits still blocks: exit 1, nothing pushed).
#   * Commits with the message passed as $1 (or a generic timestamped default), then pushes main (timeout
#     $STRONGHOLD_SYNC_PUSH_TIMEOUT, default 60; on timeout exit 4 and the commit stays local for the next sync).
#   * Skips cleanly (exit 0, no commit) when there is nothing to commit or push.
#   * SAFETY GUARD: refuses to run unless origin is the stronghold (OWNER/stronghold) AND the current
#     branch is the default branch — so it can never fire inside a sub-repo working tree or on a feature branch.
#
# Exit: 0 ok | 1 lint/secret finding or push refused | 3 precondition (unlanded code commits, ff/rebase
#       cannot apply) | 4 could not run (lock, fetch, git init/add/commit, push timeout, helper missing): "busy / retry later", not
#       a failure of the content; nothing was committed and the next run picks the same files up.
#
# Usage:
#   stronghold-sync.sh "plans(app-main): plan-reviewer login-enumeration-hardening"
#   stronghold-sync.sh          # generic timestamped message
#
# Keep the message free of shell metacharacters `;` `&&` `||` `$(` and backticks:
# the PreToolUse compound-command / command-substitution guard hooks inspect the
# whole invocation string and will BLOCK the call if the message contains them
# (a `;`+space or `&&`/`||` reads as a command chain). Plain parens are fine
# (that's why the `plans(<repo>):` prefix is safe). Kebab-case plan names never
# trip this; only hand-written prose messages need the care.
#
# Run it WITHOUT dangerouslyDisableSandbox: the script is in sandbox.excludedCommands (so the SSH
# push works from the sandbox session); origin is git@github.com:OWNER/stronghold.git.
set -euo pipefail

# Resolve the stronghold root from this script's own location, independent of cwd.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STRONGHOLD="$(cd "$SCRIPT_DIR/../.." && pwd)"
LIB="$SCRIPT_DIR/lib"
cd "$STRONGHOLD"

log() { printf '%s stronghold-sync: %s\n' "$(date '+%Y-%m-%dT%H:%M:%S%z')" "$*" >&2; }
die() { local code="$1"; shift; echo "stronghold-sync: $*" >&2; exit "$code"; }

# --- safety guard: only the stronghold, only on its default branch -----------
origin_url="$(git remote get-url origin 2>/dev/null || true)"
if ! printf '%s' "$origin_url" | grep -qiE '[:/]OWNER/stronghold(\.git)?/?$'; then
  die 1 "origin is not OWNER/stronghold ($origin_url) — refusing to run."
fi
branch="$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo '')"
if [ "$branch" != "main" ]; then
  die 1 "on branch '$branch', not main — refusing to auto-push. Commit/push manually."
fi

# --- commit message ----------------------------------------------------------
msg="${1:-}"
if [ -z "$msg" ]; then
  ts="$(date '+%m-%d-%Y %H:%M')"
  msg="chore(stronghold): auto-sync plan/review/changelog ($ts)"
fi

# --- scratch dirs, always removed --------------------------------------------
mkdir -p /tmp/claude
rebase_dir=""
lint_dir=""
plans_lint_log=""
plans_left_file=""
cleanup() {
  if [ -n "$plans_lint_log" ] || [ -n "$plans_left_file" ]; then
    rm -f -- "$plans_lint_log" "$plans_left_file"
  fi
  if [ -n "$rebase_dir" ]; then
    git worktree remove --force "$rebase_dir" >/dev/null 2>&1 || true
    rm -rf -- "$rebase_dir"
    git worktree prune >/dev/null 2>&1 || true
  fi
  if [ -n "$lint_dir" ]; then
    rm -rf -- "$lint_dir"
  fi
}
trap cleanup EXIT

# --- the land lock: a sync and a landing never run at once -------------------
state_dir="${SL_STATE_DIR:-$HOME/.local/state/stronghold}"
lock_wait="${STRONGHOLD_SYNC_LOCK_WAIT:-120}"
mkdir -p "$state_dir" || die 4 "cannot create the state folder $state_dir"
exec 9>"$state_dir/land.lock" || die 4 "cannot open the land lock $state_dir/land.lock"
if ! flock -w "$lock_wait" 9; then
  die 4 "the land lock $state_dir/land.lock is still held after ${lock_wait}s — nothing committed. Retry."
fi
log "lock acquired"

# --- fetch -------------------------------------------------------------------
fetch_wait="${STRONGHOLD_SYNC_FETCH_TIMEOUT:-60}"
fetch_started=$SECONDS
fetch_rc=0
timeout "$fetch_wait" git fetch --quiet origin main 9>&- || fetch_rc=$?  # 9>&-: a lingering ssh must not inherit the lock
log "fetch rc=$fetch_rc duration=$((SECONDS - fetch_started))s"
if [ "$fetch_rc" -ne 0 ]; then
  die 4 "git fetch origin main failed (rc=$fetch_rc, timeout ${fetch_wait}s) — nothing committed."
fi

# classify_paths: NUL-separated paths on stdin -> `<docs|code><TAB><path>` lines.
classify_paths() {
  tr -s '\0' | xargs -0 -r python3 "$LIB/stronghold_paths.py" classify
}

# --- unlanded code commits on local main -------------------------------------
unpushed_code="$(git log -m -z --name-only --format= origin/main..HEAD | classify_paths | sed -n 's/^code\t//p')" ||
  die 4 "cannot classify the paths of the unpushed commits (is python3 / lib/stronghold_paths.py available?)"
if [ -n "$unpushed_code" ]; then
  shas="$(git rev-list --abbrev-commit origin/main..HEAD | tr '\n' ' ')"
  newest="${shas%% *}"
  die 3 "local main holds unlanded code commits ${shas% }. Move them to a stronghold branch, then re-run this script: (1) from ~/code run \`make wt-new REPO=stronghold BRANCH=stronghold/<topic> FROM=${newest}\` (its own Bash call; the new branch keeps every commit up to ${newest}), (2) in ~/code run \`git reset --keep origin/main\` (puts main level with origin and keeps uncommitted edits; it refuses rather than lose any), (3) build and land the branch with the normal route (/git-push, then stronghold-land.sh land)."
fi

# --- bring local main level with origin/main ---------------------------------
head_sha="$(git rev-parse HEAD)"
remote_sha="$(git rev-parse origin/main)"
if [ "$head_sha" != "$remote_sha" ]; then
  if git merge-base --is-ancestor HEAD origin/main; then
    merge_err=0
    git merge --ff-only --quiet origin/main || merge_err=$?
    [ "$merge_err" -eq 0 ] || die 3 "main is behind origin/main and cannot fast-forward (rc=$merge_err); nothing committed. Resolve and rerun."
    log "fast-forwarded main to origin/main"
  elif ! git merge-base --is-ancestor origin/main HEAD; then
    # Diverged docs-only commits: replay them onto origin/main in a scratch worktree, then move the
    # checkout with a two-way read-tree, which keeps other sessions' staged and unstaged files.
    mapfile -t unpushed < <(git rev-list --reverse origin/main..HEAD)
    rebase_dir="$(mktemp -d /tmp/claude/stronghold-sync-rebase.XXXXXX)"
    git worktree add --quiet --detach "$rebase_dir" origin/main >/dev/null 2>&1 ||
      die 4 "cannot create the scratch worktree for the rebase"
    if ! git -C "$rebase_dir" cherry-pick --empty=drop "${unpushed[@]}" >/dev/null 2>&1; then
      git -C "$rebase_dir" cherry-pick --abort >/dev/null 2>&1 || true
      die 3 "local docs commits conflict with origin/main (rebase aborted, nothing changed). Resolve by hand."
    fi
    new_sha="$(git -C "$rebase_dir" rev-parse HEAD)"
    if ! git read-tree -m -u HEAD "$new_sha" >/dev/null 2>&1; then
      die 3 "cannot move the working tree onto the rebased docs commits (a local change touches the same files); nothing changed."
    fi
    git update-ref -m "stronghold-sync: rebase docs commits onto origin/main" refs/heads/main "$new_sha" "$head_sha"
    log "rebased ${#unpushed[@]} unpushed docs commit(s) onto origin/main"
  fi
fi

# --- activity log: record new plan events before staging ---------------------
# The reconciler appends git/tree-derived events the log lacks (plans/activity.jsonl).
# It must never block the sync: a failure or timeout only warns (its stderr, incl.
# "git history unavailable; stamps only", stays visible).
if ! timeout "${PLAN_ACTIVITY_SYNC_TIMEOUT:-60}" "$SCRIPT_DIR/plan-activity.sh" --reconcile >&2; then
  echo "stronghold-sync: warning: plan-activity reconcile failed or timed out — continuing without it." >&2
fi

# --- which changed paths are documents, which are code -----------------------
mapfile -d '' -t changed < <({ git diff -z --name-only --no-renames HEAD; git ls-files -z -o --exclude-standard; })
docs=()
code=()
if [ "${#changed[@]}" -gt 0 ]; then
  classes="$(printf '%s\0' "${changed[@]}" | classify_paths)" ||
    die 4 "cannot classify the changed paths (is python3 / lib/stronghold_paths.py available?)"
  while IFS=$'\t' read -r cls path; do
    case "$cls" in
      docs) docs+=("$path") ;;
      code) code+=("$path") ;;
    esac
  done <<<"$classes"
fi
if [ "${#code[@]}" -gt 0 ]; then
  echo "stronghold-sync: left behind (code, land through a stronghold branch): ${#code[@]} paths" >&2
  printf '  %s\n' "${code[@]:0:10}" >&2
fi

# --- plans lint: a new or changed topic that fails it is left behind whole ---------------------
if [ "${#docs[@]}" -gt 0 ]; then
  plans_lint_log="$(mktemp /tmp/claude/stronghold-sync-plans-lint.XXXXXX)"
  plans_left_file="$(mktemp /tmp/claude/stronghold-sync-plans-left.XXXXXX)"
  gate_rc=0
  python3 "$LIB/plans_lint_gate.py" --root "$STRONGHOLD" --lint "$SCRIPT_DIR/workflow-lint.sh" >"$plans_left_file" 2>"$plans_lint_log" || gate_rc=$?
  cat "$plans_lint_log" >&2
  if [ "$gate_rc" -eq 1 ]; then
    die 1 "workflow-lint plans errors (full output: $plans_lint_log), refusing to commit."
  elif [ "$gate_rc" -ne 0 ]; then
    die 4 "the plans lint could not run (rc=$gate_rc) — nothing committed."
  fi
  if [ -s "$plans_left_file" ]; then
    mapfile -d '' -t left_topics <"$plans_left_file"
    kept=()
    for f in "${docs[@]}"; do
      skip=0
      for t in "${left_topics[@]}"; do
        case "$f" in "$t"/*) skip=1 ;; esac
      done
      [ "$skip" -eq 1 ] || kept+=("$f")
    done
    docs=("${kept[@]+"${kept[@]}"}")
  fi
fi

# doc_group <path>: the staging group a docs path belongs to.
doc_group() {
  case "$1" in
    plans/*) echo plans ;;
    changelog/*) echo changelog ;;
    misc/*) echo misc ;;
    *) echo root-docs ;;
  esac
}

# needs_add <path>: false for a staged deletion or the old side of a staged rename (gone from both
# the worktree and the index). git add rejects such a path; the commit's pathspec still records it.
needs_add() {
  [ -e "$1" ] || [ -L "$1" ] || git ls-files --error-unmatch -- "$1" >/dev/null 2>&1
}

# --- path-scoped staging (the docs class only, never a blanket add) ----------
for p in plans changelog misc root-docs; do
  group=()
  for f in "${docs[@]+"${docs[@]}"}"; do
    if [ "$(doc_group "$f")" = "$p" ] && needs_add "$f"; then
      group+=("$f")
    fi
  done
  if [ "${#group[@]}" -gt 0 ]; then
    git add -A -- "${group[@]}" || die 4 "staging the $p docs failed — nothing committed. Retry."
  fi
done

# --- anything unpushed (an earlier failed push) --------------------------------
unpushed_count="$(git rev-list --count origin/main..HEAD)"

# --- nothing staged and nothing unpushed? skip cleanly -------------------------
staged_docs=0
if [ "${#docs[@]}" -gt 0 ] && ! git diff --cached --quiet -- "${docs[@]}"; then
  staged_docs=1
fi
if [ "$staged_docs" -eq 0 ] && [ "$unpushed_count" -eq 0 ]; then
  echo "stronghold-sync: no stronghold changes to commit — nothing to do."
  exit 0
fi

# scan_range: the range secret scan over everything that would be pushed.
scan_range() {
  local out rc=0
  out="$(python3 "$LIB/stronghold_gate.py" scan "origin/main..HEAD" 2>&1)" || rc=$?
  if [ "$rc" -eq 1 ]; then
    printf '%s\n' "$out" >&2
    die 1 "the range secret scan found a token pattern in origin/main..HEAD — nothing pushed."
  elif [ "$rc" -ne 0 ]; then
    printf '%s\n' "$out" >&2
    die 4 "the range secret scan could not run (rc=$rc) — nothing pushed."
  fi
}

if [ "$unpushed_count" -gt 0 ]; then
  scan_range
fi

if [ "$staged_docs" -eq 1 ]; then
  # --- hygiene lint on the staged docs only ------------------------------------
  # A scratch repo: HEAD's copy of the support files and of each changed doc as the base commit, the
  # docs as they are now staged on top. Code in the live tree (or staged by another session) is never
  # seen, so a code lint error cannot block a docs sync.
  lint_dir="$(mktemp -d /tmp/claude/stronghold-sync-lint.XXXXXX)"
  git -C "$lint_dir" init -q -b main || die 4 "creating the lint scratch repo failed — nothing committed."
  for f in .claude/secret-scan-allow.txt .claude/seam-keys.json .claude/scripts/stronghold-sync.sh .claude/scripts/lib/access-gate.sh CLAUDE.md "${docs[@]}"; do
    if git cat-file -e "HEAD:$f" 2>/dev/null; then
      mkdir -p "$lint_dir/$(dirname "$f")"
      git show "HEAD:$f" >"$lint_dir/$f"
    fi
  done
  git -C "$lint_dir" add -A || die 4 "staging the lint scratch copy failed — nothing committed."
  git -C "$lint_dir" -c user.name=sync -c user.email=sync@localhost -c commit.gpgsign=false commit -q --allow-empty -m base ||
    die 4 "creating the lint scratch base commit failed — nothing committed."
  for f in "${docs[@]}"; do
    if [ -e "$f" ]; then
      mkdir -p "$lint_dir/$(dirname "$f")"
      cp -p -- "$f" "$lint_dir/$f"
    else
      rm -f -- "$lint_dir/$f"
    fi
  done
  git -C "$lint_dir" add -A || die 4 "staging the lint scratch copy failed — nothing committed."
  lint_rc=0
  lint_out="$(STRONGHOLD_DIR="$lint_dir" "$SCRIPT_DIR/workflow-lint.sh" --group hygiene --staged 2>&1)" || lint_rc=$?
  if [ "$lint_rc" -ne 0 ]; then
    printf '%s\n' "$lint_out" >&2
    # A token-shaped value is a content problem, not a busy signal: say so and never invite a retry.
    secret_rows="$(printf '%s\n' "$lint_out" | grep -F 'secrets.no-token-patterns' | cut -f3 | cut -d: -f1-2 | sort -u | head -n 5)" || secret_rows=""
    if [ -n "$secret_rows" ]; then
      die 1 "a secret-shaped value was found in the staged docs (rows above; file:line: $(printf '%s' "$secret_rows" | tr '\n' ' ')): remove or redact it from the file, then sync again. Nothing was committed."
    fi
    die 1 "workflow-lint hygiene errors in the staged docs, refusing to commit."
  fi

  # --- commit: explicit pathspec, so other sessions' staged files stay staged and uncommitted ---
  git commit -m "$msg" -m "Co-Authored-By: Claude <noreply@anthropic.com>" -- "${docs[@]}" ||
    die 4 "git commit failed — nothing committed. Retry."
  scan_range
fi

# --- push (bounded; a timeout leaves the commit local for the next sync) -------
push_wait="${STRONGHOLD_SYNC_PUSH_TIMEOUT:-60}"
push_started=$SECONDS
push_rc=0
timeout "$push_wait" git push origin main 9>&- || push_rc=$?
log "push rc=$push_rc duration=$((SECONDS - push_started))s"
if [ "$push_rc" -eq 124 ]; then
  die 4 "git push timed out after ${push_wait}s — the commit stays local and the next sync pushes it."
elif [ "$push_rc" -ne 0 ]; then
  die 1 "git push origin main failed (rc=$push_rc) — the commit stays local."
fi
echo "stronghold-sync: committed + pushed to main — $msg"
