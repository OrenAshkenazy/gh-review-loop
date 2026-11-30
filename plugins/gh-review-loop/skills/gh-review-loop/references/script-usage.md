# Script usage catalog

Resolve `$GGRL_PLUGIN_ROOT` first (see SKILL.md — run as its own Bash call). All commands below assume it is exported.

```bash
# Default fetch: resolves outdated reviewer threads AND addressed-by-reply
# threads (substantive non-bot reply, >=30 chars) before printing current
# feedback; the cap does not block this cleanup. Delta mode: threads unchanged
# since the previous cycle collapse to one line; any change renders full. The
# output ends with the profile-intro + planned-verification blocks (relay them).
python3 "$GGRL_PLUGIN_ROOT/skills/gh-review-loop/scripts/fetch_gemini_threads.py"

# Full render, ignoring the delta baseline. Use once after a resumed session
# or context compaction to re-establish the baseline; diff hunks keep the
# standard truncation cap.
python3 "$GGRL_PLUGIN_ROOT/skills/gh-review-loop/scripts/fetch_gemini_threads.py" --full

# Wait for the first review (cycle 1). No --after → returns as soon as
# activity is present, with no settle period.
python3 "$GGRL_PLUGIN_ROOT/skills/gh-review-loop/scripts/fetch_gemini_threads.py" --wait

# Wait for a NEW reviewer response after a re-review request (cycle 2+).
# --after <request timestamp> ignores prior-cycle activity and waits until the
# new review has been quiet for --quiet-period, so the fetch is unlikely to
# read a half-posted re-review (a stability check, not a guarantee).
# PRIMARY USE: a BACKGROUND Bash task on runtimes with task completion
# notifications (Claude Code) — one turn per wait. It writes a liveness
# heartbeat to stderr every ~60s; refusals and timeouts end the captured
# output with a deterministic relayable block (exit 0).
python3 "$GGRL_PLUGIN_ROOT/skills/gh-review-loop/scripts/fetch_gemini_threads.py" \
    --wait --after "$REREVIEW_AT" --timeout 1800

# Chunked wait (fallback for runtimes without background-task completion
# notifications, e.g. Codex): return within the chunk with a deterministic
# status instead of blocking. Relay the one-line heartbeat verbatim, then run
# the next chunk with the suggested next_wait_seconds (60s, then 300s, then 900s).
python3 "$GGRL_PLUGIN_ROOT/skills/gh-review-loop/scripts/fetch_gemini_threads.py" \
    --wait --after "$REREVIEW_AT" --wait-chunk-seconds 60

# After a --format json chunk, render the human heartbeat for relay:
python3 "$GGRL_PLUGIN_ROOT/skills/gh-review-loop/scripts/fetch_gemini_threads.py" \
    --wait-heartbeat

# Request reviewer re-review via the script-owned helper.
# Parse JSON stdout and capture `created_at` as REREVIEW_AT.
python3 "$GGRL_PLUGIN_ROOT/skills/gh-review-loop/scripts/request_rereview.py" \
    --repo OWNER/REPO --pr PR_NUMBER \
    --review-trigger-mention "$REVIEW_TRIGGER_MENTION" --json
# Copilot (persisted trigger_kind: review_request): same command without the
# mention; it posts a GitHub reviewer request, not a comment. Add
# --expect-head "$(git rev-parse HEAD)" to refuse if the PR head moved.

# Render the profile-intro / planned-verification blocks for relay. The default
# fetch already appends both (JSON: humanBlocks.profileIntro/.plannedVerification),
# so with a saved profile these are out-of-band only. First run for a repo: the
# fetch emits a regenerate notice instead (humanBlocks.profileBlocksProvisional
# true, plannedVerification empty) because the profile decision lands after
# it. Save the profile, then run these two to get the real blocks.
python3 "$GGRL_PLUGIN_ROOT/skills/gh-review-loop/scripts/fetch_gemini_threads.py" \
    --profile-intro --repo OWNER/REPO
python3 "$GGRL_PLUGIN_ROOT/skills/gh-review-loop/scripts/fetch_gemini_threads.py" \
    --planned-verification --repo OWNER/REPO

# Run the verification profile (feed its JSON into --verification-details).
# --base is optional: the ref changed-code checks compare with.
python3 "$GGRL_PLUGIN_ROOT/skills/gh-review-loop/scripts/run_profile.py" owner/repo /path/to/repo \
    [--base origin/<baseRefName>]

# Read-only fetch (no GraphQL mutations)
python3 "$GGRL_PLUGIN_ROOT/skills/gh-review-loop/scripts/fetch_gemini_threads.py" \
    --no-resolve-outdated --no-resolve-addressed-by-reply

# Dry-run all resolutions (logs intended writes to stderr without calling GraphQL)
python3 "$GGRL_PLUGIN_ROOT/skills/gh-review-loop/scripts/fetch_gemini_threads.py" --dry-run

# Specific PR URL
python3 "$GGRL_PLUGIN_ROOT/skills/gh-review-loop/scripts/fetch_gemini_threads.py" \
    --pr https://github.com/OWNER/REPO/pull/123

# JSON for automation (stdout is machine JSON only; logs go to stderr)
python3 "$GGRL_PLUGIN_ROOT/skills/gh-review-loop/scripts/fetch_gemini_threads.py" --format json

# Include outdated, resolved, or addressed-by-reply threads (history investigation)
python3 "$GGRL_PLUGIN_ROOT/skills/gh-review-loop/scripts/fetch_gemini_threads.py" \
    --no-resolve-outdated --include-outdated --include-resolved --include-addressed-by-reply

# Discover and persist a reviewer bot
python3 "$GGRL_PLUGIN_ROOT/skills/gh-review-loop/scripts/fetch_gemini_threads.py" \
    --list-reviewers --format json
python3 "$GGRL_PLUGIN_ROOT/skills/gh-review-loop/scripts/fetch_gemini_threads.py" \
    --reviewer coderabbitai --reviewer-source confirmed --reviewer-name CodeRabbit \
    --review-trigger-mention @coderabbitai

# A CI job that posts Claude Code's review summary under its own login
# (discovery shows it as "Claude Code (as github-actions)", vendor: claude):
# bind the login to Claude's trigger and formats. Stored with the selection.
python3 "$GGRL_PLUGIN_ROOT/skills/gh-review-loop/scripts/fetch_gemini_threads.py" \
    --reviewer github-actions --reviewer-vendor claude --reviewer-source confirmed

# Reset reviewer selection for this PR
python3 "$GGRL_PLUGIN_ROOT/skills/gh-review-loop/scripts/fetch_gemini_threads.py" --reset-reviewer
```

The script emits `warning: ... hit page limit ...` to stderr if any GraphQL page maxes out (review threads, reviews, PR comments, or comments within a thread) — older items may be silently missing.

# Wait outcome handling (both modes)
# Statuses: waiting, settling, ready (same call returns the threads),
# timed_out, refused.
# - refused, kind: withdrawn -> terminal: record --outcome human --gemini-unconfirmed.
# - refused, kind: quota_exhausted -> ask the user now: stop the loop, or
#   upgrade/add credits and retry. Retry = re-run the same wait (comment
#   vendors; do NOT re-request), or a fresh request_rereview.py request then
#   --wait --after its created_at (review-request vendors, e.g. Copilot: the
#   refusal is the head's review and answers every wait until re-requested).
# - timed_out -> record --gemini-unconfirmed; do not guess clean. Say the wait
#   timed out — never invent feedback. A `[loop] wait:` block (JSON:
#   wait.unread) lists reviewer posts the loop could not read as a review.
#   Open each first: one that is its verdict on this head is the answer
#   (--gemini-confirmed, URL in --outcome-reason; tell the user the format
#   went unread). Otherwise record unconfirmed.
