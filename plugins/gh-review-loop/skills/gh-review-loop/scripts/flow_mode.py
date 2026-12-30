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

from loop_state import active_runs, load_sticky_state, mutate_sticky_state  # noqa: E402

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


def _pr_keys(state: dict[str, Any], repo: str, pr: int) -> list[str]:
    """Every key holding this PR. GitHub names ignore letter case but entries
    are saved as the PR link was typed, so one PR can have several."""
    wanted = _key(repo, pr).casefold()
    return [key for key in state if isinstance(key, str) and key.casefold() == wanted]


def _find_key(state: dict[str, Any], repo: str, pr: int) -> str | None:
    """The PR's key; of several, the one with the newest flow block. Taking an
    entry without one would verify with the saved profile, not the flow's command."""

    def newest_flow(key: str) -> tuple[bool, str]:
        entry = state[key]
        flow = entry.get(FLOW_KEY) if isinstance(entry, dict) else None
        return (True, str(flow.get("set_at") or "")) if isinstance(flow, dict) else (False, "")

    return max(_pr_keys(state, repo, pr), key=newest_flow, default=None)


def drop_flow(state: dict[str, Any], repo: str, pr: int) -> None:
    """Remove the PR's flow block from ``state`` in place, from every key it has."""
    for key in _pr_keys(state, repo, pr):
        if isinstance(state[key], dict):
            state[key].pop(FLOW_KEY, None)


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
    """Persist the flow block for one PR, replacing any earlier one.

    ``max_rereview_requests`` is the rounds the flow has left. The loop's cap
    is a total for the PR, so the first fetch adds the requests already posted
    (``anchor_flow_cap``). Saving the same rounds again keeps that anchor: an
    agent that repeats ``--flow`` on every fetch must not slide the cap up. A
    different number is a new hand-over and is anchored afresh.
    """
    flow: dict[str, Any] = {"name": name.strip() or "flow", "set_at": _now()}
    if max_rereview_requests is not None:
        flow["rounds_left"] = int(max_rereview_requests)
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
        earlier = entry.get(FLOW_KEY)
        if (
            isinstance(earlier, dict)
            and "rounds_left" in flow
            and earlier.get("rounds_left") == flow["rounds_left"]
            and _is_count(earlier.get("posted_before"))
        ):
            flow["posted_before"] = earlier["posted_before"]
            flow["max_rereview_requests"] = earlier["posted_before"] + flow["rounds_left"]
        drop_flow(state, repo, pr)
        entry[FLOW_KEY] = flow
        state[key] = entry
        return flow

    return mutate_sticky_state(mutate)


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def anchor_flow_cap(repo: str, pr: int, posted: int) -> dict[str, Any] | None:
    """Turn the flow's rounds left into a total, once per hand-over.

    ``posted`` is how many re-review requests the loop already counts on the
    PR. Both scripts refuse a request when the count has reached the cap, so
    passing the rounds left as the cap would stop a second call on the same PR
    before it used any of them. Returns the flow block, anchored or not.
    """

    def mutate(state: dict[str, Any]) -> dict[str, Any] | None:
        key = _find_key(state, repo, pr)
        entry = state.get(key) if key else None
        flow = entry.get(FLOW_KEY) if isinstance(entry, dict) else None
        if not isinstance(flow, dict):
            return None
        if _is_count(flow.get("rounds_left")) and not _is_count(flow.get("posted_before")):
            flow["posted_before"] = max(0, int(posted))
            flow["max_rereview_requests"] = flow["posted_before"] + flow["rounds_left"]
        return flow

    return mutate_sticky_state(mutate)


def load_flow(repo: str, pr: int) -> dict[str, Any] | None:
    state = load_sticky_state()
    key = _find_key(state, repo, pr)
    entry = state.get(key) if key else None
    flow = entry.get(FLOW_KEY) if isinstance(entry, dict) else None
    return flow if isinstance(flow, dict) else None


def clear_flow(repo: str, pr: int) -> None:
    mutate_sticky_state(lambda state: drop_flow(state, repo, pr))


def active_flow_profiles(repo: str) -> dict[int, dict[str, Any] | None]:
    """Each active loop's PR and the profile its flow handed over, or None.

    For callers that know the repo but not the PR. More than one entry means
    the caller cannot tell which loop it serves.
    """
    return {number: flow_profile(load_flow(repo, number)) for number, _ in active_runs(repo)}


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
    rounds = flow.get("rounds_left")
    if cap is None:
        parts.append("re-review cap from preferences")
    elif _is_count(rounds) and _is_count(flow.get("posted_before")):
        parts.append(
            f"{rounds} round(s) left: re-review cap {cap} "
            f"({flow['posted_before']} already posted on this PR)"
        )
    else:
        parts.append(f"re-review cap {cap}")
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
