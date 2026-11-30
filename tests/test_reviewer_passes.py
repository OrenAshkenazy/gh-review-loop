"""What each reviewer pass found, and what a wait could not read (issue #124).

- ``record_pass`` keeps one entry per session cycle in the run block, and
  the run record carries them (``passes``), so ``--stats`` can say how many
  passes clean took and how the cap was spent;
- a *late* finding is new on cycle 2+ and sits on a line the loop did not
  change (``late_findings`` → ``[loop] Late findings``);
- a timed-out wait names what the reviewer did post
  (``unread_reviewer_posts`` → ``[loop] wait:``).

No network: payloads are built inline and the sticky receipt write is stubbed
where main() is driven.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

import fetch_gemini_threads as fgt
import loop_state
import metrics
from fetch_gemini_threads import (
    PullRequest,
    late_findings,
    read_run_tracking,
    record_pass,
    unread_reviewer_posts,
)

BOT = "gemini-code-assist"
CODEX = "chatgpt-codex-connector"
COPILOT = "copilot-pull-request-reviewer"
AGENT = "loop-agent"
PR = PullRequest(owner="acme", repo="widget", number=7)
AFTER = "2026-11-06T10:00:00Z"


def _churn(new=0, induced=(), *, compared=False, head_unchanged=False, unplaced=0,
           earlier=0, run_compared=None):
    return {
        "fix_induced": set(induced), "new_findings": new,
        "compared": compared, "head_unchanged": head_unchanged, "unplaced": unplaced,
        "earlier_changes": earlier,
        "run_compared": compared if run_compared is None else run_compared,
    }


# ---------------------------------------------------------------------------
# late_findings
# ---------------------------------------------------------------------------

class TestLateFindings:
    def test_the_opening_review_has_none(self):
        assert late_findings(_churn(4, compared=True), 1) == 0

    def test_new_findings_off_the_changed_lines_are_late(self):
        assert late_findings(_churn(3, {"a"}, compared=True), 2) == 2
        assert late_findings(_churn(3, compared=True), 2) == 3

    def test_all_fix_induced_is_not_late(self):
        assert late_findings(_churn(2, {"a", "b"}, compared=True), 3) == 0

    def test_no_new_findings_is_zero_even_uncompared(self):
        assert late_findings(_churn(0), 2) == 0

    def test_uncompared_heads_are_unknown_not_late(self):
        assert late_findings(_churn(3), 2) is None

    def test_a_re_review_of_the_same_head_is_all_late(self):
        assert late_findings(_churn(3, head_unchanged=True), 2) == 3

    def test_a_missing_cycle_reads_as_the_first(self):
        assert late_findings(_churn(3, compared=True), None) == 0

    def test_a_finding_with_no_line_is_neither_late_nor_fix_induced(self):
        assert late_findings(_churn(3, {"a"}, compared=True, unplaced=1), 2) == 1
        assert late_findings(_churn(2, compared=True, unplaced=2), 2) == 0

    def test_on_an_unchanged_commit_even_an_unplaced_finding_is_late(self):
        assert late_findings(_churn(2, head_unchanged=True, unplaced=2), 2) == 2


def _set_cycle(n):
    def mutate(state):
        entry = state.setdefault("acme/widget#7", {})
        entry.setdefault("run", {})["session_cycle"] = n
    loop_state.mutate_sticky_state(mutate)


class TestHeadUnchanged:
    def test_same_head_in_a_later_cycle_is_flagged(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GGRL_STATE_DIR", str(tmp_path))
        _set_cycle(1)
        first = fgt.track_head_and_fix_induced(PR, {"headRefOid": "a" * 40}, [], new_fingerprints=set())
        assert first["head_unchanged"] is False
        _set_cycle(2)
        again = fgt.track_head_and_fix_induced(PR, {"headRefOid": "a" * 40}, [], new_fingerprints={"x"})
        assert again["head_unchanged"] is True and again["compared"] is False
        assert late_findings(again, 2) == 1

    def test_a_second_fetch_in_the_same_cycle_is_not(self, tmp_path, monkeypatch):
        # Its base is this cycle's own head: a finding it adds may sit on the
        # lines the loop changed before this cycle, and nothing here can tell.
        monkeypatch.setenv("GGRL_STATE_DIR", str(tmp_path))
        _set_cycle(2)
        fgt.track_head_and_fix_induced(PR, {"headRefOid": "b" * 40}, [], new_fingerprints=set())
        again = fgt.track_head_and_fix_induced(PR, {"headRefOid": "b" * 40}, [], new_fingerprints={"x"})
        assert again["head_unchanged"] is False and again["compared"] is False
        assert late_findings(again, 2) is None

    def test_a_new_head_is_not(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GGRL_STATE_DIR", str(tmp_path))
        fgt.track_head_and_fix_induced(PR, {"headRefOid": "a" * 40}, [], new_fingerprints=set())
        monkeypatch.setattr(fgt, "repo_root_for_history", lambda pull_request, cwd=None: None)
        _set_cycle(2)
        moved = fgt.track_head_and_fix_induced(PR, {"headRefOid": "b" * 40}, [], new_fingerprints={"x"})
        assert moved["head_unchanged"] is False


class TestEarlierLoopChanges:
    """Cycle 3+: the last push is not all the loop wrote (Codex, PR #133)."""

    def _t(self, tid, line, body):
        return {"id": tid, "path": "src/x.py", "line": line,
                "comments": [{"author": {"login": BOT}, "body": body}]}

    def _third_cycle(self, monkeypatch, tmp_path, diffs):
        monkeypatch.setenv("GGRL_STATE_DIR", str(tmp_path))
        monkeypatch.setattr(fgt, "repo_root_for_history", lambda pull_request, cwd=None: Path("/repo"))
        calls = []

        def fake_ranges(prev, head, *, cwd):
            calls.append((prev[0], head[0]))
            return diffs.get((prev[0], head[0]))

        monkeypatch.setattr(fgt, "changed_line_ranges", fake_ranges)
        _set_cycle(1)
        fgt.track_head_and_fix_induced(PR, {"headRefOid": "a" * 40}, [], new_fingerprints=set())
        _set_cycle(2)
        fgt.track_head_and_fix_induced(PR, {"headRefOid": "b" * 40}, [], new_fingerprints=set())
        _set_cycle(3)
        on_first_fix = self._t("t1", 10, "about the first fix")
        untouched = self._t("t2", 99, "about the original diff")
        new = {fgt.finding_fingerprint(on_first_fix), fgt.finding_fingerprint(untouched)}
        churn = fgt.track_head_and_fix_induced(
            PR, {"headRefOid": "c" * 40}, [on_first_fix, untouched], new_fingerprints=new,
        )
        return churn, calls

    def test_a_finding_on_an_earlier_cycles_fix_is_not_late(self, tmp_path, monkeypatch):
        churn, calls = self._third_cycle(monkeypatch, tmp_path, {
            ("a", "b"): {"src/x.py": [(10, 10)]},
            ("b", "c"): {"src/x.py": [(20, 20)]},
            ("a", "c"): {"src/x.py": [(10, 10), (20, 20)]},
        })
        assert ("a", "c") in calls
        assert churn["fix_induced"] == set() and churn["earlier_changes"] == 1
        assert churn["run_compared"] is True
        assert late_findings(churn, 3) == 1
        assert read_run_tracking(PR)["first_head_oid"] == "a" * 40

    def test_an_unreadable_run_diff_makes_late_unknown(self, tmp_path, monkeypatch):
        churn, _ = self._third_cycle(monkeypatch, tmp_path, {
            ("a", "b"): {"src/x.py": [(10, 10)]},
            ("b", "c"): {"src/x.py": [(20, 20)]},
        })
        assert churn["compared"] is True and churn["run_compared"] is False
        assert late_findings(churn, 3) is None

    def test_the_second_cycle_needs_no_second_diff(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GGRL_STATE_DIR", str(tmp_path))
        monkeypatch.setattr(fgt, "repo_root_for_history", lambda pull_request, cwd=None: Path("/repo"))
        calls = []
        monkeypatch.setattr(
            fgt, "changed_line_ranges",
            lambda prev, head, *, cwd: calls.append((prev[0], head[0])) or {"src/x.py": [(10, 10)]},
        )
        _set_cycle(1)
        fgt.track_head_and_fix_induced(PR, {"headRefOid": "a" * 40}, [], new_fingerprints=set())
        _set_cycle(2)
        churn = fgt.track_head_and_fix_induced(PR, {"headRefOid": "b" * 40}, [], new_fingerprints=set())
        assert calls == [("a", "b")]
        assert churn["run_compared"] is True and churn["earlier_changes"] == 0

    def test_a_run_in_flight_starts_from_the_previous_head(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GGRL_STATE_DIR", str(tmp_path))
        loop_state.mutate_sticky_state(lambda state: state.update(
            {"acme/widget#7": {"run": {"session_cycle": 3, "last_head_oid": "b" * 40,
                                       "last_head_cycle": 2}}}
        ))
        monkeypatch.setattr(fgt, "repo_root_for_history", lambda pull_request, cwd=None: Path("/repo"))
        monkeypatch.setattr(fgt, "changed_line_ranges", lambda prev, head, *, cwd: {})
        fgt.track_head_and_fix_induced(PR, {"headRefOid": "c" * 40}, [], new_fingerprints=set())
        assert read_run_tracking(PR)["first_head_oid"] == "b" * 40

    def test_late_subtracts_earlier_changes(self):
        assert late_findings(_churn(3, {"a"}, compared=True, earlier=1), 3) == 1
        assert late_findings(_churn(3, compared=True, run_compared=False), 3) is None


class TestUnplacedFindings:
    def _t(self, tid, body, **fields):
        return {"id": tid, "path": "src/x.py", "line": 5,
                "comments": [{"author": {"login": BOT}, "body": body}], **fields}

    def test_no_line_no_path_and_base_side_are_unplaced(self):
        anchored = self._t("t1", "anchored")
        no_line = self._t("t2", "from the review body", line=None)
        no_path = self._t("t3", "no file", path=None)
        left = self._t("t4", "on a deleted line", diffSide="LEFT")
        threads = [anchored, no_line, no_path, left]
        new = {fgt.finding_fingerprint(t) for t in threads}
        assert fgt.unplaced_findings(threads, new_fingerprints=new) == new - {
            fgt.finding_fingerprint(anchored)
        }

    def test_an_original_line_is_an_anchor(self):
        thread = self._t("t1", "moved", line=None, originalLine=9)
        new = {fgt.finding_fingerprint(thread)}
        assert fgt.unplaced_findings([thread], new_fingerprints=new) == set()

    def test_one_anchored_copy_places_the_finding(self):
        loose = self._t("t1", "same text", line=None)
        anchored = self._t("t2", "same text")
        new = {fgt.finding_fingerprint(loose)}
        assert fgt.unplaced_findings([loose, anchored], new_fingerprints=new) == set()

    def test_carried_findings_are_not_counted(self):
        carried = self._t("t1", "old one", line=None)
        assert fgt.unplaced_findings([carried], new_fingerprints=set()) == set()

    def test_the_fetch_keeps_a_lineless_finding_out_of_the_late_count(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GGRL_STATE_DIR", str(tmp_path))
        _set_cycle(1)
        fgt.track_head_and_fix_induced(PR, {"headRefOid": "a" * 40}, [], new_fingerprints=set())
        _set_cycle(2)
        monkeypatch.setattr(fgt, "repo_root_for_history", lambda pull_request, cwd=None: Path("/repo"))
        monkeypatch.setattr(fgt, "changed_line_ranges", lambda prev, head, *, cwd: {"src/x.py": [(40, 41)]})
        anchored = self._t("t1", "anchored")
        loose = self._t("t2", "from the summary", line=None)
        new = {fgt.finding_fingerprint(anchored), fgt.finding_fingerprint(loose)}
        churn = fgt.track_head_and_fix_induced(
            PR, {"headRefOid": "b" * 40}, [anchored, loose], new_fingerprints=new,
        )
        assert churn["compared"] is True and churn["unplaced"] == 1
        assert late_findings(churn, 2) == 1


# ---------------------------------------------------------------------------
# record_pass
# ---------------------------------------------------------------------------

class TestRecordPass:
    def test_one_entry_per_cycle(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GGRL_STATE_DIR", str(tmp_path))
        record_pass(PR, session_cycle=1, findings=4, new=4, fix_induced=0, late=0, requests_used=0)
        passes = record_pass(
            PR, session_cycle=2, findings=3, new=3, fix_induced=1, late=2, requests_used=1,
        )
        assert passes == [
            {"cycle": 1, "new": 4, "fix_induced": 0, "late": 0, "findings": 4, "requests": 0},
            {"cycle": 2, "new": 3, "fix_induced": 1, "late": 2, "findings": 3, "requests": 1},
        ]
        assert read_run_tracking(PR)["passes"] == passes

    def test_a_second_fetch_in_the_cycle_adds_to_its_entry(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GGRL_STATE_DIR", str(tmp_path))
        record_pass(PR, session_cycle=2, findings=3, new=3, fix_induced=1, late=2, requests_used=1)
        passes = record_pass(
            PR, session_cycle=2, findings=4, new=1, fix_induced=0, late=1, requests_used=1,
        )
        assert passes == [
            {"cycle": 2, "new": 4, "fix_induced": 1, "late": 3, "findings": 4, "requests": 1},
        ]

    def test_an_uncompared_fetch_makes_late_unknown_for_the_cycle(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GGRL_STATE_DIR", str(tmp_path))
        record_pass(PR, session_cycle=2, findings=3, new=3, fix_induced=0, late=None, requests_used=1)
        passes = record_pass(
            PR, session_cycle=2, findings=3, new=0, fix_induced=0, late=0, requests_used=1,
        )
        assert passes[0]["late"] is None

    def test_no_cycle_records_nothing(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GGRL_STATE_DIR", str(tmp_path))
        assert record_pass(
            PR, session_cycle=None, findings=1, new=1, fix_induced=0, late=0, requests_used=0,
        ) == []
        assert "passes" not in read_run_tracking(PR)

    def test_a_corrupt_passes_value_is_replaced(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GGRL_STATE_DIR", str(tmp_path))
        loop_state.mutate_sticky_state(
            lambda state: state.update({"acme/widget#7": {"run": {"passes": "oops"}}})
        )
        passes = record_pass(
            PR, session_cycle=1, findings=2, new=2, fix_induced=0, late=0, requests_used=0,
        )
        assert [entry["cycle"] for entry in passes] == [1]


# ---------------------------------------------------------------------------
# metrics: lines, record, stats
# ---------------------------------------------------------------------------

def _record(**overrides):
    record = metrics.build_record(
        repo="acme/widget", pr=7, provider=BOT, findings_fetched=7, fixed_count=7,
        observed_fixed_count=7, remaining_actionable=0, needs_human=0, addressed_by_reply=0,
        cycles_used=2, cycle_cap=3, verification="passed", verification_details=None,
        outcome="clean", outcome_reason="outcome: clean", session_cycle=3,
        started_at="2026-11-06T10:00:00Z", finding_paths=[], judge=None,
        ts="2026-11-06T11:00:00Z",
        passes=overrides.pop("passes", None),
    )
    record.update(overrides)
    return record


PASSES = [
    {"cycle": 1, "findings": 4, "new": 4, "fix_induced": 0, "late": 0, "requests": 0},
    {"cycle": 2, "findings": 3, "new": 3, "fix_induced": 0, "late": 3, "requests": 1},
    {"cycle": 3, "findings": 0, "new": 0, "fix_induced": 0, "late": 0, "requests": 2},
]


class TestLateFindingsLine:
    def test_wording(self):
        line = metrics.format_late_findings_line(late=2, new_findings=3, session_cycle=2)
        assert line.startswith(
            "[loop] Late findings: 2 of 3 new finding(s) are on lines this loop did not change."
        )
        assert "this is not churn" in line

    @pytest.mark.parametrize("late, cycle", [(0, 2), (None, 2), (3, 1), (3, None), ("x", 2)])
    def test_silent_when_nothing_is_late_or_known(self, late, cycle):
        assert metrics.format_late_findings_line(late=late, new_findings=3, session_cycle=cycle) == ""


class TestNormalizePasses:
    def test_drops_what_is_not_a_pass_and_sorts(self):
        assert metrics.normalize_passes([
            {"cycle": 2, "findings": "3", "new": 3, "late": None},
            "junk", {"cycle": 0}, {"new": 1},
            {"cycle": 1, "findings": 4, "new": 4, "fix_induced": True, "late": -2, "requests": 0},
        ]) == [
            {"cycle": 1, "findings": 4, "new": 4, "fix_induced": 0, "late": 0, "requests": 0},
            {"cycle": 2, "findings": 3, "new": 3, "fix_induced": 0, "late": None, "requests": 0},
        ]

    @pytest.mark.parametrize("value", [None, "x", 3, {}, []])
    def test_anything_else_is_no_passes(self, value):
        assert metrics.normalize_passes(value) == []


class TestPassesLine:
    def test_reads_as_the_run_went(self):
        assert metrics.format_passes_line(PASSES) == (
            "New findings per reviewer pass: 4, 3, 0 (3 late, on lines this loop did not change)"
        )

    def test_names_fix_induced_and_late_together(self):
        passes = [PASSES[0], dict(PASSES[1], fix_induced=1, late=2)]
        assert metrics.format_passes_line(passes).endswith(
            "(2 late, on lines this loop did not change; 1 fix-induced)"
        )

    def test_no_note_when_later_passes_found_nothing(self):
        assert metrics.format_passes_line([PASSES[0], PASSES[2]]) == (
            "New findings per reviewer pass: 4, 0"
        )

    def test_one_pass_is_no_line(self):
        assert metrics.format_passes_line(PASSES[:1]) == ""
        assert metrics.format_passes_line(None) == ""


class TestCapNote:
    def _capped(self, passes, **overrides):
        fields = {"cycles_used": 3, "cycle_cap": 3, "outcome": "capped", **overrides}
        return _record(passes=passes, **fields)

    def test_a_cap_spent_on_late_findings_says_so(self):
        note = metrics.format_cap_note(self._capped(PASSES[:2]))
        assert note.startswith("Cap note: the last pass's 3 new finding(s) are all on lines")
        assert "not churn" in note

    def test_silent_below_the_cap(self):
        assert metrics.format_cap_note(_record(passes=PASSES[:2], outcome="human")) == ""

    def test_silent_when_the_last_pass_had_fix_induced_findings(self):
        passes = [PASSES[0], dict(PASSES[1], fix_induced=1, late=2)]
        assert metrics.format_cap_note(self._capped(passes)) == ""

    def test_silent_when_the_last_pass_found_nothing_new(self):
        assert metrics.format_cap_note(self._capped(PASSES)) == ""

    def test_silent_when_the_heads_could_not_be_compared(self):
        passes = [PASSES[0], dict(PASSES[1], late=None)]
        assert metrics.format_cap_note(self._capped(passes)) == ""

    def test_silent_for_clean_and_churn(self):
        assert metrics.format_cap_note(self._capped(PASSES[:2], outcome="clean")) == ""
        assert metrics.format_cap_note(self._capped(PASSES[:2], outcome="churn")) == ""

    def test_silent_without_passes(self):
        assert metrics.format_cap_note(self._capped(None)) == ""


class TestRunSummary:
    def test_record_carries_normalized_passes(self):
        assert _record(passes=PASSES)["passes"] == PASSES
        assert _record()["passes"] == []

    def test_receipt_shows_the_passes_line(self):
        summary = metrics.format_run_summary(_record(passes=PASSES))
        assert "New findings per reviewer pass: 4, 3, 0" in summary

    def test_capped_receipt_puts_the_note_before_the_options(self):
        record = _record(
            passes=PASSES[:2], cycles_used=3, cycle_cap=3, outcome="capped", remaining_actionable=3,
        )
        lines = metrics.format_run_summary(record).splitlines()
        note = next(i for i, line in enumerate(lines) if line.startswith("Cap note:"))
        options = next(i for i, line in enumerate(lines) if line.startswith("Next options"))
        assert note < options

    def test_a_cycle_receipt_has_no_cap_note(self):
        record = _record(passes=PASSES[:2], cycles_used=3, cycle_cap=3, outcome="capped")
        assert "Cap note" not in metrics.format_run_summary(record, terminal=False)

    def test_a_legacy_record_renders_as_before(self):
        record = _record()
        del record["passes"]
        summary = metrics.format_run_summary(record)
        assert "reviewer pass" not in summary and "Cap note" not in summary


class TestStats:
    def test_cap_and_pass_metrics(self):
        records = [
            _record(passes=PASSES, cycles_used=3, cycle_cap=3),          # clean at the cap, 3 passes
            _record(passes=PASSES[:1], cycles_used=0, cycle_cap=3),      # clean, 1 pass
            _record(passes=[PASSES[0], dict(PASSES[1], fix_induced=1, late=2)],
                    cycles_used=3, cycle_cap=3, outcome="capped"),
            _record(passes=[PASSES[0], dict(PASSES[1], late=None)], outcome="human"),
        ]
        stats = metrics.aggregate(records)
        assert stats["clean_runs"] == 2 and stats["clean_at_cap"] == 1
        assert stats["runs_with_passes"] == 4
        assert stats["avg_passes_to_clean"] == 2.0 and stats["clean_runs_with_passes"] == 2
        # The uncompared pass counts toward neither side.
        assert stats["later_new_findings"] == 6
        assert stats["late_findings"] == 5 and stats["fix_induced_findings"] == 1
        text = metrics.format_stats("acme/widget", stats)
        assert "Clean runs that used the whole cap: 1 of 2" in text
        assert "Average reviewer passes to clean: 2.0   (across 2 clean runs that recorded passes)" in text
        assert "New findings on re-review: 6   (5 late, on lines the loop did not change; 1 fix-induced)" in text

    def test_legacy_records_give_the_cap_line_only(self):
        legacy = _record(cycles_used=3, cycle_cap=3)
        del legacy["passes"]
        stats = metrics.aggregate([legacy, _record(passes="corrupt", outcome="capped")])
        assert stats["clean_runs"] == 1 and stats["clean_at_cap"] == 1
        assert stats["runs_with_passes"] == 0 and stats["avg_passes_to_clean"] is None
        text = metrics.format_stats("acme/widget", stats)
        assert "Clean runs that used the whole cap: 1 of 1" in text
        assert "reviewer passes" not in text and "re-review:" not in text

    def test_no_clean_runs_no_cap_line(self):
        text = metrics.format_stats("acme/widget", metrics.aggregate([_record(outcome="human")]))
        assert "whole cap" not in text

    def test_a_zero_cap_run_is_not_at_the_cap(self):
        stats = metrics.aggregate([_record(cycles_used=0, cycle_cap=0)])
        assert stats["clean_at_cap"] == 0

    def test_stats_without_the_new_keys_still_render(self):
        stats = metrics.aggregate([_record()])
        for key in ("clean_runs", "clean_at_cap", "avg_passes_to_clean", "later_new_findings"):
            stats.pop(key)
        assert "Review loop stats" in metrics.format_stats("acme/widget", stats)


# ---------------------------------------------------------------------------
# main(): a second cycle's late findings reach the fetch, the JSON and the receipt
# ---------------------------------------------------------------------------

def _thread(tid, line, body):
    return {
        "id": tid, "isResolved": False, "isOutdated": False, "path": "src/x.py", "line": line,
        "comments": {"nodes": [{
            "author": {"login": BOT, "__typename": "Bot"}, "body": body,
            "url": f"https://x/{tid}", "path": "src/x.py", "line": line,
        }]},
    }


def _payload(head, threads):
    return {
        "number": 7, "url": "https://github.com/acme/widget/pull/7", "headRefOid": head,
        "baseRepository": {"nameWithOwner": "acme/widget"},
        "headRepository": {"nameWithOwner": "acme/widget"},
        "reviewRequests": {"nodes": []}, "reviews": {"nodes": []},
        "timelineItems": {"nodes": []}, "comments": {"nodes": []},
        "commits": {"nodes": []},
        "reviewThreads": {"nodes": threads},
    }


@pytest.fixture
def loop(tmp_path, monkeypatch):
    monkeypatch.setenv("GGRL_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(fgt, "gh_authenticated_login", lambda: AGENT)
    monkeypatch.setattr(fgt, "resolve_pr", lambda arg: PR)
    monkeypatch.setattr(fgt, "resolve_thread", lambda *a, **k: None)
    monkeypatch.setattr(fgt, "repo_root_for_history", lambda pull_request, cwd=None: Path("/repo"))
    state = {"payload": _payload("a" * 40, [_thread("t1", 10, "![high] Use snake_case here.")])}
    monkeypatch.setattr(fgt, "fetch_threads", lambda pr: state["payload"])
    bodies: list[str] = []
    monkeypatch.setattr(
        fgt, "post_or_update_sticky_receipt",
        lambda pr, body, *, dry_run=False: bodies.append(body) or 4242,
    )
    state["bodies"] = bodies
    return state


def _run(monkeypatch, capsys, *extra):
    monkeypatch.setattr(sys, "argv", [
        "fetch_gemini_threads.py", "--pr", PR.url, "--reviewer", BOT, "--reviewer-source",
        "confirmed", "--no-resolve-outdated", "--no-resolve-addressed-by-reply",
        "--judge-mode", "off", *extra,
    ])
    assert fgt.main() == 0
    return capsys.readouterr()


def _second_cycle(loop, monkeypatch, capsys, ranges):
    """Cycle 1 fetch + summary, one posted request, then a new head with two
    new findings (lines 20 and 30) and the first one gone."""
    _run(monkeypatch, capsys)
    _run(monkeypatch, capsys, "--cycle-summary", "--verification", "passed")
    loop_state.append_cycle_stamp("acme/widget", 7, {"at": AFTER, "request_id": "r1"})
    monkeypatch.setattr(fgt, "changed_line_ranges", lambda prev, head, *, cwd: ranges)
    loop["payload"] = _payload("b" * 40, [
        _thread("t2", 20, "![medium] This branch never returns."),
        _thread("t3", 30, "![low] Rename this helper."),
    ])


class TestSecondCycle:
    def test_fetch_prints_the_late_line_and_records_the_pass(self, loop, monkeypatch, capsys):
        _second_cycle(loop, monkeypatch, capsys, {"src/x.py": [(10, 12)]})
        out = _run(monkeypatch, capsys).out
        assert "[loop] Late findings: 2 of 2 new finding(s) are on lines this loop did not change." in out
        assert "[loop] churn" not in out and "Fix-induced" not in out
        assert read_run_tracking(PR)["passes"] == [
            {"cycle": 1, "new": 1, "fix_induced": 0, "late": 0, "findings": 1, "requests": 0},
            {"cycle": 2, "new": 2, "fix_induced": 0, "late": 2, "findings": 2, "requests": 0},
        ]

    def test_json_carries_the_count(self, loop, monkeypatch, capsys):
        _second_cycle(loop, monkeypatch, capsys, {"src/x.py": [(20, 20)]})
        status = json.loads(_run(monkeypatch, capsys, "--format", "json").out)["loopStatus"]
        assert status["lateFindings"] == 1
        assert status["fixInduced"]["count"] == 1 and status["fixInduced"]["churn"] is False

    def test_json_is_null_when_the_heads_cannot_be_compared(self, loop, monkeypatch, capsys):
        _second_cycle(loop, monkeypatch, capsys, None)
        status = json.loads(_run(monkeypatch, capsys, "--format", "json").out)["loopStatus"]
        assert status["lateFindings"] is None
        assert read_run_tracking(PR)["passes"][1]["late"] is None

    def test_first_cycle_is_never_late(self, loop, monkeypatch, capsys):
        result = _run(monkeypatch, capsys, "--format", "json")
        assert json.loads(result.out)["loopStatus"]["lateFindings"] == 0

    def test_all_fix_induced_is_churn_not_late(self, loop, monkeypatch, capsys):
        _second_cycle(loop, monkeypatch, capsys, {"src/x.py": [(20, 30)]})
        out = _run(monkeypatch, capsys).out
        assert "[loop] churn:" in out and "Late findings" not in out

    def test_cycle_receipt_carries_the_late_line_in_the_comment_only(self, loop, monkeypatch, capsys):
        _second_cycle(loop, monkeypatch, capsys, {"src/x.py": [(10, 12)]})
        _run(monkeypatch, capsys)
        result = _run(monkeypatch, capsys, "--cycle-summary", "--verification", "passed")
        assert "[loop] Late findings: 2 of 2" in loop["bodies"][-1]
        assert "New findings per reviewer pass: 1, 2 (2 late" in loop["bodies"][-1]
        assert "Late findings" not in result.out

    def test_a_summary_does_not_open_a_pass(self, loop, monkeypatch, capsys):
        _run(monkeypatch, capsys)
        _run(monkeypatch, capsys, "--cycle-summary", "--verification", "passed")
        assert [entry["cycle"] for entry in read_run_tracking(PR)["passes"]] == [1]

    def test_terminal_record_stores_the_passes(self, loop, monkeypatch, capsys, tmp_path):
        _second_cycle(loop, monkeypatch, capsys, {"src/x.py": [(10, 12)]})
        _run(monkeypatch, capsys)
        _run(monkeypatch, capsys, "--record-run", "--outcome", "human", "--verification", "passed")
        record = json.loads((tmp_path / "runs.jsonl").read_text().splitlines()[-1])
        assert [(e["cycle"], e["new"], e["late"]) for e in record["passes"]] == [(1, 1, 0), (2, 2, 2)]
        assert "passes" not in read_run_tracking(PR)


# ---------------------------------------------------------------------------
# unread_reviewer_posts
# ---------------------------------------------------------------------------

def _comment(login, at, body, *, cid="c1", edited=None):
    return {
        "id": cid, "author": {"login": login}, "createdAt": at, "lastEditedAt": edited,
        "body": body, "url": f"https://github.com/acme/widget/pull/7#issuecomment-{cid}",
    }


def _wait_payload(comments=(), reviews=(), head="c" * 40):
    return {
        "headRefOid": head, "comments": {"nodes": list(comments)},
        "reviews": {"nodes": list(reviews)}, "reviewThreads": {"nodes": []},
        "reviewRequests": {"nodes": []}, "timelineItems": {"nodes": []},
        "commits": {"nodes": []},
    }


class TestUnreadReviewerPosts:
    def test_a_reviewer_comment_after_the_request_is_listed(self):
        payload = _wait_payload([_comment(BOT, "2026-11-06T10:03:00Z", "All good from my side, nothing to add.")])
        assert unread_reviewer_posts(payload, BOT, AFTER) == [{
            "kind": "comment", "at": "2026-11-06T10:03:00Z",
            "url": "https://github.com/acme/widget/pull/7#issuecomment-c1",
            "excerpt": "All good from my side, nothing to add.",
        }]

    def test_older_comments_and_other_authors_are_not(self):
        payload = _wait_payload([
            _comment(BOT, "2026-11-06T09:59:00Z", "from the previous cycle", cid="old"),
            _comment(BOT, AFTER, "at the anchor exactly", cid="edge"),
            _comment(AGENT, "2026-11-06T10:05:00Z", "@gemini-code-assist please review", cid="mine"),
            _comment("some-other-bot", "2026-11-06T10:06:00Z", "coverage 91%", cid="other"),
        ])
        assert unread_reviewer_posts(payload, BOT, AFTER) == []

    def test_an_edit_after_the_request_counts(self):
        payload = _wait_payload([
            _comment(BOT, "2026-11-01T08:00:00Z", "rewritten on this push", edited="2026-11-06T10:04:00Z"),
        ])
        posts = unread_reviewer_posts(payload, BOT, AFTER)
        assert [post["at"] for post in posts] == ["2026-11-06T10:04:00Z"]

    def test_no_anchor_lists_whatever_the_reviewer_said(self):
        payload = _wait_payload([_comment(BOT, "2026-11-01T08:00:00Z", "hello")])
        assert len(unread_reviewer_posts(payload, BOT, None)) == 1

    def test_a_sticky_comment_rewritten_into_a_refusal_is_listed(self):
        # reviewer_refusal reads creation time and misses it, so the wait
        # times out: the unread list must not hide it too.
        body = "You have reached your Codex usage limits for code reviews."
        comment = _comment(CODEX, "2026-11-01T08:00:00Z", body, edited="2026-11-06T10:04:00Z")
        payload = _wait_payload([comment])
        assert fgt.reviewer_refusal(payload, CODEX, after_iso=AFTER) is None
        posts = unread_reviewer_posts(payload, CODEX, AFTER)
        assert [post["at"] for post in posts] == ["2026-11-06T10:04:00Z"]
        assert "usage limits" in posts[0]["excerpt"]

    def test_a_refusal_under_another_login_of_the_vendor_is_listed(self):
        # reviewer_refusal matches the selected login exactly.
        body = "You have reached your Codex usage limits for code reviews."
        payload = _wait_payload([
            _comment("chatgpt-codex-connector[bot]", "2026-11-06T10:03:00Z", body),
        ])
        assert fgt.reviewer_refusal(payload, CODEX, after_iso=AFTER) is None
        assert len(unread_reviewer_posts(payload, CODEX, AFTER)) == 1

    def test_a_refusal_is_not_unread(self):
        body = "You have reached your Codex usage limits for code reviews."
        assert fgt.review_vendors.refusal_kind(body) is not None
        payload = _wait_payload([_comment(CODEX, "2026-11-06T10:03:00Z", body)])
        assert fgt.reviewer_refusal(payload, CODEX, after_iso=AFTER) is not None
        assert unread_reviewer_posts(payload, CODEX, AFTER) == []
        assert unread_reviewer_posts(payload, CODEX, None) == []

    def test_a_recognised_summary_is_not_unread(self):
        claude = "claude"
        body = "## Code review\n\nNo issues found. Checked for bugs and CLAUDE.md compliance."
        payload = _wait_payload([
            _comment(claude, "2026-11-06T10:03:00Z", body, cid="sum"),
            _comment(claude, "2026-11-06T10:04:00Z", "Claude Code is working…", cid="tracking"),
        ])
        assert [c["id"] for c in fgt.summary_review_comments(payload, claude)] == ["sum"]
        posts = unread_reviewer_posts(payload, claude, AFTER)
        assert [post["url"].rsplit("-", 1)[1] for post in posts] == ["tracking"]

    def test_a_rewritten_summary_is_not_unread_either(self):
        claude = "claude"
        body = "## Code review\n\nNo issues found. Checked for bugs and CLAUDE.md compliance."
        payload = _wait_payload([
            _comment(claude, "2026-11-01T08:00:00Z", body, cid="sticky", edited="2026-11-06T10:04:00Z"),
        ])
        assert fgt.summary_review_comments(payload, claude)[0]["id"].startswith("sticky@")
        assert unread_reviewer_posts(payload, claude, AFTER) == []

    def test_another_login_of_the_same_vendor_counts(self):
        payload = _wait_payload([
            _comment("chatgpt-codex-connector[bot]", "2026-11-06T10:03:00Z", "Something new."),
        ])
        assert len(unread_reviewer_posts(payload, CODEX, AFTER)) == 1

    def test_newest_first_and_capped(self):
        payload = _wait_payload([
            _comment(BOT, f"2026-11-06T10:0{i}:00Z", f"note {i}", cid=f"c{i}") for i in range(1, 6)
        ])
        posts = unread_reviewer_posts(payload, BOT, AFTER)
        assert [post["excerpt"] for post in posts] == ["note 5", "note 4", "note 3"]

    def test_long_bodies_are_cut_and_flattened(self):
        payload = _wait_payload([_comment(BOT, "2026-11-06T10:03:00Z", "> quoted\n\n" + "word " * 80)])
        excerpt = unread_reviewer_posts(payload, BOT, AFTER)[0]["excerpt"]
        assert len(excerpt) == fgt.UNREAD_EXCERPT_CHARS and excerpt.endswith("…")
        assert "\n" not in excerpt and excerpt.startswith("quoted word")

    def test_html_comment_markers_are_dropped_from_the_excerpt(self):
        body = "<!-- bot-generated:v1 -->\n<!-- multi\nline -->\n## Summary\nNo actionable comments."
        payload = _wait_payload([_comment(BOT, "2026-11-06T10:03:00Z", body)])
        assert unread_reviewer_posts(payload, BOT, AFTER)[0]["excerpt"] == "## Summary No actionable comments."

    def test_codex_state_comment_is_said_in_words(self):
        head = "c" * 40
        body = (
            '<!-- codex-pull-request-review-summary -->\n<!-- codex-review-state:v1 '
            '{"code_review":{"commit_sha":"%s","has_any_findings":false,'
            '"has_unresolved_findings":false,"status":"completed"},'
            '"security_review":{"commit_sha":null,"status":null}} -->\n'
            "<details><summary><strong>Codex Review Summary</strong>: ✅ Completed</summary></details>"
        ) % head
        payload = _wait_payload([_comment(CODEX, "2026-11-06T10:03:00Z", body)], head=head)
        post = unread_reviewer_posts(payload, CODEX, AFTER)[0]
        assert post["excerpt"] == "Codex review state: completed on ccccccc (the head), no findings"
        assert post["codex_state"] == {
            "status": "completed", "commit": head, "has_findings": False,
            "has_unresolved_findings": False,
        }

    def test_a_review_of_an_older_commit_is_listed_for_a_head_anchored_vendor(self):
        reviews = [
            {"author": {"login": COPILOT}, "state": "COMMENTED", "submittedAt": "2026-11-06T10:03:00Z",
             "body": "Reviewed 2 files.", "url": "https://x/review/1", "commit": {"oid": "b" * 40}},
            {"author": {"login": COPILOT}, "state": "COMMENTED", "submittedAt": "2026-11-06T09:00:00Z",
             "body": "Earlier.", "url": "https://x/review/0", "commit": {"oid": "a" * 40}},
        ]
        posts = unread_reviewer_posts(_wait_payload(reviews=reviews), COPILOT, AFTER)
        assert posts == [{
            "kind": "review", "at": "2026-11-06T10:03:00Z", "url": "https://x/review/1",
            "excerpt": "Reviewed 2 files.", "commit": "b" * 7,
        }]

    def test_a_review_of_the_head_is_not_unread(self):
        reviews = [{"author": {"login": COPILOT}, "state": "COMMENTED",
                    "submittedAt": "2026-11-06T10:03:00Z", "body": "x", "url": "u",
                    "commit": {"oid": "c" * 40}}]
        assert unread_reviewer_posts(_wait_payload(reviews=reviews), COPILOT, AFTER) == []

    def test_reviews_are_not_listed_for_a_comment_vendor(self):
        # Any review after the anchor ends a comment vendor's wait; it cannot be unread.
        reviews = [{"author": {"login": BOT}, "state": "COMMENTED",
                    "submittedAt": "2026-11-06T10:03:00Z", "body": "x", "url": "u",
                    "commit": {"oid": "b" * 40}}]
        assert unread_reviewer_posts(_wait_payload(reviews=reviews), BOT, AFTER) == []

    @pytest.mark.parametrize("payload", [None, {}, {"comments": None}, {"comments": {"nodes": ["x", None]}}])
    def test_a_missing_or_odd_payload_is_nothing(self, payload):
        assert unread_reviewer_posts(payload, BOT, AFTER) == []


class TestWaitUnreadBlock:
    POSTS = [
        {"kind": "comment", "at": "2026-11-06T10:03:00Z", "url": "https://x/c1", "excerpt": "Looks fine."},
        {"kind": "review", "at": "2026-11-06T10:02:00Z", "url": "https://x/r1", "excerpt": "", "commit": "bbbbbbb"},
    ]

    def test_block(self):
        assert metrics.format_wait_unread(self.POSTS, author=BOT).splitlines() == [
            "[loop] wait: gemini-code-assist did post after the request — 2 posts "
            "the loop did not read as a review:",
            '- comment, 2026-11-06T10:03:00Z: https://x/c1 — "Looks fine."',
            "- review of bbbbbbb (not the head), 2026-11-06T10:02:00Z: https://x/r1",
            "Read them before recording the reviewer as unconfirmed: one may be its answer.",
        ]

    def test_singular(self):
        assert "— 1 post the loop" in metrics.format_wait_unread(self.POSTS[:1], author=BOT)

    @pytest.mark.parametrize("posts", [None, [], "x", [None, 3]])
    def test_nothing_to_say(self, posts):
        assert metrics.format_wait_unread(posts, author=BOT) == ""


class TestTimedOutWaitNamesUnreadPosts:
    def _quiet(self, monkeypatch, tmp_path, comments):
        monkeypatch.setenv("GGRL_STATE_DIR", str(tmp_path))
        monkeypatch.setattr(fgt, "gh_authenticated_login", lambda: AGENT)
        monkeypatch.setattr(fgt, "resolve_pr", lambda arg: PR)
        monkeypatch.setattr(fgt, "fetch_threads", lambda pr: _wait_payload(comments))
        monkeypatch.setattr("fetch_gemini_threads.time.sleep", lambda _s: None)

    BASE = ["fetch_gemini_threads.py", "--pr", PR.url, "--reviewer", BOT,
            "--reviewer-source", "confirmed", "--wait", "--timeout", "0", "--after", AFTER]
    NOTE = [_comment(BOT, "2026-11-06T10:03:00Z", "Nothing further from me on this one.")]

    def test_blocking_wait(self, tmp_path, monkeypatch, capsys):
        self._quiet(monkeypatch, tmp_path, self.NOTE)
        monkeypatch.setattr(sys, "argv", self.BASE)
        assert fgt.main() == 0
        out = capsys.readouterr().out
        assert "[loop] wait timed out" in out
        assert "[loop] wait: gemini-code-assist did post after the request — 1 post" in out
        assert '"Nothing further from me on this one."' in out

    def test_blocking_wait_json(self, tmp_path, monkeypatch, capsys):
        self._quiet(monkeypatch, tmp_path, self.NOTE)
        monkeypatch.setattr(sys, "argv", [*self.BASE, "--format", "json"])
        assert fgt.main() == 0
        wait = json.loads(capsys.readouterr().out)["wait"]
        assert wait["status"] == "timed_out"
        assert [post["kind"] for post in wait["unread"]] == ["comment"]

    def test_a_quiet_timeout_prints_what_it_always_did(self, tmp_path, monkeypatch, capsys):
        self._quiet(monkeypatch, tmp_path, [])
        monkeypatch.setattr(sys, "argv", self.BASE)
        assert fgt.main() == 0
        out = capsys.readouterr().out
        assert "[loop] wait timed out" in out and "[loop] wait:" not in out
        monkeypatch.setattr(sys, "argv", [*self.BASE, "--format", "json"])
        assert fgt.main() == 0
        assert json.loads(capsys.readouterr().out)["wait"]["unread"] == []

    def test_chunked_wait_and_its_heartbeat(self, tmp_path, monkeypatch, capsys):
        self._quiet(monkeypatch, tmp_path, self.NOTE)
        monkeypatch.setattr(sys, "argv", [*self.BASE, "--wait-chunk-seconds", "1"])
        assert fgt.main() == 0
        assert "[loop] wait: gemini-code-assist did post after the request" in capsys.readouterr().out
        monkeypatch.setattr(sys, "argv", [*self.BASE, "--wait-chunk-seconds", "1", "--format", "json"])
        assert fgt.main() == 0
        assert len(json.loads(capsys.readouterr().out)["wait"]["unread"]) == 1
        monkeypatch.setattr(
            sys, "argv", ["fetch_gemini_threads.py", "--pr", PR.url, "--wait-heartbeat"],
        )
        assert fgt.main() == 0
        assert "did post after the request" in capsys.readouterr().out


class TestCodexReviewState:
    def _body(self, **review):
        fields = {"commit_sha": "a" * 40, "status": "completed",
                  "has_any_findings": None, "has_unresolved_findings": None, **review}
        return f"<!-- codex-review-state:v1 {json.dumps({'code_review': fields})} -->\nsummary"

    def test_reads_the_code_review(self):
        state = fgt.review_vendors.codex_review_state(
            self._body(has_any_findings=True, has_unresolved_findings=False)
        )
        assert state == {"status": "completed", "commit": "a" * 40,
                         "has_findings": True, "has_unresolved_findings": False}

    def test_a_running_review_has_no_verdict_yet(self):
        state = fgt.review_vendors.codex_review_state(self._body(status="Running", commit_sha=None))
        assert state == {"status": "running", "commit": "",
                         "has_findings": None, "has_unresolved_findings": None}

    @pytest.mark.parametrize("body", [
        None, 3, "", "no marker here", "<!-- codex-review-state:v1 {not json} -->",
        '<!-- codex-review-state:v1 {"code_review": null} -->',
        '<!-- codex-review-state:v1 {"code_review": {"status": null}} -->',
        '<!-- codex-review-state:v1 [1, 2] -->',
    ])
    def test_unreadable_is_none(self, body):
        assert fgt.review_vendors.codex_review_state(body) is None

    @pytest.mark.parametrize("state, head, sentence", [
        ({"status": "running", "commit": "b" * 40}, "c" * 40,
         "Codex review state: running on bbbbbbb (not the head)"),
        ({"status": "completed", "commit": "", "has_findings": False}, "c" * 40,
         "Codex review state: completed, no findings"),
        ({"status": "completed", "commit": "c" * 40, "has_findings": True,
          "has_unresolved_findings": True}, "c" * 40,
         "Codex review state: completed on ccccccc (the head), findings posted, some unresolved"),
        ({"status": "completed", "commit": "c" * 40, "has_findings": True,
          "has_unresolved_findings": False}, "",
         "Codex review state: completed on ccccccc, findings posted, none unresolved"),
    ])
    def test_sentence(self, state, head, sentence):
        assert fgt._codex_state_sentence(state, head) == sentence
