#!/usr/bin/env python3
"""Execute a verification profile's checks and compute the required-gate.

Each check ``command`` is split with ``shlex`` and run WITHOUT a shell, with
``cwd`` set to the profile's ``working_directory`` and a wall-clock timeout
(the check's own ``timeout_seconds``, else the profile's). The gate fails iff
any ``required`` check fails or times out; non-required failures are recorded
but non-gating.

A check with ``scope: "changed"`` runs on the pull request's changed code
only: ``{packages}`` in its command becomes the Go package directories that
hold a changed file, ``{files}`` the changed files (narrowed by the check's
``extensions``), and a check with neither runs whole when a changed file
belongs to its directory. A file belongs to the deepest check directory above
it, so a nested module's files never start the root project's check. A check
no changed file reaches is ``skipped``; when every check is, so is the run.
"""
from __future__ import annotations

import dataclasses
import json
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


_TAIL_LINES = 20

PACKAGES_PLACEHOLDER = "{packages}"
FILES_PLACEHOLDER = "{files}"
# One command line per this many changed files, so a large PR cannot exceed
# the OS argument limit.
_FILES_PER_RUN = 200
# Directories the go tool itself ignores inside a module.
_GO_IGNORED_DIR_PREFIXES = (".", "_")


def _output_tail(text: str) -> str:
    """Last _TAIL_LINES lines of *text*, stripped of trailing whitespace."""
    lines = text.rstrip().splitlines()
    return "\n".join(lines[-_TAIL_LINES:])


def _reason_code(status: str, returncode: int | None, stdout: str, stderr: str) -> str:
    """Classify a check outcome into a short machine-readable reason code."""
    if status == "timeout":
        return "timeout"
    if returncode is None:
        return "command_not_found"
    if returncode == 0:
        return "ok"
    # pytest exit codes (https://docs.pytest.org/en/stable/reference/exit-codes.html)
    if returncode == 5:
        return "no_tests_collected"
    if returncode == 4:
        return "usage_error"
    if returncode == 2:
        return "interrupted"
    combined = stdout + stderr
    if "ImportError" in combined or "ModuleNotFoundError" in combined:
        return "import_error"
    return f"exit_{returncode}"


@dataclasses.dataclass
class CheckResult:
    name: str
    command: str
    required: bool
    status: str  # "passed" | "failed" | "timeout" | "skipped"
    returncode: int | None
    duration_s: float
    # Populated only for non-passing checks to keep serialised output compact.
    stdout_tail: str = ""
    stderr_tail: str = ""
    reason_code: str = ""


@dataclasses.dataclass
class ProfileRunResult:
    verification: str  # "passed" | "failed" | "skipped"
    checks: list[CheckResult]
    failed_required: list[str]
    # Set when the result needs a word of explanation: nothing ran, or a
    # changed-code check ran on everything because the changes were unknown.
    reason: str = ""

    def to_details(self) -> dict[str, Any]:
        """JSON-serializable shape for --verification-details."""
        details: dict[str, Any] = {
            "verification": self.verification,
            # failed_check: first failed check name — consumed by format_run_summary.
            "failed_check": self.failed_required[0] if self.failed_required else None,
            "failed_required": self.failed_required,
            "checks": [dataclasses.asdict(c) for c in self.checks],
        }
        if self.reason:
            details["reason"] = self.reason
        return details


def _run_argv(
    name: str, command: str, required: bool, argv: list[str], cwd: Path, timeout: float
) -> CheckResult:
    start = time.monotonic()
    try:
        proc = subprocess.run(  # noqa: S603 - command is user-confirmed, no shell
            argv,
            cwd=str(cwd),
            timeout=timeout,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.TimeoutExpired:
        return CheckResult(name, command, required, "timeout", None,
                           time.monotonic() - start, reason_code="timeout")
    except (FileNotFoundError, OSError, ValueError):
        # ValueError covers bad subprocess args and UnicodeDecodeError
        # (a ValueError subclass), which the OSError clause would miss.
        return CheckResult(name, command, required, "failed", None,
                           time.monotonic() - start, reason_code="command_not_found")
    status = "passed" if proc.returncode == 0 else "failed"
    if status == "passed":
        return CheckResult(name, command, required, status, proc.returncode,
                           time.monotonic() - start, reason_code="ok")
    return CheckResult(
        name, command, required, status, proc.returncode,
        time.monotonic() - start,
        stdout_tail=_output_tail(proc.stdout),
        stderr_tail=_output_tail(proc.stderr),
        reason_code=_reason_code(status, proc.returncode, proc.stdout, proc.stderr),
    )


def _check_timeout(check: dict[str, Any], default: int) -> int:
    """The check's own ``timeout_seconds`` when it is a positive number, else ``default``."""
    value = check.get("timeout_seconds")
    if isinstance(value, bool):
        return default
    try:
        timeout = int(value)
    except (TypeError, ValueError, OverflowError):
        # OverflowError: a hand-edited 1e999 parses as infinity.
        return default
    return timeout if timeout > 0 else default


def _is_changed_scope(check: Any, profile_scope: Any) -> bool:
    if not isinstance(check, dict):
        return False
    scope = check.get("scope", profile_scope)
    return scope == "changed"


def _normalize_directory(directory: str) -> str:
    """A check directory in the posix form changed paths use (``.`` for the root)."""
    parts = [part for part in directory.replace("\\", "/").split("/") if part not in ("", ".")]
    return "/".join(parts) or "."


def _owned_files(
    directory: str, directories: set[str], changed_files: list[str]
) -> list[str]:
    """The changed files that belong to ``directory``, relative to it.

    A file belongs to the deepest check directory above it: a nested module's
    file is that module's, not the root project's.
    """
    owned = []
    for path in changed_files:
        folder = path.rpartition("/")[0] or "."
        current = folder
        while current not in directories and current != ".":
            current = current.rpartition("/")[0] or "."
        if current != directory:
            continue
        owned.append(path if directory == "." else path[len(directory) + 1:])
    return owned


def _go_package_dirs(cwd: Path, files: list[str], timeout: float) -> list[str]:
    """``./dir`` arguments for the Go packages the changed ``files`` belong to.

    Any changed file counts, not only ``.go`` ones: a package embeds assets
    (``//go:embed``) and reads ``testdata``, so each file is given to the
    nearest folder at or above it that holds Go files. A changed ``go.mod``
    or ``go.sum`` reaches every package (``./...``). A folder the go tool
    ignores (``vendor``, ``testdata``, a dot or underscore folder) is never a
    package, but a package above it can embed or read what it holds: a file
    under one belongs to the package that folder sits in.
    ``go list`` then drops the folders the default build sees no Go file in
    (built only under another tag or target), which ``go test`` would fail
    on; when it cannot run, the list is used as is.
    """
    if any(path in ("go.mod", "go.sum") for path in files):
        return ["./..."]
    has_go: dict[str, bool] = {}

    def holds_go(folder: str) -> bool:
        if folder not in has_go:
            try:
                # A dot or underscore file is not part of any build.
                has_go[folder] = any(
                    not found.name.startswith(_GO_IGNORED_DIR_PREFIXES)
                    for found in (cwd / folder).glob("*.go")
                )
            except OSError:
                has_go[folder] = False
        return has_go[folder]

    directories: list[str] = []
    for path in files:
        parts = path.split("/")[:-1]
        for depth, part in enumerate(parts):
            if part in ("vendor", "testdata") or part.startswith(_GO_IGNORED_DIR_PREFIXES):
                parts = parts[:depth]
                break
        while True:
            folder = "/".join(parts)
            if holds_go(folder):
                argument = f"./{folder}" if folder else "."
                if argument not in directories:
                    directories.append(argument)
                break
            if not parts:
                break
            parts = parts[:-1]
    if not directories:
        return []
    buildable = _go_buildable_dirs(cwd, directories, timeout)
    if buildable is None:
        return directories
    try:
        root = cwd.resolve()
        return [d for d in directories if (root / d).resolve() in buildable]
    except OSError:
        return directories


def _go_buildable_dirs(cwd: Path, directories: list[str], timeout: float) -> set[Path] | None:
    """The directories among ``directories`` the default build does not exclude.

    None when ``go list`` cannot say (no go toolchain, not a module, a
    timeout): the caller then keeps every directory.
    """
    # CgoFiles: a package whose files all import "C" has no GoFiles.
    # A folder is dropped only for the one reason `go test` would fail on it
    # unfairly: its files are all in IgnoredGoFiles (another tag or target).
    # A file the go tool cannot place (a malformed build constraint) is in
    # InvalidGoFiles, or in no list at all (go list fills that field only
    # sometimes); its package stays, so the check fails on it.
    template = (
        "{{if or .GoFiles .CgoFiles .TestGoFiles .XTestGoFiles .InvalidGoFiles"
        " (not .IgnoredGoFiles)}}{{.Dir}}{{end}}"
    )
    try:
        proc = subprocess.run(  # noqa: S603,S607 - fixed argv, no shell
            ["go", "list", "-e", "-f", template, *directories],
            cwd=str(cwd), timeout=max(1.0, min(timeout, 120)), capture_output=True,
            text=True, encoding="utf-8", errors="replace",
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        return {Path(line).resolve() for line in proc.stdout.splitlines() if line.strip()}
    except OSError:
        return None


def _expand_changed(
    argv: list[str], check: dict[str, Any], cwd: Path, owned: list[str] | None, timeout: float
) -> list[list[str]] | None:
    """The command lines a changed-code check runs, or None when it has nothing to run.

    ``owned`` is None when the changed files are unknown: the check then runs
    on everything (``./...`` for packages, ``.`` for files) rather than not at
    all.
    """
    has_packages = PACKAGES_PLACEHOLDER in argv
    has_files = FILES_PLACEHOLDER in argv

    def fill(values_for: dict[str, list[str]]) -> list[str]:
        out: list[str] = []
        for token in argv:
            out.extend(values_for.get(token, [token]))
        return out

    # ``paths``: the files or folders (relative to the check's directory) a
    # ``{files}`` check is limited to, as its original command was.
    paths = check.get("paths")
    targets = (
        [_normalize_directory(p) for p in paths if isinstance(p, str) and p]
        if isinstance(paths, list) else []
    )
    if "." in targets:
        targets = []
    if owned is None:
        return [fill({PACKAGES_PLACEHOLDER: ["./..."], FILES_PLACEHOLDER: targets or ["."]})]
    if targets:
        owned = [
            path for path in owned
            if any(path == target or path.startswith(target + "/") for target in targets)
        ]
    extensions = check.get("extensions")
    if isinstance(extensions, list) and extensions:
        suffixes = tuple(e for e in extensions if isinstance(e, str) and e)
        owned = [path for path in owned if path.endswith(suffixes)] if suffixes else owned
    if not owned:
        return None
    packages: list[str] = []
    if has_packages:
        packages = _go_package_dirs(cwd, owned, timeout)
        if not packages:
            return None
    if not has_files:
        return [fill({PACKAGES_PLACEHOLDER: packages})]
    # A deleted file is a change, but there is nothing left to hand a tool. A
    # name that starts with a dash would be read as an option, so it is given
    # as a path.
    files = [
        f"./{path}" if path.startswith("-") else path
        for path in owned if (cwd / path).is_file()
    ]
    if not files:
        return None
    return [
        fill({PACKAGES_PLACEHOLDER: packages, FILES_PLACEHOLDER: files[i:i + _FILES_PER_RUN]})
        for i in range(0, len(files), _FILES_PER_RUN)
    ]


def _run_one(
    check: Any,
    cwd: Path,
    timeout: int,
    *,
    changed_scope: bool = False,
    owned: list[str] | None = None,
) -> CheckResult:
    start = time.monotonic()
    # A profile can be hand-edited or corrupted; never trust the shape.
    if not isinstance(check, dict):
        return CheckResult("<invalid>", repr(check), True, "failed", None,
                           time.monotonic() - start, reason_code="invalid_check")
    name = str(check.get("name", "<unnamed>"))
    command = check.get("command")
    required = bool(check.get("required", True))
    if not isinstance(command, str):
        return CheckResult(name, str(command), required, "failed", None,
                           time.monotonic() - start, reason_code="invalid_command")
    try:
        argv = shlex.split(command)
    except ValueError:
        # Malformed/unclosed quotes in a hand-edited command.
        return CheckResult(name, command, required, "failed", None,
                           time.monotonic() - start, reason_code="invalid_command")
    if not argv:
        return CheckResult(name, command, required, "failed", None,
                           time.monotonic() - start, reason_code="invalid_command")
    timeout = _check_timeout(check, timeout)
    if not changed_scope:
        return _run_argv(name, command, required, argv, cwd, timeout)
    # One deadline for the whole check: the package lookup and every batch of
    # files share the check's timeout instead of each getting all of it.
    deadline = start + timeout
    runs = _expand_changed(argv, check, cwd, owned, timeout)
    if runs is None:
        return CheckResult(name, command, required, "skipped", None,
                           time.monotonic() - start, reason_code="no_changed_files")
    result = None
    for run_argv in runs:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            result = CheckResult(name, command, required, "timeout", None, 0.0,
                                 reason_code="timeout")
            break
        result = _run_argv(name, command, required, run_argv, cwd, remaining)
        if result.status != "passed":
            break
    result.duration_s = time.monotonic() - start
    return result


def has_changed_scope(profile: Any) -> bool:
    """Whether any check in ``profile`` runs on changed code only."""
    if not isinstance(profile, dict):
        return False
    checks = profile.get("checks")
    if not isinstance(checks, list):
        return False
    return any(_is_changed_scope(check, profile.get("scope")) for check in checks)


def run_profile(
    profile: Any,
    repo_root: Path | str,
    changed_files: list[str] | None = None,
) -> ProfileRunResult:
    """Run all checks in ``profile`` rooted at ``repo_root``; compute the gate.

    The profile may have been hand-edited in preferences.json, so every field
    is validated/coerced before use rather than trusted. ``changed_files``
    (posix paths relative to ``repo_root``) feeds the ``scope: "changed"``
    checks; None means the changes are unknown, and those checks then run on
    everything.
    """
    root = Path(repo_root)
    if not isinstance(profile, dict):
        profile = {}
    working_directory = profile.get("working_directory", ".")
    if not isinstance(working_directory, str):
        working_directory = "."
    try:
        timeout = int(profile.get("timeout_seconds", 300))
    except (TypeError, ValueError):
        timeout = 300
    if timeout <= 0:
        # subprocess.run treats 0/negative as an immediate/invalid timeout.
        timeout = 300
    checks = profile.get("checks", [])
    if not isinstance(checks, list):
        checks = []

    def directory_of(check: Any) -> str:
        if isinstance(check, dict):
            override = check.get("working_directory")
            if isinstance(override, str) and override:
                return override
        return working_directory

    directories = {_normalize_directory(directory_of(c)) for c in checks if isinstance(c, dict)}
    results = []
    ran_unscoped = False
    for c in checks:
        directory = directory_of(c)
        changed_scope = _is_changed_scope(c, profile.get("scope"))
        owned = None
        if changed_scope and changed_files is not None:
            owned = _owned_files(_normalize_directory(directory), directories, changed_files)
        elif changed_scope:
            ran_unscoped = True
        results.append(
            _run_one(c, root / directory, timeout, changed_scope=changed_scope, owned=owned)
        )
    failed_required = [
        c.name for c in results if c.required and c.status not in ("passed", "skipped")
    ]
    reason = ""
    if failed_required:
        verification = "failed"
    elif results and all(c.status == "skipped" for c in results):
        # Nothing ran, so nothing was verified: say so instead of "passed".
        verification = "skipped"
        reason = (
            "no saved check applies to the changed files; "
            "use ad hoc narrowest-meaningful checks"
        )
    else:
        verification = "passed"
    if ran_unscoped and not reason:
        reason = "changed files unknown; the changed-code checks ran on everything"
    return ProfileRunResult(verification, results, failed_required, reason)


def _git(root: Path, *args: str) -> str | None:
    try:
        proc = subprocess.run(  # noqa: S603,S607 - fixed argv, no shell
            ["git", *args], cwd=str(root), timeout=30, capture_output=True,
            text=True, encoding="utf-8", errors="replace",
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _pr_base_ref(root: Path) -> str | None:
    """``origin/<base>`` for the pull request of the checked-out branch, if gh knows it."""
    try:
        proc = subprocess.run(  # noqa: S603,S607 - fixed argv, no shell
            ["gh", "pr", "view", "--json", "baseRefName", "-q", ".baseRefName"],
            cwd=str(root), timeout=30, capture_output=True,
            text=True, encoding="utf-8", errors="replace",
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    name = proc.stdout.strip() if proc.returncode == 0 else ""
    return f"origin/{name}" if name else None


def resolve_changed_files(repo_root: Path | str, base: str | None = None) -> list[str] | None:
    """Files the pull request changes, including uncommitted and untracked ones.

    Verification runs after the fix and before its commit, so the working tree
    is compared with the merge base, not ``HEAD``. The base is ``base`` when
    given, else the PR's base branch (``gh pr view``), else the remote's
    default branch. None when no base can be resolved or git cannot answer.
    """
    root = Path(repo_root)
    candidates = [base] if base else []
    if not base:
        pr_base = _pr_base_ref(root)
        if pr_base:
            candidates.append(pr_base)
        default = _git(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
        if default and default.strip():
            candidates.append(default.strip())
    for candidate in candidates:
        merge_base = _git(root, "merge-base", candidate, "HEAD")
        if not merge_base or not merge_base.strip():
            continue
        # --relative: paths from repo_root even when it is a subdirectory.
        # --no-renames: a file moved out of a package changes that package
        # too; with rename detection only its new path would be listed.
        diff = _git(
            root, "diff", "--name-only", "--no-renames", "--relative", "-z", merge_base.strip()
        )
        untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z")
        if diff is None or untracked is None:
            return None
        return list(dict.fromkeys(path for path in (diff + untracked).split("\0") if path))
    return None


USAGE = "usage: run_profile.py <owner/repo> <repo_root> [--pr <number>] [--base <ref>]"


def main(argv: list[str]) -> int:
    """CLI: run_profile.py <owner/repo> <repo_root> [--pr <number>] [--base <ref>].

    Loads the saved profile for the repo, runs it, prints to_details() JSON,
    and exits 0 if verification passed / 1 if it failed. A missing, skipped,
    or empty profile prints a 'skipped' result and exits 0 (the loop falls
    back to ad-hoc verification), as does a profile none of whose checks
    applies to the changed files. ``--base`` names the ref the PR is compared
    with for ``scope: "changed"`` checks; without it the PR's base branch is
    asked of ``gh``.

    ``--pr`` names the PR being verified, so a calling flow's command is the
    one handed over for that PR. Without it, exits 2 when several loops are
    active in the repo and one has a flow command: running another PR's
    checks would report a false pass. Exits 2 for the same reason when the
    loop's state file can't be read, since a flow's command may be in it.
    """
    args = list(argv[1:])
    options: dict[str, str] = {}
    for name in ("--base", "--pr"):
        if name in args:
            index = args.index(name)
            if index + 1 >= len(args):
                print(USAGE, file=sys.stderr)
                return 2
            options[name] = args[index + 1]
            del args[index:index + 2]
    base = options.get("--base")
    pr = options.get("--pr")
    if len(args) < 2 or (pr is not None and not (pr.isdecimal() and int(pr) > 0)):
        print(USAGE, file=sys.stderr)
        return 2
    repo, repo_root = args[0], args[1]
    try:
        from judge import get_profile  # noqa: PLC0415
    except ImportError:
        print(json.dumps({"verification": "skipped",
                          "reason": "judge module unavailable"}))
        return 0
    # A calling flow's own command replaces the saved profile for its PR.
    try:
        import flow_mode  # noqa: PLC0415
        from loop_state import sticky_state_path, sticky_state_unreadable  # noqa: PLC0415
        if sticky_state_unreadable():
            print(f"run_profile.py: can't read {sticky_state_path()}, so a calling flow's verify "
                  "command may be lost. Nothing was run. Start the loop's fetch again (a flow: "
                  "with its --flow settings), which rewrites the file, then verify.",
                  file=sys.stderr)
            return 2
        if pr is not None:
            profile = flow_mode.flow_profile(flow_mode.load_flow(repo, int(pr)))
        else:
            by_pr = flow_mode.active_flow_profiles(repo)
            if len(by_pr) > 1 and any(by_pr.values()):
                loops = ", ".join(f"#{number}" for number in by_pr)
                print(f"run_profile.py: several loops are active in {repo} ({loops}) and they "
                      "verify differently. Nothing was run. Run again with --pr <number> for "
                      "the PR being verified.", file=sys.stderr)
                return 2
            profile = next(iter(by_pr.values()), None)
    except Exception as error:  # noqa: BLE001 — never fall back to other checks
        print(f"run_profile.py: could not look up the flow's verify command ({error!r}). "
              "Nothing was run.", file=sys.stderr)
        return 2
    if profile is None:
        profile = get_profile(repo)
    if (
        not isinstance(profile, dict)
        or profile.get("source") == "skipped"
        or not isinstance(profile.get("checks"), list)
        or not profile.get("checks")
    ):
        print(json.dumps({"verification": "skipped",
                          "reason": "no runnable profile"}))
        return 0
    changed_files = resolve_changed_files(repo_root, base) if has_changed_scope(profile) else None
    result = run_profile(profile, repo_root, changed_files)
    print(json.dumps(result.to_details(), indent=2))
    return 1 if result.verification == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
