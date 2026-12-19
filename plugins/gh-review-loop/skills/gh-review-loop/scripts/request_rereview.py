#!/usr/bin/env python3
"""Request an AI reviewer re-review for a PR: a comment, or a review request.

Comment vendors (Gemini, Codex) read an @mention posted as a PR comment.
Review-request vendors (Copilot) ignore comments and are re-reviewed through
GitHub's requested-reviewers API; GitHub does not deduplicate those requests,
so this script resolves the PR's state first and only posts from ABSENT or
STALE_PENDING (see docs/superpowers/specs/2026-10-07-copilot-reviewer-design.md §3).
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as _dt
import json
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Iterator

import judge
import review_vendors
import reviewer_resolver

import loop_state  # noqa: E402 — sibling module, stdlib-only
import flow_mode  # noqa: E402 — sibling module, stdlib-only


# The vendor the loop may *suggest* (review_vendors.SUGGESTED_VENDOR). Never a
# fallback: with no reviewer named and none persisted the script refuses with
# ``reviewer_not_configured`` instead of pinging a bot nobody chose.
DEFAULT_REVIEWER_MENTION = review_vendors.DEFAULT_VENDOR.mention
DEFAULT_REVIEWER_LOGIN = review_vendors.DEFAULT_VENDOR.login


def build_default_phrase(reviewer_mention: str = DEFAULT_REVIEWER_MENTION) -> str:
    reviewer_mention = reviewer_mention.strip() or DEFAULT_REVIEWER_MENTION
    if not reviewer_mention.startswith("@"):
        reviewer_mention = f"@{reviewer_mention}"
    return f"{reviewer_mention} please review the latest changes."


DEFAULT_PHRASE = review_vendors.DEFAULT_VENDOR.rereview_phrase


def no_safe_trigger_payload(reviewer_login: str) -> dict[str, Any]:
    reviewer = reviewer_login.strip() or "unknown reviewer"
    return {
        "status": "no_safe_trigger",
        "posted": False,
        "reviewer": reviewer,
        "message": (
            f"No safe re-review trigger known for `{reviewer}`; "
            "pass --review-trigger-mention to enable re-review requests."
        ),
    }


def reviewer_not_configured_payload(repo: str, pr: int) -> dict[str, Any]:
    return {
        "status": "reviewer_not_configured",
        "posted": False,
        "repo": repo,
        "pr": pr,
        "message": (
            "No reviewer is configured for this PR, so nothing was posted. Run "
            "fetch_gemini_threads.py --list-reviewers, confirm the reviewer with "
            "the user and persist it with --reviewer, or pass --reviewer-login."
        ),
    }


# A pending review request older than this with no review for the head is
# treated as abandoned and re-requested. Observed Copilot latency on public
# PRs is 4 s to ~8 min (spec §9, LV-5).
STALE_REQUEST_SECONDS = 1200

# The head sha and the pending request, which only GraphQL can answer. REST
# `requested_reviewers` is deliberately not used: it is empty while a Copilot
# request is pending (spec §9, LV-3); only GraphQL `reviewRequests` lists the
# bot. Reviews and review-request events are NOT read here — a single GraphQL
# page silently truncates both on a busy PR, and the two facts the cap and the
# dedupe rest on (the vendor's first completed review, and whether it already
# reviewed this head) must be complete, so they come from the paginated REST
# APIs below.
STATE_QUERY = """
query($owner:String!, $repo:String!, $number:Int!) {
  repository(owner:$owner, name:$repo) {
    pullRequest(number:$number) {
      headRefOid
      reviewRequests(first:50) {
        nodes { requestedReviewer { __typename ... on Bot { login } ... on User { login } } }
      }
    }
  }
}
"""


# What a reviewer that posts its verdict as a PR comment (a CI job running
# Claude Code) has said about the head: when the head reached the PR, and the
# recent comments, which hold both its summaries and the triggers before them.
SUMMARY_STATE_QUERY = """
query($owner:String!, $repo:String!, $number:Int!) {
  repository(owner:$owner, name:$repo) {
    pullRequest(number:$number) {
      headRefOid
      commits(last:1) {
        nodes {
          commit {
            committedDate
            statusCheckRollup {
              state
              contexts(first:50) {
                nodes {
                  __typename
                  ... on CheckRun { startedAt checkSuite { createdAt } }
                  ... on StatusContext { createdAt }
                }
              }
            }
          }
        }
      }
      comments(last:100) {
        nodes { author { login } body createdAt lastEditedAt }
      }
    }
  }
}
"""


class ReviewRequestRejected(RuntimeError):
    """The requested-reviewers POST did not succeed.

    ``reason`` classifies it (spec §6): permission, validation, not_found,
    rate_limited, transient, or uncertain (no HTTP status — the request may
    have landed). ``requested_at`` is the pre-POST timestamp an uncertain
    outcome is reconciled against.
    """

    def __init__(
        self,
        detail: str,
        *,
        reason: str = "uncertain",
        http_status: int | None = None,
        retryable: bool = False,
        requested_at: str | None = None,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        self.reason = reason
        self.http_status = http_status
        self.retryable = retryable
        self.requested_at = requested_at


_HTTP_STATUS_RE = re.compile(r"HTTP (\d{3})")


def classify_gh_failure(stderr: str | None) -> tuple[str, int | None, bool]:
    """(reason, http_status, retryable) for a failed ``gh api`` call.

    No ``HTTP <code>`` in the output means the request may or may not have
    reached GitHub: that is ``uncertain`` and never auto-retried.
    """
    text = stderr or ""
    match = _HTTP_STATUS_RE.search(text)
    if not match:
        return ("uncertain", None, False)
    code = int(match.group(1))
    if code == 429 or (code == 403 and "rate limit" in text.lower()):
        return ("rate_limited", code, True)
    if code in (401, 403):
        return ("permission", code, False)
    if code == 404:
        return ("not_found", code, False)
    if code >= 500:
        return ("transient", code, True)
    return ("validation", code, False)


def utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _parse_iso(value: str) -> _dt.datetime | None:
    try:
        return _dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_dt.timezone.utc)
    except (TypeError, ValueError):
        return None


def already_reviewed_payload(repo: str, pr: int, reviewer: str, head_sha: str) -> dict[str, Any]:
    return {
        "status": "already_reviewed_head",
        "posted": False,
        "repo": repo,
        "pr": pr,
        "reviewer": reviewer,
        "head": head_sha,
        "message": (
            f"`{reviewer}` has already reviewed the current head {head_sha[:7]}; "
            "no new request was posted. Fetch that review instead of waiting."
        ),
    }


def review_pending_payload(repo: str, pr: int, reviewer: str, pending_since: str | None) -> dict[str, Any]:
    since = f" since {pending_since}" if pending_since else ""
    return {
        "status": "review_pending",
        "posted": False,
        "repo": repo,
        "pr": pr,
        "reviewer": reviewer,
        "pending_since": pending_since,
        "message": (
            f"A review by `{reviewer}` is already pending{since}; no new request was "
            "posted (a second request would produce a second review). Wait for it."
        ),
    }


def push_review_pending_payload(repo: str, pr: int, reviewer: str, head: str, pending_since: str) -> dict[str, Any]:
    payload = review_pending_payload(repo, pr, reviewer, pending_since)
    payload["reason"] = "reviews_on_push"
    payload["head"] = head
    payload["message"] = (
        f"`{reviewer}` reviews every push and has not reviewed head {head[:7]} yet; "
        "no request was posted (a ping would start a second review). Wait with "
        f"--wait --after {pending_since}. The wait counts as a re-review cycle."
    )
    return payload


def head_mismatch_payload(repo: str, pr: int, expected_head: str, head: str) -> dict[str, Any]:
    return {
        "status": "head_mismatch",
        "posted": False,
        "repo": repo,
        "pr": pr,
        "expected_head": expected_head,
        "head": head,
        "message": (
            f"The PR head on GitHub is {head[:7]} but --expect-head is {expected_head[:7]}; "
            "the push has not landed yet. Nothing was posted; retry shortly."
        ),
    }


def uncertain_payload(repo: str, pr: int, reviewer: str, exc: ReviewRequestRejected) -> dict[str, Any]:
    """The POST may have landed: report the outcome as unknown, not as unposted.

    ``gh`` losing its connection after GitHub accepted the POST but before
    returning a status leaves no HTTP code, and the timeline reconciliation can
    run before the new event is visible. Saying "nothing was posted" and
    inviting a re-run is how the duplicate review this state machine prevents
    gets created, so the honest answer is unknown plus a delayed state check.
    """
    detail = (exc.detail or "").strip() or "no detail from GitHub"
    settle = f"{REGISTRATION_SETTLE_SECONDS // 60} minutes"
    if exc.reason == "registration_pending":
        message = (
            f"GitHub accepted the review request for `{reviewer}` (HTTP 201), but it is "
            "not on the PR yet. It may still appear, so nothing was recorded as posted. "
            f"Do not request again now: re-run this script after {settle}. It reports "
            "review_pending if the request landed, or not_enabled if it never appeared."
        )
    elif exc.reason == "settling":
        message = (
            f"An earlier review request for `{reviewer}` (at {exc.requested_at}) is not "
            f"confirmed yet and is still inside its {settle} settle time. Nothing was "
            "posted. Re-run this script after that; it settles the earlier request first."
        )
    elif exc.reason == "settle_unreadable":
        message = (
            f"An earlier review request for `{reviewer}` (at {exc.requested_at}) is not "
            f"confirmed, and reading the PR to settle it failed ({detail}). Nothing was "
            "posted. Re-run this script in a minute."
        )
    elif exc.reason == "transient":
        message = (
            f"GitHub answered HTTP {exc.http_status} to the review request for `{reviewer}` "
            f"({detail}). A server error can follow a request GitHub did register, and no "
            "matching request is visible on the timeline yet, so the outcome is unknown. "
            f"It was not retried. Re-run this script after {settle}; it posts a fresh "
            "request only if the earlier one never landed."
        )
    elif exc.reason == "registration_unknown":
        # GitHub answered 201, so the POST landed; what failed is reading back
        # whether the reviewer was added (spec §6.1). Recording it could stamp
        # a request that does not exist; denying it could invite a duplicate.
        message = (
            f"GitHub accepted the review request for `{reviewer}` (HTTP 201) but reading "
            f"the PR's requested reviewers back failed ({detail}), so whether `{reviewer}` "
            "was added is unknown. Nothing was recorded. Do not request again immediately: "
            "re-run this script in a minute — its state check reports review_pending if "
            "the request landed, and posts a fresh request only if GitHub dropped it."
        )
    else:
        message = (
            f"The review request for `{reviewer}` returned no HTTP status ({detail}), "
            "and no matching request was visible on the PR timeline yet, so whether "
            "GitHub accepted it is unknown. Do not request again immediately: the "
            "timeline can lag by seconds. Re-read the PR state in a minute and "
            "request again only if no review request from this agent appears."
        )
    return {
        "status": "review_request_uncertain",
        "posted": None,
        "outcome": "unknown",
        "repo": repo,
        "pr": pr,
        "reviewer": reviewer,
        "reason": exc.reason,
        "http_status": exc.http_status,
        "retryable": exc.retryable,
        "requested_at": exc.requested_at,
        "message": message,
    }


def not_enabled_payload(repo: str, pr: int, reviewer: str, exc: ReviewRequestRejected) -> dict[str, Any]:
    """GitHub answered 201 but added nobody: Copilot code review is not available here.

    Observed on the first live run (spec §6.1): without a plan that includes
    code review, the POST succeeds, `requested_reviewers` stays empty, no
    request is pending and no timeline event is written. Nothing to wait for,
    nothing to count.
    """
    return {
        "status": "review_request_rejected",
        "posted": False,
        "repo": repo,
        "pr": pr,
        "reviewer": reviewer,
        "reason": "not_enabled",
        "http_status": exc.http_status,
        "retryable": False,
        "requested_at": exc.requested_at,
        "message": (
            f"GitHub accepted the review request for `{reviewer}` (HTTP 201) but did not add "
            "it as a reviewer, and no review followed. That is what GitHub does when Copilot "
            f"code review is not available for {repo}: the account needs a Copilot plan that "
            "includes code review (Pro or above), or an organization that enables it for the "
            "repository. Nothing is pending and the cap is unchanged; stop and tell the user."
        ),
    }


def rejected_payload(repo: str, pr: int, reviewer: str, exc: ReviewRequestRejected) -> dict[str, Any]:
    if exc.reason == "uncertain":
        return uncertain_payload(repo, pr, reviewer, exc)
    if exc.reason == "not_enabled":
        return not_enabled_payload(repo, pr, reviewer, exc)
    detail = (exc.detail or "").strip() or "no detail from GitHub"
    hints = {
        "permission": "Check that `gh` is authenticated as a user with write access to the PR.",
        "validation": "Check that this reviewer is enabled for the repository (Copilot code review needs a Pro, Pro+, Max, Business or Enterprise plan).",
        "not_found": "Check the repository and PR number, and that the token can see the repository.",
        "rate_limited": "GitHub rate limit; retry in a few minutes.",
        "transient": "GitHub-side error; retry.",
    }
    return {
        "status": "review_request_rejected",
        "posted": False,
        "repo": repo,
        "pr": pr,
        "reviewer": reviewer,
        "reason": exc.reason,
        "http_status": exc.http_status,
        "retryable": exc.retryable,
        "message": (
            f"GitHub did not accept the review request for `{reviewer}` ({exc.reason}"
            f"{', HTTP ' + str(exc.http_status) if exc.http_status else ''}): {detail}. "
            f"{hints.get(exc.reason, '')} Nothing was posted."
        ).strip(),
    }


def state_path() -> Path:
    return loop_state.state_dir() / "state.json"


def load_state() -> dict[str, Any]:
    path = state_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def state_key_for(state: dict[str, Any], repo: str, pr: int) -> str:
    """The key this PR's state already lives under, whatever its casing.

    GitHub accepts `--repo owner/Repo` for a PR the fetch resolved as
    `owner/repo`, but the shared state key is built from the raw string. A
    case-mismatched write lands in a second entry, so the fetch never sees it
    — the re-review stamp goes missing and the session ordinal sticks (#111
    review). Prefer the existing entry; fall back to the literal key.
    """
    target = f"{repo}#{pr}".casefold()
    for key in state:
        if isinstance(key, str) and key.casefold() == target:
            return key
    return f"{repo}#{pr}"


# How far after the local pre-POST timestamp a timeline event may appear and
# still be the same request. GitHub stamps the event server-side; the gap is
# normally under a second.
REQUEST_MATCH_WINDOW_SECONDS = 180


def loop_request_times(repo: str, pr: int, vendor: review_vendors.ReviewVendor) -> list[str]:
    """When this loop posted a review request for ``vendor`` on this PR.

    The cap bounds what the loop posts, not what the member clicks. Both act
    under the same `gh` login, so the timeline's actor cannot tell them apart —
    three manual Copilot requests would otherwise make a first loop run stop as
    `capped`. These records are written at the moment of posting, so they are
    the loop's own provenance.
    """
    state = load_state()
    return reviewer_resolver.loop_request_times_from_entry(
        state.get(state_key_for(state, repo, pr)), vendor, loop_state.read_request_log(repo, pr)
    )


def record_rereview_posted(
    repo: str,
    pr: int,
    *,
    reviewer: str | None = None,
    requested_at: str | None = None,
    count_cycle: bool = True,
    countable: bool = True,
    request_id: str | None = None,
) -> bool:
    """Stamp the cycle transition this re-review request completes.

    ``count_cycle=False`` records only the request's provenance: used when an
    earlier run's unconfirmed request turns out to have landed, so the cap
    counts it without advancing this run's cycle ordinal.

    The session-cycle ordinal (#104) needs to know that a cycle actually
    pushed and asked for a re-review. Deriving that from the PR's comments was
    unreliable in three separate ways (#111 review): the count is not
    monotonic under ``comments(last:100)`` on busy PRs, it silently includes
    other people's pings whenever the agent login cannot be resolved, and it
    reflects history that outlives ``clear_run_tracking()``. This write is the
    event itself — local, script-owned, exactly once per posted request.

    Fails open: a state write failure must never block the re-review that was
    already posted. The ordinal simply holds instead of drifting.
    """
    logged = True
    marked = False
    if reviewer:
        # The cap's provenance goes to the PR's append-only log, which no
        # state.json writer can overwrite. Outside entry["run"] as well,
        # which run tracking clears: it must outlive a single loop run.
        logged = loop_state.append_request_log(repo, pr, {
            "reviewer": reviewer,
            "at": requested_at or utc_now_iso(),
            # A re-review (cap-countable) or the free first request: known
            # now, so never re-derived later from clock comparisons.
            "countable": countable,
            # The reservation this request was made under, so settling a
            # leftover reservation after a crash never records it twice.
            **({"request_id": request_id} if request_id else {}),
        })
        if not logged:
            # The request was posted but is unrecorded, so the local history
            # is no longer complete. Say so durably, beside the log, so the
            # cap falls back to counting by actor; nothing rewrites that file.
            print("warning: could not record the review request for the cap", file=sys.stderr)
            marked = loop_state.mark_provenance_incomplete(repo, pr)
    stamp_cycle(repo, pr, request_id if count_cycle else None, count=count_cycle)
    # Durable once the log took the record, or the incomplete marker did.
    return logged or marked


def stamp_cycle(repo: str, pr: int, request_id: str | None, *, count: bool = True) -> None:
    """Record the cycle transition a posted re-review completes, once per request.

    Appended to the PR's stamp log beside the provenance log, never to
    state.json: that file is rewritten whole by unlocked writers (a fetch, a
    hook), and one holding a snapshot from before the POST erased the stamp
    right after it was written, so the ordinal never advanced and no replay
    could tell (PR #116 review). The request id rides with the stamp so a
    replay after a crash restores a missing stamp without doubling one that
    landed. ``count=False`` records nothing. Fails open: the ordinal holds
    rather than drifting.
    """
    if not count:
        return
    if request_id and cycle_stamped(repo, pr, request_id):
        return
    record: dict[str, Any] = {"at": utc_now_iso()}
    if request_id:
        record["request_id"] = request_id
    if not loop_state.append_cycle_stamp(repo, pr, record):
        print("warning: could not record the re-review stamp", file=sys.stderr)


def read_cycle_stamps(repo: str, pr: int) -> list[dict[str, Any]]:
    return loop_state.read_cycle_stamps(repo, pr)


def cycle_stamped(repo: str, pr: int, request_id: str) -> bool:
    return any(item.get("request_id") == request_id for item in read_cycle_stamps(repo, pr))


# How long an unconfirmed review request may take to show up on the PR before
# its absence counts as proof that it did not land. The read-back right after
# a POST lasts seconds; GitHub's API lag is not bounded that tightly.
REGISTRATION_SETTLE_SECONDS = 120


def unconfirmed_path(repo: str, pr: int) -> Path:
    """The unconfirmed-request record sits next to the PR's lock file, apart
    from state.json, so a state file that cannot be written does not take
    this guard down with it."""
    return loop_state.unconfirmed_request_path(repo, pr)


def record_unconfirmed_request(
    repo: str, pr: int, *, reviewer: str, at: str | None, kind: str, countable: bool = True,
    request_id: str | None = None, prior: dict[str, Any] | None = None,
    login: str | None = None,
) -> bool:
    """Remember a request whose outcome this run could not confirm; True if saved.

    ``kind`` is ``accepted`` (GitHub answered 201, the read-back did not see
    it yet) or ``maybe`` (5xx or no HTTP status: it may or may not have
    landed). ``countable`` says whether it was a re-review. ``login`` is the
    account that made the POST: settlement attributes timeline events by
    actor, and a later run under another account (``gh auth switch``, a
    different GH_TOKEN) would otherwise call the request somebody else's and
    report it uncertain forever (PR #116 review). The next run settles it
    instead of posting a possible duplicate.
    """
    path = unconfirmed_path(repo, pr)
    record = {
        "reviewer": reviewer, "at": at or utc_now_iso(), "kind": kind, "countable": countable,
        "id": request_id or uuid.uuid4().hex,
        "login": login,
        # Vendor activity already on the PR at reservation time; settling
        # excludes it (see request_landed_since).
        "prior": prior or {"events": [], "reviews": []},
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
        tmp.replace(path)
    except (OSError, ValueError) as exc:
        print(f"warning: could not record the unconfirmed request: {exc}", file=sys.stderr)
        return False
    return True


def read_unconfirmed_request(repo: str, pr: int) -> dict[str, Any] | None:
    """The saved unconfirmed request, None when there is none.

    A record that exists but cannot be read is ``{"unreadable": True}``, not
    None: it describes a request that may have landed, and treating it as
    absent could post a duplicate.
    """
    try:
        marker = json.loads(unconfirmed_path(repo, pr).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"unreadable": True}
    if not isinstance(marker, dict) or not isinstance(marker.get("at"), str):
        return {"unreadable": True}
    return marker


def clear_unconfirmed_request(repo: str, pr: int) -> None:
    try:
        unconfirmed_path(repo, pr).unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        print(f"warning: could not clear the unconfirmed request: {exc}", file=sys.stderr)


def _remembered(payload: dict[str, Any], saved: bool) -> dict[str, Any]:
    """Say whether the unconfirmed request was saved for the next run to settle."""
    payload["remembered"] = saved
    if not saved:
        payload["message"] = (
            f"{payload.get('message', '').rstrip()} Saving a record of this request failed, "
            "so the next run cannot settle it: check the PR for a pending review request "
            "before running this again."
        )
    return payload


def read_persisted_reviewer(repo: str, pr: int) -> dict[str, Any] | None:
    state = load_state()
    entry = state.get(state_key_for(state, repo, pr))
    reviewer = entry.get("reviewer") if isinstance(entry, dict) else None
    if not isinstance(reviewer, dict):
        return None
    login = reviewer.get("login")
    if not isinstance(login, str) or not login:
        return None
    # A login selected with --reviewer-vendor resolves to its vendor only
    # once the stored binding is restored; without it the dispatch below
    # would see an unknown reviewer with no safe trigger.
    reviewer_resolver.bind_from_record(reviewer)
    return reviewer


def resolve_reviewer_login(
    *,
    repo: str,
    pr: int,
    reviewer_login: str | None,
    reviewer_mention: str | None,
) -> str | None:
    """Which reviewer this run is about: explicit login, else the explicit
    mention, else persisted state.

    An explicit mention outranks persisted state, the same precedence
    ``resolve_review_trigger()`` uses. Reading persisted state first made the
    dispatch ignore the override in both directions: persisted Copilot plus
    ``--review-trigger-mention @codex`` requested a Copilot review, and
    persisted Codex plus ``@copilot`` posted a comment Copilot never reads.
    """
    if reviewer_login:
        return reviewer_login
    if reviewer_mention:
        return reviewer_mention.lstrip("@")
    persisted = read_persisted_reviewer(repo, pr)
    if persisted:
        return str(persisted["login"])
    return None


def resolve_review_trigger(
    *,
    repo: str,
    pr: int,
    reviewer_login: str | None,
    reviewer_mention: str | None,
) -> tuple[str | None, str]:
    if reviewer_mention:
        login = reviewer_login or reviewer_mention.lstrip("@")
        return reviewer_mention, login

    persisted = read_persisted_reviewer(repo, pr)
    if persisted:
        login = str(persisted["login"])
        trigger = persisted.get("review_trigger")
        if isinstance(trigger, str) and trigger:
            return trigger, login
        return reviewer_resolver.trigger_for(login), login

    if reviewer_login:
        return reviewer_resolver.trigger_for(reviewer_login), reviewer_login

    # No reviewer: never the suggested vendor's trigger (main() refuses first).
    return None, None


DEFAULT_REREVIEW_LIMIT = 3


_MENTION_RE = re.compile(r"@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?")


def _trigger_re(mention: str) -> re.Pattern[str]:
    """Match the reviewer mention as a whole word, case-insensitively."""
    return re.compile(rf"(?<![\w/-]){re.escape(mention.strip())}(?![\w-])", re.IGNORECASE)


def mention_in(text: str) -> str | None:
    """Extract the @mention from a re-review phrase.

    The cap counts pings to a *reviewer*, so it must match on the mention, not
    on the exact sentence. Two cycles that worded the request differently are
    still two pings, and counting the full phrase would miss the earlier one and
    under-count the cap.
    """
    match = _MENTION_RE.search(text or "")
    return match.group(0) if match else None


def parse_paginated_json(stdout: str | None) -> list[Any] | None:
    """Parse `gh api --paginate` output into one list.

    Without --slurp, gh emits one JSON document per page, concatenated, so a PR
    with more than one page of comments does not parse as a single array.
    Decoding documents in sequence handles both shapes without depending on a
    gh version that has --slurp. Returns None when the output is not a sequence
    of JSON arrays, so the caller can tell "could not count" from "counted zero".
    """
    text = (stdout or "").strip()
    if not text:
        return []
    decoder = json.JSONDecoder()
    items: list[Any] = []
    index = 0
    length = len(text)
    while index < length:
        try:
            document, end = decoder.raw_decode(text, index)
        except json.JSONDecodeError:
            return None
        if not isinstance(document, list):
            return None
        items.extend(document)
        index = end
        while index < length and text[index].isspace():
            index += 1
    return items


def effective_cap(cli_value: int | None) -> int:
    """Resolve the re-review cap: --max-rereview-requests, else saved prefs."""
    if cli_value is not None:
        return cli_value
    try:
        prefs = judge.load_preferences()
    except Exception:  # noqa: BLE001 — a bad prefs file must not lift the cap
        return DEFAULT_REREVIEW_LIMIT
    value = prefs.get("max_rereview_requests", DEFAULT_REREVIEW_LIMIT)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return DEFAULT_REREVIEW_LIMIT
    return value


def gh_login(runner: Any = None) -> str | None:
    """Return the gh-authenticated login, or None if it cannot be resolved."""
    if runner is None:
        runner = subprocess.run
    try:
        result = runner(
            ["gh", "api", "user", "--jq", ".login"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    login = (result.stdout or "").strip()
    return login or None


def count_agent_pings(
    repo: str,
    pr: int,
    trigger: str,
    agent_login: str | None,
    runner: Any = None,
) -> int | None:
    """Count existing re-review pings on the PR authored by ``agent_login``.

    Returns None when the count cannot be established. A ping posted by a human
    never counts: the cap bounds what the agent does, not what you do.
    """
    if not trigger or not agent_login:
        return None
    if runner is None:
        runner = subprocess.run
    owner, repo_name = parse_repo(repo)
    try:
        result = runner(
            ["gh", "api", "--paginate",
             f"repos/{owner}/{repo_name}/issues/{pr}/comments"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    comments = parse_paginated_json(result.stdout)
    if comments is None:
        return None
    pattern = _trigger_re(trigger)
    count = 0
    for comment in comments:
        if not isinstance(comment, dict):
            continue
        if (comment.get("user") or {}).get("login") != agent_login:
            continue
        if pattern.search(comment.get("body") or ""):
            count += 1
    return count


def _gh_json(cmd: list[str], runner: Any) -> Any:
    """Run a gh command and parse its JSON stdout; None on any failure."""
    try:
        result = runner(
            cmd, capture_output=True, text=True, encoding="utf-8",
            errors="replace", check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    if "--paginate" in cmd:
        return parse_paginated_json(result.stdout)
    try:
        return json.loads(result.stdout or "null")
    except json.JSONDecodeError:
        return None


def _review_author(review: Any) -> str | None:
    """The review's author login, from either API shape."""
    if not isinstance(review, dict):
        return None
    author = review.get("user") or review.get("author") or {}
    return author.get("login") if isinstance(author, dict) else None


def _review_commit(review: dict[str, Any]) -> str:
    """The sha the review was submitted against, from either API shape."""
    commit = review.get("commit")
    if isinstance(commit, dict):
        return commit.get("oid") or ""
    return review.get("commit_id") or ""


def _review_submitted_at(review: dict[str, Any]) -> str:
    return review.get("submittedAt") or review.get("submitted_at") or ""


def _all_reviews(repo: str, pr: int, runner: Any) -> list[dict[str, Any]] | None:
    """Every submitted review on the PR, paginated; None when unreadable.

    GraphQL's ``reviews(last:100)`` can omit the vendor's first review (which
    moves the cap's cycle-0 boundary forward, making earlier agent requests
    look free) and its review of the current head (which allows a redundant
    request). The REST list paginates, so neither guarantee depends on a PR
    having fewer than 100 reviews.
    """
    owner, repo_name = parse_repo(repo)
    reviews = _gh_json(
        ["gh", "api", "--paginate", f"repos/{owner}/{repo_name}/pulls/{pr}/reviews"],
        runner,
    )
    if not isinstance(reviews, list):
        return None
    return [review for review in reviews if isinstance(review, dict)]


def _same_review_author(author: str | None, login: str | None) -> bool:
    """Whether a review's author is ``login``, across API spellings.

    REST writes ``claude[bot]`` where GraphQL writes ``claude``; logins are
    case-insensitive.
    """
    def normalized(value: str | None) -> str:
        value = (value or "").strip().lstrip("@")
        if value.endswith("[bot]"):
            value = value[: -len("[bot]")]
        return value.casefold()

    return bool(author) and bool(login) and normalized(author) == normalized(login)


def head_already_reviewed(
    repo: str,
    pr: int,
    vendor: review_vendors.ReviewVendor,
    *,
    login: str | None = None,
    head: str | None = None,
    runner: Any = None,
) -> str | None:
    """The head sha when a standing review by ``login`` already covers it, else None.

    For comment vendors with head-anchored reviews. The match is on the
    selected login, not the vendor: a PR with both hosted Claude reviews and
    a CI job bound as ``github-actions`` must not take a ``claude[bot]`` head
    review as the job's, since the fetch filters by that login and would
    keep reporting ``no_review_for_head`` (PR #121 review). ``login``
    defaults to the vendor's own. A read that fails returns None too:
    without the dedupe the ping is still what it always was, and the hosted
    Claude service drops a request made while it is already reviewing the
    head, so an unreadable state costs at most one extra ping.
    """
    if runner is None:
        runner = subprocess.run
    if head is None:
        head = current_head(repo, pr, runner=runner)
    if not head:
        return None
    reviews = _all_reviews(repo, pr, runner)
    if reviews is None:
        return None
    for review in reviews:
        if not _same_review_author(_review_author(review), login or vendor.login):
            continue
        if review.get("state") in ("PENDING", "DISMISSED"):
            continue
        if review_vendors.review_refusal_kind(review.get("body"), vendor):
            # The reviewer declined: the head was answered, not reviewed. A
            # body with the vendor's overview marker is a review, as the
            # fetch reads it.
            continue
        if _review_commit(review) == head:
            return head
    return None


def read_summary_pull_request(repo: str, pr: int, runner: Any = None) -> dict[str, Any] | None:
    """The PR as ``SUMMARY_STATE_QUERY`` reads it; None when unreadable."""
    if runner is None:
        runner = subprocess.run
    owner, repo_name = parse_repo(repo)
    data = _gh_json(
        ["gh", "api", "graphql", "-f", f"query={SUMMARY_STATE_QUERY}",
         "-F", f"owner={owner}", "-F", f"repo={repo_name}", "-F", f"number={pr}"],
        runner,
    )
    try:
        pull = data["data"]["repository"]["pullRequest"]
    except (KeyError, TypeError):
        return None
    return pull if isinstance(pull, dict) else None


def summary_review_state(
    pull_request: dict[str, Any], vendor: review_vendors.ReviewVendor, *, login: str
) -> dict[str, Any]:
    """What ``login``'s review summaries (PR comments) say about the head.

    ``covers_head``: a finished summary was posted after the head reached the
    PR, the fetch's own coverage rule (``reviewer_resolver.head_arrival``);
    without a push-evidenced arrival time (a check on the head) nothing can
    be shown to cover it. The CI job posts
    comments, never reviews, so the review-based dedupe could not see this.
    ``reviews_on_push``: at least two summaries arrived with no trigger
    comment since the summary before, so the repository reviews every push and
    a ping only starts a second Claude run beside the push review. The
    job's own notes are not triggers,
    and a trigger the action already answered with its own finished reply did
    not prompt the summary after it: without that, a loop that pings from its
    first fix would never see two unasked summaries.
    ``push_reviewed``: the first summary covering the head came unasked, and
    was not the PR's opening review (cycle 0, free): the push was the request.
    ``checks_done``: every check on the head has finished (rollup state
    SUCCESS, FAILURE or ERROR), so a push review not posted by now is not
    coming; no rollup yet, or one still pending, is not done.
    """
    arrived, evidenced = reviewer_resolver.head_arrival(pull_request)
    trigger = _trigger_re(vendor.mention)
    def own(comment: dict[str, Any]) -> bool:
        return _same_review_author((comment.get("author") or {}).get("login"), login)

    def posted_at(comment: dict[str, Any]) -> str:
        # The reviewer's summary is as new as its last edit: a job that keeps
        # one sticky comment rewrites it on every push. Anyone else's comment
        # (a trigger) happened when it was created.
        if own(comment):
            return review_vendors.comment_posted_at(comment)
        return comment.get("createdAt") or ""

    comments = sorted(
        (c for c in (pull_request.get("comments") or {}).get("nodes") or [] if isinstance(c, dict)),
        key=posted_at,
    )
    covers_head, push_reviewed, unprompted, prompted, seen = False, False, 0, False, 0
    for comment in comments:
        body = comment.get("body") or ""
        if own(comment):
            if review_vendors.summary_review_vendor(body, selected=True) is not vendor:
                if not review_vendors.CLAUDE_IN_PROGRESS_RE.search(body):
                    prompted = False
                continue
            # An edited summary held an earlier review before this one: two
            # arrivals in one comment, both unasked when no trigger precedes
            # the edit.
            rewritten = posted_at(comment) != (comment.get("createdAt") or "")
            unprompted += 0 if prompted else (2 if rewritten else 1)
            # Only a push-evidenced arrival can show a summary covers the
            # head: with no check on the head, ``arrived`` is the commit time,
            # and a receipt for the previous head posted between the commit
            # and its push would read as covering it (Codex, PR #123).
            if evidenced and not covers_head and posted_at(comment) >= arrived:
                covers_head = True
                push_reviewed = not prompted and (seen > 0 or rewritten)
            seen += 1
            prompted = False
        elif trigger.search(body):
            prompted = True
    return {
        "head": pull_request.get("headRefOid") or "",
        "arrived_at": arrived,
        "covers_head": covers_head,
        "push_reviewed": push_reviewed,
        "reviews_on_push": unprompted >= 2,
        "checks_done": _head_rollup_state(pull_request) in {"SUCCESS", "FAILURE", "ERROR"},
    }


def _head_rollup_state(pull_request: dict[str, Any]) -> str | None:
    nodes = (pull_request.get("commits") or {}).get("nodes") or []
    for node in reversed(nodes):
        if isinstance(node, dict):
            rollup = (node.get("commit") or {}).get("statusCheckRollup") or {}
            state = rollup.get("state") if isinstance(rollup, dict) else None
            return state if isinstance(state, str) else None
    return None


def push_wait_expired(wait: dict[str, Any], now: str) -> bool:
    """Has a push-review wait outlived the loop's own wait for it?

    The skill waits ``--timeout 1800`` for the review; a retry after that
    finds no review, so the push review is not coming (a job stuck queued, or
    one whose check never reports). An unreadable time is expired: a wait
    that cannot be dated must not hold the loop forever.
    """
    since, current = _parse_iso(wait.get("at") or ""), _parse_iso(now)
    if since is None or current is None:
        return True
    return (current - since).total_seconds() > PUSH_REVIEW_WAIT_SECONDS


# How long a push-review wait holds before the loop may ping instead: the
# skill's own --wait --timeout for that review.
PUSH_REVIEW_WAIT_SECONDS = 1800


def recorded_push_waits(repo: str, pr: int, vendor: review_vendors.ReviewVendor) -> list[dict[str, Any]] | None:
    return reviewer_resolver.push_review_waits(loop_state.read_request_log(repo, pr), vendor)


def record_push_review_wait(repo: str, pr: int, reviewer: str, head: str, at: str) -> None:
    """Record the push review as this cycle's request, once per head.

    Whether the loop waits for it or it had already answered, the push review
    stands where a ping would have been posted, so it closes the cycle and
    counts toward the cap the same way; without it a repository that reviews
    every push would leave the loop uncapped.
    """
    logged = loop_state.append_request_log(repo, pr, {
        "reviewer": reviewer, "at": at, "countable": True, "via": "push", "head": head,
    })
    if not logged:
        print("warning: could not record the push-review wait for the cap", file=sys.stderr)
        loop_state.mark_provenance_incomplete(repo, pr)
    stamp_cycle(repo, pr, None)


def current_head(repo: str, pr: int, runner: Any = None) -> str | None:
    """The PR's head sha on GitHub, or None when it cannot be read.

    One cheap read so `--expect-head` means the same thing on both paths: a
    ping that lands before the push is visible buys a review of the previous
    commit, which the loop then reads as this cycle's verdict.
    """
    if runner is None:
        runner = subprocess.run
    owner, repo_name = parse_repo(repo)
    # Read the PR object, not `--jq .head.sha`: that prints a bare sha, which
    # is not JSON, so the parse would fail and every head read would look
    # unreadable.
    data = _gh_json(["gh", "api", f"repos/{owner}/{repo_name}/pulls/{pr}"], runner)
    if not isinstance(data, dict):
        return None
    head = (data.get("head") or {}).get("sha")
    if isinstance(head, str) and head.strip():
        return head.strip()
    return None


def request_state(
    repo: str,
    pr: int,
    vendor: review_vendors.ReviewVendor,
    runner: Any = None,
    now: _dt.datetime | None = None,
) -> dict[str, Any] | None:
    """Resolve the review-request state machine for ``vendor`` on the PR (spec §3).

    Returns ``{"state", "head", "pending_since", "first_completed_review_at"}``
    with ``state`` one of COMPLETED_HEAD (a submitted vendor review covers the
    head), PENDING (requested, no review for the head yet), STALE_PENDING
    (pending for at least STALE_REQUEST_SECONDS), ABSENT (nothing pending,
    head unreviewed). None when the PR cannot be read.
    """
    if runner is None:
        runner = subprocess.run
    owner, repo_name = parse_repo(repo)
    data = _gh_json(
        ["gh", "api", "graphql", "-f", f"query={STATE_QUERY}",
         "-F", f"owner={owner}", "-F", f"repo={repo_name}", "-F", f"number={pr}"],
        runner,
    )
    try:
        pull = data["data"]["repository"]["pullRequest"]
    except (KeyError, TypeError):
        return None
    if not isinstance(pull, dict):
        return None
    head = pull.get("headRefOid") or ""
    if not head:
        return None

    reviews = _all_reviews(repo, pr, runner)
    raw_events = _timeline_events(repo, pr, runner)
    if reviews is None or raw_events is None:
        # Either read failing leaves the cycle-0 boundary or the head check
        # unknown. Reporting ABSENT on a partial read would post a duplicate
        # request or treat a capped request as free, so refuse instead.
        return None

    vendor_reviews = [
        review for review in reviews
        if review_vendors.vendor_for(_review_author(review)) is vendor
    ]
    # A dismissed review was withdrawn by a maintainer: it neither covers the
    # head nor answers a request (pairing below).
    completed = [review for review in vendor_reviews if review.get("state") != "PENDING"]
    covering = [review for review in completed if review.get("state") != "DISMISSED"]
    # A review that declines to review (Copilot out of quota) answers its
    # request, so it still pairs with it below, but it reviewed nothing: the
    # head stays unreviewed and a new request may be posted once the user has
    # restored the quota.
    completed_head = any(
        _review_commit(review) == head
        and not review_vendors.review_refusal_kind(review.get("body"), vendor)
        for review in covering
    )

    requests = (pull.get("reviewRequests") or {}).get("nodes") or []
    listed = any(
        isinstance(node, dict)
        and review_vendors.vendor_for((node.get("requestedReviewer") or {}).get("login")) is vendor
        for node in requests
    )
    draft = any(review.get("state") == "PENDING" for review in vendor_reviews)

    events = [reviewer_resolver.normalize_request_event(node) for node in raw_events]
    vendor_events = sorted(
        (event for event in events
         if event and review_vendors.vendor_for(event["reviewer_login"]) is vendor),
        key=lambda event: event["created_at"],
    )
    # Only a review that still stands answers a request: a dismissed one was
    # withdrawn by a maintainer, and letting it pair would hand the request
    # to it and leave an older review of the same head as "current"
    # (PR #116 review).
    completed_times = sorted(_review_submitted_at(review) or "" for review in covering)
    # Pair each completed review with the earliest open request before it;
    # what is left unpaired is still waiting. Overlapping requests keep their
    # own ages, and a listed request whose event the timeline does not show
    # yet has an unknown age instead of borrowing an old, answered event's.
    removed_times = [
        removal["created_at"]
        for removal in map(reviewer_resolver.normalize_request_removed_event, raw_events)
        if removal and review_vendors.vendor_for(removal["reviewer_login"]) is vendor
    ]
    unanswered = reviewer_resolver.unanswered_request_times(
        [event["created_at"] for event in vendor_events], completed_times, removed_times
    )
    pending_since = unanswered[-1] if unanswered else None
    now = now or _dt.datetime.now(_dt.timezone.utc)
    since_dt = _parse_iso(pending_since) if pending_since else None
    # Right after Copilot submits, GraphQL can drop the request before the
    # REST reviews read shows the review. A fresh unanswered request event is
    # therefore still pending; only one older than the stale threshold, the
    # kind this script withdraws, reads as absent once it is not listed.
    fresh_unanswered = since_dt is not None and (
        (now - since_dt).total_seconds() < STALE_REQUEST_SECONDS
    )
    pending = listed or draft or fresh_unanswered
    head_reviewed_at = max(
        (_review_submitted_at(review) or "" for review in covering if _review_commit(review) == head),
        default="",
    )
    # An unanswered request newer than the head's review is a later cycle on
    # the same head: wait for it if it is listed, and if it was withdrawn
    # (the stale path, then a failed replacement) the old review still does
    # not stand for the head, so a replacement may be posted (ABSENT).
    # ``>=``: GitHub stamps to the second, and pairing already gave the head
    # review its own request, so an unpaired one in the same second is newer.
    # A listed request with no unpaired event is newer too: GitHub drops a
    # reviewer from the list when it submits, so the head review cannot have
    # answered it; its event has just not reached the timeline yet.
    newer_request = (pending_since is not None and pending_since >= head_reviewed_at) or (
        listed and pending_since is None
    )

    if completed_head and not newer_request:
        state = "COMPLETED_HEAD"
    elif pending:
        state = "PENDING"
        if since_dt is not None:
            if (now - since_dt).total_seconds() >= STALE_REQUEST_SECONDS:
                state = "STALE_PENDING"
    else:
        state = "ABSENT"
    return {
        "state": state,
        "head": head,
        "pending_since": pending_since,
        "first_completed_review_at": reviewer_resolver.first_completed_review_at(reviews, vendor),
        # The vendor activity already on the PR, saved with a reservation so
        # settling never mistakes it for the new request landing.
        "vendor_event_times": [event["created_at"] for event in vendor_events],
        "vendor_review_times": [_review_submitted_at(review) or "" for review in completed],
    }


_SNAPSHOT_UNSET: Any = object()


def timeline_snapshot(repo: str, pr: int, runner: Any = None) -> list[Any] | None:
    """One read of the PR timeline for this run; None when it failed.

    Adoption and the cap count must see the same events: a request that
    surfaces between two reads would be counted (and allow a post) without
    ever being adopted, and the next run's record-matched count would drop
    it (PR #120 review). So main reads once and hands the snapshot to both.
    """
    return _timeline_events(repo, pr, subprocess.run if runner is None else runner)


def _timeline_events(repo: str, pr: int, runner: Any) -> list[Any] | None:
    owner, repo_name = parse_repo(repo)
    events = _gh_json(
        ["gh", "api", "--paginate", f"repos/{owner}/{repo_name}/issues/{pr}/timeline"],
        runner,
    )
    return events if isinstance(events, list) else None


def provenance_incomplete(repo: str, pr: int) -> bool:
    """Was a posted request explicitly left unrecorded? See loop_state."""
    return loop_state.provenance_incomplete(repo, pr)


def baseline_adopted(repo: str, pr: int) -> bool:
    """See ``loop_state.baseline_adopted``: shared so the fetch agrees."""
    return loop_state.baseline_adopted(repo, pr)


def adopt_unlogged_requests(
    repo: str,
    pr: int,
    vendor: review_vendors.ReviewVendor,
    agent_login: str | None,
    first_completed_review_at: str | None,
    runner: Any = None,
    events: Any = _SNAPSHOT_UNSET,
) -> bool:
    """Write the login's historical requests into the provenance log, once.

    With no local record the cap counts every request under the login, an
    upper bound. The first post from this machine would then start a log
    holding only that post, and the next count, which matches events to
    recorded times, would drop the history it had just counted and let the
    PR run past the cap (PR #120 review). So before the first post the
    history is adopted: one ``baseline`` line per counted event, at the
    event's own time, where the matcher finds it on every later run and on
    the fetch side too, written as one batch and closed by a
    ``baseline_complete`` line. A log with baseline lines and no closing
    line is a torn adoption: it is marked incomplete, so every later count
    is unknown rather than a trusted subset. True when nothing needed
    writing or the batch is on disk; False when the timeline could not be
    read, a write failed, or an earlier adoption was torn. Without a login
    and without a record there is history that cannot be attributed, so
    nothing is written and the answer is False: a bypassed post must not
    start a log that hides it (PR #120 review). A history already marked
    incomplete is never adopted into: each retry would append the batch
    again, and clearing the marker later would make the duplicates count.
    ``events`` is the run's one timeline snapshot (``timeline_snapshot``);
    left unset, this reads its own, for callers outside main.
    """
    if runner is None:
        runner = subprocess.run
    if loop_state.provenance_incomplete(repo, pr):
        return False
    if agent_login is None:
        return loop_request_times(repo, pr, vendor) is not None
    logged = loop_state.read_request_log(repo, pr) or []
    started = any(isinstance(item, dict) and item.get("baseline") is True for item in logged)
    closed = any(isinstance(item, dict) and item.get("baseline_complete") is True for item in logged)
    if started and not closed:
        loop_state.mark_provenance_incomplete(repo, pr)
        return False
    if loop_request_times(repo, pr, vendor) is not None:
        return True
    if events is _SNAPSHOT_UNSET:
        events = _timeline_events(repo, pr, runner)
    if events is None:
        return False
    counted = reviewer_resolver.counted_review_requests(
        events,
        agent_login=agent_login,
        vendor=vendor,
        first_completed_review_at=first_completed_review_at,
        loop_request_times=None,
        match_window_seconds=REQUEST_MATCH_WINDOW_SECONDS,
    )
    if not counted:
        return True
    records: list[dict[str, Any]] = [
        {
            "reviewer": vendor.request_login,
            "at": event["created_at"],
            "countable": True,
            "baseline": True,
            "request_id": f"baseline:{event['created_at']}",
        }
        for event in counted
    ]
    records.append({"baseline_complete": True, "adopted": len(counted)})
    return loop_state.append_request_log_batch(repo, pr, records)


def count_agent_review_requests(
    repo: str,
    pr: int,
    vendor: review_vendors.ReviewVendor,
    agent_login: str | None,
    first_completed_review_at: str | None,
    runner: Any = None,
    events: Any = _SNAPSHOT_UNSET,
) -> int | None:
    """Count the agent's review requests for ``vendor`` that consume the cap.

    The REST timeline is the complete record of who clicked or called
    "request review" (paginated, unlike the fetch's GraphQL page). The rule
    itself lives in ``reviewer_resolver.counted_review_requests`` so the fetch
    and this script can never disagree. None when it cannot be established
    (a failed read, no login and no record, or an unlogged post in flight).
    Without a local record the count is an upper bound: see the comment below.

    The recorded provenance matches the loop's own timestamps and needs no
    login; only the actor fallback does. So an unresolvable ``gh api user``
    (credentials that read the repo but not ``/user``) refuses only when
    there is no record to count from (PR #116 review).
    """
    if runner is None:
        runner = subprocess.run
    recorded = loop_request_times(repo, pr, vendor)
    if recorded is None and not agent_login:
        return None
    if events is _SNAPSHOT_UNSET:
        events = _timeline_events(repo, pr, runner)
    if events is None:
        return None
    counted = reviewer_resolver.counted_review_requests(
        events,
        agent_login=agent_login,
        vendor=vendor,
        first_completed_review_at=first_completed_review_at,
        loop_request_times=recorded,
        match_window_seconds=REQUEST_MATCH_WINDOW_SECONDS,
    )
    if provenance_incomplete(repo, pr):
        # A posted request could not be logged. Its event may not have reached
        # the timeline yet, so even zero matching events is not zero used.
        return None
    if recorded is None and counted:
        # No local record, yet requests under this login exist after the
        # vendor's first review: the loop's own from another machine or a
        # cleared state dir, or the member's clicks. Count them all. That is
        # an upper bound, so the worst case is an early `capped` that the
        # member answers by raising the cap; refusing as unknown (the earlier
        # rule) stopped every first run on a second machine, which the live
        # Copilot test hit, and the fetch already reports this same bound.
        # The writer adopts these into the log before its first post
        # (``adopt_unlogged_requests``) so later counts keep them.
        return len(counted)
    if recorded is not None and len(recorded) > len(counted):
        # A countable request is durably logged but its event has not
        # surfaced on the timeline yet. It still consumed the cap, so the
        # record wins over the lagging timeline.
        return len(recorded)
    return len(counted)


class _Multiset:
    """Timestamps saved with a reservation, consumed one occurrence at a time."""

    def __init__(self, values: Any) -> None:
        self._left: dict[str, int] = {}
        for value in values or []:
            if isinstance(value, str):
                self._left[value] = self._left.get(value, 0) + 1

    def take(self, value: str) -> bool:
        """Consume one saved occurrence of ``value``; False when none is left."""
        if self._left.get(value, 0) <= 0:
            return False
        self._left[value] -= 1
        return True


def confirm_posted_after_uncertain(
    repo: str,
    pr: int,
    vendor: review_vendors.ReviewVendor,
    agent_login: str | None,
    requested_at: str | None,
    runner: Any = None,
    prior: dict[str, Any] | None = None,
) -> bool:
    """After an uncertain POST, did the agent's request land on the timeline?

    ``prior`` is the activity snapshot saved with the reservation: an event
    already on the PR before the POST, even in the same second, is not it.

    ``>=`` on the timestamp: GitHub stamps to the second, so a request that
    landed within the same second as the local pre-POST time still counts.
    """
    if not agent_login or not requested_at:
        return False
    if runner is None:
        runner = subprocess.run
    events = _timeline_events(repo, pr, runner)
    if events is None:
        return False
    old_events = _Multiset((prior or {}).get("events") or [])
    for raw in events:
        event = reviewer_resolver.normalize_request_event(raw)
        if event is None:
            continue
        if review_vendors.vendor_for(event["reviewer_login"]) is not vendor:
            continue
        if old_events.take(event["created_at"]):
            continue
        if reviewer_resolver.same_login(event["actor_login"], agent_login) and event["created_at"] >= requested_at:
            return True
    return False


def request_landed_since(
    repo: str,
    pr: int,
    vendor: review_vendors.ReviewVendor,
    agent_login: str | None,
    since: str,
    runner: Any = None,
    prior: dict[str, Any] | None = None,
) -> bool | None:
    """Did a request posted at ``since`` ever land? None when the reads fail.

    ``prior`` is the vendor activity already on the PR when the request was
    reserved (``events``/``reviews`` timestamps). The skew allowance reaches
    back before ``since``, so that activity is excluded by identity.

    Evidence is a request event for ``vendor`` by this agent at or after
    ``since``, or a submitted ``vendor`` review at or after it on any commit
    (the head may have moved on since).
    """
    if not agent_login:
        # Without the actor, a teammate's manual request is indistinguishable
        # from the loop's; attributing it would charge a free request to the cap.
        return None
    if runner is None:
        runner = subprocess.run
    events = _timeline_events(repo, pr, runner)
    if events is None:
        return None
    # ``since`` is the local clock; event and review times are GitHub's.
    since = reviewer_resolver.shift_iso(since, -reviewer_resolver.PROVENANCE_SKEW_SECONDS)
    prior = prior if isinstance(prior, dict) else {}
    # One prior occurrence hides one current occurrence of the same
    # second-precision timestamp, never all of them: a new event in the same
    # second as a saved one is still new.
    old_events = _Multiset(prior.get("events") or [])
    old_reviews = _Multiset(prior.get("reviews") or [])
    someone_else_asked = False
    for raw in events:
        event = reviewer_resolver.normalize_request_event(raw)
        if event is None or review_vendors.vendor_for(event["reviewer_login"]) is not vendor:
            continue
        if event["created_at"] < since or old_events.take(event["created_at"]):
            continue
        if reviewer_resolver.same_login(event["actor_login"], agent_login):
            return True
        someone_else_asked = True
    reviews = _all_reviews(repo, pr, runner)
    if reviews is None:
        return None
    for review in reviews:
        if review_vendors.vendor_for(_review_author(review)) is not vendor:
            continue
        submitted = _review_submitted_at(review) or ""
        if old_reviews.take(submitted):
            continue
        if review.get("state") != "PENDING" and submitted >= since:
            # A review with no request event of ours is evidence only when no
            # one else asked meanwhile; otherwise it may answer their request.
            return None if someone_else_asked else True
    return False


def request_registered(
    repo: str,
    pr: int,
    vendor: review_vendors.ReviewVendor,
    requested_at: str | None,
    runner: Any = None,
    attempts: int = 3,
    sleep: Any = None,
) -> bool | None:
    """After a 201, is ``vendor`` actually a requested reviewer on the PR?

    GitHub answers 201 and adds nobody when Copilot code review is not
    available for the repository (spec §6.1, first live run), and REST
    ``requested_reviewers`` is empty for Copilot either way (LV-3), so the
    only proof is GraphQL ``reviewRequests`` listing the vendor — or the
    review itself already sitting on the head, submitted at or after the
    request. Read back up to ``attempts`` times a second apart. None when the
    reads fail (unknown), never a guess. False means only "not seen within
    this window"; the caller treats it as unconfirmed, not as dropped.
    """
    if runner is None:
        runner = subprocess.run
    if sleep is None:
        sleep = time.sleep
    owner, repo_name = parse_repo(repo)
    for attempt in range(max(1, attempts)):
        if attempt:
            sleep(1)
        data = _gh_json(
            ["gh", "api", "graphql", "-f", f"query={STATE_QUERY}",
             "-F", f"owner={owner}", "-F", f"repo={repo_name}", "-F", f"number={pr}"],
            runner,
        )
        try:
            pull = data["data"]["repository"]["pullRequest"]
        except (KeyError, TypeError):
            return None
        if not isinstance(pull, dict):
            return None
        requests = (pull.get("reviewRequests") or {}).get("nodes") or []
        if any(
            isinstance(node, dict)
            and review_vendors.vendor_for((node.get("requestedReviewer") or {}).get("login")) is vendor
            for node in requests
        ):
            return True
        head = pull.get("headRefOid") or ""
        reviews = _all_reviews(repo, pr, runner)
        if reviews is None:
            return None
        for review in reviews:
            if review_vendors.vendor_for(_review_author(review)) is not vendor:
                continue
            if review.get("state") == "PENDING" or _review_commit(review) != head:
                continue
            if requested_at and (_review_submitted_at(review) or "") >= requested_at:
                return True
    return False


def capped_payload(
    repo: str, pr: int, used: int, cap: int, *, upper_bound: bool = False
) -> dict[str, Any]:
    """``upper_bound``: the count rests on the timeline alone (no local
    provenance), so it includes every request under this login, manual
    clicks included. Said in the payload so the member knows raising the
    cap is the honest answer, not a bypass."""
    basis = (
        " This count has no local record behind it and includes every request "
        "made under this login, manual clicks included, so it may overstate "
        "the loop's own use."
        if upper_bound else ""
    )
    return {
        "status": "capped",
        "posted": False,
        "repo": repo,
        "pr": pr,
        "rereviews_used": used,
        "rereview_limit": cap,
        "count_is_upper_bound": upper_bound,
        "message": (
            f"Re-review cap reached: {used} of {cap} requests already posted by "
            f"this agent on this PR.{basis} Raise max_rereview_requests or pass "
            "--max-rereview-requests to continue."
        ),
    }


def state_unreadable_payload(repo: str, pr: int, reviewer: str) -> dict[str, Any]:
    """The PR's request state could not be read, so nothing was posted.

    Deliberately offers no `--no-cap-check` advice: that flag is consulted
    after this point, so the suggested retry takes the same path and still
    posts nothing. The dedupe reads are not the cap; they are what keeps a
    second request off a head that already has a review.
    """
    return {
        "status": "uncountable_state",
        "posted": False,
        "repo": repo,
        "pr": pr,
        "reviewer": reviewer,
        "message": (
            f"The review state of {repo}#{pr} could not be read (the PR, review or "
            "timeline query failed), so a request for `" + reviewer + "` would be "
            "neither deduplicated nor counted. Nothing was posted. Check `gh auth "
            "status` and network access, then retry."
        ),
    }


def uncountable_count_payload(repo: str, pr: int, cap: int) -> dict[str, Any]:
    return {
        "status": "uncountable_count",
        "posted": False,
        "repo": repo,
        "pr": pr,
        "rereview_limit": cap,
        "message": (
            "Cannot count prior re-review requests on this PR (gh login "
            "unresolved, or the comments query failed), so the cap of "
            f"{cap} cannot be enforced. Nothing was posted. Check `gh auth "
            "status` and retry, or pass --no-cap-check to bypass the cap."
        ),
    }


def parse_repo(value: str) -> tuple[str, str]:
    """Validate and split an ``OWNER/REPO`` value."""
    if not isinstance(value, str):
        raise ValueError("--repo must be a string")
    if value.strip() != value or value.count("/") != 1:
        raise ValueError("--repo must be in OWNER/REPO format")
    owner, repo = value.split("/", 1)
    if not owner or not repo or any(ch.isspace() for ch in value):
        raise ValueError("--repo must be in OWNER/REPO format")
    return owner, repo


def positive_pr(value: str) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError("--pr must be a positive integer") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError("--pr must be a positive integer")
    return parsed


def post_rereview(
    repo: str,
    pr: int,
    phrase: str,
    runner: Any = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Post the top-level PR comment and return the normalized result payload.

    With ``dry_run`` set, validate the arguments and report the exact comment
    body that would be posted without calling ``gh``. This is the only write
    the loop makes to someone else's PR, so it needs a preview like every
    other write in the skill.
    """
    if runner is None:
        runner = subprocess.run
    owner, repo_name = parse_repo(repo)
    if not isinstance(pr, int) or pr <= 0:
        raise ValueError("--pr must be a positive integer")

    if dry_run:
        return {
            "status": "dry_run",
            "created_at": None,
            "repo": repo,
            "pr": pr,
            "phrase": phrase,
            "dry_run": True,
            "posted": False,
        }

    cmd = [
        "gh",
        "api",
        f"repos/{owner}/{repo_name}/issues/{pr}/comments",
        "--method",
        "POST",
        "--raw-field",
        f"body={phrase}",
    ]
    try:
        result = runner(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"could not run gh api: {exc}") from exc

    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        suffix = f": {detail}" if detail else ""
        raise RuntimeError(f"gh api failed{suffix}")

    try:
        response = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError("gh api returned invalid JSON") from exc
    if not isinstance(response, dict):
        raise RuntimeError("gh api returned non-object JSON")

    created_at = response.get("created_at")
    if not isinstance(created_at, str) or not created_at:
        raise RuntimeError("gh api response missing created_at")

    return {
        "status": "posted",
        "created_at": created_at,
        "repo": repo,
        "pr": pr,
        "phrase": phrase,
        "posted": True,
    }


def request_review(
    repo: str,
    pr: int,
    request_login: str,
    runner: Any = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Add ``request_login`` as a requested reviewer and return the result payload.

    This is how review_request vendors (Copilot) are asked for another look:
    the same call for the first request and every re-request. ``created_at``
    is local UTC taken just before the POST (the response is the PR object
    and carries no event timestamp); it is narration and the reconciliation
    anchor for an uncertain outcome, never what the waiter keys on.
    """
    if runner is None:
        runner = subprocess.run
    owner, repo_name = parse_repo(repo)
    if not isinstance(pr, int) or pr <= 0:
        raise ValueError("--pr must be a positive integer")
    if not request_login:
        raise ValueError("review_request vendor has no request login")

    if dry_run:
        return {
            "status": "dry_run",
            "created_at": None,
            "repo": repo,
            "pr": pr,
            "kind": "review_request",
            "reviewer": request_login,
            "dry_run": True,
            "posted": False,
        }

    requested_at = utc_now_iso()
    cmd = [
        "gh",
        "api",
        f"repos/{owner}/{repo_name}/pulls/{pr}/requested_reviewers",
        "--method",
        "POST",
        "--raw-field",
        f"reviewers[]={request_login}",
    ]
    try:
        result = runner(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ReviewRequestRejected(
            f"could not run gh api: {exc}", reason="uncertain", requested_at=requested_at
        ) from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        reason, http_status, retryable = classify_gh_failure(detail)
        raise ReviewRequestRejected(
            detail or "gh api failed",
            reason=reason,
            http_status=http_status,
            retryable=retryable,
            requested_at=requested_at,
        )
    return {
        "status": "posted",
        "created_at": requested_at,
        "repo": repo,
        "pr": pr,
        "kind": "review_request",
        "reviewer": request_login,
        "posted": True,
    }


def cancel_review_request(
    repo: str,
    pr: int,
    request_login: str,
    runner: Any = None,
) -> bool:
    """Withdraw an open review request for ``request_login``; True on success.

    A request that has been pending past ``STALE_REQUEST_SECONDS`` is probably
    abandoned, but age cannot prove it: GraphQL still lists it, and GitHub does
    not dedupe, so posting a second request while the first is live produces
    two reviews (spec §3, LV-4). Replacing it means withdrawing it first. Never
    raises — the caller must be able to refuse to post when this fails.
    """
    if runner is None:
        runner = subprocess.run
    owner, repo_name = parse_repo(repo)
    if not request_login:
        return False
    cmd = [
        "gh",
        "api",
        f"repos/{owner}/{repo_name}/pulls/{pr}/requested_reviewers",
        "--method",
        "DELETE",
        "--raw-field",
        f"reviewers[]={request_login}",
    ]
    try:
        result = runner(cmd, capture_output=True, text=True, encoding="utf-8",
                        errors="replace", check=False)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def stale_not_replaced_payload(repo: str, pr: int, reviewer: str, pending_since: str | None) -> dict[str, Any]:
    since = f" since {pending_since}" if pending_since else ""
    return {
        "status": "stale_request_not_replaced",
        "posted": False,
        "repo": repo,
        "pr": pr,
        "reviewer": reviewer,
        "pending_since": pending_since,
        "message": (
            f"A review request for `{reviewer}` has been pending{since} and could not "
            "be withdrawn, so no second request was posted (two live requests produce "
            "two reviews). Wait for the pending review, or remove the reviewer on the "
            "PR and run this again."
        ),
    }


# How long a run waits for another run's state-check/POST on the same PR.
LOCK_WAIT_SECONDS = 30


def lock_path(repo: str, pr: int) -> Path:
    """One lock file per PR. GitHub owner and repo names are case-insensitive,
    so `Acme/Widget` and `acme/widget` must map to the same file even on a
    case-sensitive filesystem."""
    return loop_state.pr_scoped_path(repo, pr, "locks", ".lock")


@contextlib.contextmanager
def pr_request_lock(repo: str, pr: int) -> Iterator[bool | None]:
    """Serialize the state-check/count/POST sequence per PR on this machine.

    GitHub does not dedupe review requests, so two loops that both read
    ABSENT (or the same remaining cap) would both POST and get two reviews.
    Yields True when the lock is held, False when another run kept it past
    ``LOCK_WAIT_SECONDS``, and None when no lock can be established (no
    flock/msvcrt, unwritable state dir). The caller posts only on True: an
    unserialized run is exactly the duplicate this lock exists to prevent.
    Runs on other machines are not covered; the pending-state dedupe and the
    unconfirmed-request record are the guard there. The lock itself is
    ``loop_state.file_lock``, shared with the state.json writers.
    """
    try:
        path = lock_path(repo, pr)
    except (OSError, ValueError):
        yield None
        return
    with loop_state.file_lock(path, LOCK_WAIT_SECONDS) as held:
        yield held


def unconfirmed_unreadable_payload(repo: str, pr: int, reviewer: str) -> dict[str, Any]:
    path = unconfirmed_path(repo, pr)
    return {
        "status": "unconfirmed_unreadable",
        "posted": False,
        "repo": repo,
        "pr": pr,
        "reviewer": reviewer,
        "path": str(path),
        "message": (
            f"The record of an earlier, unconfirmed review request on {repo}#{pr} cannot "
            f"be read ({path}). That request may have landed, so nothing was posted. "
            "Check the PR for a pending or completed review request, then delete that "
            "file and run this again."
        ),
    }


def baseline_unwritable_payload(repo: str, pr: int, reviewer: str) -> dict[str, Any]:
    """The login's earlier requests could not be adopted into the provenance
    log (timeline unreadable or the log unwritable), so nothing was posted:
    the first post would otherwise hide that history from the next count."""
    return {
        "status": "state_unwritable",
        "posted": False,
        "repo": repo,
        "pr": pr,
        "reviewer": reviewer,
        "message": (
            f"Could not record the earlier review requests found on {repo}#{pr} "
            "under this login into the local provenance log, so nothing was "
            "posted: a first post without that record would hide them from "
            "the next cap count. Check `gh auth status` and the state directory "
            "(GGRL_STATE_DIR), then run this again."
        ),
    }


def state_unwritable_payload(repo: str, pr: int, reviewer: str) -> dict[str, Any]:
    return {
        "status": "state_unwritable",
        "posted": False,
        "repo": repo,
        "pr": pr,
        "reviewer": reviewer,
        "message": (
            f"Could not save a reservation for the review request on {repo}#{pr}, so "
            "nothing was posted: a request that is not recorded first can push the "
            "loop past its re-review cap. Fix the state directory (GGRL_STATE_DIR) "
            "and run this again."
        ),
    }


def lock_unavailable_payload(repo: str, pr: int, reviewer: str) -> dict[str, Any]:
    return {
        "status": "lock_unavailable",
        "posted": False,
        "repo": repo,
        "pr": pr,
        "reviewer": reviewer,
        "message": (
            f"Could not take the per-PR request lock for {repo}#{pr} (state directory "
            "not writable, or no file locking on this platform), so nothing was posted: "
            "without it two runs could post duplicate review requests. Fix the state "
            "directory (GGRL_STATE_DIR) and run this again."
        ),
    }


def request_in_progress_payload(repo: str, pr: int, reviewer: str) -> dict[str, Any]:
    return {
        "status": "request_in_progress",
        "posted": False,
        "repo": repo,
        "pr": pr,
        "reviewer": reviewer,
        "message": (
            f"Another run is requesting a review from `{reviewer}` on {repo}#{pr} "
            f"right now (lock held past {LOCK_WAIT_SECONDS}s). Nothing was posted. "
            "Let that run finish, then check the PR before requesting again."
        ),
    }


def _note_withdrawal(payload: dict[str, Any]) -> dict[str, Any]:
    """Mark a refusal that followed a successful withdrawal of a stale request."""
    payload["withdrew_stale_request"] = True
    payload["message"] = (
        f"{payload.get('message', '').rstrip()} The stale pending request was "
        "withdrawn before this attempt, so nothing is pending now. Running this "
        "again requests a fresh review."
    ).strip()
    return payload


def _emit(payload: dict[str, Any], *, json_output: bool) -> None:
    if json_output:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"[loop] {payload['message']}")


def _record_settled_request(repo: str, pr: int, reviewer: str, marker: dict[str, Any]) -> None:
    """Record a reservation's request as landed, once, then release it.

    A crash after the log append but before the reservation was cleared
    leaves both; the reservation id in the log makes the replay a no-op.
    The reservation is released only once the record is durable.
    """
    request_id = marker.get("id")
    logged = loop_state.read_request_log(repo, pr) or []
    countable = marker.get("countable") is not False
    if request_id and any(item.get("request_id") == request_id for item in logged):
        # The append happened; the cycle stamp after it may not have. It is
        # idempotent per request id, so restoring it here cannot double one.
        if countable and not cycle_stamped(repo, pr, request_id):
            stamp_cycle(repo, pr, request_id)
        clear_unconfirmed_request(repo, pr)
        return
    if record_rereview_posted(
        repo, pr, reviewer=marker.get("reviewer") or reviewer,
        requested_at=marker["at"], count_cycle=countable, countable=countable,
        request_id=request_id,
    ):
        clear_unconfirmed_request(repo, pr)


def _settle_unconfirmed_request(
    args: argparse.Namespace, vendor: review_vendors.ReviewVendor, marker: dict[str, Any]
) -> dict[str, Any] | None:
    """Settle an earlier unconfirmed request while the PR shows none pending.

    Returns a payload to emit (and post nothing), or None to continue with a
    normal request. Inside the settle time: refuse. Past it: if the request
    landed, record its provenance and continue; if it never appeared, a 201
    is the definite not_enabled signal, and a 5xx/no-status one simply did not
    land, so a fresh request is safe.
    """
    reviewer = vendor.request_login
    at = marker["at"]
    sent = _parse_iso(at)
    now = _parse_iso(utc_now_iso())
    if sent is None or now is None or (now - sent).total_seconds() < REGISTRATION_SETTLE_SECONDS:
        return uncertain_payload(
            args.repo, args.pr, reviewer,
            ReviewRequestRejected("earlier request not settled", reason="settling", requested_at=at),
        )
    landed = request_landed_since(
        args.repo, args.pr, vendor, marker.get("login") or gh_login(), at, prior=marker.get("prior")
    )
    if landed is None:
        return uncertain_payload(
            args.repo, args.pr, reviewer,
            ReviewRequestRejected(
                "could not read the PR to settle the earlier request",
                reason="settle_unreadable", requested_at=at,
            ),
        )
    if landed:
        _record_settled_request(args.repo, args.pr, reviewer, marker)
        return None
    clear_unconfirmed_request(args.repo, args.pr)
    if marker.get("kind") == "accepted":
        return rejected_payload(
            args.repo, args.pr, reviewer,
            ReviewRequestRejected(
                "GitHub returned 201 but the reviewer was never added",
                reason="not_enabled", http_status=201, retryable=False, requested_at=at,
            ),
        )
    return None


def run_review_request(args: argparse.Namespace, vendor: review_vendors.ReviewVendor) -> int:
    """The review_request path (spec §3), serialized per PR (see ``pr_request_lock``)."""
    with pr_request_lock(args.repo, args.pr) as held:
        if held is None:
            _emit(
                lock_unavailable_payload(args.repo, args.pr, vendor.request_login),
                json_output=args.json_output,
            )
            return 0
        if not held:
            _emit(
                request_in_progress_payload(args.repo, args.pr, vendor.request_login),
                json_output=args.json_output,
            )
            return 0
        return _run_review_request_locked(args, vendor)


def _run_review_request_locked(args: argparse.Namespace, vendor: review_vendors.ReviewVendor) -> int:
    """Resolve state, dedupe, cap, POST, stamp — called with the PR lock held."""
    reviewer = vendor.request_login
    json_output = args.json_output
    if args.phrase is not None or args.reviewer_mention:
        print(
            f"warning: {vendor.display_name} is re-reviewed through a review "
            "request, not a comment; ignoring --phrase/--review-trigger-mention.",
            file=sys.stderr,
        )
    state = request_state(args.repo, args.pr, vendor)
    if state is None:
        _emit(state_unreadable_payload(args.repo, args.pr, reviewer), json_output=json_output)
        return 0
    marker = read_unconfirmed_request(args.repo, args.pr)
    if marker is not None and marker.get("unreadable"):
        _emit(unconfirmed_unreadable_payload(args.repo, args.pr, reviewer), json_output=json_output)
        return 0
    if marker is not None and state["state"] != "ABSENT" and not args.dry_run:
        # A request is listed or the head is reviewed, so the state machine
        # below sees it. The marker is forgotten only once its provenance is
        # visible (then recorded for the cap): GraphQL can list the request
        # before the timeline shows it, and a not-yet-visible request is not
        # an absent one. Otherwise it waits for the settle logic.
        landed = request_landed_since(
            args.repo, args.pr, vendor, marker.get("login") or gh_login(), marker["at"],
            prior=marker.get("prior"),
        )
        if landed is None:
            # Unknown (no login to attribute by, or an unreadable read) is not
            # "did not land": going on would withdraw a stale request that may
            # be this reservation's own, replace the marker and never count
            # the accepted re-review (PR #116 review). Keep the marker; stop.
            _emit(uncertain_payload(
                args.repo, args.pr, reviewer,
                ReviewRequestRejected(
                    "could not tell whether the earlier request is the pending one",
                    reason="unattributable", requested_at=marker["at"],
                ),
            ), json_output=json_output)
            return 0
        if landed:
            _record_settled_request(args.repo, args.pr, reviewer, marker)
    elif marker is not None and not args.dry_run:
        settled = _settle_unconfirmed_request(args, vendor, marker)
        if settled is not None:
            _emit(settled, json_output=json_output)
            return 0
        # Settling took reads and time; the earlier request may have become
        # visible meanwhile. Never post on the snapshot taken before it.
        state = request_state(args.repo, args.pr, vendor)
        if state is None:
            _emit(state_unreadable_payload(args.repo, args.pr, reviewer), json_output=json_output)
            return 0
    if args.expect_head and args.expect_head != state["head"]:
        _emit(head_mismatch_payload(args.repo, args.pr, args.expect_head, state["head"]), json_output=json_output)
        return 0
    if state["state"] == "COMPLETED_HEAD":
        _emit(already_reviewed_payload(args.repo, args.pr, reviewer, state["head"]), json_output=json_output)
        return 0
    if state["state"] == "PENDING":
        _emit(review_pending_payload(args.repo, args.pr, reviewer, state["pending_since"]), json_output=json_output)
        return 0
    # Cycle 0 is free, so it is not gated on the cap — nor on the reads the cap
    # needs. With no completed vendor review there is nothing to count: zero
    # would mean "no first review", not "no re-reviews", and a cap of 0 or an
    # unresolvable `gh api user` would block the very first request.
    first = state["first_completed_review_at"]
    login = gh_login() if first else None
    adopting = bool(first) and not args.dry_run and not provenance_incomplete(args.repo, args.pr)
    counting = bool(first) and not args.no_cap_check
    # One timeline read serves both adoption and the count, so they cannot
    # disagree about which requests exist (PR #120 review).
    events = timeline_snapshot(args.repo, args.pr) if (adopting or counting) else None
    # History under this login with no local record is adopted into the log
    # before anything is counted or posted, so the first post from this
    # machine cannot hide it from the next count (PR #120 review). Outside
    # the cap check on purpose: `--no-cap-check` skips enforcing this
    # request, not keeping the record the next one is counted against; when
    # adoption fails under it, the history is marked incomplete so later
    # counts are unknown rather than a trusted subset. A dry run posts
    # nothing, so it writes nothing either and previews from the bound. An
    # already-incomplete history is left alone: the count below is unknown.
    if adopting and not adopt_unlogged_requests(
        args.repo, args.pr, vendor, login, first, events=events
    ):
        if args.no_cap_check:
            loop_state.mark_provenance_incomplete(args.repo, args.pr)
        elif login is None:
            # Nothing to attribute the history to: the existing answer.
            cap = effective_cap(args.max_rereview_requests)
            _emit(uncountable_count_payload(args.repo, args.pr, cap), json_output=json_output)
            return 0
        else:
            _emit(baseline_unwritable_payload(args.repo, args.pr, reviewer), json_output=json_output)
            return 0
    if counting:
        cap = effective_cap(args.max_rereview_requests)
        used = count_agent_review_requests(args.repo, args.pr, vendor, login, first, events=events)
        if used is None:
            _emit(uncountable_count_payload(args.repo, args.pr, cap), json_output=json_output)
            return 0
        if used >= cap:
            _emit(
                capped_payload(
                    args.repo, args.pr, used, cap,
                    # Adopted history, or (a dry run adopts nothing) a count
                    # taken straight from the timeline with no record at all.
                    upper_bound=(
                        baseline_adopted(args.repo, args.pr)
                        or loop_request_times(args.repo, args.pr, vendor) is None
                    ),
                ),
                json_output=json_output,
            )
            return 0
    # The open request is withdrawn only once the cap has cleared, so a cap
    # refusal never leaves the PR with nothing pending. A dry run withdraws
    # nothing. If the replacement POST then fails, a retryable failure gets
    # one more POST (it re-creates the request); a definite failure is
    # reported as a withdrawal, never as "the old request is still there".
    # A re-review once the vendor has completed a review; before that it is
    # the free first request. Stored with every record of this request.
    countable = bool(state["first_completed_review_at"])
    # Write-ahead reservation: once GitHub accepts the POST the request
    # exists, so its record must already be on disk. A crash before the log
    # append leaves this reservation, and the next run settles it. Taken
    # before any withdrawal, so a failed reservation leaves the PR untouched.
    request_id = uuid.uuid4().hex
    prior = {
        "events": list(state.get("vendor_event_times") or []),
        "reviews": list(state.get("vendor_review_times") or []),
    }
    # The account making the POST, kept with the reservation so a later run
    # under another account can still attribute the request.
    posting_login = gh_login()
    if not args.dry_run and not record_unconfirmed_request(
        args.repo, args.pr, reviewer=reviewer, at=utc_now_iso(), kind="maybe", countable=countable,
        request_id=request_id, prior=prior, login=posting_login,
    ):
        _emit(state_unwritable_payload(args.repo, args.pr, reviewer), json_output=json_output)
        return 0
    withdrew = False
    if state["state"] == "STALE_PENDING" and not args.dry_run:
        if not cancel_review_request(args.repo, args.pr, reviewer):
            clear_unconfirmed_request(args.repo, args.pr)
            _emit(
                stale_not_replaced_payload(args.repo, args.pr, reviewer, state["pending_since"]),
                json_output=json_output,
            )
            return 0
        withdrew = True
    try:
        payload = request_review(args.repo, args.pr, reviewer, dry_run=args.dry_run)
    except ReviewRequestRejected as exc:
        # A 5xx is not a clean refusal: GitHub can register the request and
        # still fail the response, and it does not dedupe. Never replay it;
        # reconcile it like a missing status (PR #116 review).
        maybe_landed = exc.reason in ("uncertain", "transient")
        if maybe_landed and confirm_posted_after_uncertain(
            args.repo, args.pr, vendor, posting_login, exc.requested_at, prior=prior
        ):
            payload = {
                "status": "posted",
                "created_at": exc.requested_at,
                "repo": args.repo,
                "pr": args.pr,
                "kind": "review_request",
                "reviewer": reviewer,
                "posted": True,
                "confirmed_after_uncertain": True,
                # The timeline event is the registration.
                "registered": True,
            }
        else:
            if maybe_landed:
                saved = record_unconfirmed_request(
                    args.repo, args.pr, reviewer=reviewer, at=exc.requested_at,
                    kind="maybe", countable=countable, request_id=request_id, prior=prior,
                    login=posting_login,
                )
                refused = _remembered(uncertain_payload(args.repo, args.pr, reviewer, exc), saved)
            else:
                clear_unconfirmed_request(args.repo, args.pr)
                refused = rejected_payload(args.repo, args.pr, reviewer, exc)
            if withdrew:
                refused = _note_withdrawal(refused)
            _emit(refused, json_output=json_output)
            return 0
    except ValueError as exc:
        if not args.dry_run:
            clear_unconfirmed_request(args.repo, args.pr)
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not payload.get("dry_run") and "registered" not in payload:
        # A 201 is not proof: without Copilot code review GitHub accepts the
        # request and adds nobody (spec §6.1). Confirm before stamping, so a
        # dropped request neither consumes the cap nor starts a wait.
        registered = request_registered(args.repo, args.pr, vendor, payload.get("created_at"))
        if registered is False:
            # Not seen within the read-back window is not proof it was dropped:
            # remember it and let the next run settle it (not_enabled only once
            # the settle time has passed with nothing on the PR).
            saved = record_unconfirmed_request(
                args.repo, args.pr, reviewer=reviewer, at=payload.get("created_at"),
                kind="accepted", countable=countable, request_id=request_id, prior=prior,
                login=posting_login,
            )
            unseen = uncertain_payload(
                args.repo, args.pr, reviewer,
                ReviewRequestRejected(
                    "GitHub returned 201 but the reviewer is not on the PR yet",
                    reason="registration_pending", http_status=201, retryable=False,
                    requested_at=payload.get("created_at"),
                ),
            )
            _emit(_remembered(unseen, saved), json_output=json_output)
            return 0
        if registered is None:
            saved = record_unconfirmed_request(
                args.repo, args.pr, reviewer=reviewer, at=payload.get("created_at"),
                kind="accepted", countable=countable, request_id=request_id, prior=prior,
                login=posting_login,
            )
            # The read-back failed: unknown, not posted and not rejected. It is
            # not recorded as posted; the next run settles it.
            _emit(
                _remembered(uncertain_payload(
                    args.repo, args.pr, reviewer,
                    ReviewRequestRejected(
                        "the requested-reviewers read-back failed",
                        reason="registration_unknown", http_status=201, retryable=False,
                        requested_at=payload.get("created_at"),
                    ),
                ), saved),
                json_output=json_output,
            )
            return 0
        payload["registered"] = True
    payload["state"] = state["state"]
    payload["replaced_stale_request"] = state["state"] == "STALE_PENDING"
    if payload.get("dry_run"):
        payload["would_post"] = True
    elif record_rereview_posted(
            args.repo, args.pr, reviewer=reviewer, requested_at=payload.get("created_at"),
            count_cycle=countable, countable=countable, request_id=request_id,
        ):
            # The record (or the incomplete flag) is durable; the reservation
            # has done its job. Otherwise it stays as the only record.
            clear_unconfirmed_request(args.repo, args.pr)
    if json_output:
        print(json.dumps(payload, indent=2, sort_keys=True))
    elif payload.get("dry_run"):
        print(
            f"[loop] dry run — would request a review from {reviewer} on "
            f"{args.repo}#{args.pr} (state {state['state']})"
        )
    else:
        print(f"[loop] {vendor.display_name} review requested at {payload['created_at']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Request an AI reviewer re-review by posting a PR comment or a review request."
    )
    parser.add_argument("--repo", required=True, help="GitHub repository in OWNER/REPO format.")
    parser.add_argument("--pr", required=True, type=positive_pr, help="Positive PR number.")
    parser.add_argument(
        "--phrase",
        default=None,
        help=(
            "Review request phrase. Default: the selected reviewer's own phrase "
            "(e.g. '@claude review')."
        ),
    )
    parser.add_argument(
        "--reviewer-mention",
        "--review-trigger-mention",
        dest="reviewer_mention",
        default=None,
        help=(
            "Reviewer mention used when --phrase is omitted. Default: the "
            "persisted reviewer's; with none persisted nothing is posted."
        ),
    )
    parser.add_argument(
        "--reviewer-login",
        default=None,
        help="Reviewer login used in controlled stop messages.",
    )
    parser.add_argument(
        "--reviewer-vendor",
        default=None,
        help=(
            "Treat --reviewer-login as this known vendor (e.g. claude) when the "
            "login is not the vendor's own, such as a CI job posting Claude's "
            "review as github-actions[bot]. A persisted selection carries this."
        ),
    )
    parser.add_argument(
        "--max-rereview-requests",
        type=int,
        default=None,
        help=(
            "Cap on re-review requests this agent may post on one PR. "
            "Defaults to max_rereview_requests from preferences, else 3."
        ),
    )
    parser.add_argument(
        "--ignore-stand-down",
        action="store_true",
        help=(
            "Post even though this worktree stands down for a calling flow and the "
            "PR has no flow block. Only when the person explicitly asked."
        ),
    )
    parser.add_argument(
        "--no-cap-check",
        action="store_true",
        help="Skip the cap check. Only for callers that enforce the cap themselves.",
    )
    parser.add_argument(
        "--expect-head",
        default=None,
        help=(
            "The commit sha the PR head must be at (your pushed HEAD). A mismatch "
            "means the push has not landed; nothing is posted. Honored on both the "
            "review-request and the comment path."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the comment that would be posted without posting it.",
    )
    parser.add_argument(
        "--no-safe-trigger",
        action="store_true",
        help="Do not post; emit a controlled no_safe_trigger result instead.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Print JSON only on stdout.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return code

    try:
        parse_repo(args.repo)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    # A calling flow owns the PR: with no flow block for it, a stand-down
    # means this request is an auto-start the flow did not ask for. With one,
    # the cap the flow handed over applies unless the caller passed its own.
    flow = flow_mode.load_flow(args.repo, args.pr)
    if flow is None and not args.ignore_stand_down:
        stand_down = flow_mode.stand_down_reason()
        if stand_down:
            _emit(
                flow_mode.stand_down_payload(stand_down, repo=args.repo, pr=args.pr),
                json_output=args.json_output,
            )
            return 0
    if args.max_rereview_requests is None:
        args.max_rereview_requests = flow_mode.flow_cap(flow)
    args.never_ping = flow_mode.never_ping(flow)
    if args.reviewer_vendor:
        if not args.reviewer_login:
            print("error: --reviewer-vendor needs --reviewer-login.", file=sys.stderr)
            return 2
        try:
            review_vendors.bind_login(args.reviewer_login, args.reviewer_vendor)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    if args.no_safe_trigger:
        reviewer_login = args.reviewer_login or (
            args.reviewer_mention.lstrip("@") if args.reviewer_mention else "unknown reviewer"
        )
        payload = no_safe_trigger_payload(reviewer_login)
        if args.json_output:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(f"[loop] {payload['message']}")
        return 0

    # Review-request vendors (Copilot) never get a comment; resolve the vendor
    # from the login before the comment path's no-safe-trigger logic runs.
    reviewer_login = resolve_reviewer_login(
        repo=args.repo,
        pr=args.pr,
        reviewer_login=args.reviewer_login,
        reviewer_mention=args.reviewer_mention,
    )
    if reviewer_login is None and args.phrase is None:
        # Nothing named and nothing persisted. The loop has no default
        # reviewer; pinging the suggested one tagged Codex on PRs Claude was
        # reviewing.
        _emit(reviewer_not_configured_payload(args.repo, args.pr), json_output=args.json_output)
        return 0
    vendor = review_vendors.vendor_for(reviewer_login)
    if vendor is not None and vendor.trigger_kind == "review_request":
        return run_review_request(args, vendor)

    # The comment path honors --expect-head too: the ping is what buys the
    # review, so it must not be posted against a head GitHub has not seen yet.
    head: str | None = None
    if args.expect_head:
        head = current_head(args.repo, args.pr)
        if head is None:
            _emit(state_unreadable_payload(args.repo, args.pr, reviewer_login or "the reviewer"),
                  json_output=args.json_output)
            return 0
        if head != args.expect_head:
            _emit(head_mismatch_payload(args.repo, args.pr, args.expect_head, head),
                  json_output=args.json_output)
            return 0

    # A comment vendor whose reviews name their commit (Claude) may already
    # have reviewed this head on its own — a repository set to review every
    # push answers before the loop asks. Pinging again would buy a second,
    # redundant review, so the comment is skipped and the loop fetches.
    if vendor is not None and vendor.head_reviews and not args.dry_run:
        reviewed_head = head_already_reviewed(
            args.repo, args.pr, vendor, login=reviewer_login, head=head
        )
        if reviewed_head:
            _emit(already_reviewed_payload(args.repo, args.pr, reviewer_login or vendor.login, reviewed_head),
                  json_output=args.json_output)
            return 0

    # A vendor whose verdict can be a PR comment (a CI job running Claude
    # Code) never submits a review the check above could see. Its summaries
    # answer the same question, and tell whether the repository reviews every
    # push, in which case the loop waits for that review instead of pinging.
    # Either way the push review is the cycle's request and is recorded once
    # per head. A torn local log leaves earlier waits uncountable: ping, as
    # before.
    push_waits: list[dict[str, Any]] | None = None
    push_wait: dict[str, Any] | None = None
    if vendor is not None and vendor.summary_comments and not args.dry_run:
        push_waits = recorded_push_waits(args.repo, args.pr, vendor)
        pull = read_summary_pull_request(args.repo, args.pr)
        summary = summary_review_state(pull, vendor, login=reviewer_login or vendor.login) if pull else None
        if summary and summary["head"] and (head is None or summary["head"] == head):
            reviewer = reviewer_login or vendor.login
            earlier = [w for w in push_waits or [] if w.get("head") == summary["head"]]
            if summary["covers_head"]:
                if summary["push_reviewed"] and push_waits is not None and not earlier:
                    record_push_review_wait(args.repo, args.pr, reviewer, summary["head"], utc_now_iso())
                _emit(already_reviewed_payload(args.repo, args.pr, reviewer, summary["head"]),
                      json_output=args.json_output)
                return 0
            reviews_on_push = summary["reviews_on_push"] or getattr(args, "never_ping", False)
            if reviews_on_push and summary["arrived_at"] and push_waits is not None:
                # The first request for a head always waits: right after a push
                # the job's check may not exist yet. A retry waits only while
                # the head's checks run and the wait is younger than the
                # loop's own wait for it; otherwise nothing is coming: ping.
                if not earlier:
                    push_wait = summary
                elif not summary["checks_done"] and not push_wait_expired(earlier[-1], utc_now_iso()):
                    # Already waiting on this head, and already counted.
                    _emit(push_review_pending_payload(
                        args.repo, args.pr, reviewer, summary["head"], summary["arrived_at"],
                    ), json_output=args.json_output)
                    return 0

    try:
        trigger = None
        if args.phrase is not None:
            phrase = args.phrase
            trigger = args.reviewer_mention
        else:
            trigger, reviewer_login = resolve_review_trigger(
                repo=args.repo,
                pr=args.pr,
                reviewer_login=args.reviewer_login,
                reviewer_mention=args.reviewer_mention,
            )
            if trigger is None:
                payload = no_safe_trigger_payload(reviewer_login)
                if args.json_output:
                    print(json.dumps(payload, indent=2, sort_keys=True))
                else:
                    print(f"[loop] {payload['message']}")
                return 0
            # Known vendors accept an exact phrase (Codex matches "@codex
            # review" literally); everything else gets the generic sentence.
            phrase = (
                reviewer_resolver.phrase_for(reviewer_login)
                or reviewer_resolver.phrase_for(trigger)
                or build_default_phrase(trigger)
            )
        # The cap is the loop's only guarantee that it cannot spam a PR, so it
        # is enforced here at the write itself rather than trusted to a caller.
        if not args.no_cap_check:
            cap = effective_cap(args.max_rereview_requests)
            # Count by mention, never by the full sentence: a ping worded
            # differently in an earlier cycle is still a ping.
            countable = trigger or mention_in(phrase)
            if countable is None:
                # No mention to count by. Refuse rather than post uncounted:
                # an uncountable write is an uncapped write.
                payload = {
                    "status": "uncountable_trigger",
                    "posted": False,
                    "repo": args.repo,
                    "pr": args.pr,
                    "message": (
                        "Cannot count prior re-review requests: --phrase contains "
                        "no @mention to match on. Pass --reviewer-mention so the "
                        "cap can be enforced, or --no-cap-check to bypass it."
                    ),
                }
                if args.json_output:
                    print(json.dumps(payload, indent=2, sort_keys=True))
                else:
                    print(f"[loop] {payload['message']}")
                return 0
            used = count_agent_pings(args.repo, args.pr, countable, gh_login())
            if used is not None and push_waits:
                used += len(push_waits)
            if used is None:
                # The count could not be established (gh login unresolved, the
                # comments query failed, or its output was unparseable). Posting
                # anyway would make the cap advisory exactly when it matters, so
                # refuse for the same reason as an uncountable trigger.
                payload = uncountable_count_payload(args.repo, args.pr, cap)
                if args.json_output:
                    print(json.dumps(payload, indent=2, sort_keys=True))
                else:
                    print(f"[loop] {payload['message']}")
                return 0
            if used >= cap:
                payload = capped_payload(args.repo, args.pr, used, cap)
                if args.json_output:
                    print(json.dumps(payload, indent=2, sort_keys=True))
                else:
                    print(f"[loop] {payload['message']}")
                return 0
        if push_wait is not None:
            reviewer = reviewer_login or vendor.login
            record_push_review_wait(args.repo, args.pr, reviewer, push_wait["head"], utc_now_iso())
            _emit(push_review_pending_payload(
                args.repo, args.pr, reviewer, push_wait["head"], push_wait["arrived_at"],
            ), json_output=args.json_output)
            return 0
        if getattr(args, "never_ping", False):
            # The flow said the reviewer reviews every push; a mention would
            # start whatever job the repository binds to it. Hand back instead.
            _emit(flow_mode.ping_disabled_payload(
                args.repo, args.pr, reviewer_login or "the reviewer", head,
            ), json_output=args.json_output)
            return 0
        payload = post_rereview(args.repo, args.pr, phrase, dry_run=args.dry_run)
        # A dry run posts nothing, so it closes no cycle.
        if payload.get("posted") is not False and not payload.get("dry_run"):
            record_rereview_posted(args.repo, args.pr)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.json_output:
        print(json.dumps(payload, indent=2, sort_keys=True))
    elif payload.get("dry_run"):
        print(f"[loop] dry run — would post to {payload['repo']}#{payload['pr']}: {payload['phrase']}")
    else:
        print(f"[loop] Re-review requested at {payload['created_at']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
