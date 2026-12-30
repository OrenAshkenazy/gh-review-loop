#!/usr/bin/env python3
"""Fetch thread-aware AI reviewer comments for a GitHub PR."""

from __future__ import annotations

import argparse
import dataclasses
import datetime as _dt
import hashlib
import json
import re
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Make the script's own directory importable so `from judge import ...` works
# when this script is invoked directly (e.g. `python3 .../fetch_gemini_threads.py`).
# Under `/plugin install` both files live in the same scripts/ directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import metrics  # noqa: E402 — sibling module, pure/stdlib-only
import cluster_findings  # noqa: E402 — sibling module, pure/stdlib-only
import reviewer_resolver  # noqa: E402 — sibling module, pure/stdlib-only
import review_vendors  # noqa: E402 — sibling module, pure/stdlib-only
from loop_color import color_loop, colors_enabled  # noqa: E402 — sibling module
from loop_state import (  # noqa: E402 — sibling module, stdlib-only
    any_active_run,
    clear_sentinel,
    find_active_run,  # noqa: F401 — re-exported; hooks/tests import via this module
    load_sticky_state,
    migrate_legacy_state_dir,
    mutate_sticky_state,
    resolve_current_repo,
    save_sticky_state,  # noqa: F401 — re-exported; tests seed state via this module
    sentinel_path,
    state_dir,
    sticky_state_path,  # noqa: F401 — re-exported; hooks/tests import via this module
    summary_is_stale,  # noqa: F401 — re-exported; hooks/tests import via this module
    touch_sentinel,
)
from loop_state import safe_int as _safe_int  # noqa: E402
import loop_state  # noqa: E402
import flow_mode  # noqa: E402 — sibling module, stdlib-only


# There is no default reviewer. An unconfigured PR resolves to "none configured"
# and the loop asks; see resolve_reviewer_selection(). These name the reviewer
# the loop may *offer*, which is a ping-first vendor so that accepting the offer
# starts a real cycle instead of a wait.
SUGGESTED_PROVIDER_NAME = review_vendors.SUGGESTED_VENDOR.display_name
SUGGESTED_AUTHOR = review_vendors.SUGGESTED_VENDOR.login
SUGGESTED_REVIEW_TRIGGER_MENTION = review_vendors.SUGGESTED_VENDOR.mention

# Back-compat aliases: --author's argparse default and the re-review trigger
# regex still need a concrete value to fall back on.
DEFAULT_PROVIDER_NAME = SUGGESTED_PROVIDER_NAME
DEFAULT_AUTHOR = SUGGESTED_AUTHOR
DEFAULT_REVIEW_TRIGGER_MENTION = SUGGESTED_REVIEW_TRIGGER_MENTION
DEFAULT_REREVIEW_LIMIT = 3


def _review_trigger_re(mention: Any) -> re.Pattern[str]:
    if not isinstance(mention, str):
        mention = DEFAULT_REVIEW_TRIGGER_MENTION
    mention = mention.strip() or DEFAULT_REVIEW_TRIGGER_MENTION
    if not mention.startswith("@"):
        mention = f"@{mention}"
    return re.compile(
        rf"{re.escape(mention)}(?![\w-]).*\breview\b",
        re.IGNORECASE | re.DOTALL,
    )


REREVIEW_TRIGGER_RE = _review_trigger_re(DEFAULT_REVIEW_TRIGGER_MENTION)

# Gemini prefixes inline review comments with a priority image whose alt text
# is the severity. Example: ![high](https://www.gstatic.com/codereviewagent/high-priority.svg)
SEVERITY_RE = re.compile(r"!\[(critical|high|medium|low)\]", re.IGNORECASE)

# Codex marks findings with a shields.io priority badge whose alt text is the
# priority. Example: ![P2 Badge](https://img.shields.io/badge/P2-yellow...)
CODEX_PRIORITY_RE = re.compile(r"!\[(P[0-3])(?:\s+Badge)?\]", re.IGNORECASE)
# Some reviewers prefix findings with a plain [P0]–[P3] text marker.
PLAIN_PRIORITY_RE = re.compile(r"\A(?:[ \t]*\r?\n)* {0,3}\[(P[0-3])\](?=\s|$)", re.IGNORECASE)
CODEX_PRIORITY_TO_SEVERITY = {
    "p0": "critical",
    "p1": "high",
    "p2": "medium",
    "p3": "low",
}
SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3, "unknown": 4}

# Copilot puts severities in its review *overview* (the review body), one list
# item per finding, each with an icon whose alt text is the severity and a
# link to the inline thread's discussion anchor. The inline comments carry no
# marker. Example item (picture sources elided):
#   - <picture>…<img … alt="High severity" …></picture> [Title](#discussion_r4208919854) · New
COPILOT_OVERVIEW_MARKER = review_vendors.COPILOT_OVERVIEW_MARKER
COPILOT_FINDING_RE = re.compile(
    r'alt="(?P<severity>critical|high|medium|low)\s+severity"[^\n]*?'
    # The title may itself contain brackets (`arr[i]`, `[Authorize]`), so it
    # is matched lazily up to the `](…#discussion_r` that ends it. The link
    # is a bare fragment in older overviews and an absolute PR URL in current
    # ones (live, 2026-10-16), so an optional URL precedes the fragment.
    r"\[(?P<title>[^\n]*?)\]\((?:https?://[^\s)#]+)?#discussion_r(?P<id>\d+)\)",
    re.IGNORECASE,
)
COPILOT_SEVERITY_ICON_RE = re.compile(
    r'alt="(critical|high|medium|low)\s+severity"', re.IGNORECASE
)
COPILOT_ASSESSMENT_RE = re.compile(r"^#{1,6}[ \t]+(?P<assessment>.+?)[ \t]*$", re.MULTILINE)
# The open count, as Copilot has written it (live corpus, one organization,
# 2026-09..10): "**0 open findings**" / "<strong>2 open findings</strong>"
# (October 7-16), "<strong>14 open issues</strong>" and "**No open issues** 🎉"
# (October 17), and before that "<summary><strong>Open (1)</strong></summary>"
# with "**Findings:** None" on a clean review.
COPILOT_OPEN_FINDINGS_RE = re.compile(
    r"(?:<strong>|\*\*)(?:(?P<count>\d+)|(?P<none>No)) open (?:findings?|issues?)(?:</strong>|\*\*)",
    re.IGNORECASE,
)
COPILOT_OPEN_LEGACY_RE = re.compile(
    r"<strong>Open \((?P<count>\d+)\)</strong>|\*\*Findings:\*\* (?P<none>None)\b", re.IGNORECASE
)
# Match approval phrasing only; enumerating every way Copilot can decline would
# miss one, and an unrecognized decline read as approval dismisses a review.
# Informational either way: the clean gate reads open_findings, not this.
COPILOT_APPROVING_RE = re.compile(
    r"^(ready to approve|approval recommended|approved?|lgtm|looks good)\b", re.IGNORECASE
)
# What the agent should do for each `cleanBlockedBy` reason (spec §5.3).
CLEAN_BLOCKED_HINTS = {
    "no_review_for_head": (
        "{reviewer} has not reviewed the current head; request a review if none "
        "is pending, then wait, before calling this PR clean."
    ),
    "overview_unparseable": (
        "{reviewer} reviewed the current head but its overview could not be read; "
        "decide from the threads and the review itself, do not report clean on "
        "this signal."
    ),
    "overview_reports_open_findings": (
        "{reviewer}'s head overview reports findings with no thread in this "
        "fetch (page limit or deleted thread); check the review before calling "
        "this PR clean."
    ),
    "reviewer_refused": (
        "{reviewer} declined to review the current head (its review says why, "
        "usually an exhausted quota); nothing was reviewed. Do not wait and do "
        "not re-request: ask the user whether to stop the loop or to restore "
        "the reviewer's quota and request the review again."
    ),
}

DISCUSSION_ANCHOR_RE = re.compile(r"#discussion_r(\d+)$")

# Claude Code's hosted Code Review opens each inline finding with a severity
# emoji: 🔴 Important (fix before merging), 🟡 Nit, 🟣 Pre-existing (not
# introduced by the PR). Live: anthropics/claude-agent-sdk-python #1418 and
# #1422, 2026-10-21 ("🟡 nit (optional): …", "🔴 If PyPI's …").
CLAUDE_INLINE_SEVERITY_RE = re.compile(r"\A\s*[*_]{0,2}(🔴|🟡|🟣)")
CLAUDE_INLINE_SEVERITIES = {"🔴": "high", "🟡": "low", "🟣": "low"}
# Review summaries written by agents (Claude Code's /code-review run in CI,
# and similar skills) grade a finding in a field ("**Severity**: Minor") or a
# section heading ("### Minor: Unchecked error in test code"). The words are
# normalized to the shared scale so --min-severity works unchanged.
SEVERITY_WORDS = {
    "critical": "critical", "blocker": "critical", "blocking": "critical",
    "high": "high", "major": "high", "important": "high",
    "medium": "medium", "moderate": "medium", "warning": "medium",
    "low": "low", "minor": "low", "nit": "low", "suggestion": "low",
    "trivial": "low", "info": "low", "informational": "low",
}
SEVERITY_FIELD_RE = re.compile(
    r"\*\*Severity:?\*\*:?\s*\**\s*(?P<word>[A-Za-z]+)", re.IGNORECASE
)
SUMMARY_FINDING_HEADING_RE = re.compile(
    r"^#{2,6}[ \t]+(?P<word>" + "|".join(SEVERITY_WORDS) + r")\b[ \t]*[:\-–—][ \t]*"
    r"(?P<title>.+?)[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)
# A review skill that posts inline comments opens each with its grade in bold
# and a colon, sometimes behind an emoji: "**Warning**: …", "**Suggestion:** …",
# "⛔ **Critical: This migration would run out of order.**". The colon is
# required: "**Low** risk of regression" rates nothing.
INLINE_GRADE_RE = re.compile(
    r"\A\s*(?:[^\w\s*`]{1,3}\s*)?\*\*(?P<word>" + "|".join(SEVERITY_WORDS) + r")(?:\*\*[ \t]*:|[ \t]*:)",
    re.IGNORECASE,
)
SUMMARY_FILE_FIELD_RE = re.compile(r"\*\*File\*\*:?\s*:?\s*`?(?P<token>[^`\s]+)", re.IGNORECASE)
PATH_LINE_RE = re.compile(r"^(?P<path>.+?):(?P<line>\d+)(?:-\d+)?$")
# A summary finding written as a paragraph or list item that opens with its
# anchor and grade, in either order: "`path:line` — **Warning:** …",
# "1. `path:line` **Suggestion:** …", "**Warning:** `path:line` — …".
# The anchor may name several spans or carry a parenthetical
# ("(also `other.yaml:90`)"), and so may the grade ("**Suggestion
# (docs):**"). A bold label that is not a grade ("**Out of scope:**") is
# not a finding.
SUMMARY_GRADED_ITEM_RE = re.compile(
    r"\A[ \t]*(?:(?:\d+[.)]|[-*])[ \t]+)?"
    r"(?P<lead>(?:`[^`\n]+`(?:[ \t]*\([^)\n]*\))?[ \t,/]*)*)"
    r"(?:[—–-]+[ \t]*)?"
    r"\*\*(?P<word>" + "|".join(SEVERITY_WORDS) + r")(?:[ \t]*\([^)\n]*\))?(?::\*\*|\*\*:)",
    re.IGNORECASE,
)
SUMMARY_LIST_ITEM_RE = re.compile(r"^[ \t]*(?:\d+[.)]|[-*])[ \t]+(?P<title>[^\n]*?\S)[ \t]*$", re.MULTILINE)
SUMMARY_ANY_HEADING_RE = re.compile(r"^#{1,6}[ \t]+(.*)$", re.MULTILINE)
SUMMARY_RISK_HEADING_RE = re.compile(r"\brisks?\b", re.IGNORECASE)
SUMMARY_BLOCK_START_RE = re.compile(r"^[ \t]*(?:(?:\d+[.)]|[-*])[ \t]+|#)")
SUMMARY_CODE_SPAN_RE = re.compile(r"`([^`\n]+)`")
SUMMARY_LEADING_SPAN_RE = re.compile(r"\A\s*`([^`\n]+)`(?:[ \t]*\([^)\n]*\))?\s*(?:[—–-]+\s*)?")
# "path:line", "path:~53" (an approximate line), or a bare path; never a glob.
SUMMARY_ANCHOR_RE = re.compile(r"^(?P<path>[\w.@+/-]+?)(?::~?(?P<line>\d+)(?:-\d+)?)?$")
# "**Verdict:** 0 Critical, 2 Warnings, 3 Suggestions — Comment": the count a
# summary claims, against which the findings actually read are checked.
SUMMARY_TALLY_RE = re.compile(r"(?P<count>\d+)[ \t]+(?P<word>[A-Za-z]+)")
# Claude's hosted service ends every review body with its review id and, on
# a re-review, lists the findings still open from earlier reviews in a
# machine block whose severity words are the check run's (normal = Important):
#   <!-- bughunter:open-items:v1 count=2
#   r4331815546 nit 1175 src/claude_agent_sdk/_internal/sessions.py
#   -->
#   <!-- bhrv:5575f596c666a4d8 -->
CLAUDE_OVERVIEW_MARKER_RE = review_vendors.CLAUDE_OVERVIEW_MARKER_RE
CLAUDE_OPEN_ITEMS_RE = re.compile(
    r"<!--\s*bughunter:open-items:v\d+\s+count=(?P<count>\d+)(?P<items>.*?)-->", re.DOTALL
)
CLAUDE_OPEN_ITEM_LINE_RE = re.compile(
    r"^\s*r(?P<id>\d+)\s+(?P<severity>[a-z_]+)\s+(?P<line>\d+)\s+(?P<path>\S+)", re.MULTILINE
)
CLAUDE_OPEN_ITEM_SEVERITIES = {
    "normal": "high", "important": "high", "nit": "low", "pre_existing": "low",
}
# Approval phrasing from the hosted service ("**Nothing blocking.**", "**No
# new blocking issues.**", "I found no bugs in this version", "Code review
# found no issues") and the action's code-review skill ("No issues found.
# Checked for bugs and CLAUDE.md compliance."). A summary's verdict line
# ("**Verdict:** 0 Critical, 0 Warnings — Approve", "**APPROVED** ✅")
# counts only when it is affirmative: "Do not approve" names the word and
# means the opposite (PR #121 review). Informational beyond the summary
# gate, as for Copilot: the clean gate reads open_findings.
CLAUDE_CLEAN_PHRASE_RE = re.compile(
    r"(?:\bno (?:new )?(?:blocking )?(?:issues|bugs|problems)(?: were)?(?: found)?\b"
    r"|\bnothing blocking\b|\bfound no (?:bugs|issues)\b"
    # A job that reviews one kind of change says so when the PR has none
    # ("No migration changes — nothing to review").
    r"|\bnothing to review\b"
    # Codex's clean receipt wording.
    r"|\bdidn't find any (?:major )?issues\b)",
    re.IGNORECASE,
)
SUMMARY_VERDICT_LINE_RE = re.compile(r"\*\*Verdict:?\*\*:?[ \t]*(?P<text>[^\n]*)", re.IGNORECASE)
SUMMARY_VERDICT_APPROVES_RE = re.compile(r"\bApproved?\b", re.IGNORECASE)
SUMMARY_VERDICT_NEGATED_RE = re.compile(
    r"\b(?:do not|don't|does not|doesn't|not|never|cannot|can't|no|reject(?:ed)?|"
    r"request(?:s|ing|ed)? changes|block(?:s|ed|ing)?)\b",
    re.IGNORECASE,
)
SUMMARY_APPROVED_BADGE_RE = re.compile(r"\*\*APPROVED\*\*")


def summary_approves(text: str) -> bool:
    """Whether a review summary's own wording approves the change.

    A clean phrase anywhere counts. A verdict line counts only when it says
    approve and nothing on the line negates it, so "**Verdict:** Do not
    approve" is not approval. A summary that approves nowhere and lists no
    recognizable finding stays incomplete for the agent to read.
    """
    if CLAUDE_CLEAN_PHRASE_RE.search(text):
        return True
    verdicts = [verdict.group("text") for verdict in SUMMARY_VERDICT_LINE_RE.finditer(text)]
    # A tally line is a verdict line without the label:
    # "**0 Critical, 0 Warnings, 0 Suggestions** — Approve".
    for line in [*verdicts, *_summary_tally_lines(text)]:
        if SUMMARY_VERDICT_APPROVES_RE.search(line) and not SUMMARY_VERDICT_NEGATED_RE.search(line):
            return True
    return bool(SUMMARY_APPROVED_BADGE_RE.search(text))


def _summary_tally_lines(text: str) -> list[str]:
    """Lines that count findings per grade, emphasis stripped (see ``SUMMARY_TALLY_LINE_RE``)."""
    return [
        re.sub(r"[*_`]+", "", line)
        for line in text.splitlines()
        if review_vendors.SUMMARY_TALLY_LINE_RE.search(line)
    ]


# Back-compat name: callers that only need "does this body approve".
CLAUDE_APPROVING_RE = CLAUDE_CLEAN_PHRASE_RE

# Page sizes embedded in QUERY below. Used by the pagination guard to detect
# when we may be silently dropping data.
PAGE_LIMIT_REVIEW_THREADS = 100
PAGE_LIMIT_REVIEWS = 100
PAGE_LIMIT_PR_COMMENTS = 100
PAGE_LIMIT_THREAD_COMMENTS = 50
PAGE_LIMIT_TIMELINE = 100

# Minimum reply length to count a non-bot comment as a substantive reply.
# Filters out token acks like "ok", "ack", "thanks", "👍".
ADDRESSED_BY_REPLY_MIN_CHARS = 30


@dataclass(frozen=True)
class PullRequest:
    owner: str
    repo: str
    number: int
    url: str | None = None


GH_NOT_FOUND_MESSAGE = (
    "GitHub CLI (`gh`) not found on PATH. This skill needs `gh` installed and "
    "authenticated (`gh auth login`); it does not fall back to raw API calls."
)


def run_gh(args: list[str], cwd: str | None = None) -> Any:
    try:
        proc = subprocess.run(
            ["gh", *args],
            cwd=cwd,
            check=False,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        # A missing binary must surface as the same clean `error: ...` line the
        # rest of the script prints, not a traceback -- reviewers running the
        # skill in a sandbox without gh should get one actionable sentence.
        # subprocess raises the same exception for a missing cwd, so only
        # attribute it to gh when the OS names gh as the missing file.
        missing = str(exc.filename or "")
        if missing == "gh" or missing.endswith("/gh"):
            raise RuntimeError(GH_NOT_FOUND_MESSAGE) from exc
        raise RuntimeError(f"gh {' '.join(args)} failed: {exc}") from exc
    if proc.returncode != 0:
        message = proc.stderr.strip() or proc.stdout.strip()
        raise RuntimeError(f"gh {' '.join(args)} failed: {message}")
    output = proc.stdout.strip()
    if not output:
        return None
    try:
        return json.loads(output)
    except json.JSONDecodeError:
        return output


def parse_pr_url(value: str) -> PullRequest | None:
    match = re.match(r"https://github\.com/([^/]+)/([^/]+)/pull/(\d+)(?:[/?#].*)?$", value)
    if not match:
        return None
    owner, repo, number = match.groups()
    return PullRequest(owner=owner, repo=repo, number=int(number), url=value)


def resolve_current_pr() -> PullRequest:
    run_gh(["auth", "status"])
    view = run_gh(["pr", "view", "--json", "number,url"])
    if not isinstance(view, dict) or "url" not in view or "number" not in view:
        raise RuntimeError("Could not resolve the current branch PR with gh pr view.")

    parsed = parse_pr_url(view["url"])
    if not parsed:
        raise RuntimeError(f"Could not parse PR URL: {view['url']}")
    return PullRequest(parsed.owner, parsed.repo, int(view["number"]), view["url"])


def resolve_pr(value: str | None) -> PullRequest:
    if not value:
        return resolve_current_pr()

    parsed = parse_pr_url(value)
    if parsed:
        return parsed

    shorthand = re.match(r"([^/\s]+)/([^#\s]+)#(\d+)$", value)
    if shorthand:
        owner, repo, number = shorthand.groups()
        return PullRequest(owner=owner, repo=repo, number=int(number))

    raise RuntimeError("Use a PR URL like https://github.com/OWNER/REPO/pull/123 or OWNER/REPO#123.")


def select_stats_records(
    records: list[dict[str, Any]], *, repo: str, window: int, all_repos: bool
) -> list[dict[str, Any]]:
    if not all_repos:
        repo_key = repo.casefold()
        records = [
            record
            for record in records
            if isinstance(record.get("repo"), str)
            and record["repo"].casefold() == repo_key
        ]

    return records[-window:] if window > 0 else records


QUERY = """
query($owner:String!, $repo:String!, $number:Int!) {
  repository(owner:$owner, name:$repo) {
    pullRequest(number:$number) {
      number
      url
      title
      headRefOid
      baseRepository { nameWithOwner }
      headRepository { nameWithOwner }
      commits(last:1) {
        nodes {
          commit {
            committedDate
            statusCheckRollup {
              state
              contexts(first:50) {
                nodes {
                  __typename
                  ... on CheckRun {
                    name status conclusion detailsUrl startedAt
                    isRequired(pullRequestNumber:$number)
                    checkSuite { createdAt }
                  }
                  ... on StatusContext {
                    context state targetUrl createdAt
                    isRequired(pullRequestNumber:$number)
                  }
                }
              }
            }
          }
        }
      }
      reviewRequests(first:50) {
        nodes { requestedReviewer { __typename ... on Bot { login } ... on User { login } } }
      }
      comments(last:100) {
        nodes {
          id
          author { login __typename }
          body
          createdAt
          lastEditedAt
          url
        }
      }
      reviews(last:100) {
        nodes {
          id
          author { login __typename }
          body
          state
          submittedAt
          url
          commit { oid }
        }
      }
      timelineItems(last:100, itemTypes:[REVIEW_REQUESTED_EVENT, REVIEW_REQUEST_REMOVED_EVENT]) {
        nodes {
          __typename
          ... on ReviewRequestedEvent {
            createdAt
            actor { login }
            requestedReviewer {
              __typename
              ... on Bot { login }
              ... on User { login }
            }
          }
          ... on ReviewRequestRemovedEvent {
            createdAt
            actor { login }
            requestedReviewer {
              __typename
              ... on Bot { login }
              ... on User { login }
            }
          }
        }
      }
      reviewThreads(first:100) {
        nodes {
          id
          isResolved
          isOutdated
          path
          line
          startLine
          originalLine
          originalStartLine
          diffSide
          comments(first:50) {
            nodes {
              id
              author { login __typename }
              body
              createdAt
              updatedAt
              url
              path
              line
              startLine
              originalLine
              originalStartLine
              diffHunk
            }
          }
        }
      }
    }
  }
}
"""

REVIEW_AUTHORS_DISCOVERY_QUERY = """
query($owner:String!, $repo:String!, $number:Int!, $reviewsAfter:String) {
  repository(owner:$owner, name:$repo) {
    pullRequest(number:$number) {
      reviews(first:100, after:$reviewsAfter) {
        pageInfo { hasNextPage endCursor }
        nodes { author { login __typename } }
      }
    }
  }
}
"""

REVIEWER_DISCOVERY_QUERY = """
query($owner:String!, $repo:String!, $number:Int!, $threadsAfter:String) {
  repository(owner:$owner, name:$repo) {
    pullRequest(number:$number) {
      number
      url
      reviewRequests(first:50) {
        nodes {
          requestedReviewer {
            __typename
            ... on Bot { login }
            ... on User { login }
          }
        }
      }
      comments(last:100) {
        nodes {
          author { login __typename }
          body
        }
      }
      reviewThreads(first:100, after:$threadsAfter) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          id
          comments(first:100) {
            pageInfo {
              hasNextPage
              endCursor
            }
            nodes {
              author { login __typename }
            }
          }
        }
      }
    }
  }
}
"""

THREAD_COMMENTS_DISCOVERY_QUERY = """
query($threadId:ID!, $commentsAfter:String) {
  node(id:$threadId) {
    ... on PullRequestReviewThread {
      comments(first:100, after:$commentsAfter) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          author { login __typename }
        }
      }
    }
  }
}
"""


RESOLVE_THREAD_MUTATION = """
mutation($threadId:ID!) {
  resolveReviewThread(input:{threadId:$threadId}) {
    thread {
      id
      isResolved
    }
  }
}
"""


def fetch_threads(pr: PullRequest) -> dict[str, Any]:
    result = run_gh(
        [
            "api",
            "graphql",
            "-f",
            f"query={QUERY}",
            "-F",
            f"owner={pr.owner}",
            "-F",
            f"repo={pr.repo}",
            "-F",
            f"number={pr.number}",
        ]
    )
    if not isinstance(result, dict):
        raise RuntimeError("Unexpected gh GraphQL response.")
    try:
        pull_request = result["data"]["repository"]["pullRequest"]
    except KeyError as exc:
        raise RuntimeError(f"Unexpected gh GraphQL shape: missing {exc}") from exc
    if isinstance(pull_request, dict):
        backfill_reviews(pr, pull_request)
    return pull_request


FULL_REVIEWS_QUERY = """
query($owner:String!, $repo:String!, $number:Int!, $reviewsAfter:String) {
  repository(owner:$owner, name:$repo) {
    pullRequest(number:$number) {
      reviews(first:100, after:$reviewsAfter) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          author { login __typename }
          body
          state
          submittedAt
          url
          commit { oid }
        }
      }
    }
  }
}
"""


def reviews_page_truncated(pull_request: dict[str, Any]) -> bool:
    """True when the reviews list may be missing older reviews.

    The main query reads ``reviews(last:100)``. A full page can hide the head
    review or the vendor's first completed review (the free-cycle boundary),
    unless ``backfill_reviews`` replaced it with the complete history.
    """
    reviews = pull_request.get("reviews") or {}
    if reviews.get("complete"):
        return False
    return len(reviews.get("nodes") or []) >= PAGE_LIMIT_REVIEWS


def backfill_reviews(pr: PullRequest, pull_request: dict[str, Any], *, max_pages: int = 20) -> None:
    """Replace a full reviews page with the PR's whole review history, in place.

    The waiter, the clean gate and the cap all read ``reviews``; on a PR with
    more than 100 reviews the single page hides exactly the reviews they
    need. Any failure leaves the original page untouched, so
    ``reviews_page_truncated`` keeps reporting it as a bound.
    """
    if not reviews_page_truncated(pull_request):
        return
    nodes: list[dict[str, Any]] = []
    after: str | None = None
    try:
        for _ in range(max_pages):
            gh_args = [
                "api", "graphql",
                "-f", f"query={FULL_REVIEWS_QUERY}",
                "-F", f"owner={pr.owner}",
                "-F", f"repo={pr.repo}",
                "-F", f"number={pr.number}",
            ]
            if after:
                gh_args.extend(["-F", f"reviewsAfter={after}"])
            result = run_gh(gh_args)
            reviews = result["data"]["repository"]["pullRequest"]["reviews"]
            nodes.extend(node for node in (reviews.get("nodes") or []) if isinstance(node, dict))
            page_info = reviews.get("pageInfo") or {}
            if not page_info.get("hasNextPage"):
                break
            after = page_info.get("endCursor")
            if not after:
                return
        else:
            return
    except (RuntimeError, ValueError, KeyError, TypeError, AttributeError):
        return
    pull_request["reviews"] = {"nodes": nodes, "complete": True}


def fetch_remaining_discovery_comments(
    thread_id: str,
    *,
    after: str | None,
    max_pages: int,
) -> dict[str, Any]:
    nodes: list[dict[str, Any]] = []
    warnings: list[str] = []
    partial = False
    cursor = after
    for _ in range(max_pages):
        gh_args = [
            "api",
            "graphql",
            "-f",
            f"query={THREAD_COMMENTS_DISCOVERY_QUERY}",
            "-F",
            f"threadId={thread_id}",
        ]
        if cursor:
            gh_args.extend(["-F", f"commentsAfter={cursor}"])
        result = run_gh(gh_args)
        if not isinstance(result, dict):
            raise RuntimeError("Unexpected gh GraphQL response.")
        try:
            comments = result["data"]["node"]["comments"]
        except KeyError as exc:
            raise RuntimeError(f"Unexpected gh GraphQL shape: missing {exc}") from exc
        page_nodes = comments.get("nodes") or []
        nodes.extend(comment for comment in page_nodes if isinstance(comment, dict))
        page_info = comments.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            return {"nodes": nodes, "partial": partial, "warnings": warnings}
        cursor = page_info.get("endCursor")
        if not cursor:
            partial = True
            warnings.append(
                f"thread {thread_id} comments pagination stopped without an end cursor"
            )
            break
    else:
        partial = True
        warnings.append(f"thread {thread_id} comments hit discovery page cap")
    return {"nodes": nodes, "partial": partial, "warnings": warnings}


def fetch_discovery_review_authors(pr: PullRequest, *, max_pages: int = 20) -> dict[str, Any]:
    """Every review author on the PR, paginated.

    Discovery cannot read this off one page. A clean Copilot pass leaves no
    inline thread, so the review itself is the only evidence it reviewed at
    all; on a PR with more than 100 reviews that review can fall outside a
    single page, and once no request is pending discovery would report no
    Copilot candidate and ask the user to choose a reviewer again.
    """
    nodes: list[dict[str, Any]] = []
    warnings: list[str] = []
    partial = False
    after: str | None = None
    for _ in range(max_pages):
        gh_args = [
            "api", "graphql",
            "-f", f"query={REVIEW_AUTHORS_DISCOVERY_QUERY}",
            "-F", f"owner={pr.owner}",
            "-F", f"repo={pr.repo}",
            "-F", f"number={pr.number}",
        ]
        if after:
            gh_args.extend(["-F", f"reviewsAfter={after}"])
        result = run_gh(gh_args)
        if not isinstance(result, dict):
            raise RuntimeError("Unexpected gh GraphQL response.")
        if "errors" in result:
            raise RuntimeError(f"gh GraphQL errors: {result['errors']}")
        try:
            reviews = result["data"]["repository"]["pullRequest"]["reviews"] or {}
            if not isinstance(reviews, dict):
                raise TypeError("reviews is not a dictionary")
        except (KeyError, TypeError) as exc:
            raise RuntimeError(
                f"Unexpected gh GraphQL shape: missing or invalid reviews ({exc})"
            ) from exc
        nodes.extend(node for node in (reviews.get("nodes") or []) if isinstance(node, dict))
        page_info = reviews.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            break
        after = page_info.get("endCursor")
        if not after:
            partial = True
            warnings.append("reviewer discovery review pagination stopped without an end cursor")
            break
    else:
        partial = True
        warnings.append("reviewer discovery review page cap reached")
    return {"nodes": nodes, "partial": partial, "warnings": warnings}


def fetch_reviewer_discovery(pr: PullRequest, *, max_pages: int = 20) -> dict[str, Any]:
    """Fetch review-thread comment authors for reviewer discovery.

    Normal loop fetches intentionally stay single-page for compatibility. This
    discovery-only path paginates review threads so a high-activity PR does not
    falsely appear to have no AI reviewer candidates.
    """
    all_threads: list[dict[str, Any]] = []
    warnings: list[str] = []
    after: str | None = None
    partial = False
    # Review authors come from their own paginated query; reviewRequests is not
    # paginated with the threads, so the first page's copy is the one to keep
    # (both are discovery sources — a clean Copilot pass has no thread
    # comments).
    review_authors = fetch_discovery_review_authors(pr, max_pages=max_pages)
    partial = partial or review_authors["partial"]
    warnings.extend(review_authors["warnings"])
    extras: dict[str, Any] = {}
    for _ in range(max_pages):
        gh_args = [
            "api",
            "graphql",
            "-f",
            f"query={REVIEWER_DISCOVERY_QUERY}",
            "-F",
            f"owner={pr.owner}",
            "-F",
            f"repo={pr.repo}",
            "-F",
            f"number={pr.number}",
        ]
        if after:
            gh_args.extend(["-F", f"threadsAfter={after}"])
        result = run_gh(gh_args)
        if not isinstance(result, dict):
            raise RuntimeError("Unexpected gh GraphQL response.")
        if "errors" in result:
            raise RuntimeError(f"gh GraphQL errors: {result['errors']}")
        try:
            pull_request = result["data"]["repository"]["pullRequest"]
            if not isinstance(pull_request, dict):
                raise TypeError("pullRequest is not a dictionary")
            review_threads = pull_request.get("reviewThreads") or {}
            if not isinstance(review_threads, dict):
                raise TypeError("reviewThreads is not a dictionary")
        except (KeyError, TypeError) as exc:
            raise RuntimeError(
                f"Unexpected gh GraphQL shape: missing or invalid data ({exc})"
            ) from exc
        if not extras:
            extras = {
                "reviews": {"nodes": review_authors["nodes"]},
                "reviewRequests": pull_request.get("reviewRequests") or {"nodes": []},
                "comments": pull_request.get("comments") or {"nodes": []},
            }
        nodes = review_threads.get("nodes") or []
        for thread in nodes:
            if not isinstance(thread, dict):
                continue
            comments = thread.get("comments") or {}
            page_info = comments.get("pageInfo") or {}
            comment_nodes = [
                comment
                for comment in (comments.get("nodes") or [])
                if isinstance(comment, dict)
            ]
            if page_info.get("hasNextPage"):
                thread_id = thread.get("id")
                if isinstance(thread_id, str) and thread_id:
                    remaining = fetch_remaining_discovery_comments(
                        thread_id,
                        after=page_info.get("endCursor"),
                        max_pages=max_pages,
                    )
                    comment_nodes.extend(remaining["nodes"])
                    partial = partial or bool(remaining["partial"])
                    warnings.extend(remaining["warnings"])
                else:
                    partial = True
                    warnings.append("(unknown) thread comments pagination missing thread id")
            merged_thread = dict(thread)
            merged_thread["comments"] = {"nodes": comment_nodes}
            all_threads.append(merged_thread)
        page_info = review_threads.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            merged = dict(pull_request)
            merged["reviewThreads"] = {"nodes": all_threads}
            # The thread query no longer carries reviews; the paginated authors
            # are the only copy, and this is the common single-page exit.
            merged["reviews"] = {"nodes": review_authors["nodes"]}
            return {"pull_request": merged, "partial": partial, "warnings": warnings}
        after = page_info.get("endCursor")
        if not after:
            partial = True
            warnings.append("reviewer discovery pagination stopped without an end cursor")
            break
    else:
        partial = True
        warnings.append("reviewer discovery hit page cap")
    return {
        "pull_request": {
            "number": pr.number,
            "url": pr.url,
            **extras,
            "reviewThreads": {"nodes": all_threads},
        },
        "partial": partial,
        "warnings": warnings,
    }


def resolve_thread(thread_id: str, *, dry_run: bool = False, label: str = "thread") -> None:
    if dry_run:
        print(f"[dry-run] would resolve {label} {thread_id}", file=sys.stderr)
        return
    run_gh(
        [
            "api",
            "graphql",
            "-f",
            f"query={RESOLVE_THREAD_MUTATION}",
            "-F",
            f"threadId={thread_id}",
        ]
    )


def is_addressed_by_reply(thread: dict[str, Any], bot_author: str) -> bool:
    """An unresolved thread where a non-bot human posted a substantive reply.

    The reply is treated as a deliberate deferral (defer/wontfix/explanation).
    The loop should not retry fixing the same thread cycle after cycle.
    """
    if thread.get("isResolved") or thread.get("isOutdated"):
        return False
    for comment in (thread.get("comments") or {}).get("nodes") or []:
        login = (comment.get("author") or {}).get("login") or ""
        if not login or login == bot_author or login.endswith("[bot]"):
            continue
        body = (comment.get("body") or "").strip()
        if len(body) >= ADDRESSED_BY_REPLY_MIN_CHARS:
            return True
    return False


def filter_threads(
    pull_request: dict[str, Any],
    author: str,
    include_resolved: bool,
    include_outdated: bool,
    include_addressed_by_reply: bool = False,
) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    for thread in pull_request.get("reviewThreads", {}).get("nodes", []):
        if thread.get("isResolved") and not include_resolved:
            continue
        if thread.get("isOutdated") and not include_outdated:
            continue
        if not include_addressed_by_reply and is_addressed_by_reply(thread, author):
            continue

        comments = thread.get("comments", {}).get("nodes", [])
        matching_comments = [
            comment
            for comment in comments
            if (comment.get("author") or {}).get("login") == author
        ]
        if not matching_comments:
            continue

        copied = dict(thread)
        copied["comments"] = matching_comments
        selected.append(copied)
    return selected


def outdated_unresolved_threads(pull_request: dict[str, Any], author: str) -> list[dict[str, Any]]:
    threads: list[dict[str, Any]] = []
    for thread in pull_request.get("reviewThreads", {}).get("nodes", []):
        if thread.get("isResolved") or not thread.get("isOutdated"):
            continue
        comments = thread.get("comments", {}).get("nodes", [])
        if any((comment.get("author") or {}).get("login") == author for comment in comments):
            threads.append(thread)
    return threads


def addressed_by_reply_threads(pull_request: dict[str, Any], author: str) -> list[dict[str, Any]]:
    threads: list[dict[str, Any]] = []
    for thread in pull_request.get("reviewThreads", {}).get("nodes", []):
        if not is_addressed_by_reply(thread, author):
            continue
        comments = thread.get("comments", {}).get("nodes", [])
        if any((comment.get("author") or {}).get("login") == author for comment in comments):
            threads.append(thread)
    return threads


def resolve_outdated_threads(
    pull_request: dict[str, Any], author: str, *, dry_run: bool = False
) -> int:
    threads = outdated_unresolved_threads(pull_request, author)
    for thread in threads:
        resolve_thread(thread["id"], dry_run=dry_run, label="outdated")
    return len(threads)


def resolve_addressed_by_reply(
    pull_request: dict[str, Any], author: str, *, dry_run: bool = False
) -> int:
    threads = addressed_by_reply_threads(pull_request, author)
    for thread in threads:
        resolve_thread(thread["id"], dry_run=dry_run, label="addressed-by-reply")
    return len(threads)


def _iter_comments(thread: dict[str, Any]) -> list[dict[str, Any]]:
    """Return thread comments regardless of pre/post-filter shape."""
    comments = thread.get("comments")
    if isinstance(comments, list):
        return comments
    if isinstance(comments, dict):
        return comments.get("nodes", []) or []
    return []


def thread_severity(thread: dict[str, Any]) -> str:
    """Return reviewer-assigned severity (critical/high/medium/low) or 'unknown'.

    A severity annotated onto the thread from the reviewer's overview (Copilot,
    see ``annotate_reviewer_severity``) wins. Otherwise Gemini's priority image
    or Codex's P0-P3 badge in a comment body decides; both are unambiguous, so
    both are read regardless of selected reviewer.
    """
    annotated = thread.get("reviewerSeverity")
    if isinstance(annotated, str) and annotated in SEVERITY_ORDER and annotated != "unknown":
        return annotated
    for comment in _iter_comments(thread):
        severity = severity_in_text(comment.get("body") or "")
        if severity != "unknown":
            return severity
    return "unknown"


def severity_in_text(body: str) -> str:
    """The reviewer-assigned severity marked in ``body``, or 'unknown'.

    Every recognized convention is unambiguous, so all are read regardless
    of the selected reviewer: a leading plain ``[P0]``–``[P3]``, Gemini's
    priority image, Codex's P0–P3 badge, Claude's leading 🔴/🟡/🟣, and a
    ``**Severity**: <word>`` field in an agent-written summary.
    """
    plain_match = PLAIN_PRIORITY_RE.match(body)
    if plain_match:
        return CODEX_PRIORITY_TO_SEVERITY[plain_match.group(1).lower()]
    match = SEVERITY_RE.search(body)
    if match:
        return match.group(1).lower()
    codex_match = CODEX_PRIORITY_RE.search(body)
    if codex_match:
        return CODEX_PRIORITY_TO_SEVERITY[codex_match.group(1).lower()]
    claude_match = CLAUDE_INLINE_SEVERITY_RE.match(body)
    if claude_match:
        return CLAUDE_INLINE_SEVERITIES[claude_match.group(1)]
    grade_match = INLINE_GRADE_RE.match(body)
    if grade_match:
        return SEVERITY_WORDS[grade_match.group("word").lower()]
    field_match = SEVERITY_FIELD_RE.search(body)
    if field_match:
        return SEVERITY_WORDS.get(field_match.group("word").lower(), "unknown")
    return "unknown"


def sort_by_severity(threads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort threads by severity, highest first; stable for equal severities."""
    return sorted(
        threads,
        key=lambda t: SEVERITY_ORDER.get(thread_severity(t), SEVERITY_ORDER["unknown"]),
    )


def filter_by_min_severity(
    threads: list[dict[str, Any]], min_severity: str | None, *, keep_unknown: bool = True
) -> list[dict[str, Any]]:
    """Drop threads with severity strictly lower than min_severity.

    If `min_severity` is None, no minimum-severity threshold is enforced — the
    function then acts only on the `keep_unknown` axis, which lets callers use
    `--drop-unknown-severity` independently of `--min-severity`.

    `unknown` threads (no Gemini priority marker) are kept by default — dropping
    them on a strict filter would silently swallow every thread Gemini didn't
    annotate, which is the wrong default for a fast-feedback loop. Pass
    keep_unknown=False to drop them anyway.
    """
    cap = SEVERITY_ORDER[min_severity] if min_severity else None
    out: list[dict[str, Any]] = []
    for t in threads:
        sev = thread_severity(t)
        if sev == "unknown":
            if keep_unknown:
                out.append(t)
            continue
        if cap is None or SEVERITY_ORDER[sev] <= cap:
            out.append(t)
    return out


def severity_counts(threads: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for thread in threads:
        sev = thread_severity(thread)
        counts[sev] = counts.get(sev, 0) + 1
    return counts


def derive_record_fields(
    *,
    baseline_ids: set[str],
    current_actionable_ids: set[str],
    addressed_by_reply_ids: set[str],
    outcome: str,
    judge_ran: bool,
    judge_results: dict[str, dict[str, Any]],
) -> dict[str, int]:
    """Compute the script-derived metric counts for a run record."""
    findings_fetched = len(baseline_ids | current_actionable_ids)
    observed_fixed_count = len(
        baseline_ids - current_actionable_ids - addressed_by_reply_ids
    )
    remaining_actionable = len(current_actionable_ids)
    addressed_by_reply = len(addressed_by_reply_ids)
    if judge_ran:
        needs_human = sum(
            1
            for tid, r in judge_results.items()
            if tid in current_actionable_ids and r.get("verdict") == "needs_human"
        )
    elif outcome == "human":
        needs_human = remaining_actionable
    else:
        needs_human = 0
    return {
        "findings_fetched": findings_fetched,
        "observed_fixed_count": observed_fixed_count,
        "remaining_actionable": remaining_actionable,
        "addressed_by_reply": addressed_by_reply,
        "needs_human": needs_human,
    }


def _derive_outcome(
    remaining_actionable: int,
    verification: str,
    cap_reached: bool,
    *,
    gemini_confirmed: bool = True,
    likely_fixed_remaining: int = 0,
    clean_blocked: str | None = None,
) -> str:
    """Best-effort outcome when the agent does not pass --outcome explicitly.

    Produces the outcomes inferable from script-visible state plus the two
    agent-supplied signals that disambiguate the terminal cycle:

    - ``gemini_confirmed`` — the final re-review actually responded after the
      re-review request (False when the final wait timed out). Defaults True so
      legacy callers are unaffected; ``clean`` is only ever returned when True.
    - ``likely_fixed_remaining`` — count of still-open threads that are
      multi-signal "likely fixed" (see metrics.classify_finding_state).

    Logic (corrections folded in):
      - verification failed                                  -> verification_failed
      - unconfirmed final wait + everything resolved/likely-fixed
                                                             -> fixed_pending_confirmation
      - cap reached (genuine unfixed remaining)              -> capped
      - no remaining + passed + gemini_confirmed             -> clean
      - else                                                 -> human

    ``regression`` / ``no_progress`` encode an agent judgment the script cannot
    see, so the agent must pass them via --outcome.
    """
    if verification == "failed":
        return "verification_failed"

    # Everything still open is multi-signal "likely fixed".
    likely_all_fixed = (
        remaining_actionable > 0 and likely_fixed_remaining >= remaining_actionable
    )
    # No open threads and the suite passed — it *looks* resolved. A blocking
    # Copilot clean gate (``clean_blocked_by``) says zero threads is not
    # clean yet, so the record must not say clean either.
    looks_resolved = (
        remaining_actionable == 0 and verification == "passed" and not clean_blocked
    )

    # Final wait timed out (Gemini never re-confirmed) but state otherwise looks
    # fixed: never guess clean or capped — report pending confirmation.
    if not gemini_confirmed and (likely_all_fixed or looks_resolved):
        return "fixed_pending_confirmation"

    if looks_resolved and gemini_confirmed:
        return "clean"
    if cap_reached:
        return "capped"
    return "human"


def pagination_warnings(
    pull_request: dict[str, Any], *, review_request_vendor: bool = False
) -> list[str]:
    """Return human-readable warnings when any GraphQL page hit its limit.

    Hitting the limit means the script may be silently dropping data — the
    loop should surface this so the user knows to paginate or scope the PR.
    The timeline warning applies only to review-request vendors (Copilot),
    whose cap count is derived from it.
    """
    warnings: list[str] = []
    pr_comments = (pull_request.get("comments") or {}).get("nodes") or []
    threads = (pull_request.get("reviewThreads") or {}).get("nodes") or []
    if not review_request_count_complete(
        pull_request, review_request_vendor=review_request_vendor
    ):
        warnings.append(
            f"review-request events hit page limit ({PAGE_LIMIT_TIMELINE}); "
            "the re-review count is a lower bound."
        )
    if len(pr_comments) >= PAGE_LIMIT_PR_COMMENTS:
        warnings.append(
            f"PR comments hit page limit ({PAGE_LIMIT_PR_COMMENTS}); older comments may be missing."
        )
    if reviews_page_truncated(pull_request):
        warnings.append(
            f"PR reviews hit page limit ({PAGE_LIMIT_REVIEWS}); older reviews may be missing."
        )
    if len(threads) >= PAGE_LIMIT_REVIEW_THREADS:
        warnings.append(
            f"reviewThreads hit page limit ({PAGE_LIMIT_REVIEW_THREADS}); newer threads may be missing."
        )
    for thread in threads:
        comments = (thread.get("comments") or {}).get("nodes") or []
        if len(comments) >= PAGE_LIMIT_THREAD_COMMENTS:
            thread_id = thread.get("id") or "(unknown)"
            warnings.append(
                f"thread {thread_id} comments hit page limit "
                f"({PAGE_LIMIT_THREAD_COMMENTS}); newer replies may be missing."
            )
    return warnings


def filter_reviews(pull_request: dict[str, Any], author: str) -> list[dict[str, Any]]:
    return [
        review
        for review in pull_request.get("reviews", {}).get("nodes", [])
        if (review.get("author") or {}).get("login") == author
    ]


# A reviewer can decline outright — quota exhausted, service withdrawn. Codex
# says so in a top-level PR comment, which the activity fingerprint never
# sees; Copilot says so in a review of the head, which reads as an answer.
# Either way the wait would end on nothing to act on, or burn its whole
# timeout on a reviewer that already answered. The patterns and the two kinds
# live in review_vendors, shared with request_rereview.py.
REFUSAL_QUOTA = review_vendors.REFUSAL_QUOTA
REFUSAL_WITHDRAWN = review_vendors.REFUSAL_WITHDRAWN
REVIEWER_REFUSAL_RES = review_vendors.REVIEWER_REFUSAL_RES


def print_reviewer_refusal(
    refusal: dict[str, Any],
    *,
    author: str,
    json_output: bool,
    color_enabled: bool,
) -> None:
    """Emit the terminal stop block for a reviewer that declined to review."""
    if json_output:
        fields = {k: v for k, v in refusal.items() if k != "pull_request" and v is not None}
        print(json.dumps({"wait": fields}, indent=2, sort_keys=True))
        return
    quota = refusal.get("kind") == REFUSAL_QUOTA
    lines = [
        f"[loop] STOP — {author} refused the review: {refusal.get('reason', '')}",
        "Waiting cannot help; the reviewer already answered.",
    ]
    if refusal.get("url"):
        label = "Review" if refusal.get("source") == "review" else "Comment"
        lines.append(f"{label}: {refusal['url']}")
    if quota:
        # Recoverable: the cap lifts the moment the user pays for it, so the
        # decision is theirs and it has to be asked now — not after a timeout.
        if reviewer_resolver.trigger_kind_for(author) == "review_request":
            # The refusal is the head's standing review: it stays the answer
            # to every wait until a new request is open, so the retry is a
            # fresh request, not the same wait.
            retry = (
                "once the user confirms, request a fresh review with request_rereview.py "
                "and wait with --wait --after its created_at."
            )
            closing = "Do not wait, and do not request the review again before the user confirms."
        else:
            retry = "once the user confirms, re-run this same wait command."
            closing = "Do not wait, do not re-ping, and do not burn a cycle re-requesting the review."
        lines.extend(
            [
                "The cap is a billing limit, not a verdict — ask the user NOW how to proceed:",
                "  1. Stop the loop — record with: --record-run --outcome human "
                "--outcome-reason 'reviewer quota exhausted' --gemini-unconfirmed",
                f"  2. Upgrade the {reviewer_resolver.display_name_for(author) or author} "
                f"account or add credits, then retry — {retry}",
                closing,
            ]
        )
    else:
        lines.append(
            "Record the run with: --record-run --outcome human "
            "--outcome-reason 'reviewer refused the review' --gemini-unconfirmed"
        )
    print(color_loop_block("\n".join(lines), enabled=color_enabled))


class ReviewerRefused(Exception):
    """The reviewer declined to review; waiting any longer cannot help."""

    def __init__(self, refusal: dict[str, Any]) -> None:
        super().__init__(refusal.get("reason", "reviewer refused"))
        self.refusal = refusal


class WaitTimedOut(Exception):
    """A blocking ``--wait`` exhausted its ``--timeout`` budget.

    Typed so the CLI can print the deterministic timed-out heartbeat instead
    of a traceback — the blocking wait is designed to run as a background
    task, and its captured output must end in a relayable line, not a stack.
    A bare RuntimeError cannot be used: ``run_gh`` failures raise that too,
    and a network error must not masquerade as a timeout.
    """

    def __init__(
        self, elapsed_seconds: int, pull_request: dict[str, Any] | None = None
    ) -> None:
        super().__init__(
            f"Timed out waiting for stable review activity after {elapsed_seconds} seconds."
        )
        self.elapsed_seconds = elapsed_seconds
        # The last payload polled, so the CLI can surface the head's checks:
        # a reviewer that runs only after CI never arrives on a red head.
        self.pull_request = pull_request


def reviewer_refusal(
    pull_request: dict[str, Any],
    author: str,
    after_iso: str | None = None,
) -> dict[str, Any] | None:
    """Return the reviewer's refusal to review, if it posted one.

    Two places are read. The reviewer's own top-level comments, newer than
    ``after_iso`` — a refusal from a previous cycle must not end this wait.
    And the reviewer's standing review of the head (``head_review``: of the
    current head, with no newer request waiting), which is where Copilot
    declines; for a vendor asked by comment that review must be newer than
    ``after_iso`` too, while a review-request vendor's wait is anchored on
    the head and not on a timestamp.
    """
    for comment in (pull_request.get("comments") or {}).get("nodes") or []:
        if (comment.get("author") or {}).get("login") != author:
            continue
        created_at = comment.get("createdAt") or ""
        if after_iso and created_at <= after_iso:
            continue
        body = comment.get("body") or ""
        kind = review_vendors.refusal_kind(body)
        if kind is None:
            continue
        return {
            "kind": kind,
            "reason": " ".join(body.replace(">", " ").split())[:200],
            "created_at": created_at,
            "url": comment.get("url"),
        }
    if head_review(pull_request, author) is None:
        return None
    # The newest review of the head decides: a refusal followed by a real
    # review of the same head (the quota came back) is not a refusal any more.
    head = pull_request.get("headRefOid") or ""
    review = max(
        (
            candidate for candidate in filter_reviews(pull_request, author)
            if candidate.get("state") not in ("PENDING", "DISMISSED")
            and ((candidate.get("commit") or {}).get("oid") or "") == head
        ),
        key=lambda candidate: candidate.get("submittedAt") or "",
        default=None,
    )
    if review is None or parse_reviewer_overview(review.get("body"), author) is not None:
        # A review that reads as one reviewed, whatever its prose mentions.
        return None
    kind = review_vendors.review_refusal_kind(review.get("body"))
    if kind is None:
        return None
    submitted_at = review.get("submittedAt") or ""
    head_anchored = reviewer_resolver.trigger_kind_for(author) == "review_request"
    if after_iso and not head_anchored and submitted_at <= after_iso:
        return None
    return {
        "kind": kind,
        "reason": " ".join((review.get("body") or "").replace(">", " ").split())[:200],
        "created_at": submitted_at,
        "url": review.get("url"),
        "source": "review",
    }


# How many unread posts a timed-out wait names, and how much of each.
UNREAD_POSTS_MAX = 3
UNREAD_EXCERPT_CHARS = 140


def _codex_state_sentence(state: dict[str, Any], head: str) -> str:
    """Codex's review-state line in words, for the unread-posts block."""
    commit = state.get("commit") or ""
    where = ""
    if commit:
        where = f" on {commit[:7]}"
        if head:
            where += " (the head)" if commit == head else " (not the head)"
    findings = {True: "findings posted", False: "no findings"}.get(state.get("has_findings"))
    if findings and state.get("has_findings") and state.get("has_unresolved_findings") is not None:
        findings += ", " + ("some unresolved" if state["has_unresolved_findings"] else "none unresolved")
    sentence = f"Codex review state: {state.get('status') or 'unknown'}{where}"
    return f"{sentence}, {findings}" if findings else sentence


def unread_reviewer_posts(
    pull_request: dict[str, Any] | None,
    author: str,
    after_iso: str | None = None,
) -> list[dict[str, Any]]:
    """What the reviewer posted that a wait did not take for its review.

    A wait ends on review activity it recognises: a review, a thread comment,
    a review summary. Anything else the reviewer says goes unseen, and the
    wait then burns its whole timeout on an answer that already arrived: a
    Codex clean receipt did exactly that before the loop learned to read it
    (issue #124). This is the watchdog for the next format nobody has seen
    yet. It lists, newest first:

    - the reviewer's top-level PR comments newer than ``after_iso`` (by their
      edit time, so a rewritten sticky comment counts) that are neither a
      recognised review summary nor a refusal, both of which end the wait;
    - for a vendor asked by review request, whose wait is anchored on the
      head: reviews submitted after ``after_iso`` for another commit.

    Posts under another login of the same vendor count too. Never a verdict:
    the caller names them and the agent reads them.
    """
    if not isinstance(pull_request, dict) or not author:
        return []
    vendor = review_vendors.vendor_for(author)

    def from_reviewer(login: Any) -> bool:
        if not isinstance(login, str) or not login:
            return False
        return login == author or (vendor is not None and review_vendors.vendor_for(login) is vendor)

    def excerpt(body: Any) -> str:
        # Bots open with HTML comment markers; the words are what tell the
        # reader whether this is an answer.
        visible = re.sub(r"<!--.*?-->", " ", str(body or ""), flags=re.DOTALL)
        text = " ".join(visible.replace(">", " ").split())
        return text if len(text) <= UNREAD_EXCERPT_CHARS else text[: UNREAD_EXCERPT_CHARS - 1] + "…"

    recognised = {
        str(comment.get("id") or "").partition("@")[0]
        for comment in summary_review_comments(pull_request, author)
    }
    head = pull_request.get("headRefOid") or ""
    posts: list[dict[str, Any]] = []
    for comment in (pull_request.get("comments") or {}).get("nodes") or []:
        if not isinstance(comment, dict) or not from_reviewer((comment.get("author") or {}).get("login")):
            continue
        posted_at = review_vendors.comment_posted_at(comment)
        if after_iso and posted_at <= after_iso:
            continue
        if comment.get("id") and str(comment["id"]) in recognised:
            continue
        # A refusal ends the wait only when ``reviewer_refusal`` sees it, and
        # that reads the selected login's comments by creation time. A sticky
        # comment rewritten into a refusal after the request, or a refusal
        # under another login of the vendor, is one it misses, so it is
        # listed here instead of vanishing from both (Codex, PR #133).
        refusal_seen = (comment.get("author") or {}).get("login") == author and (
            not after_iso or (comment.get("createdAt") or "") > after_iso
        )
        if refusal_seen and review_vendors.refusal_kind(comment.get("body")) is not None:
            continue
        post = {
            "kind": "comment",
            "at": posted_at,
            "url": comment.get("url"),
            "excerpt": excerpt(comment.get("body")),
        }
        # Codex's sticky summary is markup around one machine-readable line:
        # say what that line says instead of quoting the markup.
        codex_state = review_vendors.codex_review_state(comment.get("body"))
        if codex_state is not None:
            post["codex_state"] = codex_state
            post["excerpt"] = _codex_state_sentence(codex_state, head)
        posts.append(post)
    if reviewer_resolver.trigger_kind_for(author) == "review_request":
        for review in (pull_request.get("reviews") or {}).get("nodes") or []:
            if not isinstance(review, dict) or not from_reviewer((review.get("author") or {}).get("login")):
                continue
            submitted_at = review.get("submittedAt") or ""
            oid = (review.get("commit") or {}).get("oid") or ""
            if not submitted_at or (after_iso and submitted_at <= after_iso) or oid == head:
                continue
            posts.append({
                "kind": "review",
                "at": submitted_at,
                "url": review.get("url"),
                "excerpt": excerpt(review.get("body")),
                "commit": oid[:7],
            })
    posts.sort(key=lambda post: post["at"], reverse=True)
    return posts[:UNREAD_POSTS_MAX]


BLOB_ANCHOR_RE = re.compile(
    r"https://github\.com/[^/\s]+/[^/\s]+/blob/[0-9a-f]+/(\S+?)#L(\d+)",
    re.IGNORECASE,
)


def review_body_findings(
    pull_request: dict[str, Any], author: str
) -> list[dict[str, Any]]:
    """Surface priority-badged findings that live in the review body.

    Codex usually publishes inline review comments, but it can put a finding
    directly in the review body, where no thread exists to fetch. Only the
    newest review counts: a later re-review supersedes older body findings, so
    these synthetic entries go stale the same way threads do.
    """
    reviews = filter_reviews(pull_request, author)
    if not reviews:
        return []
    latest = max(reviews, key=lambda review: review.get("submittedAt") or "")
    body = latest.get("body") or ""
    badges = list(CODEX_PRIORITY_RE.finditer(body))
    if not badges:
        return []

    review_id = latest.get("id") or hashlib.sha1(body.encode()).hexdigest()[:16]
    findings = []
    for index, badge in enumerate(badges):
        start = badges[index - 1].end() if index else 0
        end = badges[index + 1].start() if index + 1 < len(badges) else len(body)
        # The file anchor Codex prints just above a badge locates the finding.
        anchors = list(BLOB_ANCHOR_RE.finditer(body, start, badge.start()))
        anchor = anchors[-1] if anchors else None
        path = anchor.group(1) if anchor else "(review body)"
        line = int(anchor.group(2)) if anchor else None
        findings.append({
            "id": f"review-body:{review_id}:{index + 1}",
            "isResolved": False,
            "isOutdated": False,
            "isReviewBodyFinding": True,
            "path": path,
            "line": line,
            "startLine": None,
            "originalLine": line,
            "originalStartLine": None,
            "comments": [{
                "id": f"{review_id}:{index + 1}",
                "author": {"login": author},
                "body": body[badge.start():end].strip(),
                "createdAt": latest.get("submittedAt"),
                "updatedAt": latest.get("submittedAt"),
                "url": latest.get("url"),
                "path": path,
                "line": line,
                "startLine": None,
                "originalLine": line,
                "originalStartLine": None,
                "diffHunk": "",
            }],
        })
    return findings


# Shared with request_rereview.py, which applies the same coverage rule.
head_arrived_at = reviewer_resolver.head_arrived_at


def summary_review_comments(
    pull_request: dict[str, Any], author: str
) -> list[dict[str, Any]]:
    """``author``'s finished review summaries posted as top-level PR comments, oldest first.

    Only for a vendor that posts them (``summary_comments``), and only
    comments carrying that vendor's review signal: the action's "Claude Code
    is working…" tracking comment, a Linear link-back, or any other bot note
    under the same login is not a review.

    A summary edited in place (a job that keeps one sticky comment and
    rewrites it on every push) is returned as the review it now holds:
    ``createdAt`` is its edit time, and its ``id`` carries that time, so the
    findings of one push are not taken for the previous push's.
    """
    if not reviewer_resolver.summary_comments_for(author):
        return []
    vendor = review_vendors.vendor_for(author)
    out = []
    for comment in (pull_request.get("comments") or {}).get("nodes") or []:
        if not isinstance(comment, dict):
            continue
        if (comment.get("author") or {}).get("login") != author:
            continue
        if review_vendors.summary_review_vendor(comment.get("body"), selected=True) is not vendor:
            continue
        posted_at = review_vendors.comment_posted_at(comment)
        if posted_at != (comment.get("createdAt") or ""):
            comment = dict(comment, createdAt=posted_at, rewritten=True)
            if comment.get("id"):
                comment["id"] = f"{comment['id']}@{posted_at}"
        out.append(comment)
    return sorted(out, key=lambda c: c.get("createdAt") or "")


def _split_path_line(token: str) -> tuple[str, int | None]:
    token = token.strip().rstrip("`,.;:)")
    match = PATH_LINE_RE.match(token)
    if match:
        return match.group("path"), int(match.group("line"))
    return token, None


def _first_sentence(text: str) -> str:
    text = " ".join(text.split())
    cut = re.search(r"(?<=[.!?])\s", text)
    return (text[: cut.start()] if cut else text)[:200]


def _assessment_of(text: str) -> str:
    """The first sentence of ``text``'s first non-empty line, markdown stripped."""
    for line in text.splitlines():
        plain = re.sub(r"[*_`]+", "", line)
        plain = re.sub(r"^[#>\s]+", "", plain).strip()
        if plain:
            return _first_sentence(plain)
    return ""


def _summary_anchor(token: str) -> tuple[str, int | None] | None:
    match = SUMMARY_ANCHOR_RE.match(token.strip())
    if not match or not re.search(r"[./]", match.group("path")):
        return None
    line = match.group("line")
    return match.group("path"), int(line) if line else None


def _summary_blocks(text: str) -> list[tuple[int, int, str]]:
    """Paragraphs and list items, each one block with its ``(start, end)``
    offsets in ``text``; a heading starts one too."""
    blocks: list[tuple[int, int, str]] = []
    current: list[str] = []
    start = end = offset = 0
    for line, raw in zip(text.splitlines(), text.splitlines(keepends=True)):
        if not line.strip() or SUMMARY_BLOCK_START_RE.match(line):
            if current:
                blocks.append((start, end, "\n".join(current)))
            current = []
        if line.strip():
            if not current:
                start = offset
            current.append(line)
            end = offset + len(raw)
        offset += len(raw)
    if current:
        blocks.append((start, end, "\n".join(current)))
    return blocks


def _graded_item_findings(text: str) -> list[tuple[int, int, dict[str, Any]]]:
    """Graded paragraphs and list items, each with its block's offsets."""
    findings = []
    for start, end, block in _summary_blocks(text):
        match = SUMMARY_GRADED_ITEM_RE.match(block)
        if not match:
            continue
        rest = block[match.end():]
        anchors = [
            anchor
            for anchor in map(_summary_anchor, SUMMARY_CODE_SPAN_RE.findall(match.group("lead")))
            if anchor
        ]
        if not anchors:
            # Grade first: the anchor is the span right after it.
            leading = SUMMARY_LEADING_SPAN_RE.match(rest)
            anchor = _summary_anchor(leading.group(1)) if leading else None
            if anchor:
                anchors = [anchor]
                rest = rest[leading.end():]
        path, line = next(
            (anchor for anchor in anchors if anchor[1] is not None),
            anchors[0] if anchors else ("(review comment)", None),
        )
        findings.append((start, end, {
            "severity": SEVERITY_WORDS[match.group("word").lower()],
            "title": _first_sentence(rest),
            "path": path,
            "line": line,
            "body": block.strip(),
        }))
    return findings


def summary_verdict_tally(text: str) -> int | None:
    """The number of findings a summary's verdict line counts; None without one.

    The ``**Verdict:**`` line when it carries the count, else the lines that
    count findings per grade on their own ("**0 Critical, 1 Warning, 2
    Suggestions** — Comment"): a review skill is free to drop the label.
    Unlabelled lines that disagree ("Previous run: 0 Critical, 0 Warnings",
    then "Current run: 0 Critical, 1 Warning") cannot be told apart, so the
    largest count stands: a tally read too high leaves the summary for the
    agent to read, one read too low reports a review with findings as clean.
    """
    def counted(line: str) -> int | None:
        total, seen = 0, False
        for match in SUMMARY_TALLY_RE.finditer(line):
            word = match.group("word").lower()
            if word not in SEVERITY_WORDS and word.endswith("s"):
                word = word[:-1]
            if word in SEVERITY_WORDS:
                total += int(match.group("count"))
                seen = True
        return total if seen else None

    for verdict in SUMMARY_VERDICT_LINE_RE.finditer(text):
        total = counted(re.sub(r"[*_`]+", "", verdict.group("text")))
        if total is not None:
            return total
    totals = [
        total for total in map(counted, _summary_tally_lines(text)) if total is not None
    ]
    return max(totals, default=None)


def parse_summary_comment(body: Any) -> dict[str, Any] | None:
    """Read a review summary posted as a PR comment; None when ``body`` is not one.

    Findings are recognized in three shapes: graded sections (a heading that
    opens with the grade, ``### Minor: …``, with a ``**File**: \\`path:line\\```
    field or a blob link inside), graded paragraphs or list items that open
    with their anchor and grade (``\\`path:line\\` — **Warning:** …``), and the
    code-review skill's numbered list (a list item of prose ending in a
    full-sha blob link; a link in plain prose is not a finding). Approval
    phrasing never suppresses a finding — a summary can approve and still
    list one. A verdict that counts its findings ("0
    Critical, 1 Warning, 2 Suggestions") is the summary's own total: fewer
    findings read than counted, or neither a shape nor approval phrasing,
    is ``complete: False`` — the agent reads it — rather than a short count.
    """
    if review_vendors.summary_review_vendor(body, selected=True) is None:
        return None
    text = re.sub(r"<!--.*?-->", "", body, flags=re.DOTALL)
    approving = summary_approves(text)
    # The three shapes are read together and can sit in one summary; a
    # finding's text is read once, by the first shape that covers it: a
    # graded item or blob link inside a graded section is that section, and a
    # blob link inside (or right under) a graded item is that item's location.
    located: list[tuple[int, dict[str, Any]]] = []
    sections: list[tuple[int, int]] = []
    headings = list(SUMMARY_FINDING_HEADING_RE.finditer(text))
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
        section = text[heading.end():end]
        next_heading = re.search(r"^#{1,6}[ \t]", section, re.MULTILINE)
        if next_heading:
            section = section[: next_heading.start()]
        sections.append((heading.start(), heading.end() + len(section)))
        path, line = "(review comment)", None
        file_match = SUMMARY_FILE_FIELD_RE.search(section)
        if file_match:
            path, line = _split_path_line(file_match.group("token"))
        else:
            anchor = BLOB_ANCHOR_RE.search(section)
            if anchor:
                path, line = anchor.group(1), int(anchor.group(2))
        located.append((heading.start(), {
            "severity": SEVERITY_WORDS.get(heading.group("word").lower(), "unknown"),
            "title": heading.group("title").strip(),
            "path": path,
            "line": line,
            "body": (heading.group(0).strip() + "\n\n" + section.strip()).strip(),
        }))

    def within(position: int, spans: Any) -> bool:
        return any(start <= position < end for start, end, *_ in spans)

    graded = [item for item in _graded_item_findings(text) if not within(item[0], sections)]
    linked: list[tuple[int, dict[str, Any]]] = []
    anchors = list(BLOB_ANCHOR_RE.finditer(text))
    for index, anchor in enumerate(anchors):
        start = anchors[index - 1].end() if index else 0
        item = text[start:anchor.start()]
        # The nearest list item above the link names the finding; a link
        # with no list item above it is prose ("What changed", a verdict).
        markers = list(SUMMARY_LIST_ITEM_RE.finditer(item))
        if not markers:
            continue
        marker_at = start + markers[-1].start("title")
        if within(marker_at, sections) or within(anchor.start(), sections):
            continue
        owner = next(
            (finding for g_start, g_end, finding in graded
             if g_start <= marker_at < g_end or g_start <= anchor.start() < g_end),
            None,
        )
        if owner is not None:
            if owner["path"] == "(review comment)":
                owner["path"], owner["line"] = anchor.group(1), int(anchor.group(2))
            elif owner["line"] is None and owner["path"] == anchor.group(1):
                owner["line"] = int(anchor.group(2))
            continue
        linked.append((marker_at, {
            "severity": severity_in_text(item.strip()),
            "title": markers[-1].group("title")[:200],
            "path": anchor.group(1),
            "line": int(anchor.group(2)),
            "body": text[start:anchor.end()].strip(),
        }))
    # Under a risk heading, a graded line with no location rates the PR
    # ("### Risks" … "**Low**: …"); it is not a finding. A located one is.
    headings_at = [(h.start(), h.group(1)) for h in SUMMARY_ANY_HEADING_RE.finditer(text)]

    def rates_risk(position: int) -> bool:
        above = [title for at, title in headings_at if at < position]
        return bool(above) and bool(SUMMARY_RISK_HEADING_RE.search(above[-1]))

    located.extend(
        (start, finding) for start, _end, finding in graded
        if not (finding["path"] == "(review comment)" and rates_risk(start))
    )
    located.extend(linked)
    findings = [finding for _, finding in sorted(located, key=lambda pair: pair[0])]
    declared = summary_verdict_tally(text)
    open_findings: int | None
    if declared is not None:
        open_findings = len(findings) if len(findings) >= declared else None
    else:
        open_findings = len(findings) if (findings or approving) else None
    return {
        "assessment": _assessment_of(text),
        "approving": approving,
        "open_findings": open_findings,
        "findings": findings,
        "unlinked_findings": 0,
        "complete": open_findings is not None,
        # The count the summary itself claims (None without a tally). More
        # than ``findings`` when the job posted the rest as inline comments;
        # ``summary_comment_overview`` looks for those.
        "declared_findings": declared,
    }


def _newest_review_at(pull_request: dict[str, Any], author: str) -> str:
    return max(
        (
            review.get("submittedAt") or ""
            for review in filter_reviews(pull_request, author)
            if review.get("state") not in ("PENDING", "DISMISSED")
        ),
        default="",
    )


def _current_summary_comment(pull_request: dict[str, Any], author: str) -> dict[str, Any] | None:
    """The newest summary comment, unless a later review by ``author`` supersedes it."""
    comments = summary_review_comments(pull_request, author)
    if not comments:
        return None
    newest = comments[-1]
    if (newest.get("createdAt") or "") < _newest_review_at(pull_request, author):
        return None
    return newest


def summary_comment_findings(
    pull_request: dict[str, Any], author: str
) -> list[dict[str, Any]]:
    """Findings a review summary comment reports, as synthetic current threads.

    The counterpart of ``review_body_findings`` for a reviewer whose whole
    review is one PR comment (a CI job running Claude Code's /code-review
    with no inline-comment tool). Only the newest summary counts, and a
    review posted after it supersedes it, so these entries go stale the same
    way threads do. The grade the summary gives each finding is annotated
    directly, so severity ordering and filters see it.
    """
    comment = _current_summary_comment(pull_request, author)
    if comment is None:
        return []
    parsed = parse_summary_comment(comment.get("body"))
    if not parsed or not parsed["findings"]:
        return []
    comment_id = comment.get("id") or hashlib.sha1(
        (comment.get("body") or "").encode()
    ).hexdigest()[:16]
    findings = []
    for index, finding in enumerate(parsed["findings"], start=1):
        entry = {
            "id": f"pr-comment:{comment_id}:{index}",
            "isResolved": False,
            "isOutdated": False,
            "isReviewBodyFinding": True,
            "isSummaryCommentFinding": True,
            "path": finding["path"],
            "line": finding["line"],
            "startLine": None,
            "originalLine": finding["line"],
            "originalStartLine": None,
            "comments": [{
                "id": f"{comment_id}:{index}",
                "author": {"login": author},
                "body": finding["body"],
                "createdAt": comment.get("createdAt"),
                "updatedAt": comment.get("createdAt"),
                "url": comment.get("url"),
                "path": finding["path"],
                "line": finding["line"],
                "startLine": None,
                "originalLine": finding["line"],
                "originalStartLine": None,
                "diffHunk": "",
            }],
        }
        if finding["severity"] != "unknown":
            entry["reviewerSeverity"] = finding["severity"]
            entry["reviewerSeveritySource"] = {"review_url": comment.get("url"), "commit": None}
        findings.append(entry)
    return findings


def summary_comment_overview(
    pull_request: dict[str, Any], author: str
) -> dict[str, Any] | None:
    """The overview record a review summary comment amounts to, or None.

    A comment names no commit, so it covers the head when it was posted
    after the head reached the PR (``head_arrived_at``: the head's first
    check suite or status, else its ``committedDate``); a payload without
    either takes the newest summary as current, which the timestamp-anchored
    wait already guarantees for the loop's own cycles.
    """
    comment = _current_summary_comment(pull_request, author)
    if comment is None:
        return None
    parsed = parse_summary_comment(comment.get("body"))
    if parsed is None:
        return None
    head = pull_request.get("headRefOid") or ""
    committed = head_arrived_at(pull_request)
    created = comment.get("createdAt") or ""
    comment_id = comment.get("id") or hashlib.sha1(
        (comment.get("body") or "").encode()
    ).hexdigest()[:16]
    open_findings, complete = parsed["open_findings"], parsed["complete"]
    finding_ids = [
        f"pr-comment:{comment_id}:{index}"
        for index in range(1, len(parsed["findings"]) + 1)
    ]
    declared = parsed["declared_findings"]
    if not complete and declared is not None:
        # The summary counts more findings than it lists: a job with an
        # inline-comment tool posts each finding on its line and only the
        # tally here. The threads it opened in this review round are those
        # findings; with all of them on the PR the count is accounted for,
        # and the clean gate reads their live state like any thread's.
        inline = _inline_round_threads(pull_request, author, comment)
        if _distinct_finding_count(parsed["findings"], inline) >= declared:
            open_findings, complete = declared, True
            finding_ids.extend(discussion_id for discussion_id, _path, _line in inline)
    return {
        "assessment": parsed["assessment"],
        "approving": parsed["approving"],
        "open_findings": open_findings,
        "complete": complete,
        "covers_head": bool(head) and (not committed or created >= committed),
        "commit": None,
        "submitted_at": created,
        "url": comment.get("url"),
        "finding_ids": finding_ids,
        "unlinked_findings": parsed["unlinked_findings"],
        "source": "comment",
    }


def _distinct_finding_count(
    findings: list[dict[str, Any]], inline: list[tuple[str, str | None, int | None]]
) -> int:
    """The fewest distinct findings a summary's list and its round's threads can hold.

    A job can post a finding on its line and list it in the summary too; one
    issue counted twice would cover for a finding that was never fetched. A
    listed finding and a thread on the same path and line are one finding (a
    listed finding with no line matches any thread on its path). A listed
    finding with no location could be any remaining thread, so it adds to
    the count only past the threads it could repeat.
    """
    located = [f for f in findings if f.get("path") not in (None, "(review comment)")]
    unlocated = len(findings) - len(located)
    free = [
        (path, line) for _id, path, line in inline
        if not any(
            f["path"] == path and (f.get("line") is None or line is None or f["line"] == line)
            for f in located
        )
    ]
    return len(located) + max(len(free), unlocated)


def _inline_round_threads(
    pull_request: dict[str, Any], author: str, summary: dict[str, Any]
) -> list[tuple[str, str | None, int | None]]:
    """``(discussion id, path, line)`` of the threads ``author`` opened in the review round ``summary`` closes.

    The round ends at the summary (the job posts its inline comments first and
    its summary last) and starts at the later of the author's previous summary
    and the head's arrival on the PR: a review of this head cannot have begun
    before the head existed. A sticky summary has no previous one, so only the
    head's arrival bounds its round; when that is unknown too, nothing can
    tell this round's threads from an earlier push's, and none is counted.
    """
    closed_at = summary.get("createdAt") or ""
    previous = max(
        (
            other.get("createdAt") or ""
            for other in summary_review_comments(pull_request, author)
            if (other.get("createdAt") or "") < closed_at
        ),
        default="",
    )
    arrived = head_arrived_at(pull_request) or ""
    opened_at = max(previous, arrived if arrived <= closed_at else "")
    if summary.get("rewritten") and not opened_at:
        return []
    threads: list[tuple[str, str | None, int | None]] = []
    for thread in (pull_request.get("reviewThreads") or {}).get("nodes") or []:
        if not isinstance(thread, dict):
            continue
        first = next(iter(_iter_comments(thread)), None)
        if not isinstance(first, dict) or (first.get("author") or {}).get("login") != author:
            continue
        created_at = first.get("createdAt") or ""
        if not opened_at < created_at <= closed_at:
            continue
        match = DISCUSSION_ANCHOR_RE.search(first.get("url") or "")
        if match:
            path = thread.get("path") or first.get("path")
            line = next(
                (
                    value for value in (
                        thread.get("line"), first.get("line"),
                        thread.get("originalLine"), first.get("originalLine"),
                    )
                    if isinstance(value, int)
                ),
                None,
            )
            threads.append((match.group(1), path, line))
    return threads


_PROVENANCE_UNSET = object()


def review_request_count_complete(
    pull_request: dict[str, Any],
    *,
    review_request_vendor: bool = True,
    loop_request_times: list[str] | None | object = _PROVENANCE_UNSET,
    counted_requests: int | None = None,
    provenance_incomplete: bool = False,
    baseline_adopted: bool = False,
) -> bool:
    """False when either page the count rests on is full, so it is a lower bound.

    Two pages matter. The timeline page holds the request events themselves.
    The reviews page fixes the free-cycle boundary — the vendor's first
    completed review — and a full page can hide it, which makes later requests
    look free and lets the loop run another fix/push cycle before
    request_rereview.py (which paginates) refuses the write.

    Only review-request vendors count timeline events; a comment vendor's
    count comes from PR comments, so for it this is always True.
    """
    if not review_request_vendor:
        return True
    # Provenance is the third thing the count rests on: without a local record
    # the loop cannot tell its own requests from the member's clicks. That only
    # makes the number a bound when there is something to attribute — with no
    # candidate requests at all, zero is exact. Callers that pass neither get
    # the page-limit answer alone (back-compat).
    if loop_request_times is None and counted_requests:
        return False
    # A posted request that could not be logged: its event may not have
    # reached the timeline yet, so even zero matched events is a bound.
    if provenance_incomplete:
        return False
    # Adopted history (the login's timeline events copied into the log by the
    # request side) may include the member's own clicks, so a count that
    # includes any of it is an upper bound, not an exact number.
    if baseline_adopted and counted_requests:
        return False
    # A request the loop durably recorded but whose event the timeline does
    # not show yet still consumed the cap: fewer matched events than records
    # makes the count a lower bound, not an exact number.
    if (
        isinstance(loop_request_times, list)
        and counted_requests is not None
        and counted_requests < len(loop_request_times)
    ):
        return False
    nodes = (pull_request.get("timelineItems") or {}).get("nodes") or []
    return len(nodes) < PAGE_LIMIT_TIMELINE and not reviews_page_truncated(pull_request)


def parse_copilot_overview(body: Any) -> dict[str, Any] | None:
    """Parse a Copilot review overview; None when ``body`` is not one.

    ``complete`` is False when neither a heading nor an open-findings count
    could be read; ``open_findings`` is then None so the clean gate cannot
    treat the review as a confirmed zero.
    """
    if not isinstance(body, str) or COPILOT_OVERVIEW_MARKER not in body:
        return None
    assessment = ""
    for heading in COPILOT_ASSESSMENT_RE.finditer(body):
        # The status heading opens with an emoji ("🟡 Changes recommended").
        # Early-October overviews put a "## Copilot review overview" title
        # above it; that title is not the status (PR #116 review).
        text = re.sub(r"^\W+", "", heading.group("assessment")).strip()
        if text.casefold() == "copilot review overview":
            continue
        assessment = text
        break
    open_match = COPILOT_OPEN_FINDINGS_RE.search(body) or COPILOT_OPEN_LEGACY_RE.search(body)
    open_findings: int | None = None
    if open_match:
        open_findings = int(open_match.group("count")) if open_match.group("count") else 0
    # Findings are read from the open section only. The overview also lists
    # "Previously missed (N)" items — in unchanged code, with no inline
    # thread — whose severity icons would otherwise count as unlinked open
    # findings and hold the clean gate shut on a "0 open" review (live,
    # 2026-10-11). The section is the <details> block whose <summary> holds
    # the count; a bold count outside any <summary> has no section.
    section = body
    if open_match:
        head = body[: open_match.start()]
        if head.rstrip().endswith("<summary>") or "<summary>" in head[head.rfind("\n") + 1 :]:
            end = body.find("</details>", open_match.end())
            section = body[open_match.end() : end if end != -1 else len(body)]
        else:
            section = ""
    findings = [
        {
            "severity": match.group("severity").lower(),
            "discussion_id": match.group("id"),
            "title": match.group("title").strip(),
        }
        for match in COPILOT_FINDING_RE.finditer(section)
    ]
    icon_count = len(COPILOT_SEVERITY_ICON_RE.findall(section))
    return {
        "assessment": assessment,
        "approving": bool(COPILOT_APPROVING_RE.match(assessment)),
        "open_findings": open_findings,
        "findings": findings,
        "unlinked_findings": max(icon_count - len(findings), 0),
        "complete": bool(assessment) and open_findings is not None,
    }


def parse_claude_overview(body: Any) -> dict[str, Any] | None:
    """Parse a Claude Code review body; None when ``body`` is not one.

    The hosted service's findings are its inline threads (live state), so a
    review body is ``complete`` as soon as it carries Claude's review marker:
    ``open_findings`` is the "still open from earlier reviews" count when the
    body lists one, else 0. A body-less review — the shape of each inline
    comment the claude-code-action posts — is a complete review of its head
    with no summary, for the same reason. Hosted severities come from the
    open-items block (``normal`` is Important).
    """
    if not isinstance(body, str):
        return None
    if not body.strip():
        return {
            "assessment": "", "approving": False, "open_findings": 0,
            "findings": [], "unlinked_findings": 0, "complete": True,
        }
    if not CLAUDE_OVERVIEW_MARKER_RE.search(body):
        return None
    text = re.sub(r"<!--.*?-->", "", body, flags=re.DOTALL)
    text = re.sub(r"<details>.*?</details>", "", text, flags=re.DOTALL | re.IGNORECASE)
    assessment = _assessment_of(text)
    open_findings = 0
    findings: list[dict[str, Any]] = []
    open_match = CLAUDE_OPEN_ITEMS_RE.search(body)
    if open_match:
        open_findings = int(open_match.group("count"))
        for item in CLAUDE_OPEN_ITEM_LINE_RE.finditer(open_match.group("items")):
            findings.append({
                "severity": CLAUDE_OPEN_ITEM_SEVERITIES.get(item.group("severity"), "unknown"),
                "discussion_id": item.group("id"),
                "title": f"{item.group('path')}:{item.group('line')}",
            })
    return {
        "assessment": assessment,
        "approving": summary_approves(text),
        "open_findings": open_findings,
        "findings": findings,
        "unlinked_findings": max(open_findings - len(findings), 0),
        "complete": True,
    }


def parse_reviewer_overview(body: Any, author: str) -> dict[str, Any] | None:
    """Parse ``author``'s review body in its vendor's overview format, or None."""
    vendor = review_vendors.vendor_for(author)
    if vendor is review_vendors.CLAUDE:
        return parse_claude_overview(body)
    if vendor is review_vendors.COPILOT:
        return parse_copilot_overview(body)
    return None


def _reviews_oldest_first(pull_request: dict[str, Any], author: str) -> list[dict[str, Any]]:
    """``author``'s submitted reviews, oldest first.

    PENDING reviews are excluded, as ``head_review()`` excludes them: a draft
    GraphQL happens to expose is not a review of the head. Counting one would
    report the head as covered — sending the loop to ``overview_unparseable``
    on an empty draft body, or clearing the clean gate on a zero-finding draft
    that was never submitted.
    """
    return sorted(
        (
            review for review in filter_reviews(pull_request, author)
            if review.get("state") not in ("PENDING", "DISMISSED")
        ),
        key=lambda review: review.get("submittedAt") or "",
    )


def copilot_overview_severities(
    pull_request: dict[str, Any], author: str
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """discussion_id → {severity, review_url, commit} across ``author``'s overviews, newest wins.

    Every overview is read, not only the newest: an open thread from cycle 1
    that cycle 2's overview no longer lists would otherwise lose its grade.
    Thread identity is the discussion id, which is stable across heads, so the
    provenance (which review, which commit) travels with the grade. Findings an
    overview lists without a discussion link have no thread to annotate; they
    are reported as warnings so nothing is silently dropped.
    """
    severities: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    for review in _reviews_oldest_first(pull_request, author):
        parsed = parse_reviewer_overview(review.get("body"), author)
        if parsed is None:
            continue
        for finding in parsed["findings"]:
            severities[finding["discussion_id"]] = {
                "severity": finding["severity"],
                "review_url": review.get("url"),
                "commit": (review.get("commit") or {}).get("oid"),
            }
        if parsed["unlinked_findings"]:
            warnings.append(
                f"{parsed['unlinked_findings']} finding(s) in the {author} review "
                f"overview at {review.get('url')} have no inline thread and are not "
                "listed below."
            )
    return severities, warnings


def annotate_reviewer_severity(
    threads: list[dict[str, Any]], severities: dict[str, dict[str, Any]]
) -> None:
    """Attach overview severities (and their provenance) to threads by discussion anchor.

    Additive only: a thread the overview does not grade is left exactly as it
    was, so a parsing failure can never drop or demote a thread.
    """
    if not severities:
        return
    for thread in threads:
        for comment in _iter_comments(thread):
            match = DISCUSSION_ANCHOR_RE.search(comment.get("url") or "")
            if match and match.group(1) in severities:
                graded = severities[match.group(1)]
                thread["reviewerSeverity"] = graded["severity"]
                thread["reviewerSeveritySource"] = {
                    "review_url": graded["review_url"],
                    "commit": graded["commit"],
                }
                break


def _overview_record(review: dict[str, Any], parsed: dict[str, Any] | None, head: str) -> dict[str, Any]:
    commit = (review.get("commit") or {}).get("oid")
    record = {
        "assessment": parsed["assessment"] if parsed else "",
        "approving": parsed["approving"] if parsed else False,
        "open_findings": parsed["open_findings"] if parsed else None,
        "complete": bool(parsed and parsed["complete"]),
        "covers_head": bool(commit) and commit == head,
        "commit": commit,
        "submitted_at": review.get("submittedAt"),
        "url": review.get("url"),
        "finding_ids": [f["discussion_id"] for f in parsed["findings"]] if parsed else [],
        "unlinked_findings": parsed["unlinked_findings"] if parsed else 0,
    }
    refusal = None if parsed else review_vendors.review_refusal_kind(review.get("body"))
    if refusal:
        # The review is the reviewer declining to review (Copilot out of
        # quota): the head was answered, but not reviewed.
        record["refusal"] = refusal
        record["assessment"] = " ".join((review.get("body") or "").split())[:200]
    return record


def reviewer_overview_for(pull_request: dict[str, Any], author: str) -> dict[str, Any] | None:
    """The reviewer overview, for vendors whose reviews name their head (Copilot, Claude).

    For Codex and Gemini a head review would otherwise come back as a
    fabricated, unparseable one. For a vendor whose verdict may be a
    top-level comment (Claude), the newer of its head review and its newest
    summary comment is the current verdict: the action's "No issues found"
    note posted after the inline findings is what clears the PR.
    """
    if not reviewer_resolver.head_reviews_for(author):
        return None
    overview = latest_reviewer_overview(pull_request, author)
    if reviewer_resolver.summary_comments_for(author):
        summary = summary_comment_overview(pull_request, author)
        if summary is not None and (
            overview is None
            or (summary.get("submitted_at") or "") > (overview.get("submitted_at") or "")
        ):
            return summary
    return overview


def latest_reviewer_overview(
    pull_request: dict[str, Any], author: str
) -> dict[str, Any] | None:
    """The overview that describes the PR head, or the newest one, or None.

    The newest ``author`` review *of the head commit* wins even when its body
    is not a readable overview: it still proves the head was reviewed
    (``covers_head: true``, ``complete: false``), which is "unparseable", not
    "no review for head" — the waiter is already satisfied, so telling the
    loop to wait would be a dead end. With no head review, the newest
    readable overview is reported with ``covers_head: false``.
    """
    head = pull_request.get("headRefOid") or ""
    waiting = newest_unanswered_request_at(pull_request, author)
    listed = vendor_request_listed(pull_request, author)
    newest_first = list(reversed(_reviews_oldest_first(pull_request, author)))

    def current(review: dict[str, Any]) -> bool:
        # Of the head, and not superseded by a later, still unanswered request
        # on that head, whether that request shows on the timeline yet or is
        # only listed. Same pairing as head_review() and the request side.
        return bool(head) and not listed and (review.get("commit") or {}).get("oid") == head and not (
            waiting and (review.get("submittedAt") or "") <= waiting
        )

    for review in newest_first:
        if current(review):
            return _overview_record(review, parse_reviewer_overview(review.get("body"), author), head)
    for review in newest_first:
        parsed = parse_reviewer_overview(review.get("body"), author)
        if parsed is not None:
            record = _overview_record(review, parsed, head)
            if record["covers_head"] and not current(review):
                record["covers_head"] = False
            return record
    return None


def discussion_ids_on_pr(pull_request: dict[str, Any]) -> set[str]:
    """Discussion ids of every review thread on the PR, in any state."""
    ids: set[str] = set()
    for thread in (pull_request.get("reviewThreads") or {}).get("nodes") or []:
        if not isinstance(thread, dict):
            continue
        for comment in _iter_comments(thread):
            match = DISCUSSION_ANCHOR_RE.search(comment.get("url") or "")
            if match:
                ids.add(match.group(1))
    return ids


def clean_blocked_by(
    threads: list[dict[str, Any]],
    overview: dict[str, Any] | None,
    *,
    head_review_vendor: bool,
    known_thread_ids: set[str] | None = None,
) -> str | None:
    """Why zero actionable threads is *not yet* clean for a head-reviewing vendor.

    Threads always win: with any actionable thread the gate does not apply,
    and the overview is never a reason to drop one. With none, a Copilot or
    Claude PR is clean when a complete overview on the current head reports
    zero open findings, or when every finding it does report has a thread on
    the PR (``known_thread_ids``, any state): the overview is a snapshot
    taken at review time, thread state is live, and the normal
    classification already decided those threads (spec §5.3). A reported
    finding the fetch never saw — no thread link, or a link to a thread that
    is not on the PR — still blocks. Vendors whose reviews name no commit
    (Codex, Gemini) have no overview gate.
    """
    if threads or not head_review_vendor:
        return None
    if overview is not None and overview.get("refusal") and overview.get("covers_head"):
        return "reviewer_refused"
    if overview is None or not overview.get("covers_head"):
        return "no_review_for_head"
    if not overview.get("complete") or overview.get("open_findings") is None:
        return "overview_unparseable"
    open_findings = overview.get("open_findings") or 0
    if open_findings > 0:
        if known_thread_ids is None or overview.get("unlinked_findings"):
            return "overview_reports_open_findings"
        linked = overview.get("finding_ids") or []
        # `open_findings` is the authoritative count; `finding_ids` is only what
        # the parser could recognize. Fewer links than findings means one is
        # unaccounted for — a markup change that drops a severity icon must not
        # read as clean just because the links that did parse are known.
        if len(linked) < open_findings:
            return "overview_reports_open_findings"
        if any(fid not in known_thread_ids for fid in linked):
            return "overview_reports_open_findings"
    return None


def cap_count_attributable(
    loop_request_times: list[str] | None,
    agent_login: str | None,
    *,
    no_agent_filter: bool = False,
    provenance_incomplete: bool = False,
) -> bool:
    """Can the re-review count be charged to this agent, so it may prove the cap?

    Yes with a local record, a resolved login (the actor fallback is then an
    upper bound on this agent) or an explicit ``--no-agent-filter`` (every
    actor's requests count, as its help says). No when the record is
    explicitly incomplete: a posted request could not be logged, the request
    side then answers ``uncountable_count`` regardless of the cap, and a
    ``limitReached`` here would send the member to raise a cap that cannot
    continue the loop (PR #120 review). With neither record nor login the
    count is every actor's requests and proves nothing.
    """
    if provenance_incomplete:
        return False
    return loop_request_times is not None or agent_login is not None or no_agent_filter


def rereview_limit_reached(
    pull_request: dict[str, Any],
    author: str | None,
    used: int,
    limit: int,
    *,
    attributable: bool = True,
) -> bool:
    """Has the loop used its re-review cap?

    For a review-request vendor (Copilot) with no completed review yet, the
    next request is the free cycle 0, which request_rereview.py allows even
    at a cap of 0, so the limit cannot be reached before that first review.
    Without local provenance ``used`` is the actor fallback: every request
    under the member's login, manual clicks included. That upper bound
    counts toward the cap, exactly as the request side counts it (an early
    ``capped`` is answered by raising the cap; refusing it as unknown
    stopped every first run on a second machine), but only while the count
    is ``attributable``: a local record or a resolved login. With neither
    the count is every actor's requests and proves nothing about this
    agent, which the request side reports as unknown, and so does this
    (PR #120 review). A page-limited count is a lower bound and still
    proves the cap.
    """
    vendor = review_vendors.vendor_for(author) if author else None
    if vendor is not None and vendor.trigger_kind == "review_request":
        first = reviewer_resolver.first_completed_review_at(
            (pull_request.get("reviews") or {}).get("nodes") or [], vendor
        )
        if not first or not attributable:
            return False
    return used >= limit


def rereview_requests(
    pull_request: dict[str, Any],
    agent_login: str | None = None,
    *,
    review_trigger_mention: str | None = DEFAULT_REVIEW_TRIGGER_MENTION,
    reviewer_login: str | None = None,
    loop_request_times: list[str] | None = None,
    push_review_waits: list[str] | None = None,
) -> list[dict[str, Any]]:
    """The re-review requests the loop cap counts.

    Comment vendors (Gemini, Codex, Claude): comments that mention the
    reviewer with the word "review", plus the cycles the loop waited on a
    push review instead of pinging (``push_review_waits``, the times
    request_rereview.py recorded). Review-request vendors (Copilot): ReviewRequestedEvents
    for that vendor made after its first completed review — the shared rule in
    ``reviewer_resolver.counted_review_requests``, so this count can never
    disagree with request_rereview.py's. When agent_login is provided, only
    the agent's own requests count, so arbitrary humans cannot consume the cap.
    """
    vendor = review_vendors.vendor_for(reviewer_login) if reviewer_login else None
    if vendor is not None and vendor.trigger_kind == "review_request":
        return reviewer_resolver.counted_review_requests(
            (pull_request.get("timelineItems") or {}).get("nodes") or [],
            agent_login=agent_login,
            vendor=vendor,
            first_completed_review_at=reviewer_resolver.first_completed_review_at(
                (pull_request.get("reviews") or {}).get("nodes") or [], vendor
            ),
            # The same local provenance request_rereview.py enforces the cap
            # with, so the displayed count and the enforced count agree. A
            # request the member clicked themselves is not the loop's.
            loop_request_times=loop_request_times,
        )
    if not review_trigger_mention:
        return []
    out = []
    trigger_re = _review_trigger_re(review_trigger_mention)
    for comment in pull_request.get("comments", {}).get("nodes", []):
        if not trigger_re.search(comment.get("body") or ""):
            continue
        if agent_login is not None:
            login = (comment.get("author") or {}).get("login") or ""
            if login != agent_login:
                continue
        out.append(comment)
    out.extend({"createdAt": at, "pushReviewWait": True} for at in push_review_waits or [])
    return out


def gh_authenticated_login() -> str | None:
    """Return the gh-authenticated user login, or None if it can't be resolved."""
    try:
        result = run_gh(["api", "user", "--jq", ".login"])
    except RuntimeError:
        return None
    if isinstance(result, str) and result.strip():
        return result.strip()
    return None


def nonnegative_int(value: str) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError) as err:
        raise argparse.ArgumentTypeError(
            f"invalid int value: {value!r}"
        ) from err
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return parsed


def effective_rereview_limit(cli_value: int | None, prefs: dict[str, Any]) -> int:
    if cli_value is not None:
        return cli_value
    value = prefs.get("max_rereview_requests", DEFAULT_REREVIEW_LIMIT)
    if isinstance(value, bool):
        return DEFAULT_REREVIEW_LIMIT
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isdigit():
            return int(stripped)
    return DEFAULT_REREVIEW_LIMIT


def _direct_preferences_path() -> Path:
    """Mirror ``judge.prefs_path()`` for the fallback path when ``judge`` is unavailable."""
    return state_dir() / "preferences.json"


# Defaults that match the canonical ``judge.load_preferences()`` contract. The
# fallback path layers loaded values on top of this so downstream callers can
# read any documented key (``judge_mode``, ``judge_model``, etc.) without
# guarding against KeyError when the optional ``judge`` module is missing.
_FALLBACK_PREFS_DEFAULTS: dict[str, Any] = {
    "schema_version": 2,
    "judge_mode": "off",
    "judge_model": "gpt-4o-mini",
    "judge_tip_shown": False,
    "max_rereview_requests": DEFAULT_REREVIEW_LIMIT,
    "profiles": {},
    "set_at": "",
}


def load_preferences_with_fallback() -> dict[str, Any]:
    """Load user preferences, falling back to a direct JSON read.

    Primary path: ``judge.load_preferences()`` (canonical loader with full
    schema validation). If the optional ``judge`` module cannot be imported
    (minimal install, broken install, vendored layout), read
    ``preferences.json`` directly so persistent settings like
    ``max_rereview_requests`` still take effect. Any failure is surfaced to
    stderr with a hint rather than silently dropped.

    The returned dict is always populated with the documented preference keys
    (defaults from ``_FALLBACK_PREFS_DEFAULTS`` overlaid by saved values), so
    callers can read keys like ``judge_model`` without KeyError handling.
    """
    try:
        from judge import load_preferences  # noqa: PLC0415
    except ImportError:
        print(
            "warning: optional 'judge' module not importable; reading "
            "preferences.json directly. Reinstall gh-review-loop "
            "to restore full judge-eval support.",
            file=sys.stderr,
        )
    else:
        try:
            return load_preferences()
        except Exception as err:
            print(
                f"warning: judge.load_preferences() failed ({err!s}); "
                "falling back to direct preferences.json load.",
                file=sys.stderr,
            )

    path = _direct_preferences_path()
    if not path.exists():
        prefs = dict(_FALLBACK_PREFS_DEFAULTS)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(prefs, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
        except OSError:
            pass
        return prefs
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as err:
        print(
            f"warning: could not read {path} ({err!s}); ignoring saved preferences.",
            file=sys.stderr,
        )
        return dict(_FALLBACK_PREFS_DEFAULTS)
    if not isinstance(data, dict):
        print(
            f"warning: {path} did not contain a JSON object; ignoring saved preferences.",
            file=sys.stderr,
        )
        return dict(_FALLBACK_PREFS_DEFAULTS)
    return {**_FALLBACK_PREFS_DEFAULTS, **data}


def post_pr_comment(pr: PullRequest, body: str, *, dry_run: bool = False) -> None:
    """Post a comment on the PR via gh."""
    pr_ref = f"{pr.owner}/{pr.repo}#{pr.number}"
    if dry_run:
        print(f"[dry-run] would post receipt to {pr_ref}:\n{body}", file=sys.stderr)
        return
    proc = subprocess.run(
        ["gh", "pr", "comment", str(pr.number), "--repo", f"{pr.owner}/{pr.repo}", "--body", body],
        check=False, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:
        message = proc.stderr.strip() or proc.stdout.strip()
        raise RuntimeError(f"gh pr comment failed: {message}")


# ---------------------------------------------------------------------------
# Sticky receipt: a single PR comment that gets edited in place across
# multiple loop invocations on the same PR. Provides background visibility
# in the GitHub UI without spamming new comments per cycle.
# ---------------------------------------------------------------------------

# Marker embedded in the rendered body so a sticky receipt can be identified
# even if the local state file is wiped. Used as a fallback discovery key.
STICKY_RECEIPT_MARKER = "<!-- gh-review-loop:sticky-receipt -->"


# State-file primitives (sticky_state_path/load/save, active-run queries,
# the loop-active sentinel) live in loop_state so the hook gates can import
# them without paying this module's full import cost. Re-exported above.


def _state_key(pr: PullRequest) -> str:
    return f"{pr.owner}/{pr.repo}#{pr.number}"


def loop_request_times(pr: PullRequest, reviewer_login: str | None) -> list[str] | None:
    """Timestamps this loop recorded for its own review requests on ``pr``.

    None means "no usable record": the reviewer is not a review-request vendor
    (the comment path counts mentions, not events), the PR has no local
    history, or a state write failed after a POST and marked the history
    incomplete. The caller then keeps the actor filter — an over-count, which
    is the safe direction — and reports the count as incomplete.
    """
    vendor = review_vendors.vendor_for(reviewer_login) if reviewer_login else None
    if vendor is None or vendor.trigger_kind != "review_request":
        return None
    return reviewer_resolver.loop_request_times_from_entry(
        load_sticky_state().get(_state_key(pr), {}),
        vendor,
        loop_state.read_request_log(f"{pr.owner}/{pr.repo}", pr.number),
    )


def push_review_wait_times(pr: PullRequest, reviewer_login: str | None) -> list[str]:
    """When this loop waited on ``reviewer_login``'s push review instead of pinging.

    Display and the ``capped`` outcome only: request_rereview.py enforces the
    cap and treats a torn log as unknown, so here it reads as none.
    """
    vendor = review_vendors.vendor_for(reviewer_login) if reviewer_login else None
    if vendor is None or not vendor.summary_comments:
        return []
    waits = reviewer_resolver.push_review_waits(
        loop_state.read_request_log(f"{pr.owner}/{pr.repo}", pr.number), vendor
    )
    return sorted(wait.get("at") or "" for wait in waits or [])


def read_reviewer_selection(pr: PullRequest) -> dict[str, Any] | None:
    entry = load_sticky_state().get(_state_key(pr), {})
    reviewer = entry.get("reviewer") if isinstance(entry, dict) else None
    if not isinstance(reviewer, dict):
        return None
    login = reviewer.get("login")
    if not isinstance(login, str) or not login:
        return None
    return dict(reviewer)


def save_reviewer_selection(pr: PullRequest, reviewer: dict[str, Any]) -> None:
    key = _state_key(pr)

    def mutate(state: dict[str, Any]) -> None:
        entry = state.get(key)
        entry = dict(entry) if isinstance(entry, dict) else {}
        entry["reviewer"] = dict(reviewer)
        state[key] = entry

    mutate_sticky_state(mutate)


def clear_reviewer_selection(pr: PullRequest) -> bool:
    key = _state_key(pr)

    def mutate(state: dict[str, Any]) -> bool:
        entry = state.get(key)
        if not isinstance(entry, dict) or "reviewer" not in entry:
            return False
        del entry["reviewer"]
        state[key] = entry
        return True

    return mutate_sticky_state(mutate)


def read_render_baseline(pr: PullRequest, author: str) -> dict[str, str]:
    """thread_id → render_fp emitted on the previous cycle, per (pr, author).

    The delta collapse (#95) compares against the *immediately previous* cycle,
    never a seen-ever set — that is what makes an A→B→A thread render full on
    the third cycle. Empty when never saved (cycle 1 → everything full).
    """
    entry = load_sticky_state().get(_state_key(pr), {})
    if not isinstance(entry, dict):
        return {}
    baselines = entry.get("render_baseline")
    if not isinstance(baselines, dict):
        return {}
    fps = baselines.get(author)
    if not isinstance(fps, dict):
        return {}
    return {k: v for k, v in fps.items() if isinstance(k, str) and isinstance(v, str)}


def save_render_baseline(pr: PullRequest, author: str, fps: dict[str, str]) -> None:
    """Replace the (pr, author) render baseline with this cycle's fingerprints.

    Call ONLY after the rendered output was successfully emitted — persisting
    before emission would collapse threads the agent never saw. Replacement
    (not merge) keeps the baseline scoped to the previous cycle.
    """
    key = _state_key(pr)

    def mutate(state: dict[str, Any]) -> None:
        entry = state.get(key)
        entry = dict(entry) if isinstance(entry, dict) else {}
        baselines = entry.get("render_baseline")
        baselines = dict(baselines) if isinstance(baselines, dict) else {}
        baselines[author] = dict(fps)
        entry["render_baseline"] = baselines
        state[key] = entry

    mutate_sticky_state(mutate)


def reviewer_selection_state(record: dict[str, Any], *, source: str) -> dict[str, Any]:
    """Project a persisted reviewer record into the loop's selection state.

    Vendor facts are re-derived from the login rather than trusted from the
    record, so selections persisted before a vendor was known (Codex records
    written with ``review_trigger: null``) heal instead of permanently
    disabling re-review requests for that PR. The login itself is canonicalized
    for the same reason: a record holding an alias (``@copilot``) would request
    the right reviewer and then never match its review, because review and
    thread filtering compare authors exactly against this value.
    """
    # A login bound to a vendor (--reviewer-vendor) is known only through the
    # record; restore the binding before any vendor lookup below.
    reviewer_resolver.bind_from_record(record)
    login = reviewer_resolver.canonical_login(record["login"])
    known_display_name = reviewer_resolver.display_name_for(login)
    display_name = record.get("display_name") or known_display_name
    if review_vendors.vendor_for(login):
        display_name = known_display_name
    trigger_kind = reviewer_resolver.trigger_kind_for(login)
    # A record saved before the vendor was known may carry a mention for a
    # vendor that is re-reviewed by request; a comment never triggers it, so
    # the mention is dropped rather than advertised.
    review_trigger = None
    if trigger_kind == "comment":
        review_trigger = record.get("review_trigger") or reviewer_resolver.trigger_for(login)
    state = {
        "login": login,
        "display_name": display_name,
        "review_trigger": review_trigger,
        "trigger_kind": trigger_kind,
        "request_login": reviewer_resolver.request_login_for(login),
        "auto_reviews": reviewer_resolver.auto_reviews(login),
        "source": source,
        "confirmation_required": source in {"default_unconfirmed", "none_configured"},
        # True whenever an actual choice backs the selection. A suggestion the
        # user has not accepted is not a configuration.
        "configured": source not in {"default_unconfirmed", "none_configured"},
        "candidates_partial": False,
    }
    # Which known vendor's trigger and formats apply when the login is not
    # the vendor's own (a CI job posting Claude's review as github-actions).
    if review_vendors.bound_login(login):
        state["vendor"] = reviewer_resolver.vendor_key_for(login)
    return state


def resolve_reviewer_selection(args: argparse.Namespace, pr: PullRequest) -> dict[str, Any]:
    login = args.reviewer or args.author
    if login:
        source = args.reviewer_source if args.reviewer else "explicit"
        record = reviewer_resolver.make_reviewer_record(
            login,
            display_name=args.reviewer_name,
            review_trigger=args.review_trigger_mention,
            source=source,
            vendor=args.reviewer_vendor,
        )
        save_reviewer_selection(pr, record)
        return reviewer_selection_state(record, source=source)

    persisted = read_reviewer_selection(pr)
    if persisted:
        return reviewer_selection_state(persisted, source="persisted")

    # Nothing discovered, nothing persisted. Do not guess a vendor. Any default
    # is wrong for someone: assuming a bot that reviews on its own turns "no
    # reviewer here" into a full-timeout wait, and assuming a ping-first bot
    # posts a mention on the user's PR for a reviewer they never chose. Report
    # the state and let the caller ask.
    #
    # SUGGESTED_* is what the caller may *offer*, not what it may assume. It is
    # a ping-first vendor precisely so that accepting the offer produces a real
    # cycle 0 instead of a wait.
    record = reviewer_resolver.make_reviewer_record(
        SUGGESTED_AUTHOR,
        display_name=SUGGESTED_PROVIDER_NAME,
        review_trigger=SUGGESTED_REVIEW_TRIGGER_MENTION,
        source="none_configured",
    )
    state = reviewer_selection_state(record, source="none_configured")
    state["configured"] = False
    state["unconfirmed"] = True
    state["suggestion"] = {
        "login": SUGGESTED_AUTHOR,
        "display_name": SUGGESTED_PROVIDER_NAME,
        "review_trigger": SUGGESTED_REVIEW_TRIGGER_MENTION,
        "auto_reviews": reviewer_resolver.auto_reviews(SUGGESTED_AUTHOR),
    }
    state["candidates"] = []
    state["message"] = unconfigured_reviewer_message([])
    return state


def unconfigured_reviewer_message(candidates: list[dict[str, Any]]) -> str:
    """What an unconfigured fetch tells the agent, naming the reviewers seen.

    Without the names, the only reviewer in the output was the suggestion the
    filter fell back to, and an agent took it for the selection.
    """
    if not candidates:
        return (
            "No reviewer bot has commented on this PR and none is configured. "
            "Ask the user to pick one, or to ping "
            f"{SUGGESTED_REVIEW_TRIGGER_MENTION} to start a review. Do not wait on "
            "an unconfirmed reviewer."
        )
    seen = "; ".join(
        f"{candidate['display_name']} `{candidate['login']}` (select with "
        f"--reviewer {candidate['login']}"
        + (f" --reviewer-vendor {candidate['vendor']}" if candidate.get("vendor") else "")
        + " --reviewer-source confirmed)"
        for candidate in candidates
    )
    return (
        "No reviewer is configured for this PR; the threads below are filtered by "
        f"the unconfirmed suggestion, not a selection. Reviewers seen on this PR: {seen}. "
        "Confirm one with the user before any edit or re-review request. Do not "
        "wait on an unconfirmed reviewer."
    )


def update_run_tracking(
    pr: PullRequest,
    findings: list[tuple[str, str | None]],
    *,
    bump_session_cycle: bool = True,
) -> None:
    """Merge this invocation's findings into the run's tracking state.

    ``findings`` is a list of (thread_id, path) pairs. Sets ``started_at`` on
    the first call of a run; unions ids/paths on every call. Stored under the
    existing ``owner/repo#number`` key so it rides alongside sticky state.
    ``bump_session_cycle=False`` (the --cycle-summary path) keeps the
    session-cycle ordinal frozen: a read-only summary re-run must not start a
    new cycle.

    The session-cycle ordinal advances on evidence that the previous cycle
    actually *transitioned* (pushed and asked for a re-review), not merely
    that it emitted a summary — see the rules below.
    """
    key = _state_key(pr)
    repo_full = f"{pr.owner}/{pr.repo}"

    def mutate(state: dict[str, Any]) -> None:
        _update_run_tracking_in(state, key, repo_full, findings, bump_session_cycle)

    mutate_sticky_state(mutate)
    # Freshen the loop-active sentinel so the hooks.json shell guard lets the
    # gates run for the duration of this loop (and the 24h TTL restarts).
    # Without the marker the guard exits before Python starts, so the gates are
    # off even though this run is active — never let that happen silently.
    if not touch_sentinel():
        print(
            f"warning: could not write the loop-active sentinel at {sentinel_path()}. "
            "The loop continues, but its edit gate, push gate, and Stop-hook "
            "summary backstop stay disabled until the sentinel can be created.",
            file=sys.stderr,
        )


def _update_run_tracking_in(
    state: dict[str, Any],
    key: str,
    repo_full: str,
    findings: list[tuple[str, str | None]],
    bump_session_cycle: bool,
) -> None:
    """The in-place half of ``update_run_tracking``, applied under the state lock."""
    entry = state.get(key, {})
    run = entry.get("run", {})
    if "started_at" not in run:
        run["started_at"] = _now_iso()
    # Monotonic counter bumped on every fetch. The loop's Stop-hook backstop
    # compares it against last_summary_seq to tell whether the run advanced
    # since the agent last emitted a summary (see summary_is_stale).
    prev_seq = _safe_int(run.get("update_seq", 0))
    run["update_seq"] = prev_seq + 1
    # Script-owned session-cycle ordinal (#104): 1 on the run's first fetch,
    # +1 only once the previous cycle has demonstrably ENDED. Narration copies
    # this number; the model must never compute it — model-tracked counters
    # drift across context compaction.
    #
    # A cycle ends when it emitted its summary AND transitioned through a new
    # re-review request. The re-review count is the transition evidence: a
    # session interrupted after `--cycle-summary` but before the push/re-review
    # resumes with a `--full` recovery fetch, which is still *finishing the
    # same cycle*. Treating the summary alone as the boundary mislabeled that
    # fetch (and every later narration line and metric) as a new cycle (#111
    # review). Summary staleness is deliberately NOT part of this test: a
    # recovery fetch advances update_seq past last_summary_seq, which would
    # then block the legitimate bump for the rest of the run.
    # Transition evidence is LOCAL: `request_rereview.py` appends one cycle
    # stamp per request it actually posts. Deriving it from the PR's comments
    # failed three different ways (#111 review) — `comments(last:100)` makes
    # the count non-monotonic on busy PRs, the all-user fallback count leaks
    # other people's pings when the agent login cannot be resolved, and PR
    # history outlives `clear_run_tracking()`. The stamps live in an
    # append-only log beside the provenance log, not in this file: a fetch
    # or hook that loaded state.json before the POST and saved afterwards
    # erased an in-file counter, and the baseline below then never saw the
    # transition (PR #116 review). The in-file `rereviews_posted` counter is
    # still read for runs that were mid-cycle before the stamps moved.
    #
    # The summary is CONSUMED when it advances a cycle. `last_summary_seq > 0`
    # was a permanently-true flag once any summary had been emitted, so a
    # second re-review arriving before the new cycle wrote its own summary
    # advanced the ordinal twice off one stale summary (#111 review).
    posted = _safe_int(run.get("rereviews_posted", 0)) + loop_state.count_cycle_stamps(
        repo_full, int(key.rpartition("#")[2])
    )
    posted_baseline = _safe_int(run.get("rereviews_posted_at_cycle_start", 0))
    summary_seq = _safe_int(run.get("last_summary_seq", 0))
    summary_consumed = _safe_int(run.get("summary_consumed_seq", 0))
    if "session_cycle" not in run:
        run["session_cycle"] = 1
        run["rereviews_posted_at_cycle_start"] = posted
    elif (
        bump_session_cycle
        and summary_seq > summary_consumed
        and posted > posted_baseline
    ):
        run["session_cycle"] = _safe_int(run.get("session_cycle")) + 1
        run["rereviews_posted_at_cycle_start"] = posted
        run["summary_consumed_seq"] = summary_seq
    ids = set(run.get("finding_ids", []))
    paths = set(run.get("finding_paths", []))
    for thread_id, path in findings:
        if thread_id:
            ids.add(thread_id)
        if path:
            paths.add(path)
    run["finding_ids"] = sorted(ids)
    run["finding_paths"] = sorted(paths)
    entry["run"] = run
    state[key] = entry


def read_run_tracking(pr: PullRequest) -> dict[str, Any]:
    """The PR's run block, or {}. A hand-edited entry or run that is not a
    dict reads as absent rather than raising mid-fetch."""
    entry = load_sticky_state().get(_state_key(pr))
    run = entry.get("run") if isinstance(entry, dict) else None
    return run if isinstance(run, dict) else {}


def clear_run_tracking(pr: PullRequest) -> None:
    """Tear down the run accumulator and the delta baseline for this PR.

    The render baseline (#95) is only meaningful while the full render it
    fingerprints is still in the agent's context. Terminal completion ends that
    context, so leaving the baseline behind would collapse threads a *later*
    session has never seen down to URL-only stubs on its very first fetch.
    Clearing both together makes the next run start from a full render.
    """

    def mutate(state: dict[str, Any]) -> None:
        for key in flow_mode.pr_keys(state, f"{pr.owner}/{pr.repo}", pr.number):
            entry = state[key]
            if isinstance(entry, dict):
                for field in ("run", "render_baseline", flow_mode.FLOW_KEY):
                    entry.pop(field, None)

    mutate_sticky_state(mutate)
    # Drop the sentinel only when no loop remains anywhere — another repo's
    # concurrent loop still needs the hooks live.
    if not any_active_run():
        clear_sentinel()


def begin_wait_chunk(pr: PullRequest, after_iso: str | None) -> dict[str, Any]:
    """Open one wait chunk: load cross-chunk wait state, applying the reset rule.

    Reset rule (prevents cross-cycle leakage): if the stored anchor differs
    from ``after_iso``, all wait progress (started_at, checks, settle state)
    belongs to a previous cycle's wait and is discarded. ``checks`` counts
    chunk invocations, incremented once per call. Fails open: state I/O
    errors yield a fresh single-chunk state rather than crashing the wait.
    """
    key = _state_key(pr)
    captured: dict[str, Any] = {}

    def mutate(state: dict[str, Any]) -> dict[str, Any]:
        entry = state.get(key)
        entry = dict(entry) if isinstance(entry, dict) else {}
        run = entry.get("run")
        run = dict(run) if isinstance(run, dict) else {}
        wait = run.get("wait")
        wait = dict(wait) if isinstance(wait, dict) else {}
        if wait.get("after") != after_iso:
            wait = {"after": after_iso}
        if not isinstance(wait.get("started_at"), str) or not wait.get("started_at"):
            wait["started_at"] = metrics.now_iso()
        wait["checks"] = _safe_int(wait.get("checks")) + 1
        run["wait"] = wait
        entry["run"] = run
        state[key] = entry
        captured["wait"] = wait
        return wait

    try:
        return mutate_sticky_state(mutate)
    except OSError as exc:
        print(f"warning: could not persist wait state: {exc}", file=sys.stderr)
        return captured.get("wait") or {
            "after": after_iso, "started_at": metrics.now_iso(), "checks": 1,
        }


def read_wait_state(pr: PullRequest) -> dict[str, Any]:
    run = read_run_tracking(pr)
    wait = run.get("wait") if isinstance(run, dict) else None
    return dict(wait) if isinstance(wait, dict) else {}


def _update_wait_state(pr: PullRequest, updates: dict[str, Any]) -> None:
    key = _state_key(pr)

    def mutate(state: dict[str, Any]) -> None:
        entry = state.get(key)
        entry = dict(entry) if isinstance(entry, dict) else {}
        run = entry.get("run")
        run = dict(run) if isinstance(run, dict) else {}
        wait = run.get("wait")
        wait = dict(wait) if isinstance(wait, dict) else {}
        wait.update(updates)
        run["wait"] = wait
        entry["run"] = run
        state[key] = entry

    try:
        mutate_sticky_state(mutate)
    except OSError as exc:
        print(f"warning: could not persist wait state: {exc}", file=sys.stderr)


def save_wait_settle(pr: PullRequest, fingerprint: str, since_iso: str) -> None:
    """Persist the settle phase so a chunk boundary never restarts the quiet period."""
    _update_wait_state(pr, {"stable_fingerprint": fingerprint, "stable_since": since_iso})


def save_wait_snapshot(pr: PullRequest, snapshot: dict[str, Any]) -> None:
    """Persist the last non-ready chunk result for --wait-heartbeat rendering."""
    _update_wait_state(pr, {"last_snapshot": dict(snapshot)})


def clear_wait_state(pr: PullRequest) -> None:
    key = _state_key(pr)

    def mutate(state: dict[str, Any]) -> None:
        entry = state.get(key)
        if isinstance(entry, dict) and isinstance(entry.get("run"), dict):
            entry["run"].pop("wait", None)

    try:
        mutate_sticky_state(mutate)
    except OSError as exc:
        print(f"warning: could not clear wait state: {exc}", file=sys.stderr)


WAIT_FIRST_CHUNK_SECONDS = 60
WAIT_SECOND_CHUNK_SECONDS = 300
WAIT_LATER_CHUNK_SECONDS = 900

# Cadence of the one-line liveness heartbeat a blocking --wait writes to
# stderr while polling — the signal a user inspects when the wait runs as a
# background task.
WAIT_HEARTBEAT_INTERVAL_SECONDS = 60


def _parse_iso_utc(value: Any) -> _dt.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return _dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=_dt.timezone.utc
        )
    except ValueError:
        return None


def wait_elapsed_seconds(
    wait: dict[str, Any],
    after_iso: str | None,
    now: _dt.datetime | None = None,
) -> int:
    """Total wait elapsed, robust to state loss.

    ``max(now - started_at, now - after)``: if sticky state is corrupted or
    deleted, a fresh started_at cannot silently restart the --timeout budget —
    the --after anchor still bounds the total. Cycle 1 has no anchor and falls
    back to started_at alone (acceptable: the cycle-1 fast path returns on
    first detected activity).
    """
    now = now or _dt.datetime.now(_dt.timezone.utc)
    candidates = []
    for value in (wait.get("started_at"), after_iso):
        parsed = _parse_iso_utc(value)
        if parsed is not None:
            candidates.append((now - parsed).total_seconds())
    return max(0, int(max(candidates))) if candidates else 0


def suggested_next_wait_seconds(checks: int) -> int:
    """Duration for the NEXT chunk, given how many chunks have already run.

    Schedule: 60s → 300s → 900s. Chunked waits are the fallback for runtimes
    without background-task completion notifications; every chunk costs a full
    agent turn. One early heartbeat shows the loop is alive, one mid-length
    chunk catches fast reviewers, then chunks stretch to 900s so a 30-minute
    reviewer wait costs ~4 turns instead of ~8 (#102). Tradeoff: staler
    liveness signal late in a long wait.

    ``checks`` follows the persisted counter in ``begin_wait_chunk``, which
    increments at the START of each chunk — so at the end of the first chunk
    ``checks == 1``. That chunk has already served the 60s heartbeat, so the
    next one is 300s. Reading ``checks <= 1`` as "still the first chunk"
    silently produced 60s → 60s → 300s → 900s and burned an extra turn on
    every long wait (#111 review).
    """
    if checks <= 0:
        return WAIT_FIRST_CHUNK_SECONDS
    if checks == 1:
        return WAIT_SECOND_CHUNK_SECONDS
    return WAIT_LATER_CHUNK_SECONDS


def _latest_submitted_after(
    pull_request: dict[str, Any], author: str, after_iso: str | None
) -> str | None:
    """Newest review submittedAt past the anchor, for the settling JSON payload."""
    try:
        times = [
            r.get("submittedAt")
            for r in filter_reviews(pull_request, author)
            if isinstance(r.get("submittedAt"), str)
        ]
        times.extend(
            c.get("createdAt")
            for c in summary_review_comments(pull_request, author)
            if isinstance(c.get("createdAt"), str)
        )
    except (AttributeError, TypeError):
        return None
    if after_iso:
        times = [t for t in times if t > after_iso]
    return max(times) if times else None


def run_wait_chunk(
    pr: PullRequest,
    author: str,
    *,
    timeout_seconds: int,
    interval_seconds: int,
    quiet_seconds: int,
    after_iso: str | None,
    chunk_seconds: int,
) -> dict[str, Any]:
    """One bounded foreground wait chunk; the cross-chunk state machine's step.

    Returns a dict with ``status`` in {waiting, settling, ready, timed_out}.
    ``ready`` carries ``pull_request`` (proceed into the fetch path exactly as
    the legacy wait would); the others carry heartbeat fields and persist a
    snapshot so ``--wait-heartbeat`` can render the human block later.
    The quiet period is measured against the PERSISTED ``stable_since`` so a
    chunk boundary never restarts settling.
    """
    wait = begin_wait_chunk(pr, after_iso)
    chunk_deadline = time.monotonic() + chunk_seconds
    stable_fingerprint = wait.get("stable_fingerprint")
    stable_since = _parse_iso_utc(wait.get("stable_since"))

    while True:
        pull_request = fetch_threads(pr)
        refusal = reviewer_refusal(pull_request, author, after_iso=after_iso)
        if refusal is not None:
            clear_wait_state(pr)
            return {"status": "refused", "author": author, "pull_request": None, **refusal}
        fingerprint = wait_activity_fingerprint(pull_request, author, after_iso)
        now_dt = _dt.datetime.now(_dt.timezone.utc)
        elapsed = wait_elapsed_seconds(wait, after_iso, now=now_dt)

        if fingerprint is not None and after_iso is None:
            # Cycle 1 fast path: same semantics as the legacy wait.
            clear_wait_state(pr)
            return {"status": "ready", "pull_request": pull_request}

        quiet_remaining: int | None = None
        if fingerprint is not None:
            if fingerprint != stable_fingerprint or stable_since is None:
                stable_fingerprint = fingerprint
                stable_since = now_dt
                save_wait_settle(pr, fingerprint, now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
            quiet_elapsed = (now_dt - stable_since).total_seconds() if stable_since else 0.0
            quiet_remaining = max(0, int(quiet_seconds - quiet_elapsed))
            if quiet_remaining <= 0:
                clear_wait_state(pr)
                return {"status": "ready", "pull_request": pull_request}

        if elapsed >= timeout_seconds:
            snapshot = {
                "status": "timed_out",
                "author": author,
                "elapsed_seconds": elapsed,
                "checks": wait["checks"],
                "ci": ci_status(pull_request),
                # What the reviewer did post that this wait could not read.
                "unread": unread_reviewer_posts(pull_request, author, after_iso),
            }
            save_wait_snapshot(pr, snapshot)
            return {**snapshot, "pull_request": None}

        if time.monotonic() >= chunk_deadline:
            next_wait = suggested_next_wait_seconds(wait["checks"])
            snapshot = {
                "status": "settling" if fingerprint is not None else "waiting",
                "author": author,
                "elapsed_seconds": elapsed,
                "checks": wait["checks"],
                "next_wait_seconds": next_wait,
                # The head's checks ride with every non-ready exit: a failing
                # check may be why the reviewer never comes (Codex, PR #123).
                "ci": ci_status(pull_request),
            }
            if fingerprint is not None:
                snapshot["quiet_period_remaining_seconds"] = quiet_remaining
                snapshot["next_wait_seconds"] = max(
                    1, min(next_wait, quiet_remaining or next_wait)
                )
                submitted = _latest_submitted_after(pull_request, author, after_iso)
                if submitted:
                    snapshot["submitted_at"] = submitted
            save_wait_snapshot(pr, snapshot)
            return {**snapshot, "pull_request": None}

        time.sleep(min(interval_seconds, max(0.0, chunk_deadline - time.monotonic())))


def accumulate_fixed_markers(
    pr: PullRequest,
    *,
    fingerprints: list[str] | None = None,
    paths: list[str] | None = None,
) -> None:
    """Merge agent-supplied "fixed locally" markers into run tracking.

    The agent passes ``--fixed-finding <fp>`` (finding fingerprints) and/or
    fixed file paths as it remediates each cycle. They accumulate (union) under
    the run entry so the terminal classification can read which findings the
    agent claims to have fixed — one of the multi-signal inputs to
    metrics.classify_finding_state. Stored alongside, never replacing, the
    existing run-tracking ids/paths.
    """
    key = _state_key(pr)

    def mutate(state: dict[str, Any]) -> None:
        entry = state.get(key)
        entry = dict(entry) if isinstance(entry, dict) else {}
        run = entry.get("run")
        run = dict(run) if isinstance(run, dict) else {}
        fps_val = run.get("fixed_finding_fps")
        fps = {x for x in fps_val if isinstance(x, str)} if isinstance(fps_val, list) else set()
        fpaths_val = run.get("fixed_paths")
        fpaths = {x for x in fpaths_val if isinstance(x, str)} if isinstance(fpaths_val, list) else set()
        for fp in fingerprints or []:
            if fp:
                fps.add(fp)
        for p in paths or []:
            if p:
                fpaths.add(p)
        run["fixed_finding_fps"] = sorted(fps)
        run["fixed_paths"] = sorted(fpaths)
        entry["run"] = run
        state[key] = entry

    mutate_sticky_state(mutate)


def read_fixed_markers(pr: PullRequest) -> dict[str, set[str]]:
    """Return the accumulated fixed markers as ``{"fingerprints", "paths"}`` sets.

    Empty sets when none were recorded or the state is missing/corrupt.
    """
    run = read_run_tracking(pr)
    if not isinstance(run, dict):
        run = {}
    fps = run.get("fixed_finding_fps", [])
    fpaths = run.get("fixed_paths", [])
    return {
        "fingerprints": {x for x in fps if isinstance(x, str)} if isinstance(fps, list) else set(),
        "paths": {x for x in fpaths if isinstance(x, str)} if isinstance(fpaths, list) else set(),
    }


def accumulate_swept_patterns(pr: PullRequest, signatures: list[str]) -> None:
    """Union agent-supplied --swept-pattern signatures into run tracking.

    Twin of accumulate_fixed_markers. A pattern the agent reports as swept this
    cycle is matched against later cycles' findings to flag recurrence.
    """
    key = _state_key(pr)

    def mutate(state: dict[str, Any]) -> None:
        entry = state.get(key)
        entry = dict(entry) if isinstance(entry, dict) else {}
        run = entry.get("run")
        run = dict(run) if isinstance(run, dict) else {}
        val = run.get("swept_pattern_sigs")
        sigs = {x for x in val if isinstance(x, str)} if isinstance(val, list) else set()
        for s in signatures or []:
            if s:
                sigs.add(s)
        run["swept_pattern_sigs"] = sorted(sigs)
        entry["run"] = run
        state[key] = entry

    mutate_sticky_state(mutate)


def read_swept_patterns(pr: PullRequest) -> set[str]:
    """Return the accumulated swept pattern signatures, or empty set."""
    run = read_run_tracking(pr)
    val = run.get("swept_pattern_sigs", []) if isinstance(run, dict) else []
    return {x for x in val if isinstance(x, str)} if isinstance(val, list) else set()


def swept_pattern_sets(
    pr: PullRequest, history_swept: set[str]
) -> tuple[set[str], set[str]]:
    """Split swept signatures into ``(this_run, ever)``.

    These answer different questions and must not be conflated. ``this_run`` is
    what the agent reported via ``--swept-pattern`` on this run alone; it drives
    the receipt's "Swept N patterns" and is what gets persisted, so a run that
    swept nothing reports zero. ``ever`` folds in signatures recorded by earlier
    runs of the same PR and drives recurrence detection only, because a pattern
    swept in an earlier cycle that reappears now is exactly what the convergence
    advisory exists to flag.

    Persisting ``this_run`` rather than ``ever`` is what keeps the count
    honest: ``metrics.pattern_history_for_pr`` already unions across records, so
    writing the union back into each new record would compound it and the
    reported count could never fall again.
    """
    this_run = read_swept_patterns(pr)
    return this_run, this_run | history_swept


def build_convergence(
    pr: PullRequest, clusters: list[Any], history: dict[str, set[str]]
) -> dict[str, Any]:
    """Decide every pattern-related receipt field in one place.

    The caller renders and persists what this returns; it must not recompute
    any of it. That is the point: the swept counts were previously derived at
    one site in ``main()`` and rendered at another ~85 lines away, so the two
    could disagree and no test could reach either. Keeping the decision here
    means a test of this function is a test of what the receipt actually says.

    Returns ``stats`` (for the record's rates), ``line`` (the rendered
    Convergence advisory), and ``swept_count`` / ``swept`` (this run only).
    """
    # One signature entry per finding (repeat per cluster member) so the
    # recurrence rate is over findings, not distinct patterns.
    current_sigs = [c.signature for c in clusters for _ in range(c.count)]
    this_run, ever = swept_pattern_sets(pr, history["swept"])
    stats = cluster_findings.recurrence_stats(
        current_sigs,
        prior_sigs=prior_pattern_signatures(pr) | history["seen"],
        swept_sigs=ever,
    )
    return {
        "stats": stats,
        "line": metrics.format_convergence_line(stats, swept_count=len(this_run)),
        "swept_count": len(this_run),
        "swept": sorted(this_run),
    }


def _run_git(
    args: list[str], *, cwd: str | Path | None = None
) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _git_stdout(args: list[str], *, cwd: str | Path | None = None) -> str | None:
    result = _run_git(args, cwd=cwd)
    if result is None or result.returncode != 0:
        return None
    value = (result.stdout or "").strip()
    return value or None


def repo_root(cwd: str | None = None) -> Path | None:
    """Return the working tree root, or None when it cannot be resolved.

    Clustering reads the source lines findings anchor to, and thread paths are
    repo-relative. Fails OPEN: any git error yields None, and the caller falls
    back to prose-only clustering rather than reading the wrong files.
    """
    top = _git_stdout(["rev-parse", "--show-toplevel"], cwd=cwd)
    return Path(top) if top else None


def canonical_repo_full(pull_request: dict[str, Any], pr: PullRequest) -> str:
    """``owner/repo`` as GitHub spells it, for use as an exact-match store key.

    ``--pr OWNER/REPO#NUMBER`` keeps whatever casing the caller typed, and the
    GraphQL lookup is case-insensitive, so the fetch succeeds. Verification
    profiles and run metrics are keyed by an *exact* string, though: a
    noncanonical spelling silently misses the existing entry and reads as "no
    profile saved" / "no prior runs" (#107). The API's own ``nameWithOwner`` is
    the authority; fall back to the input spelling only when it is absent.
    """
    base = pull_request.get("baseRepository")
    name = base.get("nameWithOwner") if isinstance(base, dict) else None
    if isinstance(name, str) and name:
        return name
    return f"{pr.owner}/{pr.repo}"


def _canonical_pr_repositories(pull_request: dict[str, Any]) -> set[str]:
    repositories = set()
    for key in ("baseRepository", "headRepository"):
        repository = pull_request.get(key)
        name = repository.get("nameWithOwner") if isinstance(repository, dict) else None
        if isinstance(name, str) and name:
            repositories.add(name.casefold())
    return repositories


def _checkout_repository(root: Path) -> str | None:
    remote = _git_stdout(["remote", "get-url", "origin"], cwd=root)
    if remote is None:
        return None
    match = re.search(r"github\.com(?::|/)([^/]+)/([^/#]+?)(?:\.git)?/?$", remote)
    if match is None:
        return None
    return f"{match.group(1)}/{match.group(2)}".casefold()


def _worktree_is_clean(root: Path) -> bool:
    result = _run_git(["status", "--porcelain", "--untracked-files=all"], cwd=root)
    return (
        result is not None
        and result.returncode == 0
        and not (result.stdout or "").strip()
    )


def repo_root_for_pr(
    pull_request: dict[str, Any], *, cwd: str | None = None
) -> Path | None:
    """Return the root only when this checkout is the selected PR head."""
    expected_head = pull_request.get("headRefOid")
    if not isinstance(expected_head, str) or not expected_head:
        return None
    root = repo_root(cwd)
    if root is None or _git_stdout(["rev-parse", "HEAD"], cwd=root) != expected_head:
        return None
    if not _worktree_is_clean(root):
        return None
    checkout_repo = _checkout_repository(root)
    selected_repositories = _canonical_pr_repositories(pull_request)
    return root if checkout_repo in selected_repositories else None


def changed_files_in_range(
    base: str | None, head: str | None, *, cwd: str | None = None
) -> set[str]:
    """Best-effort set of files changed in ``base..head`` via git.

    Used to compute the ``file_changed`` signal: did the finding's path actually
    change in the fixing commits? Fails OPEN — any git error (not a repo, bad
    revs, git missing) yields an empty set rather than crashing the loop.
    """
    if not base or not head:
        return set()
    try:
        result = subprocess.run(
            ["git", "diff", "--name-only", f"{base}..{head}"],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return set()
    if result.returncode != 0:
        return set()
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}


LIKELY_FIXED_FINDING_STATES = {
    "fixed_pushed_awaiting_review",
    "fixed_pending_confirmation",
    "stale_already_fixed",
}


_DISCUSSION_ID_RE = re.compile(r"#discussion_r(\d+)")


def finding_marker_aliases(thread: dict[str, Any]) -> set[str]:
    """Other names ``--fixed-finding`` accepts for a thread besides its fingerprint.

    The fingerprint is never printed, so an agent can only name a finding by
    what the fetch shows: the thread id, or its first comment's URL, whose
    ``discussion_r<number>`` anchor may be given whole or as the bare number.
    """
    aliases: set[str] = set()
    thread_id = thread.get("id")
    if isinstance(thread_id, str) and thread_id:
        aliases.add(thread_id)
    comments = _iter_comments(thread)
    first = comments[0] if comments and isinstance(comments[0], dict) else {}
    url = first.get("url")
    if isinstance(url, str) and url:
        aliases.add(url)
        match = _DISCUSSION_ID_RE.search(url)
        if match:
            aliases.update({match.group(1), f"discussion_r{match.group(1)}"})
    return aliases


def classify_remaining_finding_states(
    threads: list[dict[str, Any]],
    *,
    fixed_fingerprints: set[str],
    fixed_paths: set[str],
    changed_paths: set[str],
    prior_fingerprints: set[str],
    judge_results: dict[str, dict[str, Any]],
    cap_reached: bool,
) -> dict[str, str]:
    """Classify the still-actionable findings for terminal outcome derivation.

    The state machine lives in ``metrics.classify_finding_state``. This adapter
    only builds its explicit signal booleans from script-visible state and
    agent-supplied fixed markers.
    """
    states: dict[str, str] = {}
    for index, thread in enumerate(threads):
        if not isinstance(thread, dict):
            continue
        fingerprint = finding_fingerprint(thread)
        path_val = thread.get("path")
        path = path_val if isinstance(path_val, str) else ""
        fixed_by_marker = (
            fingerprint in fixed_fingerprints
            or path in fixed_paths
            or bool(finding_marker_aliases(thread) & fixed_fingerprints)
        )
        file_changed = path in changed_paths or path in fixed_paths
        thread_id = thread.get("id")
        result_key = thread_id if isinstance(thread_id, str) else fingerprint
        judge_result = judge_results.get(result_key, {}) if result_key else {}
        state = metrics.classify_finding_state(
            {
                "judge_needs_human": judge_result.get("verdict") == "needs_human",
                "carried_over": fingerprint in prior_fingerprints,
                "fixed_locally": fixed_by_marker,
                "file_changed": file_changed,
                "gemini_confirmed": False,
                "cap_reached": cap_reached,
            }
        )
        states[result_key or f"finding-{index}"] = state
    return states


def count_likely_fixed_remaining(states: dict[str, str]) -> int:
    return sum(1 for state in states.values() if state in LIKELY_FIXED_FINDING_STATES)


def track_finding_fingerprints(pr: PullRequest, current_fps: set[str]) -> dict[str, set[str]]:
    """Snapshot the prior cycle's finding fingerprints, then union the current.

    Call ONLY on a real agent fetch (not ``--cycle-summary`` / ``--record-run``),
    exactly once per cycle. It moves the running union into
    ``prior_seen_finding_fps`` *before* folding in this cycle's fingerprints, so
    a later read-only ``--cycle-summary`` can ask "was this finding present in a
    previous cycle?" without the current cycle's own fetch poisoning the answer.

    Returns ``{"prior": <prior union>, "new": <current − prior>}``. Fails open:
    any state I/O error yields an empty prior (everything reads as new).
    """
    key = _state_key(pr)

    def mutate(state: dict[str, Any]) -> dict[str, set[str]]:
        entry = state.get(key, {})
        if not isinstance(entry, dict):
            entry = {}
        run = entry.get("run", {})
        if not isinstance(run, dict):
            run = {}
        prior_val = run.get("seen_finding_fps", [])
        prior = {x for x in prior_val if isinstance(x, str)} if isinstance(prior_val, list) else set()
        run["prior_seen_finding_fps"] = sorted(prior)
        run["seen_finding_fps"] = sorted(prior | current_fps)
        entry["run"] = run
        state[key] = entry
        return {"prior": prior, "new": current_fps - prior}

    return mutate_sticky_state(mutate)


def prior_finding_fingerprints(pr: PullRequest) -> set[str]:
    """Finding fingerprints seen in cycles *before* the current one.

    Read by the receipt path to mark a current finding as carried-over. Empty
    on cycle 1 (no prior cycle) — so every cycle-1 finding reads as new.
    """
    state = load_sticky_state()
    entry = state.get(_state_key(pr), {})
    run = entry.get("run", {}) if isinstance(entry, dict) else {}
    value = run.get("prior_seen_finding_fps", []) if isinstance(run, dict) else []
    return {x for x in value if isinstance(x, str)} if isinstance(value, list) else set()


def track_pattern_signatures(pr: PullRequest, current_sigs: set[str]) -> dict[str, set[str]]:
    """Pattern-granularity twin of track_finding_fingerprints.

    Moves the running union into ``prior_seen_pattern_sigs`` BEFORE folding in
    this cycle's signatures, so a later read can ask "was this pattern present
    in a previous cycle?" without the current fetch poisoning the answer.
    Returns ``{"prior": <prior union>, "new": <current − prior>}``. Fails open.
    """
    key = _state_key(pr)

    def mutate(state: dict[str, Any]) -> dict[str, set[str]]:
        entry = state.get(key, {})
        if not isinstance(entry, dict):
            entry = {}
        run = entry.get("run", {})
        if not isinstance(run, dict):
            run = {}
        prior_val = run.get("seen_pattern_sigs", [])
        prior = {x for x in prior_val if isinstance(x, str)} if isinstance(prior_val, list) else set()
        run["prior_seen_pattern_sigs"] = sorted(prior)
        run["seen_pattern_sigs"] = sorted(prior | current_sigs)
        entry["run"] = run
        state[key] = entry
        return {"prior": prior, "new": current_sigs - prior}

    return mutate_sticky_state(mutate)


def prior_pattern_signatures(pr: PullRequest) -> set[str]:
    """Pattern signatures seen in cycles before the current one. Empty on cycle 1."""
    state = load_sticky_state()
    entry = state.get(_state_key(pr), {})
    run = entry.get("run", {}) if isinstance(entry, dict) else {}
    value = run.get("prior_seen_pattern_sigs", []) if isinstance(run, dict) else []
    return {x for x in value if isinstance(x, str)} if isinstance(value, list) else set()


def detect_no_progress(pr: PullRequest, current_fingerprint: str) -> bool:
    """True when the actionable thread fingerprint is unchanged from last cycle.

    Call AFTER ``update_run_tracking`` so ``update_seq`` reflects the current
    fetch. Reads the fingerprint stored by the previous call, stores the new
    one, and returns True only when both conditions hold:

    - ``update_seq >= 2``: at least two fetches have run (one per-cycle fix
      attempt has already been made without clearing the set of open threads).
    - The fingerprint is identical to the one stored on the previous call.

    A True return means no observable code change resolved any of the threads
    the agent was supposed to fix. The agent should stop with
    ``--record-run --outcome no_progress``.

    Fails OPEN: any state read/write error allows the push (correctness aid
    must never wedge the loop).
    """
    key = _state_key(pr)

    def mutate(state: dict[str, Any]) -> bool:
        entry = state.get(key, {})
        if not isinstance(entry, dict):
            entry = {}
        run = entry.get("run", {})
        if not isinstance(run, dict):
            run = {}
        prev_fingerprint = run.get("thread_fingerprint")
        update_seq = _safe_int(run.get("update_seq", 0))
        run["thread_fingerprint"] = current_fingerprint
        entry["run"] = run
        state[key] = entry
        return bool(
            prev_fingerprint
            and prev_fingerprint == current_fingerprint
            and update_seq >= 2
        )

    return mutate_sticky_state(mutate)


def stamp_summary_emitted(pr: PullRequest) -> None:
    """Record that a summary covering the current run state was just emitted.

    Sets ``last_summary_seq`` to the current ``update_seq`` so the Stop-hook
    backstop won't re-emit a summary the agent already showed. A no-op when no
    run is being tracked, so it never resurrects a cleared/absent run block.
    """
    key = _state_key(pr)

    def mutate(state: dict[str, Any]) -> None:
        entry = state.get(key)
        if not isinstance(entry, dict):
            return
        run = entry.get("run")
        if not isinstance(run, dict) or "update_seq" not in run:
            return
        seq = _safe_int(run.get("update_seq"))
        if seq <= 0:
            return  # corrupt/non-numeric update_seq — nothing meaningful to stamp
        run["last_summary_seq"] = seq
        state[key]["run"] = run

    mutate_sticky_state(mutate)


def accumulate_judge_results(
    pr: PullRequest, judge_results: dict[str, dict[str, Any]]
) -> None:
    """Persist this cycle's judge verdicts into the run accumulator.

    Verdicts are keyed by thread id so a later cycle's re-judgement of the same
    thread supersedes an earlier one. Stored alongside the run's finding ids /
    paths so the terminal ``--record-run`` can build a complete judge block even
    after the findings themselves have been resolved. A no-op when there are no
    results, so a run that never judged keeps no ``judge_ran`` flag.
    """
    if not judge_results:
        return
    key = _state_key(pr)

    def mutate(state: dict[str, Any]) -> None:
        entry = state.get(key)
        entry = dict(entry) if isinstance(entry, dict) else {}
        run = entry.get("run")
        run = dict(run) if isinstance(run, dict) else {}
        stored = run.get("judge_results")
        stored_dict = dict(stored) if isinstance(stored, dict) else {}
        stored_dict.update(judge_results)
        run["judge_results"] = stored_dict
        run["judge_ran"] = True
        entry["run"] = run
        state[key] = entry

    mutate_sticky_state(mutate)


def merge_judge_results(
    accumulated: dict[str, dict[str, Any]] | None,
    current: dict[str, dict[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    """Union accumulated and current verdicts; current supersedes per thread id."""
    merged = dict(accumulated or {})
    merged.update(current or {})
    return merged


def resolve_judge_phase(explicit_phase: str | None, *, record_run: bool) -> str:
    """Infer the judge phase from invocation context when unset.

    The agent need not remember to pass --judge-phase: a terminal --record-run
    invocation is the loop's completion, everything else is a per-cycle fetch.
    An explicit flag always wins.
    """
    if explicit_phase is not None:
        return explicit_phase
    return "complete" if record_run else "cycle"


def record_cycle(
    pr: PullRequest,
    started_at: str,
    finding_count: int,
    outcome: str,
    finished_at: str | None = None,
) -> dict[str, Any]:
    """Append one active-cycle timing entry to the run accumulator.

    A *cycle* is one active remediation attempt — fetch, analyze, edit, verify,
    prepare/post the response. It measures active work only: the agent passes
    ``started_at`` as the moment active work for this cycle began, so waits
    between cycles (ScheduleWakeup, polling, rate-limit sleeps, idle time) are
    excluded by construction. ``outcome`` is "continued" for a non-terminal
    cycle or the terminal outcome label for the last one. Returns the entry.
    """
    finished_at = finished_at or _now_iso()
    duration = metrics._duration_seconds(started_at, finished_at)
    cycle = {
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_seconds": duration,
        "finding_count": int(finding_count),
        "outcome": outcome,
    }
    key = _state_key(pr)

    def mutate(state: dict[str, Any]) -> None:
        # The state file can be hand-edited or corrupt; verify each level is
        # the expected type before use (dict()/list() on a string/int would
        # raise), mirroring accumulate_judge_results.
        entry = state.get(key)
        entry = dict(entry) if isinstance(entry, dict) else {}
        run = entry.get("run")
        run = dict(run) if isinstance(run, dict) else {}
        cycles = run.get("cycles")
        cycles = list(cycles) if isinstance(cycles, list) else []
        cycles.append(cycle)
        run["cycles"] = cycles
        entry["run"] = run
        state[key] = entry

    mutate_sticky_state(mutate)
    return cycle


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def find_existing_sticky_comment(pr: PullRequest) -> int | None:
    """Look up the sticky receipt for a PR by scanning issue comments for the marker.

    Used as a recovery path when the local state file is missing — the marker
    embedded in the receipt body is the source of truth on GitHub.
    """
    # `gh api --paginate` runs --jq on each page independently, so a per-page
    # aggregator like `[...] | last` returns the last id PER PAGE — not the
    # global last. Emit one id per line across all pages and pick the last
    # valid one in Python.
    result = run_gh(
        [
            "api",
            f"repos/{pr.owner}/{pr.repo}/issues/{pr.number}/comments",
            "--paginate",
            "--jq",
            f'.[] | select(.body != null and (.body | contains("{STICKY_RECEIPT_MARKER}"))) | .id',
        ]
    )
    if isinstance(result, int):
        return result
    if isinstance(result, str):
        ids = [int(line.strip()) for line in result.splitlines() if line.strip().isdigit()]
        if ids:
            return ids[-1]
    return None


def post_or_update_sticky_receipt(
    pr: PullRequest, body: str, *, dry_run: bool = False
) -> int | None:
    """Post or in-place edit the sticky receipt comment for ``pr``.

    First invocation per PR posts a fresh comment and records its id in the
    state file. Subsequent invocations PATCH the same comment so the user
    sees one live status block on the PR instead of N new comments.
    """
    key = _state_key(pr)
    entry = load_sticky_state().get(key, {})
    comment_id = entry.get("comment_id") if isinstance(entry, dict) else None
    # The fields this call settles; applied under the state lock at the end,
    # so the lock is never held across the GitHub calls in between.
    updates: dict[str, Any] = {}

    if comment_id is None:
        # Fall back to GitHub-side discovery before posting a duplicate.
        comment_id = find_existing_sticky_comment(pr)
        if comment_id and not dry_run:
            updates["comment_id"] = comment_id

    if dry_run:
        verb = "PATCH" if comment_id else "POST"
        print(f"[dry-run] would {verb} sticky receipt on {key}", file=sys.stderr)
        return comment_id

    if comment_id:
        try:
            run_gh(
                [
                    "api",
                    "-X",
                    "PATCH",
                    f"repos/{pr.owner}/{pr.repo}/issues/comments/{comment_id}",
                    "-f",
                    f"body={body}",
                ]
            )
            updates["updated_at"] = _now_iso()
        except RuntimeError as exc:
            # If the sticky comment was deleted on GitHub, PATCH returns 404.
            # Drop the stale id and fall through to POST a fresh comment so
            # the loop recovers without crashing.
            msg = str(exc)
            if "404" in msg or "Not Found" in msg:
                print(
                    f"warning: sticky receipt {comment_id} no longer exists on GitHub "
                    "(deleted?). Posting a new comment.",
                    file=sys.stderr,
                )
                comment_id = None
            else:
                raise

    if not comment_id:
        result = run_gh(
            [
                "api",
                "-X",
                "POST",
                f"repos/{pr.owner}/{pr.repo}/issues/{pr.number}/comments",
                "-f",
                f"body={body}",
            ]
        )
        if not isinstance(result, dict) or "id" not in result:
            raise RuntimeError(f"Failed to post sticky receipt: {result}")
        comment_id = int(result["id"])
        updates["comment_id"] = comment_id
        updates["started_at"] = _now_iso()
        updates["updated_at"] = updates["started_at"]

    def mutate(state: dict[str, Any]) -> None:
        current = state.get(key)
        current = dict(current) if isinstance(current, dict) else {}
        current.update(updates)
        state[key] = current

    mutate_sticky_state(mutate)
    return comment_id


def render_receipt(
    pr: PullRequest,
    pull_request: dict[str, Any],
    threads: list[dict[str, Any]],
    *,
    author: str,
    resolved_outdated: int,
    resolved_addressed_by_reply: int,
    rereview_count: int,
    rereview_limit: int,
    status: str | None = None,
    sticky: bool = False,
) -> str:
    """Render the markdown receipt body.

    ``status`` (RUNNING / DONE / STOPPED) appears in the header when set.
    ``sticky`` embeds the discovery marker and a "last updated" timestamp.
    """
    counts = severity_counts(threads)
    deferred = len(addressed_by_reply_threads(pull_request, author))
    sev_line = ", ".join(
        f"{k}={counts[k]}" for k in ("critical", "high", "medium", "low", "unknown") if counts.get(k)
    ) or "none"
    header_suffix = f" — {status}" if status else ""
    parts = [
        f"### gh-review-loop receipt{header_suffix}",
        "",
        "| metric | value |",
        "|---|---|",
        f"| re-review requests used (cap) | {rereview_count} / {rereview_limit} |",
        f"| outdated threads resolved | {resolved_outdated} |",
        f"| addressed-by-reply threads resolved | {resolved_addressed_by_reply} |",
        f"| addressed-by-reply still pending | {deferred} |",
        f"| actionable threads remaining | {len(threads)} |",
        f"| severity breakdown (actionable) | {sev_line} |",
        "",
    ]
    if sticky:
        parts.append(f"_Last updated: {_now_iso()}. Receipt edits in place as the loop progresses._")
        parts.append("")
        parts.append(STICKY_RECEIPT_MARKER)
    else:
        parts.append("_Generated by `scripts/fetch_gemini_threads.py --post-receipt`._")
    return "\n".join(parts) + "\n"


def build_receipt_comment_body(
    blocks: list[str], *, status: str, findings_block: str = ""
) -> str:
    """Markdown body carrying the FULL cycle/terminal receipt on the PR.

    This is the single authoritative delivery channel for receipt content
    (#86): chat gets a one-line pointer, this comment gets everything. The
    plaintext blocks ride in a code fence; the findings list stays outside it
    so GitHub auto-links each finding's comment URL.
    """
    parts = [f"### gh-review-loop receipt — {status}", ""]
    content = "\n\n".join(block for block in blocks if block)
    if content:
        parts.extend(["```", content, "```", ""])
    if findings_block:
        parts.extend([findings_block, ""])
    parts.append(
        f"_Last updated: {_now_iso()}. This comment is edited in place as the loop progresses._"
    )
    parts.append("")
    parts.append(STICKY_RECEIPT_MARKER)
    return "\n".join(parts) + "\n"


def thread_fingerprint(threads: list[dict[str, Any]]) -> str:
    payload = []
    for thread in threads:
        comments = thread.get("comments", [])
        payload.append(
            {
                "path": thread.get("path") or first_value(thread, "path"),
                "line": thread.get("line") or thread.get("originalLine") or first_value(thread, "line"),
                "comments": [
                    {
                        "author": (comment.get("author") or {}).get("login"),
                        "body": comment.get("body"),
                    }
                    for comment in comments
                ],
            }
        )
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def finding_fingerprint(thread: dict[str, Any]) -> str:
    """Content identity of a single finding, stable across re-posts.

    Gemini re-posts the same suggestion as a *new* thread (new id) on each
    re-review, so the thread id cannot tell a fresh finding from a carried-over
    one. The path plus the normalized suggestion text can: we strip the leading
    severity image markdown Gemini prepends and collapse whitespace, so cosmetic
    differences (line-number echoes, re-wrapping) don't change the fingerprint.
    """
    if not isinstance(thread, dict):
        return ""
    path_val = thread.get("path")
    path = path_val if path_val is not None else ""
    comments = _iter_comments(thread)
    first_comment = comments[0].get("body") if comments and isinstance(comments[0], dict) else None
    body = first_comment if isinstance(first_comment, str) else ""
    body = PLAIN_PRIORITY_RE.sub("", body, count=1)  # drop leading text priority
    body = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", body)  # drop severity image
    body = re.sub(r"\s+", " ", body).strip().lower()
    return hashlib.sha1(f"{path}\n{body[:1000]}".encode()).hexdigest()[:16]


def review_activity_fingerprint(
    pull_request: dict[str, Any],
    author: str,
    after_iso: str | None = None,
) -> str | None:
    """Compute a hash of all Gemini review activity in ``pull_request``.

    Returns ``None`` when no matching activity exists (caller keeps polling).

    ``after_iso`` — optional ISO-8601 lower-bound (exclusive).  When set,
    only reviews submitted after that timestamp and only threads whose newest
    comment was created after that timestamp are counted.  Pass the timestamp
    of the re-review request comment so the waiter ignores prior-cycle
    activity and only returns once Gemini has genuinely responded to the new
    cycle's push.
    """
    reviews = filter_reviews(pull_request, author)
    if after_iso:
        reviews = [r for r in reviews if (r.get("submittedAt") or "") > after_iso]

    authored_threads = filter_threads(
        pull_request,
        author=author,
        include_resolved=True,
        include_outdated=True,
    )
    if after_iso:
        # A thread counts as "new" when at least one of its comments was
        # created after the anchor.  Using the newest comment timestamp means
        # a thread where Gemini added a follow-up reply after the re-review
        # request is also captured correctly.
        authored_threads = [
            t for t in authored_threads
            if any(
                (c.get("createdAt") or "") > after_iso
                for c in t.get("comments", [])
            )
        ]

    # A vendor whose verdict can be a top-level comment (Claude's "no issues"
    # note, a CI job's review summary) would otherwise leave a clean pass
    # invisible here and burn the whole wait. The action's in-progress
    # tracking comment is not a finished review and never counts.
    summaries = summary_review_comments(pull_request, author)
    if after_iso:
        summaries = [c for c in summaries if (c.get("createdAt") or "") > after_iso]

    if not reviews and not authored_threads and not summaries:
        return None

    payload: dict[str, Any] = {"reviews": reviews, "threads": authored_threads}
    if summaries:
        payload["comments"] = summaries
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def newest_unanswered_request_at(pull_request: dict[str, Any], author: str) -> str:
    """GitHub's time of the newest review request for ``author``'s vendor that
    no submitted review has answered, or "".

    Only review-request vendors have one. A head review submitted at or
    before it is history: a re-request on an unchanged head asked for a new
    review. Requests are paired with submitted reviews exactly as the request
    side's state machine pairs them (``reviewer_resolver.unanswered_request_times``):
    two requests in one second with one review leave one request waiting,
    which the newest-request timestamp alone cannot show (PR #116 review).
    """
    vendor = review_vendors.vendor_for(author)
    if vendor is None or vendor.trigger_kind != "review_request":
        return ""
    requested: list[str] = []
    removed: list[str] = []
    for node in (pull_request.get("timelineItems") or {}).get("nodes") or []:
        event = reviewer_resolver.normalize_request_event(node)
        if event and review_vendors.vendor_for(event["reviewer_login"]) is vendor:
            requested.append(event["created_at"])
            continue
        removal = reviewer_resolver.normalize_request_removed_event(node)
        if removal and review_vendors.vendor_for(removal["reviewer_login"]) is vendor:
            removed.append(removal["created_at"])
    # Only a standing review answers a request: a draft is not a review yet
    # and a dismissed one was withdrawn, as head_review() treats them. Letting
    # a dismissed review pair would leave no request waiting and the older
    # review of the same head would be taken for current (PR #116 review).
    submitted = [
        review.get("submittedAt") or ""
        for review in filter_reviews(pull_request, author)
        if review.get("state") not in ("PENDING", "DISMISSED")
    ]
    unanswered = reviewer_resolver.unanswered_request_times(requested, submitted, removed)
    return unanswered[-1] if unanswered else ""


def vendor_request_listed(pull_request: dict[str, Any], author: str) -> bool:
    """Is ``author``'s review-request vendor currently a requested reviewer?

    GitHub drops a reviewer from this list when it submits, so a listed
    request has not been answered by any existing review, even when its
    timeline event has not surfaced yet.
    """
    vendor = review_vendors.vendor_for(author)
    if vendor is None or vendor.trigger_kind != "review_request":
        return False
    return any(
        isinstance(node, dict)
        and review_vendors.vendor_for((node.get("requestedReviewer") or {}).get("login")) is vendor
        for node in (pull_request.get("reviewRequests") or {}).get("nodes") or []
    )


def head_review(pull_request: dict[str, Any], author: str) -> dict[str, Any] | None:
    """The submitted (non-PENDING) review by ``author`` that covers the PR head, or None.

    For a review-request vendor no request newer than it may be waiting: a
    re-request on an unchanged head makes the earlier head review history,
    or the waiter and the clean gate would take the old review for the new
    one. Requests are paired with reviews first, so a same-second answer
    counts and a same-second second request does not (PR #116 review).
    """
    head = pull_request.get("headRefOid") or ""
    if not head or vendor_request_listed(pull_request, author):
        return None
    waiting = newest_unanswered_request_at(pull_request, author)
    for review in filter_reviews(pull_request, author):
        # A draft is not a review yet; a dismissed one was withdrawn.
        if review.get("state") in ("PENDING", "DISMISSED"):
            continue
        if ((review.get("commit") or {}).get("oid") or "") != head:
            continue
        if waiting and (review.get("submittedAt") or "") <= waiting:
            continue
        return review
    return None


def wait_activity_fingerprint(
    pull_request: dict[str, Any], author: str, after_iso: str | None
) -> str | None:
    """What the waiters poll on.

    Comment vendors keep the timestamp-anchored activity fingerprint. A
    review_request vendor (Copilot) is anchored on the head commit instead:
    nothing counts until a submitted review carries ``commit.oid ==
    headRefOid``. A review of the previous head never ends the wait, and a
    review submitted in the same second as the request does (spec §5.2).
    ``after_iso`` then only selects settle mode (cycle 1 fast path vs. the
    cycle-2+ quiet period) in the callers; it is never a filter here.
    """
    if reviewer_resolver.trigger_kind_for(author) == "review_request":
        if head_review(pull_request, author) is None:
            return None
        return review_activity_fingerprint(pull_request, author, after_iso=None)
    return review_activity_fingerprint(pull_request, author, after_iso=after_iso)


def wait_for_stable_review(
    pr: PullRequest,
    author: str,
    timeout_seconds: int,
    interval_seconds: int,
    quiet_seconds: int,
    after_iso: str | None = None,
) -> dict[str, Any]:
    """Poll until ``author``'s review activity on ``pr`` is present and stable.

    ``after_iso`` anchors the wait to a specific point in time (ISO-8601,
    exclusive).  When set, review activity submitted at or before that
    timestamp is ignored — the poller only returns once Gemini has posted
    activity *after* that timestamp.  This prevents a cycle-2 wait from
    returning immediately because cycle-1's review is already stable.

    Typical usage: pass the ``createdAt`` of the re-review request comment
    that triggered the new cycle, so the wait is anchored to that request.

    Designed to run as a background task: while polling it writes a one-line
    heartbeat to stderr every ``WAIT_HEARTBEAT_INTERVAL_SECONDS`` so an
    inspected task shows liveness, and a timeout raises the typed
    ``WaitTimedOut`` so the CLI ends the captured output with a relayable
    line instead of a traceback.
    """
    start = time.monotonic()
    deadline = start + timeout_seconds
    last_fingerprint: str | None = None
    stable_since: float | None = None
    last_heartbeat: float | None = None

    if after_iso:
        print(
            f"Waiting for {author} review activity after {after_iso}...",
            file=sys.stderr,
        )

    while True:
        pull_request = fetch_threads(pr)
        refusal = reviewer_refusal(pull_request, author, after_iso=after_iso)
        if refusal is not None:
            raise ReviewerRefused(refusal)
        fingerprint = wait_activity_fingerprint(pull_request, author, after_iso)
        now = time.monotonic()

        if fingerprint is None:
            if (
                last_heartbeat is None
                or now - last_heartbeat >= WAIT_HEARTBEAT_INTERVAL_SECONDS
            ):
                if reviewer_resolver.trigger_kind_for(author) == "review_request":
                    head7 = (pull_request.get("headRefOid") or "")[:7]
                    waiting_for = f"Waiting for {author} review of {head7}..."
                else:
                    waiting_for = f"Waiting for {author} review activity..."
                ci_note = _ci_heartbeat_note(ci_status(pull_request))
                print(
                    f"{waiting_for} "
                    f"({int(now - start)}s elapsed, timeout {timeout_seconds}s){ci_note}",
                    file=sys.stderr,
                )
                last_heartbeat = now
        elif after_iso is None:
            # Cycle 1 / initial review: activity is present, so return at once
            # without waiting for it to settle. At the initial review there
            # either are comments or there aren't — the quiet-period settle only
            # earns its keep on cycle 2+ (after_iso set), where a freshly pushed
            # fix needs Gemini's re-review to stabilize before we fetch.
            print(f"Detected {author} review activity.", file=sys.stderr)
            return pull_request
        elif fingerprint != last_fingerprint:
            print(f"Detected {author} review activity; waiting for it to settle...", file=sys.stderr)
            last_fingerprint = fingerprint
            stable_since = now
        elif stable_since is not None and now - stable_since >= quiet_seconds:
            print(f"{author} review activity is stable.", file=sys.stderr)
            return pull_request

        if now >= deadline:
            raise WaitTimedOut(int(now - start), pull_request)

        time.sleep(min(interval_seconds, max(0.0, deadline - now)))


def format_judge_verdict_summary(
    judge_results: dict[str, dict[str, Any]],
    phase: str,
) -> str:
    """One-line verdict breakdown for agent narration relay.

    Printed after the markdown thread list so the agent can copy it verbatim
    into its text response. Only threads where the judge actually produced a
    verdict (status == "ok") are counted; skipped threads are excluded.

    Output format (intended for literal copy-paste into agent text):
        [loop] judge (cycle): 3 thread(s) — valid_actionable: 2, false_positive: 1
    """
    verdicts: Counter[str] = Counter(
        r["verdict"]
        for r in judge_results.values()
        if r.get("status") == "ok" and r.get("verdict")
    )
    if not verdicts:
        return f"[loop] judge ({phase}): evaluated {len(judge_results)} thread(s) — all skipped/errored"
    total = sum(verdicts.values())
    breakdown = ", ".join(
        f"{verdict}: {count}"
        for verdict, count in sorted(verdicts.items(), key=lambda kv: -kv[1])
    )
    return f"[loop] judge ({phase}): {total} thread(s) evaluated — {breakdown}"


def format_judge_thread_table(
    threads: list[dict[str, Any]],
    judge_results: dict[str, dict[str, Any]],
    phase: str,
) -> str:
    """Per-thread judge decision table for agent narration relay.

    Printed after the markdown thread list so the agent can copy it verbatim
    into its text response. Each row shows the thread location, severity,
    verdict, recommended action, and confidence — all in one place, outside
    the collapsed thread markdown block.

    Format:
        [loop] judge eval (cycle): 3 thread(s)
          1 src/foo.py:42 [high] — valid_actionable · fix · conf 0.91
          2 src/bar.py:15 [medium] — needs_human · escalate · conf 0.84
          3 src/baz.py:7 [low] — skipped (no API key)
    """
    rows = []
    for i, thread in enumerate(threads, 1):
        path = thread.get("path") or "?"
        line = thread.get("line") or thread.get("originalLine") or "?"
        sev = thread_severity(thread)
        tid = thread.get("id", "")
        jr = judge_results.get(tid)
        if jr and jr.get("status") == "ok":
            verdict = jr.get("verdict", "?")
            action = jr.get("recommended_action", "?")
            conf = jr.get("confidence", 0.0)
            try:
                conf_str = f"{float(conf):.2f}"
            except (TypeError, ValueError):
                conf_str = "?"
            rows.append(
                f"  {i} {path}:{line} [{sev}] — {verdict} · {action} · conf {conf_str}"
            )
        elif jr and jr.get("status") == "skipped":
            reason = jr.get("skip_reason", "unknown")
            rows.append(f"  {i} {path}:{line} [{sev}] — skipped ({reason})")
        else:
            rows.append(f"  {i} {path}:{line} [{sev}] — not evaluated")
    n = len(threads)
    header = f"[loop] judge eval ({phase}): {n} thread(s)"
    return "\n".join([header] + rows)


def load_profile_for_repo(repo: str) -> dict[str, Any] | None:
    """Best-effort saved verification profile lookup for formatter commands."""
    try:
        from judge import get_profile  # noqa: PLC0415
    except ImportError:
        return None
    try:
        return get_profile(repo)
    except Exception:
        return None


def judge_eval_requested(judge_status: dict[str, Any]) -> bool:
    if not isinstance(judge_status, dict) or judge_status.get("ran"):
        return False
    mode = judge_status.get("mode")
    reason = str(judge_status.get("skip_reason") or "")
    return mode in {"on_cycle", "on_complete", "once"} and "no-op" not in reason


def color_loop_block(block: str, *, enabled: bool) -> str:
    """Color only human-readable loop-owned blocks."""
    if isinstance(block, str) and block.startswith("[loop]"):
        return color_loop(block, enabled=enabled)
    return block


def print_clustering_blocks(clusters: list[Any]) -> None:
    """Print the shared pattern view and any degenerate-clustering warning."""
    patterns_block = metrics.format_patterns_block(clusters)
    if patterns_block:
        print(patterns_block)
    clustering_advisory = metrics.format_degenerate_clustering_advisory(clusters)
    if clustering_advisory:
        print(clustering_advisory)


# Diff hunks are convenience context, not the source of truth — the agent has
# the checkout and reads files before editing. Cap them so verbose reviewers
# don't dominate the fetch output.
HUNK_MAX_LINES = 10


def truncate_diff_hunk(hunk: str) -> str:
    lines = hunk.rstrip().splitlines()
    if len(lines) <= HUNK_MAX_LINES:
        return "\n".join(lines)
    dropped = len(lines) - HUNK_MAX_LINES
    return "\n".join(lines[:HUNK_MAX_LINES]) + f"\n… (+{dropped} more diff lines)"


def _thread_header_parts(thread: dict[str, Any]) -> tuple[str, Any, str]:
    """(path, line, status_text) shared by the full block and the collapsed line."""
    path = thread.get("path") or first_value(thread, "path") or "(unknown path)"
    line = thread.get("line") or first_value(thread, "line") or thread.get("originalLine") or ""
    status = []
    severity = thread_severity(thread)
    if severity != "unknown":
        status.append(severity)
    if thread.get("isResolved"):
        status.append("resolved")
    if thread.get("isOutdated"):
        status.append("outdated")
    status_text = f" [{' '.join(status)}]" if status else ""
    return path, line, status_text


def render_thread_block(
    thread: dict[str, Any],
    judge_result: dict[str, Any] | None = None,
    *,
    index: int | None = None,
    include_confidence: bool = True,
) -> list[str]:
    """The full rendered block for one thread.

    Two forms from one renderer, so the delta collapse (#95) can never diverge
    from what is actually shown:

    - Output form (``index=N``, ``include_confidence=True``) — what
      ``render_markdown`` emits.
    - Canonical form (``index=None``, ``include_confidence=False``) — what
      ``thread_render_fingerprint`` hashes. Index-free because the positional
      number shifts whenever an earlier thread resolves; confidence-free
      because the judge's confidence decimal jitters across re-runs. Both are
      volatile decoration, not semantic change.
    """
    path, line, status_text = _thread_header_parts(thread)
    judge_line = ""
    if judge_result and judge_result.get("status") == "ok":
        conf = f"conf {judge_result['confidence']:.2f}, " if include_confidence else ""
        judge_line = (
            f"  \n  > **Judge:** `{judge_result['verdict']}` ({conf}"
            f"severity_override={judge_result['severity_override']}, "
            f"action={judge_result['recommended_action']}). {judge_result.get('reason', '')}"
        )
    elif judge_result and judge_result.get("status") == "skipped":
        judge_line = f"  \n  > **Judge:** skipped — {judge_result.get('skip_reason', '')}"
    prefix = f"## {index}. " if index is not None else "## "
    lines = [f"{prefix}{path}:{line}{status_text}{judge_line}"]
    for comment in thread["comments"]:
        body = (comment.get("body") or "").strip()
        url = comment.get("url") or ""
        created = comment.get("createdAt") or ""
        lines.extend(["", f"- {created} {url}".strip(), "", body, ""])
        hunk = comment.get("diffHunk")
        if hunk:
            lines.extend(["```diff", truncate_diff_hunk(hunk), "```", ""])
    return lines


def thread_render_fingerprint(
    thread: dict[str, Any], judge_result: dict[str, Any] | None = None
) -> str:
    """Hash of the canonical rendered block — render first, fingerprint second.

    Distinct from ``finding_fingerprint`` (a deliberately fuzzy identity for
    carried-over tracking): this is an exact content hash whose only job is
    "would this thread's block re-render byte-identical to last cycle's?".
    Any renderer change automatically invalidates stale baselines.
    """
    canonical = "\n".join(
        render_thread_block(thread, judge_result, index=None, include_confidence=False)
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def render_collapsed_thread_line(thread: dict[str, Any], *, index: int) -> list[str]:
    """One-line stand-in for a thread whose full block is unchanged (#95).

    Keeps everything needed to act without the body: anchor, severity, and the
    comment URL for recovery after context loss.
    """
    path, line, status_text = _thread_header_parts(thread)
    comments = thread.get("comments") or []
    first = comments[0] if comments and isinstance(comments[0], dict) else {}
    url = first.get("url") or ""
    suffix = f" ({url})" if url else ""
    return [f"## {index}. {path}:{line}{status_text} — unchanged since last cycle{suffix}", ""]


def render_markdown(
    pr: dict[str, Any],
    threads: list[dict[str, Any]],
    author: str,
    *,
    reviewer_name: str = DEFAULT_PROVIDER_NAME,
    review_trigger_mention: str = DEFAULT_REVIEW_TRIGGER_MENTION,
    judge_results: dict[str, dict[str, Any]] | None = None,
    baseline: dict[str, str] | None = None,
    full: bool = False,
    loop_requests: list[str] | None = None,
    agent_login: str | None = None,
    push_waits: list[str] | None = None,
) -> str:
    reviews = filter_reviews(pr, author)
    # `loop_requests` is the local provenance record, supplied by the caller
    # that knows which PR this is; without it the count keeps the actor
    # filter, so it needs the same agent login the enforced count uses.
    rereviews = rereview_requests(
        pr,
        agent_login,
        review_trigger_mention=review_trigger_mention,
        reviewer_login=author,
        loop_request_times=loop_requests,
        push_review_waits=push_waits,
    )
    outdated = outdated_unresolved_threads(pr, author)
    deferred = addressed_by_reply_threads(pr, author)
    lines = [
        f"# {reviewer_name} Threads for PR #{pr.get('number')}",
        "",
        f"PR: {pr.get('url')}",
        f"Author filter: `{author}`",
        f"Reviews by author: {len(reviews)}",
        f"Re-review requests: {len(rereviews)}",
        f"Unresolved outdated threads: {len(outdated)}",
        f"Addressed-by-reply threads: {len(deferred)}",
        f"Threads: {len(threads)}",
        "",
    ]
    if reviews:
        lines.append("## Reviews")
        for review in reviews:
            state = review.get("state") or "UNKNOWN"
            submitted = review.get("submittedAt") or ""
            url = review.get("url") or ""
            lines.append(f"- {state} {submitted} {url}".strip())
        lines.append("")
    for index, thread in enumerate(threads, start=1):
        # Optional judge annotation — only present when the user opted in via
        # --judge-mode (or saved preference) AND --judge-phase matched.
        jr = judge_results.get(thread.get("id")) if judge_results else None
        thread_id = thread.get("id")
        if (
            not full
            and baseline is not None
            and isinstance(thread_id, str)
            and baseline.get(thread_id) == thread_render_fingerprint(thread, jr)
        ):
            lines.extend(render_collapsed_thread_line(thread, index=index))
            continue
        lines.extend(render_thread_block(thread, jr, index=index))
    return "\n".join(lines).rstrip() + "\n"


def first_value(thread: dict[str, Any], key: str) -> Any:
    for comment in thread.get("comments", []):
        value = comment.get(key)
        if value is not None:
            return value
    return None

# ---------------------------------------------------------------------------
# Head checks (CI), human review threads, receipt-embedded run state, churn
# ---------------------------------------------------------------------------

# CheckRun conclusions that mean the check failed. CANCELLED, SKIPPED, NEUTRAL
# and STALE do not: a cancelled job on the head is usually a superseded run,
# and Claude Code Review's own check run "doesn't conclude as a failure".
CI_FAILING_CONCLUSIONS = {"FAILURE", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"}
CI_FAILING_STATES = {"FAILURE", "ERROR"}
CI_PENDING_STATES = {"PENDING", "EXPECTED"}
ACTIONS_RUN_URL_RE = re.compile(r"github\.com/([^/]+)/([^/]+)/actions/runs/(\d+)")


def _check_log_command(url: Any) -> str | None:
    """``gh run view … --log-failed`` for a GitHub Actions details URL, else None."""
    if not isinstance(url, str):
        return None
    match = ACTIONS_RUN_URL_RE.search(url)
    if match is None:
        return None
    owner, repo, run_id = match.groups()
    return f"gh run view {run_id} --repo {owner}/{repo} --log-failed"


def _ci_heartbeat_note(ci: dict[str, Any]) -> str:
    """Suffix for a wait heartbeat line naming failing head checks, or ''."""
    failing = [c for c in ci.get("failing") or [] if isinstance(c, dict)]
    if not failing:
        return ""
    names = ", ".join(str(c.get("name") or "?") for c in failing[:3])
    more = f", +{len(failing) - 3} more" if len(failing) > 3 else ""
    return f" — CI: {len(failing)} failing check(s) on the head ({names}{more})"


def ci_status(pull_request: dict[str, Any]) -> dict[str, Any]:
    """Summarize the head commit's checks from ``statusCheckRollup``.

    Returns ``{"state", "total", "pending", "failing": [...], "truncated"}``.
    Each failing entry carries ``name``, ``state``, ``required``, ``url`` and,
    for a GitHub Actions check, ``log_command`` (``gh run view --log-failed``)
    so the agent can read the failure without guessing the run id. Fails open:
    a payload without a rollup reads as no checks.
    """
    nodes = (pull_request.get("commits") or {}).get("nodes") or []
    last = nodes[-1] if nodes and isinstance(nodes[-1], dict) else {}
    commit = last.get("commit") if isinstance(last.get("commit"), dict) else {}
    rollup = commit.get("statusCheckRollup") if isinstance(commit, dict) else None
    rollup = rollup if isinstance(rollup, dict) else {}
    contexts = (rollup.get("contexts") or {}).get("nodes") or []
    failing: list[dict[str, Any]] = []
    pending = 0
    total = 0
    for node in contexts:
        if not isinstance(node, dict):
            continue
        typename = node.get("__typename")
        if typename == "CheckRun":
            total += 1
            if node.get("status") != "COMPLETED":
                pending += 1
                continue
            conclusion = node.get("conclusion")
            if conclusion in CI_FAILING_CONCLUSIONS:
                url = node.get("detailsUrl")
                failing.append({
                    "name": node.get("name") or "?",
                    "state": str(conclusion).lower(),
                    "required": node.get("isRequired") is True,
                    "url": url if isinstance(url, str) else None,
                    "log_command": _check_log_command(url),
                })
        elif typename == "StatusContext":
            total += 1
            state = node.get("state")
            if state in CI_PENDING_STATES:
                pending += 1
                continue
            if state in CI_FAILING_STATES:
                url = node.get("targetUrl")
                failing.append({
                    "name": node.get("context") or "?",
                    "state": str(state).lower(),
                    "required": node.get("isRequired") is True,
                    "url": url if isinstance(url, str) else None,
                    "log_command": _check_log_command(url),
                })
    return {
        "state": rollup.get("state"),
        "total": total,
        "pending": pending,
        "failing": failing,
        # contexts(first:50): a full page may hide a check.
        "truncated": len(contexts) >= 50,
    }


def ci_record_fields(ci: dict[str, Any]) -> dict[str, Any]:
    """The slim, identity-free CI summary stored in a run record."""
    return {
        "state": ci.get("state"),
        "total": _safe_int(ci.get("total")),
        "pending": _safe_int(ci.get("pending")),
        "failing": [
            {"name": c.get("name"), "required": bool(c.get("required"))}
            for c in ci.get("failing") or []
            if isinstance(c, dict)
        ],
    }


def repo_root_for_history(pull_request: dict[str, Any], *, cwd: str | None = None) -> Path | None:
    """A checkout of the PR's repository, whatever its HEAD or cleanliness.

    Diffing two pushed commits needs the objects, not a clean tree at the
    head, so this is looser than ``repo_root_for_pr`` on purpose.
    """
    root = repo_root(cwd)
    if root is None:
        return None
    if _checkout_repository(root) not in _canonical_pr_repositories(pull_request):
        return None
    return root


HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_GIT_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


def unquote_git_path(value: str) -> str:
    """Decode a path git printed C-quoted (``"caf\\303\\251.py"``).

    Git quotes a path holding non-ASCII (with ``core.quotePath``, the
    default), a quote, a backslash or a control character. A review thread
    names the real path, so the diff's key must be decoded to match it
    (Codex, PR #123). An unquoted value is returned as is.
    """
    if len(value) < 2 or not (value.startswith('"') and value.endswith('"')):
        return value
    raw = value[1:-1]
    out = bytearray()
    i = 0
    while i < len(raw):
        ch = raw[i]
        if ch != "\\" or i + 1 >= len(raw):
            out.extend(ch.encode("utf-8", "surrogateescape"))
            i += 1
            continue
        nxt = raw[i + 1]
        if nxt in "01234567":
            digits = raw[i + 1 : i + 4]
            length = 0
            while length < len(digits) and digits[length] in "01234567":
                length += 1
            out.append(int(digits[:length], 8) & 0xFF)
            i += 1 + length
        elif nxt in _GIT_ESCAPES:
            out.append(_GIT_ESCAPES[nxt])
            i += 2
        else:
            out.extend(nxt.encode("utf-8", "surrogateescape"))
            i += 2
    return out.decode("utf-8", "surrogateescape")


def parse_changed_line_ranges(diff_text: str) -> dict[str, list[tuple[int, int]]]:
    """New-side line ranges per path from a ``git diff -U0`` output."""
    ranges: dict[str, list[tuple[int, int]]] = {}
    path: str | None = None
    for raw in diff_text.splitlines():
        if raw.startswith("+++ "):
            target = unquote_git_path(raw[4:].strip())
            path = None if target == "/dev/null" else target[2:] if target.startswith("b/") else target
            continue
        match = HUNK_RE.match(raw)
        if match is None or path is None:
            continue
        start = int(match.group(1))
        count = int(match.group(2)) if match.group(2) is not None else 1
        # A pure deletion has no new-side lines: its positional anchor is an
        # untouched neighbour, and reading it as changed made an original
        # finding there look fix-induced (Codex, PR #123).
        if count == 0:
            continue
        ranges.setdefault(path, []).append((start, start + count - 1))
    return ranges


def changed_line_ranges(
    prev_head: str | None, head: str | None, *, cwd: str | Path | None
) -> dict[str, list[tuple[int, int]]] | None:
    """Lines ``prev_head..head`` touched, per path, or None when unknowable.

    None (not ``{}``) when either commit is missing locally or git fails, so
    the caller cannot mistake "could not compare" for "nothing changed".
    """
    if not prev_head or not head or prev_head == head or cwd is None:
        return None
    for sha in (prev_head, head):
        probe = _run_git(["cat-file", "-e", f"{sha}^{{commit}}"], cwd=cwd)
        if probe is None or probe.returncode != 0:
            return None
    result = _run_git(["diff", "-U0", "--no-color", f"{prev_head}..{head}"], cwd=cwd)
    if result is None or result.returncode != 0:
        return None
    return parse_changed_line_ranges(result.stdout or "")


def _thread_anchor_lines(thread: dict[str, Any]) -> tuple[int, int] | None:
    # A LEFT-side thread's line numbers are the base file's; the changed
    # ranges are new-side lines of the current head, so the two cannot be
    # compared (Codex, PR #123). Such a finding is never fix-induced.
    if thread.get("diffSide") == "LEFT":
        return None
    line = thread.get("line")
    if line is None:
        line = thread.get("originalLine")
    if not isinstance(line, int):
        return None
    start = thread.get("startLine")
    if start is None:
        start = thread.get("originalStartLine")
    start = start if isinstance(start, int) and start <= line else line
    return (start, line)


def fix_induced_findings(
    threads: list[dict[str, Any]],
    *,
    new_fingerprints: set[str],
    ranges: dict[str, list[tuple[int, int]]],
) -> set[str]:
    """Fingerprints of new findings anchored inside the loop's own changes."""
    induced: set[str] = set()
    for thread in threads:
        if not isinstance(thread, dict):
            continue
        fingerprint = finding_fingerprint(thread)
        if fingerprint not in new_fingerprints:
            continue
        anchor = _thread_anchor_lines(thread)
        path = thread.get("path")
        if anchor is None or not isinstance(path, str):
            continue
        lo, hi = anchor
        if any(start <= hi and lo <= end for start, end in ranges.get(path, [])):
            induced.add(fingerprint)
    return induced


def unplaced_findings(
    threads: list[dict[str, Any]], *, new_fingerprints: set[str]
) -> set[str]:
    """Fingerprints of new findings no changed-line range can be held against.

    A finding from a review body or a summary comment with no line, or one
    on the base side of the diff, has no head-side anchor: it is neither on
    the loop's changes nor provably off them. Counting it as late would
    report an unknown location as evidence of untouched lines (Codex, PR
    #133). A fingerprint is placed as soon as one thread carrying it is.
    """
    placed: set[str] = set()
    seen: set[str] = set()
    for thread in threads:
        if not isinstance(thread, dict):
            continue
        fingerprint = finding_fingerprint(thread)
        if fingerprint not in new_fingerprints:
            continue
        seen.add(fingerprint)
        if _thread_anchor_lines(thread) is not None and isinstance(thread.get("path"), str):
            placed.add(fingerprint)
    return (seen - placed) | (new_fingerprints - seen)


def track_head_and_fix_induced(
    pr: PullRequest,
    pull_request: dict[str, Any],
    threads: list[dict[str, Any]],
    *,
    new_fingerprints: set[str],
    cwd: str | None = None,
) -> dict[str, Any]:
    """Record the fetched head and which new findings its fixes caused.

    Call once per real fetch, after ``track_finding_fingerprints``. The head
    the previous fetch saw is the base: the diff from it to the current head
    is what the loop (plus anyone else) pushed in between. Stores the
    cumulative ``fix_induced_fps`` and this cycle's ``cycle_fix_induced_fps``
    for the receipt. Fails open: no comparison → nothing is fix-induced.
    """
    key = _state_key(pr)
    # The git diff runs before the lock is taken, so the lock is never held
    # across a subprocess; the head it is based on is re-read under the lock
    # only to be overwritten.
    tracked = read_run_tracking(pr)
    prev_head = tracked.get("last_head_oid")
    head = pull_request.get("headRefOid")
    # The same commit read again in a LATER cycle: the reviewer was asked
    # twice about it, and nothing the loop wrote lies between the two reads.
    # A second fetch within one cycle proves nothing of the kind: its base
    # moved to this cycle's head, so what it finds cannot be placed.
    cycle = _safe_int(tracked.get("session_cycle"))
    head_unchanged = bool(
        isinstance(head, str) and head and prev_head == head
        and cycle > _safe_int(tracked.get("last_head_cycle"))
    )
    ranges = None
    root = None
    if isinstance(prev_head, str) and isinstance(head, str):
        root = repo_root_for_history(pull_request, cwd=cwd)
        ranges = changed_line_ranges(prev_head, head, cwd=root)
    induced = (
        fix_induced_findings(threads, new_fingerprints=new_fingerprints, ranges=ranges)
        if ranges
        else set()
    )
    # Fix-induced asks about the last push only. "The loop never touched this
    # line" needs every push of the run: a finding on a line an EARLIER cycle
    # changed is not on the original diff either, even when the last push
    # left it alone (Codex, PR #133). The run's first head is that base. A
    # run in flight from before this was stored starts from the previous head.
    first_head = tracked.get("first_head_oid")
    if not isinstance(first_head, str) or not first_head:
        first_head = prev_head if isinstance(prev_head, str) and prev_head else head
    earlier: set[str] = set()
    run_compared = ranges is not None
    if ranges is not None and first_head != prev_head:
        run_ranges = changed_line_ranges(first_head, head, cwd=root)
        run_compared = run_ranges is not None
        if run_ranges:
            earlier = fix_induced_findings(
                threads, new_fingerprints=new_fingerprints, ranges=run_ranges
            ) - induced

    def mutate(state: dict[str, Any]) -> None:
        entry = state.get(key)
        entry = dict(entry) if isinstance(entry, dict) else {}
        run = entry.get("run")
        run = dict(run) if isinstance(run, dict) else {}
        prior_val = run.get("fix_induced_fps")
        prior = {x for x in prior_val if isinstance(x, str)} if isinstance(prior_val, list) else set()
        run["fix_induced_fps"] = sorted(prior | induced)
        run["cycle_fix_induced_fps"] = sorted(induced)
        run["cycle_new_findings"] = len(new_fingerprints)
        if isinstance(head, str) and head:
            run["last_head_oid"] = head
            run["last_head_cycle"] = cycle
        if isinstance(first_head, str) and first_head:
            run.setdefault("first_head_oid", first_head)
        entry["run"] = run
        state[key] = entry

    mutate_sticky_state(mutate)
    return {
        "fix_induced": induced,
        "new_findings": len(new_fingerprints),
        "compared": ranges is not None,
        "head_unchanged": head_unchanged,
        # New findings with no head-side line to compare: neither kind.
        "unplaced": len(unplaced_findings(threads, new_fingerprints=new_fingerprints)),
        # New findings on lines an earlier push of this run changed, and
        # whether the whole run's changes could be read at all.
        "earlier_changes": len(earlier),
        "run_compared": run_compared,
    }


def late_findings(churn: dict[str, Any], session_cycle: Any) -> int | None:
    """This cycle's new findings that sit on lines the loop did not change.

    The opposite of fix-induced: on cycle 2 or later the reviewer raised
    something new about code the loop never touched, so it is still reading
    the original diff (issue #124). 0 on cycle 1, where every finding is the
    opening review. None when the two heads could not be compared: a new
    finding is then neither late nor fix-induced, and saying either would
    be a guess. For the same reason a new finding with no head-side line
    (``unplaced``) counts toward neither, except when the commit itself did
    not change: then nothing the loop wrote is in it at all. "Did not
    change" means since the run's first head, not since the last push: a
    finding on a line an earlier cycle changed (``earlier_changes``) is not
    late, and when that longer diff cannot be read the answer is None.
    """
    new = _safe_int(churn.get("new_findings"))
    if _safe_int(session_cycle) < 2 or not new:
        return 0
    if churn.get("head_unchanged"):
        return new
    if not churn.get("compared") or not churn.get("run_compared", True):
        return None
    induced = churn.get("fix_induced")
    induced_n = len(induced) if isinstance(induced, (set, list)) else 0
    # Only findings that provably sit off every line the run changed are
    # late: not the ones with no comparable anchor, and not the ones on a
    # line an earlier cycle's push changed.
    return max(
        0,
        new - induced_n - _safe_int(churn.get("unplaced")) - _safe_int(churn.get("earlier_changes")),
    )


def record_pass(
    pr: PullRequest,
    *,
    session_cycle: Any,
    findings: int,
    new: int,
    fix_induced: int,
    late: int | None,
    requests_used: int,
) -> list[dict[str, Any]]:
    """Fold one real fetch into the run's per-pass record; returns the passes.

    A *pass* is what the reviewer said in one session cycle. A second fetch
    in the same cycle (a recovery fetch, a late-arriving thread) adds to the
    cycle's entry instead of opening a new one: its new findings are new
    relative to everything seen before, so the counts add up. ``late`` stays
    None once any fetch of the cycle could not be compared.
    """
    cycle = _safe_int(session_cycle)
    if cycle < 1:
        return []
    key = _state_key(pr)

    def mutate(state: dict[str, Any]) -> list[dict[str, Any]]:
        entry = state.get(key)
        entry = dict(entry) if isinstance(entry, dict) else {}
        run = entry.get("run")
        run = dict(run) if isinstance(run, dict) else {}
        passes = run.get("passes")
        passes = [dict(x) for x in passes if isinstance(x, dict)] if isinstance(passes, list) else []
        current = next((x for x in passes if _safe_int(x.get("cycle")) == cycle), None)
        if current is None:
            current = {"cycle": cycle, "new": 0, "fix_induced": 0, "late": 0}
            passes.append(current)
        current["findings"] = max(0, int(findings))
        current["new"] = _safe_int(current.get("new")) + max(0, int(new))
        current["fix_induced"] = _safe_int(current.get("fix_induced")) + max(0, int(fix_induced))
        if late is None or current.get("late") is None:
            current["late"] = None
        else:
            current["late"] = _safe_int(current.get("late")) + max(0, int(late))
        current["requests"] = max(0, int(requests_used))
        run["passes"] = passes
        entry["run"] = run
        state[key] = entry
        return passes

    return mutate_sticky_state(mutate)


def churn_detected(
    *, fix_induced: int, new_findings: int, session_cycle: int | None
) -> bool:
    """Every new finding this cycle (cycle 2+) landed on lines the loop changed."""
    return bool(
        new_findings
        and fix_induced >= new_findings
        and _safe_int(session_cycle) >= 2
    )


def main() -> int:
    # Post-rename housekeeping: move ~/.config/gh-gemini-review-loop to
    # ~/.config/gh-review-loop once, leaving a compatibility symlink for
    # pre-rename plugin versions. No-op after the first run. Done here (the
    # loop's single entry point) so the hook gates never pay for it.
    migrate_legacy_state_dir()
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "Verification profiles: the loop detects a per-repo check profile on "
            "first run (pytest/ruff, npm scripts, cargo, go) and stores it in "
            "preferences.json. Say \"set up a verification profile for this repo\" "
            "to configure, or \"skip verification profile\" to opt out."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--pr", help="PR URL or OWNER/REPO#NUMBER. Defaults to current branch PR.")
    parser.add_argument("--repo", default=None, help="OWNER/REPO for formatter-only commands.")
    parser.add_argument("--author", default=None, help=f"Reviewer author login. Default: {DEFAULT_AUTHOR}")
    parser.add_argument(
        "--reviewer",
        default=None,
        help="Reviewer bot login to select and persist for this PR.",
    )
    parser.add_argument(
        "--reviewer-source",
        choices=["explicit", "confirmed"],
        default="explicit",
        help=(
            "Selection source to persist with --reviewer. Use 'confirmed' for "
            "the first-run prompt confirmation path."
        ),
    )
    parser.add_argument(
        "--reviewer-name",
        default=None,
        help=f"Human-readable reviewer name for output. Default: {DEFAULT_PROVIDER_NAME!r}.",
    )
    parser.add_argument(
        "--reviewer-vendor",
        default=None,
        help=(
            "With --reviewer: treat that login as this known vendor (e.g. claude) "
            "when it is not the vendor's own login, such as a CI job posting "
            "Claude Code's review as github-actions[bot]. Persisted with the selection."
        ),
    )
    parser.add_argument(
        "--review-trigger-mention",
        default=None,
        help=(
            "Mention phrase that requests a re-review and counts toward the loop cap. "
            f"Default: {DEFAULT_REVIEW_TRIGGER_MENTION!r}."
        ),
    )
    parser.add_argument(
        "--list-reviewers",
        action="store_true",
        help="Discover AI reviewer bot candidates on this PR and exit without mutating state.",
    )
    parser.add_argument(
        "--reset-reviewer",
        action="store_true",
        help="Clear the persisted reviewer selection for this PR and exit.",
    )
    parser.add_argument("--format", choices=["markdown", "json"], default="markdown")
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable ANSI color for human-readable [loop] blocks.",
    )
    parser.add_argument(
        "--profile-intro",
        action="store_true",
        help="Print the saved verification-profile intro block for --repo and exit.",
    )
    parser.add_argument(
        "--planned-verification",
        action="store_true",
        help="Print the planned repo-aware verification block for --repo and exit.",
    )
    parser.add_argument(
        "--wait-heartbeat",
        action="store_true",
        help=(
            "Print the human heartbeat block for the PR's in-progress chunked "
            "wait (from persisted state) and exit. Use after a --format json "
            "wait chunk so JSON stdout stays machine-only."
        ),
    )
    parser.add_argument("--include-resolved", action="store_true")
    parser.add_argument("--include-outdated", action="store_true")
    parser.add_argument(
        "--full",
        action="store_true",
        help=(
            "Render every thread in full, ignoring the delta baseline. Use after "
            "context loss or compaction to re-establish the baseline. Diff hunks "
            "still use the standard truncation cap."
        ),
    )
    parser.add_argument("--wait", action="store_true", help="Poll until reviewer activity appears and is stable.")
    parser.add_argument("--timeout", type=int, default=900, help="Seconds to wait with --wait. Default: 900.")
    parser.add_argument("--interval", type=int, default=20, help="Polling interval in seconds with --wait. Default: 20.")
    parser.add_argument("--quiet-period", type=int, default=45, help="Stable activity period in seconds with --wait. Default: 45.")
    parser.add_argument(
        "--wait-chunk-seconds",
        type=int,
        default=None,
        help=(
            "With --wait, return after at most this many seconds with a "
            "deterministic waiting/settling/timed_out status instead of "
            "blocking until --timeout. --timeout stays the TOTAL wait budget "
            "across chunks. Omit for legacy blocking behavior."
        ),
    )
    parser.add_argument(
        "--after",
        metavar="ISO8601",
        default=None,
        help=(
            "With --wait, ignore reviewer activity submitted at or before this "
            "ISO-8601 timestamp. Pass the createdAt of the re-review request "
            "comment so the waiter only returns once the reviewer has genuinely "
            "responded to the new cycle's push, not to prior-cycle reviews."
        ),
    )
    parser.add_argument(
        "--resolve-outdated",
        dest="resolve_outdated",
        action="store_true",
        default=True,
        help="Resolve unresolved outdated reviewer threads before printing current feedback. Enabled by default.",
    )
    parser.add_argument(
        "--no-resolve-outdated",
        dest="resolve_outdated",
        action="store_false",
        help="Do not resolve outdated reviewer threads; use for read-only inspection.",
    )
    parser.add_argument(
        "--max-rereview-requests",
        type=nonnegative_int,
        default=None,
        help=(
            "Warn when prior reviewer re-review requests reach this limit. "
            "Overrides max_rereview_requests in ~/.config/gh-review-loop/preferences.json "
            f"(default: {DEFAULT_REREVIEW_LIMIT})."
        ),
    )
    # Cleanup (resolve-outdated, resolve-addressed-by-reply) now always runs
    # regardless of the re-review cap. --resolve-past-cap / --ignore-loop-limit
    # are kept as accepted no-ops for backward compatibility with older scripts.
    parser.add_argument(
        "--resolve-past-cap",
        dest="ignore_loop_limit",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--ignore-loop-limit",
        dest="ignore_loop_limit",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--agent-login",
        default=None,
        help=(
            "GitHub login of the agent posting re-review requests. If omitted, the script "
            "auto-detects via `gh api user`. Used to count only the agent's own re-reviews "
            "toward the cap (humans pinging the reviewer do not consume cycles)."
        ),
    )
    parser.add_argument(
        "--no-agent-filter",
        action="store_true",
        help="Disable agent-login filtering; count ANY configured reviewer re-review comment.",
    )
    parser.add_argument(
        "--post-receipt",
        action="store_true",
        help=(
            "Post a summary 'loop receipt' comment to the PR after fetch/filter. "
            "Includes re-review requests used, threads resolved, severity breakdown, and remaining actionable count. "
            "Posts a NEW comment each invocation; for one live comment edited in place, use --sticky-receipt."
        ),
    )
    parser.add_argument(
        "--sticky-receipt",
        action="store_true",
        help=(
            "Like --post-receipt, but maintain ONE comment per PR that is edited in place across loop "
            "invocations. State persists in ~/.config/gh-review-loop/state.json "
            "(override with GGRL_STATE_DIR env var). Provides background visibility in the PR UI."
        ),
    )
    parser.add_argument(
        "--receipt-status",
        choices=["running", "done", "stopped"],
        default=None,
        help=(
            "Tag the receipt with a status header (RUNNING / DONE / STOPPED). Used with --sticky-receipt "
            "to communicate loop phase. Defaults to RUNNING for sticky, none for one-shot."
        ),
    )
    parser.add_argument(
        "--resolve-addressed-by-reply",
        dest="resolve_addressed_by_reply",
        action="store_true",
        default=True,
        help=(
            "Resolve unresolved threads where a non-bot maintainer posted a substantive reply "
            "(>=%d chars). Enabled by default." % ADDRESSED_BY_REPLY_MIN_CHARS
        ),
    )
    parser.add_argument(
        "--no-resolve-addressed-by-reply",
        dest="resolve_addressed_by_reply",
        action="store_false",
        help="Leave addressed-by-reply threads unresolved (they remain hidden from actionable output).",
    )
    parser.add_argument(
        "--include-addressed-by-reply",
        action="store_true",
        help="Include addressed-by-reply threads in actionable output (default: hidden).",
    )
    parser.add_argument(
        "--min-severity",
        choices=["critical", "high", "medium", "low"],
        default=None,
        help=(
            "Drop actionable threads below this reviewer-assigned severity. "
            "Threads without a recognized severity marker ('unknown') are kept regardless "
            "(use --drop-unknown-severity to remove them too)."
        ),
    )
    parser.add_argument(
        "--drop-unknown-severity",
        action="store_true",
        help="Drop threads with no severity marker (can be used alone or with --min-severity).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Do not call any GraphQL mutations; log intended writes to stderr instead.",
    )
    parser.add_argument(
        "--flow",
        default=None,
        metavar="NAME",
        help=(
            "Run as the review step of a calling workflow (dev-flow, /goal). Saves a "
            "flow block for this PR that every later call reads: the cap from "
            "--max-rereview-requests, the verification from --verify-command, "
            "outdated and addressed threads left open, the receipt printed instead "
            "of posted. Also lifts a stand-down. --record-run clears it."
        ),
    )
    parser.add_argument(
        "--verify-command",
        default=None,
        help=(
            "With --flow: the command that verifies each fix (for example the flow's "
            "gate script with its arguments). Run without a shell from the repo root; "
            "replaces the saved verification profile for this PR."
        ),
    )
    parser.add_argument(
        "--verify-timeout",
        type=nonnegative_int,
        default=None,
        help="With --verify-command: its timeout in seconds (default 3600).",
    )
    parser.add_argument(
        "--reviewer-reviews-on-push",
        action="store_true",
        help=(
            "With --flow: the reviewer reviews every push by itself, so the loop never "
            "posts a trigger comment and waits for the push review instead (for a "
            "repository where the reviewer's mention starts a different job)."
        ),
    )
    parser.add_argument(
        "--ignore-stand-down",
        action="store_true",
        help=(
            "Run even though this worktree stands down for a calling flow. Only when "
            "the person explicitly asked for the loop here."
        ),
    )
    parser.add_argument(
        "--judge-mode",
        choices=["off", "on_cycle", "on_complete", "once"],
        default=None,
        help=(
            "Override the saved OpenAI-judge preference for this invocation. "
            "Without this flag the script reads ~/.config/gh-review-loop/preferences.json "
            "(default: 'off'). Requires an OpenAI API key resolved by key_resolver.py "
            "(env var / dotfile / OS keystore); gracefully skips otherwise."
        ),
    )
    parser.add_argument(
        "--judge-phase",
        choices=["cycle", "complete"],
        default=None,
        help=(
            "Which loop phase this invocation represents (the agent supplies this). "
            "'cycle' = before fixes each cycle; 'complete' = after the loop stops. "
            "Together with --judge-mode, controls whether the judge actually runs."
        ),
    )
    parser.add_argument(
        "--judge-model",
        default=None,
        help="Override the OpenAI model used by the judge for this invocation.",
    )
    parser.add_argument(
        "--record-run",
        action="store_true",
        help=(
            "Write one run-metrics record to runs.jsonl and print the [loop] Summary. "
            "Use once at loop end. Combine with --fixed-count and --verification."
        ),
    )
    parser.add_argument(
        "--cycle-summary",
        action="store_true",
        help=(
            "Print the [loop] Summary block for the current cycle from accumulated "
            "state, WITHOUT writing a record or clearing run tracking. Safe to call "
            "every cycle (unlike --record-run, which is terminal and destructive)."
        ),
    )
    parser.add_argument(
        "--auto-snapshot",
        action="store_true",
        help=(
            "Render the lean auto-snapshot receipt instead of the full one. For "
            "the Stop-hook backstop: shows only GitHub-observable state (threads "
            "seen/resolved/open, cycles) and omits agent-only fields (fixed "
            "count, verification, outcome) the hook cannot know."
        ),
    )
    parser.add_argument("--fixed-count", type=int, default=0, help="Agent-claimed fixes this run.")
    parser.add_argument(
        "--fixed-finding",
        action="append",
        default=[],
        help=(
            "A finding the agent fixed locally: its comment URL, the "
            "discussion_r<number> in that URL (or the bare number), the thread "
            "id, or the finding fingerprint. Repeatable; stored in run tracking "
            "and used for terminal classification."
        ),
    )
    parser.add_argument(
        "--fixed-path",
        action="append",
        default=[],
        help=(
            "Path the agent fixed locally. Repeatable; stored in run tracking and "
            "used as path-level fixed/change evidence."
        ),
    )
    parser.add_argument(
        "--swept-pattern",
        action="append",
        default=[],
        metavar="SIG",
        help="Pattern signature (from the Patterns receipt 'sig:' token) the agent "
             "swept across changed files this cycle. Repeatable. Accumulates for "
             "the convergence advisory.",
    )
    parser.add_argument(
        "--changed-base",
        default=None,
        help="Optional git base ref for changed-file evidence (`git diff --name-only base..head`).",
    )
    parser.add_argument(
        "--changed-head",
        default=None,
        help="Optional git head ref for changed-file evidence (`git diff --name-only base..head`).",
    )
    parser.add_argument(
        "--verification",
        choices=["passed", "failed", "skipped"],
        default="skipped",
        help="Result of the verification step this run.",
    )
    parser.add_argument(
        "--verification-details",
        default=None,
        help="Optional JSON object with structured verification context.",
    )
    parser.add_argument(
        "--outcome",
        choices=list(metrics.VALID_OUTCOMES),
        default=None,
        help="Terminal outcome of the loop. If omitted, derived from state.",
    )
    parser.add_argument("--outcome-reason", default=None, help="One-line reason for --outcome.")
    parser.add_argument(
        "--gemini-confirmed",
        dest="gemini_confirmed",
        action="store_true",
        default=True,
        help="The final Gemini wait/re-review completed. Default for legacy compatibility.",
    )
    parser.add_argument(
        "--gemini-unconfirmed",
        "--no-gemini-confirmed",
        dest="gemini_confirmed",
        action="store_false",
        help="The final Gemini wait timed out or otherwise did not confirm the latest fixes.",
    )
    parser.add_argument(
        "--semantic-risk",
        action="append",
        default=[],
        help=(
            "Manual/heuristic semantic risk note for this cycle. Repeatable; "
            "rendered only in cycle/run summary output."
        ),
    )
    parser.add_argument(
        "--record-cycle",
        action="store_true",
        help=(
            "Append one active-cycle timing entry to the run accumulator and exit. "
            "Pass --cycle-started-at (when active work for the cycle began), "
            "--finding-count, and --cycle-outcome. Measures active work only; waits "
            "between cycles are excluded. Does not touch runs.jsonl."
        ),
    )
    parser.add_argument(
        "--cycle-started-at",
        default=None,
        help="ISO-8601 UTC timestamp (YYYY-MM-DDThh:mm:ssZ) when this cycle's active work began.",
    )
    parser.add_argument(
        "--finding-count",
        type=int,
        default=0,
        help="Number of actionable findings handled in this cycle.",
    )
    parser.add_argument(
        "--cycle-outcome",
        default="continued",
        help="Cycle outcome: 'continued' for a non-terminal cycle, else the terminal label.",
    )
    parser.add_argument(
        "--stats",
        action="store_true",
        help="Print local Gemini-loop stats for this repo from runs.jsonl and exit.",
    )
    parser.add_argument(
        "--stats-window",
        type=int,
        default=metrics.DEFAULT_WINDOW,
        help=f"Number of most-recent runs to aggregate. Default: {metrics.DEFAULT_WINDOW}.",
    )
    parser.add_argument(
        "--stats-all-repos",
        action="store_true",
        help="Aggregate across all repos instead of only the current one.",
    )
    args = parser.parse_args()
    color_enabled = colors_enabled(no_color=args.no_color)

    if args.profile_intro or args.planned_verification:
        if not args.repo:
            print("error: --profile-intro/--planned-verification require --repo OWNER/REPO.", file=sys.stderr)
            return 1
        profile = load_profile_for_repo(args.repo)
        blocks = []
        if args.profile_intro:
            blocks.append(metrics.format_profile_intro_block(profile, args.repo))
        if args.planned_verification:
            blocks.append(metrics.format_planned_verification_block(profile))
        print(color_loop_block("\n".join(blocks), enabled=color_enabled))
        return 0

    if args.wait_heartbeat:
        pr = resolve_pr(args.pr)
        snapshot = read_wait_state(pr).get("last_snapshot")
        if not isinstance(snapshot, dict) or not snapshot:
            print(
                color_loop_block(
                    "[loop] no reviewer wait in progress for this PR.",
                    enabled=color_enabled,
                )
            )
            return 0
        print(
            color_loop_block(
                metrics.format_wait_heartbeat(
                    str(snapshot.get("status", "")),
                    author=str(snapshot.get("author", DEFAULT_AUTHOR)),
                    elapsed_seconds=snapshot.get("elapsed_seconds", 0),
                    checks=snapshot.get("checks", 0),
                    next_wait_seconds=snapshot.get("next_wait_seconds", 0),
                    quiet_period_remaining_seconds=snapshot.get(
                        "quiet_period_remaining_seconds"
                    ),
                )
                or "[loop] no reviewer wait in progress for this PR.",
                enabled=color_enabled,
            )
        )
        unread_block = metrics.format_wait_unread(
            snapshot.get("unread") if snapshot.get("status") == "timed_out" else None,
            author=str(snapshot.get("author", DEFAULT_AUTHOR)),
        )
        if unread_block:
            print(color_loop_block(unread_block, enabled=color_enabled))
        return 0

    if args.stats:
        try:
            if args.pr:
                pr = resolve_pr(args.pr)
                repo_full = f"{pr.owner}/{pr.repo}"
            elif args.stats_all_repos:
                repo_full = "(all repos)"
            else:
                repo_full = resolve_current_repo()
        except RuntimeError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        records, skipped = metrics.load_records()
        selected = select_stats_records(
            records, repo=repo_full, window=args.stats_window, all_repos=args.stats_all_repos
        )
        agg = metrics.aggregate(selected)
        if args.format == "json":
            print(json.dumps({"repo": repo_full, "stats": agg, "skipped": skipped}, indent=2, sort_keys=True))
        else:
            print(metrics.format_stats(repo_full, agg, skipped=skipped))
        return 0

    if args.record_cycle:
        if not args.cycle_started_at:
            print("error: --record-cycle requires --cycle-started-at.", file=sys.stderr)
            return 1
        try:
            pr = resolve_pr(args.pr)
        except RuntimeError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        try:
            cycle = record_cycle(
                pr,
                started_at=args.cycle_started_at,
                finding_count=args.finding_count,
                outcome=args.cycle_outcome,
            )
        except OSError as exc:
            # Metrics state I/O is best-effort: warn and exit 0 so a failed
            # write never breaks the loop. Return here (do not fall through to
            # the success print, which would reference an unbound `cycle`).
            print(f"warning: could not record cycle timing: {exc}", file=sys.stderr)
            return 0
        print(
            color_loop_block(
                f"[loop] recorded cycle: {metrics.format_duration(cycle['duration_seconds'])} "
                f"active ({cycle['finding_count']} finding(s), outcome={cycle['outcome']}).",
                enabled=color_enabled,
            )
        )
        return 0

    if (
        args.verify_command or args.verify_timeout is not None or args.reviewer_reviews_on_push
    ) and not args.flow:
        print(
            "error: --verify-command, --verify-timeout and --reviewer-reviews-on-push need --flow NAME.",
            file=sys.stderr,
        )
        return 1
    active_flow: dict[str, Any] | None = None
    try:
        # Before anything reaches GitHub: with no readable state the loop has
        # no cycle, receipt or flow settings to go by, and can save none.
        if loop_state.sticky_state_unreadable():
            raise loop_state.StateUnreadableError()
        prefs = load_preferences_with_fallback()
        cli_rereview_limit = args.max_rereview_requests
        # A cap passed without --flow is the caller's own total; one passed
        # with --flow is the rounds the flow has left (anchored below).
        own_rereview_limit = cli_rereview_limit is not None and not args.flow
        pr = resolve_pr(args.pr)
        flow_repo = f"{pr.owner}/{pr.repo}"
        if args.flow:
            flow_mode.save_flow(
                flow_repo,
                pr.number,
                name=args.flow,
                max_rereview_requests=cli_rereview_limit,
                verify_command=args.verify_command,
                verify_timeout_seconds=args.verify_timeout,
                reviewer_reviews_on_push=args.reviewer_reviews_on_push,
            )
        active_flow = flow_mode.load_flow(flow_repo, pr.number)
        if (
            active_flow is None
            and not args.ignore_stand_down
            and not (args.reset_reviewer or args.list_reviewers)
        ):
            stand_down = flow_mode.stand_down_reason()
            if stand_down:
                payload = flow_mode.stand_down_payload(stand_down, repo=flow_repo, pr=pr.number)
                if args.format == "json":
                    print(json.dumps(payload, indent=2, sort_keys=True))
                else:
                    print(color_loop_block(f"[loop] stand_down: {payload['message']}", enabled=color_enabled))
                return flow_mode.STAND_DOWN_EXIT
        if active_flow is not None:
            # The flow owns these: it answers outdated and addressed threads
            # itself (reply with the fixing SHA, then resolve), and it counts
            # rounds across all its reviewers, so it hands over what is left.
            if not own_rereview_limit:
                cli_rereview_limit = flow_mode.flow_cap(active_flow)
            args.resolve_outdated = False
            args.resolve_addressed_by_reply = False
        args.max_rereview_requests = effective_rereview_limit(cli_rereview_limit, prefs)
        if args.reset_reviewer:
            cleared = clear_reviewer_selection(pr)
            status = "cleared" if cleared else "not_set"
            if args.format == "json":
                print(json.dumps({"reviewerSelection": {"status": status}}, indent=2, sort_keys=True))
            else:
                message = (
                    "[loop] Reviewer selection cleared for this PR."
                    if cleared
                    else "[loop] Reviewer selection was not set for this PR."
                )
                print(color_loop_block(message, enabled=color_enabled))
            return 0
        if args.list_reviewers:
            discovery = fetch_reviewer_discovery(pr)
            pull_request_for_discovery = discovery["pull_request"]
            self_login = None if args.no_agent_filter else (args.agent_login or gh_authenticated_login())
            candidates = reviewer_resolver.discover_candidates(
                pull_request_for_discovery,
                self_login=self_login,
            )
            partial = bool(discovery.get("partial"))
            warnings = list(discovery.get("warnings") or [])
            if args.format == "json":
                print(
                    json.dumps(
                        {
                            "reviewers": [candidate.to_dict() for candidate in candidates],
                            "partial": partial,
                            "warnings": warnings,
                        },
                        indent=2,
                        sort_keys=True,
                    )
                )
            else:
                for warning in warnings:
                    print(f"warning: {warning}", file=sys.stderr)
                if candidates:
                    for candidate in candidates:
                        if candidate.trigger_kind == "review_request":
                            trigger = "review request (GitHub API)"
                        else:
                            trigger = candidate.review_trigger or "(no safe trigger known)"
                        note = (
                            " (requested, not yet reviewed)"
                            if candidate.source == "requested" else ""
                        )
                        if candidate.vendor:
                            note += (
                                f" (select with --reviewer {candidate.login} "
                                f"--reviewer-vendor {candidate.vendor})"
                            )
                        print(f"- {candidate.display_name} `{candidate.login}` trigger={trigger}{note}")
                elif partial:
                    print("[loop] Reviewer discovery incomplete; retry or select a reviewer manually.")
                else:
                    print("[loop] No AI reviewer threads found on this PR.")
            return 0
        try:
            reviewer_selection = resolve_reviewer_selection(args, pr)
        except ValueError as exc:
            # --reviewer-vendor named an unknown vendor, or a login that is
            # another vendor's own.
            print(f"error: {exc}", file=sys.stderr)
            return 2
        args.author = reviewer_selection["login"]
        args.reviewer_name = reviewer_selection["display_name"]
        args.review_trigger_mention = reviewer_selection.get("review_trigger")
        if args.fixed_finding or args.fixed_path:
            try:
                accumulate_fixed_markers(
                    pr,
                    fingerprints=args.fixed_finding,
                    paths=args.fixed_path,
                )
            except OSError as exc:
                print(f"warning: could not persist fixed markers: {exc}", file=sys.stderr)
        if args.swept_pattern:
            try:
                accumulate_swept_patterns(pr, args.swept_pattern)
            except OSError as exc:
                print(f"warning: could not persist swept patterns: {exc}", file=sys.stderr)
        if args.wait and args.wait_chunk_seconds is not None:
            if args.wait_chunk_seconds <= 0:
                parser.error("--wait-chunk-seconds must be a positive integer.")
            chunk = run_wait_chunk(
                pr,
                args.author,
                timeout_seconds=args.timeout,
                interval_seconds=args.interval,
                quiet_seconds=args.quiet_period,
                after_iso=args.after,
                chunk_seconds=args.wait_chunk_seconds,
            )
            if chunk["status"] != "ready":
                wait_fields = {
                    k: v
                    for k, v in chunk.items()
                    if k not in ("pull_request", "author") and v is not None
                }
                if chunk["status"] == "refused":
                    print_reviewer_refusal(
                        chunk,
                        author=args.author,
                        json_output=args.format == "json",
                        color_enabled=color_enabled,
                    )
                    return 0
                if args.format == "json":
                    print(json.dumps({"wait": wait_fields}, indent=2, sort_keys=True))
                else:
                    print(
                        color_loop_block(
                            metrics.format_wait_heartbeat(
                                chunk["status"],
                                author=args.author,
                                elapsed_seconds=chunk.get("elapsed_seconds", 0),
                                checks=chunk.get("checks", 0),
                                next_wait_seconds=chunk.get("next_wait_seconds", 0),
                                quiet_period_remaining_seconds=chunk.get(
                                    "quiet_period_remaining_seconds"
                                ),
                            ),
                            enabled=color_enabled,
                        )
                    )
                    wait_ci_block = metrics.format_ci_block(chunk.get("ci"))
                    if wait_ci_block:
                        print(color_loop_block(wait_ci_block, enabled=color_enabled))
                    unread_block = metrics.format_wait_unread(chunk.get("unread"), author=args.author)
                    if unread_block:
                        print(color_loop_block(unread_block, enabled=color_enabled))
                return 0
            pull_request = chunk["pull_request"]
        elif args.wait:
            try:
                pull_request = wait_for_stable_review(
                    pr,
                    author=args.author,
                    timeout_seconds=args.timeout,
                    interval_seconds=args.interval,
                    quiet_seconds=args.quiet_period,
                    after_iso=args.after,
                )
            except ReviewerRefused as refused:
                print_reviewer_refusal(
                    {"status": "refused", **refused.refusal},
                    author=args.author,
                    json_output=args.format == "json",
                    color_enabled=color_enabled,
                )
                return 0
            except WaitTimedOut as timed_out:
                # Mirror the chunked-mode timed_out contract: deterministic
                # relayable output, exit 0. Matters most when this wait ran as
                # a background task and this is the tail of its captured log.
                # The head's checks come with it: a red check may be the
                # reason the reviewer never came.
                timed_out_ci = ci_status(timed_out.pull_request or {})
                # And what the reviewer did post that the wait could not read:
                # an answer in a format the loop does not know looks exactly
                # like no answer (issue #124).
                unread = unread_reviewer_posts(timed_out.pull_request, args.author, args.after)
                if args.format == "json":
                    print(
                        json.dumps(
                            {"wait": {
                                "status": "timed_out",
                                "elapsed_seconds": timed_out.elapsed_seconds,
                                "ci": timed_out_ci,
                                "unread": unread,
                            }},
                            indent=2,
                            sort_keys=True,
                        )
                    )
                else:
                    print(
                        color_loop_block(
                            metrics.format_wait_heartbeat(
                                "timed_out",
                                author=args.author,
                                elapsed_seconds=timed_out.elapsed_seconds,
                            ),
                            enabled=color_enabled,
                        )
                    )
                    wait_ci_block = metrics.format_ci_block(timed_out_ci)
                    if wait_ci_block:
                        print(color_loop_block(wait_ci_block, enabled=color_enabled))
                    unread_block = metrics.format_wait_unread(unread, author=args.author)
                    if unread_block:
                        print(color_loop_block(unread_block, enabled=color_enabled))
                return 0
        else:
            pull_request = fetch_threads(pr)
        resolved_outdated = 0
        resolved_addressed_by_reply = 0
        if args.no_agent_filter:
            agent_login: str | None = None
        else:
            agent_login = args.agent_login or gh_authenticated_login()
            if agent_login:
                print(f"Counting only re-reviews posted by '{agent_login}' toward the cap.", file=sys.stderr)
            else:
                print(
                    "warning: could not detect agent login via `gh api user`; "
                    "falling back to counting all re-review pings.",
                    file=sys.stderr,
                )
        unconfigured = reviewer_selection.get("source") == "none_configured"
        if unconfigured:
            # The payload already holds what discovery reads; name the
            # reviewers on the PR so the suggestion is not taken for a choice.
            reviewer_selection["candidates"] = [
                candidate.to_dict()
                for candidate in reviewer_resolver.discover_candidates(
                    pull_request, self_login=agent_login
                )
            ]
            reviewer_selection["message"] = unconfigured_reviewer_message(
                reviewer_selection["candidates"]
            )
        recorded_request_times = loop_request_times(pr, args.author)
        rereviews = rereview_requests(
            pull_request,
            agent_login,
            review_trigger_mention=args.review_trigger_mention,
            reviewer_login=args.author,
            loop_request_times=recorded_request_times,
            push_review_waits=push_review_wait_times(pr, args.author),
        )
        if active_flow is not None:
            # Rounds left become a total for this PR here, where the requests
            # already posted are first known.
            try:
                anchored = flow_mode.anchor_flow_cap(flow_repo, pr.number, len(rereviews))
            except OSError as exc:
                anchored = None
                print(f"warning: could not anchor the flow's cap: {exc}", file=sys.stderr)
            if anchored is not None:
                active_flow = anchored
                if not own_rereview_limit and flow_mode.flow_cap(anchored) is not None:
                    args.max_rereview_requests = flow_mode.flow_cap(anchored)
            if args.flow:
                print(flow_mode.describe_flow(active_flow), file=sys.stderr)
        # One decision for the stderr warning, the JSON flag and the
        # `capped` outcome: cycle 0 is free; an actor-fallback count is an
        # upper bound and counts (post-#116 live test), but only when it
        # can be attributed to this agent — see cap_count_attributable.
        _limit_reached = rereview_limit_reached(
            pull_request, args.author, len(rereviews), args.max_rereview_requests,
            attributable=cap_count_attributable(
                recorded_request_times, agent_login,
                no_agent_filter=bool(args.no_agent_filter),
                provenance_incomplete=loop_state.provenance_incomplete(
                    f"{pr.owner}/{pr.repo}", pr.number
                ),
            ),
        )
        if args.resolve_outdated:
            resolved_outdated = resolve_outdated_threads(
                pull_request, args.author, dry_run=args.dry_run
            )
            if resolved_outdated:
                tag = "[dry-run] would resolve" if args.dry_run else "Resolved"
                print(f"{tag} {resolved_outdated} outdated {args.author} thread(s).", file=sys.stderr)
                if not args.dry_run:
                    pull_request = fetch_threads(pr)
        if args.resolve_addressed_by_reply:
            resolved_addressed_by_reply = resolve_addressed_by_reply(
                pull_request, args.author, dry_run=args.dry_run
            )
            if resolved_addressed_by_reply:
                tag = "[dry-run] would resolve" if args.dry_run else "Resolved"
                print(
                    f"{tag} {resolved_addressed_by_reply} addressed-by-reply "
                    f"{args.author} thread(s).",
                    file=sys.stderr,
                )
                if not args.dry_run:
                    pull_request = fetch_threads(pr)
        threads = filter_threads(
            pull_request,
            author=args.author,
            include_resolved=args.include_resolved,
            include_outdated=args.include_outdated,
            include_addressed_by_reply=args.include_addressed_by_reply,
        )
        # Findings the reviewer wrote into the review body have no thread to
        # fetch, so they are appended as synthetic current feedback.
        threads.extend(review_body_findings(pull_request, args.author))
        # Likewise findings a reviewer reported in a summary posted as a PR
        # comment (a CI job running Claude Code's /code-review).
        summary_findings = summary_comment_findings(pull_request, args.author)
        threads.extend(summary_findings)
        # Copilot grades findings in its overview, not inline; annotate before
        # sorting so severity ordering and filters see the grade. Additive:
        # an unparseable overview leaves every thread listed as `unknown`.
        overview_severities, overview_warnings = copilot_overview_severities(
            pull_request, args.author
        )
        annotate_reviewer_severity(threads, overview_severities)
        reviewer_overview = reviewer_overview_for(pull_request, args.author)
        if reviewer_overview is not None:
            reviewer_overview["warnings"] = overview_warnings
        for warning in overview_warnings:
            print(f"warning: {warning}", file=sys.stderr)
        head_review_vendor = reviewer_resolver.head_reviews_for(args.author)
        review_request_vendor = (
            reviewer_resolver.trigger_kind_for(args.author) == "review_request"
        )
        # Every finding the fetch can account for, in any state: thread
        # discussion ids plus the synthetic ids of summary-comment findings,
        # so a summary finding filtered out by --min-severity reads as
        # dispositioned the way a filtered Copilot thread does.
        known_finding_ids = discussion_ids_on_pr(pull_request) | {
            finding["id"] for finding in summary_findings
        }
        threads = sort_by_severity(threads)
        if not args.record_run and not args.stats:
            try:
                update_run_tracking(
                    pr,
                    [(t["id"], t.get("path", "")) for t in threads],
                    bump_session_cycle=not args.cycle_summary,
                )
            except OSError as exc:
                print(f"warning: could not update run tracking: {exc}", file=sys.stderr)
        if args.min_severity or args.drop_unknown_severity:
            before = len(threads)
            threads = filter_by_min_severity(
                threads, args.min_severity, keep_unknown=not args.drop_unknown_severity
            )
            dropped = before - len(threads)
            if dropped:
                if args.min_severity:
                    tag = " (kept unknown-severity)" if not args.drop_unknown_severity else ""
                    msg = f"--min-severity {args.min_severity}: dropped {dropped} thread(s){tag}."
                else:
                    msg = f"--drop-unknown-severity: dropped {dropped} unknown-severity thread(s)."
                print(msg, file=sys.stderr)
        # Comment vendors keep the original one-argument call (their count
        # never depends on the timeline page).
        page_warnings = (
            pagination_warnings(pull_request, review_request_vendor=True)
            if review_request_vendor
            else pagination_warnings(pull_request)
        )
        for warning in page_warnings:
            print(f"warning: {warning}", file=sys.stderr)

        # ---- No-progress detection ------------------------------------------
        # Compare the actionable thread fingerprint to the previous cycle's.
        # Only runs during a real fetch (not --cycle-summary / --record-run /
        # --stats), so the comparison reflects actual loop cycles, not
        # mid-cycle read-only calls.
        no_progress_flag = False
        churn: dict[str, Any] = {"fix_induced": set(), "new_findings": 0, "compared": False}
        late_count: int | None = 0
        if not args.record_run and not args.cycle_summary and not args.stats:
            current_fp = thread_fingerprint(threads)
            try:
                no_progress_flag = detect_no_progress(pr, current_fp)
            except OSError as exc:
                print(f"warning: could not check progress: {exc}", file=sys.stderr)
            # Snapshot prior-cycle finding fingerprints so the receipt can mark
            # carried-over findings. Real-fetch only, once per cycle.
            fingerprint_delta = {"prior": set(), "new": set()}
            try:
                fingerprint_delta = track_finding_fingerprints(
                    pr, {finding_fingerprint(t) for t in threads if isinstance(t, dict)}
                )
            except OSError as exc:
                print(f"warning: could not track finding fingerprints: {exc}", file=sys.stderr)
            # Churn: which of this cycle's new findings sit on lines the loop
            # itself changed since the head the previous fetch saw.
            try:
                churn = track_head_and_fix_induced(
                    pr, pull_request, threads, new_fingerprints=fingerprint_delta["new"]
                )
            except OSError as exc:
                print(f"warning: could not track fix-induced findings: {exc}", file=sys.stderr)
            # One entry per reviewer pass, so the run record can say how many
            # passes clean took and what each one found (issue #124).
            try:
                pass_cycle = read_run_tracking(pr).get("session_cycle")
                late_count = late_findings(churn, pass_cycle)
                record_pass(
                    pr,
                    session_cycle=pass_cycle,
                    findings=len(threads),
                    new=churn["new_findings"],
                    fix_induced=len(churn["fix_induced"]),
                    late=late_count,
                    requests_used=len(rereviews),
                )
            except OSError as exc:
                print(f"warning: could not record the reviewer pass: {exc}", file=sys.stderr)
            try:
                track_pattern_signatures(
                    pr,
                    {cluster_findings.pattern_signature(t) for t in threads if isinstance(t, dict)}
                    - {""},
                )
            except OSError as exc:
                print(f"warning: could not track pattern signatures: {exc}", file=sys.stderr)

        # ---- Head checks ---------------------------------------------------
        # Feedback the thread filter never sees: a red check on the head.
        # Surfaced, never fixed by the loop.
        ci = ci_status(pull_request)

        # ---- Judge (optional, opt-in via prefs file or --judge-mode) -------
        # The script is the single source of truth for whether the judge
        # runs. The agent supplies --judge-phase; we read the saved mode
        # from ~/.config/gh-review-loop/preferences.json (or
        # --judge-mode override) and decide.
        try:
            from judge import (  # noqa: PLC0415
                JudgeClient, JudgeError, should_judge_run, skipped_result,
            )
            judge_available = True
        except ImportError:
            judge_available = False
            judge_results: dict[str, dict[str, Any]] = {}
            judge_status = {
                "ran": False,
                "skip_reason": "judge.py not importable (plugin install path issue)",
            }
        if judge_available:
            effective_mode = (
                args.judge_mode
                if args.judge_mode is not None
                else prefs.get("judge_mode", "off")
            )
            effective_phase = resolve_judge_phase(
                args.judge_phase, record_run=bool(args.record_run)
            )
            judge_results = {}
            if should_judge_run(mode=effective_mode, phase=effective_phase):
                client = JudgeClient(model=args.judge_model or prefs["judge_model"])
                ready, skip_reason = client.is_ready()
                if not ready:
                    judge_status = {
                        "ran": False,
                        "mode": effective_mode,
                        "phase": effective_phase,
                        "skip_reason": skip_reason,
                    }
                    print(
                        f"info: judge skipped — {skip_reason}. "
                        "Loop continues unchanged.",
                        file=sys.stderr,
                    )
                else:
                    judge_status = {
                        "ran": True,
                        "mode": effective_mode,
                        "phase": effective_phase,
                        "model": client.model,
                        "judged_count": 0,
                        "errors": 0,
                    }
                    for thread in threads:
                        # Build a single judge input from the first matching
                        # bot comment in this filtered thread.
                        body = (thread.get("comments") or [{}])[0].get("body") or ""
                        finding_payload = {
                            "severity": thread_severity(thread),
                            "path": thread.get("path"),
                            "line": thread.get("line") or thread.get("originalLine"),
                            "body": body,
                            "diff_hunk": (thread.get("comments") or [{}])[0].get("diffHunk") or "",
                        }
                        try:
                            jr = client.judge(finding_payload)
                            judge_results[thread["id"]] = dataclasses.asdict(jr)
                            if jr.status == "ok":
                                judge_status["judged_count"] += 1
                        except JudgeError as exc:
                            judge_results[thread["id"]] = dataclasses.asdict(
                                skipped_result(f"judge error: {exc}")
                            )
                            judge_status["errors"] += 1
            else:
                judge_status = {
                    "ran": False,
                    "mode": effective_mode,
                    "phase": effective_phase,
                    "skip_reason": (
                        f"mode={effective_mode!r} + phase={effective_phase!r} → no-op"
                    ),
                }
        # --------------------------------------------------------------------

        # Persist this cycle's verdicts into the run accumulator so the terminal
        # --record-run can report the eval even after findings are resolved.
        if not args.record_run and not args.stats and judge_results:
            try:
                accumulate_judge_results(pr, judge_results)
            except OSError as exc:
                print(f"warning: could not persist judge results: {exc}", file=sys.stderr)

        rereviews = rereview_requests(
            pull_request,
            agent_login,
            review_trigger_mention=args.review_trigger_mention,
            reviewer_login=args.author,
            loop_request_times=recorded_request_times,
            push_review_waits=push_review_wait_times(pr, args.author),
        )
        if _limit_reached:
            print(
                f"warning: {len(rereviews)} reviewer re-review request(s) already exist; "
                f"the configured loop cap is {args.max_rereview_requests}.",
                file=sys.stderr,
            )
        if args.record_run or args.cycle_summary:
            try:
                # --record-run owns accumulation here because it skips the
                # per-fetch tracking above; --cycle-summary just reads what that
                # path already accumulated this cycle.
                if args.record_run:
                    update_run_tracking(
                        pr,
                        [(t["id"], t.get("path", "")) for t in threads],
                        bump_session_cycle=False,
                    )
                run = read_run_tracking(pr)
            except OSError as exc:
                print(f"warning: could not update or read run tracking: {exc}", file=sys.stderr)
                run = {}
            baseline_ids = set(run.get("finding_ids", []))
            finding_paths = run.get("finding_paths", [])
            current_actionable_ids = {t["id"] for t in threads}
            addressed_by_reply_ids = {
                t["id"] for t in addressed_by_reply_threads(pull_request, args.author)
            }
            # Merge verdicts accumulated across cycles with this invocation's,
            # so the record reflects the whole run even when the terminal pass
            # has no live findings to re-judge. Current invocation supersedes.
            if not isinstance(run, dict):
                run = {}
            accumulated_results = run.get("judge_results")
            if not isinstance(accumulated_results, dict):
                accumulated_results = {}
            merged_judge_results = merge_judge_results(accumulated_results, judge_results)
            judge_ran = bool(run.get("judge_ran")) or bool(judge_status.get("ran"))
            cap_reached = _limit_reached
            fixed_markers = read_fixed_markers(pr)
            changed_paths = changed_files_in_range(args.changed_base, args.changed_head)
            remaining_states = classify_remaining_finding_states(
                threads,
                fixed_fingerprints=fixed_markers["fingerprints"],
                fixed_paths=fixed_markers["paths"],
                changed_paths=changed_paths,
                prior_fingerprints=prior_finding_fingerprints(pr),
                judge_results=merged_judge_results,
                cap_reached=cap_reached,
            )
            likely_fixed_remaining = count_likely_fixed_remaining(remaining_states)
            # For the flow hand-back: every still-open thread the agent marked
            # fixed, with or without changed-file evidence. The flow resolves
            # threads itself, so a fixed one is still open here.
            marked_fixed_states = LIKELY_FIXED_FINDING_STATES | {"fixed_locally"}
            fixed_open = sum(1 for st in remaining_states.values() if st in marked_fixed_states)
            outcome = args.outcome or _derive_outcome(
                len(current_actionable_ids),
                args.verification,
                cap_reached,
                gemini_confirmed=args.gemini_confirmed,
                likely_fixed_remaining=likely_fixed_remaining,
                clean_blocked=clean_blocked_by(
                    threads, reviewer_overview, head_review_vendor=head_review_vendor,
                    known_thread_ids=known_finding_ids,
                ),
            )
            derived = derive_record_fields(
                baseline_ids=baseline_ids,
                current_actionable_ids=current_actionable_ids,
                addressed_by_reply_ids=addressed_by_reply_ids,
                outcome=outcome,
                judge_ran=judge_ran,
                judge_results=merged_judge_results,
            )
            terminal_breakdown = {
                "confirmed_fixed_outdated": derived["observed_fixed_count"],
                "fixed_pending_confirmation": likely_fixed_remaining,
                "remaining_valid_actionable": max(
                    0,
                    derived["remaining_actionable"]
                    - derived["needs_human"]
                    - likely_fixed_remaining,
                ),
                "needs_human": derived["needs_human"],
            }
            verification_details: dict[str, Any] = {}
            if args.verification_details:
                try:
                    verification_details = json.loads(args.verification_details)
                except json.JSONDecodeError:
                    print(
                        "warning: --verification-details is not valid JSON; storing {}.",
                        file=sys.stderr,
                    )
            # Pass the repo root so clustering can merge findings the reviewer
            # worded differently but which anchor to the same code shape. Falls
            # back to prose-only clustering when the root cannot be resolved.
            clusters = cluster_findings.cluster(
                [t for t in threads if isinstance(t, dict)],
                root=repo_root_for_pr(pull_request),
            )
            # Cross-run history: --record-run clears the live accumulator, so a
            # resumed loop folds in pattern signatures recorded by prior runs of
            # this PR (runs.jsonl) — otherwise recurrence resets to 0 on resume.
            # Canonical on both sides: records are matched by exact repo
            # string, so the read key and the write key must agree regardless
            # of how the caller spelled --pr.
            metrics_repo = canonical_repo_full(pull_request, pr)
            history = metrics.pattern_history_for_pr(metrics_repo, pr.number)
            convergence = build_convergence(pr, clusters, history)
            conv_stats = convergence["stats"]
            run_fix_induced = run.get("fix_induced_fps") if isinstance(run, dict) else None
            run_fix_induced = (
                {x for x in run_fix_induced if isinstance(x, str)}
                if isinstance(run_fix_induced, list) else set()
            )
            cycle_fix_induced = run.get("cycle_fix_induced_fps") if isinstance(run, dict) else None
            cycle_fix_induced = (
                {x for x in cycle_fix_induced if isinstance(x, str)}
                if isinstance(cycle_fix_induced, list) else set()
            )
            record = metrics.build_record(
                repo=metrics_repo,
                pr=pr.number,
                provider=args.author,
                fixed_count=args.fixed_count,
                cycles_used=len(rereviews),
                cycle_cap=args.max_rereview_requests,
                verification=args.verification,
                verification_details=verification_details,
                outcome=outcome,
                outcome_reason=args.outcome_reason or f"outcome: {outcome}",
                session_cycle=_safe_int(run.get("session_cycle")) or None,
                started_at=run.get("started_at"),
                finding_paths=finding_paths,
                judge=metrics.build_judge_block(judge_ran, merged_judge_results),
                cycles=run.get("cycles", []),
                terminal_breakdown=terminal_breakdown,
                patterns={
                    "distinct_patterns": conv_stats["distinct_patterns"],
                    "max_cluster_size": max((c.count for c in clusters), default=0),
                    "pattern_recurrence_rate": round(conv_stats["recurrence_rate"], 3),
                    "swept_count": convergence["swept_count"],
                    # Persisted so later runs of this PR can compute cross-run
                    # recurrence after --record-run clears the live accumulator.
                    # Only this run's own sweeps: pattern_history_for_pr unions
                    # across records, so writing the union back here would
                    # compound it into every later record and the count could
                    # never fall again.
                    "signatures": sorted({c.signature for c in clusters}),
                    "swept": convergence["swept"],
                } if clusters else None,
                fix_induced=len(run_fix_induced),
                ci=ci_record_fields(ci),
                passes=run.get("passes") if isinstance(run, dict) else None,
                **derived,
            )
            # Read the carried-over classification BEFORE the terminal branch:
            # --record-run calls clear_run_tracking(), which deletes the very
            # run block prior_finding_fingerprints() reads. Reading it after
            # would mark every finding on a capped/human/stopped receipt "new".
            prior_fps = prior_finding_fingerprints(pr)
            # --cycle-summary never appends a record or clears the accumulator,
            # so it is safe to call every cycle. It is not read-only on GitHub:
            # the resolve step above ran unless --no-resolve-* was passed, which
            # is why the Stop hook passes both (loop_summary_hook.BACKSTOP_FLAGS).
            if args.record_run:
                try:
                    metrics.append_record(record)
                except OSError as exc:
                    print(f"warning: could not record run metrics: {exc}", file=sys.stderr)
                else:
                    try:
                        clear_run_tracking(pr)
                    except OSError as exc:
                        print(f"warning: could not clear run tracking: {exc}", file=sys.stderr)
            else:
                # --cycle-summary leaves the accumulator intact but stamps that a
                # summary covering the current run state was emitted, so the
                # Stop-hook backstop won't duplicate it.
                try:
                    stamp_summary_emitted(pr)
                except OSError as exc:
                    print(f"warning: could not stamp summary state: {exc}", file=sys.stderr)
            if args.auto_snapshot:
                print(color_loop_block(metrics.format_auto_snapshot(record), enabled=color_enabled))
                return 0
            # Single-channel receipt delivery (#86): the full receipt goes to
            # the sticky PR comment, chat gets a one-line pointer. stdout keeps
            # the full receipt only as the fail-open fallback (dry-run, or the
            # comment write failed) so a receipt can never be lost.
            summary_block = metrics.format_run_summary(
                record,
                terminal=bool(args.record_run),
                hand_back=active_flow is not None,
                fixed_open=fixed_open,
            )
            semantic_risk_block = metrics.format_semantic_risk_block(args.semantic_risk)
            suite_block = metrics.format_suite_block(verification_details)
            patterns_block = metrics.format_patterns_block(clusters)
            clustering_advisory = metrics.format_degenerate_clustering_advisory(clusters)
            convergence_line = convergence["line"]
            ci_block = metrics.format_ci_block(ci)
            churn_line = metrics.format_churn_line(
                fix_induced=len(cycle_fix_induced),
                new_findings=_safe_int(run.get("cycle_new_findings")) if isinstance(run, dict) else 0,
                session_cycle=_safe_int(run.get("session_cycle")) if isinstance(run, dict) else None,
            )
            # Late findings ride in the receipt only: unlike churn they do not
            # change what the agent does next, and the fetch already said so.
            current_pass = next(
                (
                    entry for entry in metrics.normalize_passes(record.get("passes"))
                    if entry["cycle"] == _safe_int(record.get("session_cycle"))
                ),
                None,
            )
            late_line = metrics.format_late_findings_line(
                late=current_pass["late"] if current_pass else 0,
                new_findings=current_pass["new"] if current_pass else 0,
                session_cycle=record.get("session_cycle"),
            )
            findings_view = []
            for thread in threads:
                comments = _iter_comments(thread)
                line_val = thread.get("line")
                fingerprint = finding_fingerprint(thread)
                findings_view.append({
                    "path": thread.get("path"),
                    "line": line_val if line_val is not None else thread.get("originalLine"),
                    "severity": thread_severity(thread),
                    "url": comments[0].get("url") if comments and isinstance(comments[0], dict) else None,
                    "carried": fingerprint in prior_fps,
                    "fix_induced": fingerprint in run_fix_induced,
                    "likely_fixed": remaining_states.get(
                        thread.get("id") if isinstance(thread.get("id"), str) else fingerprint
                    ) in marked_fixed_states,
                })
            findings_block = metrics.format_findings_block(findings_view)

            receipt_url = None
            # A calling flow keeps the PR to thread replies: no receipt comment,
            # the full receipt prints below instead (the dry-run fallback path).
            if not args.dry_run and active_flow is None:
                receipt_status = "RUNNING" if not args.record_run else (
                    "DONE" if record.get("outcome") == "clean" else "STOPPED"
                )
                body = build_receipt_comment_body(
                    [
                        summary_block,
                        semantic_risk_block,
                        suite_block,
                        ci_block,
                        patterns_block,
                        clustering_advisory,
                        convergence_line,
                        churn_line,
                        late_line,
                    ],
                    status=receipt_status,
                    findings_block=findings_block,
                )
                try:
                    comment_id = post_or_update_sticky_receipt(pr, body)
                except (RuntimeError, OSError) as exc:
                    comment_id = None
                    print(
                        f"warning: could not deliver the receipt to the PR comment: {exc}. "
                        "Printing the full receipt instead.",
                        file=sys.stderr,
                    )
                if comment_id:
                    receipt_url = (
                        f"https://github.com/{pr.owner}/{pr.repo}/pull/"
                        f"{pr.number}#issuecomment-{comment_id}"
                    )

            if receipt_url:
                new_count = sum(1 for f in findings_view if not f.get("carried"))
                print(
                    color_loop_block(
                        metrics.format_compact_receipt_line(
                            record,
                            terminal=bool(args.record_run),
                            receipt_url=receipt_url,
                            findings_new=new_count,
                            findings_carried=len(findings_view) - new_count,
                        ),
                        enabled=color_enabled,
                    )
                )
                if judge_eval_requested(judge_status):
                    print(
                        color_loop_block(
                            metrics.format_judge_skip(judge_status.get("skip_reason", "")),
                            enabled=color_enabled,
                        )
                    )
                # The clustering advisory changes what the agent must do BEFORE
                # fixing (manual sweep), so it stays in chat alongside the
                # pointer; everything else lives in the PR comment.
                if clustering_advisory:
                    print(clustering_advisory)
                # A red head and churn both change what the agent does next,
                # so they stay in chat beside the pointer.
                if ci_block:
                    print(color_loop_block(ci_block, enabled=color_enabled))
                if churn_line:
                    print(color_loop_block(churn_line, enabled=color_enabled))
            else:
                print(color_loop_block(summary_block, enabled=color_enabled))
                if judge_eval_requested(judge_status):
                    print(
                        color_loop_block(
                            metrics.format_judge_skip(judge_status.get("skip_reason", "")),
                            enabled=color_enabled,
                        )
                    )
                if semantic_risk_block:
                    print(color_loop_block(semantic_risk_block, enabled=color_enabled))
                if suite_block:
                    print(suite_block)
                # Printed directly (like suite_block / findings_block): these
                # start with "Patterns ("/"Convergence:", not "[loop]", so
                # color_loop_block would be a no-op wrap.
                if patterns_block:
                    print(patterns_block)
                if clustering_advisory:
                    print(clustering_advisory)
                if convergence_line:
                    print(convergence_line)
                if ci_block:
                    print(color_loop_block(ci_block, enabled=color_enabled))
                if churn_line:
                    print(color_loop_block(churn_line, enabled=color_enabled))
                if late_line:
                    print(color_loop_block(late_line, enabled=color_enabled))
                if findings_block:
                    print(findings_block)
            return 0
        if args.post_receipt or args.sticky_receipt:
            sticky = args.sticky_receipt
            status = args.receipt_status.upper() if args.receipt_status else (
                "RUNNING" if sticky else None
            )
            receipt = render_receipt(
                pr, pull_request, threads,
                author=args.author,
                resolved_outdated=resolved_outdated,
                resolved_addressed_by_reply=resolved_addressed_by_reply,
                rereview_count=len(rereviews),
                rereview_limit=args.max_rereview_requests,
                status=status,
                sticky=sticky,
            )
            receipt_dry_run = args.dry_run or active_flow is not None
            if sticky:
                post_or_update_sticky_receipt(pr, receipt, dry_run=receipt_dry_run)
            else:
                post_pr_comment(pr, receipt, dry_run=receipt_dry_run)
    except (RuntimeError, loop_state.StateUnreadableError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    # Compute once for both human and machine fetch output. The advisory is a
    # pre-fix ordering guard, so JSON automation must receive it too.
    fetch_clusters = cluster_findings.cluster(
        [thread for thread in threads if isinstance(thread, dict)],
        root=repo_root_for_pr(pull_request),
    )
    clustering_advisory = metrics.format_degenerate_clustering_advisory(fetch_clusters)

    # Delta collapse baseline (#95): thread_id → render_fp emitted last cycle.
    # Read fails open to {} (everything renders full — the safe direction).
    try:
        render_baseline = read_render_baseline(pr, args.author)
    except OSError as exc:
        print(f"warning: could not read render baseline: {exc}", file=sys.stderr)
        render_baseline = {}
    current_render_fps: dict[str, str] = {}
    for thread in threads:
        thread_id = thread.get("id")
        if isinstance(thread_id, str):
            jr = judge_results.get(thread_id) if judge_results else None
            current_render_fps[thread_id] = thread_render_fingerprint(thread, jr)

    # Profile blocks ride along with the fetch (#99) so the agent doesn't pay
    # two extra script invocations per cycle for --profile-intro and
    # --planned-verification.
    #
    # They can only describe a profile that already exists. On a first run the
    # decision happens after this fetch, so blocks built here would say "none
    # saved / ad hoc" while the agent goes on to save a profile and run it —
    # the relayed text would contradict the suite actually used (#107). Emit
    # the regenerate notice for that path and keep the standalone flags as the
    # post-decision source. A `skipped` or malformed profile is *not* this
    # case: a decision exists, and its fallback wording is the final answer.
    profile_repo = canonical_repo_full(pull_request, pr)
    try:
        saved_profile = flow_mode.flow_profile(active_flow) or load_profile_for_repo(profile_repo)
    except Exception:  # pragma: no cover - load_profile_for_repo already swallows
        saved_profile = None
    profile_blocks_provisional = saved_profile is None
    if profile_blocks_provisional:
        profile_intro_block = metrics.format_pending_profile_block(
            profile_repo, script=str(Path(__file__).resolve())
        )
        planned_verification_block = ""
    else:
        profile_intro_block = metrics.format_profile_intro_block(saved_profile, profile_repo)
        planned_verification_block = metrics.format_planned_verification_block(saved_profile)

    if args.format == "json":
        # The machine path stays lossless: full threads, annotated with the
        # delta bit. It never commits the baseline — only markdown emission
        # (what the agent actually consumed) moves it.
        threads_payload = []
        for thread in threads:
            copied = dict(thread)
            thread_id = thread.get("id")
            copied["changedSinceLastCycle"] = not (
                isinstance(thread_id, str)
                and render_baseline.get(thread_id) == current_render_fps.get(thread_id)
            )
            threads_payload.append(copied)
        print(
            json.dumps(
                {
                    "pullRequest": pull_request,
                    "threads": threads_payload,
                    "clustering": {
                        "clusterCount": len(fetch_clusters),
                        "maxClusterSize": max(
                            (cluster.count for cluster in fetch_clusters), default=0
                        ),
                        "advisory": clustering_advisory,
                    },
                    "reviewerSelection": reviewer_selection,
                    # The selected vendor's newest review overview (Copilot),
                    # with whether it covers the current head. Corroboration
                    # for a clean PR, never a reason to drop a thread.
                    "reviewerOverview": reviewer_overview,
                    "loopStatus": {
                        # Set only for review-request vendors with zero
                        # actionable threads whose overview cannot confirm
                        # clean (spec §5.3); null means no block from here.
                        "cleanBlockedBy": clean_blocked_by(
                            threads, reviewer_overview,
                            head_review_vendor=head_review_vendor,
                            known_thread_ids=known_finding_ids,
                        ),
                        # Script-owned narration ordinal (#104): copy it into
                        # "session cycle N" lines; never model-compute it.
                        "sessionCycle": _safe_int(
                            read_run_tracking(pr).get("session_cycle")
                        ) or None,
                        "reReviewRequests": len(rereviews),
                        "reReviewLimit": args.max_rereview_requests,
                        "limitReached": _limit_reached,
                        # False when a page the count rests on was full, or
                        # when the loop has no local record of its own
                        # requests: the count above is then a bound, not a
                        # count (review-request vendors).
                        "reReviewCountComplete": review_request_count_complete(
                            pull_request,
                            review_request_vendor=review_request_vendor,
                            loop_request_times=loop_request_times(pr, args.author),
                            counted_requests=len(rereviews),
                            provenance_incomplete=loop_state.cap_count_uncertain(
                                f"{pr.owner}/{pr.repo}", pr.number
                            ),
                            baseline_adopted=loop_state.baseline_adopted(
                                f"{pr.owner}/{pr.repo}", pr.number
                            ),
                        ),
                        "agentLogin": agent_login,
                        "unresolvedOutdatedThreads": len(outdated_unresolved_threads(pull_request, args.author)),
                        "addressedByReplyThreads": len(addressed_by_reply_threads(pull_request, args.author)),
                        "resolvedOutdatedThreads": resolved_outdated,
                        "resolvedAddressedByReplyThreads": resolved_addressed_by_reply,
                        "severityCounts": severity_counts(threads),
                        "pageLimitWarnings": page_warnings,
                        "dryRun": args.dry_run,
                        "actionableThreadFingerprint": thread_fingerprint(threads),
                        "noProgressDetected": no_progress_flag,
                        "judge": judge_status,
                        # The head's checks; `failing` carries a log command
                        # for Actions checks.
                        "ci": ci,
                        # New findings on lines the loop's own fixes changed.
                        "fixInduced": {
                            "count": len(churn["fix_induced"]),
                            "newFindings": churn["new_findings"],
                            "compared": churn["compared"],
                            "churn": churn_detected(
                                fix_induced=len(churn["fix_induced"]),
                                new_findings=churn["new_findings"],
                                session_cycle=read_run_tracking(pr).get("session_cycle"),
                            ),
                        },
                        # New findings this cycle on lines the loop did not
                        # change: the reviewer is still reading the original
                        # diff. null when the heads could not be compared.
                        "lateFindings": late_count,
                    },
                    "judgeResults": judge_results,
                    "humanBlocks": {
                        "profileIntro": profile_intro_block,
                        # Empty (not a fallback string) while provisional, so
                        # automation cannot relay a suite that has not been
                        # chosen yet.
                        "plannedVerification": planned_verification_block,
                        "profileBlocksProvisional": profile_blocks_provisional,
                    },
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        # Script-owned narration ordinal (#104): the agent copies this N into
        # its "session cycle N" lines instead of tracking a counter that
        # drifts across context compaction.
        session_cycle_n = _safe_int(read_run_tracking(pr).get("session_cycle"))
        if session_cycle_n:
            print(
                color_loop_block(
                    f"[loop] session cycle {session_cycle_n}", enabled=color_enabled
                )
            )
        if unconfigured:
            print(color_loop_block(f"[loop] {reviewer_selection['message']}", enabled=color_enabled))
        print(
            render_markdown(
                pull_request,
                threads,
                args.author,
                reviewer_name=(
                    f"{args.reviewer_name} (suggested, not configured)"
                    if unconfigured else args.reviewer_name
                ),
                review_trigger_mention=args.review_trigger_mention,
                judge_results=judge_results,
                baseline=render_baseline,
                full=args.full,
                loop_requests=loop_request_times(pr, args.author),
                agent_login=agent_login,
                push_waits=push_review_wait_times(pr, args.author),
            ),
            end="",
        )
        if reviewer_overview is not None:
            count = reviewer_overview["open_findings"]
            if count is None:
                count_text, coverage = "? open findings", "unparsed"
            else:
                count_text = f"{count} open finding{'' if count == 1 else 's'}"
                coverage = (
                    "covers head" if reviewer_overview["covers_head"]
                    else f"stale: {(reviewer_overview['commit'] or 'comment')[:7]}"
                )
            print(
                color_loop_block(
                    f"[loop] reviewer overview: "
                    f"{reviewer_overview['assessment'] or '(no assessment)'} — "
                    f"{count_text} ({coverage})",
                    enabled=color_enabled,
                )
            )
        blocked = clean_blocked_by(
            threads, reviewer_overview, head_review_vendor=head_review_vendor,
            known_thread_ids=known_finding_ids,
        )
        if blocked:
            print(
                color_loop_block(
                    f"[loop] not clean: {blocked} — "
                    + CLEAN_BLOCKED_HINTS[blocked].format(reviewer=args.reviewer_name),
                    enabled=color_enabled,
                )
            )
        # The clustering warning is an ordering guard, so show it on the
        # initial fetch while the agent is deciding what to fix. Summary-mode
        # output repeats it later as an audit trail.
        print_clustering_blocks(fetch_clusters)
        if judge_status.get("ran") and judge_results:
            print(
                color_loop_block(
                    format_judge_thread_table(
                        threads, judge_results, judge_status.get("phase", "cycle")
                    ),
                    enabled=color_enabled,
                ),
            )
        elif judge_eval_requested(judge_status):
            print(
                color_loop_block(
                    metrics.format_judge_skip(judge_status.get("skip_reason", "")),
                    enabled=color_enabled,
                )
            )
        if no_progress_flag:
            print(
                color_loop_block(
                    "[loop] no_progress: actionable thread set is unchanged since the previous "
                    "cycle — no fix landed. Stop with: "
                    "--record-run --outcome no_progress "
                    "--outcome-reason 'no code change resolved any open thread'",
                    enabled=color_enabled,
                )
            )
        ci_block = metrics.format_ci_block(ci)
        if ci_block:
            print(color_loop_block(ci_block, enabled=color_enabled))
        churn_line = metrics.format_churn_line(
            fix_induced=len(churn["fix_induced"]),
            new_findings=churn["new_findings"],
            session_cycle=session_cycle_n,
        )
        if churn_line:
            print(color_loop_block(churn_line, enabled=color_enabled))
        late_line = metrics.format_late_findings_line(
            late=late_count,
            new_findings=churn["new_findings"],
            session_cycle=session_cycle_n,
        )
        if late_line:
            print(color_loop_block(late_line, enabled=color_enabled))
        print(color_loop_block(profile_intro_block, enabled=color_enabled))
        if planned_verification_block:
            print(color_loop_block(planned_verification_block, enabled=color_enabled))
        # Commit the delta baseline ONLY after the rendered output has been
        # emitted (#95): render → print → flush → persist. Persisting first
        # would collapse threads the agent never saw if this process dies
        # mid-emission. Save failure fails open — next cycle renders full.
        sys.stdout.flush()
        try:
            save_render_baseline(pr, args.author, current_render_fps)
        except OSError as exc:
            print(f"warning: could not save render baseline: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
