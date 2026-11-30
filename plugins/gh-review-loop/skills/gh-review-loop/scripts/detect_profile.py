#!/usr/bin/env python3
"""Deterministic verification-stack detection for gh-review-loop.

Pure function of the filesystem: inspects marker files in a repo root and
emits a transient JSON candidate profile. Does NOT read or write preferences;
persistence and prose-reconciliation happen in the agent/judge layers.
"""
from __future__ import annotations

import fnmatch
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any


# Recipe names that indicate a verification step. Anchored, case-insensitive:
# exact "test"/"check"/"lint"/"typecheck"/"verify", or a hyphenated test
# variant ("test-backend", "client-tests").
_VERIFY_RECIPE_RE = re.compile(
    r"^(test|check|lint|typecheck|verify)$"
    r"|^test-[\w-]+$"
    r"|^[\w-]+-tests?$",
    re.IGNORECASE,
)

# A recipe header line: name, optional space-separated parameters, then a single
# ':' that is NOT ':=' (which would be a just assignment). Dependencies appear
# after the colon and are intentionally not captured.
_RECIPE_HEADER_RE = re.compile(
    r"^(?P<name>[A-Za-z_][\w-]*)(?P<params>(?:[ \t]+[^:#\n]+?)?)[ \t]*:(?!=)"
)

_JUSTFILE_NAMES = ("justfile", "Justfile", ".justfile")


def _python_runner(dir: Path) -> str:
    """Return the pytest invocation for a Python project at *dir*.

    Checks for a uv or poetry lock file to determine the correct wrapper.
    Plain ``pytest`` is the fallback when no lock file is found.
    """
    if (dir / "uv.lock").is_file():
        return "uv run pytest"
    if (dir / "poetry.lock").is_file():
        return "poetry run pytest"
    # A uv workspace keeps one lockfile at its root for every member.
    if _find_upward(dir, ("uv.lock",)) is not None:
        return "uv run pytest"
    return "pytest"


def _repo_chain(start: Path) -> list[Path]:
    """``start`` and its ancestors up to the repository root; only ``start`` outside a repository.

    The boundary is the directory holding ``.git``, so a file above the
    repository (a stray lockfile in a home directory) decides nothing.
    """
    chain = [start]
    current = start
    while not (current / ".git").exists():
        if current.parent == current:
            return [start]
        current = current.parent
        chain.append(current)
    return chain


def _find_upward(start: Path, names: Any) -> Path | None:
    """The nearest file named one of ``names`` in ``start`` or an ancestor inside the repository."""
    for directory in _repo_chain(start):
        for name in names:
            if (directory / name).is_file():
                return directory / name
    return None


def _recipe_name_matches(name: str) -> bool:
    return bool(_VERIFY_RECIPE_RE.match(name))


def _recipe_is_runnable(params: str) -> bool:
    """True iff every parameter is safe to omit when calling ``just <recipe>``.

    just parameter forms:
      ``name``            required positional   -> NOT runnable
      ``name="default"``  defaulted             -> runnable
      ``+name``           required variadic     -> NOT runnable
      ``*name``           optional variadic     -> runnable

    Splitting on whitespace can mis-handle a default containing spaces
    (``p="a b"``); the worst case is a conservative false-skip, never a broken
    emitted check.
    """
    for token in params.split():
        if token.startswith("*"):
            continue
        if token.startswith("+"):
            return False
        if "=" in token:
            continue
        return False
    return True


def parse_justfile_recipes(root: Path | str) -> list[dict[str, Any]]:
    """Return emittable verification checks parsed from a repo-root justfile.

    A recipe is emitted only when its name matches a verification pattern AND it
    is zero-arg-runnable (parameter guard). Returns ``[]`` when no justfile
    exists, none match, or all matches require arguments.
    """
    root = Path(root)
    text = ""
    for fname in _JUSTFILE_NAMES:
        path = root / fname
        if path.is_file():
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                text = ""
            break
    checks: list[dict[str, Any]] = []
    seen: set[str] = set()
    for line in text.splitlines():
        # Recipe headers start in column 0; recipe bodies are indented.
        if not line or line[0].isspace() or line.lstrip().startswith("#"):
            continue
        match = _RECIPE_HEADER_RE.match(line)
        if not match:
            continue
        name = match.group("name")
        if name in seen or not _recipe_name_matches(name):
            continue
        if not _recipe_is_runnable(match.group("params")):
            continue
        seen.add(name)
        checks.append({
            "name": name,
            "command": f"just {name}",
            "working_directory": ".",
            "required": True,
        })
    return checks


# Marker files that make a directory a project with its own checks. A nested
# go.mod is a separate module that the parent's ``go test ./...`` never visits,
# and a nested package.json has its own scripts, so each is run on its own.
_PROJECT_MARKERS = frozenset({
    "noxfile.py", "pyproject.toml", "setup.py", "package.json", "Cargo.toml", "go.mod",
})

# Directories whose contents are inputs to tests, not code under test: a
# project marker below one of these is a fixture (a sample repository a scanner
# reads, a vendored dependency), and running its "tests" verifies nothing.
_FIXTURE_DIR_RE = re.compile(
    r"^(?:testdata|fixtures?|__fixtures__|test[-_]?cases?(?:[-_].*)?|test[-_]repos?"
    r"|corpus|vendor|third[-_]party|node_modules)$",
    re.IGNORECASE,
)

# A repository of sample projects can hold dozens of markers the fixture names
# above do not catch. The menu stays readable by keeping the largest projects;
# ``detect`` reports how many it left out.
_MAX_PROJECTS = 12

# Placeholders a "changed code only" check command may carry; run_profile.py
# fills them from the pull request's changed files.
PACKAGES_PLACEHOLDER = "{packages}"
FILES_PLACEHOLDER = "{files}"


def _tracked_files(root: Path) -> list[str]:
    try:
        proc = subprocess.run(  # noqa: S603,S607 - fixed argv, no shell
            # -z: a path with a non-ASCII or special character is not quoted,
            # so its basename still reads as the marker it is.
            ["git", "ls-files", "-z"],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    return [path for path in proc.stdout.split("\0") if path]


def _is_fixture_path(parts: tuple[str, ...]) -> bool:
    """Whether a directory path runs through a fixture or hidden directory."""
    return any(part.startswith(".") or _FIXTURE_DIR_RE.match(part) for part in parts)


def discover_projects(root: Path | str) -> tuple[list[str], int]:
    """Project directories found from tracked marker files, and how many were left out.

    A project is a directory holding a marker file (``_PROJECT_MARKERS``) that
    is not inside a fixture tree. Directories are relative to ``root`` in posix
    form, ``"."`` for the root itself, root first and then by path. A crate
    its Cargo workspace lists as a member is left to the workspace root,
    whose ``cargo test --workspace`` runs it. A project that yields no check
    (a package.json with no test, lint or build script) is not one. More
    than ``_MAX_PROJECTS`` keeps the ones with the most tracked files.
    Returns ``([], 0)`` outside a git repository.
    """
    root = Path(root)
    tracked = _tracked_files(root)
    sizes: dict[str, int] = {}
    for rel in tracked:
        path = Path(rel)
        if path.name not in _PROJECT_MARKERS or _is_fixture_path(path.parts[:-1]):
            continue
        sizes.setdefault(path.parent.as_posix(), 0)
    if not sizes:
        return [], 0
    candidates = set(sizes)
    for directory in list(sizes):
        # Before the cap, so a project with nothing to run cannot take the
        # place of one that has.
        if not _project_checks(root, directory, candidates):
            del sizes[directory]
    if not sizes:
        return [], 0
    for rel in tracked:
        parts = Path(rel).parts[:-1]
        if _is_fixture_path(parts):
            continue
        owner = _owning_directory("/".join(parts) or ".", sizes)
        if owner is not None:
            sizes[owner] += 1
    ordered = sorted(sizes, key=lambda d: (d != ".", -sizes[d], d))
    kept = ordered[:_MAX_PROJECTS]
    return sorted(kept, key=lambda d: (d != ".", d)), len(ordered) - len(kept)


def _is_inside(directory: str, ancestor: str) -> bool:
    """Whether ``directory`` is strictly below ``ancestor`` (posix, ``.`` is the root)."""
    if directory == ancestor:
        return False
    return ancestor == "." or directory.startswith(ancestor + "/")


def _owning_directory(directory: str, candidates: Any) -> str | None:
    """The deepest of ``candidates`` that is ``directory`` or one of its ancestors."""
    current = directory
    while True:
        if current in candidates:
            return current
        if current == ".":
            return None
        current = current.rpartition("/")[0] or "."


def _cargo_workspace(cargo_toml: Path) -> tuple[list[str], list[str]] | None:
    """``(members, exclude)`` of a Cargo workspace manifest; None when it is not one.

    Read with patterns, not a TOML parser (none in the standard library
    before 3.11): the ``[workspace]`` table's two string arrays.
    """
    if not cargo_toml.is_file():
        return None
    try:
        text = cargo_toml.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return None
    table = re.search(r"^\[workspace\][^\n]*\n(?P<body>.*?)(?=^\[|\Z)", text, re.MULTILINE | re.DOTALL)
    if not table:
        return None

    # Comments go first: a commented-out entry is not a member, and a ``]``
    # in a comment does not close the array.
    body = re.sub(r"""("[^"\n]*"|'[^'\n]*')|#[^\n]*""", lambda m: m.group(1) or "", table.group("body"))

    def strings(key: str) -> list[str]:
        array = re.search(rf"^\s*{key}\s*=\s*\[(?P<items>.*?)\]", body, re.MULTILINE | re.DOTALL)
        if not array:
            return []
        return [item.strip("/") for item in re.findall(r"[\"']([^\"']+)[\"']", array.group("items"))]

    return strings("members"), strings("exclude")


def _is_cargo_workspace(cargo_toml: Path) -> bool:
    return _cargo_workspace(cargo_toml) is not None


def _is_workspace_member(root: Path, directory: str, workspace: str) -> bool:
    """Whether crate ``directory`` is a member the workspace at ``workspace`` lists."""
    if not _is_inside(directory, workspace):
        return False
    listed = _cargo_workspace(root / workspace / "Cargo.toml")
    if listed is None:
        return False
    members, exclude = listed
    relative = directory if workspace == "." else directory[len(workspace) + 1:]
    if any(relative == path or relative.startswith(path + "/") for path in exclude):
        return False
    return any(_path_glob_matches(pattern, relative) for pattern in members)


def _path_glob_matches(pattern: str, path: str) -> bool:
    """Whether ``path`` matches ``pattern`` the way Cargo expands a member glob.

    Component by component: ``*`` stays inside one path component, so
    ``crates/*`` is the crates directly under ``crates`` and not a crate
    nested deeper. ``**`` is any number of components.
    """
    def components(value: str) -> list[str]:
        return [part for part in value.split("/") if part not in ("", ".")]

    def matches(want: list[str], have: list[str]) -> bool:
        if not want:
            return not have
        if want[0] == "**":
            return any(matches(want[1:], have[skip:]) for skip in range(len(have) + 1))
        return bool(have) and fnmatch.fnmatchcase(have[0], want[0]) and matches(want[1:], have[1:])

    return matches(components(pattern), components(path))


def _stacks_in(directory: Path) -> list[str]:
    """The stacks whose marker file sits in ``directory``, in detection order."""
    stacks = []
    if any((directory / name).is_file() for name in ("noxfile.py", "pyproject.toml", "setup.py")):
        stacks.append("python")
    if (directory / "package.json").is_file():
        stacks.append("node")
    if (directory / "Cargo.toml").is_file():
        stacks.append("rust")
    if (directory / "go.mod").is_file():
        stacks.append("go")
    return stacks


def _project_stacks(root: Path, directory: str, projects: Any) -> list[str]:
    """The stacks to check in project ``directory``.

    A crate that a Cargo workspace among ``projects`` lists as a member, and
    that holds no other stack, is left to the workspace root's ``cargo test
    --workspace``. A crate the workspace excludes or does not list keeps its
    own checks, and so does a member that is also another stack's project:
    its directory owns its files, so the root's check would never see a
    change there.
    """
    stacks = _stacks_in(root / directory)
    if stacks == ["rust"] and any(
        _is_workspace_member(root, directory, other) for other in projects
    ):
        return []
    return stacks


def _project_checks(root: Path, directory: str, projects: Any) -> list[dict[str, Any]]:
    """The checks of project ``directory``, named for it and carrying its ``working_directory``."""
    stacks = _project_stacks(root, directory, projects)
    slug = directory.replace("/", "-") if directory != "." else "root"
    checks: list[dict[str, Any]] = []
    for stack in stacks:
        prefix = f"{slug}-{stack}" if len(stacks) > 1 else slug
        for check in _STACK_DETECTORS[stack](root / directory)["candidate_checks"]:
            named = dict(check)
            named["name"] = prefix if check["name"] == "tests" else f"{prefix}-{check['name']}"
            named["working_directory"] = directory
            checks.append(named)
    return checks


def discover_git_tree_checks(root: Path | str) -> list[dict[str, Any]]:
    """One set of checks per project found in the git tree, each with its ``cwd``.

    Every project gets what its own stack detector emits (tests, and lint,
    vet or a typecheck where the project has them), so a nested Go module or a
    web app beside a Go service is verified with its own commands. Returns
    ``[]`` outside a git repo.
    """
    root = Path(root)
    projects, _dropped = discover_projects(root)
    checks: list[dict[str, Any]] = []
    for directory in projects:
        checks.extend(_project_checks(root, directory, projects))
    return checks


def _check(name: str, command: str, required: bool) -> dict[str, Any]:
    return {"name": name, "command": command, "required": required}


def _detect_python(root: Path) -> dict[str, Any]:
    reasons: list[str] = []
    pyproject = root / "pyproject.toml"
    has_pyproject = pyproject.is_file()
    if has_pyproject:
        reasons.append("pyproject.toml")
    if (root / "setup.py").is_file():
        reasons.append("setup.py")
    if (root / "tests").is_dir():
        reasons.append("tests/")
    # Nox takes precedence: it orchestrates all test/lint sessions and may
    # manage the virtualenv, so running bare pytest alongside it is wrong.
    if (root / "noxfile.py").is_file():
        reasons.append("noxfile.py")
        test_command = "nox"
    else:
        test_command = _python_runner(root)
        if (root / "uv.lock").is_file():
            reasons.append("uv.lock")
        elif (root / "poetry.lock").is_file():
            reasons.append("poetry.lock")
    checks = [_check("tests", test_command, True)]
    # is_file() can still be followed by an OSError on read (permissions, broken
    # symlink); degrade to no optional-tool detection rather than crash, matching
    # the guarded read in _detect_node.
    deps_text = ""
    if has_pyproject:
        try:
            # errors="replace" + catching ValueError so invalid UTF-8 bytes
            # (UnicodeDecodeError is a ValueError, not OSError) degrade rather
            # than crash the detection loop.
            deps_text = pyproject.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            deps_text = ""
    # Word-boundary match so a dependency like "gruff" does not false-positive
    # as "ruff".
    if re.search(r"\bruff\b", deps_text):
        checks.append(_check("lint", "ruff check .", True))
    if re.search(r"\bmypy\b", deps_text):
        checks.append(_check("typecheck", "mypy .", False))
    return {
        "stack": "python",
        "confidence": "high" if has_pyproject else "medium",
        "reasons": reasons,
        "candidate_checks": checks,
    }


# Lockfile -> package manager. A repository that pins one (yarn's
# ``only-allow``, a pnpm workspace) fails or drifts under another, so the
# lockfile decides and npm is only the fallback.
_NODE_LOCKFILES = (
    ("yarn.lock", "yarn"),
    ("pnpm-lock.yaml", "pnpm"),
    ("bun.lockb", "bun"),
    ("bun.lock", "bun"),
    ("package-lock.json", "npm"),
)
_NODE_PACKAGE_MANAGERS = frozenset({"npm", "yarn", "pnpm", "bun"})
# How each package manager runs a dependency's binary.
_NODE_EXEC = {"npm": "npx", "yarn": "yarn run", "pnpm": "pnpm exec", "bun": "bunx"}
# A test script that drives a browser needs a running app; it is not a check
# the loop can run between a fix and a push.
_NODE_E2E_RE = re.compile(r"\b(?:playwright|cypress|nightwatch|wdio|testcafe)\b", re.IGNORECASE)
_NODE_TYPECHECK_SCRIPTS = ("typecheck", "type-check", "check-types", "tsc")


def _declared_package_manager(data: Any) -> str | None:
    """The manager package.json's ``packageManager`` (corepack's field) names, if it is one we run."""
    declared = data.get("packageManager") if isinstance(data, dict) else None
    if isinstance(declared, str):
        name = declared.split("@", 1)[0].strip().lower()
        if name in _NODE_PACKAGE_MANAGERS:
            return name
    return None


def _read_package_json(directory: Path) -> Any:
    try:
        # errors="replace" guards invalid UTF-8 (UnicodeDecodeError is a
        # ValueError, not OSError/JSONDecodeError); ValueError also covers
        # json.JSONDecodeError (its subclass) for malformed content.
        text = (directory / "package.json").read_text(encoding="utf-8", errors="replace")
        return json.loads(text)
    except (OSError, ValueError):
        return {}


def _node_package_manager(root: Path, data: Any) -> str:
    """The package manager a Node project is installed with.

    Its own ``packageManager`` field wins, then the lockfile beside it. A
    workspace member has neither: each directory above it, up to the
    repository root, is asked for a lockfile and then for a
    ``packageManager`` field. npm when nothing says otherwise.
    """
    declared = _declared_package_manager(data)
    if declared:
        return declared
    for directory in _repo_chain(root):
        for lockfile, manager in _NODE_LOCKFILES:
            if (directory / lockfile).is_file():
                return manager
        if directory != root and (directory / "package.json").is_file():
            declared = _declared_package_manager(_read_package_json(directory))
            if declared:
                return declared
    return "npm"


def _node_script_command(manager: str, script: str) -> str:
    # ``bun test`` is bun's own test runner, not the package's test script.
    if script == "test" and manager != "bun":
        return f"{manager} test"
    return f"{manager} run {script}"


# ESLint options that take a value, and flags that take none. A lint script is
# narrowed to the changed files only when every option in it is one of these:
# an option not listed might take a value, and its value would be dropped as
# if it were a path.
_ESLINT_VALUE_OPTIONS = frozenset({
    "--ext", "-c", "--config", "--max-warnings", "-f", "--format", "--ignore-path",
    "--ignore-pattern", "--rule", "--rulesdir", "--plugin", "--parser", "--parser-options",
    "--env", "--global", "--resolve-plugins-relative-to", "--cache-location", "--cache-file",
    "--cache-strategy", "--report-unused-disable-directives-severity", "--flag",
})
_ESLINT_FLAG_OPTIONS = frozenset({
    "--quiet", "--cache", "--no-eslintrc", "--no-config-lookup", "--no-ignore",
    "--report-unused-disable-directives", "--no-inline-config",
    "--no-error-on-unmatched-pattern", "--color", "--no-color", "--no-warn-ignored",
    "--exit-on-fatal-error", "--pass-on-no-patterns",
})


_ESLINT_FLAT_CONFIGS = tuple(
    f"eslint.config.{suffix}" for suffix in ("js", "mjs", "cjs", "ts", "mts", "cts")
)
# Flat config only: a changed file no configuration matches is left out
# without the warning that ``--max-warnings 0`` would fail on.
_ESLINT_SKIP_UNCONFIGURED = "--no-warn-ignored"


def _eslint_changed_command(script: Any, manager: str) -> tuple[str, list[str]] | None:
    """A lint script as ``(command, paths)`` that lints only the changed files.

    The script's own options are kept (``--max-warnings 0`` and ``--config``
    are the lint policy, not the target) and only its path operands give way
    to the ``{files}`` placeholder. Every changed file is handed over and
    ESLint's own configuration decides which of them it lints: a list of
    extensions kept here would miss the ``**/*.vue`` a config selects.
    ``paths`` are the script's own targets (``eslint src`` lints ``src``
    only): a changed file outside them is not handed over. Empty when the
    script targets the whole project.

    None when the narrowed command would not enforce what the script does,
    and the whole script is then the check: it is not a single ESLint call
    whose every option is known (a chained second checker, an unknown
    option), a target is a glob or leaves the project, or it allows some
    warnings (``--max-warnings 5`` counts across every file, and the changed
    files run in batches that would each get the allowance).
    """
    if not isinstance(script, str):
        return None
    try:
        tokens = shlex.split(script)
    except ValueError:
        return None
    if not tokens or tokens[0] != "eslint" or any(re.search(r"[;&|$`<>]", token) for token in tokens):
        return None
    options: list[str] = []
    paths: list[str] = []
    whole_project = False
    index = 1
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if not token.startswith("-"):
            # A path operand: the changed files under it replace it.
            if (
                re.search(r"[*?\[\]{}!\\]", token)
                or token.startswith(("/", "~"))
                or ".." in token.split("/")
            ):
                return None
            target = _posix_directory(token)
            whole_project = whole_project or target == "."
            if target not in paths:
                paths.append(target)
            continue
        name, has_value, value = token.partition("=")
        if name in _ESLINT_VALUE_OPTIONS:
            if not has_value:
                if index >= len(tokens):
                    return None
                value = tokens[index]
                index += 1
                options.extend([token, value])
            else:
                options.append(token)
            if name == "--max-warnings":
                try:
                    allowed = int(value)
                except ValueError:
                    return None
                if allowed > 0:
                    return None
        elif token in _ESLINT_FLAG_OPTIONS:
            options.append(token)
        else:
            return None
    if _ESLINT_SKIP_UNCONFIGURED not in options:
        options.append(_ESLINT_SKIP_UNCONFIGURED)
    command = " ".join([f"{_NODE_EXEC[manager]} eslint", shlex.join(options), FILES_PLACEHOLDER])
    return command, ([] if whole_project else paths)


def _detect_node(root: Path) -> dict[str, Any]:
    data = _read_package_json(root)
    raw_scripts = data.get("scripts", {}) if isinstance(data, dict) else {}
    # `scripts` can be any JSON type in a hand-edited/corrupt package.json; a
    # non-dict would make `script_key in scripts` raise TypeError below.
    scripts = raw_scripts if isinstance(raw_scripts, dict) else {}
    manager = _node_package_manager(root, data)
    checks: list[dict[str, Any]] = []
    test_script = scripts.get("test")
    if "test" in scripts and not (isinstance(test_script, str) and _NODE_E2E_RE.search(test_script)):
        checks.append(_check("tests", _node_script_command(manager, "test"), True))
    if "lint" in scripts:
        lint = _check("lint", _node_script_command(manager, "lint"), True)
        # The script lints the whole project, so a file the PR never touched
        # can fail it; ESLint takes the changed files instead. Two cases keep
        # the whole script. A prelint or postlint beside it: the package
        # manager runs those with the script, and calling ESLint directly
        # would drop them. No flat config: only there can ESLint be handed
        # every changed file and left to skip the ones it has no
        # configuration for.
        narrowed = None
        if (
            "prelint" not in scripts and "postlint" not in scripts
            and _find_upward(root, _ESLINT_FLAT_CONFIGS) is not None
        ):
            narrowed = _eslint_changed_command(scripts.get("lint"), manager)
        if narrowed is not None:
            lint["changed_command"], lint_paths = narrowed
            if lint_paths:
                lint["paths"] = lint_paths
        checks.append(lint)
    typecheck = next((name for name in _NODE_TYPECHECK_SCRIPTS if name in scripts), None)
    if typecheck is not None:
        checks.append(_check("typecheck", _node_script_command(manager, typecheck), False))
    else:
        build_script = scripts.get("build")
        if isinstance(build_script, str) and re.search(r"\btsc\b", build_script):
            # No typecheck script, but the build compiles TypeScript: the
            # build is the project's type gate.
            checks.append(_check("build", _node_script_command(manager, "build"), False))
    reasons = ["package.json"]
    reasons.extend(
        lockfile for lockfile, _manager in _NODE_LOCKFILES if (root / lockfile).is_file()
    )
    return {
        "stack": "node",
        "confidence": "high",
        "reasons": reasons,
        "candidate_checks": checks,
    }


def _detect_rust(root: Path) -> dict[str, Any]:
    # A workspace root's plain `cargo test` runs only its default members:
    # the root package alone when the root is one. --workspace runs them all,
    # which is what leaving the members to the root relies on.
    workspace = " --workspace" if _is_cargo_workspace(root / "Cargo.toml") else ""
    return {
        "stack": "rust",
        "confidence": "high",
        "reasons": ["Cargo.toml"],
        "candidate_checks": [
            _check("tests", f"cargo test{workspace}", True),
            _check("lint", f"cargo clippy{workspace}", False),
        ],
    }


_GOLANGCI_CONFIGS = (
    ".golangci.yml", ".golangci.yaml", ".golangci.toml", ".golangci.json",
)


def _detect_go(root: Path) -> dict[str, Any]:
    reasons = ["go.mod"]
    tests = _check("tests", "go test ./...", True)
    tests["changed_command"] = f"go test {PACKAGES_PLACEHOLDER}"
    vet = _check("vet", "go vet ./...", False)
    vet["changed_command"] = f"go vet {PACKAGES_PLACEHOLDER}"
    checks = [tests, vet]
    # golangci-lint looks for its config in the directories above the one it
    # runs in, so a nested module is linted with the repository's.
    config = _find_upward(root, _GOLANGCI_CONFIGS)
    if config is not None:
        reasons.append(config.name)
        lint = _check("lint", "golangci-lint run ./...", False)
        lint["changed_command"] = f"golangci-lint run {PACKAGES_PLACEHOLDER}"
        checks.append(lint)
    return {
        "stack": "go",
        "confidence": "high",
        "reasons": reasons,
        "candidate_checks": checks,
    }


_STACK_DETECTORS = {
    "python": _detect_python,
    "node": _detect_node,
    "rust": _detect_rust,
    "go": _detect_go,
}


def _required(check: dict[str, Any]) -> dict[str, Any]:
    """A copy of ``check`` forced to required=True, preserving cwd.

    v1 has a single gating tier: every check in a saved profile is required.
    Detection may mark a check optional (e.g. mypy); when it becomes a gate we
    normalize it to required so persistence and run_profile gate on it. A
    per-check ``working_directory`` (monorepo paths) is carried through.
    Detection-only keys (``changed_command``) are not persisted.
    """
    out: dict[str, Any] = {
        "name": check["name"],
        "command": check["command"],
        "required": True,
    }
    cwd = check.get("working_directory")
    if isinstance(cwd, str) and cwd:
        out["working_directory"] = cwd
    return out


def _changed(check: dict[str, Any]) -> dict[str, Any]:
    """``check`` as a required check that runs on the PR's changed code only.

    The command is the check's ``changed_command`` when it has one (a
    placeholder run_profile.py fills with the changed packages or files), else
    its whole command, which then runs only when a changed file belongs to
    the check's directory.
    """
    out = _required(check)
    changed_command = check.get("changed_command")
    if isinstance(changed_command, str) and changed_command:
        out["command"] = changed_command
        paths = check.get("paths")
        if isinstance(paths, list) and paths:
            out["paths"] = list(paths)
    out["scope"] = "changed"
    return out


def _readable_command(command: str) -> str:
    return (
        command.replace(PACKAGES_PLACEHOLDER, "<changed packages>")
        .replace(FILES_PLACEHOLDER, "<changed files>")
    )


def _commands_label(checks: list[dict[str, Any]]) -> str:
    commands = [_readable_command(c["command"]) for c in checks]
    if len(commands) <= 3:
        return " + ".join(commands)
    # A monorepo's full list does not fit a menu line; the profile intro
    # printed after the choice lists every check.
    return f"{len(commands)} checks ({commands[0]}, {commands[1]}, …)"


def _has_changed_scope(candidate_checks: list[dict[str, Any]]) -> bool:
    """Whether running on changed code only differs from running everything."""
    if any(c.get("changed_command") for c in candidate_checks):
        return True
    directories = {c.get("working_directory") or "." for c in candidate_checks}
    return len(directories) > 1


def build_presets(candidate_checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build the explicit ordered preset menu from detector candidate checks.

    Pure function. Returns a list of preset dicts, each shaped::

        {"label": str, "checks": list[check], "source": str | None,
         "customize": bool}

    Rules:
    - Empty candidates (unknown stack) -> ``[]``; the caller shows no menu and
      falls back to ad-hoc verification.
    - "All detected" -> every candidate check, each required=True,
      ``source="confirmed"``. Always present.
    - "Changed code only" -> the same checks with ``scope="changed"``: each
      runs on the packages or files the PR changed, and a project the PR did
      not touch is not run at all. Offered when that differs from "All
      detected": a check has a ``changed_command``, or the checks span more
      than one directory. ``source="confirmed"``.
    - Otherwise a narrower option appears for multi-check repos (omitted when
      it would duplicate "All detected"): "Tests only" when a check named
      ``tests`` exists, else "First check only" (the first candidate).
      ``source="customized"``. The menu never exceeds four options.
    - "Skip - use ad-hoc verification" -> ``source="skipped"``, no checks.
    - "Customize manually" -> escape option (``customize=True``, ``source=None``,
      no checks); the caller hands off to the free-form NL customize path.

    Every option is emitted here. Nothing relies on the prompt tool auto-adding
    an "Other"/escape option.
    """
    if not candidate_checks:
        return []
    all_checks = [_required(c) for c in candidate_checks]
    presets: list[dict[str, Any]] = [
        {
            "label": f"All detected — {_commands_label(all_checks)}",
            "checks": all_checks,
            "source": "confirmed",
            "customize": False,
        }
    ]
    if _has_changed_scope(candidate_checks):
        changed_checks = [_changed(c) for c in candidate_checks]
        presets.append(
            {
                "label": f"Changed code only — {_commands_label(changed_checks)}",
                "checks": changed_checks,
                "source": "confirmed",
                "customize": False,
            }
        )
    elif len(candidate_checks) > 1:
        tests = next((c for c in candidate_checks if c["name"] == "tests"), None)
        narrow = _required(tests if tests is not None else candidate_checks[0])
        label_prefix = "Tests only" if tests is not None else "First check only"
        presets.append(
            {
                "label": f"{label_prefix} — {narrow['command']}",
                "checks": [narrow],
                "source": "customized",
                "customize": False,
            }
        )
    presets.append(
        {
            "label": "Skip — use ad-hoc verification",
            "checks": [],
            "source": "skipped",
            "customize": False,
        }
    )
    presets.append(
        {
            "label": "Customize manually",
            "checks": [],
            "source": None,
            "customize": True,
        }
    )
    return presets


# A workflow step's command is offered as a suggestion only when it reads as a
# check a developer could run from a checkout: a known runner or a repository
# script, a verification word in it, and nothing the runner (no shell) cannot
# execute — no expression, variable, pipe, redirect, glob or chained command.
_CI_RUN_RE = re.compile(r"^(?P<indent>\s*)(?:-\s+)?run:\s*(?P<command>\S.*?)\s*$")
_CI_STEP_RE = re.compile(r"^(?P<indent>\s*)-\s+\S")
_CI_WORKDIR_RE = re.compile(r"^\s*working-directory:\s*(?P<dir>\S.*?)\s*$")
# ``defaults.run.working-directory`` moves every step of a job or workflow;
# without a YAML parser a step's real directory is then unknown.
_CI_DEFAULTS_RE = re.compile(r"^\s*defaults:\s*$", re.MULTILINE)
_CI_UNRUNNABLE_RE = re.compile(r"[$|<>;&*`]|\$\{\{")
_CI_RUNNERS = frozenset({
    "go", "cargo", "pytest", "python", "python3", "tox", "nox", "ruff", "mypy", "uv", "poetry",
    "npm", "yarn", "pnpm", "bun", "make", "just", "bash", "sh",
    "eslint", "golangci-lint", "actionlint", "shellcheck",
})
_CI_VERIFY_WORD_RE = re.compile(
    r"test|check|lint|vet\b|verif|guard|valid|build", re.IGNORECASE
)
_CI_SETUP_RE = re.compile(r"\b(?:install|ci|add|download|login|config|publish|deploy)\b")
_MAX_CI_SUGGESTIONS = 8


def _comparable_command(command: str) -> str:
    """``command`` with a package manager's optional ``run`` dropped (``yarn run build`` is ``yarn build``)."""
    tokens = command.split()
    if len(tokens) > 2 and tokens[0] in _NODE_PACKAGE_MANAGERS and tokens[1] == "run":
        del tokens[1]
    return " ".join(tokens)


def _ci_command_is_suggestable(command: str) -> bool:
    if command in {"|", ">", "|-", ">-", "|+", ">+"} or _CI_UNRUNNABLE_RE.search(command):
        return False
    tokens = command.split()
    # A path outside the checkout is the CI runner's, not the developer's.
    if any(token.startswith(("/", "~")) or "=/" in token for token in tokens[1:]):
        return False
    first = tokens[0]
    is_script = first.startswith("./") or ("/" in first and not first.startswith("/"))
    if first not in _CI_RUNNERS and not is_script:
        return False
    if not is_script and _CI_SETUP_RE.search(command):
        return False
    return bool(_CI_VERIFY_WORD_RE.search(command))


def discover_ci_suggestions(
    root: Path | str, known_commands: Any = ()
) -> list[dict[str, str]]:
    """Checks the repository's own pull-request workflows run, as suggestions.

    Reads ``.github/workflows/*.yml`` that trigger on ``pull_request`` and
    returns the single-line ``run:`` steps that look like local verification
    (see ``_ci_command_is_suggestable``), each as ``{command, workflow,
    working_directory}``, without the commands detection already proposes
    (``known_commands``). These are what a repository whose main code has no
    stack marker (SQL migrations, shell tooling) verifies with. They are data
    read from the repository: shown beside the menu, saved only when the user
    picks them through "Customize manually", never persisted on their own.
    """
    workflows = Path(root) / ".github" / "workflows"
    if not workflows.is_dir():
        return []
    # A known command is a string (the same check anywhere) or a
    # ``(command, working_directory)`` pair: `npm test` in web/ is not the
    # `npm test` a workflow runs in integration/.
    known_anywhere = {
        _comparable_command(command) for command in known_commands if isinstance(command, str)
    }
    known_in = {
        (_comparable_command(item[0]), _posix_directory(item[1]))
        for item in known_commands
        if isinstance(item, (tuple, list)) and len(item) == 2
        and isinstance(item[0], str) and isinstance(item[1], str)
    }
    suggestions: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for path in sorted(workflows.iterdir()):
        if path.suffix not in (".yml", ".yaml") or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            continue
        if not re.search(r"^\s*pull_request(?:_target)?\s*:|^on:.*\bpull_request\b", text, re.MULTILINE):
            continue
        if _CI_DEFAULTS_RE.search(text):
            continue
        lines = text.splitlines()
        for index, line in enumerate(lines):
            run = _CI_RUN_RE.match(line)
            if not run:
                continue
            command = _ci_scalar(run.group("command"))
            if command is None or not _ci_command_is_suggestable(command):
                continue
            directory = _ci_step_directory(lines, index)
            if directory is None or (command, directory) in seen:
                continue
            comparable = _comparable_command(command)
            if comparable in known_anywhere or (comparable, directory) in known_in:
                continue
            seen.add((command, directory))
            suggestions.append({
                "command": command,
                "workflow": path.name,
                "working_directory": directory,
            })
            if len(suggestions) >= _MAX_CI_SUGGESTIONS:
                return suggestions
    return suggestions


def _posix_directory(directory: str) -> str:
    parts = [part for part in directory.replace("\\", "/").split("/") if part not in ("", ".")]
    return "/".join(parts) or "."


def _ci_scalar(value: str) -> str | None:
    """The command a single-line ``run:`` value holds; None when it cannot be read safely.

    A plain scalar ends at a ``#`` that follows whitespace (a YAML comment).
    A value with a quote in it is taken only when the whole value is one
    quoted scalar with no quote inside: telling a comment from a ``#`` in an
    argument, or unescaping, needs a YAML parser.
    """
    value = value.strip()
    if not value:
        return None
    if value[0] in "'\"":
        quote = value[0]
        closing = value.find(quote, 1)
        if closing == -1:
            return None
        inner, rest = value[1:closing], value[closing + 1:].strip()
        if (rest and not rest.startswith("#")) or "'" in inner or '"' in inner or "\\" in inner:
            return None
        return inner.strip() or None
    if "'" in value or '"' in value:
        return None if "#" in value else value
    return re.sub(r"\s+#.*$", "", value).strip() or None


def _ci_step_directory(lines: list[str], run_index: int) -> str | None:
    """The ``working-directory`` of the step holding ``lines[run_index]``.

    ``"."`` when the step sets none; None when it sets one the runner cannot
    use (an expression, an absolute path, or a path leaving the repository).
    """
    # The step is the list item whose dash sits left of the ``run:`` key.
    run_column = lines[run_index].index("run:")
    start = run_index
    while start > 0:
        step = _CI_STEP_RE.match(lines[start])
        if step and len(step.group("indent")) < run_column:
            break
        start -= 1
    step_indent = len(lines[start]) - len(lines[start].lstrip())
    end = run_index + 1
    while end < len(lines):
        indent = len(lines[end]) - len(lines[end].lstrip())
        if lines[end].strip() and indent <= step_indent:
            break
        end += 1
    for line in lines[start:end]:
        match = _CI_WORKDIR_RE.match(line)
        if not match:
            continue
        directory = match.group("dir").strip("'\"")
        # Inside the checkout only: no expression, no absolute path in either
        # separator convention (a drive letter, a UNC share), no way up.
        if (
            not directory
            or re.search(r"[$\s\\:]", directory)
            or directory.startswith(("/", "~"))
            or ".." in directory.split("/")
        ):
            return None
        return _posix_directory(directory)
    return "."


def detect(repo_root: Path | str) -> dict[str, Any]:
    """Return {stack, confidence, reasons, candidate_checks} for ``repo_root``.

    Strong, unambiguous stack markers (pyproject.toml, setup.py, package.json,
    Cargo.toml, go.mod) are checked first. A bare ``tests/`` directory is a weak
    signal — common across many languages — so it is only used as a Python
    fallback when no strong marker is present. Unknown stacks return a
    low-confidence empty candidate so the caller falls back to ad-hoc verification.
    """
    root = Path(repo_root)
    # Precedence 1: emittable justfile verification recipes are authoritative
    # and suppress git-tree discovery entirely.
    justfile_checks = parse_justfile_recipes(root)
    if justfile_checks:
        return {
            "stack": "justfile",
            "confidence": "high",
            "reasons": ["justfile"],
            "candidate_checks": justfile_checks,
        }
    # Precedence 2: projects discovered from the git tree. One project at the
    # root is the single-stack case below, which also names the stack; nested
    # projects, or two stacks at the root, are verified each with its own
    # commands.
    projects, dropped = discover_projects(root)
    multi = len(projects) > 1 or (
        projects and (projects[0] != "." or len(_project_stacks(root, ".", projects)) > 1)
    )
    if multi:
        git_tree_checks = discover_git_tree_checks(root)
        if git_tree_checks:
            result = {
                "stack": "monorepo",
                "confidence": "high",
                "reasons": ["git-tree"],
                "candidate_checks": git_tree_checks,
            }
            if dropped:
                # Named so the menu is not read as the whole repository.
                result["projects_omitted"] = dropped
            return result
    # Precedence 3: existing root single-stack detection (unchanged below).
    # Strong markers first. Use is_file() so a directory that happens to share a
    # marker name (e.g. a dir literally named pyproject.toml) is not mistaken for
    # the file and does not crash a later read_text().
    # noxfile.py counts: a project that drives its tests through nox may have
    # no pyproject.toml, and its test folder may not be named ``tests``.
    if any((root / name).is_file() for name in ("pyproject.toml", "setup.py", "noxfile.py")):
        return _detect_python(root)
    if (root / "package.json").is_file():
        return _detect_node(root)
    if (root / "Cargo.toml").is_file():
        return _detect_rust(root)
    if (root / "go.mod").is_file():
        return _detect_go(root)
    # Weak fallback: a bare tests/ directory suggests Python.
    if (root / "tests").is_dir():
        return _detect_python(root)
    return {
        "stack": "unknown",
        "confidence": "low",
        "reasons": [],
        "candidate_checks": [],
    }


def main(argv: list[str]) -> int:
    root = argv[1] if len(argv) > 1 else "."
    result = detect(root)
    result["presets"] = build_presets(result["candidate_checks"])
    result["ci_suggestions"] = discover_ci_suggestions(
        root,
        [
            (check["command"], check.get("working_directory") or ".")
            for check in result["candidate_checks"]
        ],
    )
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
