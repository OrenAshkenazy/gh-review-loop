# Verification profile detail

Load this on a first run for a repo (no saved profile — the edit gate will name this moment), or when the user asks to customize, un-skip, or re-detect a profile. The every-cycle path (relay planned-verification block, run `run_profile.py`, feed `--verification`) is in SKILL.md.

Profiles are stored in `~/.config/gh-review-loop/preferences.json` under `profiles["owner/repo"]`.

## First-run flow (before the first fix attempt)

A `PreToolUse` hook blocks edits until a profile decision is saved. After fetching findings, before any edit:

1. Run `detect_profile.py <repo_root>` → `{stack, confidence, reasons, candidate_checks, presets, ci_suggestions}`. `presets` is the code-built option list — do not hand-roll the menu.
2. `stack == "unknown"` → do not prompt, but still **record the decision**: `judge.save_profile(repo, source="skipped", detected_stack="unknown")`, then use ad-hoc verification. The marker is what distinguishes "decided: ad hoc" from "not decided yet" — without it the edit gate never clears and every later fetch re-reports a first run. With `ci_suggestions`, say once that the repo's own workflow runs them and that "set up a verification profile" saves them.
3. Reconcile against repo docs (`CLAUDE.md`, `CONTRIBUTING`, `README`). If docs pin a non-standard invocation, surface it as a note beside the menu; never auto-persist an absolute path from prose.
4. Prompt once, using each `presets[i].label` verbatim as an option. Beside the menu, list `ci_suggestions` (commands the repo's pull-request workflows run) and say when `projects_omitted` is set (that many more projects exist than the menu covers). Both are reachable only through "Customize manually".
5. Persist via `judge.save_profile(...)`: `customize == true` → free-form customize path, `source="customized"`; otherwise persist `preset["checks"]` **as given** (a changed-code check carries `scope` and sometimes `paths`; dropping them changes what runs) with `source=preset["source"]`. Every persisted check is `required: true`.
6. The fetch that preceded this decision could not describe a profile that did not exist, so it emitted a regenerate notice instead of the usual blocks (`humanBlocks.profileBlocksProvisional: true`, empty `plannedVerification`). Do not relay that notice as the intro — regenerate both blocks from the saved profile with `--profile-intro --repo <owner/repo>` and `--planned-verification --repo <owner/repo>`, and relay those.

## What detection proposes

- **Projects, not only the root.** Every tracked `go.mod`, `package.json`, `pyproject.toml`/`setup.py`/`noxfile.py` or `Cargo.toml` outside a fixture tree (`testdata`, `fixtures`, `test-cases*`, `vendor`, `node_modules`, …) is a project with its own checks and `working_directory`; two or more make `stack: "monorepo"`. Limits: at most twelve projects (`projects_omitted` counts the rest), a project with nothing to run is not one, and a root justfile with verification recipes replaces all of this. A Cargo workspace root runs `--workspace`; a crate it lists is left to it, one it excludes keeps its own checks.
- **Node** runs scripts with the package manager `packageManager` or the lockfile names (`yarn`, `pnpm`, `bun`, else `npm`), looking above a workspace member. With no typecheck script, a `build` script that runs `tsc` is the type gate. A test script that names a browser runner (Playwright, Cypress) is not proposed, even when it also runs unit tests.
- **"Changed code only"** replaces "Tests only" when it would differ from "All detected". Its checks carry `scope: "changed"`: `{packages}` becomes the Go packages the changed files belong to (any file, not only `.go`; `go.mod`/`go.sum` mean `./...`), `{files}` the changed files (narrowed by the check's `paths` and `extensions` when set), and a check with neither runs whole only when a changed file is in its directory. An ESLint lint script under a flat config (`eslint.config.*`) keeps its options, swaps its paths for `{files}` and adds `--no-warn-ignored`, so ESLint's own config picks which changed files it lints, inside the script's own targets (`eslint src` → `paths: ["src"]`); one with no flat config, a second chained tool, an unknown option, a glob target, a positive `--max-warnings` or a `prelint`/`postlint` beside it stays whole. Changed files are the PR's diff against its base plus uncommitted work. It is faster and narrower: a change that breaks an untouched package is left to CI. Recommend it when the full suite cannot finish in the timeout.

## Gate semantics

Verify fails iff any `required` check fails or times out (the check's own `timeout_seconds`, else the profile's). Route all verification through `run_profile.py` when a profile is confirmed — never call the test runner directly; the runner times checks, captures structured output, and sets the exit code. Always pass `--pr <number>`. Pass `--base origin/<baseRefName>` when you know the PR's base; without it the runner asks `gh`. On `skipped`/unknown profiles, relay the fallback intro and use ad-hoc narrowest-meaningful checks.

A changed-code check no changed file reaches is `skipped`, not passed. When every check is, the run is `verification: "skipped"` with a `reason`: nothing was verified, so use ad-hoc checks for what did change (SQL, shell, docs) and record `--verification skipped`. A `reason` on a passed run means the changes were unknown and the checks ran on everything.

## Customizing / un-skipping

`skipped` suppresses automatic prompts only. Explicit user intent overrides: "add mypy to the checks" → `save_profile(..., source="customized")`; "set up a verification profile" → re-run detect → menu → save even over a `skipped` marker. When that re-run has no presets (unknown stack), go straight to the customize path and offer `ci_suggestions` as the starting list. A custom check takes the same optional keys: `working_directory`, `timeout_seconds`, `scope: "changed"`, `extensions`, `paths`. Commands run without a shell: no pipes, globs or `&&`.
