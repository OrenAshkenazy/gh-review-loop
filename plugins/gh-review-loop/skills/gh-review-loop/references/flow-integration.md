# Running beside or inside a flow (a `/goal` run, a team's dev flow)

A flow that has its own review step and this loop would both fix the same threads. Load this when a script prints `[loop] stand_down:`, or when a flow calls the loop as its review step.

## Stand down: no start by itself while a flow run is active

The flow writes a marker when its run starts and removes it at the end. Either signal is enough:

- the file `gh-review-loop-stand-down` in the worktree's git directory: `"$(git rev-parse --absolute-git-dir)/gh-review-loop-stand-down"`. It covers one worktree, is never committed, and any process working in that worktree sees it. Its content is not read.
- the environment variable `GGRL_STAND_DOWN` set to `1`, `true`, `yes` or `on`.

`python3 "$GGRL_PLUGIN_ROOT/skills/gh-review-loop/scripts/stand_down.py"` prints the state and the marker path.

While a signal is on, `fetch_gemini_threads.py` and `request_rereview.py` print `[loop] stand_down: …` and exit 0 before reading or writing anything on GitHub (`--json`: `standDown`, or `status: "stand_down"`). On that line: stop, do not start the loop, do not ask, and say nothing more about it. The PR's review belongs to the flow.

Pass `--requested` to both scripts, on every call, only when the run was asked for by name: the user said to run this loop, or the flow's own instructions name it as the review step. A PR that was just opened is not a request. A marker left behind by a crashed run keeps the auto-start off until someone deletes the file; a run asked for by name still works.

## Called by a flow as its review step

The flow passes its settings on every call. Nothing below is saved between runs.

| The flow decides | Pass |
|---|---|
| The run is its review step | `--requested` (both scripts) |
| Fix rounds left | `--max-rereview-requests <total>` (both scripts), where total = the requests this loop already posted on the PR + the rounds left. The cap is a total for the PR, not an allowance for this call: read the posted count once, from the first fetch's `Re-review requests:` line (0 on a new PR), add the rounds left, and pass that same total on every call of this step. One round is one push plus one re-review request. The flow keeps the count across its own reviewers |
| Nobody answers questions | `--unattended` on the fetch |
| Reviewer | `--reviewer <login> --reviewer-source confirmed` (`references/reviewer-selection.md`) |
| Verification | `--verify-command '<command>'` on the fetch, and run it with `run_profile.py <owner/repo> <repo_root> --command '<command>'` |
| Thread cleanup stays with the flow | `--no-resolve-outdated --no-resolve-addressed-by-reply` |

**`--unattended`.** Never ask and never raise the cap. Wherever this skill says to ask (the cap, a truncated sweep, an unclear finding, a reviewer or profile choice), take the stop instead. At the cap, or on any other stop, run `--record-run --unattended` with the outcome: the summary ends with a `Hand-back:` line in place of `Next options:`, and stdout carries that line plus the `Findings` block (URL, file and line, severity), not only the receipt pointer. Mark each finding you fixed with `--fixed-finding <discussion_r number or comment URL>`: a thread the flow resolves itself is still open on GitHub after its fix, and the hand-back then counts it as fixed, not as open work. Give the caller that output and stop. What happens to them is the flow's rule, not this loop's.

**`--verify-command`.** It replaces the profile for this run, saved or not (SKILL.md's Verification Profile section says the same). The fetch prints the command and the exact `run_profile.py … --command` line in place of the profile blocks, and the first-run profile question is skipped: the edit gate does not wait for a saved profile during this run. The runner executes the command once from the repo root as one required check, without a shell, with a timeout of `--timeout` seconds (default 1800), and exits 1 when it fails. Feed its output to `--verification` and `--verification-details` as for a profile. No profile is saved or changed.

A command that checks the committed head (a gate script that records a pass for the exact commit): commit first, then run it, then push. On a failure, fix in a new commit and run it again; never push a head the command did not pass on.
