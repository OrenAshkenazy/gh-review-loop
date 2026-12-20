#!/usr/bin/env python3
"""Stand-down marker: a flow that owns the PR turns the loop's auto-start off.

A flow that runs its own review step (a ``/goal`` run, a team's dev flow) writes a
marker when its run starts and removes it at the end. While the marker is
there, the loop's scripts refuse to start unless the run was asked for by
name (``--requested``): by the user, or by the flow as its review step.

Two signals, either is enough:

- the file ``gh-review-loop-stand-down`` in the worktree's git directory
  (``git rev-parse --absolute-git-dir``), so it is scoped to one worktree,
  is never committed, and is read by any process working in that worktree;
- the environment variable ``GGRL_STAND_DOWN`` set to 1/true/yes/on.

Fails open: outside a git repo, or on any error, nothing stands down.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

MARKER_NAME = "gh-review-loop-stand-down"
ENV_NAME = "GGRL_STAND_DOWN"
_TRUTHY = {"1", "true", "yes", "on"}


def marker_path(cwd: str | os.PathLike[str] | None = None) -> Path | None:
    """Where the marker lives for the worktree at ``cwd``; None outside a repo."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--absolute-git-dir"],
            cwd=cwd, capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    git_dir = result.stdout.strip()
    if result.returncode != 0 or not git_dir:
        return None
    return Path(git_dir) / MARKER_NAME


def active_source(cwd: str | os.PathLike[str] | None = None) -> str | None:
    """What asks the loop to stand down (the variable or the file), or None."""
    if os.environ.get(ENV_NAME, "").strip().lower() in _TRUTHY:
        return f"{ENV_NAME} is set"
    path = marker_path(cwd)
    try:
        if path is not None and path.exists():
            return f"marker file {path}"
    except OSError:
        return None
    return None


def refusal(source: str) -> str:
    """The line a script prints instead of starting."""
    return (
        f"[loop] stand_down: {source}. A flow run owns this PR's review, so the "
        "loop does not start by itself. Stop here and report nothing else. "
        "Re-run with --requested only when the user, or the flow as its review "
        "step, asked for this loop by name."
    )


def main(argv: list[str]) -> int:
    """Print the stand-down state and the marker path. Always exits 0."""
    source = active_source()
    path = marker_path()
    where = str(path) if path is not None else "not in a git repository"
    if source:
        print(f"[loop] stand_down: active ({source}).")
    else:
        print(f"[loop] stand_down: off. Marker path: {where}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
