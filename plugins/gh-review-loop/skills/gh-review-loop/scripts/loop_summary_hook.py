#!/usr/bin/env python3
"""Stop-hook backstop for Gemini review-loop visibility.

The skill instructs the agent to emit a ``[loop] Summary`` after every cycle and
at loop end. That instruction is not always honoured under context pressure, so
this hook guarantees visibility mechanically: when a turn ends, if a Gemini loop
advanced (a new fetch bumped ``update_seq``) without the agent emitting a
summary (``last_summary_seq`` lags), it emits the authoritative summary now by
shelling out to ``fetch_gemini_threads.py --cycle-summary``.

It is network-gated by local state: outside an active loop it is a fast no-op
that never touches git or GitHub. Inside one it only reads the PR: a Stop hook
runs without the agent, so it must not act where the agent might have been told
not to. The fetch resolves outdated and addressed-by-reply threads by default,
and runs the opt-in judge on every cycle, so the hook turns all three off
(``BACKSTOP_FLAGS``). Locally it stamps ``last_summary_seq`` so the hook never
repeats a summary the agent already showed; it never appends a metrics record
or clears the accumulator (the agent still owns the single terminal
``--record-run``).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from loop_state import (  # noqa: E402 — slim, stdlib-only (see #83)
    any_active_run,
    find_active_run,
    reap_stale_sentinel,
    resolve_current_repo,
    summary_is_stale,
)


# Everything the backstop passes to the fetch after ``--pr``. The two
# ``--no-resolve-*`` flags keep it from resolving review threads on GitHub (a
# user may have told the agent not to; the hook cannot know), ``--auto-snapshot``
# returns before the receipt comment is posted, and ``--judge-mode off`` keeps a
# saved ``on_cycle`` judge from sending findings out a second time.
BACKSTOP_FLAGS = (
    "--cycle-summary",
    "--auto-snapshot",
    "--no-resolve-outdated",
    "--no-resolve-addressed-by-reply",
    "--judge-mode", "off",
    # The hook only ever summarizes a run that is already active, so the
    # question a stand-down marker asks (may the loop start?) was answered
    # when that run started. Without this the read-only summary of a run a
    # flow asked for is refused and the hook repeats on every Stop.
    "--requested",
)


def backstop_args(pr_url: str) -> list[str]:
    """The fetch arguments for a read-only backstop summary of ``pr_url``."""
    return ["--pr", pr_url, *BACKSTOP_FLAGS]


def select_backstop_pr(repo_full: str) -> int | None:
    """Return the PR number that needs a backstop summary, or None.

    A PR qualifies when it has an active run for ``repo_full`` that advanced
    since the last emitted summary. Pure decision: reads local state only.
    """
    active = find_active_run(repo_full)
    if active is None:
        return None
    number, run = active
    return number if summary_is_stale(run) else None


def build_hook_output(summary: str) -> str | None:
    """Wrap the summary as a Stop-hook JSON payload, or None if there's nothing.

    A Stop hook's bare stdout is written to the debug log only — Claude Code
    does not show it in the chat. The `systemMessage` JSON field is the
    documented way to surface a message to the user, so the summary rides there.
    """
    text = summary.strip()
    if not text:
        return None
    return json.dumps({"systemMessage": text})


def main() -> int:
    # Drain the hook payload on stdin; a Stop event carries nothing we need.
    try:
        sys.stdin.read()
    except (OSError, ValueError):  # never let hook I/O break the turn
        pass

    # Fast path: if no loop is active anywhere, skip the git/repo resolution
    # entirely so the hook is free on every unrelated Stop.
    try:
        # The shell guard only checks the sentinel exists (#103); a stale one
        # means a crashed/abandoned loop — reap it and stand down.
        if reap_stale_sentinel():
            return 0
        if not any_active_run():
            return 0
        repo = resolve_current_repo()
        number = select_backstop_pr(repo)
    except (RuntimeError, OSError, ValueError, TypeError, AttributeError):
        # not a gh repo, no remote, or corrupt/hand-edited state.json
        return 0

    if number is None:
        return 0

    pr_url = f"https://github.com/{repo}/pull/{number}"
    cmd = [
        sys.executable,
        os.path.join(HERE, "fetch_gemini_threads.py"),
        *backstop_args(pr_url),
    ]
    try:
        proc = subprocess.run(
            cmd,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            # Must stay under the hooks.json Stop timeout (70s) so a stuck
            # summary degrades to a skipped backstop, not a stalled session
            # end (#103).
            timeout=60,
        )
    except (OSError, ValueError, subprocess.SubprocessError):  # backstop must never block Stop
        return 0
    payload = build_hook_output(proc.stdout or "")
    if payload:
        # Emitted as JSON so Claude Code surfaces the summary to the user via
        # systemMessage; bare stdout from a Stop hook is debug-log-only.
        print(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
