"""Known-reviewer vendor records shared by discovery, fetch, and re-review.

Reviewer discovery works for any bot, but the loop can only drive a reviewer
end-to-end when it knows how to ping it. This registry holds that per-vendor
knowledge: the display name, the mention, the exact re-review phrase the vendor
accepts, and whether it reviews a new PR on its own.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class ReviewVendor:
    login: str
    display_name: str
    mention: str
    rereview_phrase: str
    auto_reviews: bool
    # Set when a vendor's *free or individual* tier no longer performs reviews
    # while a paid or enterprise tier still does. Such a vendor stays fully
    # selectable and fully supported; it is only disqualified from being the
    # default, because a default applies to every user and most users are on
    # the tier that no longer works.
    consumer_tier_retired: bool = False
    tier_note: str = ""
    # How the loop asks this vendor for another look. "comment" vendors read
    # an @mention posted as a PR comment (``rereview_phrase``). A
    # "review_request" vendor ignores comments and is re-reviewed through
    # GitHub's requested-reviewers API using ``request_login``.
    trigger_kind: str = "comment"
    request_login: str = ""
    # The vendor's reviews are submitted against a specific head commit
    # (``commit.oid`` on every review) and its review body is an overview the
    # fetch can read. The loop then calls a PR clean only once a review covers
    # the current head (``loopStatus.cleanBlockedBy``), and the re-review
    # request is skipped when the head is already reviewed.
    head_reviews: bool = False
    # The vendor's verdict can arrive as a top-level PR comment rather than a
    # review: a "no issues found" note, or a whole review summary posted by a
    # CI job. The waiter and the clean gate then read those comments too.
    summary_comments: bool = False


# Google shut down the *consumer* Gemini Code Assist GitHub app on 2026-07-17;
# new consumer installs were blocked from 2026-06-18. The enterprise app is
# unaffected and still posts reviews, so Gemini remains a fully supported
# reviewer here. It is only disqualified as the *default*, since a new user on
# the consumer tier can no longer install the app at all.
# https://developers.google.com/gemini-code-assist/docs/deprecations/consumer-code-review
GEMINI = ReviewVendor(
    login="gemini-code-assist",
    display_name="Gemini Code Assist",
    mention="@gemini-code-assist",
    rereview_phrase="@gemini-code-assist please review the latest changes.",
    auto_reviews=True,
    consumer_tier_retired=True,
    tier_note=(
        "Gemini Code Assist reviews on GitHub now require the enterprise app. "
        "The consumer app was shut down on 2026-07-17. If you are on the "
        "enterprise app this works normally; if not, pick another reviewer."
    ),
)

# Codex answers to ``@codex``; its GraphQL author login is the connector app.
# It only reviews when pinged, so the loop must post the trigger itself for
# cycle 0 instead of waiting for a review that never arrives.
CODEX = ReviewVendor(
    login="chatgpt-codex-connector",
    display_name="Codex",
    mention="@codex",
    rereview_phrase="@codex review",
    auto_reviews=False,
    # A clean verdict is a top-level comment ("Codex Review: Didn't find any
    # major issues", marked ``<!-- codex-review-receipt:v1 -->``), not a
    # review: without this the waiter never saw it and timed out (PR #123,
    # live, 2026-11-06).
    summary_comments=True,
)

# Copilot does not react to an @copilot comment. It reviews when it is added
# as a requested reviewer — the same REST call for the first request and every
# re-request (GitHub changelog 2026-10-02; behaviour confirmed on public PRs,
# see docs/superpowers/specs/evidence/2026-10-10-copilot-live-scan.txt). Its
# login differs by API: GraphQL ``copilot-pull-request-reviewer``, REST reviews
# ``copilot-pull-request-reviewer[bot]``, REST timeline ``Copilot``. GitHub
# does not dedupe requests server-side (two requests on one head produce two
# reviews), so request_rereview.py enforces head/pending dedupe before posting.
COPILOT = ReviewVendor(
    login="copilot-pull-request-reviewer",
    display_name="Copilot",
    mention="@copilot",
    rereview_phrase="",
    auto_reviews=False,
    trigger_kind="review_request",
    request_login="copilot-pull-request-reviewer[bot]",
    head_reviews=True,
)

# Claude Code reviews reach a PR through the Claude GitHub App, whose GraphQL
# login is ``claude`` (REST: ``claude[bot]``), from three surfaces that the
# loop treats as one vendor (docs/superpowers/specs/2026-10-21-claude-reviewer-design.md):
# the hosted Code Review service (inline 🔴/🟡/🟣 findings, a review per head
# commit with a ``<!-- bhrv:… -->`` summary), the claude-code-action
# ``/code-review --comment`` workflow (inline comments, or one "No issues found"
# PR comment), and custom CI workflows that post a review summary as a PR
# comment — sometimes as ``github-actions[bot]``; ``bind_login`` covers those.
# ``@claude review`` is the hosted service's exact comment command and also
# trips the action's default ``@claude`` trigger phrase. Whether a review runs
# unprompted is a per-repository setting the loop cannot read (once, every
# push, or manual), so the loop pings first, as it does for Codex; the hosted
# service does not start a second review while one is running on the head.
CLAUDE = ReviewVendor(
    login="claude",
    display_name="Claude Code",
    mention="@claude",
    rereview_phrase="@claude review",
    auto_reviews=False,
    head_reviews=True,
    summary_comments=True,
)

KNOWN_VENDORS = {vendor.login: vendor for vendor in (GEMINI, CODEX, COPILOT, CLAUDE)}

# The loop has no default reviewer: with nothing configured it asks rather than
# assumes. This is the reviewer it may *offer*. It is a ping-first vendor so
# that accepting the offer starts a review immediately, where offering an
# auto-reviewing vendor would only start a wait.
SUGGESTED_VENDOR = CODEX

# Back-compat alias for callers that still import the old name.
DEFAULT_VENDOR = SUGGESTED_VENDOR


def is_consumer_tier_retired(name: str | None) -> bool:
    """True when the vendor still reviews, but only on a paid or enterprise tier.

    This is a defaulting signal, not a support signal. Such a vendor works
    exactly as well as any other for the users who have it.
    """
    vendor = vendor_for(name)
    return bool(vendor and vendor.consumer_tier_retired)


def tier_note_for(name: str | None) -> str:
    """Return the vendor's tier caveat, or "" when it has none."""
    vendor = vendor_for(name)
    return vendor.tier_note if vendor else ""

# Callers hold either the account login (`chatgpt-codex-connector`) or the
# handle it answers to (`@codex`); both name the same vendor.
_ALIASES = {vendor.mention.lstrip("@").lower(): vendor for vendor in KNOWN_VENDORS.values()}
_ALIASES.update({login.lower(): vendor for login, vendor in KNOWN_VENDORS.items()})
# Names people use for the product rather than the account.
_ALIASES.update({"claude-code": CLAUDE, "claude-code-review": CLAUDE, "claude code": CLAUDE})

# Logins bound to a vendor for this process only (``bind_login``): a CI job
# that runs Claude Code posts as ``github-actions[bot]``, and the loop must
# filter that login while using Claude's trigger and formats. Kept apart from
# the static aliases so ``canonical_login`` can keep the bound login as-is.
_BOUND: dict[str, ReviewVendor] = {}


def _normalize(name: str) -> str:
    name = name.strip().lstrip("@")
    if name.endswith("[bot]"):
        name = name[: -len("[bot]")]
    return name.lower()


def vendor_for(name: str | None) -> ReviewVendor | None:
    """Return the vendor record for a reviewer login or mention, else None.

    GitHub renders bot logins with a ``[bot]`` suffix in some APIs and without
    it in GraphQL's ``author.login``; both spellings resolve to one vendor.
    """
    if not isinstance(name, str):
        return None
    key = _normalize(name)
    return _BOUND.get(key) or _ALIASES.get(key)


def bind_login(login: str, vendor: ReviewVendor | str) -> ReviewVendor:
    """Treat ``login`` as ``vendor`` for this process.

    The login keeps its own spelling everywhere authors are compared (reviews,
    threads, comments); only the vendor knowledge — trigger, formats, clean
    gate — is borrowed. Binding a login the registry already knows under
    another vendor is refused, so ``--reviewer-vendor`` cannot silently turn
    Codex threads into Claude ones. Returns the vendor.
    """
    resolved = vendor if isinstance(vendor, ReviewVendor) else vendor_for(vendor)
    if resolved is None:
        raise ValueError(f"unknown reviewer vendor: {vendor!r}")
    key = _normalize(login)
    if not key:
        raise ValueError("a bound login must not be empty")
    static = _ALIASES.get(key)
    if static is not None and static is not resolved:
        raise ValueError(
            f"{login!r} is {static.display_name}'s own login and cannot be bound to "
            f"{resolved.display_name}"
        )
    if static is None:
        # The vendor's own login needs no binding.
        _BOUND[key] = resolved
    return resolved


def bound_login(name: str | None) -> str | None:
    """``name`` as GraphQL spells it when it is a bound login, else None.

    The ``[bot]`` suffix REST adds is dropped, as review and thread filters
    compare against GraphQL's ``author.login``.
    """
    if not isinstance(name, str):
        return None
    key = _normalize(name)
    if key not in _BOUND:
        return None
    spelled = name.strip().lstrip("@")
    if spelled.endswith("[bot]"):
        spelled = spelled[: -len("[bot]")]
    return spelled


def unbind_all() -> None:
    """Forget every ``bind_login`` (tests)."""
    _BOUND.clear()


# How a finished Claude Code review announces itself in a top-level PR
# comment, across the surfaces listed on ``CLAUDE``. Live and documented
# markers only: the hosted service's review id and check-run markers, the
# claude-code-action code-review skill's clean note, the hosted "no issues"
# note, and the ``<!-- review:complete -->`` trailer custom review skills end
# with. The patterns identify a *review*, so the action's own
# "Claude Code is working…" tracking comment is deliberately not one.
CLAUDE_SUMMARY_SIGNAL_RE = re.compile(
    r"<!--\s*bhrv:|<!--\s*bughunter|<!--\s*review:complete\s*-->"
    # A marker a CI job stamps on its own summary
    # (``<!-- claude-schema-review-summary -->``).
    r"|<!--\s*claude[\w-]*review[\w-]*\s*-->"
    r"|Checked for bugs and CLAUDE\.md compliance"
    r"|Code review found no issues",
    re.IGNORECASE,
)
# The verdict line a review skill ends on when it writes no marker: a count of
# findings per grade, critical before warning, with or without bold around the
# numbers or the words ("**0 Critical, 1 Warning, 2 Suggestions** — Comment",
# "**0** Critical | **3** Warnings"). Two grades in that order on one line is
# a review's tally, not a sentence that happens to mention a warning.
SUMMARY_TALLY_LINE_RE = re.compile(
    r"\b\d+[*_`]*[ \t]+[*_`]*criticals?\b[^\n]{0,40}?\b\d+[*_`]*[ \t]+[*_`]*warnings?\b",
    re.IGNORECASE,
)
# A comment the action posts while it is still running: never a verdict.
CLAUDE_IN_PROGRESS_RE = re.compile(r"Claude Code is working", re.IGNORECASE)
# Codex's review receipt: the top-level comment it posts when a requested
# review found nothing to flag inline (live, PR #123, 2026-11-06).
CODEX_SUMMARY_SIGNAL_RE = re.compile(r"<!--\s*codex-review-receipt:", re.IGNORECASE)


# A clean pass with no marker and no tally: the summary's opening line says
# so ("No issues found. …", "**Code Review Complete**: ✅ No issues found").
# Any bot can open a comment that way, so this identifies a review only for a
# login already selected as the reviewer, never for discovery.
SUMMARY_CLEAN_OPENING_RE = re.compile(r"\A\s*[^\n]{0,60}\bno issues found\b", re.IGNORECASE)


def summary_review_vendor(body: str | None, *, selected: bool = False) -> ReviewVendor | None:
    """The vendor whose finished review summary ``body`` is, else None.

    ``selected`` says the comment's author is already the chosen reviewer:
    its comments are then also read by their opening line
    (``SUMMARY_CLEAN_OPENING_RE``), which is too common a phrase to name a
    reviewer by.
    """
    if not isinstance(body, str) or CLAUDE_IN_PROGRESS_RE.search(body):
        return None
    if CLAUDE_SUMMARY_SIGNAL_RE.search(body) or SUMMARY_TALLY_LINE_RE.search(body):
        return CLAUDE
    if selected and not CODEX_SUMMARY_SIGNAL_RE.search(body) and SUMMARY_CLEAN_OPENING_RE.search(body):
        return CLAUDE
    if CODEX_SUMMARY_SIGNAL_RE.search(body):
        return CODEX
    return None


# A reviewer can decline outright — quota exhausted, service withdrawn. The
# patterns are deliberately narrow so a review that merely discusses rate
# limiting is not mistaken for a refusal. The two kinds differ in what the
# user can do about it: a quota cap is recoverable (upgrade the account or add
# credits, then ask again), a withdrawn service is not.
REFUSAL_QUOTA = "quota_exhausted"
REFUSAL_WITHDRAWN = "withdrawn"

REVIEWER_REFUSAL_RES = (
    (REFUSAL_QUOTA, re.compile(r"reached your\b.{0,60}\blimits?\b", re.IGNORECASE | re.DOTALL)),
    (REFUSAL_QUOTA, re.compile(r"usage limits?\b.{0,40}\bcode review", re.IGNORECASE | re.DOTALL)),
    # Copilot answers a request it has no quota for with a review, not a
    # comment: "Copilot was unable to review this pull request because the
    # user who requested the review has insufficient remaining quota."
    (
        REFUSAL_QUOTA,
        re.compile(
            r"\bwas unable to review this pull request\b.{0,200}"
            r"\b(?:quota|usage limits?|premium requests?)\b",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (REFUSAL_WITHDRAWN, re.compile(r"\bhas been sunset\b", re.IGNORECASE)),
    (
        REFUSAL_WITHDRAWN,
        re.compile(r"review\w*\b.{0,40}\bno longer (available|supported)\b", re.IGNORECASE | re.DOTALL),
    ),
)


# Codex keeps one sticky "Codex Review Summary" comment per PR and rewrites
# it on every review. Its first line is machine-readable (live, 2026-11-30):
# <!-- codex-review-state:v1 {"code_review":{"commit_sha":"…","status":
# "completed","has_any_findings":false,"has_unresolved_findings":false},…} -->
# A review opened by the PR itself that finds nothing leaves only this
# comment and a thumbs-up: no review, no receipt.
CODEX_REVIEW_STATE_RE = re.compile(
    r"<!--\s*codex-review-state:v\d+\s+(\{.*?\})\s*-->", re.DOTALL
)


def codex_review_state(body: str | None) -> dict | None:
    """Codex's own state for its code review, read from its sticky summary.

    ``{"status", "commit", "has_findings", "has_unresolved_findings"}``:
    ``status`` as Codex writes it (``running``, ``completed``), ``commit``
    the reviewed SHA or "", the two flags True/False or None while unknown.
    None when ``body`` carries no readable state.
    """
    if not isinstance(body, str):
        return None
    match = CODEX_REVIEW_STATE_RE.search(body)
    if match is None:
        return None
    try:
        data = json.loads(match.group(1))
    except ValueError:
        return None
    review = data.get("code_review") if isinstance(data, dict) else None
    if not isinstance(review, dict) or not isinstance(review.get("status"), str):
        return None

    def flag(value: object) -> bool | None:
        return value if isinstance(value, bool) else None

    commit = review.get("commit_sha")
    return {
        "status": review["status"].strip().lower(),
        "commit": commit if isinstance(commit, str) else "",
        "has_findings": flag(review.get("has_any_findings")),
        "has_unresolved_findings": flag(review.get("has_unresolved_findings")),
    }


def comment_posted_at(comment: dict) -> str:
    """When a PR comment last said what it says now: its edit time, else its creation.

    A job that keeps one sticky summary and rewrites it on every push leaves
    ``createdAt`` at the first run; the review it holds is as new as the edit.
    """
    created = comment.get("createdAt") or ""
    edited = comment.get("lastEditedAt") or ""
    return max(created, edited)


def refusal_kind(body: str | None) -> str | None:
    """``REFUSAL_QUOTA`` or ``REFUSAL_WITHDRAWN`` when ``body`` declines to review, else None."""
    if not isinstance(body, str):
        return None
    return next((kind for kind, pattern in REVIEWER_REFUSAL_RES if pattern.search(body)), None)


# A refusal is a notice of a sentence or two. A review that reviews can say
# "the legacy endpoint has been sunset" in passing; it is longer than this.
REVIEW_REFUSAL_MAX_CHARS = 400


# What marks a review body as the reviewer's own overview: Copilot opens its
# overview with this comment, and Claude's hosted service ends every review
# body with its review id (``<!-- bhrv:5575f596c666a4d8 -->``) or an
# open-items block (``<!-- bughunter:open-items:v1 ... -->``).
COPILOT_OVERVIEW_MARKER = "<!-- ccr-overview"
CLAUDE_OVERVIEW_MARKER_RE = re.compile(r"<!--\s*(?:bhrv:|bughunter)")


def is_review_overview(body: str | None, vendor: ReviewVendor | None) -> bool:
    """True when ``body`` carries ``vendor``'s overview marker: a review that reviewed."""
    if not isinstance(body, str):
        return False
    if vendor is CLAUDE:
        return bool(CLAUDE_OVERVIEW_MARKER_RE.search(body))
    if vendor is COPILOT:
        return COPILOT_OVERVIEW_MARKER in body
    return False


def review_refusal_kind(body: str | None, vendor: ReviewVendor | None = None) -> str | None:
    """``refusal_kind`` for a submitted review's body: only when the body is the notice itself.

    A body carrying ``vendor``'s overview marker is a review, however short
    and whatever its prose mentions ("the legacy endpoint has been sunset").
    """
    if not isinstance(body, str) or len(body.strip()) > REVIEW_REFUSAL_MAX_CHARS:
        return None
    if is_review_overview(body, vendor):
        return None
    return refusal_kind(body)

