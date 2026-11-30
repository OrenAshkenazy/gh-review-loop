from __future__ import annotations

import json
import shutil
import subprocess

import pytest

import run_profile as run_profile_module
from run_profile import main, resolve_changed_files, run_profile


def _profile(checks, working_directory=".", timeout_seconds=300):
    return {
        "checks": checks,
        "working_directory": working_directory,
        "timeout_seconds": timeout_seconds,
    }


def test_all_required_pass_gate_passes(tmp_path):
    prof = _profile([
        {"name": "ok", "command": "python3 -c \"import sys; sys.exit(0)\"",
         "required": True},
    ])
    result = run_profile(prof, tmp_path)
    assert result.verification == "passed"
    assert result.failed_required == []
    assert result.checks[0].status == "passed"


def test_required_failure_fails_gate(tmp_path):
    prof = _profile([
        {"name": "boom", "command": "python3 -c \"import sys; sys.exit(1)\"",
         "required": True},
    ])
    result = run_profile(prof, tmp_path)
    assert result.verification == "failed"
    assert result.failed_required == ["boom"]


def test_optional_failure_does_not_fail_gate(tmp_path):
    prof = _profile([
        {"name": "tests", "command": "python3 -c \"import sys; sys.exit(0)\"",
         "required": True},
        {"name": "types", "command": "python3 -c \"import sys; sys.exit(1)\"",
         "required": False},
    ])
    result = run_profile(prof, tmp_path)
    assert result.verification == "passed"
    assert result.failed_required == []
    statuses = {c.name: c.status for c in result.checks}
    assert statuses == {"tests": "passed", "types": "failed"}


def test_required_timeout_fails_gate(tmp_path):
    prof = _profile(
        [{"name": "slow", "command": "python3 -c \"import time; time.sleep(5)\"",
          "required": True}],
        timeout_seconds=1,
    )
    result = run_profile(prof, tmp_path)
    assert result.verification == "failed"
    assert result.checks[0].status == "timeout"
    assert result.failed_required == ["slow"]


def test_working_directory_is_honored(tmp_path):
    sub = tmp_path / "backend"
    sub.mkdir()
    (sub / "marker.txt").write_text("x")
    prof = _profile(
        [{"name": "find", "command": "python3 -c \"import os,sys; sys.exit(0 "
          "if os.path.exists('marker.txt') else 1)\"", "required": True}],
        working_directory="backend",
    )
    result = run_profile(prof, tmp_path)
    assert result.verification == "passed"


def test_to_details_dict_is_json_serializable(tmp_path):
    import json
    prof = _profile([
        {"name": "ok", "command": "python3 -c \"import sys; sys.exit(0)\"",
         "required": True},
    ])
    result = run_profile(prof, tmp_path)
    json.dumps(result.to_details())  # must not raise
    assert result.to_details()["verification"] == "passed"


def test_empty_command_is_failed_not_crash(tmp_path):
    prof = _profile([{"name": "blank", "command": "   ", "required": True}])
    result = run_profile(prof, tmp_path)
    assert result.verification == "failed"
    assert result.checks[0].status == "failed"
    assert result.failed_required == ["blank"]


# --- Corrupt / hand-edited profile robustness (Gemini review #30) -------------

_OK = 'python3 -c "import sys; sys.exit(0)"'


def test_non_dict_profile_does_not_crash(tmp_path):
    result = run_profile("not a profile", tmp_path)
    assert result.verification == "passed"  # no checks -> vacuously passed
    assert result.checks == []


def test_non_list_checks_does_not_crash(tmp_path):
    result = run_profile({"checks": 5}, tmp_path)
    assert result.verification == "passed"
    assert result.checks == []


def test_non_dict_check_fails_gate(tmp_path):
    result = run_profile({"checks": ["garbage"]}, tmp_path)
    assert result.verification == "failed"
    assert result.checks[0].status == "failed"


def test_non_str_command_fails_gate(tmp_path):
    result = run_profile(
        {"checks": [{"name": "x", "command": 123, "required": True}]}, tmp_path
    )
    assert result.verification == "failed"
    assert result.checks[0].status == "failed"


def test_invalid_timeout_falls_back_to_default(tmp_path):
    prof = _profile([{"name": "ok", "command": _OK, "required": True}])
    prof["timeout_seconds"] = "not-a-number"
    result = run_profile(prof, tmp_path)
    assert result.verification == "passed"


def test_non_str_working_directory_falls_back(tmp_path):
    prof = _profile([{"name": "ok", "command": _OK, "required": True}])
    prof["working_directory"] = 12345
    result = run_profile(prof, tmp_path)
    assert result.verification == "passed"


# --- Follow-up robustness from Gemini review (PR #30, cycle 2) ----------------

def test_malformed_command_quotes_is_failed_not_crash(tmp_path):
    # Unclosed quote -> shlex.split raises ValueError; must be caught.
    prof = _profile([{"name": "bad", "command": 'echo "unclosed', "required": True}])
    result = run_profile(prof, tmp_path)
    assert result.verification == "failed"
    assert result.checks[0].status == "failed"


def test_non_positive_timeout_is_coerced(tmp_path):
    prof = _profile([{"name": "ok", "command": _OK, "required": True}])
    for bad in (0, -5):
        prof["timeout_seconds"] = bad
        result = run_profile(prof, tmp_path)
        assert result.verification == "passed"  # coerced to 300, runs fine


def test_utf8_output_is_decoded(tmp_path):
    # Non-ASCII output (emoji) must decode via explicit encoding="utf-8" rather
    # than the platform locale, without crashing the check (Gemini PR #30 c4).
    cmd = 'python3 -c "print(\'done \\u2713 \\U0001f389\')"'
    prof = _profile([{"name": "emoji", "command": cmd, "required": True}])
    result = run_profile(prof, tmp_path)
    assert result.verification == "passed"
    assert result.checks[0].status == "passed"


def test_per_check_working_directory_overrides_profile(tmp_path):
    sub = tmp_path / "backend"
    sub.mkdir()
    # marker file only exists in the subdir; the check must run there to find it
    (sub / "marker.txt").write_text("x")
    prof = _profile(
        [
            {
                "name": "backend",
                "command": 'python3 -c "import os,sys; sys.exit(0 if os.path.exists(\'marker.txt\') else 1)"',
                "working_directory": "backend",
                "required": True,
            }
        ],
        working_directory=".",
    )
    result = run_profile(prof, tmp_path)
    assert result.verification == "passed"


def test_check_without_cwd_falls_back_to_profile_directory(tmp_path):
    sub = tmp_path / "svc"
    sub.mkdir()
    (sub / "marker.txt").write_text("x")
    prof = _profile(
        [
            {
                "name": "svc",
                "command": 'python3 -c "import os,sys; sys.exit(0 if os.path.exists(\'marker.txt\') else 1)"',
                "required": True,
            }
        ],
        working_directory="svc",
    )
    result = run_profile(prof, tmp_path)
    assert result.verification == "passed"


def test_mixed_per_check_and_inherited_cwd(tmp_path):
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "marker.txt").write_text("x")
    (b / "marker.txt").write_text("x")
    prof = _profile(
        [
            {
                "name": "in_a",
                "command": 'python3 -c "import os,sys; sys.exit(0 if os.path.exists(\'marker.txt\') else 1)"',
                "working_directory": "a",
                "required": True,
            },
            {
                "name": "in_b_inherited",
                "command": 'python3 -c "import os,sys; sys.exit(0 if os.path.exists(\'marker.txt\') else 1)"',
                "required": True,
            },
        ],
        working_directory="b",
    )
    result = run_profile(prof, tmp_path)
    assert result.verification == "passed"
    assert {c.name for c in result.checks} == {"in_a", "in_b_inherited"}


# --- reason_code, stdout/stderr tail, failed_check in to_details() ----------

def test_reason_code_ok_for_passing_check(tmp_path):
    prof = _profile([{"name": "ok", "command": "python3 -c \"import sys; sys.exit(0)\"",
                      "required": True}])
    result = run_profile(prof, tmp_path)
    assert result.checks[0].reason_code == "ok"


def test_reason_code_no_tests_collected_for_exit_5(tmp_path):
    # pytest exits 5 when no tests are collected.
    prof = _profile([{"name": "tests",
                      "command": "python3 -c \"import sys; sys.exit(5)\"",
                      "required": True}])
    result = run_profile(prof, tmp_path)
    assert result.checks[0].reason_code == "no_tests_collected"


def test_reason_code_exit_1_for_test_failure(tmp_path):
    prof = _profile([{"name": "tests",
                      "command": "python3 -c \"import sys; sys.exit(1)\"",
                      "required": True}])
    result = run_profile(prof, tmp_path)
    assert result.checks[0].reason_code == "exit_1"


def test_reason_code_command_not_found(tmp_path):
    prof = _profile([{"name": "missing",
                      "command": "no_such_binary_xyz_abc_123",
                      "required": True}])
    result = run_profile(prof, tmp_path)
    assert result.checks[0].reason_code == "command_not_found"


def test_reason_code_timeout(tmp_path):
    prof = _profile(
        [{"name": "slow",
          "command": "python3 -c \"import time; time.sleep(5)\"",
          "required": True}],
        timeout_seconds=1,
    )
    result = run_profile(prof, tmp_path)
    assert result.checks[0].reason_code == "timeout"


def test_stdout_tail_populated_for_failed_check(tmp_path):
    # Write known output to stdout on failure.
    prof = _profile([{"name": "boom",
                      "command": "python3 -c \"print('failure line'); import sys; sys.exit(1)\"",
                      "required": True}])
    result = run_profile(prof, tmp_path)
    check = result.checks[0]
    assert check.status == "failed"
    assert "failure line" in check.stdout_tail


def test_stderr_tail_populated_for_failed_check(tmp_path):
    prof = _profile([{"name": "boom",
                      "command": "python3 -c \"import sys; print('err line', file=sys.stderr); sys.exit(1)\"",
                      "required": True}])
    result = run_profile(prof, tmp_path)
    assert "err line" in result.checks[0].stderr_tail


def test_output_tail_empty_for_passing_check(tmp_path):
    # Passing checks do not capture output (it's noise).
    prof = _profile([{"name": "ok",
                      "command": "python3 -c \"print('lots of output'); import sys; sys.exit(0)\"",
                      "required": True}])
    result = run_profile(prof, tmp_path)
    check = result.checks[0]
    assert check.stdout_tail == ""
    assert check.stderr_tail == ""


def test_to_details_includes_failed_check_key(tmp_path):
    prof = _profile([{"name": "tests",
                      "command": "python3 -c \"import sys; sys.exit(1)\"",
                      "required": True}])
    result = run_profile(prof, tmp_path)
    details = result.to_details()
    assert details["failed_check"] == "tests"


def test_to_details_failed_check_none_when_all_pass(tmp_path):
    prof = _profile([{"name": "ok",
                      "command": "python3 -c \"import sys; sys.exit(0)\"",
                      "required": True}])
    result = run_profile(prof, tmp_path)
    assert result.to_details()["failed_check"] is None


def test_to_details_checks_include_reason_code(tmp_path):
    prof = _profile([{"name": "ok",
                      "command": "python3 -c \"import sys; sys.exit(0)\"",
                      "required": True}])
    result = run_profile(prof, tmp_path)
    import json
    serialized = json.loads(json.dumps(result.to_details()))
    assert serialized["checks"][0]["reason_code"] == "ok"


# --- per-check timeout -------------------------------------------------------

_SLEEP = 'python3 -c "import time; time.sleep(5)"'
_OK = 'python3 -c "import sys; sys.exit(0)"'
_FAIL = 'python3 -c "import sys; sys.exit(1)"'


def test_check_timeout_overrides_the_profile_timeout(tmp_path):
    prof = _profile([
        {"name": "slow", "command": _SLEEP, "required": True, "timeout_seconds": 1},
    ], timeout_seconds=300)
    result = run_profile(prof, tmp_path)
    assert result.checks[0].status == "timeout"
    assert result.checks[0].duration_s < 4


def test_invalid_check_timeout_falls_back_to_the_profile(tmp_path):
    for bad in (0, -5, "soon", None, True):
        prof = _profile([
            {"name": "ok", "command": _OK, "required": True, "timeout_seconds": bad},
        ])
        assert run_profile(prof, tmp_path).verification == "passed"


# --- changed-code scope ------------------------------------------------------

# Writes its arguments, one per line, to args.txt in its working directory and
# appends a line to runs.txt, so a test can read what a check was run with.
_RECORD = (
    "python3 -c \"import sys, pathlib; "
    "pathlib.Path('args.txt').write_text('\\n'.join(sys.argv[1:])); "
    "f = open('runs.txt', 'a'); f.write('run\\n')\""
)


def _args(directory):
    return (directory / "args.txt").read_text().splitlines()


def _touch(root, *paths):
    for rel in paths:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")


@pytest.fixture
def no_go_list(monkeypatch):
    """`go list` cannot say which folders build: every folder is kept."""
    monkeypatch.setattr(run_profile_module, "_go_buildable_dirs", lambda *a, **k: None)


def test_packages_placeholder_becomes_the_changed_go_packages(tmp_path, no_go_list):
    _touch(tmp_path, "a/x.go", "a/y.go", "b/c/z.go", "main.go", "docs/readme.md")
    prof = _profile([
        {"name": "tests", "command": f"{_RECORD} {{packages}}", "required": True,
         "scope": "changed"},
    ])
    result = run_profile(
        prof, tmp_path, ["a/x.go", "a/y.go", "b/c/z.go", "main.go", "docs/readme.md"]
    )
    assert result.verification == "passed"
    assert _args(tmp_path) == ["./a", "./b/c", "."]


def test_packages_skip_folders_the_go_tool_ignores(tmp_path, no_go_list):
    _touch(tmp_path, "a/x.go", "a/testdata/t.go", "vendor/v/v.go", "_tools/t.go", ".hidden/h.go")
    prof = _profile([
        {"name": "tests", "command": f"{_RECORD} {{packages}}", "required": True,
         "scope": "changed"},
    ])
    run_profile(prof, tmp_path, [
        "a/x.go", "a/testdata/t.go", "vendor/v/v.go", "_tools/t.go", ".hidden/h.go",
    ])
    assert _args(tmp_path) == ["./a"]


def test_file_in_an_ignored_folder_reaches_the_package_above_it(tmp_path, no_go_list):
    # The folder is never a package, but the package above it can embed it
    # (`//go:embed _assets/data.txt`, `all:` for dot and underscore names).
    _touch(tmp_path, "main.go", "_assets/data.txt", "pkg/p.go", "pkg/.golden/out.txt",
           "pkg/_gen/deep/g.go")
    prof = _profile([
        {"name": "tests", "command": f"{_RECORD} {{packages}}", "required": True,
         "scope": "changed"},
    ])
    run_profile(prof, tmp_path, ["_assets/data.txt", "pkg/.golden/out.txt", "pkg/_gen/deep/g.go"])
    assert _args(tmp_path) == [".", "./pkg"]


def test_packages_drop_a_folder_whose_go_files_were_all_deleted(tmp_path, no_go_list):
    _touch(tmp_path, "a/x.go")
    prof = _profile([
        {"name": "tests", "command": f"{_RECORD} {{packages}}", "required": True,
         "scope": "changed"},
    ])
    run_profile(prof, tmp_path, ["a/x.go", "gone/deleted.go"])
    assert _args(tmp_path) == ["./a"]


def test_packages_drop_folders_the_default_build_has_no_go_files_in(tmp_path, monkeypatch):
    # A folder built only under another tag or target: `go test` would fail on
    # it with "build constraints exclude all Go files".
    _touch(tmp_path, "a/x.go", "wasm/guest/g.go")
    monkeypatch.setattr(
        run_profile_module, "_go_buildable_dirs",
        lambda cwd, directories, timeout: {(cwd / "a").resolve()},
    )
    prof = _profile([
        {"name": "tests", "command": f"{_RECORD} {{packages}}", "required": True,
         "scope": "changed"},
    ])
    run_profile(prof, tmp_path, ["a/x.go", "wasm/guest/g.go"])
    assert _args(tmp_path) == ["./a"]


def test_no_changed_package_skips_the_check_instead_of_passing_it(tmp_path, no_go_list):
    prof = _profile([
        {"name": "tests", "command": f"{_RECORD} {{packages}}", "required": True,
         "scope": "changed"},
    ])
    result = run_profile(prof, tmp_path, ["migrations/1_x/up.sql"])
    assert result.checks[0].status == "skipped"
    assert result.checks[0].reason_code == "no_changed_files"
    assert not (tmp_path / "args.txt").exists()
    # Nothing ran, so nothing was verified.
    assert result.verification == "skipped"
    assert result.failed_required == []
    assert "ad hoc" in result.reason
    assert result.to_details()["reason"] == result.reason


def test_files_placeholder_becomes_the_changed_files_with_the_extensions(tmp_path):
    _touch(tmp_path, "src/a.ts", "src/b.tsx", "src/c.css", "README.md")
    prof = _profile([
        {"name": "lint", "command": f"{_RECORD} --flag {{files}}", "required": True,
         "scope": "changed", "extensions": [".ts", ".tsx"]},
    ])
    result = run_profile(prof, tmp_path, ["src/a.ts", "src/b.tsx", "src/c.css", "README.md"])
    assert result.verification == "passed"
    assert _args(tmp_path) == ["--flag", "src/a.ts", "src/b.tsx"]


def test_files_placeholder_stays_inside_the_checks_paths(tmp_path):
    # `eslint src` never linted examples/: the narrowed check must not either.
    _touch(tmp_path, "src/a.js", "src/deep/b.js", "srcs/c.js", "examples/demo.js", "one.js")
    prof = _profile([
        {"name": "lint", "command": f"{_RECORD} {{files}}", "required": True,
         "scope": "changed", "paths": ["./src/", "one.js"]},
    ])
    result = run_profile(
        prof, tmp_path, ["src/a.js", "src/deep/b.js", "srcs/c.js", "examples/demo.js", "one.js"]
    )
    assert result.verification == "passed"
    assert _args(tmp_path) == ["src/a.js", "src/deep/b.js", "one.js"]


def test_only_files_outside_the_checks_paths_skips_it(tmp_path):
    _touch(tmp_path, "src/a.js", "examples/demo.js")
    prof = _profile([
        {"name": "lint", "command": f"{_RECORD} {{files}}", "required": True,
         "scope": "changed", "paths": ["src"]},
    ])
    result = run_profile(prof, tmp_path, ["examples/demo.js"])
    assert result.checks[0].status == "skipped"


def test_files_placeholder_leaves_out_deleted_files(tmp_path):
    _touch(tmp_path, "src/a.ts")
    prof = _profile([
        {"name": "lint", "command": f"{_RECORD} {{files}}", "required": True, "scope": "changed"},
    ])
    run_profile(prof, tmp_path, ["src/a.ts", "src/deleted.ts"])
    assert _args(tmp_path) == ["src/a.ts"]


def test_a_file_named_like_an_option_is_passed_as_a_path(tmp_path):
    _touch(tmp_path, "--fix", "a.ts")
    prof = _profile([
        {"name": "lint", "command": f"{_RECORD} {{files}}", "required": True, "scope": "changed"},
    ])
    run_profile(prof, tmp_path, ["--fix", "a.ts"])
    assert _args(tmp_path) == ["./--fix", "a.ts"]


def test_only_deleted_files_skip_a_files_check(tmp_path):
    prof = _profile([
        {"name": "lint", "command": f"{_RECORD} {{files}}", "required": True, "scope": "changed"},
    ])
    result = run_profile(prof, tmp_path, ["src/deleted.ts"])
    assert result.checks[0].status == "skipped"


def test_many_changed_files_run_in_batches(tmp_path, monkeypatch):
    monkeypatch.setattr(run_profile_module, "_FILES_PER_RUN", 2)
    names = [f"f{i}.py" for i in range(5)]
    _touch(tmp_path, *names)
    prof = _profile([
        {"name": "lint", "command": f"{_RECORD} {{files}}", "required": True, "scope": "changed"},
    ])
    result = run_profile(prof, tmp_path, names)
    assert result.verification == "passed"
    assert (tmp_path / "runs.txt").read_text().count("run") == 3
    assert _args(tmp_path) == ["f4.py"]  # the last batch


def test_a_failing_batch_fails_the_check(tmp_path, monkeypatch):
    monkeypatch.setattr(run_profile_module, "_FILES_PER_RUN", 1)
    _touch(tmp_path, "a.py", "b.py")
    prof = _profile([
        {"name": "lint", "command": f"{_FAIL} {{files}}", "required": True, "scope": "changed"},
    ])
    result = run_profile(prof, tmp_path, ["a.py", "b.py"])
    assert result.verification == "failed"
    assert result.failed_required == ["lint"]


def test_check_without_a_placeholder_runs_whole_when_its_project_changed(tmp_path):
    _touch(tmp_path, "gui/src/App.tsx", "api/main.py")
    prof = _profile([
        {"name": "gui", "command": _RECORD, "required": True, "working_directory": "gui",
         "scope": "changed"},
        {"name": "api", "command": _RECORD, "required": True, "working_directory": "api",
         "scope": "changed"},
    ])
    result = run_profile(prof, tmp_path, ["gui/src/App.tsx"])
    assert [c.status for c in result.checks] == ["passed", "skipped"]
    assert result.verification == "passed"  # one check ran and passed
    assert (tmp_path / "gui" / "args.txt").exists()
    assert not (tmp_path / "api" / "args.txt").exists()


def test_a_nested_projects_file_does_not_start_the_root_check(tmp_path, no_go_list):
    # The root's `go test ./...` never visits a nested module, so a change in
    # one is that module's to verify.
    _touch(tmp_path, "pkg/a.go", "tools/gen/main.go", "tools/gen/internal/x.go")
    prof = _profile([
        {"name": "root", "command": f"{_RECORD} {{packages}}", "required": True,
         "scope": "changed"},
        {"name": "gen", "command": f"{_RECORD} {{packages}}", "required": True,
         "working_directory": "tools/gen", "scope": "changed"},
    ])
    result = run_profile(prof, tmp_path, ["tools/gen/main.go", "tools/gen/internal/x.go"])
    assert [c.status for c in result.checks] == ["skipped", "passed"]
    assert _args(tmp_path / "tools" / "gen") == [".", "./internal"]


def test_files_outside_every_check_directory_belong_to_no_check(tmp_path):
    _touch(tmp_path, "README.md", "gui/a.ts")
    prof = _profile([
        {"name": "gui", "command": _RECORD, "required": True, "working_directory": "gui",
         "scope": "changed"},
    ])
    result = run_profile(prof, tmp_path, ["README.md"])
    assert result.checks[0].status == "skipped"


def test_profile_level_scope_applies_to_every_check(tmp_path):
    prof = _profile([{"name": "tests", "command": _RECORD, "required": True}])
    prof["scope"] = "changed"
    assert run_profile(prof, tmp_path, []).verification == "skipped"
    assert run_profile(prof, tmp_path, ["a.py"]).verification == "passed"


def test_unscoped_check_runs_whatever_changed(tmp_path):
    prof = _profile([
        {"name": "scoped", "command": _RECORD, "required": True, "scope": "changed"},
        {"name": "always", "command": _OK, "required": True},
    ])
    result = run_profile(prof, tmp_path, [])
    assert [c.status for c in result.checks] == ["skipped", "passed"]
    assert result.verification == "passed"


def test_unknown_changes_run_the_changed_checks_on_everything(tmp_path):
    # No base to compare with: running everything is the safe reading, and
    # the result says so.
    prof = _profile([
        {"name": "tests", "command": f"{_RECORD} {{packages}}", "required": True,
         "scope": "changed"},
    ])
    result = run_profile(prof, tmp_path, None)
    assert result.verification == "passed"
    assert _args(tmp_path) == ["./..."]
    assert "changed files unknown" in result.reason

    lint = _profile([
        {"name": "lint", "command": f"{_RECORD} {{files}}", "required": True, "scope": "changed"},
    ])
    run_profile(lint, tmp_path, None)
    assert _args(tmp_path) == ["."]


def test_a_failed_check_is_still_a_failure_beside_skipped_ones(tmp_path):
    _touch(tmp_path, "a.py")
    prof = _profile([
        {"name": "bad", "command": _FAIL, "required": True, "scope": "changed"},
        {"name": "other", "command": _OK, "required": True, "working_directory": "other",
         "scope": "changed"},
    ])
    result = run_profile(prof, tmp_path, ["a.py"])
    assert result.verification == "failed"
    assert result.failed_required == ["bad"]


# --- which files changed -----------------------------------------------------

def _git(root, *args):
    subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
        cwd=root, check=True, capture_output=True,
    )


def _pr_repo(tmp_path):
    """A repo on a branch with one commit past ``base``, plus uncommitted work."""
    _git(tmp_path, "init", "-q", "-b", "main")
    _touch(tmp_path, "kept.py", "edited.py")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    _git(tmp_path, "branch", "base")
    _git(tmp_path, "checkout", "-q", "-b", "feature")
    _touch(tmp_path, "committed.py")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "work")
    (tmp_path / "edited.py").write_text("changed")  # the fix, not committed yet
    _touch(tmp_path, "new/untracked.py")
    return tmp_path


def test_changed_files_cover_the_branch_and_the_uncommitted_fix(tmp_path):
    repo = _pr_repo(tmp_path)
    assert sorted(resolve_changed_files(repo, "base")) == [
        "committed.py", "edited.py", "new/untracked.py",
    ]


def test_changed_files_ignore_what_the_base_gained_since(tmp_path):
    repo = _pr_repo(tmp_path)
    _git(repo, "stash", "-q", "--include-untracked")
    _git(repo, "checkout", "-q", "base")
    _touch(repo, "on_base_only.py")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base moved")
    _git(repo, "checkout", "-q", "feature")
    assert resolve_changed_files(repo, "base") == ["committed.py"]


def test_changed_files_unknown_without_a_resolvable_base(tmp_path):
    repo = _pr_repo(tmp_path)
    assert resolve_changed_files(repo, "no-such-ref") is None
    assert resolve_changed_files(tmp_path / "not-a-repo", "base") is None


def test_changed_files_do_not_ask_gh_when_a_base_is_given(tmp_path, monkeypatch):
    repo = _pr_repo(tmp_path)

    def boom(*a, **k):
        raise AssertionError("gh must not be asked when --base is given")

    monkeypatch.setattr(run_profile_module, "_pr_base_ref", boom)
    assert "committed.py" in resolve_changed_files(repo, "base")


def test_changed_files_fall_back_from_the_pr_base_to_the_default_branch(tmp_path, monkeypatch):
    repo = _pr_repo(tmp_path)
    # gh names a base that was never fetched; origin/HEAD still resolves.
    monkeypatch.setattr(run_profile_module, "_pr_base_ref", lambda root: "origin/release")
    _git(repo, "update-ref", "refs/remotes/origin/main", "base")
    _git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    assert "committed.py" in resolve_changed_files(repo)


# --- CLI ----------------------------------------------------------------------

def test_cli_runs_changed_checks_against_the_given_base(tmp_path, monkeypatch, capsys):
    import judge

    monkeypatch.setenv("GGRL_STATE_DIR", str(tmp_path / "state"))
    (tmp_path / "repo").mkdir()
    repo = _pr_repo(tmp_path / "repo")
    judge.save_profile("o/r", source="confirmed", checks=[
        {"name": "lint", "command": f"{_RECORD} {{files}}", "required": True,
         "scope": "changed", "extensions": [".py"]},
    ])
    rc = main(["run_profile.py", "o/r", str(repo), "--base", "base"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["verification"] == "passed"
    assert sorted(_args(repo)) == ["committed.py", "edited.py", "new/untracked.py"]


def test_cli_exits_zero_when_no_check_applies(tmp_path, monkeypatch, capsys):
    import judge

    monkeypatch.setenv("GGRL_STATE_DIR", str(tmp_path / "state"))
    (tmp_path / "repo").mkdir()
    repo = _pr_repo(tmp_path / "repo")
    judge.save_profile("o/r", source="confirmed", checks=[
        {"name": "go", "command": f"{_RECORD} {{files}}", "required": True,
         "scope": "changed", "extensions": [".go"]},
    ])
    rc = main(["run_profile.py", "o/r", str(repo), "--base", "base"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["verification"] == "skipped"
    assert "no saved check applies" in out["reason"]


def test_cli_does_not_look_for_changes_when_no_check_is_scoped(tmp_path, monkeypatch, capsys):
    import judge

    monkeypatch.setenv("GGRL_STATE_DIR", str(tmp_path / "state"))

    def boom(*a, **k):
        raise AssertionError("an unscoped profile needs no changed files")

    monkeypatch.setattr(run_profile_module, "resolve_changed_files", boom)
    judge.save_profile("o/r", source="confirmed",
                       checks=[{"name": "ok", "command": _OK, "required": True}])
    assert main(["run_profile.py", "o/r", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out)["verification"] == "passed"


def test_cli_base_flag_needs_a_value(tmp_path, capsys):
    assert main(["run_profile.py", "o/r", str(tmp_path), "--base"]) == 2
    assert "usage" in capsys.readouterr().err


# --- review follow-ups ----------------------------------------------------------

def test_a_file_moved_between_packages_changes_both(tmp_path):
    # With rename detection git lists only the new path, and the package the
    # file left, which may no longer build, would not be checked.
    _git(tmp_path, "init", "-q", "-b", "main")
    body = "package a\n\n" + "".join(f"func F{i}() {{}}\n" for i in range(20))
    _touch(tmp_path, "b/keep.go")
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "move.go").write_text(body)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    _git(tmp_path, "branch", "base")
    _git(tmp_path, "mv", "a/move.go", "b/move.go")
    _git(tmp_path, "commit", "-q", "-m", "move")
    assert sorted(resolve_changed_files(tmp_path, "base")) == ["a/move.go", "b/move.go"]


def test_buildable_folders_include_cgo_only_packages(tmp_path, monkeypatch):
    # `go list` puts a file that imports "C" in CgoFiles, not GoFiles.
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, stdout=str(tmp_path / "a") + "\n", stderr="")

    monkeypatch.setattr(run_profile_module.subprocess, "run", fake_run)
    dirs = run_profile_module._go_buildable_dirs(tmp_path, ["./a"], 30)
    assert dirs == {(tmp_path / "a").resolve()}
    template = seen["argv"][seen["argv"].index("-f") + 1]
    assert ".CgoFiles" in template and ".GoFiles" in template and ".TestGoFiles" in template
    # Only "every file is excluded by a build constraint" drops a folder. A
    # file with a malformed constraint is in InvalidGoFiles or in no list:
    # its package stays, so the check fails on it instead of skipping it.
    assert ".InvalidGoFiles" in template and "(not .IgnoredGoFiles)" in template


@pytest.mark.skipif(shutil.which("go") is None, reason="needs the go toolchain")
def test_go_list_keeps_an_invalid_package_and_drops_an_excluded_one(tmp_path):
    files = {
        "go.mod": "module x\ngo 1.21\n",
        "x.go": "package x\n",
        "bad/b.go": "//go:build (\n\npackage bad\n",
        "tagged/t.go": "//go:build wasm\n\npackage tagged\n",
        "mixed/b.go": "//go:build (\n\npackage mixed\n",
        "mixed/t.go": "//go:build wasm\n\npackage mixed\n",
        "under/_skip.go": "package under\n",
    }
    for rel, content in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(content)
    packages = run_profile_module._go_package_dirs(
        tmp_path, ["x.go", "bad/b.go", "tagged/t.go", "mixed/b.go", "under/_skip.go"], 60
    )
    # under/_skip.go is not a Go file of any package: it belongs to the root.
    assert packages == [".", "./bad", "./mixed"]


def test_a_changed_module_file_reaches_every_package(tmp_path, no_go_list):
    _touch(tmp_path, "go.mod", "go.sum", "a/x.go")
    prof = _profile([
        {"name": "tests", "command": f"{_RECORD} {{packages}}", "required": True,
         "scope": "changed"},
    ])
    assert run_profile(prof, tmp_path, ["go.sum"]).verification == "passed"
    assert _args(tmp_path) == ["./..."]


def test_a_changed_package_input_that_is_not_go_source_runs_its_package(tmp_path, no_go_list):
    # An embedded asset, a testdata fixture, a SQL file read at init: none is
    # a .go file, each changes what its package builds or tests.
    _touch(tmp_path, "web/server.go", "web/static/banner.txt", "parse/parse.go",
           "parse/testdata/src/case/case.go", "parse/testdata/in.json")
    prof = _profile([
        {"name": "tests", "command": f"{_RECORD} {{packages}}", "required": True,
         "scope": "changed"},
    ])
    run_profile(prof, tmp_path, [
        "web/static/banner.txt", "parse/testdata/in.json", "parse/testdata/src/case/case.go",
    ])
    assert _args(tmp_path) == ["./web", "./parse"]


def test_a_deleted_package_input_still_runs_its_package(tmp_path, no_go_list):
    _touch(tmp_path, "web/server.go")
    prof = _profile([
        {"name": "tests", "command": f"{_RECORD} {{packages}}", "required": True,
         "scope": "changed"},
    ])
    run_profile(prof, tmp_path, ["web/static/banner.txt"])  # deleted: //go:embed now fails
    assert _args(tmp_path) == ["./web"]


def test_a_file_with_no_go_package_above_it_starts_no_go_check(tmp_path, no_go_list):
    _touch(tmp_path, "cmd/tool/main.go", "db/migrations/1_x/up.sql")
    prof = _profile([
        {"name": "tests", "command": f"{_RECORD} {{packages}}", "required": True,
         "scope": "changed"},
    ])
    result = run_profile(prof, tmp_path, ["db/migrations/1_x/up.sql"])
    assert result.checks[0].status == "skipped"


def test_overflowing_check_timeout_falls_back_to_the_profile(tmp_path):
    prof = _profile([
        {"name": "ok", "command": _OK, "required": True, "timeout_seconds": float("inf")},
    ])
    assert run_profile(prof, tmp_path).verification == "passed"


def test_batches_share_the_checks_timeout(tmp_path, monkeypatch):
    # Three batches of 0.8 s under a 1 s limit: the second one is cut off, and
    # the check does not run for three times its timeout.
    monkeypatch.setattr(run_profile_module, "_FILES_PER_RUN", 1)
    _touch(tmp_path, "a.py", "b.py", "c.py")
    slow = 'python3 -c "import time; time.sleep(0.8)"'
    prof = _profile([
        {"name": "lint", "command": f"{slow} {{files}}", "required": True, "scope": "changed",
         "timeout_seconds": 1},
    ])
    result = run_profile(prof, tmp_path, ["a.py", "b.py", "c.py"])
    assert result.checks[0].status == "timeout"
    assert result.verification == "failed"
    assert result.checks[0].duration_s < 1.9

