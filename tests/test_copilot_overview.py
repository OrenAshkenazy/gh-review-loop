"""Copilot writes severities into its review overview, not into the inline
comments. These tests use the overview markup recorded from live Copilot
reviews (block/schemabot#1669 and haacked/dotfiles#235, 2026-10-07), with the
prose shortened."""

from __future__ import annotations

import cluster_findings
import fetch_gemini_threads as fgt
from fetch_gemini_threads import (
    annotate_reviewer_severity,
    clean_blocked_by,
    copilot_overview_severities,
    discussion_ids_on_pr,
    finding_fingerprint,
    latest_reviewer_overview,
    parse_copilot_overview,
    thread_render_fingerprint,
    thread_severity,
)


COPILOT = "copilot-pull-request-reviewer"
PR_URL = "https://github.com/acme/widget/pull/159"

OVERVIEW = """<!-- ccr-overview-v2 -->

### 🟡 Changes recommended

The integration test exceeds the repository's timeout limit.

<details open>
<summary><strong>2 open findings</strong></summary>

- <picture><source media="(prefers-color-scheme: dark)" srcset="https://github.githubassets.com/static/images/icons/copilot-code-review/high-v2-dark.svg"><source media="(prefers-color-scheme: light)" srcset="https://github.githubassets.com/static/images/icons/copilot-code-review/high-v2-light.svg"><img src="https://github.githubassets.com/static/images/icons/copilot-code-review/high-v2-light.png" alt="High severity" width="62" height="18" align="texttop"></picture> [Test exceeds 30-second limit](#discussion_r4208919854) · New
- <picture><img src="https://github.githubassets.com/static/images/icons/copilot-code-review/medium-v2-light.png" alt="Medium severity" width="62" height="18" align="texttop"></picture> [Test bypasses production parser](#discussion_r4208919952) · New
</details>

<details>
<summary><strong>What changed in this PR</strong></summary>

Updates the dependency and removes obsolete configuration passthroughs.
</details>

🧠 **Review effort:** Balanced
"""

CLEAN_OVERVIEW = """<!-- ccr-overview-v2 -->

### 🟢 Approval recommended

The status logic is consistent across bundled copies.

**0 open findings**

<details>
<summary><strong>What changed in this PR</strong></summary>

Refactors the status helper.
</details>
"""

MARKER_ONLY = "<!-- ccr-overview-v2 -->\n\nSomething unexpected that is neither a heading nor a count.\n"


def _review(body, submitted_at, commit="f4a55e3000", url=PR_URL + "#pullrequestreview-1", author=COPILOT):
    return {
        "author": {"login": author, "__typename": "Bot"},
        "body": body,
        "state": "COMMENTED",
        "submittedAt": submitted_at,
        "commit": {"oid": commit},
        "url": url,
    }


def _pr(*reviews, head="f4a55e3000"):
    return {"headRefOid": head, "reviews": {"nodes": list(reviews)}}


def _thread(thread_id, discussion_id, body="plain prose, no marker", path="src/a.py"):
    return {
        "id": thread_id,
        "path": path,
        "line": 7,
        "comments": [{
            "author": {"login": COPILOT},
            "body": body,
            "url": f"{PR_URL}#discussion_r{discussion_id}",
            "path": path,
            "line": 7,
        }],
    }


def test_parses_assessment_findings_and_count():
    parsed = parse_copilot_overview(OVERVIEW)

    assert parsed["assessment"] == "Changes recommended"
    assert parsed["approving"] is False
    assert parsed["open_findings"] == 2
    assert parsed["complete"] is True
    assert parsed["findings"] == [
        {"severity": "high", "discussion_id": "4208919854", "title": "Test exceeds 30-second limit"},
        {"severity": "medium", "discussion_id": "4208919952", "title": "Test bypasses production parser"},
    ]
    assert parsed["unlinked_findings"] == 0


def test_clean_overview_is_approving_with_zero_findings():
    parsed = parse_copilot_overview(CLEAN_OVERVIEW)

    assert parsed["assessment"] == "Approval recommended"
    assert parsed["approving"] is True
    assert parsed["open_findings"] == 0
    assert parsed["complete"] is True
    assert parsed["findings"] == []


def test_non_copilot_bodies_are_not_overviews():
    assert parse_copilot_overview("![P1 Badge](https://img.shields.io/badge/P1-red) fix this") is None
    assert parse_copilot_overview("### Looks good\n\n**0 open findings**") is None
    assert parse_copilot_overview("") is None
    assert parse_copilot_overview(None) is None


def test_marker_without_heading_or_count_is_incomplete():
    parsed = parse_copilot_overview(MARKER_ONLY)

    assert parsed is not None
    assert parsed["complete"] is False
    assert parsed["open_findings"] is None
    assert parsed["approving"] is False
    assert parsed["findings"] == []


def test_an_unlinked_finding_is_a_warning_not_a_finding():
    body = OVERVIEW.replace(
        "[Test bypasses production parser](#discussion_r4208919952)",
        "Test bypasses production parser",
    )

    parsed = parse_copilot_overview(body)

    assert len(parsed["findings"]) == 1
    assert parsed["unlinked_findings"] == 1


def test_thread_gets_its_severity_and_source_from_the_overview():
    pr = _pr(_review(OVERVIEW, "2026-10-07T15:46:14Z"))
    flagged = _thread("T1", "4208919854")
    unlisted = _thread("T2", "999")

    severities, warnings = copilot_overview_severities(pr, COPILOT)
    annotate_reviewer_severity([flagged, unlisted], severities)

    assert thread_severity(flagged) == "high"
    assert flagged["reviewerSeveritySource"] == {
        "review_url": PR_URL + "#pullrequestreview-1", "commit": "f4a55e3000",
    }
    assert thread_severity(unlisted) == "unknown"
    assert "reviewerSeverity" not in unlisted
    assert warnings == []


def test_newer_overview_wins_and_records_its_commit():
    pr = _pr(
        _review(OVERVIEW, "2026-10-07T15:46:14Z"),
        _review(
            OVERVIEW.replace('alt="High severity"', 'alt="Low severity"'),
            "2026-10-07T16:20:00Z", commit="d7efa49000", url=PR_URL + "#pullrequestreview-2",
        ),
        head="d7efa49000",
    )
    flagged = _thread("T1", "4208919854")

    severities, _warnings = copilot_overview_severities(pr, COPILOT)
    annotate_reviewer_severity([flagged], severities)

    assert thread_severity(flagged) == "low"
    assert flagged["reviewerSeveritySource"]["commit"] == "d7efa49000"


def test_unparseable_overview_leaves_threads_listed_as_unknown():
    pr = _pr(_review(MARKER_ONLY, "2026-10-07T15:46:14Z"))
    thread = _thread("T1", "4208919854")

    severities, warnings = copilot_overview_severities(pr, COPILOT)
    annotate_reviewer_severity([thread], severities)

    assert severities == {}
    assert warnings == []
    assert thread_severity(thread) == "unknown"


def test_unlinked_findings_surface_as_a_warning_naming_the_review():
    body = OVERVIEW.replace("(#discussion_r4208919952)", "")
    pr = _pr(_review(body, "2026-10-07T15:46:14Z"))

    _severities, warnings = copilot_overview_severities(pr, COPILOT)

    assert len(warnings) == 1
    assert "1 finding(s)" in warnings[0]
    assert "#pullrequestreview-1" in warnings[0]


def test_other_authors_overviews_are_ignored():
    pr = _pr(_review(OVERVIEW, "2026-10-07T15:46:14Z", author="someone-else"))

    assert copilot_overview_severities(pr, COPILOT) == ({}, [])
    assert latest_reviewer_overview(pr, COPILOT) is None


def test_latest_reviewer_overview_reports_covers_head():
    pr = _pr(
        _review(OVERVIEW, "2026-10-07T15:46:14Z"),
        _review(CLEAN_OVERVIEW, "2026-10-07T16:20:00Z", commit="6f03c25000", url=PR_URL + "#pullrequestreview-2"),
        head="6f03c25000",
    )

    overview = latest_reviewer_overview(pr, COPILOT)

    assert overview == {
        "assessment": "Approval recommended",
        "approving": True,
        "open_findings": 0,
        "complete": True,
        "covers_head": True,
        "commit": "6f03c25000",
        "submitted_at": "2026-10-07T16:20:00Z",
        "url": PR_URL + "#pullrequestreview-2",
        "finding_ids": [],
        "unlinked_findings": 0,
    }
    stale = latest_reviewer_overview({**pr, "headRefOid": "9999999000"}, COPILOT)
    assert stale["covers_head"] is False


def test_a_head_review_that_is_not_a_readable_overview_is_still_the_head_review():
    # Copilot reviewed the head but the body has no overview we can parse
    # (markup changed, or an empty body). That is "unparseable", not "no
    # review for head": the waiter is already satisfied, so saying "wait"
    # would send the loop into a dead end.
    pr = _pr(
        _review(OVERVIEW, "2026-10-07T15:46:14Z"),
        _review("Looks fine.", "2026-10-07T16:20:00Z", commit="6f03c25000", url=PR_URL + "#pullrequestreview-2"),
        head="6f03c25000",
    )

    overview = latest_reviewer_overview(pr, COPILOT)

    assert overview["covers_head"] is True
    assert overview["complete"] is False
    assert overview["open_findings"] is None
    assert overview["url"] == PR_URL + "#pullrequestreview-2"
    assert overview["commit"] == "6f03c25000"
    assert clean_blocked_by([], overview, head_review_vendor=True) == "overview_unparseable"


def test_discussion_ids_on_pr_cover_every_thread_regardless_of_state():
    pr = {"reviewThreads": {"nodes": [
        {**_thread("T1", "11"), "isResolved": True},
        {**_thread("T2", "22"), "isResolved": False, "isOutdated": True},
        {"id": "T3", "comments": {"nodes": [{"url": PR_URL + "#discussion_r33"}]}},
        {"id": "T4", "comments": {"nodes": [{"url": None}]}},
    ]}}

    assert discussion_ids_on_pr(pr) == {"11", "22", "33"}
    assert discussion_ids_on_pr({}) == set()


def test_open_findings_whose_threads_exist_on_the_pr_do_not_block_clean():
    # The overview is a snapshot at review time; thread state is live. When
    # every finding it links to has a thread on the PR (resolved, outdated,
    # addressed, or filtered), the normal thread classification decided the
    # PR's state and the snapshot count must not deadlock the loop.
    head = {"approving": False, "open_findings": 2, "complete": True, "covers_head": True,
            "finding_ids": ["11", "22"], "unlinked_findings": 0}

    assert clean_blocked_by([], head, head_review_vendor=True, known_thread_ids={"11", "22", "99"}) is None
    # A linked finding the fetch never saw (page cap, deleted thread): block.
    assert clean_blocked_by([], head, head_review_vendor=True, known_thread_ids={"11"}) == "overview_reports_open_findings"
    # A finding with no thread link at all cannot be dispositioned: block.
    assert clean_blocked_by([], {**head, "unlinked_findings": 1}, head_review_vendor=True, known_thread_ids={"11", "22"}) == "overview_reports_open_findings"
    # Without thread knowledge the gate stays conservative.
    assert clean_blocked_by([], head, head_review_vendor=True) == "overview_reports_open_findings"


def test_clean_blocked_by_table():
    approving_head = {"approving": True, "open_findings": 0, "complete": True, "covers_head": True}
    threads = [_thread("T1", "1")]

    assert clean_blocked_by(threads, approving_head, head_review_vendor=True) is None
    assert clean_blocked_by([], approving_head, head_review_vendor=True) is None
    assert clean_blocked_by([], None, head_review_vendor=True) == "no_review_for_head"
    assert clean_blocked_by([], {**approving_head, "covers_head": False}, head_review_vendor=True) == "no_review_for_head"
    assert clean_blocked_by([], {**approving_head, "complete": False, "open_findings": None}, head_review_vendor=True) == "overview_unparseable"
    assert clean_blocked_by([], {**approving_head, "open_findings": 2}, head_review_vendor=True) == "overview_reports_open_findings"
    # Approval wording alone never matters: a complete head review reporting 0 is clean even if the heading is odd.
    assert clean_blocked_by([], {**approving_head, "approving": False}, head_review_vendor=True) is None
    # Comment vendors have no overview gate.
    assert clean_blocked_by([], None, head_review_vendor=False) is None


def test_codex_and_gemini_severity_parsing_is_untouched():
    gemini = {"comments": [{"body": "![high](https://www.gstatic.com/codereviewagent/high-priority.svg) fix"}]}
    codex = {"comments": [{"body": "![P2 Badge](https://img.shields.io/badge/P2-yellow) fix"}]}

    assert thread_severity(gemini) == "high"
    assert thread_severity(codex) == "medium"


def test_an_annotated_severity_beats_the_regexes():
    thread = {
        "reviewerSeverity": "low",
        "comments": [{"body": "![high](https://www.gstatic.com/codereviewagent/high-priority.svg)"}],
    }

    assert thread_severity(thread) == "low"


def test_bogus_annotation_is_ignored():
    assert thread_severity({"reviewerSeverity": "urgent", "comments": []}) == "unknown"
    assert thread_severity({"reviewerSeverity": "unknown", "comments": []}) == "unknown"
    assert thread_severity({"reviewerSeverity": 3, "comments": []}) == "unknown"


def test_annotation_leaves_finding_fingerprint_and_pattern_signature_unchanged_but_changes_render_fingerprint():
    before = _thread("T1", "4208919854", body="Avoid shadowing the builtin `id` in this helper.")
    after = _thread("T1", "4208919854", body="Avoid shadowing the builtin `id` in this helper.")
    annotate_reviewer_severity([after], {"4208919854": {"severity": "high", "review_url": "u", "commit": "c"}})

    assert finding_fingerprint(before) == finding_fingerprint(after)
    assert cluster_findings.pattern_signature(before) == cluster_findings.pattern_signature(after)
    assert thread_render_fingerprint(before) != thread_render_fingerprint(after)


def test_fewer_parsed_links_than_the_reported_count_blocks_clean():
    """`open_findings` is authoritative; `finding_ids` is what the parser could
    recognize. When Copilot reports two findings and only one link parses (a
    markup change dropping a severity icon, say), one finding is unaccounted
    for even though every parsed link is known — the gate must stay closed
    (PR #116 review)."""
    head = {"approving": False, "open_findings": 2, "complete": True, "covers_head": True,
            "finding_ids": ["11"], "unlinked_findings": 0}

    assert clean_blocked_by(
        [], head, head_review_vendor=True, known_thread_ids={"11", "22"}
    ) == "overview_reports_open_findings"

    # The count and the links agreeing is still clean.
    agreed = {**head, "open_findings": 1}
    assert clean_blocked_by(
        [], agreed, head_review_vendor=True, known_thread_ids={"11", "22"}
    ) is None


def test_a_pending_review_never_covers_the_head_or_grades_a_finding():
    """GraphQL can expose an in-progress review as `state: PENDING`.
    `head_review()` already skips those; the overview helpers must too, or a
    draft reports as covering the head — routing the loop to
    overview_unparseable instead of waiting, or clearing the clean gate before
    the review is submitted (PR #116 review)."""
    import fetch_gemini_threads as fgt

    submitted = {
        "author": {"login": "copilot-pull-request-reviewer"},
        "state": "COMMENTED",
        "submittedAt": "2026-10-07T15:46:14Z",
        "commit": {"oid": "aaa111"},
        "body": "## Pull Request Overview\n\nLooks good overall.\n\n**Open findings: 0**\n",
        "url": "https://github.com/o/r/pull/1#pullrequestreview-1",
    }
    pending = {
        "author": {"login": "copilot-pull-request-reviewer"},
        "state": "PENDING",
        "submittedAt": None,
        "commit": {"oid": "bbb222"},
        "body": "",
        "url": "https://github.com/o/r/pull/1#pullrequestreview-2",
    }
    pr = {
        "headRefOid": "bbb222",
        "reviews": {"nodes": [submitted, pending]},
    }

    assert fgt._reviews_oldest_first(pr, "copilot-pull-request-reviewer") == [submitted]

    overview = fgt.latest_reviewer_overview(pr, "copilot-pull-request-reviewer")
    assert overview is None or overview.get("covers_head") is not True


def test_finding_titles_may_contain_brackets():
    """A title like `arr[i]` must not stop the discussion link from matching;
    otherwise the finding counts as unlinked and the clean gate never clears
    (PR #116 review)."""
    body = (
        "<!-- ccr-overview-v2 -->\n\n### 🟡 Changes recommended\n\n"
        "<summary><strong>2 open findings</strong></summary>\n\n"
        '- <picture><img alt="High severity" width="62"></picture> [Guard arr[i] access](#discussion_r111) · New\n'
        '- <picture><img alt="Low severity" width="62"></picture> [Add [Authorize] to route](#discussion_r222) · New\n'
    )
    parsed = parse_copilot_overview(body)

    assert parsed["unlinked_findings"] == 0
    assert parsed["findings"] == [
        {"severity": "high", "discussion_id": "111", "title": "Guard arr[i] access"},
        {"severity": "low", "discussion_id": "222", "title": "Add [Authorize] to route"},
    ]


def test_the_open_count_is_read_when_copilot_calls_them_issues():
    """Live Copilot (2026-10-17) writes
    "<strong>14 open issues</strong>" where the October 7 fixtures said
    "open findings". The count is what the clean gate reads; missing it made
    every live overview "unparseable" (complete=False, open_findings=None)."""
    body = (
        "<!-- ccr-overview-v2 -->\n\n### 🟡 Changes recommended\n\n"
        "Namespace checks can target the wrong cluster.\n\n"
        "<details open>\n<summary><strong>14 open issues</strong></summary>\n\n"
        '- <picture><img alt="High severity" width="62"></picture> '
        "[Guard the namespace](https://github.com/o/r/pull/97#discussion_r4303491726) · New\n"
        "</details>\n\n<sub>Review effort: Balanced</sub>\n"
    )
    parsed = parse_copilot_overview(body)

    assert parsed["open_findings"] == 14
    assert parsed["complete"] is True
    marker = "<!-- ccr-overview-v2 -->\n\n"
    clean = parse_copilot_overview(marker + "### 🟢 Approval recommended\n\nFine.\n\n**0 open issues**\n")
    assert clean["open_findings"] == 0 and clean["complete"] is True
    one = parse_copilot_overview(marker + "### 🟡 Changes recommended\n\n<strong>1 open issue</strong>\n")
    assert one["open_findings"] == 1


MARKER = "<!-- ccr-overview-v2 -->\n\n"


def test_a_clean_review_that_says_no_open_issues_counts_as_zero():
    """Live Copilot (2026-10-17) writes "**No open issues** 🎉"
    on a clean review, with no number at all. The clean gate needs a count,
    so this read as overview_unparseable on every clean head."""
    for noun in ("issues", "findings"):
        parsed = parse_copilot_overview(MARKER + f"### 🟢 Approval recommended\n\nFine.\n\n**No open {noun}** 🎉\n")
        assert parsed["open_findings"] == 0 and parsed["complete"] is True
    closer = parse_copilot_overview(MARKER + "### 🔵 Needs a closer look\n\nHuman check.\n\n**No open issues** 🎉\n")
    assert closer["open_findings"] == 0 and closer["approving"] is False


def test_the_legacy_open_header_still_gives_the_count():
    """Overviews from early October 2026 wrote "**Findings:** 1" and an
    "Open (1)" section instead of "1 open finding"."""
    body = (
        MARKER + "## Copilot review overview\n\n### 🔵 Needs a closer look\n\nVault timing.\n\n"
        '**Review effort:** Balanced  \n**Findings:** 1 <picture><img alt="High severity"></picture>\n\n'
        "<details open>\n<summary><strong>Open (1)</strong></summary>\n\n"
        '- <picture><img alt="High severity"></picture> [Retries complete too early](#discussion_r4206541439) · New\n'
        "</details>\n"
    )
    parsed = parse_copilot_overview(body)
    assert parsed["open_findings"] == 1
    assert [f["discussion_id"] for f in parsed["findings"]] == ["4206541439"]
    assert parsed["unlinked_findings"] == 0
    legacy_clean = parse_copilot_overview(
        MARKER + "## Copilot review overview\n\n### 🟢 Approval recommended\n\nFine.\n\n"
        "**Review effort:** Lite  \n**Findings:** None\n"
    )
    assert legacy_clean["open_findings"] == 0 and legacy_clean["complete"] is True
    # The overview title is not the status: the heading after it is.
    assert parsed["assessment"] == "Needs a closer look"
    assert legacy_clean["assessment"] == "Approval recommended"
    assert legacy_clean["approving"] is True


def test_previously_missed_items_are_not_open_findings():
    """A "Previously missed (3)" section lists severity icons for issues in
    unchanged code, outside the open section and without inline threads.
    Counting them as unlinked findings blocked the clean gate forever on a
    "0 open findings" review (live, capability-catalog#278)."""
    missed = (
        "<details>\n<summary><strong>Previously missed (2)</strong></summary>\n\n"
        '<details>\n<summary><picture><img alt="Medium severity"></picture> Make read conditional</summary>\n\nbody\n</details>\n'
        '<details>\n<summary><picture><img alt="Low severity"></picture> Require read</summary>\n\nbody\n</details>\n'
        "</details>\n"
    )
    clean = parse_copilot_overview(MARKER + "### 🔵 Needs a closer look\n\nText.\n\n**0 open findings**\n\n" + missed)
    assert clean["open_findings"] == 0 and clean["unlinked_findings"] == 0 and clean["findings"] == []

    with_open = parse_copilot_overview(
        MARKER + "### 🟡 Changes recommended\n\nText.\n\n"
        "<details open>\n<summary><strong>1 open issue</strong></summary>\n\n"
        '- <picture><img alt="High severity"></picture> [Guard it](https://github.com/o/r/pull/9#discussion_r111) · New\n'
        "</details>\n\n" + missed
    )
    assert with_open["open_findings"] == 1
    assert [f["discussion_id"] for f in with_open["findings"]] == ["111"]
    assert with_open["unlinked_findings"] == 0


def test_a_head_overview_older_than_the_newest_request_does_not_cover_the_head():
    """Copilot reviewed the head clean, then was asked again without a push.
    The old overview must not clear the gate while the new review is
    pending (PR #116 review)."""
    pr = _pr(_review(CLEAN_OVERVIEW, "2026-10-07T16:00:00Z"))
    pr["timelineItems"] = {"nodes": [{
        "__typename": "ReviewRequestedEvent", "createdAt": "2026-10-07T16:30:00Z",
        "actor": {"login": "agent"},
        "requestedReviewer": {"__typename": "Bot", "login": COPILOT},
    }]}

    overview = latest_reviewer_overview(pr, COPILOT)

    assert overview["covers_head"] is False
    assert clean_blocked_by([], overview, head_review_vendor=True) == "no_review_for_head"


def test_absolute_discussion_links_are_parsed_too():
    """Live Copilot overview (2026-10-16): the
    finding links are absolute PR URLs, not bare `#discussion_r` fragments.
    Fragment-only matching left every finding unlinked and ungraded."""
    body = (
        "<!-- ccr-overview-v2 -->\n\n### 🟡 Changes recommended\n\n"
        "<summary><strong>2 open findings</strong></summary>\n\n"
        '- <picture><img alt="High severity" width="62"></picture> '
        "[Build and push the worker with the session image tag]"
        "(https://github.com/acme/widget/pull/97#discussion_r4298740956) · New\n"
        '- <picture><img alt="Medium severity" width="62"></picture> '
        "[Use portable sed output redirection](#discussion_r4298740999) · New\n"
    )
    parsed = parse_copilot_overview(body)

    assert parsed["unlinked_findings"] == 0
    assert [(f["severity"], f["discussion_id"]) for f in parsed["findings"]] == [
        ("high", "4298740956"), ("medium", "4298740999"),
    ]


# --- Copilot declines: a review that reviewed nothing ----------------------------

# Verbatim: what Copilot submits when the requester has no quota left.
QUOTA_REFUSAL = (
    "Copilot was unable to review this pull request because the user who requested "
    "the review has insufficient remaining quota."
)


def _refused_pr(head="d7efa49000"):
    """An overview of the first head, then a refusal answering the request for d7efa49."""
    return _pr(
        _review(OVERVIEW, "2026-10-07T15:46:14Z", commit="f4a55e3000"),
        _review(QUOTA_REFUSAL, "2026-10-07T16:30:40Z", commit="d7efa49000",
                url=PR_URL + "#pullrequestreview-2"),
        head=head,
    )


def test_a_quota_refusal_on_the_head_is_named_not_called_unparseable():
    """It is a review of the head, so the head reads as answered: without a
    name of its own the loop is told the overview could not be read, and the
    requester that the head is already reviewed."""
    overview = latest_reviewer_overview(_refused_pr(), COPILOT)

    assert overview["covers_head"] is True
    assert overview["refusal"] == "quota_exhausted"
    assert overview["complete"] is False
    assert "insufficient remaining quota" in overview["assessment"]
    assert clean_blocked_by([], overview, head_review_vendor=True, known_thread_ids=set()) == "reviewer_refused"
    assert "restore" in fgt.CLEAN_BLOCKED_HINTS["reviewer_refused"]


def test_a_refusal_of_an_earlier_head_leaves_the_new_head_unreviewed():
    overview = latest_reviewer_overview(_refused_pr(head="aaaaaaa000"), COPILOT)
    # Neither review is of the new head: the newest readable overview is reported.
    assert overview.get("refusal") is None
    assert clean_blocked_by([], overview, head_review_vendor=True) == "no_review_for_head"


def test_an_ordinary_overview_carries_no_refusal_key():
    overview = latest_reviewer_overview(_pr(_review(OVERVIEW, "2026-10-07T15:46:14Z")), COPILOT)
    assert "refusal" not in overview


def test_the_wait_reads_copilots_refusal_from_its_head_review():
    """Copilot's wait is anchored on the head, not on a timestamp: a refusal
    review of the head ends it, whatever ``after_iso`` says."""
    refusal = fgt.reviewer_refusal(_refused_pr(), COPILOT, after_iso="2026-10-07T16:30:00Z")

    assert refusal["kind"] == "quota_exhausted"
    assert refusal["source"] == "review"
    assert refusal["url"].endswith("#pullrequestreview-2")
    assert refusal["created_at"] == "2026-10-07T16:30:40Z"
    assert fgt.reviewer_refusal(_refused_pr(), COPILOT, after_iso="2026-10-08T00:00:00Z") == refusal


def test_a_refusal_of_an_earlier_head_does_not_end_the_wait_for_the_new_one():
    assert fgt.reviewer_refusal(_refused_pr(head="aaaaaaa000"), COPILOT) is None


def test_an_ordinary_head_review_is_not_a_refusal():
    pull = _pr(_review(OVERVIEW, "2026-10-07T15:46:14Z"))
    assert fgt.reviewer_refusal(pull, COPILOT) is None


def test_the_stop_block_points_at_the_review(capsys):
    refusal = fgt.reviewer_refusal(_refused_pr(), COPILOT)
    fgt.print_reviewer_refusal(
        {"status": "refused", **refusal}, author=COPILOT, json_output=False, color_enabled=False
    )
    out = capsys.readouterr().out
    assert "refused the review: Copilot was unable to review" in out
    assert f"Review: {PR_URL}#pullrequestreview-2" in out
    assert "ask the user NOW" in out


def test_a_real_review_after_the_refusal_is_what_the_wait_reads():
    """The quota came back and the retry was reviewed, on the same head: the
    newest review of the head decides, not the first."""
    pull = _pr(
        _review(QUOTA_REFUSAL, "2026-10-07T16:30:40Z", commit="d7efa49000",
                url=PR_URL + "#pullrequestreview-2"),
        _review(OVERVIEW, "2026-10-07T17:10:00Z", commit="d7efa49000",
                url=PR_URL + "#pullrequestreview-3"),
        head="d7efa49000",
    )
    assert fgt.reviewer_refusal(pull, COPILOT) is None
    assert "refusal" not in latest_reviewer_overview(pull, COPILOT)


def test_an_overview_that_mentions_a_quota_is_a_review_not_a_refusal():
    body = OVERVIEW + "\nCopilot was unable to review this pull request's quota handling in full.\n"
    pull = _pr(_review(body, "2026-10-07T15:46:14Z"))
    assert fgt.reviewer_refusal(pull, COPILOT) is None
    assert "refusal" not in latest_reviewer_overview(pull, COPILOT)

