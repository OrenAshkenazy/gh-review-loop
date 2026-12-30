# Changelog

All notable changes to this project will be documented in this file. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **Flow mode and stand-down: run the loop as a workflow's review step.** A
  workflow that owns the PR (dev-flow, a `/goal` run) marks its worktree with
  `flow_mode.py stand-down on --by <name>` (or `GH_REVIEW_LOOP_STAND_DOWN=1`);
  the fetch then exits 3 with `stand_down` and `request_rereview.py` returns
  `status: stand_down` without posting, so the loop never starts by itself
  there. The workflow calls it with `--flow <name>`, which saves a per-PR flow
  block that every later call reads: the rounds the workflow has left (added
  to the requests already posted, since the cap is a total for the PR), `--verify-command` in place of the saved profile (no first-run
  question, the workflow's gate runs once), outdated and addressed threads left
  open for the workflow to answer, and the receipt printed in chat instead of
  posted on the PR. At the cap or a human call the agent stops without asking
  and hands the open findings back: the terminal receipt ends with a
  `Hand-back:` line in place of `Next options:`, and threads fixed in the run
  but still open are counted apart from the unfixed ones. `--fixed-finding`
  now takes what the fetch shows (comment URL, `discussion_r<number>`, thread
  id); it used to match only a fingerprint that is never printed. `--ignore-stand-down` is for an explicit
  ask; `--record-run` clears the block. `--reviewer-reviews-on-push` tells
  the loop the reviewer is a CI job that reviews every push: it waits for the
  push review and never posts a trigger comment (`ping_disabled` when none
  can be awaited), for repositories where the reviewer's mention starts a
  different job.
- **What each reviewer pass found (#124).** Every real fetch folds into one
  entry per session cycle: open findings, new ones, how many of the new sit
  on lines the loop changed (fix-induced) and how many do not, and the
  re-review requests used by then. The receipt shows them as
  `New findings per reviewer pass: 4, 3, 0`, the run record stores them as
  `passes` (counts only), and `--stats` reports clean runs that used the
  whole cap, average reviewer passes to clean, and new findings on re-review
  split into late and fix-induced. Records written before this have no
  `passes` and still count toward the whole-cap line.
- **Late findings.** On cycle 2 or later, a new finding on a line the loop
  did not change (or on a commit the reviewer was asked about twice) means
  the reviewer read more of the original diff than last time. The fetch
  prints `[loop] Late findings: K of N …`, JSON carries
  `loopStatus.lateFindings` (`null` when the two heads could not be
  compared), and a run that stops at the cap with a last pass made only of
  late findings adds a `Cap note:` line to the terminal receipt. Information
  for the cap decision: never a stop, and the cap is unchanged. "Did not
  change" is measured from the run's first fetched head, so a finding on a
  line an earlier cycle changed is not late; neither is one with no line on
  the head (from a review body or a summary, or on a deleted line).
- **A timed-out wait names what the reviewer did post.** A wait ends on a
  review, a thread comment or a review summary; a reviewer answer in any
  other shape used to look like no answer and burn the whole timeout. On
  timeout the wait now lists up to three posts by the reviewer (or another
  login of the same vendor) newer than the request that it did not read as a
  review: top-level comments that are neither a recognised summary nor a
  refusal, and, for a reviewer asked by review request, reviews of a commit
  other than the head. Printed as a `[loop] wait:` block, in JSON as
  `wait.unread`, and kept for `--wait-heartbeat`. A quiet timeout prints
  what it printed before. Codex's sticky "Codex Review Summary" comment is
  listed by what its machine-readable line says (`Codex review state:
  completed on <sha> (the head), no findings`; JSON `codex_state`): a review
  Codex starts on its own and finds nothing in leaves only that comment.

- **Verification profiles cover every project in the repository.** Detection
  used to look for one stack marker at the root, or for folders named
  `tests`, and proposed a single command. It now finds every tracked
  `go.mod`, `package.json`, `pyproject.toml`/`setup.py`/`noxfile.py` and
  `Cargo.toml` outside a fixture tree (`testdata`, `fixtures`, `test-cases*`,
  `vendor`, `node_modules`, …) and gives each project its own checks in its
  own directory: a nested Go module the root's `go test ./...` never visits,
  a web app whose tests sit beside its code. A root holding two stacks gets
  both. A Cargo workspace root runs `cargo test --workspace`, and a crate it
  lists as a member is left to it (an excluded or unlisted crate keeps its
  own checks). A project with nothing to run is not one; more than twelve
  projects keeps the largest and reports `projects_omitted`. A nested
  project reads the configuration above it: the repository's lockfile or
  `packageManager`, `uv.lock`, golangci-lint config.
- **Node checks use the repository's package manager.** `yarn`, `pnpm` or
  `bun` when `packageManager` or the lockfile says so (a workspace member
  reads the lockfile above it), `npm` otherwise. With no typecheck script, a
  `build` script that runs `tsc` is proposed as the type gate. A test script
  that drives a browser (Playwright, Cypress) is not proposed.
- **"Changed code only" preset.** Offered in place of "Tests only" when it
  differs from "All detected". Its checks carry `scope: "changed"`, and
  `run_profile.py` runs them on the pull request's changes (the diff against
  the PR's base, plus uncommitted and untracked files): `go test {packages}`
  and `go vet {packages}` on the Go packages the changed files belong to
  (any file, so an embedded asset or a `testdata` fixture counts; `go.mod`
  or `go.sum` means `./...`), the lint script's own ESLint options on the
  changed files (`eslint --max-warnings 0 --no-warn-ignored {files}` under a
  flat config, where ESLint's own configuration picks which of them it
  lints, inside the script's own targets: `eslint src` stays in `src`; a
  script with no `eslint.config.*`, a second chained tool, an unknown
  option, a glob target, a positive `--max-warnings` or a
  `prelint`/`postlint` beside it stays whole), and a project's
  whole suite only when a changed file belongs to that project. Folders the
  default Go build has no files in are dropped (`go list`). A moved file
  changes both its old and its new package, and one timeout covers all of a
  check's batches. A check no changed file reaches is
  `skipped`; when every check is, the run is `verification: "skipped"` with
  a `reason`, never `passed`. Unknown changes (no resolvable base) run the
  checks on everything and say so. `run_profile.py` takes `--base <ref>`.
- **Per-check `timeout_seconds`**, and Go projects with a golangci-lint config
  get a `golangci-lint run` check.
- **`ci_suggestions`.** `detect_profile.py` lists the single-line `run:`
  steps of the repository's pull-request workflows that read as local checks
  (a known runner or a repository script, no expression, variable, pipe or
  glob). They are shown beside the menu, including for an unknown stack, and
  saved only through "Customize manually".
- **Checks on the head are feedback.** The fetch reads the head commit's
  `statusCheckRollup` (check names, conclusions, `isRequired`, details URLs)
  and prints a `[loop] CI:` block when a check failed or is still running,
  with a `gh run view <id> --repo … --log-failed` command for each failing
  GitHub Actions check. The loop reports the failure and never fixes it;
  when nothing else is left it stops with the new outcome `ci_failed`. An
  incomplete rollup (non-success state with no failing check fetched, or a
  full page of 50 contexts) is named instead of read as green, and every
  non-ready wait exit carries the head's checks. JSON: `loopStatus.ci`,
  `wait.ci`. (`references/ci-checks.md`)
- **Codex's clean receipt ends the wait.** Codex answers a re-review that
  found nothing with a top-level comment (`<!-- codex-review-receipt:v1 -->`,
  "Didn't find any major issues"), not a review; the waiter now reads it as
  the reviewer's answer instead of timing out, and `request_rereview.py`
  answers `already_reviewed_head` for a head it covers.
- **Churn detection.** The fetch records the head it saw; the next fetch
  diffs it against the new head and tags new findings anchored inside those
  hunks as fix-induced (`· on lines this loop changed` in the receipt,
  `fix_induced` in the record, `loopStatus.fixInduced` in JSON). When every
  new finding on cycle 2+ is fix-induced the script prints `[loop] churn:`
  and the loop stops with the new outcome `churn`. (`references/churn.md`)

- **Claude Code is a first-class reviewer.** One vendor (`claude`, REST
  `claude[bot]`) covers the three ways Claude reviews a PR through the Claude
  GitHub App: the hosted Code Review service, the claude-code-action running
  `/code-review --comment`, and a CI job that posts Claude's review summary as
  a PR comment. The loop re-reviews with `@claude review` (the hosted
  service's comment command, which also trips the action's default trigger),
  grades inline findings from their leading 🔴 Important / 🟡 Nit / 🟣
  Pre-existing marker, and reads the hosted review body (`<!-- bhrv:… -->`,
  the still-open items block) and summary comments (`<!-- review:complete -->`,
  "No issues found. Checked for bugs and CLAUDE.md compliance.") as the
  reviewer overview. Claude's reviews name the head commit they cover, so it
  gets Copilot's clean gate: zero threads is not clean until a review or
  summary covers the current head (`cleanBlockedBy: no_review_for_head`), and
  `request_rereview.py` answers `already_reviewed_head` instead of pinging a
  head a push-triggered review already answered. Findings a summary comment
  reports with no inline thread are surfaced as synthetic threads
  (`isSummaryCommentFinding`), graded by the summary's `**Severity**:` field
  or `### <Grade>:` heading. A clean verdict posted as a top-level comment
  ends the reviewer wait, which previously only watched reviews and threads;
  the action's "Claude Code is working…" tracking comment never does.
- **`--reviewer-vendor`.** A login that is not a known vendor's own can be
  bound to a vendor's trigger and formats — a CI job posting Claude's review
  as `github-actions[bot]` is discovered as `Claude Code (as github-actions)`
  (`source: comment`, `vendor: claude`) and selected with
  `--reviewer github-actions --reviewer-vendor claude`. The binding is stored
  with the selection and restored by both scripts; the login keeps its own
  spelling in every author filter, and a vendor's own login cannot be bound
  to another vendor. Design and live evidence:
  `docs/superpowers/specs/2026-10-21-claude-reviewer-design.md`.

### Fixed

- **An unreadable `state.json` is never written over.** Any loop's next write
  used to replace the whole file with its own entry, so other PRs lost their
  flow settings and `run_profile.py` passed on the saved profile again. Writers
  now refuse, and the fetch stops before it reaches GitHub, with one message
  that says how to recover.
- **A PR link typed in another letter case no longer hides the flow's verify
  command.** The entry with the newest flow block is used, and saving a
  flow, clearing it and `--record-run` cover every spelling of the repository
  name.
- **Two loops in one repo no longer run each other's checks.** In flow mode,
  `run_profile.py` took the verify command of the repo's newest active loop,
  so a loop in another worktree could pass on the wrong PR's checks or skip
  its own. It now takes `--pr <number>` and reads that PR's flow block.
  Without `--pr`, it exits 2 when several loops are active and one has a flow
  command. The first-run edit gate no longer blocks a flow's PR because a
  newer loop has no profile.
- **Verification no longer falls back to other checks when it can't tell.**
  With an unreadable `state.json`, `run_profile.py` ran the repo's saved
  profile and could pass without the flow's own command. It now exits 2 and
  runs nothing. The check for several active loops also ignores the letter
  case of the repo name.
- **The Stop hook no longer resolves review threads.** The hook that prints
  a missed cycle summary ran the fetch with its defaults, and the fetch
  resolves outdated and addressed-by-reply threads by default. So the end of
  a turn could resolve threads on GitHub with no agent involved, including
  after a user said "don't resolve", while the docs called the hook
  read-only. With the judge saved as `on_cycle`, the same run also sent the
  findings to the judge a second time. The hook now passes
  `--no-resolve-outdated`, `--no-resolve-addressed-by-reply` and
  `--judge-mode off`; the agent's own fetch still resolves as before.

- **Copilot's quota refusal is read as a refusal.** Copilot answers a request
  it has no quota for with a review of the head ("Copilot was unable to
  review this pull request because the user who requested the review has
  insufficient remaining quota"), not a comment. As an ordinary head review
  it ended the wait as `ready`, left the fetch at `overview_unparseable`, and
  made `request_rereview.py` answer `already_reviewed_head` for a head nobody
  reviewed. The wait now stops on it with the quota block
  (`status: refused`, `source: review`), the fetch reports
  `cleanBlockedBy: reviewer_refused` with `reviewerOverview.refusal`, and the
  refusal no longer stands for the head, so a request posted after the quota
  is restored goes through. Measured on 633 Copilot reviews from three
  repositories: 630 were this refusal and are recognized, the other three
  (excluded files, a runner timeout) are not misread, and none of the 294
  other reviews and 979 comments on the same pull requests is. A review
  body counts as a refusal only when it is the short notice itself and does
  not read as an overview, and the newest review of the head decides.
- **Claude summaries without the marker or the `**Verdict:**` label.** A CI
  job's summary was recognized only by `<!-- review:complete -->` (or the
  hosted markers) and its count only on a `**Verdict:**` line. Summaries that
  end on a bare tally (`**0 Critical, 1 Warning, 2 Suggestions** — Comment`),
  carry the job's own marker (`<!-- claude-…-review-… -->`), or open with "No
  issues found" were not reviews at all: the reviewer was not offered in
  discovery and a reviewed head stayed `no_review_for_head`. They are read
  now; the clean opening only from the selected reviewer. On the last 100
  merged pull requests of two repositories whose jobs write this way,
  recognized summaries went from 0 of 212 to 209 and from 0 of 95 to 95.
- **A summary that only counts its findings is checked against the inline
  threads.** A job with an inline-comment tool posts each finding on its line
  and the tally in the summary. The threads the reviewer opened in that
  review round now account for the count, so the overview is complete and
  the clean gate reads their live state, instead of `overview_unparseable`
  on every such review. The round starts at the reviewer's previous summary
  or at the head's arrival on the PR, whichever is later.
- **A sticky summary is as new as its last edit.** A job that keeps one
  summary comment per pull request and rewrites it on every push left
  `createdAt` at the first run, so the summary never covered a later head.
  Summary comments are dated by `lastEditedAt`, a rewritten summary's
  findings get new ids, and one rewritten with no trigger before the edit
  counts as two unasked reviews for `reviews_on_push`.
- **Inline findings that open with a bold grade are graded.** `**Warning**:
  …`, `**Suggestion:** …` and `⛔ **Critical: …**` now carry their severity,
  so ordering and `--min-severity` apply to them.
- **state.json writes are serialized and atomic.** Every writer now goes
  through `loop_state.mutate_sticky_state`, which reads, applies and writes
  under one file-wide `state.lock`. state.json is rewritten whole, so two
  unlocked writers holding different snapshots erased each other's changes
  (the clobber that moved the cycle stamps and request provenance into
  append-only logs); the lock closes that window for everything that stays
  in the file, including the wait block, fixed markers and judge verdicts.
  The write itself is a rename of a sibling file, so a reader never sees a
  torn file that `load_sticky_state` would read as an empty state. A busy
  or unavailable lock warns once and writes anyway, the old behavior, so it
  can never wedge the loop. The re-review script's per-PR lock uses the
  same primitive.

- **No reviewer configured means no ping.** With nothing persisted and no
  reviewer named, `request_rereview.py` fell back to the suggested vendor and
  posted `@codex review`, even on PRs a CI job's Claude review was covering.
  It now posts nothing and answers
  `reviewer_not_configured`. The fetch in that state no longer reads as a
  Codex selection: it lists the reviewers seen on the PR in
  `reviewerSelection.candidates` (text mode prints them, with the exact
  `--reviewer … --reviewer-vendor …` to select one, before the threads) and
  titles the threads as the unconfigured suggestion's.

- **Claude summaries written as graded paragraphs are read.** A CI job's
  summary that writes each finding as `` `path:line` — **Warning:** … `` (or
  grade first, or as a numbered item) matched neither recognized shape, so
  every such summary read as zero findings, and an approving one as clean. Those paragraphs and items are now findings, graded by their
  label, anchored by their first `path:line` (`:~53` and `(also …)` included).
  The three shapes are read together, each finding once: a summary mixing
  graded items with `### <Grade>:` sections or blob-linked items loses none,
  and a blob link under a graded item is that item's location. Under a risk
  heading, a graded line with no location (`### Risks` → `**Low**:`) is a
  rating, not a finding.
  The verdict's own count (`0 Critical, 1 Warning, 2 Suggestions`) is checked
  against what was read: fewer leaves the overview incomplete for the agent
  to read, so an approving verdict can no longer hide an unread finding.

- **A Claude CI job that reviews every push is not pinged.** The head dedupe
  read only reviews, and the job posts comments, so `already_reviewed_head`
  never fired and every cycle's `@claude review` started a second Claude run
  beside the push review. A summary posted after the head
  reached the PR now answers `already_reviewed_head`; a login whose summaries
  arrived unasked at least twice answers `review_pending`
  (`reason: reviews_on_push`, wait `--after <pending_since>`) instead of
  pinging. That wait is recorded once per head and counts toward the cap like
  a ping, in both the request script and the fetch's `reReviewRequests`; so is
  a push review that answered before the loop asked (the PR's opening review
  stays free). A retry pings once the head's checks have all finished or the
  wait is over 30 minutes old, so a job that failed or never ran cannot hold
  the loop.
  Details: `references/claude-reviewer.md`.

- **The push gate checks the repo the push runs in.** `loop_summary_gate.py`
  resolved the repo from the session's directory, so `cd <clone> && git push`
  from another repo pushed loop cycles without a `--cycle-summary`, and
  `git -C <dir> push` was not recognized as a push at all. Both now resolve the
  repo where the push runs, read as the shell runs the command: each `cd`
  moves from where the previous one left, a `cd` inside a subshell stays
  there, and quoted text (a commit message mentioning `cd` or a push) is
  neither. A directory read off the command that is no repo falls back to the
  session's, never to no check, and every push in one command is checked.

- **A review request GitHub accepts but does not register is refused, not
  stamped.** The first live run (an account without Copilot code review) showed
  the requested-reviewers POST returning 201 with no reviewer added, no pending
  request and no timeline event — and the script reported `posted: true`,
  consumed a cap slot and sent the loop into a wait nothing would end. REST
  cannot tell that apart from a real Copilot request, so after a 201 the
  script reads GraphQL `reviewRequests` (and the head's reviews) back, up to
  three times a second apart, and reports `review_request_rejected` with
  `reason: not_enabled` when the reviewer never appears. A read-back that fails
  is `review_request_uncertain` / `registration_unknown` with nothing recorded.

- **The fetch propagates unknown request provenance.** The write side already
  refused to guess; the fetch still treated a missing or incomplete local
  record as an authoritative empty list, so the loop could display zero cap
  usage and run another fix/push cycle before the write refused. Unknown
  provenance now falls back to the actor filter and sets
  `reReviewCountComplete: false` — unless there is nothing to attribute, where
  zero is exact.

- **Reviewer discovery paginates review authors.** A clean Copilot pass leaves
  no thread, so its review is the only evidence it reviewed; on a PR with more
  than 100 reviews that review fell outside the unpaginated page and discovery
  reported no Copilot candidate. Review authors now come from their own
  paginated query.

- **Missing request provenance fails closed.** An empty local record was
  indistinguishable from a lost or unwritable one, and the counter treats any
  list as authoritative — zero used, so every pushed head could post another
  request past the cap. Unavailable history is now `None`: with no record and
  no candidate requests the count is a verified zero, but with candidate
  requests under the same login it is unknown and nothing is posted
  (`--no-cap-check` is the deliberate override). A state write that fails after
  a successful POST marks the history unusable rather than silently short.

- **The fetch-side cap count admits when it is a lower bound.**
  `review_request_count_complete()` checked only the timeline page, while the
  free-cycle boundary comes from the reviews page: a full page can hide the
  vendor's first completed review, making later requests look free and letting
  the loop run another fix/push cycle before the request script refuses the
  write. Both pages are now checked.

- **`--expect-head` is honored on the comment path, and documented in the
  canonical command.** It guarded only the review-request path, so a Codex ping
  could land before GitHub saw the push and buy a review of the previous
  commit, which the loop would read as this cycle's verdict. The comment path
  now reads the head and posts nothing on a mismatch (`head_mismatch`) or an
  unreadable head (`uncountable_state`), and workflow step 8 passes
  `$(git rev-parse HEAD)`.

- **The free initial Copilot request is not gated on the cap.** With
  `max_rereview_requests: 0`, or with `gh api user` unresolvable, a PR Copilot
  had never reviewed could not get its first request: the count was correct
  (zero) but `used >= cap` still reported `capped`, and the cap's reads ran for
  a request that needs no accounting. The branch is skipped while the vendor has
  no completed review.

- **A pending review never covers the head.** `_reviews_oldest_first()` fed
  `PENDING` reviews into the overview and severity helpers, which
  `head_review()` already excluded: a draft reported as covering the head sent
  the loop to `overview_unparseable` instead of waiting, and a zero-finding
  draft could clear the clean gate before submission.

- **The cap counts the loop's own requests, not yours.** Loop and member act
  under the same `gh` login, so the timeline's actor could not tell a
  loop-issued Copilot request from one clicked in the GitHub UI — three manual
  requests could stop a first run as `capped`. Requests are now recorded
  locally as they are posted (outside the per-run block, so they outlive run
  tracking) and the cap counts those, with the fetch reading the same record so
  the displayed and enforced counts agree.

- **An unreadable PR state is no longer reported as a counting failure.** It
  emitted `uncountable_count`, whose message suggested retrying with
  `--no-cap-check` — a flag consulted after that branch, so the retry took the
  same path and still posted nothing. It is now `uncountable_state`, with no
  bypass advice.

- **A still-pending Copilot request is never doubled.** `STALE_PENDING` fell
  through to a second POST while GraphQL still listed the first request as
  pending, and the design evidence records that producing two reviews. Age
  alone cannot prove abandonment, so the open request is now explicitly
  withdrawn (`cancel_review_request()`) after the cap clears and before the
  repost; a withdrawal that fails posts nothing and reports
  `stale_request_not_replaced`. A dry run withdraws nothing.

- **The loop's workflow routes `review_request_uncertain`.** Step 8 said every
  status means nothing was posted and then captured `created_at`, which the
  uncertain payload deliberately lacks — an agent following it would build a
  broken wait or re-request a review GitHub may have accepted. The uncertain
  status now routes to the delayed state re-read, and `created_at` is captured
  only from a posted result.

- **The clean gate blocks when the overview count exceeds the parsed links.**
  `open_findings` is authoritative and `finding_ids` is only what the parser
  recognized; two reported findings with one parsed link read as clean once
  that link was known. Fewer links than findings now keeps
  `overview_reports_open_findings`.

- **Copilot aliases canonicalize before any filtering.** `--reviewer copilot`,
  `@copilot`, `Copilot` or `copilot-pull-request-reviewer[bot]` kept that
  spelling in the persisted record and in the loop's selection state, while
  GraphQL reports `copilot-pull-request-reviewer`. The loop requested the right
  reviewer and then matched none of its reviews or threads, timing out or
  reporting no feedback. `reviewer_resolver.canonical_login()` now resolves a
  known vendor's alias to its GraphQL login on both the persist and the project
  path; unknown logins pass through untouched.

- **The re-review cap and head dedupe no longer depend on one GraphQL page.**
  `request_state()` read `reviews(last:100)`, which on a PR with more than 100
  reviews can omit the vendor's first completed review (moving the cycle-0
  boundary forward, so capped requests look free) and its review of the current
  head (allowing a redundant request). Reviews and review-request events now
  come from the paginated REST APIs, and an unreadable read refuses instead of
  reporting `ABSENT`.

- **An explicit mention outranks the persisted reviewer.**
  `resolve_reviewer_login()` preferred persisted state, so persisted Copilot
  plus `--review-trigger-mention @codex` sent a Copilot review request, and
  persisted Codex plus `@copilot` posted a comment Copilot never reads. The
  precedence is now explicit login, explicit mention, then persisted state —
  matching `resolve_review_trigger()`.

- **An uncertain review request is reported as unknown, not as unposted.** When
  `gh` loses its connection after GitHub accepts the POST, and the timeline
  reconciliation runs before the event is visible, the result ended in "Nothing
  was posted" and told the caller to re-run — creating the duplicate review the
  state machine exists to prevent. That case is now
  `review_request_uncertain` (`posted: null`, `outcome: "unknown"`) and advises
  a delayed state check.

- **State directory renamed to `~/.config/gh-review-loop`, with automatic
  migration.** `~/.config/gh-gemini-review-loop` was the last remnant of the old
  plugin name, hardcoded independently in six modules and the three hooks.json
  shell guards. `loop_state.state_dir()` is now the single resolver
  (`GGRL_STATE_DIR` wins; else the new dir when it exists; else the unmigrated
  legacy dir), and the first run after upgrading renames the legacy dir and
  leaves a symlink at the old path so plugin versions installed before the
  rename keep reading the same state. Settings, verification profiles, run
  history, and the judge key are untouched: nothing is copied, merged, or
  transmitted. Migration is idempotent and fails open — if either the rename or
  the symlink cannot be created, the legacy dir stays and keeps resolving.

## [0.2.43] - 2026-08-17

Three of the four token/latency issues landed here at once. #88 and #89 were
merged into their stacked base branches rather than into `main`, so their
content reached `main` only when #90 (the stack tip) was merged — see the note
under 0.2.41/0.2.42.

### Changed

- **Skill loads on demand instead of all at once.** `SKILL.md` split from 1,195
  lines to 242, with the deeper material moved to seven `references/*.md` files
  the agent opens only when a run needs them (sweep internals, judge eval,
  receipts, terminal report, resume/recovery, variations, script usage). Worst
  case — every reference opened — is still smaller than the previous
  unconditional load. Closes #84.
- **Reviewer waits cost O(1) agent turns.** A blocking `--wait` run as a
  background task is now the primary mode; the chunked fallback decays 60s →
  300s instead of 60s → 90s. A 30-minute reviewer wait costs 2 turns
  (background) or 7 (fallback) instead of 21. Adds a 60s stderr heartbeat for
  liveness and a typed `WaitTimedOut` so a timeout ends in a relayable block
  rather than a traceback. Closes #85.
- **One receipt, one channel.** The full receipt is written to the sticky PR
  comment (`RUNNING` / `DONE` / `STOPPED`, edited in place) and chat gets a
  single `[loop]` pointer line — roughly 1,700 characters per cycle down to
  ~230. The HARD-GATE verbatim reprint and the push-gate state snapshot are
  gone; the Stop-hook backstop is unchanged. If the comment write fails, or
  under `--dry-run`, the full receipt still prints to stdout, so a receipt is
  never lost. Closes #86.

### Fixed

- The compact receipt line mixed two populations: `findings_fetched` is
  cumulative for the run, but the new/carried split describes only the
  currently-open findings, so a cycle that resolved earlier findings could read
  `findings 4 (1 new, 0 carried over)`, and a clean terminal run
  `findings 4 (0 new, 0 carried over)`. The cumulative count is now labelled
  "seen this run" and the split rides on `open`, where it shares a denominator;
  it is dropped entirely if the counts do not account for the open set.
- Terminal receipts lost their carried-over classification: `--record-run`
  called `clear_run_tracking()` before `prior_finding_fingerprints()` read the
  run block it had just deleted, so every still-open finding on a capped,
  human, or stopped receipt rendered as new. The fingerprints are now captured
  before the terminal branch.

## [0.2.42] - 2026-08-17

No functional change. Release automation fires on PR merge, and #89 was merged
into its stacked base branch rather than into `main`, so this tag is a version
bump over unchanged content. The work it is named for shipped in 0.2.43.

## [0.2.41] - 2026-08-17

No functional change, for the same reason as 0.2.42 (#88 merged into its base
branch). The work it is named for shipped in 0.2.43.

## [0.2.40] - 2026-08-17

### Changed

- **Hooks stop paying for an idle session.** The three bundled hooks are now
  shell guards that exit before spawning Python unless a `loop-active` sentinel
  exists and is younger than a 24h TTL. Measured on an idle session, the two
  PreToolUse gates went from ~277ms to ~12ms per tool call. The gates import a
  new stdlib-only `loop_state.py` rather than the 3,800-line main script, so the
  active path got faster too. `statusMessage` removed from all three hooks — an
  idle session no longer flashes loop status. Closes #83.

### Fixed

- `touch_sentinel()` swallowed `OSError` while its comment claimed the hooks
  would degrade to always spawning Python. The shell guard does the opposite:
  an absent sentinel exits 0, so a run active in `state.json` would silently
  lose its edit gate, push gate and Stop backstop. It now returns `False` on
  failure and the caller warns, naming the guarantees that go quiet. Failing
  open for the loop itself is kept deliberately — a marker that cannot be
  written must never wedge a run.

### Fixed

- Sibling sweeps now fingerprint a single flagged multi-line range and search
  only the PR's changed files for exact normalized copies. These hits are
  reported as `mirror` candidates, distinct from token-intersection matches.
  Closes #77.
- Mirror normalization now respects language-specific comment syntax, preserves
  string contents and Python indentation, and excludes copies overlapping any
  already-flagged line.
- Shape clustering now reads every code line in a reviewer's anchored range,
  with single-line fallback for reviewers that omit range starts. Token-based
  clustering and sibling sweeps require identifier-like shared tokens, so
  punctuation such as `!` and `&&` still constrains matches without making a
  pattern sweepable. Closes #74, #75, and #76.
- Degenerate review clustering now emits an explicit advisory when three or
  more findings all become singleton patterns, making prose-hash fallback
  failures visible before fixes begin in both Markdown and structured JSON
  output and in automatic snapshots. Shape clustering now reads source only
  when the current checkout matches the selected PR repository and head. The
  skill documents a safe manual recovery scoped to the explicitly selected PR.
  Closes #73.

### Changed

- Span-clustering and duplicate-block sweep regressions now use small,
  repository-owned synthetic corpora.
- **Bulletproof judge eval.** The `--judge-mode` path no longer depends on the `openai` SDK or on `OPENAI_API_KEY` being exported in a shell rc file — the two failure modes that wasted the most setup time (broken Homebrew Python, GUI-launched Claude Code not inheriting `~/.zshenv`, `pip install openai` blocked by externally-managed-environment).
  - `judge.py` now POSTs to `chat.completions` via stdlib `urllib`. Zero install step; works on any Python 3.10+. Self-hosted gateways still work via `OPENAI_BASE_URL`. HTTP error bodies surface verbatim so 401s show "Incorrect API key" instead of a generic message.
  - New `key_resolver.py` with tiered key lookup: env var → `~/.config/gh-gemini-review-loop/.env` (chmod 600) → macOS Keychain → Linux `secret-tool`. New CLI: `--set` (interactive or `--from-stdin`), `--print-source` (redacted), `--clear`. Storage default is the OS keystore — keys never sit in shell rc files or `ps` output.
  - `judge_doctor.py` updated: the `[2/5] openai SDK` check is replaced by `[2/5] network reachability` (a TCP probe to `api.openai.com:443`, no key needed). The `[3/5]` key check uses the tiered resolver and reports which source produced the key.
  - README + SKILL.md rewrite the "Setting your `OPENAI_API_KEY`" section around `key_resolver.py --set` as the recommended path. The env-var path stays documented as the escape hatch for CI / power users. Closes #23.

### Added

- **Persistent configurable re-review cap.** End users can set `max_rereview_requests` in `~/.config/gh-gemini-review-loop/preferences.json`; `--max-rereview-requests` still overrides it for one manual invocation. Defaults remain 3 cycles.
- **Optional end-user OpenAI judge (`--judge-mode`).** Per-finding labels (`valid_actionable` / `false_positive` / `needs_human` / `explanation_only` / `duplicate` / `already_addressed` + `severity_override` + `recommended_action`) so users can quickly see what's worth fixing on their own PRs. Default mode is `off` — nothing is sent to OpenAI until the user opts in. The script (`fetch_gemini_threads.py`) is the single source of truth: it reads `~/.config/gh-gemini-review-loop/preferences.json` on every invocation and combines that with the `--judge-phase {cycle,complete}` the agent supplies. New flags: `--judge-mode {off,on_cycle,on_complete,once}`, `--judge-phase`, `--judge-model`. New file: `plugins/.../scripts/judge.py` (ships in the install). Judge is read-only — it never resolves threads, posts comments, or pushes. Graceful skip when `OPENAI_API_KEY` / `openai` SDK missing, with a structured `{"status":"skipped","skip_reason":"..."}` in the JSON output. Privacy boundary documented in README + SKILL.md.
- **Maintainer-side Layer B finding-quality eval.** Cross-vendor LLM-as-judge (OpenAI `gpt-4o-mini` by default) rates each Gemini Code Assist finding as `useful` / `false-positive` / `borderline` / `dup` and compares against a hand-labeled corpus. Initial corpus: 11 findings from this repo's own PRs (#6–#9), ~91% useful by hand-label.
  - Maintainer side: `evals/` directory (judge, runner, fixtures, 32 hermetic tests, README).
  - Reporting: weekly CI workflow (`.github/workflows/eval-weekly.yml`) can commit a rendered report to `evals/results/latest.md` + `evals/results/YYYY-QQ.md` (per-quarter history) and update a rolling per-quarter tracking Issue for maintainer notifications.
  - Public README calibration copy is intentionally deferred until the reporting path is ready. End-user installs never ship the maintainer eval or call OpenAI for this maintainer-side workflow.
  - All cycle-3 hardening from the original PR #13 stack already baked in: API try/except → JudgeError, `--samples` validation, `request_timeout` (30s default), per-finding JudgeError tolerance, `majority_judge_label` empty-safe, explicit utf-8 I/O, `--report` parent dir, structured skip when key/SDK missing.

### Changed

- **Listing readiness pass for claudemarketplaces.com.** Added per-plugin `author` field (with email) to `.claude-plugin/marketplace.json` and the plugin's own `plugin.json`. README restructured around the solo-builder / small-team workflow: prerequisites, two-step install, natural-language usage examples, "Why This Plugin", optional judge eval, configuration, and advanced manual invocation. Removed stale top-of-repo `SKILL.md` and `scripts/` artifacts left over from the P2 plugin restructure — they were local-only (never tracked in git) but could confuse a fresh `git clone`.
- **Sharpened `.claude-plugin/marketplace.json` metadata for claudemarketplaces.com indexing.** Marketplace-level and plugin-level descriptions now position the plugin for solo builders and small teams using Claude Code, while retaining the technical differentiators: thread-state awareness, severity filtering, hard 3-cycle cap, stale/addressed-by-reply handling, and sticky receipts. `tags` expanded to 7 (added `sticky-receipt`, `severity-aware`). `keywords` expanded to 9 (added `sticky-receipt`, `severity-aware`, `addressed-by-reply`, `auto-resolve`, `dry-run`) to improve hit-rate against search queries.

### Added

- **Sticky receipt** (`--sticky-receipt`). Maintains one comment per PR that the script edits in place across loop invocations, instead of accreting a new comment per cycle. State persists in `~/.config/gh-gemini-review-loop/state.json` (override with `GGRL_STATE_DIR`). Discovery fallback: if the local state file is missing, the script scans PR comments for an embedded marker and re-attaches to the existing receipt. New `--receipt-status {running,done,stopped}` flag tags the header so PR watchers can see loop phase at a glance. Pairs with the in-chat Progress Narration for end users who want visibility outside the terminal.
- **Release automation** (`.github/workflows/release.yml`). On every PR merge to `main`, the workflow bumps `plugins/gh-gemini-review-loop/.claude-plugin/plugin.json` per the PR's `release:major` / `release:minor` / `release:patch` label (default patch, opt-out via `release:skip`), tags the commit, and creates a GitHub Release whose body is the merged PR's description verbatim. Aborts cleanly if the target tag already exists. Sibling workflow `setup-labels.yml` (manual `workflow_dispatch`) creates the four `release:*` labels in fresh forks.
- **CONTRIBUTING.md** documents the label semantics, release-notes flow (PR body → GitHub Release body), local lint/test commands, and the stacked-PR footgun we hit earlier.
- **Progress Narration** section in SKILL.md. Requires the agent to emit one-line status updates (`[loop] cycle N/3 — <phase>`) at each phase transition during the loop. No code change — pure agent-instruction layer. Eliminates the "silent loop feels broken" UX problem in interactive sessions.
- `--min-severity {critical,high,medium,low}` flag and `filter_by_min_severity()` helper. Drops actionable threads below the chosen severity. By default, threads with no Gemini priority marker (`unknown`) are kept; pass `--drop-unknown-severity` to remove them too.
- `filter_by_min_severity` now accepts `min_severity=None`, enabling `--drop-unknown-severity` to be used independently of `--min-severity` (closes a silent no-op).
- **Variations** section in SKILL.md mapping common user phrasings ("only fix high severity", "audit-only run", "be persistent") to the right script flag combinations. Makes agent dispatch deterministic.
- 8 new pytest cases for `filter_by_min_severity` (covering each severity threshold, unknown handling, stability, empty input). Test count: 36 → 44.

### Changed

- README rewritten around the solo-builder / small-team workflow, with install and natural-language usage up front and configuration details moved lower in the document.

## [0.1.0] - 2026-05-24

First publishable release. Packaged as a Claude Code plugin marketplace.

### Added

- **Plugin packaging.** Repo is now a single-plugin marketplace (`.claude-plugin/marketplace.json`, `plugins/gh-gemini-review-loop/.claude-plugin/plugin.json`). Install via `/plugin marketplace add OrenAshkenazy/gh-gemini-review-loop` then `/plugin install gh-gemini-review-loop@gh-gemini-review-loop`.
- `ADDRESSED_BY_REPLY` detection and auto-resolution. Unresolved threads where a non-bot maintainer posted a substantive (≥30 char) reply are treated as deliberate deferrals; the loop never re-attempts those fixes and resolves the threads via GraphQL on the next pass.
- `--dry-run` flag. All GraphQL mutations (`resolveReviewThread`, `gh pr comment` for receipts) route through a single choke point that logs intended writes to stderr instead of executing.
- Pagination guard. Warns when `reviewThreads` / `reviews` / PR comments hit the 100-item page limit or when per-thread comments hit 50, surfacing silent data loss on large PRs.
- Severity-aware ordering. Parses Gemini's priority image markers (`critical` / `high` / `medium` / `low`) and orders actionable threads with critical first.
- Agent-scoped cycle counter. Auto-detects the agent's GitHub login via `gh api user` and only counts re-review requests posted by that login toward the 3-cycle cap. Humans pinging Gemini no longer consume cycles. Override with `--agent-login NAME`, opt out with `--no-agent-filter`.
- `--post-receipt` flag. Posts a one-comment audit trail to the PR: cycles used, threads resolved, threads pending, severity breakdown.
- Pytest suite (36 tests) covering all pure functions: `parse_pr_url`, `is_addressed_by_reply`, `filter_threads`, `thread_severity`, `sort_by_severity`, `severity_counts`, `rereview_requests`, `pagination_warnings`, `thread_fingerprint`, `render_receipt`.
- GitHub Actions CI: ruff + py_compile + pytest on Python 3.10 / 3.11 / 3.12.
- MIT LICENSE.

### Changed

- `--ignore-loop-limit` renamed to `--resolve-past-cap` (old name was misleading; only re-enabled resolution past the cap, didn't ignore the cap entirely). Old flag retained as a hidden deprecated alias.
- SKILL.md description tightened from ~440 chars to ~270 chars while preserving trigger phrases.
- Script path in SKILL.md uses `$CLAUDE_PLUGIN_ROOT/...` so the same skill works under both plugin install and legacy `~/.claude/skills/` install.

### Fixed

- Markdown renderer now displays the addressed-by-reply count alongside outdated and actionable counts.

[Unreleased]: https://github.com/OrenAshkenazy/gh-review-loop/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/OrenAshkenazy/gh-review-loop/releases/tag/v0.1.0
