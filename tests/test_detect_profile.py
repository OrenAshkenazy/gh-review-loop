from __future__ import annotations

import json

import subprocess

import pytest

from detect_profile import (
    build_presets,
    detect,
    discover_ci_suggestions,
    discover_git_tree_checks,
    discover_projects,
    main,
    parse_justfile_recipes,
)


def _names(result):
    return [c["name"] for c in result["candidate_checks"]]


def _labels(presets):
    return [p["label"] for p in presets]


def test_python_pyproject_with_optional_tools(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        "[project]\ndependencies = ['ruff', 'mypy']\n"
    )
    (tmp_path / "tests").mkdir()
    result = detect(tmp_path)
    assert result["stack"] == "python"
    assert result["confidence"] == "high"
    assert "pyproject.toml" in result["reasons"]
    assert _names(result) == ["tests", "lint", "typecheck"]
    tests_check = result["candidate_checks"][0]
    assert tests_check["command"] == "pytest"
    assert tests_check["required"] is True
    assert result["candidate_checks"][2]["required"] is False  # typecheck optional


def test_python_without_optional_tools_only_pytest(tmp_path):
    (tmp_path / "setup.py").write_text("from setuptools import setup\n")
    result = detect(tmp_path)
    assert result["stack"] == "python"
    assert _names(result) == ["tests"]


def test_node_only_emits_existing_scripts(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({
        "scripts": {"test": "jest", "lint": "eslint ."}
    }))
    result = detect(tmp_path)
    assert result["stack"] == "node"
    assert _names(result) == ["tests", "lint"]  # no typecheck script -> absent
    assert result["candidate_checks"][0]["command"] == "npm test"
    assert result["candidate_checks"][1]["command"] == "npm run lint"


def test_rust_cargo(tmp_path):
    (tmp_path / "Cargo.toml").write_text("[package]\nname='x'\n")
    result = detect(tmp_path)
    assert result["stack"] == "rust"
    assert result["candidate_checks"][0]["command"] == "cargo test"
    assert result["candidate_checks"][1]["required"] is False  # clippy optional


def test_go_mod(tmp_path):
    (tmp_path / "go.mod").write_text("module x\n")
    result = detect(tmp_path)
    assert result["stack"] == "go"
    assert result["candidate_checks"][0]["command"] == "go test ./..."


def test_unknown_stack_low_confidence_no_checks(tmp_path):
    (tmp_path / "README.md").write_text("# hi\n")
    result = detect(tmp_path)
    assert result["stack"] == "unknown"
    assert result["confidence"] == "low"
    assert result["candidate_checks"] == []


def test_node_malformed_package_json_is_safe(tmp_path):
    (tmp_path / "package.json").write_text("{ this is not valid json")
    result = detect(tmp_path)
    assert result["stack"] == "node"
    assert result["candidate_checks"] == []


def test_node_non_dict_scripts_is_safe(tmp_path):
    # A hand-edited package.json where "scripts" is not an object must not
    # crash the `script_key in scripts` membership check with a TypeError.
    (tmp_path / "package.json").write_text(json.dumps({"scripts": 5}))
    result = detect(tmp_path)
    assert result["stack"] == "node"
    assert result["candidate_checks"] == []


def test_python_pyproject_invalid_utf8_is_safe(tmp_path):
    # Invalid UTF-8 bytes -> read_text(encoding="utf-8") would raise
    # UnicodeDecodeError (a ValueError subclass, not OSError). Must degrade,
    # not crash. errors="replace" makes the read succeed; the garbage bytes
    # carry no tool names, so only the base "tests" check remains.
    (tmp_path / "pyproject.toml").write_bytes(b"\xff\xfe\x80\x81\x82 binary junk")
    result = detect(tmp_path)
    assert result["stack"] == "python"
    assert _names(result) == ["tests"]


def test_node_package_json_invalid_utf8_is_safe(tmp_path):
    (tmp_path / "package.json").write_bytes(b"\xff\xfe not utf8")
    result = detect(tmp_path)
    assert result["stack"] == "node"
    assert result["candidate_checks"] == []


def test_python_ruff_substring_does_not_false_positive(tmp_path):
    # "gruff" contains "ruff" but is not the ruff tool; word-boundary match
    # must not add a lint check.
    (tmp_path / "pyproject.toml").write_text(
        '[tool.poetry.dependencies]\ngruff = "^1.0"\n'
    )
    assert "lint" not in _names(detect(tmp_path))


def test_python_ruff_word_is_detected(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        "[tool.ruff]\nline-length = 88\n"
    )
    assert "lint" in _names(detect(tmp_path))


def test_strong_marker_beats_bare_tests_dir(tmp_path):
    # A node repo that also has a tests/ dir must detect as node, not python:
    # tests/ is a weak signal common to many languages (Gemini review #30).
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test": "jest"}}))
    (tmp_path / "tests").mkdir()
    result = detect(tmp_path)
    assert result["stack"] == "node"


def test_bare_tests_dir_falls_back_to_python(tmp_path):
    # With no strong marker, a tests/ dir still falls back to python.
    (tmp_path / "tests").mkdir()
    result = detect(tmp_path)
    assert result["stack"] == "python"
    assert result["confidence"] == "medium"


def test_directory_named_like_marker_is_ignored(tmp_path):
    # A *directory* named pyproject.toml must not be treated as the file marker
    # (would crash read_text with IsADirectoryError) nor classify as python.
    (tmp_path / "pyproject.toml").mkdir()
    result = detect(tmp_path)
    assert result["stack"] == "unknown"


def test_directory_named_package_json_is_not_node(tmp_path):
    (tmp_path / "package.json").mkdir()
    result = detect(tmp_path)
    assert result["stack"] == "unknown"


def test_python_read_error_degrades_without_crash(tmp_path, monkeypatch):
    # is_file() True but read_text raises OSError (permissions/broken symlink):
    # detection must not crash; it degrades to the base pytest check.
    (tmp_path / "pyproject.toml").write_text("[project]\ndependencies=['ruff']\n")
    import detect_profile

    def boom(*a, **k):
        raise OSError("permission denied")

    monkeypatch.setattr(detect_profile.Path, "read_text", boom)
    result = detect(tmp_path)
    assert result["stack"] == "python"
    assert _names(result) == ["tests"]  # ruff/mypy skipped: read failed safely


def test_build_presets_empty_candidates_returns_no_menu():
    assert build_presets([]) == []


def test_build_presets_single_check_has_no_narrower_option():
    candidates = [{"name": "tests", "command": "cargo test", "required": True}]
    presets = build_presets(candidates)
    assert _labels(presets) == [
        "All detected — cargo test",
        "Skip — use ad-hoc verification",
        "Customize manually",
    ]


def test_build_presets_multi_check_with_tests_offers_tests_only():
    candidates = [
        {"name": "tests", "command": "pytest", "required": True},
        {"name": "lint", "command": "ruff check .", "required": True},
    ]
    presets = build_presets(candidates)
    assert _labels(presets) == [
        "All detected — pytest + ruff check .",
        "Tests only — pytest",
        "Skip — use ad-hoc verification",
        "Customize manually",
    ]


def test_build_presets_multi_check_without_tests_offers_first_check_only():
    candidates = [
        {"name": "lint", "command": "npm run lint", "required": True},
        {"name": "typecheck", "command": "npm run typecheck", "required": False},
    ]
    presets = build_presets(candidates)
    assert _labels(presets) == [
        "All detected — npm run lint + npm run typecheck",
        "First check only — npm run lint",
        "Skip — use ad-hoc verification",
        "Customize manually",
    ]


def test_build_presets_forces_required_true_on_all_gating_checks():
    candidates = [
        {"name": "tests", "command": "pytest", "required": True},
        {"name": "typecheck", "command": "mypy .", "required": False},
    ]
    presets = build_presets(candidates)
    all_detected = presets[0]
    assert all_detected["source"] == "confirmed"
    assert all(c["required"] is True for c in all_detected["checks"])


def test_build_presets_sources_and_customize_flag():
    candidates = [
        {"name": "tests", "command": "pytest", "required": True},
        {"name": "lint", "command": "ruff check .", "required": True},
    ]
    by_label = {p["label"]: p for p in build_presets(candidates)}
    assert by_label["All detected — pytest + ruff check ."]["source"] == "confirmed"
    assert by_label["Tests only — pytest"]["source"] == "customized"
    skip = by_label["Skip — use ad-hoc verification"]
    assert skip["source"] == "skipped" and skip["checks"] == []
    customize = by_label["Customize manually"]
    assert customize["customize"] is True and customize["source"] is None


def test_main_output_includes_presets_key(tmp_path, capsys):
    (tmp_path / "pyproject.toml").write_text(
        "[project]\ndependencies = ['ruff']\n"
    )
    (tmp_path / "tests").mkdir()
    rc = main(["detect_profile.py", str(tmp_path)])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["stack"] == "python"
    assert payload["candidate_checks"]
    assert [p["label"] for p in payload["presets"]] == [
        "All detected — pytest + ruff check .",
        "Tests only — pytest",
        "Skip — use ad-hoc verification",
        "Customize manually",
    ]


def test_build_presets_preserves_working_directory():
    candidates = [
        {"name": "backend", "command": "pytest",
         "working_directory": "test-backend", "required": True},
        {"name": "client", "command": "npm test",
         "working_directory": "familia-ai/client", "required": True},
    ]
    presets = build_presets(candidates)
    all_detected = presets[0]
    assert all_detected["source"] == "confirmed"
    cwds = {c["name"]: c.get("working_directory") for c in all_detected["checks"]}
    assert cwds == {"backend": "test-backend", "client": "familia-ai/client"}
    # every persisted check is still forced required
    assert all(c["required"] is True for c in all_detected["checks"])


def _write_justfile(tmp_path, body, name="justfile"):
    (tmp_path / name).write_text(body)


def test_justfile_emits_matching_runnable_recipes(tmp_path):
    _write_justfile(tmp_path, (
        "build:\n\tcargo build\n\n"
        "test-backend:\n\tcd test-backend && pytest\n\n"
        "test-client:\n\tcd client && npm test\n\n"
        "lint:\n\truff check .\n\n"
        "deploy:\n\t./deploy.sh\n"
    ))
    checks = parse_justfile_recipes(tmp_path)
    names = [c["name"] for c in checks]
    assert names == ["test-backend", "test-client", "lint"]
    assert all(c["command"] == f"just {c['name']}" for c in checks)
    assert all(c["working_directory"] == "." for c in checks)
    assert all(c["required"] is True for c in checks)


def test_justfile_parameter_guard(tmp_path):
    _write_justfile(tmp_path, (
        "test:\n\tpytest\n\n"                  # no params -> emit
        'test-default target="all":\n\tpytest {{target}}\n\n'  # default -> emit
        "test-target target:\n\tpytest {{target}}\n\n"          # required -> skip
        "test-many +paths:\n\tpytest {{paths}}\n\n"             # +variadic -> skip
        "test-opt *paths:\n\tpytest {{paths}}\n"                # *variadic -> emit
    ))
    names = [c["name"] for c in parse_justfile_recipes(tmp_path)]
    assert names == ["test", "test-default", "test-opt"]


def test_justfile_ignores_assignments_and_comments(tmp_path):
    _write_justfile(tmp_path, (
        "# test: this is a comment, not a recipe\n"
        'export TEST_VAR := "x"\n'
        "checkpoint:\n\techo not-a-check\n"   # name doesn't match 'check' exactly
        "check:\n\tcargo check\n"
    ))
    names = [c["name"] for c in parse_justfile_recipes(tmp_path)]
    assert names == ["check"]


def test_justfile_filename_variants(tmp_path):
    _write_justfile(tmp_path, "test:\n\tpytest\n", name="Justfile")
    assert [c["name"] for c in parse_justfile_recipes(tmp_path)] == ["test"]


def test_no_justfile_returns_empty(tmp_path):
    assert parse_justfile_recipes(tmp_path) == []


def _git_repo(tmp_path, files):
    """A git repo holding ``files``: a list of paths, or a path -> content mapping."""
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    contents = files if isinstance(files, dict) else dict.fromkeys(files, "x")
    for rel, content in contents.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    return tmp_path


_JEST_PACKAGE = json.dumps({"scripts": {"test": "jest"}})


def test_git_tree_maps_test_dirs_to_nearest_marker(tmp_path):
    _git_repo(tmp_path, {
        "familia-ai/client/package.json": _JEST_PACKAGE,
        "familia-ai/client/tests/test_app.js": "x",
        "familia-ai/scraper-svc/package.json": _JEST_PACKAGE,
        "familia-ai/scraper-svc/src/__tests__/scrape.test.js": "x",
        "test-backend/pyproject.toml": "x",
        "test-backend/tests/test_api.py": "x",
    })
    checks = discover_git_tree_checks(tmp_path)
    by_cwd = {c["working_directory"]: c for c in checks}
    assert by_cwd["familia-ai/client"]["command"] == "npm test"
    assert by_cwd["familia-ai/scraper-svc"]["command"] == "npm test"
    assert by_cwd["test-backend"]["command"] == "pytest"
    assert all(c["required"] is True for c in checks)


def test_git_tree_dedups_one_check_per_marker_dir(tmp_path):
    _git_repo(tmp_path, [
        "svc/pyproject.toml",
        "svc/tests/test_a.py",
        "svc/spec/test_b.py",  # second test dir under the same marker
    ])
    checks = discover_git_tree_checks(tmp_path)
    cwds = [c["working_directory"] for c in checks]
    assert cwds == ["svc"]


def test_git_tree_skips_test_dir_without_marker(tmp_path):
    _git_repo(tmp_path, [
        "orphan/tests/test_x.py",  # no package marker anywhere up-tree
    ])
    assert discover_git_tree_checks(tmp_path) == []


def test_git_tree_empty_outside_git_repo(tmp_path):
    # no `git init` -> ls-files fails -> empty
    (tmp_path / "tests").mkdir()
    assert discover_git_tree_checks(tmp_path) == []


def test_detect_prefers_justfile_over_git_tree(tmp_path):
    _git_repo(tmp_path, [
        "svc/pyproject.toml",
        "svc/tests/test_a.py",
    ])
    (tmp_path / "justfile").write_text("test:\n\tpytest\n")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    result = detect(tmp_path)
    assert result["stack"] == "justfile"
    assert [c["name"] for c in result["candidate_checks"]] == ["test"]
    assert result["candidate_checks"][0]["command"] == "just test"


def test_detect_uses_git_tree_when_no_matching_recipes(tmp_path):
    _git_repo(tmp_path, [
        "svc/pyproject.toml",
        "svc/tests/test_a.py",
    ])
    # justfile present but its only recipe doesn't match a verify pattern
    (tmp_path / "justfile").write_text("build:\n\tcargo build\n")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    result = detect(tmp_path)
    assert result["stack"] == "monorepo"
    assert [c["working_directory"] for c in result["candidate_checks"]] == ["svc"]
    assert result["candidate_checks"][0]["command"] == "pytest"


def test_detect_falls_back_to_root_marker(tmp_path):
    # not a git repo, no justfile -> existing root single-stack detection
    (tmp_path / "pyproject.toml").write_text("[project]\ndependencies = ['ruff']\n")
    result = detect(tmp_path)
    assert result["stack"] == "python"
    assert [c["name"] for c in result["candidate_checks"]] == ["tests", "lint"]


# --- uv / poetry / nox runner detection -------------------------------------

def test_python_uv_lock_uses_uv_run_pytest(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[project]\n")
    (tmp_path / "uv.lock").write_text("")
    result = detect(tmp_path)
    assert result["candidate_checks"][0]["command"] == "uv run pytest"
    assert "uv.lock" in result["reasons"]


def test_python_poetry_lock_uses_poetry_run_pytest(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[project]\n")
    (tmp_path / "poetry.lock").write_text("")
    result = detect(tmp_path)
    assert result["candidate_checks"][0]["command"] == "poetry run pytest"
    assert "poetry.lock" in result["reasons"]


def test_python_noxfile_uses_nox_over_uv(tmp_path):
    # nox takes precedence even when uv.lock is present.
    (tmp_path / "pyproject.toml").write_text("[project]\n")
    (tmp_path / "uv.lock").write_text("")
    (tmp_path / "noxfile.py").write_text("")
    result = detect(tmp_path)
    assert result["candidate_checks"][0]["command"] == "nox"
    assert "noxfile.py" in result["reasons"]


def test_python_noxfile_uses_nox_over_poetry(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[project]\n")
    (tmp_path / "poetry.lock").write_text("")
    (tmp_path / "noxfile.py").write_text("")
    result = detect(tmp_path)
    assert result["candidate_checks"][0]["command"] == "nox"


def test_python_no_lock_file_uses_plain_pytest(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[project]\n")
    result = detect(tmp_path)
    assert result["candidate_checks"][0]["command"] == "pytest"
    assert "uv.lock" not in result["reasons"]
    assert "poetry.lock" not in result["reasons"]


def test_python_uv_lock_is_not_directory(tmp_path):
    # A directory named uv.lock must not trigger uv detection.
    (tmp_path / "pyproject.toml").write_text("[project]\n")
    (tmp_path / "uv.lock").mkdir()
    result = detect(tmp_path)
    assert result["candidate_checks"][0]["command"] == "pytest"


def test_git_tree_uv_lock_uses_uv_run_pytest(tmp_path):
    _git_repo(tmp_path, [
        "svc/pyproject.toml",
        "svc/uv.lock",
        "svc/tests/test_a.py",
    ])
    result = detect(tmp_path)
    assert result["stack"] == "monorepo"
    cmds = [c["command"] for c in result["candidate_checks"]]
    assert "uv run pytest" in cmds


def test_git_tree_noxfile_uses_nox(tmp_path):
    _git_repo(tmp_path, [
        "svc/noxfile.py",
        "svc/tests/test_a.py",
    ])
    result = detect(tmp_path)
    assert result["stack"] == "monorepo"
    cmds = [c["command"] for c in result["candidate_checks"]]
    assert "nox" in cmds


# --- Node package manager ----------------------------------------------------

def _package(tmp_path, scripts, **extra):
    (tmp_path / "package.json").write_text(json.dumps({"scripts": scripts, **extra}))


def _commands(result):
    return [c["command"] for c in result["candidate_checks"]]


def test_node_yarn_lock_runs_scripts_with_yarn(tmp_path):
    # A yarn-only repository (preinstall: only-allow yarn) must not be handed npm.
    _package(tmp_path, {"test": "vitest run", "lint": "prettier --check ."})
    (tmp_path / "yarn.lock").write_text("")
    result = detect(tmp_path)
    assert _commands(result) == ["yarn test", "yarn run lint"]
    assert "yarn.lock" in result["reasons"]


def test_node_pnpm_lock_runs_scripts_with_pnpm(tmp_path):
    _package(tmp_path, {"test": "vitest run", "typecheck": "tsc --noEmit"})
    (tmp_path / "pnpm-lock.yaml").write_text("")
    assert _commands(detect(tmp_path)) == ["pnpm test", "pnpm run typecheck"]


def test_node_bun_runs_the_test_script_not_buns_own_runner(tmp_path):
    # `bun test` is bun's built-in runner; the package's script is `bun run test`.
    _package(tmp_path, {"test": "vitest run"})
    (tmp_path / "bun.lockb").write_text("")
    assert _commands(detect(tmp_path)) == ["bun run test"]


def test_node_package_manager_field_beats_the_lockfile(tmp_path):
    _package(tmp_path, {"test": "jest"}, packageManager="pnpm@9.1.0")
    (tmp_path / "yarn.lock").write_text("")
    assert _commands(detect(tmp_path)) == ["pnpm test"]


def test_node_without_a_lockfile_stays_on_npm(tmp_path):
    _package(tmp_path, {"test": "jest"})
    assert _commands(detect(tmp_path)) == ["npm test"]


def test_node_workspace_member_uses_the_lockfile_above_it(tmp_path):
    # A workspace member has no lockfile of its own; the repository's decides.
    _git_repo(tmp_path, {
        "yarn.lock": "",
        "apps/web/package.json": _JEST_PACKAGE,
        "apps/api/package.json": _JEST_PACKAGE,
    })
    assert set(_commands(detect(tmp_path))) == {"yarn test"}


def test_node_lockfile_outside_the_repository_is_ignored(tmp_path):
    (tmp_path / "yarn.lock").write_text("")  # above the repository root
    repo = tmp_path / "repo"
    repo.mkdir()
    _git_repo(repo, {"package.json": _JEST_PACKAGE})
    assert _commands(detect(repo)) == ["npm test"]


def test_node_build_that_compiles_typescript_is_the_type_gate(tmp_path):
    # No typecheck script: `tsc -b && vite build` is where type errors surface.
    _package(tmp_path, {"test": "vitest run", "build": "tsc -b && vite build"})
    (tmp_path / "yarn.lock").write_text("")
    result = detect(tmp_path)
    assert _names(result) == ["tests", "build"]
    assert _commands(result) == ["yarn test", "yarn run build"]


def test_node_typecheck_script_is_preferred_over_the_build(tmp_path):
    _package(tmp_path, {"build": "tsc && vite build", "type-check": "tsc --noEmit"})
    result = detect(tmp_path)
    assert _names(result) == ["typecheck"]
    assert _commands(result) == ["npm run type-check"]


def test_node_build_without_typescript_is_not_a_check(tmp_path):
    _package(tmp_path, {"test": "jest", "build": "webpack"})
    assert _names(detect(tmp_path)) == ["tests"]


def test_node_browser_test_script_is_not_a_check(tmp_path):
    # Playwright needs a running app; it cannot run between a fix and a push.
    _package(tmp_path, {"test": "playwright test", "lint": "eslint ."})
    assert _names(detect(tmp_path)) == ["lint"]


def _flat_eslint_package(tmp_path, scripts):
    _package(tmp_path, scripts)
    (tmp_path / "eslint.config.mjs").write_text("export default [];\n")


def test_node_eslint_lint_can_run_on_changed_files(tmp_path):
    # Only the target changes: --max-warnings 0 is the lint policy, and a
    # warning in a changed file must fail the narrowed check as it fails the script.
    _flat_eslint_package(tmp_path, {"lint": "eslint . --report-unused-disable-directives --max-warnings 0"})
    (tmp_path / "yarn.lock").write_text("")
    lint = detect(tmp_path)["candidate_checks"][0]
    assert lint["command"] == "yarn run lint"
    assert lint["changed_command"] == (
        "yarn run eslint --report-unused-disable-directives --max-warnings 0 --no-warn-ignored {files}"
    )


def test_node_eslint_decides_which_changed_files_it_lints(tmp_path):
    # No extension list: a config that selects **/*.vue must still see a
    # changed .vue file, and --no-warn-ignored drops the files no config
    # matches without a warning --max-warnings 0 would fail on.
    _flat_eslint_package(tmp_path, {"lint": "eslint src --ext .vue --no-warn-ignored"})
    lint = detect(tmp_path)["candidate_checks"][0]
    assert lint["changed_command"] == "npx eslint --ext .vue --no-warn-ignored {files}"
    assert "extensions" not in lint
    changed = build_presets(detect(tmp_path)["candidate_checks"])[1]["checks"][0]
    assert "extensions" not in changed


def test_node_eslint_targets_bound_the_changed_files(tmp_path):
    # `eslint src` leaves examples/ alone; so must the narrowed check.
    _flat_eslint_package(tmp_path, {"lint": "eslint ./src/ scripts/build.js --max-warnings 0"})
    lint = detect(tmp_path)["candidate_checks"][0]
    assert lint["changed_command"] == "npx eslint --max-warnings 0 --no-warn-ignored {files}"
    assert lint["paths"] == ["src", "scripts/build.js"]
    changed = build_presets(detect(tmp_path)["candidate_checks"])[1]["checks"][0]
    assert changed["paths"] == ["src", "scripts/build.js"]


@pytest.mark.parametrize("script", ["eslint .", "eslint", "eslint src ."])
def test_node_eslint_whole_project_target_has_no_paths(tmp_path, script):
    _flat_eslint_package(tmp_path, {"lint": script})
    lint = detect(tmp_path)["candidate_checks"][0]
    assert "changed_command" in lint and "paths" not in lint


def test_node_eslint_without_a_flat_config_stays_whole(tmp_path):
    # An eslintrc project: ESLint lints every file it is handed, and which
    # extensions the script covers depends on its config's overrides.
    _package(tmp_path, {"lint": "eslint . --ext ts,tsx"})
    (tmp_path / ".eslintrc.json").write_text("{}")
    lint = detect(tmp_path)["candidate_checks"][0]
    assert lint["command"] == "npm run lint" and "changed_command" not in lint


def test_node_workspace_member_reads_the_flat_config_above_it(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "eslint.config.js").write_text("export default [];\n")
    member = tmp_path / "packages" / "web"
    member.mkdir(parents=True)
    _package(member, {"lint": "eslint ."})
    lint = detect(member)["candidate_checks"][0]
    assert lint["changed_command"] == "npx eslint --no-warn-ignored {files}"


@pytest.mark.parametrize("companion", ["prelint", "postlint"])
def test_node_lint_script_with_a_lifecycle_companion_stays_whole(tmp_path, companion):
    # npm runs prelint/postlint with `npm run lint`; a direct ESLint call
    # would pass without them.
    _flat_eslint_package(tmp_path, {"lint": "eslint .", companion: "node scripts/check.js"})
    lint = detect(tmp_path)["candidate_checks"][0]
    assert lint["command"] == "npm run lint"
    assert "changed_command" not in lint


def test_node_eslint_option_with_equals_is_kept(tmp_path):
    _flat_eslint_package(tmp_path, {"lint": "eslint --max-warnings=0 --config=eslint.ci.js ."})
    lint = detect(tmp_path)["candidate_checks"][0]
    assert lint["changed_command"] == (
        "npx eslint --max-warnings=0 --config=eslint.ci.js --no-warn-ignored {files}"
    )


@pytest.mark.parametrize("script", [
    "eslint . && prettier --check .",     # a second checker the narrowed command would drop
    "eslint . --fix",                      # not a known read-only option
    "eslint . --some-future-option x",     # may take a value: cannot tell operand from value
    "cross-env CI=1 eslint .",             # not a plain ESLint call
    "eslint . --max-warnings",             # value missing
    "eslint . --max-warnings 5",           # an allowance counted across all files, not per batch
    "eslint . --max-warnings=1",
    "eslint 'src/**/*.js'",                # a glob target: which changed files it covers is unknown
    "eslint ../shared",                    # a target outside the project
    "eslint 'unterminated",
])
def test_node_lint_script_that_cannot_be_narrowed_stays_whole(tmp_path, script):
    _flat_eslint_package(tmp_path, {"lint": script})
    lint = detect(tmp_path)["candidate_checks"][0]
    assert lint["command"] == "npm run lint" and "changed_command" not in lint
    assert "changed_command" not in lint


def test_node_non_eslint_lint_has_no_changed_command(tmp_path):
    _package(tmp_path, {"lint": "biome check ."})
    assert "changed_command" not in detect(tmp_path)["candidate_checks"][0]


# --- Go ----------------------------------------------------------------------

def test_go_checks_can_run_on_changed_packages(tmp_path):
    (tmp_path / "go.mod").write_text("module x\n")
    checks = detect(tmp_path)["candidate_checks"]
    assert [c["changed_command"] for c in checks] == ["go test {packages}", "go vet {packages}"]


def test_go_golangci_config_adds_a_lint_check(tmp_path):
    (tmp_path / "go.mod").write_text("module x\n")
    (tmp_path / ".golangci.yml").write_text("version: '2'\n")
    result = detect(tmp_path)
    assert _names(result) == ["tests", "vet", "lint"]
    lint = result["candidate_checks"][2]
    assert lint["command"] == "golangci-lint run ./..."
    assert lint["changed_command"] == "golangci-lint run {packages}"
    assert lint["required"] is False
    assert ".golangci.yml" in result["reasons"]


# --- project discovery -------------------------------------------------------

def test_projects_are_found_by_marker_not_by_test_folder(tmp_path):
    # A web app whose tests sit beside the code (no tests/ folder) and a nested
    # Go module the root's `go test ./...` never visits.
    _git_repo(tmp_path, {
        "go.mod": "module x\n",
        "main.go": "package main\n",
        "gui/package.json": json.dumps({"scripts": {"test": "vitest run"}}),
        "gui/yarn.lock": "",
        "gui/src/App.test.tsx": "x",
        "tools/gen/go.mod": "module gen\n",
        "tools/gen/main.go": "package main\n",
    })
    assert discover_projects(tmp_path) == ([".", "gui", "tools/gen"], 0)
    result = detect(tmp_path)
    assert result["stack"] == "monorepo"
    by_name = {c["name"]: c for c in result["candidate_checks"]}
    assert by_name["root"]["command"] == "go test ./..."
    assert by_name["root-vet"]["working_directory"] == "."
    assert by_name["gui"]["command"] == "yarn test"
    assert by_name["gui"]["working_directory"] == "gui"
    assert by_name["tools-gen"]["command"] == "go test ./..."


def test_fixture_projects_are_not_projects(tmp_path):
    _git_repo(tmp_path, {
        "go.mod": "module x\n",
        "internal/scan/testdata/sample/go.mod": "module sample\n",
        "e2e/test-cases-src/case-01/package.json": _JEST_PACKAGE,
        "test-repos/acme/pyproject.toml": "x",
        "vendor/dep/go.mod": "module dep\n",
        "web/node_modules/pkg/package.json": _JEST_PACKAGE,
        ".github/actions/tool/package.json": _JEST_PACKAGE,
        "fixtures/app/Cargo.toml": "[package]\n",
    })
    assert discover_projects(tmp_path) == (["."], 0)
    assert detect(tmp_path)["stack"] == "go"


def test_single_root_project_keeps_its_stack_checks(tmp_path):
    # A git repository with one project at the root is the single-stack case:
    # the lint check is not lost to a one-command monorepo result.
    _git_repo(tmp_path, {
        "pyproject.toml": "[project]\ndependencies = ['ruff']\n",
        "tests/test_a.py": "x",
    })
    result = detect(tmp_path)
    assert result["stack"] == "python"
    assert _names(result) == ["tests", "lint"]


def test_two_stacks_at_the_root_are_both_checked(tmp_path):
    _git_repo(tmp_path, {
        "go.mod": "module x\n",
        "package.json": _JEST_PACKAGE,
    })
    result = detect(tmp_path)
    assert result["stack"] == "monorepo"
    assert {c["name"]: c["command"] for c in result["candidate_checks"]} == {
        "root-node": "npm test",
        "root-go": "go test ./...",
        "root-go-vet": "go vet ./...",
    }


def test_project_without_checks_is_left_out(tmp_path):
    # A package.json with no test, lint or build script has nothing to run.
    _git_repo(tmp_path, {
        "go.mod": "module x\n",
        "grammars/cmake/package.json": json.dumps({"name": "tree-sitter-cmake"}),
    })
    assert discover_projects(tmp_path) == (["."], 0)
    assert detect(tmp_path)["stack"] == "go"


def test_cargo_workspace_members_are_left_to_the_workspace(tmp_path):
    _git_repo(tmp_path, {
        "Cargo.toml": "[workspace]\nmembers = ['crates/*']\n",
        "crates/a/Cargo.toml": "[package]\nname='a'\n",
        "crates/b/Cargo.toml": "[package]\nname='b'\n",
    })
    assert discover_projects(tmp_path) == (["."], 0)
    assert detect(tmp_path)["stack"] == "rust"


def test_workspace_root_runs_every_member(tmp_path):
    # Plain `cargo test` at a root that is also a package runs that package only.
    (tmp_path / "Cargo.toml").write_text(
        "[package]\nname='app'\n\n[workspace]\nmembers = ['crates/*']\n"
    )
    assert _commands(detect(tmp_path)) == ["cargo test --workspace", "cargo clippy --workspace"]


def test_workspace_member_that_is_also_another_project_keeps_its_rust_checks(tmp_path):
    # Its directory owns its files (the Node check lives there), so the
    # root's Cargo check would never see a Rust change in it.
    _git_repo(tmp_path, {
        "Cargo.toml": "[workspace]\nmembers = ['crates/*']\n",
        "crates/bindings/Cargo.toml": "[package]\nname='bindings'\n",
        "crates/bindings/package.json": _JEST_PACKAGE,
    })
    result = detect(tmp_path)
    assert {c["name"]: c["command"] for c in result["candidate_checks"]} == {
        "root": "cargo test --workspace",
        "root-lint": "cargo clippy --workspace",
        "crates-bindings-node": "npm test",
        "crates-bindings-rust": "cargo test",
        "crates-bindings-rust-lint": "cargo clippy",
    }


def test_crates_the_workspace_does_not_run_keep_their_own_checks(tmp_path):
    _git_repo(tmp_path, {
        "Cargo.toml": (
            "[workspace]\nmembers = [\n  'crates/*',\n]\nexclude = ['crates/experimental']\n\n"
            "[workspace.package]\nedition = '2021'\n"
        ),
        "crates/core/Cargo.toml": "[package]\nname='core'\n",
        "crates/experimental/Cargo.toml": "[package]\nname='experimental'\n",  # excluded
        "tools/bench/Cargo.toml": "[package]\nname='bench'\n",                 # not listed
    })
    assert discover_projects(tmp_path) == ([".", "crates/experimental", "tools/bench"], 0)


def test_workspace_glob_does_not_reach_a_crate_nested_deeper(tmp_path):
    # `crates/*` is one path component: Cargo does not make the deeper crate
    # a member, so the workspace's tests never run it.
    _git_repo(tmp_path, {
        "Cargo.toml": "[workspace]\nmembers = ['crates/*']\n",
        "crates/member/Cargo.toml": "[package]\nname='member'\n",
        "crates/member/tools/independent/Cargo.toml": "[package]\nname='independent'\n\n[workspace]\n",
    })
    assert discover_projects(tmp_path) == ([".", "crates/member/tools/independent"], 0)


def test_commented_out_workspace_member_keeps_its_own_checks(tmp_path):
    _git_repo(tmp_path, {
        "Cargo.toml": (
            "[workspace]\nmembers = [\n  'crates/active',  # ] not the end\n"
            '  # "crates/standalone",\n]\n'
        ),
        "crates/active/Cargo.toml": "[package]\nname='active'\n",
        "crates/standalone/Cargo.toml": "[package]\nname='standalone'\n\n[workspace]\n",
    })
    assert discover_projects(tmp_path) == ([".", "crates/standalone"], 0)


def test_hash_inside_a_workspace_member_string_is_not_a_comment(tmp_path):
    _git_repo(tmp_path, {
        "Cargo.toml": "[workspace]\nmembers = ['crates/c#']\n",
        "crates/c#/Cargo.toml": "[package]\nname='c'\n",
    })
    assert discover_projects(tmp_path) == (["."], 0)


def test_workspace_double_star_glob_reaches_nested_crates(tmp_path):
    _git_repo(tmp_path, {
        "Cargo.toml": "[workspace]\nmembers = ['crates/**']\n",
        "crates/a/Cargo.toml": "[package]\nname='a'\n",
        "crates/group/b/Cargo.toml": "[package]\nname='b'\n",
    })
    assert discover_projects(tmp_path) == (["."], 0)


def test_too_many_projects_keeps_the_largest_and_says_so(tmp_path):
    files = {"go.mod": "module x\n"}
    for i in range(15):
        files[f"samples/s{i:02d}/go.mod"] = "module s\n"
    for i in range(3):  # the one real sub-project is the largest
        files[f"service/pkg/f{i}.go"] = "package pkg\n"
    files["service/go.mod"] = "module service\n"
    _git_repo(tmp_path, files)
    projects, omitted = discover_projects(tmp_path)
    assert len(projects) == 12 and omitted == 5
    assert projects[0] == "." and "service" in projects
    assert detect(tmp_path)["projects_omitted"] == 5


# --- "Changed code only" preset ----------------------------------------------

def test_changed_preset_scopes_each_check_to_the_pr(tmp_path):
    (tmp_path / "go.mod").write_text("module x\n")
    presets = build_presets(detect(tmp_path)["candidate_checks"])
    assert _labels(presets) == [
        "All detected — go test ./... + go vet ./...",
        "Changed code only — go test <changed packages> + go vet <changed packages>",
        "Skip — use ad-hoc verification",
        "Customize manually",
    ]
    assert presets[0]["checks"] == [
        {"name": "tests", "command": "go test ./...", "required": True},
        {"name": "vet", "command": "go vet ./...", "required": True},
    ]
    assert presets[1]["source"] == "confirmed"
    assert presets[1]["checks"] == [
        {"name": "tests", "command": "go test {packages}", "required": True, "scope": "changed"},
        {"name": "vet", "command": "go vet {packages}", "required": True, "scope": "changed"},
    ]


def test_changed_preset_carries_changed_files_and_whole_project_checks(tmp_path):
    _flat_eslint_package(tmp_path, {"test": "vitest run", "lint": "eslint ."})
    changed = build_presets(detect(tmp_path)["candidate_checks"])[1]
    assert changed["label"] == (
        "Changed code only — npm test + npx eslint --no-warn-ignored <changed files>"
    )
    tests, lint = changed["checks"]
    # No placeholder: the whole suite runs, but only when the project changed.
    assert tests == {"name": "tests", "command": "npm test", "required": True, "scope": "changed"}
    assert lint["command"] == "npx eslint --no-warn-ignored {files}" and lint["scope"] == "changed"


def test_changed_preset_offered_when_checks_span_directories():
    candidates = [
        {"name": "api", "command": "pytest", "working_directory": "api", "required": True},
        {"name": "web", "command": "npm test", "working_directory": "web", "required": True},
    ]
    presets = build_presets(candidates)
    assert len(presets) == 4
    assert presets[1]["label"] == "Changed code only — pytest + npm test"
    assert [c["working_directory"] for c in presets[1]["checks"]] == ["api", "web"]
    assert all(c["scope"] == "changed" for c in presets[1]["checks"])


def test_long_check_lists_are_summarized_in_the_label():
    candidates = [
        {"name": f"m{i}", "command": "go test ./...", "working_directory": f"m{i}",
         "changed_command": "go test {packages}", "required": True}
        for i in range(5)
    ]
    presets = build_presets(candidates)
    assert presets[0]["label"] == "All detected — 5 checks (go test ./..., go test ./..., …)"
    assert presets[1]["label"].startswith("Changed code only — 5 checks (go test <changed packages>")
    assert len(presets[0]["checks"]) == 5


# --- CI suggestions ----------------------------------------------------------

_WORKFLOW = """\
name: Checks
on:
  pull_request:
    branches: [main]
jobs:
  guards:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout
        uses: actions/checkout@v4
      - name: Install
        run: yarn install --frozen-lockfile
      - name: Self-test
        run: scripts/ci/self-test.sh
      - name: Test the guard
        run: go test ./cmd/schema-guard/
      - name: Needs the PR's base
        env:
          BASE_REF: origin/${{ github.event.pull_request.base.ref }}
        run: |
          set -euo pipefail
          scripts/ci/check-locks.sh "$BASE_REF"
      - name: Uses a variable
        run: scripts/ci/check.sh $BASE_REF
      - name: Pipes
        run: go test ./... | tee out.txt
      - name: Globs
        run: python3 scripts/ci/report.py results/*/out.json
      - name: Web tests
        working-directory: gui
        run: yarn test
      - name: Not a check
        run: echo done
"""


def _workflow(tmp_path, text, name="check.yml"):
    directory = tmp_path / ".github" / "workflows"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(text)


def test_ci_suggestions_are_the_runnable_pull_request_steps(tmp_path):
    _workflow(tmp_path, _WORKFLOW)
    assert discover_ci_suggestions(tmp_path) == [
        {"command": "scripts/ci/self-test.sh", "workflow": "check.yml", "working_directory": "."},
        {"command": "go test ./cmd/schema-guard/", "workflow": "check.yml",
         "working_directory": "."},
        {"command": "yarn test", "workflow": "check.yml", "working_directory": "gui"},
    ]


def test_ci_suggestions_skip_what_detection_already_proposes(tmp_path):
    _workflow(tmp_path, _WORKFLOW)
    commands = [s["command"] for s in discover_ci_suggestions(
        tmp_path, ["go test ./cmd/schema-guard/"]
    )]
    assert commands == ["scripts/ci/self-test.sh", "yarn test"]


def test_ci_suggestions_treat_a_package_managers_run_as_optional(tmp_path):
    # Detection proposes `yarn run build`; the workflow's `yarn build` is the same check.
    _workflow(tmp_path, "on:\n  pull_request:\njobs:\n  t:\n    steps:\n      - run: yarn build\n")
    assert discover_ci_suggestions(tmp_path, ["yarn run build"]) == []


def test_ci_suggestions_leave_out_paths_outside_the_checkout(tmp_path):
    _workflow(tmp_path, (
        "on:\n  pull_request:\njobs:\n  t:\n    steps:\n"
        "      - run: go build -o /tmp/tool.exe ./cmd/tool\n"
        "      - run: go build ./...\n"
    ))
    assert [s["command"] for s in discover_ci_suggestions(tmp_path)] == ["go build ./..."]


def test_ci_suggestions_ignore_workflows_that_do_not_run_on_pull_requests(tmp_path):
    _workflow(tmp_path, "on:\n  push:\n    branches: [main]\njobs:\n  t:\n    steps:\n      - run: make test\n")
    assert discover_ci_suggestions(tmp_path) == []


def test_ci_suggestions_read_the_inline_trigger_forms(tmp_path):
    _workflow(tmp_path, "on: [push, pull_request]\njobs:\n  t:\n    steps:\n      - run: make test\n")
    assert [s["command"] for s in discover_ci_suggestions(tmp_path)] == ["make test"]


def test_ci_suggestions_refuse_a_directory_outside_the_repository(tmp_path):
    _workflow(tmp_path, (
        "on:\n  pull_request:\njobs:\n  t:\n    steps:\n"
        "      - run: make test\n        working-directory: ../other\n"
        "      - run: make lint\n        working-directory: ${{ matrix.dir }}\n"
    ))
    assert discover_ci_suggestions(tmp_path) == []


def test_ci_suggestions_skip_a_workflow_with_default_directories(tmp_path):
    # defaults.run.working-directory moves every step; a step's own directory
    # cannot be read without a YAML parser, so nothing is suggested.
    _workflow(tmp_path, (
        "on:\n  pull_request:\ndefaults:\n  run:\n    working-directory: gui\n"
        "jobs:\n  t:\n    steps:\n      - run: yarn test\n"
    ))
    assert discover_ci_suggestions(tmp_path) == []


def test_ci_suggestions_drop_a_trailing_comment(tmp_path):
    _workflow(tmp_path, "on:\n  pull_request:\njobs:\n  t:\n    steps:\n      - run: make test  # the unit suite\n")
    assert [s["command"] for s in discover_ci_suggestions(tmp_path)] == ["make test"]


def test_ci_suggestions_are_capped(tmp_path):
    steps = "".join(f"      - run: make test-{i}\n" for i in range(20))
    _workflow(tmp_path, "on:\n  pull_request:\njobs:\n  t:\n    steps:\n" + steps)
    assert len(discover_ci_suggestions(tmp_path)) == 8


def test_ci_suggestions_absent_without_workflows(tmp_path):
    assert discover_ci_suggestions(tmp_path) == []


def test_main_output_carries_ci_suggestions_even_for_an_unknown_stack(tmp_path, capsys):
    # A repository of SQL migrations has no stack marker; its guards are what
    # its own workflow runs.
    _workflow(tmp_path, _WORKFLOW)
    assert main(["detect_profile.py", str(tmp_path)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["stack"] == "unknown" and payload["presets"] == []
    assert payload["ci_suggestions"][0]["command"] == "scripts/ci/self-test.sh"



# --- review follow-ups: configuration above a nested project -------------------

def test_workspace_member_reads_the_roots_package_manager_field(tmp_path):
    # No lockfile is committed; the root's packageManager is the only signal.
    _git_repo(tmp_path, {
        "package.json": json.dumps({"packageManager": "yarn@4.1.0", "workspaces": ["packages/*"]}),
        "packages/a/package.json": _JEST_PACKAGE,
        "packages/b/package.json": _JEST_PACKAGE,
    })
    assert set(_commands(detect(tmp_path))) == {"yarn test"}


def test_deeply_nested_member_still_finds_the_repository_lockfile(tmp_path):
    deep = "a/b/c/d/e/f/g/h/i/pkg"
    _git_repo(tmp_path, {
        "pnpm-lock.yaml": "",
        f"{deep}/package.json": _JEST_PACKAGE,
        "other/package.json": _JEST_PACKAGE,
    })
    assert set(_commands(detect(tmp_path))) == {"pnpm test"}


def test_uv_workspace_member_runs_through_uv(tmp_path):
    _git_repo(tmp_path, {
        "uv.lock": "",
        "services/api/pyproject.toml": "[project]\n",
        "services/worker/pyproject.toml": "[project]\n",
    })
    assert set(_commands(detect(tmp_path))) == {"uv run pytest"}


def test_nested_go_module_is_linted_with_the_repositorys_config(tmp_path):
    _git_repo(tmp_path, {
        "go.mod": "module x\n",
        ".golangci.yml": "version: '2'\n",
        "tools/gen/go.mod": "module gen\n",
    })
    by_name = {c["name"]: c["command"] for c in detect(tmp_path)["candidate_checks"]}
    assert by_name["root-lint"] == by_name["tools-gen-lint"] == "golangci-lint run ./..."


def test_root_driven_by_nox_alone_is_still_detected(tmp_path):
    # No pyproject.toml, and the test folder is not named `tests`.
    _git_repo(tmp_path, {"noxfile.py": "", "test/test_unit.py": "x"})
    result = detect(tmp_path)
    assert result["stack"] == "python"
    assert _commands(result) == ["nox"]


def test_marker_under_a_non_ascii_path_is_found(tmp_path):
    # Without -z git quotes the path, and its basename no longer reads as go.mod.
    _git_repo(tmp_path, {"go.mod": "module x\n", "tools/café/go.mod": "module cafe\n"})
    assert discover_projects(tmp_path) == ([".", "tools/café"], 0)


def test_projects_with_nothing_to_run_do_not_take_the_caps_places(tmp_path):
    files = {"svc/go.mod": "module svc\n", "svc/main.go": "package main\n"}
    for i in range(14):  # larger, but no test, lint or build script
        files[f"grammars/g{i:02d}/package.json"] = json.dumps({"name": f"g{i}"})
        for j in range(4):
            files[f"grammars/g{i:02d}/src/f{j}.js"] = "x"
    _git_repo(tmp_path, files)
    assert discover_projects(tmp_path) == (["svc"], 0)
    assert _commands(detect(tmp_path))[0] == "go test ./..."


# --- review follow-ups: CI suggestions -------------------------------------------

def _steps(tmp_path, *steps):
    _workflow(tmp_path, "on:\n  pull_request:\njobs:\n  t:\n    steps:\n" + "".join(steps))
    return discover_ci_suggestions


def test_ci_suggestions_include_uv_and_poetry_runs(tmp_path):
    found = _steps(tmp_path, "      - run: uv run pytest -q\n", "      - run: poetry run ruff check .\n",
                   "      - run: poetry install\n")(tmp_path)
    assert [s["command"] for s in found] == ["uv run pytest -q", "poetry run ruff check ."]


def test_ci_suggestions_read_a_wholly_quoted_command(tmp_path):
    found = _steps(tmp_path, "      - run: 'make test'  # the unit suite\n")(tmp_path)
    assert [s["command"] for s in found] == ["make test"]


def test_ci_suggestions_skip_a_hash_they_cannot_place(tmp_path):
    # Comment or argument? Cutting at the # would leave an unbalanced quote.
    found = _steps(
        tmp_path,
        "      - run: python scripts/check.py --label \"a # b\"\n",
        "      - run: 'python scripts/check.py --label \"a # b\"'\n",
    )(tmp_path)
    assert found == []


def test_ci_suggestion_in_another_directory_is_not_a_duplicate(tmp_path):
    find = _steps(tmp_path, "      - run: npm test\n        working-directory: integration\n",
                  "      - run: npm test\n        working-directory: web\n")
    assert [s["working_directory"] for s in find(tmp_path, [("npm test", "web")])] == ["integration"]
    assert find(tmp_path, ["npm test"]) == []  # a bare command is known anywhere


@pytest.mark.parametrize("directory", ["C:\\\\tools", "\\\\\\\\server\\\\share", "D:/work", "~/checkout", "a/../../b"])
def test_ci_suggestions_refuse_directories_outside_the_checkout_on_any_platform(tmp_path, directory):
    found = _steps(tmp_path, f"      - run: make test\n        working-directory: {directory}\n")(tmp_path)
    assert found == []

