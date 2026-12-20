<p align="center">
  <img src="plugins/gh-review-loop/assets/icon.png" width="88" alt="gh-review-loop logo">
</p>

<h1 align="center">gh-review-loop</h1>

<p align="center">
  <b>Your AI reviewer flagged two instances of a bug. There are five.</b><br>
  This fixes all five, runs your tests, and stops after three rounds.
</p>

<p align="center">
  <a href="https://github.com/OrenAshkenazy/gh-review-loop/actions/workflows/ci.yml"><img src="https://github.com/OrenAshkenazy/gh-review-loop/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/OrenAshkenazy/gh-review-loop/releases"><img src="https://img.shields.io/github/v/release/OrenAshkenazy/gh-review-loop?sort=semver" alt="Release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-blue.svg" alt="License: MIT"></a>
</p>

![A Claude Code session running gh-review-loop: Codex flagged 2 sites, the sweep finds 3 more, the tests pass, one re-review is requested and the PR comes back clean](docs/gh-review-loop-demo.gif)

<sub>A staged session over a real review. The two findings are Codex's actual comments on [PR #129](https://github.com/OrenAshkenazy/gh-review-loop/pull/129), and the pattern, sweep report, and receipt lines are the shipping scripts' output on them ([`docs/demo/build_demo.py`](docs/demo/build_demo.py) rebuilds the GIF from those scripts). The fix, the push, and the clean re-review are staged. Reproduce the sweep yourself: `python3 evals/replay/replay.py`.</sub>

A plugin for **Claude Code** and **Codex** that clears AI reviewer feedback on your PR without you leaving the terminal. Three things set it apart:

- **It sweeps the class, not the instance.** When the reviewer flags a pattern at two sites, the loop searches your diff for other sites with the same code shape and fixes the ones it finds in the same cycle, so they don't come back as round two and round three. It reports what matches the flagged lines, which is not always every sibling.
- **It won't push red.** Save a verification profile once and every push is gated on your repo's own tests and linters.
- **It has a brake.** Re-review requests are hard-capped (default 3), enforced by the script that posts them, so the loop can't spam your PR.

Works with the AI reviewer your repo already has: Claude Code, Codex, GitHub Copilot and Gemini Code Assist are built in, and CodeRabbit, Qodo, Sourcery and others are configurable. MIT, no server, no account, no vendor plan.

## Install

**Claude Code** — two slash commands:

```
/plugin marketplace add OrenAshkenazy/gh-review-loop
/plugin install gh-review-loop@gh-review-loop
```

**Codex:**

```bash
codex plugin marketplace add OrenAshkenazy/gh-review-loop
codex plugin add gh-review-loop@gh-review-loop
```

Then, from a repo with an open PR that a reviewer bot has commented on (the loop asks which bot the first time, and remembers):

> Run the AI reviewer loop

That's the whole interface. [Other install paths](#other-install-paths) · [Prerequisites](#prerequisites)

---

## Why this exists

Bot reviewers expand. You fix the two instances of a pattern it flagged, push, and the next review flags three more in files it hadn't reached yet. Round three finds two more. Each round costs you a context switch, and the bot never tells you it's converging.

Three things in this loop attack that directly:

**It sweeps the class, not the instance.** Findings are clustered by a deterministic pattern signature. When one pattern is flagged at 2+ sites, `sweep_siblings.py` reduces those lines to tokens, intersects them, and reports every other line in the PR's changed files containing all of the shared tokens — the siblings the reviewer hasn't reached yet. A single multi-line finding can also fingerprint its normalized block and report exact copies as `mirror` candidates.

Intersecting across sites is the token sweep's safety property: a candidate has to match what the flagged sites have in *common*, not what any one of them happens to contain. Single-site mirror sweeps require a multi-line range and meaningful identifier-like tokens. The tool reports before anything is edited, refuses a single-line site or a too-generic shape, and never reads a file outside your diff. Swept patterns are tracked across cycles, so if one comes back you see `⚠ RECURRED after sweep` instead of silently re-fixing it.

<details>
<summary>How mirror matching stays precise (and what it deliberately misses)</summary>

**Mirror matching optimizes for precision over recall.** By default, in every language, two blocks match only when their text is *identical* — no comment stripping, no whitespace collapsing, no per-language guessing. Comment-insensitive matching is enabled only for languages with a real tokenizer behind it, which today means **Python alone**, via the stdlib `tokenize` module (indentation is preserved, because it is semantic) — and only *within a single file*. Once comments are dropped, identical text can still mean different things in two different files: a `.pyi` stub versus a runtime module, one shebang or source encoding or `from __future__` flag versus another. That list is the semantics of the whole toolchain and does not converge, so rather than enumerate it in the match key, normalized matching stays inside one file, where every such property is equal by construction. Those same files are still matched *across* files by raw matching, which claims only that the bytes repeat — a claim no shebang or encoding can falsify. So two `.py` files sharing a byte-identical block are still reported (as `exact`); two differing only in a comment are not. Python's raw index still carries the tokenizer's string tags, so it never matches a docstring's body against the code that docstring quotes. Blocks are never compared across language families, so identical text in `build.sh` and `Makefile` isn't called a duplicate. The trade is explicit: a duplicate in an unsupported language that differs only by a comment goes unreported. This is an advisory report — one that fires falsely stops being read, while a missed duplicate costs one informational finding.

</details>

**It won't push red.** Configure a verification profile once — a one-key menu pick on first run, auto-detected from your `pyproject.toml` / `package.json` / `Cargo.toml` / `go.mod`, per project in a monorepo — and every cycle runs your own tests and linters before the commit goes up. A failed required check flips the run to `verification: failed`. Compare: CodeRabbit's autofix runs a build-verification step and [ships the changes anyway when it fails](https://docs.coderabbit.ai/finishing-touches/autofix).

**It has a brake, not a timeout.** The cycle cap is a hard count of re-review requests, default 3, and it counts *only the agent's own pings* — a human asking the bot to look again doesn't burn a cycle. That's a bound on rounds, not a "stop when the bot goes quiet for ten minutes" heuristic.

Everything else it does (reading `isResolved`/`isOutdated` off the `reviewThreads` GraphQL, honoring a maintainer's *"wontfix"* reply, sorting by severity, keeping one live-edited status comment instead of comment spam) is table stakes done carefully. Correct, but not why you'd pick this.

## One defect, six copies, six reviews

The demo PRs hold six copies of one mistake: `json.loads(path.read_text())` followed by `data.get(...)`, in two files. Here is what the reviewers made of it:

| Review | Flagged |
|---|---|
| Sourcery, [PR #67](https://github.com/OrenAshkenazy/gh-review-loop/pull/67) | 2 of 6, worded two different ways |
| Sourcery, the same file contents re-pushed | 1 of 6 |
| Codex, PR #67 | none |
| Codex, [PR #129](https://github.com/OrenAshkenazy/gh-review-loop/pull/129) (the same loaders, with the contract written into the docstrings) | 1 of 6, with the other five named in prose |
| Codex, PR #129 after one more commit | 1 more, in the other file |
| Codex, a second review of that same commit 21 seconds later | the same site once more, as a second comment |

None of these reviews is wrong. A reviewer bot samples a diff; it does not enumerate it, and the same bot on the same code does not return the same sample twice. So the wording of a finding is not a stable way to group findings, and "fix what was flagged" leaves the rest for the next round.

That is why the loop groups findings by the code they anchor to and then searches the diff itself. On the two-finding reviews above it reports three of the four unflagged copies. The one it misses returns `data.get("pinned", [])`, which does not share the `{})` token: the sweep reports what the flagged lines have in common and nothing looser. The captures and the exact output are in [`evals/replay/`](evals/replay/).

## Use it

From a repo with an open GitHub PR:

> Run the AI reviewer loop

The agent will:

1. Wait for the configured reviewer to finish, or ping it first if it only reviews on request.
2. Fetch unresolved, actionable review threads.
3. Skip stale, resolved, duplicate, or already-addressed threads.
4. Cluster findings by pattern and sweep siblings in your changed files.
5. Fix, in severity order.
6. Run your verification profile. Stop here if it fails.
7. Commit and push to the PR branch.
8. Request re-review.
9. Stop when the PR is clean, a human decision is needed, or the cap is used.

More specific phrasings:

| Say this | What happens |
|---|---|
| *"Run the AI reviewer loop"* | Full loop with defaults |
| *"Only fix high-severity reviewer findings"* | Skips lower severities (see the severity notes under [Supported reviewers](#supported-reviewers)) |
| *"Just audit reviewer comments, don't touch anything"* | Read-only pass |
| *"Show review loop stats for this repo"* | Local aggregates |

See [`SKILL.md`](plugins/gh-review-loop/skills/gh-review-loop/SKILL.md) for the workflow definition, stop conditions, and every phrasing; the deeper material (sweep internals, judge eval, recovery, script reference) sits in [`references/`](plugins/gh-review-loop/skills/gh-review-loop/references/) and is loaded only when a run needs it.

## What it will and won't do to your PR

An agent that pushes to your branch should be easy to bound. The cap is enforced by the script that posts the request, on every runtime. On Claude Code, bundled hooks also block a push without a current receipt and block edits until a verification decision is saved. The remaining rows are the skill's standing rules:

| It will | It won't |
|---|---|
| Commit and push fixes to the PR branch, after your verification profile passes (pick `Skip` in the profile menu and there is no gate) | Push when a required check fails, or merge anything |
| Post re-review requests, up to the cap. `request_rereview.py` counts prior requests at write time and refuses past it | Exceed the cap, or post when it can't establish the count (an uncountable write is an uncapped write) |
| Resolve threads that are already outdated, or that a maintainer answered with a substantive reply | Resolve any other open thread, approve, or request changes, unless you explicitly ask |
| Keep one PR comment with the receipt, edited in place | Leave a comment per cycle |
| Report failing CI checks on the head, with the command to read the log | Try to fix CI |
| Sweep for sibling sites inside the PR's changed files, and show the report before editing | Read or edit files outside your diff for a sweep |

The scripts talk only to GitHub, through your own `gh` login, and run metrics stay in a local file. The one exception is the optional judge, which is off by default and calls OpenAI only if you turn it on. Every script write to the PR supports `--dry-run`. Details: [`write-safety.md`](plugins/gh-review-loop/skills/gh-review-loop/references/write-safety.md) · [PRIVACY.md](PRIVACY.md).

## Supported reviewers

| Reviewer | Support | Re-review trigger | Severity format |
|---|---|---|---|
| Codex (`chatgpt-codex-connector`) | Built-in, full support. Offered first on an unconfigured PR because it reviews on request, so accepting starts a cycle immediately | `@codex review` | `P0`–`P3`, normalized |
| Gemini Code Assist | Built-in, full support. Needs the **enterprise** GitHub app ([consumer app shut down](https://developers.google.com/gemini-code-assist/docs/deprecations/consumer-code-review)) | `@gemini-code-assist please review…` | `critical` / `high` / `medium` / `low` |
| GitHub Copilot (`copilot-pull-request-reviewer`) | Built-in, full support. Reviews only on request; the loop asks via the GitHub reviewer-request API, never a comment, and refuses to re-ask while a request is still pending or the current head is already reviewed | Review request (`gh api … /requested_reviewers`) | `High` / `Medium` / `Low` from the review overview, per head commit |
| Claude Code (`claude`) | Built-in, full support, for the hosted Code Review service, the claude-code-action's `/code-review`, and CI jobs posting Claude's summary as a PR comment (also under `github-actions[bot]`, via `--reviewer-vendor claude`). Reviews name the head commit, so the loop calls a PR clean only once a Claude review or summary covers the current head, and skips the ping when the head is already reviewed | `@claude review` | 🔴 Important → `high`, 🟡 Nit and 🟣 Pre-existing → `low` on inline comments; `**Severity**: <word>` fields and `### <Grade>:` headings in summaries |
| CodeRabbit, Qodo, Sourcery, … | Configurable | Supplied via `--review-trigger-mention` | Leading `[P0]`–`[P3]` text markers are recognized when present; other formats yield `unknown` |

`--list-reviewers` discovers which bots have commented on your PR; `--reviewer` persists your choice per PR.

`--list-reviewers` discovers which bots have commented on your PR; `--reviewer` persists your choice per PR. There is no assumed default: on a PR with no reviewer configured the loop asks instead of guessing.

<details>
<summary>Severity parsing: which marker formats are recognized</summary>

**Severity caveat, stated plainly:** six marker conventions are parsed: Codex `![P0]`–`![P3]` image badges, Gemini `![critical]`–`![low]` image alt text, reviewer-leading plain-text `[P0]`–`[P3]` prefixes (including those used by some non-built-in reviewers), Copilot's review-overview list (`alt="High severity"` next to a link to each finding), Claude's leading 🔴/🟡/🟣 on each inline comment, and `**Severity**: <word>` fields or `### <Grade>:` headings in an agent-written review summary (Critical/High/Important/Medium/Warning/Low/Minor/Nit, normalized). Copilot grades live in the overview, not the inline comment, so a finding is graded only by an overview that links to it; if the overview is missing or unparseable the finding stays `unknown` and is kept. The claude-code-action's own `/code-review` inline comments carry no grade and stay `unknown`. Other marker formats still yield `unknown`. With unknown severity, `--min-severity high` retains findings by default while `--drop-unknown-severity` removes them. Use severity filtering only when the reviewer's format is recognized.

</details>

## Prerequisites

- **Claude Code or Codex** with plugin support.
- **`gh` CLI**, authenticated against the repos you'll run this on.
- **Python 3.10+** and **git**.
- **A reviewer bot that posts GitHub review threads on your PRs.** Claude Code, Codex, Gemini Code Assist and GitHub Copilot code review ship with full vendor knowledge. CodeRabbit, Qodo, Sourcery and others work once you give the loop their author login and re-review mention. There is no assumed default: on a PR with no reviewer configured the loop asks instead of guessing.
- **For Copilot:** a Copilot subscription with code review enabled on the repo, and a `gh` token allowed to request reviewers on the PR (write access). Copilot reviews only when asked, so the loop sends the review request for you. Without that plan GitHub accepts the request and silently adds nobody; the loop detects that and stops with `review_request_rejected` / `not_enabled` instead of waiting.
- **For Claude Code:** any of the ways Claude reviews a PR through the [Claude GitHub App](https://github.com/apps/claude) — the hosted [Code Review](https://code.claude.com/docs/en/code-review) service (Team and Enterprise plans), the [claude-code-action](https://github.com/anthropics/claude-code-action) running `/code-review --comment`, or your own CI job that posts Claude's review summary as a PR comment. The loop re-reviews with `@claude review`, which is the hosted service's comment command and also trips the action's default `@claude` trigger. A job that posts as `github-actions[bot]` is discovered as `Claude Code (as github-actions)`; select it with `--reviewer github-actions --reviewer-vendor claude`.

> **Note on Gemini Code Assist.** Gemini is a first-class reviewer here and works exactly as it always did, automatic first review included, on the enterprise GitHub app. Google [deprecated the consumer app 2026-06-18 and shut it down 2026-07-17](https://developers.google.com/gemini-code-assist/docs/deprecations/consumer-code-review), so it can no longer be installed on the free tier. Nothing about its support here changed. Select it with `--reviewer gemini-code-assist`.

## What's actually implemented

Checkable claims, with the honest scope of each:

| Capability | Scope | Where |
|---|---|---|
| Thread-state filtering | `reviewThreads` GraphQL, `isResolved` / `isOutdated`, plus `ADDRESSED_BY_REPLY` for maintainer *"wontfix"* replies | `fetch_gemini_threads.py` |
| Pattern clustering + sibling sweep | Findings cluster by signature and by the shape of the code they anchor to, so one defect described two ways still counts as one pattern. Two-site token sweeps report lines matching the shared tokens; one-site ranged sweeps report duplicate blocks as `mirror` candidates — text-identical by default in every language, comment-insensitive only for Python via stdlib `tokenize`, never across language families. Refuses generic shapes and never reads outside the changed files | `cluster_findings.py`, `sweep_siblings.py` |
| Verification gate | Auto-detects Python / Node (npm, yarn, pnpm, bun) / Rust / Go, per project in a monorepo, and can run on the PR's changed code only. Required-check failure flips the run to `verification: failed`. **`Skip` is an offered menu option** — pick it and there is no gate | `detect_profile.py`, `run_profile.py` |
| Cycle cap | Hard count, agent-scoped: only the agent's own pings consume it. Enforced at the write — `request_rereview.py` counts prior pings and refuses past the cap, rather than trusting the agent to stop | `request_rereview.py` |
| Severity ordering | Parses Codex `![P0]`–`![P3]` badges, `![critical]`–`![low]` image alt text, reviewer-leading plain-text `[P0]`–`[P3]` prefixes, and Copilot's per-review overview (`High severity` … alt text). Unrecognized markers yield `unknown`, kept by default | `thread_severity()`, `cluster_findings._severity()` |
| Head checks (CI) | Reads the head's `statusCheckRollup`: failing and still-running checks, `[required]` from branch protection, and a `gh run view … --log-failed` command per Actions check. **Reported, never fixed.** A red check with nothing else left ends the run as `ci_failed` | `ci_status()`, `format_ci_block()` |
| Churn detection | Each cycle diffs the previous head against the current one and tags new findings that land on lines the loop itself changed. When every new finding is one (cycle 2+), the run stops as `churn` instead of chasing its own fixes | `track_head_and_fix_induced()`, `format_churn_line()` |
| Reviewer passes | Records what each reviewer pass found. A new finding on a line the loop did not change is *late*: the reviewer is still reading the original diff, which spends the cap on a PR that is not churning. Reported in the fetch, the receipt and `--stats`; a run that stops at the cap on late findings says so. A wait that times out names what the reviewer did post but the loop could not read as a review | `record_pass()`, `late_findings()`, `unread_reviewer_posts()` |
| Optional judge | Second-model triage per finding (`false_positive`, `needs_human`, …). Off by default, needs an OpenAI key | `judge.py` |
| Audit trail + local stats | One live-edited PR comment, per-run receipts, per-repo aggregates via `--stats`. Never transmitted | `metrics.py` |
| Zero infrastructure | Stdlib Python + `gh` + `git`. No SDK, no server, no account | all scripts |

**Reproduce the sweep.** [`python3 evals/replay/replay.py`](evals/replay/) runs three captured reviews through the clustering and sweep code: two by Sourcery on [PR #67](https://github.com/OrenAshkenazy/gh-review-loop/pull/67) and one by Codex on [PR #129](https://github.com/OrenAshkenazy/gh-review-loop/pull/129). No network, no arguments, stdlib only. The fixtures are those reviewers' real payloads, copied from the GitHub API rather than written for the demo, and [`evals/replay/README.md`](evals/replay/README.md) says how each was obtained. Where a review flagged two sites, the two differently-worded findings merge into one pattern and the sweep reports 3 unflagged siblings; where it flagged one, there is correctly no sweep.

If you're comparing alternatives, the closest is [pbakaus/agent-reviews](https://github.com/pbakaus/agent-reviews) — broader bot coverage and a nicer CLI, no test gate, no hard round cap, no sibling sweep.

## Verification profiles

On the first cycle with actionable findings, the agent scans for build signals (`pyproject.toml`, `package.json`, `Cargo.toml`, `go.mod`) and offers a short preset menu: **All detected · Changed code only** (or **Tests only**) **· Skip · Customize**. Your pick persists under `profiles["owner/repo"]` in `~/.config/gh-review-loop/preferences.json`; later runs are prompt-free.

Every saved check is a required gate — a failure flips the verify step to `--verification failed`. **`Skip` is remembered** and leaves the loop on ad-hoc verification with no gate; saying *"set up a verification profile for this repo"* re-runs detection and overrides it.

What detection covers:

- **The projects in the repository.** A nested Go module, a web app beside a Go service, a Python tool in a subfolder: each tracked `go.mod`, `package.json`, `pyproject.toml` or `Cargo.toml` gets its own checks in its own directory. Fixture trees (`testdata`, `fixtures`, `vendor`, `node_modules`, …) are not projects. "All detected" is what detection found, not a promise of the whole repository: it keeps at most twelve projects and says how many it left out, and a root justfile with `test`/`lint` recipes is used instead of per-project detection.
- **Your package manager.** Node scripts run with `yarn`, `pnpm` or `bun` when `packageManager` or the lockfile says so. With no `typecheck` script, a `build` that runs `tsc` is used as the type gate.
- **Changed code only.** For a repository whose full suite is too slow to run between a fix and a push, this preset runs `go test` and `go vet` on the packages the PR's changed files belong to, your ESLint script's own options on the files it changed, and a project's suite only when the PR touched that project. It is narrower by design: a change that breaks a package it did not touch is left to CI. When no saved check applies to what changed (a SQL-only PR in a Go repository), the run is recorded as `skipped`, not `passed`.
- **What your CI runs.** Commands your pull-request workflows run that look like local checks (`scripts/ci/self-test.sh`, `go test ./cmd/guard/`) are listed beside the menu as suggestions. They are saved only if you pick them through **Customize**.

```json
{
  "profiles": {
    "owner/repo": {
      "detected_stack": "python",
      "source": "confirmed",
      "working_directory": ".",
      "timeout_seconds": 300,
      "checks": [
        {"name": "tests", "command": "pytest", "required": true},
        {"name": "lint", "command": "ruff check .", "required": true}
      ]
    }
  }
}
```

A check can also carry its own `working_directory` and `timeout_seconds`, and `"scope": "changed"` with a `{packages}` or `{files}` placeholder in its command:

```json
{"name": "tests", "command": "go test {packages}", "required": true, "scope": "changed", "timeout_seconds": 600}
```

## Run metrics and local stats

Ask *"Show review loop stats for this repo"* (or run `--stats`). Metrics are local-only (`~/.config/gh-review-loop/runs.jsonl`), contain repo and PR number but no identity, and are never transmitted.

**Per-run receipt.** The full receipt is delivered to the PR, in the same live-edited comment the loop keeps there — status `RUNNING` per cycle, `DONE` or `STOPPED` at the end:

```
[loop] Summary
Findings fetched: 7
Fixed: 4
Human decision required: 1
Re-review requests used: 2/3 (cap)
Verification: passed
Outcome: clean
Time to clean PR: 12m
```

Your terminal gets one line pointing at it, so a long loop doesn't bury the conversation in repeated receipts:

```
[loop] Summary: findings 7 seen this run · fixed 4 · re-review requests 2/3 · verification passed · outcome clean — full receipt: <link>
```

`findings N seen this run` is cumulative across the run; when findings are still open, the split rides on that count — `open 3 (1 new, 2 carried over)`. If the comment can't be written (no network, no permission, `--dry-run`), the full receipt prints to the terminal instead, so a receipt is never lost.

**Aggregated stats** *(illustrative shape — the numbers below are an example, not measured telemetry)*:

```
Review loop stats — owner/repo
Last 10 runs

Average re-review requests used: 1.8
Average elapsed time to terminal outcome: 9m
Average active time per run: 6m
Clean runs that used the whole cap: 2 of 7
Average reviewer passes to clean: 2.4   (across 7 clean runs that recorded passes)
New findings on re-review: 11   (9 late, on lines the loop did not change; 2 fix-induced)
Findings fixed: 32 of 41
Human decisions needed: 6
Addressed by reply: 9
False positives avoided: 14   (across 6 of 10 judged runs)
Most repeated finding area: tests
```

**Elapsed** is wall-clock including bot waits; **active** is loop processing time only.

## Optional: per-finding judge

A second model can label each finding (`valid_actionable`, `false_positive`, `needs_human`, `explanation_only`, `duplicate`, `already_addressed`) before you spend a cycle on it. Off by default; needs an OpenAI-compatible key. Calls go out over stdlib `urllib` — no SDK dependency.

```bash
python3 "$GGRL_PLUGIN_ROOT/skills/gh-review-loop/scripts/judge_doctor.py" --probe
```

See [`references/judge-eval.md`](plugins/gh-review-loop/skills/gh-review-loop/references/judge-eval.md) for the verdict schema, eval modes, and key setup.

## Configuring the skill

Persistent settings live in `~/.config/gh-review-loop/preferences.json`.

### Set the loop cap

Default is 3 re-review requests per PR. To change it for one run, say so (*"do 4 cycles"*). To change it for good, say *"always use 4 cycles"*, or add the key to the file yourself. Add it to what is already there; the same file holds your verification profiles and judge settings:

```json
"max_rereview_requests": 4
```

<details>
<summary>Set it from a script</summary>

```bash
python3 - <<'PY'
import json
from pathlib import Path

# Resolve like the scripts do: new dir, else the not-yet-migrated legacy dir.
base = Path.home() / ".config" / "gh-review-loop"
legacy = Path.home() / ".config" / "gh-gemini-review-loop"
if not base.exists() and legacy.exists():
    base = legacy
path = base / "preferences.json"
path.parent.mkdir(parents=True, exist_ok=True)
prefs = json.loads(path.read_text()) if path.exists() else {}
prefs["schema_version"] = 2
prefs["max_rereview_requests"] = 4
path.write_text(json.dumps(prefs, indent=2, sort_keys=True) + "\n")
PY
```

Judge settings live in the same file; the script preserves `max_rereview_requests` when saving them.

</details>

### Run it as a workflow's review step

A workflow that owns the PR lifecycle (an orchestrator, a `/goal` run) can call the loop as its review step and keep it from starting on its own:

- **Stand down in the workflow's worktree:** `flow_mode.py stand-down on --by <name>` writes a marker into that worktree's git dir (`GH_REVIEW_LOOP_STAND_DOWN=1` does it for a session). The loop then refuses to start there unless the workflow calls it, or the person explicitly asks.
- **Call it with the workflow's settings:** one fetch with `--flow <name> --max-rereview-requests <rounds left> --reviewer <bot> --reviewer-source confirmed --verify-command "<gate command>"` (plus `--reviewer-reviews-on-push` when the reviewer is a CI job that reviews every push, so the loop never pings it). Every later call for that PR inherits them: the workflow's command replaces the verification profile, no question is asked, outdated threads stay open for the workflow to answer, and the receipt prints in chat instead of on the PR.

Details: [`references/flow-integration.md`](plugins/gh-review-loop/skills/gh-review-loop/references/flow-integration.md).

## How it works

The skill drives a set of small stdlib Python scripts under [`plugins/gh-review-loop/skills/gh-review-loop/scripts/`](plugins/gh-review-loop/skills/gh-review-loop/scripts/). Each is independently runnable and `--json`-clean on stdout with progress on stderr, so you can drive the loop by hand or from CI.

Every write the scripts make to your PR supports `--dry-run`, including the re-review request. The `git push` itself is an ordinary git command run by the agent, not a script write.

## Other install paths

### Agent Skills (`npx skills`)

```bash
npx skills add OrenAshkenazy/gh-review-loop -a claude-code codex
```

The `-a` flag selects target agents; omit it for the interactive picker. Requires a recent `skills` CLI. If `codex` doesn't appear in the picker, update the installer or use the Codex plugin flow above.

### Upgrading

**Claude Code:**

```
/plugin update gh-review-loop
```

**Codex** — plugins come from a marketplace *snapshot*, so refresh the snapshot:

```bash
codex plugin marketplace upgrade gh-review-loop
```

Omit the name to refresh every configured marketplace.

### Upgrading from `gh-gemini-review-loop`

Remove the old **marketplace**, not just the plugin — the stale marketplace entry is what pins you to the old name.

**Claude Code:**

```
/plugin marketplace remove gh-gemini-review-loop
/plugin marketplace add OrenAshkenazy/gh-review-loop
/plugin install gh-review-loop@gh-review-loop
```

**Codex:**

```bash
codex plugin remove gh-gemini-review-loop@gh-gemini-review-loop
codex plugin marketplace remove gh-gemini-review-loop
codex plugin marketplace add OrenAshkenazy/gh-review-loop
codex plugin add gh-review-loop@gh-review-loop
```

Settings, verification profiles, and run history are untouched on both — the first run after upgrading moves `~/.config/gh-gemini-review-loop/` to `~/.config/gh-review-loop/` and leaves a symlink at the old path for older installs.

> **Stuck on an old version?** If your runtime insists you are already current while the [releases page](https://github.com/OrenAshkenazy/gh-review-loop/releases) has moved on, the marketplace is pinned to a branch rather than tracking the default one. Both runtimes let you pin — Claude Code stores it as `ref` in `~/.claude/plugins/known_marketplaces.json`; Codex stores it as `ref` under `[marketplaces.<name>]` in `~/.codex/config.toml`, and accepts `owner/repo@ref` or `--ref` when adding. A pinned entry reports that branch's version as "latest" forever, and refreshing it changes nothing. Check with `codex plugin marketplace list` (Codex) or the config file above (Claude Code), then re-add the marketplace with the commands in this section to track the default branch again.

---

## Feedback wanted

- Which reviewer bot are you on, and does the sibling sweep find real siblings or noise in your codebase?
- Is a cap of 3 the right default, or does your team converge in 2?
- Where does the verification gate get in your way?

Open an [issue](https://github.com/OrenAshkenazy/gh-review-loop/issues) or a [discussion](https://github.com/OrenAshkenazy/gh-review-loop/discussions).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT — see [LICENSE](LICENSE).
