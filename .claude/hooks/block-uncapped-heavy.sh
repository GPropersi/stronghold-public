#!/usr/bin/env bash
# PreToolUse hook: BLOCK heavy commands (builds, test runners, make targets, containers, VMs) run bare, so every one
# goes through the host-wide hostq queue (run-suite.sh, capped.sh or hostq.sh run) and a memory cap.
#
# The classifier is .claude/scripts/lib/heavy_command.py (its docstring lists the rules). It fails closed: a make
# target, docker/npm/go/cargo subcommand is heavy unless known light; a light make target is a built-in, the
# stronghold's own list, or listed in the `Light targets` key of the repo's `## Claude Config` (primary clone wins).
# Commands that start with run-suite.sh, capped.sh, hostq.sh, push-gate.sh or systemd-run queue or cap themselves
# and pass.
#
# Why: on 2026-11-29 a failing assert on fake-DOM nodes made `node --test` print a ~10 GB diff; the kernel OOM
# killer took the Claude sessions down (three times). On 2026-12-13 a bare `make` test run sat outside hostq beside
# a queued gate and froze the host ~20 s (app-main #1087). On 2026-12-24 bare `delivery-integration-test-db`,
# `web-test`, `web-build` and `docker run postgres` (names the old blocklist missed) ran beside queued suites and the
# host livelocked for hours (plans/stronghold/open/example-host-memory-livelock).

exec python3 "$(dirname "${BASH_SOURCE[0]}")/../scripts/lib/heavy_command.py"
