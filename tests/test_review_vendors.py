"""Tests for the known-reviewer vendor registry."""

from __future__ import annotations

import review_vendors


def test_codex_vendor_is_known_by_its_graphql_login():
    vendor = review_vendors.vendor_for("chatgpt-codex-connector")

    assert vendor is not None
    assert vendor.display_name == "Codex"
    assert vendor.mention == "@codex"


def test_codex_rereview_phrase_is_the_exact_trigger_codex_accepts():
    vendor = review_vendors.vendor_for("chatgpt-codex-connector")

    assert vendor.rereview_phrase == "@codex review"


def test_bot_suffixed_login_resolves_to_the_same_vendor():
    assert review_vendors.vendor_for("chatgpt-codex-connector[bot]") is review_vendors.CODEX
    assert review_vendors.vendor_for("gemini-code-assist[bot]") is review_vendors.GEMINI


def test_gemini_keeps_its_sentence_shaped_rereview_phrase():
    vendor = review_vendors.vendor_for("gemini-code-assist")

    assert vendor.mention == "@gemini-code-assist"
    assert vendor.rereview_phrase == "@gemini-code-assist please review the latest changes."


def test_vendor_resolves_from_its_mention_too():
    assert review_vendors.vendor_for("@codex") is review_vendors.CODEX
    assert review_vendors.vendor_for("codex") is review_vendors.CODEX


def test_unknown_reviewer_login_has_no_vendor_record():
    assert review_vendors.vendor_for("coderabbitai") is None


def test_codex_does_not_review_until_it_is_pinged():
    assert review_vendors.CODEX.auto_reviews is False
    assert review_vendors.GEMINI.auto_reviews is True


def test_there_is_no_assumed_default_only_a_suggestion():
    """Any assumed vendor is wrong for someone, so the loop asks instead."""
    assert review_vendors.SUGGESTED_VENDOR.auto_reviews is False, (
        "an auto-reviewing suggestion turns 'accept the offer' into a wait"
    )
    assert not review_vendors.is_consumer_tier_retired(
        review_vendors.SUGGESTED_VENDOR.login
    ), "the offered reviewer must be installable on every tier"


def test_gemini_remains_a_fully_supported_reviewer():
    """Only the consumer app was shut down; enterprise tenants are unaffected."""
    gemini = review_vendors.vendor_for("gemini-code-assist")
    assert gemini is not None
    assert gemini.login in review_vendors.KNOWN_VENDORS
    assert gemini.mention == "@gemini-code-assist"
    assert gemini.rereview_phrase
    assert gemini.auto_reviews is True
    assert review_vendors.vendor_for("@gemini-code-assist") is gemini


def test_copilot_vendor_resolves_from_every_login_spelling():
    """GraphQL says copilot-pull-request-reviewer, REST reviews say ...[bot],
    the REST timeline says Copilot, and the handle is @copilot."""
    for name in (
        "copilot-pull-request-reviewer",
        "copilot-pull-request-reviewer[bot]",
        "Copilot",
        "copilot",
        "@copilot",
    ):
        assert review_vendors.vendor_for(name) is review_vendors.COPILOT, name


def test_copilot_is_re_reviewed_by_request_not_by_comment():
    copilot = review_vendors.COPILOT

    assert copilot.display_name == "Copilot"
    assert copilot.trigger_kind == "review_request"
    assert copilot.request_login == "copilot-pull-request-reviewer[bot]"
    assert copilot.rereview_phrase == ""
    assert copilot.auto_reviews is False


def test_comment_vendors_default_to_the_comment_trigger_kind():
    assert review_vendors.CODEX.trigger_kind == "comment"
    assert review_vendors.GEMINI.trigger_kind == "comment"
    assert review_vendors.CODEX.request_login == ""


def test_adding_copilot_did_not_change_the_suggested_vendor():
    assert review_vendors.SUGGESTED_VENDOR is review_vendors.CODEX


# Verbatim: what Copilot submits as its review when the requester has no quota left.
COPILOT_QUOTA_REFUSAL = (
    "Copilot was unable to review this pull request because the user who requested "
    "the review has insufficient remaining quota."
)


def test_copilots_quota_review_is_a_recoverable_refusal():
    assert review_vendors.refusal_kind(COPILOT_QUOTA_REFUSAL) == review_vendors.REFUSAL_QUOTA


def test_refusal_kinds_cover_the_known_wordings():
    assert review_vendors.refusal_kind(
        "You have reached your Codex usage limits for code reviews."
    ) == review_vendors.REFUSAL_QUOTA
    assert review_vendors.refusal_kind(
        "The consumer version of Gemini Code Assist on GitHub has been sunset."
    ) == review_vendors.REFUSAL_WITHDRAWN


def test_a_review_that_reviews_is_not_a_refusal():
    for body in (
        "Copilot reviewed 3 out of 3 changed files in this pull request and generated 2 comments.",
        "Copilot wasn't able to review any files in this pull request.",  # nothing reviewable, not a quota
        "This handler is unable to review the quota header before retrying; add a guard.",
        "",
        None,
    ):
        assert review_vendors.refusal_kind(body) is None, body


def test_a_comment_is_as_new_as_its_last_edit():
    assert review_vendors.comment_posted_at(
        {"createdAt": "2026-11-26T14:30:56Z", "lastEditedAt": "2026-11-26T15:31:57Z"}
    ) == "2026-11-26T15:31:57Z"
    assert review_vendors.comment_posted_at(
        {"createdAt": "2026-11-26T14:30:56Z", "lastEditedAt": None}
    ) == "2026-11-26T14:30:56Z"
    assert review_vendors.comment_posted_at({"createdAt": "2026-11-26T14:30:56Z"}) == "2026-11-26T14:30:56Z"
    assert review_vendors.comment_posted_at({}) == ""


def test_a_review_body_is_a_refusal_only_when_it_is_the_notice_itself():
    assert review_vendors.review_refusal_kind(COPILOT_QUOTA_REFUSAL) == review_vendors.REFUSAL_QUOTA
    # A review that reviews can mention a sunset in passing; it is not a notice.
    long_review = (
        "Nothing blocking. The legacy export endpoint has been sunset, so the fallback "
        "branch is dead code and can go in a follow-up.\n\n" + "Details of the change. " * 30
    )
    assert review_vendors.refusal_kind(long_review) == review_vendors.REFUSAL_WITHDRAWN
    assert review_vendors.review_refusal_kind(long_review) is None
    assert review_vendors.review_refusal_kind(None) is None
    # A short body with the vendor's overview marker is a review, not a notice.
    marked = "Nothing blocking. The legacy endpoint has been sunset.\n\n<!-- bhrv:87bf3c3ca48109a6 -->"
    assert review_vendors.review_refusal_kind(marked) == review_vendors.REFUSAL_WITHDRAWN
    assert review_vendors.review_refusal_kind(marked, review_vendors.CLAUDE) is None
    assert review_vendors.review_refusal_kind(marked, review_vendors.COPILOT) == review_vendors.REFUSAL_WITHDRAWN
    assert review_vendors.review_refusal_kind(COPILOT_QUOTA_REFUSAL, review_vendors.COPILOT) == review_vendors.REFUSAL_QUOTA

