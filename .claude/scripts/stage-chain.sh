#!/usr/bin/env bash
#
# stage-chain.sh — control the opt-in chain that starts the next workflow stage when a result record proves it safe.
#
# Usage:
#   stage-chain.sh start <repo>/<plan> [--from plan-reviewer|run-plan|git-push|split-pr] [--check | --practice]
#   stage-chain.sh plan <repo>/<name> --request <file> [--check]   plan X from a request file (a chain that starts at
#                                       plan-creator; same refusals and exit codes as start; 13 = mode is observe)
#   stage-chain.sh ls [--json | --masters [--json]] | show REF | cancel REF | resume REF [--confirm]
#                                       (REF: chain id or <repo>/<plan>; a master run: its m-... id or <repo>/<master>)
#   stage-chain.sh leave REF [--reason "<text>"]   leave a plan's remaining after-merge items (user only; exit 2 = not waiting on
#                                       them, nothing changed; exit 1 = plan-mark failed, nothing changed)
#   stage-chain.sh after-merge <repo>/<plan>   start the after-merge checks by hand for a merged plan with no live chain (user
#                                       only; exit 2 = not enabled yet / not merged / stronghold plan; same refusals as start otherwise)
#   stage-chain.sh void-split <repo>/<plan> [--in-session]   set aside the unbuilt parts of a plan's split so git-push can push
#                                       again (split-pr's heal; closes an open original PR first; exit 20 = refused, nothing
#                                       changed; exit 25 = held: a part's PR is open or GitHub could not be asked, nothing changed)
#   stage-chain.sh off [--stop] | on | mode | live [--confirm] | observe
#   stage-chain.sh queue list [--json]   the start queue, in order: id, what each waits for and why it has not started
#   stage-chain.sh queue add <repo>/<plan> [--from STAGE] [--request FILE] [--after PLAN,...] [--hold REASON] [--at N]
#   stage-chain.sh queue remove ID | move ID N | hold ID REASON | release ID | repair
#                                       (user only: 15 = a chained session; 18 = queue.json damaged, repair starts an empty
#                                       queue and keeps the old file; 2 = refused, nothing changed; 3 = plan not found;
#                                       10 = the plan already has an active chain or unfinished master run)
#   stage-chain.sh policy <repo>/<plan> [--session ID]
#   stage-chain.sh tick                 the watcher; cron runs it every minute (see below)
#   stage-chain.sh masters              the masters pass; its own cron line runs it every minute (see Masters below)
#   stage-chain.sh window <owner key>   the program inside a plan's tmux window (chat or status screen; exits 0 only on q then y)
#   stage-chain.sh overview [--json] [--watch]   every plan in progress on one screen (--watch is the `plans` window's program)
#   stage-chain.sh window-open <ref|plans>   open a plan's tmux window now (user only; needs "windows": 1 in config.json; exit 21 = nothing opened)
#   stage-chain.sh deadman              the watcher's watchdog; a systemd user timer runs it every 5 minutes
#   stage-chain.sh status [--json]      watcher age, mode, OFF, parked/shadow chains, undelivered alerts (exit 1 = warning)
#   stage-chain.sh env-names            NAMES (never values) of the environment a launch would give `claude`
#   stage-chain.sh test-alert
#
# `tick` and `resume` start or resume sessions, only through the session adapter (the only code that runs `claude`);
# `off --stop` stops them. `resume --confirm` confirms a parked or needs-user chain after the user answered.
# Tick: exits 17 at once when the state lock is held; ends itself after 90 s of work (exit 24, lock released) and each
#   adapter call is capped (60 s launch, 20 s others); chains are visited round-robin; with no non-final chain it skips
#   `claude` and `gh` but still flushes the outbox, retries alerts, prunes and updates the heartbeat (written last, only
#   after a finished tick). A heartbeat older than 10 min at the next tick is logged as `watcher-gap`.
#   With mode missing, corrupt or `observe` nothing is launched, resumed or stopped (alerts and "would launch" log lines
#   still appear); `live --confirm` is the only switch, and the cron line never changes. A launch builds a login-shell
#   environment first (20 s limit, values never written or logged) and refuses when it lacks HOME, PATH or `claude`.
#   A launch saves its intent before the call and re-reads OFF and the mode right before it.
# Windows: with "windows": 1 in config.json (anything else = off) the last step of every tick opens, renames and closes one
#   tmux window per plan (own lock windows-lock, at most 10 s, only with 15 s of the tick left, skipped under OFF and observe
#   mode); a tmux error is logged as window-error and changes no chain, alert, heartbeat or exit code.
# Masters: walks every unfinished master run (state dir masters/): creates a step's chain, records a merge with
#   plan-lifecycle.sh reconcile and syncs the plans store; never merges, approves or answers. Its own lock (a second pass
#   exits 0 at once), 240 s of work inside the 300 s outer timeout, `masters-heartbeat` written last; the tick raises one
#   notice when a run waits and that heartbeat is over 15 min old.
# Master plans: `start <repo>/<master>` (no --from; exit 2 for a legacy or orchestrator master) writes a master run and
#   nothing else; `--practice` is allowed in live mode (a practice run creates no chain). `ls` shows a run as one row (its
#   step chain is its own row), `ls --masters --json` prints the array of runs (`ls --json` stays the array of chains),
#   `show` lists every step with its chain, `resume` clears a run in needs-user, `cancel` writes the run first and then its
#   current chain (unless that chain waits for your merge). A chain session cannot start, resume or cancel a run (exit 15).
#   `status` warns of a stale masters heartbeat only while an unfinished run exists.
# Deadman: does nothing until the host has been up 10 min; when a chain is non-final and the heartbeat is over 10 min
#   old it looks again after 75 s, then alerts once per episode (repeat after 6 h); takes no lock; exit 23 when the
#   alert was not delivered. `status` exits 1 on any warn line.
# State lives in ~/.local/state/stage-chain/ (chains/, events.jsonl, heartbeat, lock,
# OFF, alert-proof) and ~/.config/stage-chain/ (config.json, mode). Contract:
# plans/stronghold/open/skill-stage-chaining/skill-stage-chaining.md.
#
# Env: STAGE_CHAIN_TEST=1 AND STAGE_CHAIN_STATE_DIR (absolute, not the real state dir) together enable the test
#      seams; the flag alone does nothing. The seams are STAGE_CHAIN_STATE_DIR, STAGE_CHAIN_CONFIG_DIR, STAGE_CHAIN_NOW,
#      STAGE_CHAIN_TIMEOUT_TENTHS (per adapter call), STAGE_CHAIN_TICK_TENTHS (the whole tick's budget),
#      STAGE_CHAIN_HANG_AT=tick (sleep after taking the lock), STAGE_CHAIN_LOGIN_SHELL (a fake login shell),
#      STAGE_CHAIN_HOSTQ_DIR, STAGE_CHAIN_CLAUDE (the only binary the adapter may run), STAGE_CHAIN_PROC_DIR
#      (replaces /proc, also its uptime), STAGE_CHAIN_CAPACITY (ok|full), STAGE_CHAIN_CRASH_AFTER (exit 99 after a launch step);
#      STRONGHOLD_DIR / PLANS_DIR override the stronghold root / plans dir.
# Exit (all): 0 ok | 2 usage | 17 state lock busy (a tick that finds it held exits 17) | 18 state unreadable or internal
#   error (a tick with an unreadable chain file launches nothing and exits 18)
# Exit start (and --check): 3 plan not found or does not parse | 10 chain active for the plan | 11 OFF exists |
#   12 alerts unproven | 13 mode is observe (--check only) | 14 plan already started | 15 caller is a chain session |
#   16 the record the --from stage needs is missing or not current
# Exit ls/show/cancel/resume: 19 no such chain | 20 launch or stop refused by the adapter | 21 nothing to do
#   (chain over, wrong state, record no longer current, held by OFF/mode/config; after-merge: no unticked items)
# Exit leave/after-merge: 1 plan-mark failed (leave; nothing changed) | 2 refused (nothing changed or created) | 15 caller is
#   a chain session | 17 state lock busy | 19 no such chain (leave)
# Exit tick: 24 ended by its own 90 s watchdog | env-names: 20 environment cannot be built
# Exit live: 22 needs --confirm (nothing changed) | on/observe/live/resume: 15 when the caller is a chain session
# Alerts: every notice goes to an outbox (state dir, outbox/) and the tick sends ONE batched Discord message per round
#   through stage-chain-alert.sh (webhook file ~/.config/stage-chain/webhook, 0600). `test-alert` sends one test message
#   and writes alert-proof only after Discord accepted it. Exit test-alert: 23 not delivered (alert-proof untouched) |
#   15 caller is a chain session. Seam STAGE_CHAIN_ALERT (test mode only) replaces the alert script with a stub.
# Exit policy: 0 and JSON only for a session the plan's active chain launched or resumed; 1 for anything else.
#   A denial for a session that belongs to a chain (any state), or whose chain state cannot be read, also prints
#   "stage-chain: policy denied for a chain session ..." on stderr; a denial with no stderr is the user's own session.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

case "${1:-}" in
  -h|--help)
    sed -n '2,/^set /{/^set /!p}' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 0 ;;
  masters)
    shift
    exec python3 "$SCRIPT_DIR/lib/stage_chain_masters.py" "$@" ;;
  window)
    if [ "${2:-}" = "plans" ] && [ "$#" -eq 2 ]; then
      exec python3 "$SCRIPT_DIR/lib/stage_chain_overview.py" overview --watch
    fi
    exec python3 "$SCRIPT_DIR/lib/stage_chain_window.py" "$@" ;;
  overview)
    exec python3 "$SCRIPT_DIR/lib/stage_chain_overview.py" "$@" ;;
esac

exec python3 "$SCRIPT_DIR/lib/stage_chain_cli.py" "$@"
