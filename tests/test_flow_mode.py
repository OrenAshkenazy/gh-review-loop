"""Flow mode and stand-down: a calling workflow (dev-flow, /goal) drives the loop.

The stand-down keeps the loop from starting by itself inside a flow's
worktree; the per-PR flow block carries the flow's settings (cap, verify
command, threads left open, receipt kept off the PR) to every later call.
"""

import json
import subprocess
import sys

import pytest

import fetch_gemini_threads as fgt
import flow_mode
import judge
import metrics
import request_rereview
import run_profile
from fetch_gemini_threads import PullRequest, save_sticky_state
from loop_profile_gate import profile_required_for_repo


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("GGRL_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv(flow_mode.STAND_DOWN_ENV, raising=False)
    return tmp_path / "state"


@pytest.fixture
def worktree(tmp_path, monkeypatch):
    repo = tmp_path / "wt"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.chdir(repo)
    return repo


def _active(repo, number):
    save_sticky_state({f"{repo}#{number}": {"run": {"started_at": "2026-12-19T10:00:00Z", "update_seq": 1}}})


class TestStandDown:
    def test_no_reason_by_default(self, state, worktree):
        assert flow_mode.stand_down_reason() is None

    @pytest.mark.parametrize("value", ["1", "dev-flow", "yes"])
    def test_env_var_stands_down(self, state, worktree, monkeypatch, value):
        monkeypatch.setenv(flow_mode.STAND_DOWN_ENV, value)
        assert flow_mode.stand_down_reason() == f"{flow_mode.STAND_DOWN_ENV}={value}"

    @pytest.mark.parametrize("value", ["", "0", "false", "OFF", "no"])
    def test_env_var_off_words_do_not(self, state, worktree, monkeypatch, value):
        monkeypatch.setenv(flow_mode.STAND_DOWN_ENV, value)
        assert flow_mode.stand_down_reason() is None

    def test_marker_names_its_owner_and_lives_in_the_git_dir(self, state, worktree):
        marker = flow_mode.set_stand_down(True, by="qiz-dev-flow goal run")
        assert marker.parent == worktree / ".git"
        reason = flow_mode.stand_down_reason()
        assert "set by qiz-dev-flow goal run" in reason
        flow_mode.set_stand_down(False)
        flow_mode.set_stand_down(False)  # idempotent
        assert flow_mode.stand_down_reason() is None

    def test_marker_covers_one_worktree_only(self, state, worktree, tmp_path):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x"],
            cwd=worktree, check=True,
        )
        other = tmp_path / "other"
        subprocess.run(["git", "worktree", "add", "-q", str(other)], cwd=worktree, check=True)
        flow_mode.set_stand_down(True, by="flow", cwd=str(other))
        assert flow_mode.stand_down_reason(cwd=str(other)) is not None
        assert flow_mode.stand_down_reason(cwd=str(worktree)) is None

    def test_outside_a_repo_nothing_stands_down_and_setting_fails(self, state, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
        assert flow_mode.stand_down_reason() is None
        with pytest.raises(RuntimeError):
            flow_mode.set_stand_down(True)

    def test_cli_on_status_off(self, state, worktree, capsys):
        assert flow_mode.main(["stand-down", "on", "--by", "dev-flow"]) == 0
        on = json.loads(capsys.readouterr().out)
        assert on["stand_down"] is True and "dev-flow" in on["reason"]
        assert flow_mode.main(["stand-down", "status"]) == 0
        assert json.loads(capsys.readouterr().out)["stand_down"] is True
        assert flow_mode.main(["stand-down", "off"]) == 0
        assert json.loads(capsys.readouterr().out)["stand_down"] is False


class TestFlowBlock:
    def test_save_load_clear(self, state):
        saved = flow_mode.save_flow(
            "o/r", 7, name="dev-flow", max_rereview_requests=2,
            verify_command="bash gate.sh --base main", verify_timeout_seconds=900,
        )
        assert flow_mode.load_flow("o/r", 7) == saved
        assert flow_mode.load_flow("O/R", 7) == saved  # GitHub names are case-insensitive
        assert flow_mode.load_flow("o/r", 8) is None
        assert flow_mode.flow_cap(saved) == 2
        flow_mode.clear_flow("o/r", 7)
        assert flow_mode.load_flow("o/r", 7) is None

    def test_save_keeps_the_rest_of_the_pr_entry(self, state):
        save_sticky_state({"o/r#7": {"run": {"update_seq": 3}}})
        flow_mode.save_flow("o/r", 7, name="dev-flow")
        flow_mode.clear_flow("o/r", 7)
        assert fgt.load_sticky_state()["o/r#7"]["run"] == {"update_seq": 3}

    def test_an_entry_in_another_letter_case_does_not_hide_the_flow(self, state):
        # A PR link typed as O/R saves its run beside the flow's o/r entry.
        saved = flow_mode.save_flow("o/r", 7, name="dev-flow", verify_command="gate")
        fgt.update_run_tracking(PullRequest("O", "R", 7), [])
        assert set(fgt.load_sticky_state()) == {"o/r#7", "O/R#7"}
        assert flow_mode.load_flow("o/r", 7) == saved
        assert flow_mode.load_flow("O/R", 7) == saved

    def test_the_newest_flow_wins_and_a_save_leaves_only_one(self, state):
        save_sticky_state({
            "O/R#7": {"flow": {"name": "old", "set_at": "2026-12-01T00:00:00Z"}},
            "o/r#7": {"flow": {"name": "new", "set_at": "2026-12-02T00:00:00Z"}},
        })
        assert flow_mode.load_flow("O/R", 7)["name"] == "new"
        flow_mode.save_flow("O/R", 7, name="newest")
        flows = [e["flow"]["name"] for e in fgt.load_sticky_state().values() if "flow" in e]
        assert flows == ["newest"]

    @pytest.mark.parametrize("clear", [
        lambda: flow_mode.clear_flow("O/R", 7),
        lambda: fgt.clear_run_tracking(PullRequest("O", "R", 7)),
    ], ids=["clear_flow", "record_run"])
    def test_clearing_reaches_the_flow_under_every_letter_case(self, state, clear):
        save_sticky_state({
            "O/R#7": {"run": {"update_seq": 1}, "flow": {"name": "a", "set_at": "2026-12-01T00:00:00Z"}},
            "o/r#7": {"flow": {"name": "b", "set_at": "2026-12-02T00:00:00Z"}},
            "o/r#8": {"flow": {"name": "other-pr"}},
        })
        clear()
        left = {key for key, entry in fgt.load_sticky_state().items() if "flow" in entry}
        assert left == {"o/r#8"}

    def test_recording_the_run_ends_it_under_every_letter_case(self, state):
        # A run left under the other spelling keeps the loop, and its hooks, active.
        fgt.update_run_tracking(PullRequest("o", "r", 7), [])
        fgt.update_run_tracking(PullRequest("O", "R", 7), [])
        fgt.update_run_tracking(PullRequest("o", "r", 8), [])
        fgt.clear_run_tracking(PullRequest("O", "R", 7))
        assert [number for number, _ in fgt.loop_state.active_runs("o/r")] == [8]

    def test_cap_zero_is_a_cap_and_garbage_is_not(self):
        assert flow_mode.flow_cap({"max_rereview_requests": 0}) == 0
        assert flow_mode.flow_cap({"max_rereview_requests": True}) is None
        assert flow_mode.flow_cap({"max_rereview_requests": -1}) is None
        assert flow_mode.flow_cap(None) is None

    def test_profile_is_one_required_check(self):
        profile = flow_mode.flow_profile(
            {"name": "dev-flow", "verify_command": "bash gate.sh", "verify_timeout_seconds": 900}
        )
        assert profile["source"] == "flow"
        assert profile["checks"] == [{"name": "dev-flow verify", "command": "bash gate.sh", "required": True}]
        assert profile["timeout_seconds"] == 900
        assert flow_mode.flow_profile({"name": "dev-flow"}) is None

    def test_active_flow_profiles_lists_only_active_loops(self, state):
        flow_mode.save_flow("o/r", 6, name="dev-flow", verify_command="true")
        assert flow_mode.active_flow_profiles("o/r") == {}
        _active("o/r", 7)
        assert flow_mode.active_flow_profiles("o/r") == {7: None}
        flow_mode.save_flow("o/r", 7, name="dev-flow", verify_command="true")
        assert flow_mode.active_flow_profiles("o/r")[7]["flow"] == "dev-flow"

    def test_describe_names_every_change(self):
        line = flow_mode.describe_flow({"name": "dev-flow", "max_rereview_requests": 1, "verify_command": "bash g.sh"})
        assert line.startswith("[loop] flow mode (dev-flow): re-review cap 1;")
        assert "verify: bash g.sh" in line and "never ask" in line


class TestProfileGateAndRunner:
    def test_flow_command_clears_the_first_run_gate(self, state):
        _active("o/r", 7)
        assert profile_required_for_repo("o/r") is True
        flow_mode.save_flow("o/r", 7, name="dev-flow", verify_command="true")
        assert profile_required_for_repo("o/r") is False

    def test_flow_without_command_still_needs_a_profile(self, state):
        _active("o/r", 7)
        flow_mode.save_flow("o/r", 7, name="dev-flow")
        assert profile_required_for_repo("o/r") is True

    def test_runner_runs_the_flow_command_over_the_saved_profile(self, state, tmp_path, capsys):
        judge.save_profile("o/r", source="confirmed",
                           checks=[{"name": "saved", "command": "false", "required": True}])
        _active("o/r", 7)
        flow_mode.save_flow("o/r", 7, name="dev-flow",
                            verify_command=f"{sys.executable} -c \"print('gate ok')\"")
        assert run_profile.main(["run_profile.py", "o/r", str(tmp_path)]) == 0
        details = json.loads(capsys.readouterr().out)
        assert details["verification"] == "passed"
        assert [c["name"] for c in details["checks"]] == ["dev-flow verify"]

    def test_runner_fails_when_the_flow_command_fails(self, state, tmp_path, capsys):
        _active("o/r", 7)
        flow_mode.save_flow("o/r", 7, name="dev-flow",
                            verify_command=f"{sys.executable} -c \"raise SystemExit(3)\"")
        assert run_profile.main(["run_profile.py", "o/r", str(tmp_path)]) == 1
        assert json.loads(capsys.readouterr().out)["verification"] == "failed"


class TestTwoActiveLoopsInOneRepo:
    """Two worktrees of one repo can each run a loop; PR 8's started last."""

    PASS = f"{sys.executable} -c \"print('ok')\""
    FAIL = f"{sys.executable} -c \"raise SystemExit(3)\""

    @pytest.fixture(autouse=True)
    def _two_loops(self, state):
        save_sticky_state({
            "o/r#7": {"run": {"started_at": "2026-12-19T10:00:00Z", "update_seq": 1}},
            "o/r#8": {"run": {"started_at": "2026-12-19T11:00:00Z", "update_seq": 1}},
        })

    def _run(self, tmp_path, *extra):
        return run_profile.main(["run_profile.py", "o/r", str(tmp_path), *extra])

    def test_pr_runs_its_own_flow_command_not_the_newest_loops(self, tmp_path, capsys):
        flow_mode.save_flow("o/r", 7, name="flow-7", verify_command=self.FAIL)
        flow_mode.save_flow("o/r", 8, name="flow-8", verify_command=self.PASS)
        assert self._run(tmp_path, "--pr", "7") == 1
        details = json.loads(capsys.readouterr().out)
        assert [c["name"] for c in details["checks"]] == ["flow-7 verify"]

    def test_pr_runs_its_flow_command_when_the_newest_loop_has_none(self, tmp_path, capsys):
        flow_mode.save_flow("o/r", 7, name="flow-7", verify_command=self.FAIL)
        assert self._run(tmp_path, "--pr", "7") == 1
        assert json.loads(capsys.readouterr().out)["verification"] == "failed"

    def test_pr_without_a_flow_runs_the_saved_profile(self, tmp_path, capsys):
        judge.save_profile("o/r", source="confirmed",
                           checks=[{"name": "saved", "command": self.PASS, "required": True}])
        flow_mode.save_flow("o/r", 8, name="flow-8", verify_command=self.FAIL)
        assert self._run(tmp_path, "--pr", "7") == 0
        details = json.loads(capsys.readouterr().out)
        assert [c["name"] for c in details["checks"]] == ["saved"]

    @pytest.mark.parametrize("flow_pr", [7, 8])
    def test_no_pr_is_refused_when_a_flow_command_could_be_the_wrong_one(
        self, tmp_path, capsys, flow_pr
    ):
        flow_mode.save_flow("o/r", flow_pr, name="dev-flow", verify_command=self.PASS)
        assert self._run(tmp_path) == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "--pr" in captured.err and "#7" in captured.err and "#8" in captured.err

    def test_no_pr_is_fine_when_every_loop_shares_the_saved_profile(self, tmp_path, capsys):
        judge.save_profile("o/r", source="confirmed",
                           checks=[{"name": "saved", "command": self.PASS, "required": True}])
        assert self._run(tmp_path) == 0
        assert json.loads(capsys.readouterr().out)["verification"] == "passed"

    @pytest.mark.parametrize("extra", [["--pr"], ["--pr", "x"], ["--pr", "0"]])
    def test_bad_pr_is_a_usage_error(self, tmp_path, capsys, extra):
        assert self._run(tmp_path, *extra) == 2
        assert "usage:" in capsys.readouterr().err

    def test_repo_letter_case_does_not_hide_the_other_loops(self, tmp_path, capsys):
        judge.save_profile("o/r", source="confirmed",
                           checks=[{"name": "saved", "command": self.PASS, "required": True}])
        flow_mode.save_flow("o/r", 7, name="dev-flow", verify_command=self.FAIL)
        assert run_profile.main(["run_profile.py", "O/R", str(tmp_path)]) == 2
        assert "--pr" in capsys.readouterr().err

    @pytest.mark.parametrize("extra", [["--pr", "7"], []])
    @pytest.mark.parametrize("content", [b'{"o/r#7": {"run"', b"[]", b"\xff\xfe"])
    def test_unreadable_state_is_refused_not_verified_with_the_saved_profile(
        self, state, tmp_path, capsys, content, extra
    ):
        judge.save_profile("o/r", source="confirmed",
                           checks=[{"name": "saved", "command": self.PASS, "required": True}])
        (state / "state.json").write_bytes(content)
        assert self._run(tmp_path, *extra) == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "state.json" in captured.err

    def test_a_flow_fetch_keeps_an_unreadable_state_and_verify_still_refuses(
        self, state, tmp_path, capsys, monkeypatch
    ):
        """The fetch used to save its own flow over the file, so another PR's
        next verify found no flow and passed on the saved profile."""
        judge.save_profile("o/r", source="confirmed",
                           checks=[{"name": "saved", "command": self.PASS, "required": True}])
        flow_mode.save_flow("o/r", 8, name="flow-8", verify_command=self.FAIL)
        broken = b"\xff" + (state / "state.json").read_bytes()
        (state / "state.json").write_bytes(broken)
        monkeypatch.setattr(fgt, "run_gh", lambda *a, **k: pytest.fail("must stop before GitHub"))
        monkeypatch.setattr(sys, "argv", [
            "fetch", "--pr", "o/r#7", "--flow", "flow-7", "--verify-command", self.PASS])
        assert fgt.main() == 1
        err = capsys.readouterr().err
        assert err.startswith("error: ") and "state.json" in err
        assert (state / "state.json").read_bytes() == broken
        assert self._run(tmp_path, "--pr", "8") == 2
        assert capsys.readouterr().out == ""

    def test_no_state_file_still_runs_the_saved_profile(self, state, tmp_path, capsys):
        judge.save_profile("o/r", source="confirmed",
                           checks=[{"name": "saved", "command": self.PASS, "required": True}])
        (state / "state.json").unlink()
        assert self._run(tmp_path, "--pr", "7") == 0
        assert json.loads(capsys.readouterr().out)["verification"] == "passed"

    def test_edit_gate_does_not_block_the_flow_pr_because_of_a_newer_loop(self):
        # The hook knows the repo, not the PR, so it can only fail open.
        flow_mode.save_flow("o/r", 7, name="dev-flow", verify_command=self.PASS)
        assert profile_required_for_repo("o/r") is False

    def test_edit_gate_still_asks_when_no_loop_has_a_flow_command(self):
        assert profile_required_for_repo("o/r") is True


class TestRequestRereview:
    ARGS = ["--repo", "o/r", "--pr", "7", "--json", "--no-safe-trigger", "--reviewer-login", "bot"]

    def test_stands_down_without_a_flow_block(self, state, worktree, monkeypatch, capsys):
        monkeypatch.setenv(flow_mode.STAND_DOWN_ENV, "1")
        assert request_rereview.main(self.ARGS) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["status"] == "stand_down"

    def test_explicit_ask_or_flow_block_lifts_it(self, state, worktree, monkeypatch, capsys):
        monkeypatch.setenv(flow_mode.STAND_DOWN_ENV, "1")
        assert request_rereview.main(self.ARGS + ["--ignore-stand-down"]) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "no_safe_trigger"
        flow_mode.save_flow("o/r", 7, name="dev-flow")
        assert request_rereview.main(self.ARGS) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "no_safe_trigger"

    def test_flow_cap_applies_unless_the_caller_passes_one(self, state, worktree, monkeypatch):
        seen = []

        class Vendor:
            trigger_kind = "review_request"

        monkeypatch.setattr(request_rereview, "resolve_reviewer_login", lambda **kw: "bot")
        monkeypatch.setattr(request_rereview.review_vendors, "vendor_for", lambda login: Vendor())
        monkeypatch.setattr(
            request_rereview, "run_review_request",
            lambda args, vendor: seen.append(args.max_rereview_requests) or 0,
        )
        base = ["--repo", "o/r", "--pr", "7", "--json"]
        flow_mode.save_flow("o/r", 7, name="dev-flow", max_rereview_requests=1)
        assert request_rereview.main(base) == 0
        assert request_rereview.main(base + ["--max-rereview-requests", "3"]) == 0
        assert seen == [1, 3]


class TestFetch:
    PR = PullRequest("o", "r", 5, "https://github.com/o/r/pull/5")

    def _patch(self, monkeypatch):
        monkeypatch.setattr(fgt, "resolve_pr", lambda arg: self.PR)
        monkeypatch.setattr(
            fgt, "fetch_threads",
            lambda pr: {
                "number": 5, "url": self.PR.url, "comments": {"nodes": []},
                "reviews": {"nodes": []}, "reviewThreads": {"nodes": []},
            },
        )
        monkeypatch.setattr(fgt, "gh_authenticated_login", lambda: "agent")

        def no_resolve(*args, **kwargs):
            raise AssertionError("flow mode must leave threads open for the flow")

        monkeypatch.setattr(fgt, "resolve_outdated_threads", no_resolve)
        monkeypatch.setattr(fgt, "resolve_addressed_by_reply", no_resolve)

    def _main(self, monkeypatch, *extra):
        monkeypatch.setattr(sys, "argv", ["fetch_gemini_threads.py", "--pr", self.PR.url, "--format", "json", *extra])
        return fgt.main()

    def test_stands_down_without_flow(self, state, worktree, monkeypatch, capsys):
        self._patch(monkeypatch)
        monkeypatch.setenv(flow_mode.STAND_DOWN_ENV, "1")
        assert self._main(monkeypatch) == flow_mode.STAND_DOWN_EXIT
        assert json.loads(capsys.readouterr().out)["status"] == "stand_down"

    def test_verify_command_needs_flow(self, state, worktree, monkeypatch, capsys):
        assert self._main(monkeypatch, "--verify-command", "true") == 1
        assert "need --flow" in capsys.readouterr().err

    def test_flow_saves_settings_and_later_calls_inherit_them(self, state, worktree, monkeypatch, capsys):
        self._patch(monkeypatch)
        monkeypatch.setenv(flow_mode.STAND_DOWN_ENV, "1")
        assert self._main(
            monkeypatch, "--flow", "dev-flow", "--max-rereview-requests", "2",
            "--verify-command", "bash gate.sh --base main",
        ) == 0
        captured = capsys.readouterr()
        assert "[loop] flow mode (dev-flow): 2 round(s) left: re-review cap 2 (0 already posted on this PR);" in captured.err
        payload = json.loads(captured.out)
        assert payload["humanBlocks"]["profileBlocksProvisional"] is False
        assert "Verification set by the calling flow (dev-flow)" in payload["humanBlocks"]["profileIntro"]
        assert fgt.load_sticky_state()["o/r#5"]["flow"]["verify_command"] == "bash gate.sh --base main"

        # A later call names no flow: the block still lifts the stand-down
        # and keeps the threads open.
        assert self._main(monkeypatch) == 0

    def test_receipt_stays_off_the_pr_in_flow_mode(self, state, worktree, monkeypatch, capsys):
        self._patch(monkeypatch)

        def no_comment(*args, **kwargs):
            raise AssertionError("flow mode must not post the receipt comment")

        monkeypatch.setattr(fgt, "post_or_update_sticky_receipt", no_comment)
        flow_mode.save_flow("o/r", 5, name="dev-flow")
        assert self._main(monkeypatch) == 0
        capsys.readouterr()
        monkeypatch.setattr(sys, "argv", ["fetch_gemini_threads.py", "--pr", self.PR.url, "--cycle-summary"])
        assert fgt.main() == 0
        assert "[loop] Cycle receipt" in capsys.readouterr().out

    def test_record_run_clears_the_flow_block(self, state, worktree, monkeypatch, capsys):
        self._patch(monkeypatch)
        monkeypatch.setattr(fgt, "post_or_update_sticky_receipt", lambda *a, **k: None)
        flow_mode.save_flow("o/r", 5, name="dev-flow")
        assert self._main(monkeypatch) == 0
        monkeypatch.setattr(
            sys, "argv",
            ["fetch_gemini_threads.py", "--pr", self.PR.url, "--record-run", "--outcome", "clean"],
        )
        assert fgt.main() == 0
        assert flow_mode.load_flow("o/r", 5) is None


class TestNeverPing:
    """--reviewer-reviews-on-push: wait for the push review, never post a trigger."""

    ARGS = ["--repo", "o/r", "--pr", "7", "--json", "--no-cap-check",
            "--reviewer-login", "github-actions", "--reviewer-vendor", "claude"]

    def _patch(self, monkeypatch, summary):
        waits = []
        monkeypatch.setattr(request_rereview, "head_already_reviewed", lambda *a, **k: None)
        monkeypatch.setattr(request_rereview, "recorded_push_waits", lambda *a: [])
        monkeypatch.setattr(request_rereview, "read_summary_pull_request", lambda *a: {"x": 1} if summary else None)
        monkeypatch.setattr(request_rereview, "summary_review_state", lambda *a, **k: summary)
        monkeypatch.setattr(request_rereview, "record_push_review_wait", lambda *a: waits.append(a))
        monkeypatch.setattr(
            request_rereview, "resolve_review_trigger", lambda **kw: ("@claude", "github-actions")
        )

        def no_post(*args, **kwargs):
            raise AssertionError("a never-ping flow must not post a trigger comment")

        monkeypatch.setattr(request_rereview, "post_rereview", no_post)
        return waits

    def test_waits_for_the_push_review_after_one_unasked_summary(self, state, worktree, monkeypatch, capsys):
        # One summary so far: the plugin alone would not know the repo reviews
        # every push, and would ping. The flow says it does: wait instead.
        waits = self._patch(monkeypatch, {
            "head": "abc", "arrived_at": "2026-12-19T10:00:00Z", "covers_head": False,
            "push_reviewed": False, "reviews_on_push": False, "checks_done": False,
        })
        flow_mode.save_flow("o/r", 7, name="dev-flow", reviewer_reviews_on_push=True)
        assert request_rereview.main(self.ARGS) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "review_pending"
        assert len(waits) == 1

    def test_hands_back_when_no_push_review_can_be_awaited(self, state, worktree, monkeypatch, capsys):
        self._patch(monkeypatch, None)
        flow_mode.save_flow("o/r", 7, name="dev-flow", reviewer_reviews_on_push=True)
        assert request_rereview.main(self.ARGS) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["status"] == "ping_disabled" and payload["posted"] is False

    def test_fetch_saves_it_and_needs_flow(self, state, worktree, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["fetch_gemini_threads.py", "--reviewer-reviews-on-push"])
        assert fgt.main() == 1
        assert "need --flow" in capsys.readouterr().err
        assert flow_mode.never_ping(flow_mode.save_flow("o/r", 7, name="f", reviewer_reviews_on_push=True))
        assert not flow_mode.never_ping(flow_mode.save_flow("o/r", 7, name="f"))


class TestRoundsLeftBecomeATotal:
    """The cap is a total for the PR; a flow hands over the rounds it has left."""

    def test_anchor_adds_the_requests_already_posted(self, state):
        flow_mode.save_flow("o/r", 9, name="f", max_rereview_requests=1)
        flow = flow_mode.anchor_flow_cap("o/r", 9, 2)
        assert flow_mode.flow_cap(flow) == 3 and flow["posted_before"] == 2
        assert flow_mode.flow_cap(flow_mode.load_flow("o/r", 9)) == 3

    def test_anchor_holds_as_the_run_posts_requests(self, state):
        flow_mode.save_flow("o/r", 9, name="f", max_rereview_requests=1)
        flow_mode.anchor_flow_cap("o/r", 9, 2)
        assert flow_mode.flow_cap(flow_mode.anchor_flow_cap("o/r", 9, 3)) == 3

    def test_repeating_the_same_rounds_does_not_slide_the_cap(self, state):
        flow_mode.save_flow("o/r", 9, name="f", max_rereview_requests=1)
        flow_mode.anchor_flow_cap("o/r", 9, 2)
        flow_mode.save_flow("o/r", 9, name="f", max_rereview_requests=1)
        assert flow_mode.flow_cap(flow_mode.anchor_flow_cap("o/r", 9, 3)) == 3

    def test_a_new_number_is_a_new_hand_over(self, state):
        flow_mode.save_flow("o/r", 9, name="f", max_rereview_requests=2)
        flow_mode.anchor_flow_cap("o/r", 9, 0)
        flow_mode.save_flow("o/r", 9, name="f", max_rereview_requests=1)
        assert flow_mode.flow_cap(flow_mode.anchor_flow_cap("o/r", 9, 1)) == 2

    def test_zero_rounds_stay_zero_more(self, state):
        flow_mode.save_flow("o/r", 9, name="f", max_rereview_requests=0)
        assert flow_mode.flow_cap(flow_mode.anchor_flow_cap("o/r", 9, 2)) == 2

    def test_no_flow_block_is_left_alone(self, state):
        assert flow_mode.anchor_flow_cap("o/r", 9, 2) is None

    def test_fetch_anchors_on_requests_already_posted(self, state, worktree, monkeypatch, capsys):
        helper = TestFetch()
        helper._patch(monkeypatch)
        monkeypatch.setattr(fgt, "rereview_requests", lambda *a, **k: [{}, {}])
        assert helper._main(monkeypatch, "--flow", "dev-flow", "--max-rereview-requests", "1") == 0
        assert "1 round(s) left: re-review cap 3 (2 already posted on this PR)" in capsys.readouterr().err
        assert flow_mode.flow_cap(flow_mode.load_flow("o/r", 5)) == 3


class TestHandBack:
    RECORD = {"outcome": "capped", "remaining_actionable": 3}

    def test_splits_fixed_from_unfixed(self):
        line = metrics.format_hand_back(self.RECORD, 1)
        assert line.startswith("Hand-back: stopped as capped with 3 threads still open on GitHub")
        assert "2 not fixed, 1 fixed in this run (thread not resolved yet)" in line

    def test_no_split_when_nothing_was_marked_fixed(self):
        line = metrics.format_hand_back({"outcome": "human", "remaining_actionable": 1})
        assert "with 1 thread still open on GitHub;" in line and "not fixed" not in line

    def test_clean_run_has_nothing_to_hand_back(self):
        assert metrics.format_hand_back({"outcome": "clean", "remaining_actionable": 0}) == ""

    def test_fixed_tag_on_the_findings_list(self):
        block = metrics.format_findings_block(
            [{"path": "a.py", "line": 3, "url": "https://x/1", "likely_fixed": True},
             {"path": "b.py", "line": 4, "url": "https://x/2"}]
        )
        assert block.count("fixed in this run, thread still open") == 1


class TestFixedFindingAliases:
    THREAD = {
        "id": "PRRT_abc",
        "comments": {"nodes": [{"url": "https://github.com/o/r/pull/5#discussion_r4992187037"}]},
    }

    def test_what_the_fetch_shows_names_the_thread(self):
        assert fgt.finding_marker_aliases(self.THREAD) == {
            "PRRT_abc", "https://github.com/o/r/pull/5#discussion_r4992187037",
            "4992187037", "discussion_r4992187037",
        }

    def test_thread_without_comments(self):
        assert fgt.finding_marker_aliases({"id": "PRRT_x", "comments": {"nodes": []}}) == {"PRRT_x"}
