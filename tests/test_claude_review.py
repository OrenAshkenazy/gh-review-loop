"""Claude Code as a reviewer: vendor record, severity markers, review bodies,
summary comments, login binding, discovery.

Markup is recorded from live Claude Code reviews (hosted Code Review on
anthropics/claude-agent-sdk-python#1418 and #1422, 2026-10-21) and from a CI
job running Claude Code's code-review skill that posts its summary as
github-actions[bot] (2026-10-21), prose shortened, names and paths replaced.
"""

from __future__ import annotations

import json

import pytest

import fetch_gemini_threads as fgt
import request_rereview
import review_vendors
import reviewer_resolver
from fetch_gemini_threads import (
    clean_blocked_by,
    copilot_overview_severities,
    parse_claude_overview,
    parse_reviewer_overview,
    parse_summary_comment,
    review_activity_fingerprint,
    reviewer_overview_for,
    severity_in_text,
    summary_comment_findings,
    summary_review_comments,
    thread_severity,
)


CLAUDE = "claude"
PR_URL = "https://github.com/acme/widget/pull/159"


@pytest.fixture(autouse=True)
def _cap_check_is_inert(monkeypatch):
    from conftest import stub_cap_check_known_under_cap

    stub_cap_check_known_under_cap(monkeypatch)


@pytest.fixture(autouse=True)
def _summary_state_is_unreadable_by_default(monkeypatch):
    """An unreadable summary state pings as before; tests about it stub a PR."""
    monkeypatch.setattr(request_rereview, "read_summary_pull_request", lambda *a, **k: None)
OLD_HEAD = "ff99634a0000000000000000000000000000ff99"
NEW_HEAD = "e5d1c2c00000000000000000000000000000e5d1"

FIRST_REVIEW = (
    "Beyond the inline findings, I also checked two things: no reference to the "
    "old token survives anywhere in the repo.\n\n\n<details>\n<summary>Extended "
    "reasoning...</summary>\n\nThe change moves the upload to OIDC.\n\n</details>\n\n"
    "Findings marked 🟡 are optional suggestions and need no follow-up push.\n\n"
    "<!-- bhrv:87bf3c3ca48109a6 -->"
)
REREVIEW_WITH_OPEN_ITEMS = (
    "**No new blocking issues.** 2 optional suggestions (nits or notes on "
    "pre-existing code) were found and not posted. Nothing in this review needs "
    "a push before merging.\n\n**Still open from earlier reviews** (2):\n"
    "- _Unresolved: 2 minor or pre-existing._\n\n"
    "<!-- bughunter:open-items:v1 count=2\n"
    "r4331815546 nit 1175 src/claude_agent_sdk/_internal/sessions.py\n"
    "r4331815536 normal 1187 src/claude_agent_sdk/_internal/sessions.py\n"
    "-->\n\n<!-- bhrv:5575f596c666a4d8 -->"
)
CLEAN_REVIEW = (
    "**Nothing blocking.** The follow-up commit addresses the concern from my "
    "earlier review. I found no bugs in this version.\n\n<!-- bhrv:244bee2cbc900d30 -->"
)
ACTION_CLEAN_NOTE = "No issues found. Checked for bugs and CLAUDE.md compliance."
WORKING_COMMENT = (
    "Claude Code is working… <img src=\"https://github.com/user-attachments/assets/"
    "5ac382c7-e004-429b-8e35-7feb3e8f9c6f\" width=\"14px\" />\n\n"
    "I'll analyze this and get back to you."
)
CI_SUMMARY = (
    "# Code Review: PR #42 - Jobs resume after a restart\n\n"
    "## Owners\n- **Author**: dev-a\n\n"
    "## Findings\n\n"
    "### Minor: Unchecked error in test code\n\n"
    "**File**: `src/jobs/resume_test.go:19`\n"
    "**Severity**: Minor (test code only)\n\n"
    "The `url.Parse` error is ignored.\n\n"
    "### High: Cursor decode trusts the count\n\n"
    "**File**: `src/jobs/resume.go:54`\n\n"
    "A negative count is accepted.\n\n"
    "## Analysis\n\n### Correctness ✓\n\nFine.\n\n"
    "## Verdict\n\n**APPROVED** ✅\n\n<!-- review:complete -->"
)
CI_SUMMARY_CLEAN = (
    "## Code review — PR #42\n\n**What changed:**\n```text\nworker ──▶ backend\n```\n\n"
    "No issues found.\n\n**Verdict:** 0 Critical, 0 Warnings, 0 Suggestions — Approve\n"
    "<!-- review:complete -->"
)
SKILL_LIST_SUMMARY = (
    "## Code review\n\nFound 2 issues:\n\n"
    "1. Missing error handling for OAuth callback (CLAUDE.md says \"Always handle OAuth errors\")\n\n"
    "https://github.com/acme/widget/blob/abc123abc123abc123abc123abc123abc123abc1/src/auth.ts#L67-L72\n\n"
    "2. Memory leak: OAuth state not cleaned up\n\n"
    "https://github.com/acme/widget/blob/abc123abc123abc123abc123abc123abc123abc1/src/auth.ts#L88-L95\n\n"
    "<!-- review:complete -->"
)
# A CI job's summary whose findings are paragraphs or numbered items opening
# with their anchor and grade, closed by a verdict that counts them (every
# shape seen live; paths and prose are stand-ins).
GRADED_SUMMARY = (
    "## Claude code review\n\n"
    "Scope: build tooling only. The new `docs/RELEASING.md` is linked from the README.\n\n"
    "1. `.github/workflows/release.yml:178` — **Warning:** The publish step copies `report.json` "
    "unconditionally. Fix: copy it only if it exists.\n\n"
    "2. `scripts/install-tools.sh:~53` — **Suggestion:** the usage string still reads "
    "`Usage: $0 [--bin DIR]`. Fix: add `[--verbose]`.\n\n"
    "**Warning:** `config/rules.json:65` — The ruleset requires results from "
    "the `lint` tool (`ci.yml:268`).\n\n"
    "`.github/workflows/audit.yml:256` **Warning:** `REPOS` include this repository.\n\n"
    "`deploy/gateway.yaml:1` (also `deploy/routes.yaml:90`) — "
    "**Warning:** Both shipped files name an internal host.\n\n"
    "`scripts/*`, `.github/workflows/*` — **Suggestion:** none of these files ship.\n\n"
    "**Suggestion (docs):** the README example is out of date.\n\n"
    "Checked and fine:\n- **Secrets:** none in the diff.\n"
    "- **Dependencies:** downloads are pinned by sha256.\n\n"
    "**Verdict:** 0 Critical, 4 Warnings, 3 Suggestions — Request changes\n"
    "<!-- review:complete -->"
)


def _review(body, submitted_at, commit=OLD_HEAD, url=PR_URL + "#pullrequestreview-1", author=CLAUDE):
    return {
        "author": {"login": author, "__typename": "Bot"},
        "body": body,
        "state": "COMMENTED",
        "submittedAt": submitted_at,
        "commit": {"oid": commit},
        "url": url,
    }


def _comment(body, created_at, author=CLAUDE, comment_id="IC_1"):
    return {
        "id": comment_id,
        "author": {"login": author, "__typename": "Bot"},
        "body": body,
        "createdAt": created_at,
        "url": PR_URL + f"#issuecomment-{comment_id}",
    }


def _thread(thread_id, discussion_id, body, path="src/a.py", author=CLAUDE):
    return {
        "id": thread_id,
        "isResolved": False,
        "isOutdated": False,
        "path": path,
        "line": 10,
        "comments": {"nodes": [{
            "id": f"C_{thread_id}",
            "author": {"login": author, "__typename": "Bot"},
            "body": body,
            "createdAt": "2026-10-20T18:35:06Z",
            "url": f"{PR_URL}#discussion_r{discussion_id}",
        }]},
    }


def _pr(*, reviews=(), comments=(), threads=(), head=OLD_HEAD, committed=None, checks=()):
    pr = {
        "headRefOid": head,
        "reviews": {"nodes": list(reviews)},
        "comments": {"nodes": list(comments)},
        "reviewThreads": {"nodes": list(threads)},
    }
    if committed or checks:
        commit = {"committedDate": committed}
        if checks:
            commit["statusCheckRollup"] = {"contexts": {"nodes": list(checks)}}
        pr["commits"] = {"nodes": [{"commit": commit}]}
    return pr


# --- vendor record -----------------------------------------------------------


def test_claude_is_a_known_comment_vendor_with_the_hosted_review_command():
    vendor = review_vendors.vendor_for("claude")

    assert vendor is review_vendors.CLAUDE
    assert vendor.display_name == "Claude Code"
    assert vendor.mention == "@claude"
    assert vendor.rereview_phrase == "@claude review"
    assert vendor.trigger_kind == "comment"
    assert vendor.auto_reviews is False, "whether a review runs unprompted is a repo setting the loop cannot read"
    assert vendor.head_reviews is True
    assert vendor.summary_comments is True


@pytest.mark.parametrize("name", ["claude", "claude[bot]", "@claude", "Claude", "claude-code", "Claude Code"])
def test_claude_resolves_from_every_spelling(name):
    assert review_vendors.vendor_for(name) is review_vendors.CLAUDE


def test_adding_claude_changed_nothing_about_the_other_vendors():
    assert review_vendors.SUGGESTED_VENDOR is review_vendors.CODEX
    assert review_vendors.COPILOT.head_reviews is True
    assert review_vendors.COPILOT.summary_comments is False
    assert review_vendors.CODEX.head_reviews is False
    assert review_vendors.GEMINI.summary_comments is False
    assert reviewer_resolver.phrase_for("claude") == "@claude review"
    assert reviewer_resolver.trigger_for("claude") == "@claude"
    assert reviewer_resolver.head_reviews_for("chatgpt-codex-connector") is False


# --- login binding (a CI job posting Claude's review as github-actions) ------


def test_a_bound_login_borrows_the_vendor_but_keeps_its_own_spelling():
    review_vendors.bind_login("github-actions", "claude")

    assert review_vendors.vendor_for("github-actions") is review_vendors.CLAUDE
    assert review_vendors.vendor_for("github-actions[bot]") is review_vendors.CLAUDE
    assert reviewer_resolver.canonical_login("github-actions") == "github-actions"
    assert reviewer_resolver.canonical_login("github-actions[bot]") == "github-actions"
    assert reviewer_resolver.display_name_for("github-actions") == "Claude Code (as github-actions)"
    assert reviewer_resolver.trigger_for("github-actions") == "@claude"
    assert reviewer_resolver.head_reviews_for("github-actions") is True
    # Unbound again, the login is the unknown reviewer it always was.
    review_vendors.unbind_all()
    assert review_vendors.vendor_for("github-actions") is None
    assert reviewer_resolver.display_name_for("github-actions") == "Github Actions"


def test_binding_refuses_another_vendors_own_login_and_unknown_vendors():
    with pytest.raises(ValueError):
        review_vendors.bind_login("chatgpt-codex-connector", "claude")
    with pytest.raises(ValueError):
        review_vendors.bind_login("github-actions", "coderabbitai")
    assert review_vendors.vendor_for("github-actions") is None


def test_a_record_made_with_a_vendor_persists_the_binding_and_restores_it():
    record = reviewer_resolver.make_reviewer_record(
        "github-actions[bot]", source="confirmed", vendor="claude"
    )

    assert record["login"] == "github-actions"
    assert record["vendor"] == "claude"
    assert record["display_name"] == "Claude Code (as github-actions)"
    assert record["review_trigger"] == "@claude"
    assert record["trigger_kind"] == "comment"
    assert record["auto_reviews"] is False

    review_vendors.unbind_all()
    assert review_vendors.vendor_for("github-actions") is None
    reviewer_resolver.bind_from_record(record)
    assert review_vendors.vendor_for("github-actions") is review_vendors.CLAUDE


def test_naming_the_vendor_whose_login_it_already_is_changes_nothing():
    record = reviewer_resolver.make_reviewer_record("claude[bot]", source="explicit", vendor="claude")

    assert record["login"] == "claude"
    assert "vendor" not in record
    assert review_vendors.bound_login("claude") is None


def test_a_record_with_an_unknown_vendor_name_is_left_unbound():
    reviewer_resolver.bind_from_record({"login": "github-actions", "vendor": "sourcery"})
    assert review_vendors.vendor_for("github-actions") is None


# --- severity markers --------------------------------------------------------


@pytest.mark.parametrize("body, expected", [
    ("🔴 If PyPI's trusted publishers are set up as described, every upload fails.", "high"),
    ("🟡 nit (optional): the new rule has no automated check.", "low"),
    ("🟡 (optional) Callers that resumed a session now get the discarded results.", "low"),
    ("🟣 This bug exists on main too: the retry loop never backs off.", "low"),
    ("**🔴 Bold marker** still leads the comment.", "high"),
    ("  \n🔴 leading whitespace is fine", "high"),
    ("**Severity**: Minor (test code only)", "low"),
    ("**Severity:** Critical", "critical"),
    ("**Severity**: Important", "high"),
    ("**Severity**: Warning", "medium"),
    ("The marker 🔴 in the middle of prose is not a grade.", "unknown"),
    ("plain prose, no marker", "unknown"),
])
def test_claude_markers_normalize_to_the_shared_scale(body, expected):
    assert severity_in_text(body) == expected
    assert thread_severity(_thread("t", "1", body)) == expected


def test_a_leading_plain_priority_still_wins_over_a_later_claude_marker():
    assert severity_in_text("[P0] 🟡 the bracket grade is the reviewer's") == "critical"


# --- hosted review bodies ----------------------------------------------------


def test_a_first_review_body_is_complete_with_its_findings_in_the_threads():
    parsed = parse_claude_overview(FIRST_REVIEW)

    assert parsed["complete"] is True
    assert parsed["open_findings"] == 0
    assert parsed["findings"] == []
    assert parsed["approving"] is False
    assert parsed["assessment"].startswith("Beyond the inline findings")
    assert "Extended reasoning" not in parsed["assessment"]


def test_a_rereview_lists_what_is_still_open_with_the_check_runs_severity_words():
    parsed = parse_claude_overview(REREVIEW_WITH_OPEN_ITEMS)

    assert parsed["approving"] is True
    assert parsed["assessment"] == "No new blocking issues."
    assert parsed["open_findings"] == 2
    assert parsed["findings"] == [
        {"severity": "low", "discussion_id": "4331815546",
         "title": "src/claude_agent_sdk/_internal/sessions.py:1175"},
        {"severity": "high", "discussion_id": "4331815536",
         "title": "src/claude_agent_sdk/_internal/sessions.py:1187"},
    ]
    assert parsed["unlinked_findings"] == 0


def test_a_clean_review_body_approves_with_zero_open():
    parsed = parse_claude_overview(CLEAN_REVIEW)

    assert parsed == {
        "assessment": "Nothing blocking.", "approving": True, "open_findings": 0,
        "findings": [], "unlinked_findings": 0, "complete": True,
    }


def test_a_body_less_review_is_a_complete_review_of_its_head():
    """Each inline comment the claude-code-action posts is its own review
    with an empty body; its finding is the thread, which is live state."""
    assert parse_claude_overview("")["complete"] is True
    assert parse_claude_overview("  \n")["open_findings"] == 0


def test_bodies_without_claudes_marker_are_not_claude_overviews():
    assert parse_claude_overview("Looks good to me.") is None
    assert parse_claude_overview(None) is None
    assert parse_reviewer_overview("<!-- ccr-overview-v2 -->\n### 🟢 Approval recommended\n\n**0 open findings**", CLAUDE) is None
    assert parse_reviewer_overview(CLEAN_REVIEW, "copilot-pull-request-reviewer") is None
    assert parse_reviewer_overview(CLEAN_REVIEW, "chatgpt-codex-connector") is None
    assert parse_reviewer_overview(CLEAN_REVIEW, CLAUDE)["approving"] is True


def test_open_items_grade_threads_and_the_inline_marker_agrees():
    pr = _pr(
        reviews=[_review(REREVIEW_WITH_OPEN_ITEMS, "2026-10-21T01:13:22Z", commit=NEW_HEAD)],
        threads=[_thread("t1", "4331815546", "🟡 (optional) sibling grouping"),
                 _thread("t2", "4331815536", "plain prose from an older format")],
        head=NEW_HEAD,
    )
    severities, warnings = copilot_overview_severities(pr, CLAUDE)

    assert {k: v["severity"] for k, v in severities.items()} == {"4331815546": "low", "4331815536": "high"}
    assert warnings == []
    threads = fgt.filter_threads(pr, CLAUDE, include_resolved=False, include_outdated=False)
    fgt.annotate_reviewer_severity(threads, severities)
    assert [thread_severity(t) for t in threads] == ["low", "high"]


# --- summary comments --------------------------------------------------------


def test_a_ci_summary_yields_graded_findings_with_their_file_and_line():
    parsed = parse_summary_comment(CI_SUMMARY)

    assert parsed["complete"] is True
    assert parsed["approving"] is True
    assert parsed["open_findings"] == 2
    assert [(f["severity"], f["path"], f["line"], f["title"]) for f in parsed["findings"]] == [
        ("low", "src/jobs/resume_test.go", 19, "Unchecked error in test code"),
        ("high", "src/jobs/resume.go", 54, "Cursor decode trusts the count"),
    ]
    assert parsed["findings"][0]["body"].startswith("### Minor: Unchecked error in test code")
    assert "url.Parse" in parsed["findings"][0]["body"]
    assert "Correctness" not in parsed["findings"][1]["body"], "the section ends at the next heading"
    assert parsed["assessment"].startswith("Code Review: PR #42")


def test_a_clean_ci_summary_and_the_actions_clean_note_approve_with_zero_findings():
    for body in (CI_SUMMARY_CLEAN, ACTION_CLEAN_NOTE, "Code review found no issues"):
        parsed = parse_summary_comment(body)
        assert parsed["approving"] is True, body
        assert parsed["open_findings"] == 0
        assert parsed["complete"] is True
        assert parsed["findings"] == []


def test_the_code_review_skills_numbered_list_yields_a_finding_per_blob_link():
    parsed = parse_summary_comment(SKILL_LIST_SUMMARY)

    assert parsed["approving"] is False
    assert [(f["path"], f["line"], f["severity"]) for f in parsed["findings"]] == [
        ("src/auth.ts", 67, "unknown"), ("src/auth.ts", 88, "unknown"),
    ]
    assert parsed["findings"][0]["title"].startswith("Missing error handling for OAuth callback")
    assert parsed["findings"][1]["title"].startswith("Memory leak")


def test_numbered_findings_survive_an_approving_verdict():
    """A summary can approve and still list a finding; the verdict is not
    evidence of a zero-finding review (PR #121 review)."""
    parsed = parse_summary_comment(SKILL_LIST_SUMMARY.replace("## Code review", "## Code review\n\n**APPROVED** ✅"))

    assert parsed["approving"] is True
    assert parsed["open_findings"] == 2
    assert [f["line"] for f in parsed["findings"]] == [67, 88]


def test_graded_paragraphs_and_items_yield_a_finding_each_with_their_anchor():
    """Every summary this CI job posted read as zero findings: no heading and
    no blob link, so neither shape matched."""
    parsed = parse_summary_comment(GRADED_SUMMARY)

    assert [(f["severity"], f["path"], f["line"]) for f in parsed["findings"]] == [
        ("medium", ".github/workflows/release.yml", 178),
        ("low", "scripts/install-tools.sh", 53),
        ("medium", "config/rules.json", 65),
        ("medium", ".github/workflows/audit.yml", 256),
        ("medium", "deploy/gateway.yaml", 1),
        ("low", "(review comment)", None),
        ("low", "(review comment)", None),
    ]
    assert parsed["findings"][0]["title"] == "The publish step copies `report.json` unconditionally."
    assert parsed["findings"][2]["title"].startswith("The ruleset requires results")
    assert parsed["findings"][0]["body"].startswith("1. `.github/workflows/release.yml:178`")
    assert "Fix: copy it only if it exists." in parsed["findings"][0]["body"]
    assert parsed["approving"] is False
    assert parsed["open_findings"] == 7
    assert parsed["complete"] is True


BLOB = "https://github.com/acme/widget/blob/abc123abc123abc123abc123abc123abc123abc1"


def test_graded_and_blob_linked_items_in_one_summary_are_all_read():
    """Reading a graded item stopped the blob-link parser: the second item was
    dropped and the first lost its location, with no tally to catch it."""
    body = (
        "## Code review\n\nFound 2 issues:\n\n"
        "1. **Warning:** Missing error handling for OAuth callback\n\n"
        f"{BLOB}/src/auth.ts#L67-L72\n\n"
        "2. Memory leak: OAuth state not cleaned up\n\n"
        f"{BLOB}/src/auth.ts#L88-L95\n\n"
        "<!-- review:complete -->"
    )
    parsed = parse_summary_comment(body)

    assert [(f["severity"], f["path"], f["line"]) for f in parsed["findings"]] == [
        ("medium", "src/auth.ts", 67), ("unknown", "src/auth.ts", 88),
    ]
    assert parsed["findings"][1]["title"].startswith("Memory leak")
    assert parsed["open_findings"] == 2


def test_graded_items_beside_graded_headings_are_all_read_and_none_twice():
    body = (
        "## Code review\n\n"
        "### Warning: the retry loop never ends\n\n**File**: `src/retry.py:14`\n\n"
        "`src/retry.py:14` — **Warning:** restated inside its own section.\n\n"
        f"See {BLOB}/src/retry.py#L14\n\n"
        "## Also\n\n"
        "`src/cache.py:9` — **Suggestion:** the key omits the tenant.\n\n"
        "<!-- review:complete -->"
    )
    parsed = parse_summary_comment(body)

    assert [(f["severity"], f["path"], f["line"]) for f in parsed["findings"]] == [
        ("medium", "src/retry.py", 14), ("low", "src/cache.py", 9),
    ]


def test_a_rating_beside_graded_sections_is_not_a_finding():
    """A heading summary's "### Risks" section rates the PR with a bare
    `**Low**:`; read beside its graded sections, that is not a finding."""
    body = (
        "## Findings\n\n### Minor: unchecked error\n\n**File**: `src/a_test.go:19`\n\n"
        "## Analysis\n\n### Risks\n\n**Low**: This PR extends existing infrastructure.\n\n"
        "## Verdict\n\n**APPROVED** ✅\n<!-- review:complete -->"
    )
    parsed = parse_summary_comment(body)

    assert [(f["path"], f["line"]) for f in parsed["findings"]] == [("src/a_test.go", 19)]


def test_a_risk_rating_in_a_clean_summary_is_not_a_finding():
    """With nothing else parsed, `### Risks` → `**Low**:` became a finding and
    a zero-count verdict could not end the loop clean."""
    body = (
        "## Code review\n\nNothing to flag.\n\n### Risks\n\n**Low**: This PR extends existing infrastructure.\n\n"
        "**Verdict:** 0 Critical, 0 Warnings, 0 Suggestions — Approve\n<!-- review:complete -->"
    )
    parsed = parse_summary_comment(body)

    assert parsed["findings"] == []
    assert parsed["open_findings"] == 0
    assert parsed["complete"] is True


def test_a_located_finding_under_risks_and_a_bare_one_elsewhere_are_findings():
    """Ratings are told apart by their section, not by what else was parsed."""
    body = (
        "## Findings\n\n### Minor: unchecked error\n\n**File**: `src/a_test.go:19`\n\n"
        "## Notes\n\n**Suggestion:** the README example is out of date.\n\n"
        "## Risks\n\n- `src/lock.py:8` — **Warning:** the lock is never released.\n\n"
        "**Low**: a small change.\n\n<!-- review:complete -->"
    )
    parsed = parse_summary_comment(body)

    assert [(f["severity"], f["path"], f["line"]) for f in parsed["findings"]] == [
        ("low", "src/a_test.go", 19), ("low", "(review comment)", None), ("medium", "src/lock.py", 8),
    ]


def test_a_blob_link_inside_a_graded_item_is_that_item_not_a_second_finding():
    body = (
        "## Code review\n\n"
        f"1. **Warning:** the token is logged ({BLOB}/src/log.py#L5)\n"
        f"2. `src/db.py:3` — **Suggestion:** close the cursor ({BLOB}/src/db.py#L3)\n\n"
        "<!-- review:complete -->"
    )
    parsed = parse_summary_comment(body)

    assert [(f["severity"], f["path"], f["line"]) for f in parsed["findings"]] == [
        ("medium", "src/log.py", 5), ("low", "src/db.py", 3),
    ]


def test_a_graded_finding_survives_an_approving_verdict():
    """The workflow's own rubric example is "0 Critical, 1 Warning, 2
    Suggestions — Approve": approval read as zero open findings would call a
    PR with an open Warning clean."""
    body = (
        "## Claude code review — PR #1\n\n"
        "`ci/apply.sh:12` — **Warning:** the lookup always returns empty.\n\n"
        "**Verdict:** 0 Critical, 1 Warning, 0 Suggestions — Approve\n<!-- review:complete -->"
    )
    parsed = parse_summary_comment(body)

    assert parsed["approving"] is True
    assert [(f["severity"], f["path"], f["line"]) for f in parsed["findings"]] == [("medium", "ci/apply.sh", 12)]
    assert parsed["open_findings"] == 1
    assert parsed["complete"] is True


@pytest.mark.parametrize("verdict", [
    "0 Critical, 0 Warnings, 1 Suggestion — Approve",
    "0 Critical, 1 Warning, 0 Suggestions — Approve",
    "1 Critical, 1 Warning, 3 Suggestions — Request changes",
])
def test_a_verdict_counting_findings_the_parser_missed_leaves_the_summary_incomplete(verdict):
    """A summary that approved with one Suggestion the parser could not read
    reported zero open findings: the verdict's count is
    what the summary claims, so fewer parsed findings means read it."""
    body = (
        "## Claude code review — PR #1\n\nThe usage line in the installer still omits the new flag.\n\n"
        f"**Verdict:** {verdict}\n<!-- review:complete -->"
    )
    parsed = parse_summary_comment(body)

    assert parsed["findings"] == []
    assert parsed["open_findings"] is None
    assert parsed["complete"] is False


def test_a_verdict_counting_zero_is_a_complete_clean_summary_without_an_approve():
    body = "## Claude code review — PR #1\n\nNothing to flag.\n\n**Verdict:** 0 Critical, 0 Warnings, 0 Suggestions — Comment\n<!-- review:complete -->"
    parsed = parse_summary_comment(body)

    assert parsed["approving"] is False
    assert parsed["open_findings"] == 0
    assert parsed["complete"] is True


def test_graded_summary_findings_become_threads_graded_for_the_severity_filter():
    pr = _pr(comments=[_comment(GRADED_SUMMARY, "2026-01-05T10:30:00Z", author="github-actions", comment_id="IC_g")])
    review_vendors.bind_login("github-actions", "claude")

    threads = summary_comment_findings(pr, "github-actions")

    assert [thread_severity(t) for t in threads] == ["medium", "low", "medium", "medium", "medium", "low", "low"]
    assert all(t["isSummaryCommentFinding"] for t in threads)


def test_a_blob_link_in_prose_is_not_a_finding():
    body = (
        "## Code review\n\n**What changed:** the session builder at\n"
        "https://github.com/acme/widget/blob/abc123abc123abc123abc123abc123abc123abc1/src/auth.ts#L67-L72\n"
        "now recovers results.\n\nNo issues found.\n\n<!-- review:complete -->"
    )
    parsed = parse_summary_comment(body)

    assert parsed["findings"] == []
    assert parsed["approving"] is True
    assert parsed["open_findings"] == 0


@pytest.mark.parametrize("verdict", [
    "**Verdict:** Do not approve — the retry loop never backs off.",
    "**Verdict:** Not approved. 1 Critical, 0 Warnings.",
    "**Verdict:** Approve? No: the migration drops a column.",
    "**Verdict:** Request changes before approval.",
    "**NOT APPROVED** ❌",
])
def test_a_negated_verdict_is_not_approval_and_leaves_the_summary_incomplete(verdict):
    """"Do not approve" names the word and means the opposite; with the
    problems written as prose the summary must stay for the agent to read,
    not become a zero-finding review (PR #121 review)."""
    body = f"## Code review — PR #9\n\nThe retry loop in `net/retry.go` never backs off.\n\n{verdict}\n<!-- review:complete -->"
    parsed = parse_summary_comment(body)

    assert parsed["approving"] is False
    assert parsed["findings"] == []
    assert parsed["open_findings"] is None
    assert parsed["complete"] is False


@pytest.mark.parametrize("verdict", [
    "**Verdict:** 0 Critical, 0 Warnings, 0 Suggestions — Approve",
    "**Verdict:** Approved",
    "**Verdict**: approve",
    "**APPROVED** ✅",
])
def test_an_affirmative_verdict_still_approves(verdict):
    body = f"## Code review — PR #9\n\nLooks consistent.\n\n{verdict}\n<!-- review:complete -->"
    parsed = parse_summary_comment(body)

    assert parsed["approving"] is True
    assert parsed["open_findings"] == 0
    assert parsed["complete"] is True


def test_a_summary_with_neither_findings_nor_approval_is_incomplete_not_zero():
    parsed = parse_summary_comment("## Code review\n\nFound 3 issues, see the job log.\n\n<!-- review:complete -->")

    assert parsed["findings"] == []
    assert parsed["open_findings"] is None
    assert parsed["complete"] is False


def test_the_actions_tracking_comment_is_not_a_review():
    assert parse_summary_comment(WORKING_COMMENT) is None
    assert review_vendors.summary_review_vendor(WORKING_COMMENT) is None
    assert review_vendors.summary_review_vendor("<!-- linear-linkback -->") is None
    assert review_vendors.summary_review_vendor(CI_SUMMARY) is review_vendors.CLAUDE
    assert review_vendors.summary_review_vendor(ACTION_CLEAN_NOTE) is review_vendors.CLAUDE
    assert review_vendors.summary_review_vendor(CLEAN_REVIEW) is review_vendors.CLAUDE


def test_summary_comments_are_read_for_claude_only_and_only_its_own():
    comments = [
        _comment(WORKING_COMMENT, "2026-10-20T18:38:41Z", comment_id="IC_working"),
        _comment(ACTION_CLEAN_NOTE, "2026-10-20T18:42:10Z", comment_id="IC_clean"),
        _comment(CI_SUMMARY, "2026-10-20T18:43:00Z", author="github-actions", comment_id="IC_other"),
    ]
    pr = _pr(comments=comments)

    assert [c["id"] for c in summary_review_comments(pr, CLAUDE)] == ["IC_clean"]
    assert summary_review_comments(pr, "github-actions") == []
    assert summary_review_comments(pr, "chatgpt-codex-connector") == []
    review_vendors.bind_login("github-actions", "claude")
    assert [c["id"] for c in summary_review_comments(pr, "github-actions")] == ["IC_other"]


def test_summary_findings_become_synthetic_threads_graded_by_the_summary():
    review_vendors.bind_login("github-actions", "claude")
    pr = _pr(comments=[_comment(CI_SUMMARY, "2026-10-21T07:09:01Z", author="github-actions", comment_id="IC_review1")])

    findings = summary_comment_findings(pr, "github-actions")

    assert [f["id"] for f in findings] == ["pr-comment:IC_review1:1", "pr-comment:IC_review1:2"]
    assert [(f["path"], f["line"]) for f in findings] == [
        ("src/jobs/resume_test.go", 19),
        ("src/jobs/resume.go", 54),
    ]
    assert [thread_severity(f) for f in findings] == ["low", "high"]
    assert all(f["isReviewBodyFinding"] and f["isSummaryCommentFinding"] for f in findings)
    assert findings[0]["comments"][0]["author"] == {"login": "github-actions"}
    assert findings[0]["comments"][0]["url"] == PR_URL + "#issuecomment-IC_review1"
    assert fgt.sort_by_severity(list(findings))[0]["line"] == 54


def test_only_the_newest_summary_counts_and_a_later_review_supersedes_it():
    review_vendors.bind_login("github-actions", "claude")
    old = _comment(CI_SUMMARY, "2026-10-21T07:09:01Z", author="github-actions", comment_id="IC_review1")
    new = _comment(CI_SUMMARY_CLEAN, "2026-10-21T07:51:54Z", author="github-actions", comment_id="IC_review2")

    assert summary_comment_findings(_pr(comments=[old, new]), "github-actions") == []
    assert len(summary_comment_findings(_pr(comments=[old]), "github-actions")) == 2

    later_review = _review("", "2026-10-21T08:00:00Z", author="github-actions")
    assert summary_comment_findings(_pr(comments=[old], reviews=[later_review]), "github-actions") == []


# --- the wait -----------------------------------------------------------------


def test_a_clean_note_posted_as_a_comment_ends_the_wait_for_claude_only():
    note = _comment(ACTION_CLEAN_NOTE, "2026-10-20T18:42:10Z")
    pr = _pr(comments=[_comment(WORKING_COMMENT, "2026-10-20T18:38:41Z", comment_id="IC_w"), note])

    assert review_activity_fingerprint(pr, CLAUDE) is not None
    assert review_activity_fingerprint(pr, CLAUDE, after_iso="2026-10-20T18:38:30Z") is not None
    assert review_activity_fingerprint(pr, CLAUDE, after_iso="2026-10-20T18:42:10Z") is None
    # The tracking comment alone is not activity.
    working_only = _pr(comments=[_comment(WORKING_COMMENT, "2026-10-20T18:38:41Z")])
    assert review_activity_fingerprint(working_only, CLAUDE) is None
    # Other vendors keep reading reviews and threads only.
    codex_note = _pr(comments=[_comment(ACTION_CLEAN_NOTE, "2026-10-20T18:42:10Z", author="chatgpt-codex-connector")])
    assert review_activity_fingerprint(codex_note, "chatgpt-codex-connector") is None


def test_the_fingerprint_changes_when_the_summary_is_edited_in_place():
    first = _pr(comments=[_comment(CI_SUMMARY, "2026-10-20T18:42:10Z")])
    edited = _pr(comments=[_comment(CI_SUMMARY_CLEAN, "2026-10-20T18:42:10Z")])

    assert review_activity_fingerprint(first, CLAUDE) != review_activity_fingerprint(edited, CLAUDE)


def test_the_settle_payload_reports_the_summary_comment_time():
    pr = _pr(comments=[_comment(ACTION_CLEAN_NOTE, "2026-10-20T18:42:10Z")])

    assert fgt._latest_submitted_after(pr, CLAUDE, "2026-10-20T18:38:30Z") == "2026-10-20T18:42:10Z"


# --- the overview and the clean gate ------------------------------------------


def test_the_newer_of_head_review_and_summary_comment_is_the_verdict():
    review = _review("", "2026-10-20T18:35:06Z", commit=OLD_HEAD)
    note = _comment(ACTION_CLEAN_NOTE, "2026-10-20T18:42:10Z")
    pr = _pr(reviews=[review], comments=[note], head=NEW_HEAD, committed="2026-10-20T18:37:46Z")

    overview = reviewer_overview_for(pr, CLAUDE)

    assert overview["source"] == "comment"
    assert overview["approving"] is True
    assert overview["open_findings"] == 0
    assert overview["covers_head"] is True
    assert overview["commit"] is None
    assert overview["submitted_at"] == "2026-10-20T18:42:10Z"
    assert clean_blocked_by([], overview, head_review_vendor=True, known_thread_ids=set()) is None

    # A review newer than the note is the verdict instead.
    newer_review = _review(CLEAN_REVIEW, "2026-10-20T18:50:00Z", commit=NEW_HEAD, url=PR_URL + "#pullrequestreview-2")
    pr["reviews"]["nodes"].append(newer_review)
    overview = reviewer_overview_for(pr, CLAUDE)
    assert "source" not in overview
    assert overview["commit"] == NEW_HEAD
    assert overview["approving"] is True


def test_a_summary_older_than_the_head_commit_does_not_cover_the_head():
    stale_note = _comment(ACTION_CLEAN_NOTE, "2026-10-20T18:30:00Z")
    pr = _pr(comments=[stale_note], head=NEW_HEAD, committed="2026-10-20T18:37:46Z")

    overview = reviewer_overview_for(pr, CLAUDE)

    assert overview["covers_head"] is False
    assert clean_blocked_by([], overview, head_review_vendor=True) == "no_review_for_head"
    # Without the head commit's date the newest summary is taken as current.
    assert reviewer_overview_for(_pr(comments=[stale_note], head=NEW_HEAD), CLAUDE)["covers_head"] is True


def test_a_summary_posted_before_the_head_was_pushed_does_not_cover_it():
    """Committed at 09:00, pushed at 11:00 (the head's first check suite):
    a clean note at 10:00 reviewed the previous head (PR #121 review)."""
    checks = [
        {"__typename": "CheckRun", "startedAt": "2026-10-20T11:00:40Z",
         "checkSuite": {"createdAt": "2026-10-20T11:00:05Z"}},
        {"__typename": "StatusContext", "createdAt": "2026-10-20T11:02:00Z"},
    ]
    between = _comment(ACTION_CLEAN_NOTE, "2026-10-20T10:00:00Z")
    after = _comment(ACTION_CLEAN_NOTE, "2026-10-20T11:30:00Z", comment_id="IC_2")

    assert fgt.head_arrived_at(_pr(committed="2026-10-20T09:00:00Z", checks=checks)) == "2026-10-20T11:00:05Z"
    assert reviewer_overview_for(
        _pr(comments=[between], head=NEW_HEAD, committed="2026-10-20T09:00:00Z", checks=checks), CLAUDE
    )["covers_head"] is False
    assert reviewer_overview_for(
        _pr(comments=[between, after], head=NEW_HEAD, committed="2026-10-20T09:00:00Z", checks=checks), CLAUDE
    )["covers_head"] is True
    # A check older than the commit (a rebased head keeps no such check, but
    # a payload could) never moves the boundary backwards.
    early = [{"__typename": "StatusContext", "createdAt": "2026-10-20T08:00:00Z"}]
    assert fgt.head_arrived_at(_pr(committed="2026-10-20T09:00:00Z", checks=early)) == "2026-10-20T09:00:00Z"


def test_claude_has_the_copilot_clean_gate_and_codex_does_not():
    head_review = _review(CLEAN_REVIEW, "2026-10-20T18:41:00Z", commit=NEW_HEAD)
    assert reviewer_overview_for(_pr(reviews=[head_review], head=NEW_HEAD), CLAUDE)["covers_head"] is True
    assert reviewer_overview_for(_pr(reviews=[head_review], head=NEW_HEAD), "chatgpt-codex-connector") is None

    stale = _pr(reviews=[_review(CLEAN_REVIEW, "2026-10-20T18:35:06Z", commit=OLD_HEAD)], head=NEW_HEAD)
    overview = reviewer_overview_for(stale, CLAUDE)
    assert overview["covers_head"] is False
    assert clean_blocked_by([], overview, head_review_vendor=True) == "no_review_for_head"


def test_open_items_the_fetch_cannot_see_block_clean_but_known_ones_do_not():
    pr = _pr(reviews=[_review(REREVIEW_WITH_OPEN_ITEMS, "2026-10-21T01:13:22Z", commit=NEW_HEAD)], head=NEW_HEAD)
    overview = reviewer_overview_for(pr, CLAUDE)

    assert overview["open_findings"] == 2
    assert overview["finding_ids"] == ["4331815546", "4331815536"]
    assert clean_blocked_by([], overview, head_review_vendor=True,
                            known_thread_ids={"4331815546", "4331815536"}) is None
    assert clean_blocked_by([], overview, head_review_vendor=True,
                            known_thread_ids={"4331815546"}) == "overview_reports_open_findings"


# --- discovery ---------------------------------------------------------------


def test_a_ci_job_posting_claudes_summary_is_discovered_bound_to_claude():
    pr = _pr(comments=[
        _comment("<!-- linear-linkback -->", "2026-10-21T06:56:00Z", author="linear", comment_id="IC_l"),
        _comment(CI_SUMMARY, "2026-10-21T07:09:01Z", author="github-actions", comment_id="IC_r"),
    ])

    candidates = reviewer_resolver.discover_candidates(pr, self_login="loop-agent")

    assert [c.to_dict() for c in candidates] == [{
        "login": "github-actions",
        "display_name": "Claude Code (as github-actions)",
        "review_trigger": "@claude",
        "trigger_kind": "comment",
        "source": "comment",
        "vendor": "claude",
    }]


def test_claudes_own_clean_note_is_discovered_without_a_binding():
    pr = _pr(comments=[_comment(ACTION_CLEAN_NOTE, "2026-10-20T18:42:10Z")])

    candidates = reviewer_resolver.discover_candidates(pr, self_login=None)

    assert [(c.login, c.source, c.vendor) for c in candidates] == [("claude", "comment", None)]
    assert "vendor" not in candidates[0].to_dict()


def test_a_login_seen_as_a_review_author_keeps_its_source_and_gains_the_vendor():
    """A job that posts an inline review and a summary under one login is
    still Claude's reviewer; the earlier, stronger source stays (PR #121 review)."""
    pr = _pr(
        reviews=[_review("", "2026-10-21T07:09:00Z", author="github-actions")],
        comments=[_comment(CI_SUMMARY, "2026-10-21T07:09:01Z", author="github-actions", comment_id="IC_r")],
    )

    candidates = reviewer_resolver.discover_candidates(pr, self_login=None)

    assert [(c.login, c.source, c.vendor, c.display_name, c.review_trigger) for c in candidates] == [
        ("github-actions", "review", "claude", "Claude Code (as github-actions)", "@claude"),
    ]


def test_a_login_seen_in_a_thread_keeps_that_source():
    pr = _pr(
        threads=[_thread("t1", "1", "🔴 a finding")],
        comments=[_comment(CLEAN_REVIEW, "2026-10-20T18:42:10Z")],
    )

    candidates = reviewer_resolver.discover_candidates(pr, self_login=None)

    assert [(c.login, c.source) for c in candidates] == [("claude", "thread")]


def test_a_human_or_an_unsignalled_bot_comment_is_not_a_candidate():
    pr = _pr(comments=[
        {"id": "IC_h", "author": {"login": "alice", "__typename": "User"}, "body": CI_SUMMARY, "createdAt": "2026-10-21T07:09:01Z"},
        _comment("Deployed preview to https://preview.example", "2026-10-21T07:10:00Z", author="vercel", comment_id="IC_v"),
    ])

    assert reviewer_resolver.discover_candidates(pr, self_login=None) == []


# --- the re-review request ---------------------------------------------------


def test_the_persisted_claude_selection_posts_the_hosted_review_command(monkeypatch, capsys, tmp_path):
    state = {"acme/widget#159": {"reviewer": reviewer_resolver.make_reviewer_record("claude", source="confirmed")}}
    (tmp_path / "state.json").write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setenv("GGRL_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(request_rereview, "head_already_reviewed", lambda *a, **k: None)
    posted = {}
    monkeypatch.setattr(request_rereview, "post_rereview", lambda repo, pr, phrase, **k: (
        posted.update(phrase=phrase) or {"created_at": "2026-10-20T18:38:30Z", "repo": repo, "pr": pr, "phrase": phrase}
    ))

    assert request_rereview.main(["--repo", "acme/widget", "--pr", "159", "--json"]) == 0

    assert posted["phrase"] == "@claude review"
    assert json.loads(capsys.readouterr().out)["phrase"] == "@claude review"


def test_a_head_claude_already_reviewed_is_not_pinged_again(monkeypatch, capsys):
    monkeypatch.setattr(request_rereview, "current_head", lambda *a, **k: NEW_HEAD)
    monkeypatch.setattr(
        request_rereview, "_all_reviews",
        lambda *a, **k: [
            {"user": {"login": "claude[bot]"}, "state": "COMMENTED", "commit_id": OLD_HEAD, "submitted_at": "2026-10-20T18:35:06Z"},
            {"user": {"login": "claude[bot]"}, "state": "COMMENTED", "commit_id": NEW_HEAD, "submitted_at": "2026-10-20T18:41:00Z"},
        ],
    )
    monkeypatch.setattr(
        request_rereview, "post_rereview",
        lambda *a, **k: pytest.fail("the head is already reviewed; nothing may be posted"),
    )

    rc = request_rereview.main([
        "--repo", "acme/widget", "--pr", "159", "--reviewer-login", "claude",
        "--expect-head", NEW_HEAD, "--json",
    ])

    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["status"] == "already_reviewed_head"
    assert payload["posted"] is False
    assert payload["head"] == NEW_HEAD


def test_the_dedupe_matches_the_selected_login_not_the_vendor(monkeypatch, capsys):
    """Hosted Claude reviewed the head as claude[bot]; the selected reviewer is
    the CI job bound as github-actions, which has not. The fetch filters by
    that login, so the ping must go out (PR #121 review)."""
    monkeypatch.setattr(request_rereview, "current_head", lambda *a, **k: NEW_HEAD)
    monkeypatch.setattr(
        request_rereview, "_all_reviews",
        lambda *a, **k: [
            {"user": {"login": "claude[bot]"}, "state": "COMMENTED", "commit_id": NEW_HEAD, "submitted_at": "2026-10-20T18:41:00Z"},
        ],
    )
    posted = {}
    monkeypatch.setattr(request_rereview, "post_rereview", lambda repo, pr, phrase, **k: (
        posted.update(phrase=phrase) or {"created_at": "2026-10-20T18:50:00Z", "repo": repo, "pr": pr, "phrase": phrase}
    ))

    assert request_rereview.main([
        "--repo", "acme/widget", "--pr", "159",
        "--reviewer-login", "github-actions", "--reviewer-vendor", "claude", "--json",
    ]) == 0
    assert posted["phrase"] == "@claude review"
    capsys.readouterr()

    # The job's own head review, under either REST spelling, does dedupe.
    for spelling in ("github-actions[bot]", "GitHub-Actions"):
        monkeypatch.setattr(
            request_rereview, "_all_reviews",
            lambda *a, _s=spelling, **k: [
                {"user": {"login": _s}, "state": "COMMENTED", "commit_id": NEW_HEAD, "submitted_at": "2026-10-20T18:41:00Z"},
            ],
        )
        monkeypatch.setattr(request_rereview, "post_rereview", lambda *a, **k: pytest.fail("already reviewed"))
        assert request_rereview.main([
            "--repo", "acme/widget", "--pr", "159",
            "--reviewer-login", "github-actions", "--reviewer-vendor", "claude", "--json",
        ]) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "already_reviewed_head"


def test_a_dismissed_or_stale_claude_review_does_not_block_the_ping(monkeypatch, capsys):
    monkeypatch.setattr(request_rereview, "current_head", lambda *a, **k: NEW_HEAD)
    monkeypatch.setattr(
        request_rereview, "_all_reviews",
        lambda *a, **k: [
            {"user": {"login": "claude[bot]"}, "state": "COMMENTED", "commit_id": OLD_HEAD, "submitted_at": "2026-10-20T18:35:06Z"},
            {"user": {"login": "claude[bot]"}, "state": "DISMISSED", "commit_id": NEW_HEAD, "submitted_at": "2026-10-20T18:41:00Z"},
            {"user": {"login": "alice"}, "state": "APPROVED", "commit_id": NEW_HEAD, "submitted_at": "2026-10-20T18:48:52Z"},
        ],
    )
    posted = {}
    monkeypatch.setattr(request_rereview, "post_rereview", lambda repo, pr, phrase, **k: (
        posted.update(phrase=phrase) or {"created_at": "2026-10-20T18:50:00Z", "repo": repo, "pr": pr, "phrase": phrase}
    ))

    assert request_rereview.main([
        "--repo", "acme/widget", "--pr", "159", "--reviewer-login", "claude", "--json",
    ]) == 0
    assert posted["phrase"] == "@claude review"


def test_an_unreadable_head_state_still_pings_rather_than_stalling(monkeypatch, capsys):
    monkeypatch.setattr(request_rereview, "current_head", lambda *a, **k: None)
    posted = {}
    monkeypatch.setattr(request_rereview, "post_rereview", lambda repo, pr, phrase, **k: (
        posted.update(phrase=phrase) or {"created_at": "2026-10-20T18:50:00Z", "repo": repo, "pr": pr, "phrase": phrase}
    ))

    assert request_rereview.main(["--repo", "acme/widget", "--pr", "159", "--reviewer-login", "claude"]) == 0
    assert posted["phrase"] == "@claude review"


def test_codex_pings_never_read_reviews_for_a_head_dedupe(monkeypatch, capsys):
    monkeypatch.setattr(
        request_rereview, "_all_reviews",
        lambda *a, **k: pytest.fail("Codex reviews name no commit; nothing to dedupe on"),
    )
    monkeypatch.setattr(request_rereview, "current_head", lambda *a, **k: pytest.fail("no head read either"))
    posted = {}
    monkeypatch.setattr(request_rereview, "post_rereview", lambda repo, pr, phrase, **k: (
        posted.update(phrase=phrase) or {"created_at": "2026-10-20T18:50:00Z", "repo": repo, "pr": pr, "phrase": phrase}
    ))

    assert request_rereview.main(["--repo", "acme/widget", "--pr", "159", "--reviewer-login", "chatgpt-codex-connector"]) == 0
    assert posted["phrase"] == "@codex review"


# --- a CI job that posts summaries: head dedupe and push reviews ---------------

ARRIVED = "2026-01-05T12:00:40Z"
CHECKS = [{"__typename": "CheckRun", "startedAt": ARRIVED, "checkSuite": {"createdAt": ARRIVED}}]
CI_ARGS = ["--repo", "acme/widget", "--pr", "7", "--reviewer-login", "github-actions",
           "--reviewer-vendor", "claude", "--expect-head", NEW_HEAD, "--json"]


def _ci_summary(created_at, comment_id):
    return _comment(CI_SUMMARY_CLEAN, created_at, author="github-actions", comment_id=comment_id)


def _ping(created_at, comment_id, body="@claude review"):
    return {**_comment(body, created_at, author="loop-agent", comment_id=comment_id),
            "author": {"login": "loop-agent", "__typename": "User"}}


def _ci_request(monkeypatch, comments, rollup_state=None):
    monkeypatch.setattr(request_rereview, "current_head", lambda *a, **k: NEW_HEAD)
    monkeypatch.setattr(request_rereview, "_all_reviews", lambda *a, **k: [])
    pull = _pr(comments=comments, head=NEW_HEAD, committed="2026-01-05T12:00:24Z", checks=CHECKS)
    if rollup_state:
        pull["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["state"] = rollup_state
    monkeypatch.setattr(request_rereview, "read_summary_pull_request", lambda *a, **k: pull)
    posted = []
    monkeypatch.setattr(request_rereview, "post_rereview", lambda repo, pr, phrase, **k: (
        posted.append(phrase) or {"created_at": "2026-01-05T12:01:00Z", "repo": repo, "pr": pr, "phrase": phrase}
    ))
    return posted


def _push_waits():
    logged = request_rereview.loop_state.read_request_log("acme/widget", 7) or []
    return [item for item in logged if item.get("via") == "push"]


def test_a_ci_summary_covering_the_head_is_not_pinged_again(monkeypatch, capsys):
    """The CI job posts comments, never reviews, so the head dedupe that read
    only reviews could not fire: every cycle pinged a head the push-triggered
    run had already reviewed."""
    posted = _ci_request(monkeypatch, [_ci_summary("2026-01-05T12:02:11Z", "IC_new")])

    assert request_rereview.main(CI_ARGS) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "already_reviewed_head"
    assert payload["head"] == NEW_HEAD
    assert posted == []


def test_a_summary_of_the_previous_head_does_not_cover_the_new_one(monkeypatch, capsys):
    posted = _ci_request(monkeypatch, [_ci_summary("2026-01-05T12:00:30Z", "IC_old")])

    assert request_rereview.main(CI_ARGS) == 0

    assert posted == ["@claude review"]
    assert _push_waits() == []


def test_a_ci_job_that_reviews_every_push_is_waited_for_not_pinged(monkeypatch, capsys):
    """Two summaries no trigger asked for: the repository reviews every push.
    A ping then only starts a second, interactive Claude run beside the push
    review."""
    history = [_ci_summary("2026-01-05T09:00:00Z", "IC_1"), _ci_summary("2026-01-05T10:00:00Z", "IC_2")]
    posted = _ci_request(monkeypatch, history)

    for _ in range(2):
        assert request_rereview.main(CI_ARGS) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["status"] == "review_pending"
        assert payload["reason"] == "reviews_on_push"
        assert payload["pending_since"] == ARRIVED
        assert payload["posted"] is False
        assert "--wait --after" in payload["message"]

    assert posted == []
    # One cap-countable cycle for the head, however often the agent asks.
    assert [(w["reviewer"], w["head"], w["countable"]) for w in _push_waits()] == [("github-actions", NEW_HEAD, True)]


def test_a_prompted_history_is_not_push_reviewing(monkeypatch, capsys):
    history = [
        _ci_summary("2026-01-05T09:00:00Z", "IC_1"),
        _ping("2026-01-05T09:30:00Z", "IC_p"),
        _ci_summary("2026-01-05T10:00:00Z", "IC_2"),
        # The job's own "comment @claude to re-run" note is not a trigger.
        _comment("⚠️ Review truncated. Comment `@claude` to re-run.", "2026-01-05T10:10:00Z",
                 author="github-actions", comment_id="IC_note"),
    ]
    posted = _ci_request(monkeypatch, history)

    assert request_rereview.main(CI_ARGS) == 0

    assert posted == ["@claude review"]


def test_a_ping_the_action_answered_itself_did_not_prompt_the_next_summary(monkeypatch, capsys):
    """A loop that pings from its first fix never sees two unasked summaries:
    each push review follows a ping. But the ping was answered by the
    action's own finished reply, and the summary after it came from the push."""
    finished = "**Claude finished @loop-agent's task in 1m 02s** —— [View job](https://example.invalid)"
    history = [
        _ci_summary("2026-01-04T08:00:00Z", "IC_open"),
        _ping("2026-01-04T09:00:18Z", "IC_p"),
        _comment(finished, "2026-01-04T09:00:33Z", author="github-actions", comment_id="IC_reply"),
        _ci_summary("2026-01-04T09:01:17Z", "IC_push"),
    ]
    posted = _ci_request(monkeypatch, history)

    assert request_rereview.main(CI_ARGS) == 0

    assert json.loads(capsys.readouterr().out)["reason"] == "reviews_on_push"
    assert posted == []

    # Still running ("Claude Code is working…"): not an answer yet.
    history[2] = _comment(WORKING_COMMENT, "2026-01-04T09:00:33Z", author="github-actions", comment_id="IC_reply")
    posted = _ci_request(monkeypatch, history)
    assert request_rereview.main(CI_ARGS) == 0
    assert posted == ["@claude review"]


PUSH_HISTORY = [_ci_summary("2026-01-05T09:00:00Z", "IC_1"), _ci_summary("2026-01-05T10:00:00Z", "IC_2")]


def _wait_on(head, at):
    request_rereview.loop_state.append_request_log("acme/widget", 7, {
        "reviewer": "github-actions", "at": at, "countable": True, "via": "push", "head": head,
    })


@pytest.mark.parametrize("state", ["SUCCESS", "FAILURE", "ERROR"])
def test_a_push_review_that_never_came_is_pinged_once_the_heads_checks_finished(monkeypatch, capsys, state):
    """The job failed, was cancelled or was skipped: every retry answered
    review_pending for a review nothing was running, so none could start."""
    posted = _ci_request(monkeypatch, PUSH_HISTORY, rollup_state=state)
    _wait_on(NEW_HEAD, "2026-01-05T12:01:00Z")
    monkeypatch.setattr(request_rereview, "utc_now_iso", lambda: "2026-01-05T12:16:00Z")

    assert request_rereview.main(CI_ARGS) == 0

    assert posted == ["@claude review"]
    assert len(_push_waits()) == 1


def test_the_first_request_waits_even_when_the_heads_checks_look_finished(monkeypatch, capsys):
    """Right after a push the job's own check may not exist yet while another
    check already passed: the first request for a head always waits."""
    posted = _ci_request(monkeypatch, PUSH_HISTORY, rollup_state="SUCCESS")

    assert request_rereview.main(CI_ARGS) == 0

    assert json.loads(capsys.readouterr().out)["status"] == "review_pending"
    assert posted == []


def test_a_push_review_wait_expires_after_the_loops_wait_timeout(monkeypatch, capsys):
    posted = _ci_request(monkeypatch, PUSH_HISTORY, rollup_state="PENDING")
    _wait_on(NEW_HEAD, "2026-01-05T12:01:00Z")

    monkeypatch.setattr(request_rereview, "utc_now_iso", lambda: "2026-01-05T12:20:00Z")
    assert request_rereview.main(CI_ARGS) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "review_pending"
    assert posted == []

    monkeypatch.setattr(request_rereview, "utc_now_iso", lambda: "2026-01-05T12:31:01Z")
    assert request_rereview.main(CI_ARGS) == 0
    assert posted == ["@claude review"]


def test_a_push_review_that_already_answered_counts_as_a_cycle(monkeypatch, capsys):
    """A fast job reviews the push before the loop asks: the request answered
    already_reviewed_head and recorded nothing, so cycles reviewed this way
    never reached the cap (four heads against a cap of one)."""
    posted = _ci_request(monkeypatch, [_ci_summary("2026-01-05T09:00:00Z", "IC_open"),
                                       _ci_summary("2026-01-05T12:02:11Z", "IC_push")])
    stamps = []
    monkeypatch.setattr(request_rereview, "stamp_cycle", lambda repo, pr, request_id, **k: stamps.append(request_id))

    for _ in range(2):
        assert request_rereview.main(CI_ARGS) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "already_reviewed_head"

    assert posted == []
    assert [(w["reviewer"], w["head"], w["countable"]) for w in _push_waits()] == [("github-actions", NEW_HEAD, True)]
    assert stamps == [None]


@pytest.mark.parametrize("history", [
    # The PR's opening review is cycle 0, free.
    [_ci_summary("2026-01-05T12:02:11Z", "IC_open")],
    # A review a ping asked for: the ping is what counts.
    [_ci_summary("2026-01-05T09:00:00Z", "IC_open"), _ping("2026-01-05T12:01:00Z", "IC_p"),
     _ci_summary("2026-01-05T12:02:11Z", "IC_asked")],
])
def test_the_opening_review_and_a_requested_review_are_not_push_cycles(monkeypatch, capsys, history):
    _ci_request(monkeypatch, history)

    assert request_rereview.main(CI_ARGS) == 0

    assert json.loads(capsys.readouterr().out)["status"] == "already_reviewed_head"
    assert _push_waits() == []


def test_push_review_waits_count_toward_the_cap(monkeypatch, capsys):
    history = [_ci_summary("2026-01-05T09:00:00Z", "IC_1"), _ci_summary("2026-01-05T10:00:00Z", "IC_2")]
    _ci_request(monkeypatch, history)
    monkeypatch.setattr(request_rereview, "effective_cap", lambda *a: 3)
    monkeypatch.setattr(request_rereview, "count_agent_pings", lambda *a, **k: 1)
    for index, head in enumerate((OLD_HEAD, "c0ffee" + "0" * 34)):
        request_rereview.loop_state.append_request_log("acme/widget", 7, {
            "reviewer": "github-actions", "at": f"2026-01-05T0{index}:00:00Z",
            "countable": True, "via": "push", "head": head,
        })

    assert request_rereview.main(CI_ARGS) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "capped"
    assert payload["rereviews_used"] == 3


def test_the_fetch_counts_push_review_waits_like_requests():
    pr = _pr(comments=[_ping("2026-01-05T09:30:00Z", "IC_p")])
    review_vendors.bind_login("github-actions", "claude")

    counted = fgt.rereview_requests(
        pr, "loop-agent", review_trigger_mention="@claude", reviewer_login="github-actions",
        push_review_waits=["2026-01-05T12:00:41Z"],
    )

    assert len(counted) == 2


def test_a_bound_login_given_on_the_command_line_posts_claudes_command(monkeypatch, capsys):
    monkeypatch.setattr(request_rereview, "head_already_reviewed", lambda *a, **k: None)
    posted = {}
    monkeypatch.setattr(request_rereview, "post_rereview", lambda repo, pr, phrase, **k: (
        posted.update(phrase=phrase) or {"created_at": "2026-10-21T07:39:00Z", "repo": repo, "pr": pr, "phrase": phrase}
    ))

    assert request_rereview.main([
        "--repo", "acme/widget", "--pr", "42",
        "--reviewer-login", "github-actions", "--reviewer-vendor", "claude", "--json",
    ]) == 0
    assert posted["phrase"] == "@claude review"


def test_the_persisted_binding_is_restored_by_the_request_script(monkeypatch, capsys, tmp_path):
    record = reviewer_resolver.make_reviewer_record("github-actions", source="confirmed", vendor="claude")
    review_vendors.unbind_all()
    state = {"acme/widget#42": {"reviewer": record}}
    (tmp_path / "state.json").write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setenv("GGRL_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(request_rereview, "head_already_reviewed", lambda *a, **k: None)
    posted = {}
    monkeypatch.setattr(request_rereview, "post_rereview", lambda repo, pr, phrase, **k: (
        posted.update(phrase=phrase) or {"created_at": "2026-10-21T07:39:00Z", "repo": repo, "pr": pr, "phrase": phrase}
    ))

    assert request_rereview.main(["--repo", "acme/widget", "--pr", "42", "--json"]) == 0
    assert posted["phrase"] == "@claude review"


def test_a_vendor_without_a_login_or_an_unknown_vendor_is_an_argument_error(capsys):
    assert request_rereview.main(["--repo", "acme/widget", "--pr", "1", "--reviewer-vendor", "claude"]) == 2
    assert "--reviewer-login" in capsys.readouterr().err
    assert request_rereview.main([
        "--repo", "acme/widget", "--pr", "1", "--reviewer-login", "github-actions", "--reviewer-vendor", "nope",
    ]) == 2
    assert "unknown reviewer vendor" in capsys.readouterr().err


# --- summaries without the marker or the Verdict label -------------------------
#
# Recorded 2026-11-29 from two CI jobs running Claude Code's code-review skill
# as github-actions[bot], prose shortened and names replaced. Neither job ends
# its summary with ``<!-- review:complete -->`` or labels its verdict line, and
# one posts each finding inline and only the tally in the summary.

TALLY_SUMMARIES = [
    ("**0 Critical, 0 Warnings, 0 Suggestions** — Approve\n\nThe change is well tested.", 0),
    ("**0 Critical, 0 Warnings, 0 Suggestions** — ✅ Approve", 0),
    ("**Review Complete: 0 Critical, 0 Warnings, 0 Suggestions**\n\nNothing to add.", 0),
    ("**Code Review Complete**: 0 critical, 0 warnings, 0 suggestions — APPROVE", 0),
    ("**0** Critical, **0** Warnings, **0** Suggestions — ✅ **Approve**", 0),
    ("No issues found (0 Critical, 0 Warnings, 0 Suggestions) — approve\n", 0),
    ("0 critical, 0 warnings, 1 suggestion — comment\n", 1),
    ("**Code Review Summary**: 0 critical, 2 warnings, 0 suggestions — **comment**", 2),
    ("**0 Critical** | **3 Warnings** | **0 Suggestions**\n\n**Verdict**: Comment", 3),
    ("**Review Complete: 0 critical, 1 warning, 0 suggestions**\n\nVerdict: **Comment**", 1),
    ("<!-- claude-schema-review-summary -->\n\n**Schema Review: 1 Critical, 0 Warnings, "
     "0 Suggestions**", 1),
]


@pytest.mark.parametrize(("body", "count"), TALLY_SUMMARIES)
def test_a_tally_line_names_a_review_summary_and_its_count(body, count):
    assert review_vendors.summary_review_vendor(body) is review_vendors.CLAUDE
    assert fgt.summary_verdict_tally(body) == count
    parsed = parse_summary_comment(body)
    assert parsed["declared_findings"] == count
    # Zero counted is a clean review; more than the summary lists is not
    # complete until the findings are found (inline, see below).
    assert parsed["complete"] is (count == 0)
    assert parsed["open_findings"] == (0 if count == 0 else None)


@pytest.mark.parametrize("body", [
    "The build reported 0 critical vulnerabilities.",
    "## CVE gate: WOULD BLOCK\n\n| image | critical | high |\n| api | 0 | 2 |",
    "Coverage: 3 warnings in the log, see the run.",
    "1 warning, 0 critical",  # not a review's order
])
def test_prose_that_mentions_a_grade_is_not_a_review_summary(body):
    assert review_vendors.summary_review_vendor(body) is None
    assert parse_summary_comment(body) is None


def test_a_jobs_own_review_marker_names_a_review_summary():
    body = "<!-- claude-schema-review-summary -->\n\nNo schema changes — nothing to review."
    assert review_vendors.summary_review_vendor(body) is review_vendors.CLAUDE
    parsed = parse_summary_comment(body)
    assert parsed["approving"] is True
    assert parsed["open_findings"] == 0 and parsed["complete"] is True


def test_a_labelled_verdict_line_still_wins_over_a_tally_elsewhere():
    body = (
        "Earlier run: 0 Critical, 5 Warnings, 0 Suggestions.\n\n"
        "**Verdict:** 0 Critical, 1 Warning, 0 Suggestions — Comment\n<!-- review:complete -->"
    )
    assert fgt.summary_verdict_tally(body) == 1


def test_an_unlabelled_tally_line_can_approve():
    assert fgt.summary_approves("**0 Critical, 0 Warnings, 0 Suggestions** — Approve") is True
    assert fgt.summary_approves("**0 Critical, 2 Warnings, 0 Suggestions** — Comment") is False
    assert fgt.summary_approves("1 Critical, 0 Warnings, 0 Suggestions — do not approve") is False


@pytest.mark.parametrize("body", [
    "No issues found. The change is well covered by tests.",
    "**No issues found**\n\nThis PR adds text blocks to dashboards.",
    "**Code Review Complete**: ✅ No issues found\n\nThis PR implements CSV export.",
])
def test_a_clean_opening_is_a_review_only_from_the_selected_reviewer(body):
    # Any bot can open a comment with "No issues found": it does not name a
    # reviewer in discovery, but the chosen reviewer's own comment is its review.
    assert review_vendors.summary_review_vendor(body) is None
    assert review_vendors.summary_review_vendor(body, selected=True) is review_vendors.CLAUDE
    parsed = parse_summary_comment(body)
    assert parsed["approving"] is True and parsed["open_findings"] == 0


def test_a_clean_opening_deep_in_a_comment_is_not_a_review():
    body = "Deploy preview is ready.\n\n" + "x" * 80 + "\n\nLighthouse: no issues found."
    assert review_vendors.summary_review_vendor(body, selected=True) is None


def test_discovery_offers_the_ci_job_from_a_tally_only_summary():
    pull = _pr(comments=[_comment(
        "**0 Critical, 0 Warnings, 0 Suggestions** — Approve", "2026-11-29T10:00:00Z",
        author="github-actions",
    )])
    candidates = reviewer_resolver.discover_candidates(pull, self_login=None)
    assert [(c.login, c.vendor) for c in candidates] == [("github-actions", "claude")]


# --- inline grades and the summary's count --------------------------------------

@pytest.mark.parametrize(("body", "severity"), [
    ("**Warning**: Label should use Title Case per the style guide.", "medium"),
    ("**Suggestion:** This comment could be shortened.", "low"),
    ("⛔ **Critical: This migration would run out of order.**\n\nTimestamp is behind main.", "critical"),
    ("⚠️ **Warning: Suspicious timestamp ending**", "medium"),
    ("**Nit**: trailing space", "low"),
])
def test_an_inline_comment_that_opens_with_its_grade_is_graded(body, severity):
    assert severity_in_text(body) == severity
    assert thread_severity({"comments": [{"body": body}]}) == severity


@pytest.mark.parametrize("body", [
    "**Low** risk of regression here.",       # no colon: rates nothing
    "**Note**: unrelated to this change.",      # not a grade
    "Consider this. **Warning**: later in the text.",
])
def test_bold_text_that_is_not_a_leading_grade_stays_ungraded(body):
    assert severity_in_text(body) == "unknown"


def _inline(thread_id, discussion_id, created_at, body="**Warning**: fix the label", resolved=False):
    thread = _thread(thread_id, discussion_id, body, author="github-actions")
    thread["isResolved"] = resolved
    thread["comments"]["nodes"][0]["createdAt"] = created_at
    return thread


@pytest.fixture
def ci_reviewer():
    review_vendors.bind_login("github-actions", "claude")
    yield "github-actions"
    review_vendors.unbind_all()


def test_inline_threads_account_for_the_findings_a_summary_only_counts(ci_reviewer):
    """The job posts each finding on its line and the tally in the summary:
    two warnings counted, two threads opened in this round."""
    pull = _pr(
        comments=[_comment("**Code Review Summary**: 0 critical, 2 warnings, 0 suggestions — comment",
                           "2026-11-29T10:05:00Z", author=ci_reviewer)],
        threads=[_inline("T1", 11, "2026-11-29T10:04:10Z", resolved=True),
                 _inline("T2", 12, "2026-11-29T10:04:20Z", resolved=True)],
        head=NEW_HEAD, committed="2026-11-29T10:00:00Z",
    )
    overview = reviewer_overview_for(pull, ci_reviewer)

    assert overview["complete"] is True
    assert overview["open_findings"] == 2
    assert overview["finding_ids"] == ["11", "12"]
    # Both threads are on the PR and resolved: the count is accounted for.
    assert clean_blocked_by([], overview, head_review_vendor=True,
                            known_thread_ids={"11", "12"}) is None


def test_a_count_with_too_few_inline_threads_stays_unread(ci_reviewer):
    pull = _pr(
        comments=[_comment("0 critical, 2 warnings, 0 suggestions — comment",
                           "2026-11-29T10:05:00Z", author=ci_reviewer)],
        threads=[_inline("T1", 11, "2026-11-29T10:04:10Z")],
        head=NEW_HEAD, committed="2026-11-29T10:00:00Z",
    )
    overview = reviewer_overview_for(pull, ci_reviewer)

    assert overview["complete"] is False
    assert clean_blocked_by([], overview, head_review_vendor=True,
                            known_thread_ids={"11"}) == "overview_unparseable"


def test_a_finding_listed_and_posted_inline_is_counted_once(ci_reviewer):
    """One warning and one suggestion counted; the summary lists the
    suggestion and the job also posted it on its line. The warning was never
    fetched, so the count is not accounted for."""
    inline = _inline("T1", 11, "2026-11-29T10:04:10Z", body="**Suggestion**: rename the helper")
    path = inline.get("path") or inline["comments"]["nodes"][0].get("path")
    line = inline.get("line") or inline["comments"]["nodes"][0].get("line")
    assert path and isinstance(line, int)
    summary = (
        "0 critical, 1 warning, 1 suggestion — comment\n\n"
        f"- `{path}:{line}` — **Suggestion:** rename the helper"
    )
    pull = _pr(
        comments=[_comment(summary, "2026-11-29T10:05:00Z", author=ci_reviewer)],
        threads=[inline], head=NEW_HEAD, committed="2026-11-29T10:00:00Z",
    )
    assert len(parse_summary_comment(summary)["findings"]) == 1
    overview = reviewer_overview_for(pull, ci_reviewer)

    assert overview["complete"] is False
    assert clean_blocked_by([], overview, head_review_vendor=True,
                            known_thread_ids={"11"}) == "overview_unparseable"


def test_distinct_finding_count_merges_what_a_summary_repeats():
    count = fgt._distinct_finding_count
    listed = {"path": "src/a.py", "line": 7}
    unlocated = {"path": "(review comment)", "line": None}
    assert count([], [("11", "src/a.py", 7), ("12", "src/b.py", 3)]) == 2
    assert count([listed], [("11", "src/a.py", 7)]) == 1
    assert count([listed], [("11", "src/a.py", 9)]) == 2
    assert count([{"path": "src/a.py", "line": None}], [("11", "src/a.py", 9)]) == 1
    # A finding with no location could be the thread: it is not a second one.
    assert count([unlocated], [("11", "src/a.py", 7)]) == 1
    assert count([unlocated, unlocated], [("11", "src/a.py", 7)]) == 2


def test_conflicting_unlabelled_tallies_take_the_larger_count():
    body = (
        "Previous run: 0 Critical, 0 Warnings, 0 Suggestions\n\n"
        "Current run: 0 Critical, 1 Warning, 0 Suggestions — Request changes\n"
    )
    assert fgt.summary_verdict_tally(body) == 1
    parsed = parse_summary_comment(body)
    assert parsed["declared_findings"] == 1
    assert parsed["complete"] is False


def test_threads_of_an_earlier_round_do_not_account_for_this_rounds_count(ci_reviewer):
    pull = _pr(
        comments=[
            _comment("0 critical, 1 warning, 0 suggestions — comment",
                     "2026-11-29T09:05:00Z", author=ci_reviewer, comment_id="IC_old"),
            _comment("0 critical, 1 warning, 0 suggestions — comment",
                     "2026-11-29T10:05:00Z", author=ci_reviewer, comment_id="IC_new"),
        ],
        threads=[_inline("T1", 11, "2026-11-29T09:04:00Z")],  # the first round's
        head=NEW_HEAD, committed="2026-11-29T10:00:00Z",
    )
    assert reviewer_overview_for(pull, ci_reviewer)["complete"] is False


def test_someone_elses_thread_does_not_account_for_the_count(ci_reviewer):
    human = _inline("T1", 11, "2026-11-29T10:04:10Z")
    human["comments"]["nodes"][0]["author"] = {"login": "a-maintainer", "__typename": "User"}
    pull = _pr(
        comments=[_comment("0 critical, 1 warning, 0 suggestions — comment",
                           "2026-11-29T10:05:00Z", author=ci_reviewer)],
        threads=[human], head=NEW_HEAD, committed="2026-11-29T10:00:00Z",
    )
    assert reviewer_overview_for(pull, ci_reviewer)["complete"] is False


# --- a sticky summary, rewritten on every push ----------------------------------

STICKY_CLEAN = "<!-- claude-schema-review-summary -->\n\n**0 Critical, 0 Warnings, 0 Suggestions** — Approve"


def _sticky(body, created_at, edited_at, comment_id="IC_sticky"):
    return {**_comment(body, created_at, author="github-actions", comment_id=comment_id),
            "lastEditedAt": edited_at}


def test_an_edited_summary_is_as_new_as_its_edit(ci_reviewer):
    """One comment, created on the first push and rewritten on the second:
    by its creation time it would never cover the new head."""
    pull = _pr(
        comments=[_sticky(STICKY_CLEAN, "2026-11-26T14:30:56Z", "2026-11-26T15:31:57Z")],
        head=NEW_HEAD, committed="2026-11-26T15:29:09Z",
    )
    overview = reviewer_overview_for(pull, ci_reviewer)

    assert overview["covers_head"] is True
    assert overview["submitted_at"] == "2026-11-26T15:31:57Z"
    assert clean_blocked_by([], overview, head_review_vendor=True) is None


def test_an_unedited_summary_of_the_previous_head_still_does_not_cover_the_new_one(ci_reviewer):
    pull = _pr(
        comments=[_sticky(STICKY_CLEAN, "2026-11-26T14:30:56Z", None)],
        head=NEW_HEAD, committed="2026-11-26T15:29:09Z",
    )
    overview = reviewer_overview_for(pull, ci_reviewer)
    assert overview["covers_head"] is False
    assert clean_blocked_by([], overview, head_review_vendor=True) == "no_review_for_head"


def test_an_edit_ends_a_wait_anchored_after_the_comments_creation(ci_reviewer):
    pull = _pr(comments=[_sticky(STICKY_CLEAN, "2026-11-26T14:30:56Z", "2026-11-26T15:31:57Z")])
    assert review_activity_fingerprint(pull, ci_reviewer, after_iso="2026-11-26T15:30:00Z")
    assert review_activity_fingerprint(pull, ci_reviewer, after_iso="2026-11-26T15:32:00Z") is None


def test_a_rewritten_summarys_findings_are_not_the_previous_pushs(ci_reviewer):
    finding = (
        "<!-- claude-schema-review-summary -->\n\n"
        "`db/1_a/up.sql:3` — **Warning:** takes a lock without a timeout.\n\n"
        "**0 Critical, 1 Warning, 0 Suggestions** — Comment"
    )
    first = _pr(comments=[_sticky(finding, "2026-11-26T14:30:56Z", None)])
    second = _pr(comments=[_sticky(finding, "2026-11-26T14:30:56Z", "2026-11-26T15:31:57Z")])
    (before,), (after,) = summary_comment_findings(first, ci_reviewer), summary_comment_findings(second, ci_reviewer)
    assert before["id"] != after["id"]
    assert before["reviewerSeverity"] == after["reviewerSeverity"] == "medium"


def test_a_rewritten_summary_covering_the_head_is_not_pinged(monkeypatch, capsys):
    sticky = _sticky(STICKY_CLEAN, "2026-01-05T11:00:00Z", "2026-01-05T12:02:11Z")
    posted = _ci_request(monkeypatch, [sticky])

    assert request_rereview.main(CI_ARGS) == 0

    assert json.loads(capsys.readouterr().out)["status"] == "already_reviewed_head"
    assert posted == []


def test_a_summary_rewritten_unasked_shows_the_repository_reviews_every_push():
    """Created by one run and rewritten by another with no trigger between:
    two unasked reviews, so a ping would only start a second run."""
    sticky = _sticky(STICKY_CLEAN, "2026-01-05T11:00:00Z", "2026-01-05T11:40:00Z")
    pull = _pr(comments=[sticky], head=NEW_HEAD, committed="2026-01-05T12:00:24Z", checks=CHECKS)
    state = request_rereview.summary_review_state(pull, review_vendors.CLAUDE, login="github-actions")
    assert state["reviews_on_push"] is True
    assert state["covers_head"] is False  # the rewrite predates this head

    asked = _pr(comments=[sticky, _ping("2026-01-05T11:30:00Z", "IC_ping")],
                head=NEW_HEAD, committed="2026-01-05T12:00:24Z", checks=CHECKS)
    state = request_rereview.summary_review_state(asked, review_vendors.CLAUDE, login="github-actions")
    assert state["reviews_on_push"] is False  # the rewrite answered a ping


# --- review follow-ups ------------------------------------------------------------

def test_a_claude_review_that_mentions_a_sunset_is_not_a_refusal():
    body = "Nothing blocking. The legacy endpoint has been sunset.\n\n<!-- bhrv:87bf3c3ca48109a6 -->"
    pull = _pr(reviews=[_review(body, "2026-10-21T10:00:00Z", commit=NEW_HEAD)], head=NEW_HEAD)
    assert parse_claude_overview(body) is not None
    assert fgt.reviewer_refusal(pull, CLAUDE) is None
    assert "refusal" not in reviewer_overview_for(pull, CLAUDE)


def test_both_summary_queries_fetch_the_edit_time():
    # The requester reads its own query: without the field there, a rewritten
    # summary would be dated by its creation and the head pinged again.
    assert "lastEditedAt" in request_rereview.SUMMARY_STATE_QUERY
    assert "lastEditedAt" in fgt.QUERY


def test_a_sticky_summarys_count_is_not_met_by_an_earlier_pushs_threads(ci_reviewer):
    """One comment, rewritten per push, so there is no previous summary to
    start the round at: the head's arrival does. A resolved thread from the
    previous head must not account for the warning this push's review counts."""
    sticky = _sticky("**0 Critical, 1 Warning, 0 Suggestions** — Comment\n<!-- claude-schema-review-summary -->",
                     "2026-11-26T14:30:56Z", "2026-11-26T15:31:57Z")
    earlier = _inline("T1", 11, "2026-11-26T14:30:00Z", resolved=True)  # the first push's
    pull = _pr(comments=[sticky], threads=[earlier], head=NEW_HEAD, committed="2026-11-26T15:29:09Z")
    overview = reviewer_overview_for(pull, ci_reviewer)
    assert overview["complete"] is False
    assert clean_blocked_by([], overview, head_review_vendor=True,
                            known_thread_ids={"11"}) == "overview_unparseable"

    current = _inline("T2", 12, "2026-11-26T15:31:00Z", resolved=True)  # this push's
    pull = _pr(comments=[sticky], threads=[earlier, current], head=NEW_HEAD,
               committed="2026-11-26T15:29:09Z")
    overview = reviewer_overview_for(pull, ci_reviewer)
    assert overview["complete"] is True and overview["finding_ids"] == ["12"]


def test_a_sticky_summary_with_no_known_head_arrival_counts_no_inline_thread(ci_reviewer):
    sticky = _sticky("0 Critical, 1 Warning, 0 Suggestions — Comment",
                     "2026-11-26T14:30:56Z", "2026-11-26T15:31:57Z")
    pull = _pr(comments=[sticky], threads=[_inline("T1", 11, "2026-11-26T15:31:00Z")], head=NEW_HEAD)
    assert reviewer_overview_for(pull, ci_reviewer)["complete"] is False

