# Running inside a calling workflow (flow mode and stand-down)

Load this when a fetch prints `[loop] flow mode (...)` or `stand_down`, or when a workflow (dev-flow, a `/goal` run, any orchestrator) calls the loop as its review step.

## Stand-down: no auto-start inside a flow's worktree

A workflow that owns the PR lifecycle marks its worktree so the loop never starts by itself there:

```bash
python3 "$GGRL_PLUGIN_ROOT/skills/gh-review-loop/scripts/flow_mode.py" stand-down on --by "<flow name>"   # off | status
```

The marker lives in the worktree's own git dir (`$(git rev-parse --absolute-git-dir)/gh-review-loop-stand-down`), so it covers that worktree only and leaves with it. `GH_REVIEW_LOOP_STAND_DOWN=1` in the environment does the same for a whole session.

While a stand-down is set and the PR has no flow block, `fetch_gemini_threads.py` prints `stand_down` and exits 3, and `request_rereview.py` returns `status: stand_down` without posting. Agent rule: on `stand_down`, stop at once, start nothing, and say one line. The flow decides when the loop runs. Pass `--ignore-stand-down` only when the person explicitly asks for the loop on this PR.

## Flow mode: the flow calls the loop with its own settings

The flow starts the loop with one fetch; every later call for that PR (fetches, waits, `request_rereview.py`, `run_profile.py`, the hooks) reads the saved flow block:

```bash
python3 "$GGRL_PLUGIN_ROOT/skills/gh-review-loop/scripts/fetch_gemini_threads.py" --pr <URL> \
  --flow <flow name> --max-rereview-requests <rounds the flow has left> \
  --reviewer <bot login> --reviewer-source confirmed [--reviewer-reviews-on-push] \
  --verify-command "<the flow's gate command with its arguments>" [--verify-timeout <seconds>]
```

| Setting | Effect in flow mode |
|---|---|
| `--max-rereview-requests N` | The rounds the flow has left, across all its reviewers. The first fetch adds the requests already posted on the PR and saves that total as the cap, also for `request_rereview.py`, so a second call on the same PR still gets its rounds. Repeating the same `N` keeps the total; a different `N` is a new hand-over. `0` means fix and verify once, request no re-review. |
| `--reviewer … --reviewer-source confirmed` | No reviewer question. |
| `--reviewer-reviews-on-push` | The reviewer reviews every push by itself (a CI job). The loop never posts a trigger comment: `request_rereview.py` waits for the push review (`review_pending`, counted as the cycle), or returns `ping_disabled` when none can be awaited. Use it where the reviewer's mention starts a different job, such as one that edits the branch. |
| `--verify-command` | Replaces the saved profile for this PR: `run_profile.py` runs it as the one required check (no shell, repo root, default timeout 3600 s), and the first-run profile gate does not block edits. The flow's push guard sees its own gate run on the exact commit, so tests run once. |
| (always) | Outdated and addressed-by-reply threads stay open: the flow replies with the fixing SHA, then resolves. |
| (always) | No receipt comment on the PR: `--cycle-summary` and `--record-run` print the full receipt in chat. |

`--record-run` clears the flow block with the rest of the run. Show the block with `flow_mode.py show --repo OWNER/REPO --pr N`.

## How the agent runs a flow-mode loop

- Same workflow as SKILL.md: fetch, fix, verify, commit, push, re-review, wait, record. Verify with `run_profile.py <owner/repo> <repo_root> --pr <number>`; it picks up the flow's command for that PR. Always pass `--pr`: another worktree of the repo can have its own loop running, and without it the runner exits 2 rather than guess whose checks to run. It also exits 2 when `state.json` can't be read, and the fetch refuses to start: follow the message. Moving the file away drops every PR's flow block, so each running flow repeats its fetch above with all its settings before it verifies.
- **Commit before verifying** when the flow's command records a pass for the exact commit (a gate behind a push guard): fix, commit, verify, then push that commit; a fix to the fix is a new commit and a new verify. Run a verify that can outlast a foreground call in the background.
- `ping_disabled` is a stop: hand back, never post the mention yourself.
- **Never ask.** The flow is unattended or asks its own questions. At the cap with findings still open, or on a human-decision finding, stop without asking: `--record-run --outcome capped` (or `human`), then hand back to the flow what that call prints: the `[loop] Summary`, its `Hand-back:` line (in place of `Next options:`) and `Findings`. Mark each fix with `--fixed-finding <comment URL>` in that call: its thread is still open, and the line then counts it apart from the unfixed ones (`· fixed in this run, thread still open`). The flow parks or decides them.
- Do not resolve threads the flow answers. Reply in a thread only when the flow asked the loop to.
- The flow's own push guard and gate rules apply on top of the loop's: run the push as the flow requires.

## Calling it from a flow: checklist

1. On worktree creation: `flow_mode.py stand-down on --by <flow>` in that worktree.
2. After the PR opens (and its own pre-PR reviewers ran): start the loop with the flow-mode fetch above, passing the rounds left.
3. Read the terminal `[loop] Summary`: `clean` → go on to the merge gate; `capped`/`human`/`no_progress`/`ci_failed`/`churn` → park or decide the open findings the loop handed back.
4. Worktree removal removes the marker with it.
