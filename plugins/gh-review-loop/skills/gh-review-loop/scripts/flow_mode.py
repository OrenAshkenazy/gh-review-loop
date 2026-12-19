#!/usr/bin/env python3
"""Flow mode and stand-down: how a calling workflow drives the loop.

A workflow that owns the whole PR lifecycle (a ``/goal`` run, an interactive
dev flow) needs two things from the loop:

- **Stand-down.** The loop must not start by itself inside the workflow's
  worktree. A stand-down is either the ``GH_REVIEW_LOOP_STAND_DOWN``
  environment variable or a marker file in the worktree's own git dir
  (``$(git rev-parse --absolute-git-dir)/gh-review-loop-stand-down``), so it
  covers one worktree and never the person's other checkouts. While one is
  set, the scripts that start or advance a loop refuse to run unless the PR
  already has a flow block (below) or the caller passes
  ``--ignore-stand-down`` because the person explicitly asked.
- **Flow settings.** ``fetch_gemini_threads.py --flow NAME`` saves a per-PR
  ``flow`` block in state.json. Every later call for that PR reads it: the
  re-review cap the flow handed over, the flow's own verification command
  (which replaces the saved profile, so no first-run question), outdated and
  addressed-by-reply threads left open for the flow to answer, and the
  receipt printed instead of posted as a PR comment. ``--record-run`` clears
  the block with the rest of the run.

Stdlib-only, like ``loop_state``: the PreToolUse gate imports it.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from loop_state import find_active_run, load_sticky_state, mutate_sticky_state  # noqa: E402

STAND_DOWN_ENV = "GH_REVIEW_LOOP_STAND_DOWN"
STAND_DOWN_FILE = "gh-review-loop-stand-down"
FLOW_KEY = "flow"
FLOW_PROFILE_SOURCE = "flow"
DEFAULT_VERIFY_TIMEOUT_SECONDS = 3600
_FALSE_WORDS = frozenset({"", "0", "false", "no", "off"})
# Exit code fetch_gemini_threads.py returns when it stands down.
STAND_DOWN_EXIT = 3


# ---------------------------------------------------------------------------
# Stand-down
# ---------------------------------------------------------------------------


def _git_dir(cwd: str | None = None) -> Path | None:
    """This worktree's own git dir (``.git/worktrees/<name>`` in a linked one)."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--absolute-git-dir"],
            cwd=cwd, capture_output=True, text=True, check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    out = result.stdout.strip() if result.returncode == 0 else ""
    return Path(out) if out else None


def stand_down_marker_path(cwd: str | None = None) -> Path | None:
    git_dir = _git_dir(cwd)
    return git_dir / STAND_DOWN_FILE if git_dir is not None else None


def stand_down_reason(cwd: str | None = None) -> str | None:
    """Why the loop must not start here, or None when it may."""
    value = os.environ.get(STAND_DOWN_ENV, "").strip()
    if value.lower() not in _FALSE_WORDS:
        return f"{STAND_DOWN_ENV}={value}"
    marker = stand_down_marker_path(cwd)
    if marker is None or not marker.is_file():
        return None
    try:
        lines = marker.read_text(encoding="utf-8").strip().splitlines()
    except (OSError, UnicodeDecodeError):
        lines = []
    owner = lines[0].strip()[:200] if lines else ""
    return f"stand-down marker {marker}" + (f" (set by {owner})" if owner else "")


def set_stand_down(on: bool, *, by: str = "", cwd: str | None = None) -> Path:
    """Write or remove this worktree's marker. Idempotent."""
    marker = stand_down_marker_path(cwd)
    if marker is None:
        raise RuntimeError("not inside a git worktree")
    if on:
        marker.write_text((by.strip() or "a calling flow") + "\n", encoding="utf-8")
    else:
        try:
            marker.unlink()
        except FileNotFoundError:
            pass
    return marker


def stand_down_payload(reason: str, *, repo: str | None = None, pr: int | None = None) -> dict[str, Any]:
    return {
        "status": "stand_down",
        "repo": repo,
        "pr": pr,
        "reason": reason,
        "message": (
            f"gh-review-loop stands down: {reason}. A calling flow runs the loop "
            "itself with --flow; start it here only when the person explicitly "
            "asks, with --ignore-stand-down."
        ),
    }


# ---------------------------------------------------------------------------
# Per-PR flow block
# ---------------------------------------------------------------------------


def _key(repo: str, pr: int) -> str:
    return f"{repo}#{int(pr)}"


def _find_key(state: dict[str, Any], repo: str, pr: int) -> str | None:
    wanted = _key(repo, pr).casefold()
    for key in state:
        if isinstance(key, str) and key.casefold() == wanted:
            return key
    return None


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def save_flow(
    repo: str,
    pr: int,
    *,
    name: str,
    max_rereview_requests: int | None = None,
    verify_command: str | None = None,
    verify_timeout_seconds: int | None = None,
    reviewer_reviews_on_push: bool = False,
) -> dict[str, Any]:
    """Persist the flow block for one PR, replacing any earlier one."""
    flow: dict[str, Any] = {"name": name.strip() or "flow", "set_at": _now()}
    if max_rereview_requests is not None:
        flow["max_rereview_requests"] = int(max_rereview_requests)
    if verify_command and verify_command.strip():
        flow["verify_command"] = verify_command.strip()
        flow["verify_timeout_seconds"] = int(
            verify_timeout_seconds or DEFAULT_VERIFY_TIMEOUT_SECONDS
        )
    if reviewer_reviews_on_push:
        flow["reviewer_reviews_on_push"] = True

    def mutate(state: dict[str, Any]) -> dict[str, Any]:
        key = _find_key(state, repo, pr) or _key(repo, pr)
        entry = state.get(key)
        if not isinstance(entry, dict):
            entry = {}
        entry[FLOW_KEY] = flow
        state[key] = entry
        return flow

    return mutate_sticky_state(mutate)


def load_flow(repo: str, pr: int) -> dict[str, Any] | None:
    state = load_sticky_state()
    key = _find_key(state, repo, pr)
    entry = state.get(key) if key else None
    flow = entry.get(FLOW_KEY) if isinstance(entry, dict) else None
    return flow if isinstance(flow, dict) else None


def clear_flow(repo: str, pr: int) -> None:
    def mutate(state: dict[str, Any]) -> None:
        key = _find_key(state, repo, pr)
        entry = state.get(key) if key else None
        if isinstance(entry, dict):
            entry.pop(FLOW_KEY, None)

    mutate_sticky_state(mutate)


def flow_for_active_run(repo: str) -> dict[str, Any] | None:
    """The flow block of the repo's active loop (what the hooks and runner see)."""
    active = find_active_run(repo)
    return load_flow(repo, active[0]) if active is not None else None


def flow_cap(flow: dict[str, Any] | None) -> int | None:
    value = flow.get("max_rereview_requests") if isinstance(flow, dict) else None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def never_ping(flow: dict[str, Any] | None) -> bool:
    """True when the flow said its reviewer reviews every push by itself.

    Then a trigger comment is never posted: the loop waits for the push
    review. Some repositories bind a reviewer mention to a different job
    (one that edits the branch), so a ping there does harm, not a review.
    """
    return isinstance(flow, dict) and flow.get("reviewer_reviews_on_push") is True


def ping_disabled_payload(repo: str, pr: int, reviewer: str, head: str | None) -> dict[str, Any]:
    return {
        "status": "ping_disabled",
        "posted": False,
        "repo": repo,
        "pr": pr,
        "reviewer": reviewer,
        "head": head,
        "message": (
            f"No re-review posted on {repo}#{pr}: the calling flow said {reviewer} reviews "
            "every push by itself, and no push review for this head is pending (none "
            "came after its checks finished, or the head's arrival is unknown). Stop and "
            "hand back to the flow."
        ),
    }


def flow_profile(flow: dict[str, Any] | None) -> dict[str, Any] | None:
    """A one-check verification profile built from the flow's command, or None."""
    if not isinstance(flow, dict):
        return None
    command = flow.get("verify_command")
    if not isinstance(command, str) or not command.strip():
        return None
    timeout = flow.get("verify_timeout_seconds")
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        timeout = DEFAULT_VERIFY_TIMEOUT_SECONDS
    name = str(flow.get("name") or "flow")
    return {
        "source": FLOW_PROFILE_SOURCE,
        "flow": name,
        "checks": [{"name": f"{name} verify", "command": command.strip(), "required": True}],
        "working_directory": ".",
        "timeout_seconds": timeout,
    }


def describe_flow(flow: dict[str, Any]) -> str:
    """One line naming what the flow changed, for the agent to relay."""
    parts = [f"[loop] flow mode ({flow.get('name') or 'flow'})"]
    cap = flow_cap(flow)
    parts.append(f"re-review cap {cap}" if cap is not None else "re-review cap from preferences")
    parts.append("outdated and addressed threads left open for the flow")
    parts.append("receipt printed here, not posted on the PR")
    if never_ping(flow):
        parts.append("the reviewer reviews every push: never ping it")
    command = flow.get("verify_command")
    parts.append(f"verify: {command}" if command else "verify: saved profile")
    parts.append("at the cap or a human call: stop and hand back, never ask")
    return parts[0] + ": " + "; ".join(parts[1:]) + "."


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Stand-down marker and flow block helpers for calling workflows.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    stand = sub.add_parser("stand-down", help="Set, clear or show this worktree's stand-down.")
    stand.add_argument("action", choices=["on", "off", "status"])
    stand.add_argument("--by", default="", help="Name of the flow that set it (stored in the marker).")
    show = sub.add_parser("show", help="Print a PR's flow block as JSON.")
    show.add_argument("--repo", required=True, help="OWNER/REPO")
    show.add_argument("--pr", required=True, type=int)
    args = parser.parse_args(argv)

    if args.command == "stand-down":
        if args.action != "status":
            try:
                set_stand_down(args.action == "on", by=args.by)
            except (RuntimeError, OSError) as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1
        reason = stand_down_reason()
        marker = stand_down_marker_path()
        print(json.dumps({
            "stand_down": reason is not None,
            "reason": reason,
            "marker": str(marker) if marker else None,
        }, indent=2, sort_keys=True))
        return 0

    print(json.dumps({"flow": load_flow(args.repo, args.pr)}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
