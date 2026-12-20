"""A flow that owns the PR's review (a /goal run, a team's dev flow) and this loop.

Three things let such a flow call the loop as its review step instead of
fighting it: a stand-down marker that turns the loop's auto-start off, an
unattended terminal summary that hands open findings back without asking,
and a verification command passed by the caller in place of a saved profile.
"""

import json
import subprocess
import sys

import pytest

import fetch_gemini_threads
import metrics
import request_rereview
import run_profile
import stand_down
from fetch_gemini_threads import PullRequest, save_sticky_state, set_run_verify_command
from loop_profile_gate import profile_required_for_repo
from loop_state import load_sticky_state


@pytest.fixture()
def repo(tmp_path, monkeypatch):
    """An empty git repo as the working directory, with no stand-down variable."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(stand_down.ENV_NAME, raising=False)
    return tmp_path


class TestStandDownMarker:
    def test_off_without_marker_or_variable(self, repo):
        assert stand_down.active_source() is None

    def test_marker_file_in_the_git_directory_stands_down(self, repo):
        marker = stand_down.marker_path()
        assert marker == (repo / ".git" / stand_down.MARKER_NAME).resolve()
        marker.write_text("run 1\n")
        assert str(marker) in stand_down.active_source()

    def test_removing_the_marker_ends_the_stand_down(self, repo):
        marker = stand_down.marker_path()
        marker.write_text("")
        marker.unlink()
        assert stand_down.active_source() is None

    def test_marker_is_scoped_to_one_worktree(self, repo):
        subprocess.run(
            ["git", "-c", "user.email=t@example.com", "-c", "user.name=t",
             "commit", "-q", "--allow-empty", "-m", "init"],
            check=True,
        )
        other = repo.parent / (repo.name + "-other")
        subprocess.run(["git", "worktree", "add", "-q", str(other)], check=True)
        stand_down.marker_path(other).write_text("")
        assert stand_down.active_source(other) is not None
        assert stand_down.active_source(repo) is None

    @pytest.mark.parametrize("value", ["1", "true", "YES", " on "])
    def test_variable_stands_down(self, repo, monkeypatch, value):
        monkeypatch.setenv(stand_down.ENV_NAME, value)
        assert stand_down.ENV_NAME in stand_down.active_source()

    @pytest.mark.parametrize("value", ["", "0", "false", "off"])
    def test_falsy_variable_does_not_stand_down(self, repo, monkeypatch, value):
        monkeypatch.setenv(stand_down.ENV_NAME, value)
        assert stand_down.active_source() is None

    def test_outside_a_git_repository_nothing_stands_down(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv(stand_down.ENV_NAME, raising=False)
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
        assert stand_down.marker_path() is None
        assert stand_down.active_source() is None

    def test_cli_prints_the_marker_path_when_off(self, repo, capsys):
        assert stand_down.main(["stand_down.py"]) == 0
        assert str(stand_down.marker_path()) in capsys.readouterr().out


class TestScriptsRefuseToStartUnderAMarker:
    """The conftest guard fails any call to gh, so a clean return proves the
    scripts stopped before touching GitHub."""

    def test_fetch_stops_before_github(self, repo, monkeypatch, capsys):
        stand_down.marker_path().write_text("")
        monkeypatch.setattr(sys, "argv", ["fetch_gemini_threads.py", "--no-color"])
        assert fetch_gemini_threads.main() == 0
        out = capsys.readouterr().out
        assert out.startswith("[loop] stand_down:")
        assert "--requested" in out

    def test_fetch_json_names_the_source(self, repo, monkeypatch, capsys):
        monkeypatch.setenv(stand_down.ENV_NAME, "1")
        monkeypatch.setattr(sys, "argv", ["fetch_gemini_threads.py", "--format", "json"])
        assert fetch_gemini_threads.main() == 0
        assert stand_down.ENV_NAME in json.loads(capsys.readouterr().out)["standDown"]["source"]

    def test_fetch_with_requested_goes_on_to_github(self, repo, monkeypatch):
        stand_down.marker_path().write_text("")
        reached = []

        def fake_resolve_pr(value):
            reached.append(value)
            raise RuntimeError("stop here")

        monkeypatch.setattr(fetch_gemini_threads, "resolve_pr", fake_resolve_pr)
        monkeypatch.setattr(sys, "argv", ["fetch_gemini_threads.py", "--requested"])
        fetch_gemini_threads.main()
        assert reached == [None]

    def test_stop_hook_summary_of_an_active_run_is_let_through(self):
        # The hook runs the fetch without the agent; a run that is already
        # active was let through when it started, so its read-only summary
        # must not be refused (and repeated on every Stop).
        from loop_summary_hook import backstop_args

        assert "--requested" in backstop_args("https://github.com/o/r/pull/7")

    def test_rereview_request_posts_nothing(self, repo, capsys):
        stand_down.marker_path().write_text("")
        code = request_rereview.main(["--repo", "o/r", "--pr", "1", "--json"])
        payload = json.loads(capsys.readouterr().out)
        assert code == 0
        assert payload["status"] == "stand_down"
        assert payload["posted"] is False


def _record(**overrides):
    record = metrics.build_record(
        repo="o/r", pr=1, provider="copilot",
        findings_fetched=5, fixed_count=2, observed_fixed_count=2,
        remaining_actionable=3, needs_human=0, addressed_by_reply=0,
        cycles_used=2, cycle_cap=2, verification="passed",
        verification_details={}, outcome="capped", outcome_reason="cap",
        started_at="2026-06-04T18:10:11Z", ts="2026-06-04T18:22:11Z",
        finding_paths=["x.py"], judge={"enabled": False},
    )
    record.update(overrides)
    return record


class TestUnattendedTerminalSummary:
    def test_capped_run_hands_back_instead_of_offering_options(self):
        out = metrics.format_run_summary(_record(), unattended=True)
        assert "Next options:" not in out
        assert "Bump cap" not in out
        assert "Hand-back: stopped as capped with 3 threads still open on GitHub;" in out

    def test_attended_run_keeps_its_options(self):
        out = metrics.format_run_summary(_record())
        assert "Next options:" in out
        assert "Hand-back" not in out

    def test_clean_run_hands_nothing_back(self):
        out = metrics.format_run_summary(
            _record(outcome="clean", remaining_actionable=0), unattended=True
        )
        assert "Hand-back" not in out

    def test_cycle_receipt_is_unchanged(self):
        out = metrics.format_run_summary(_record(), terminal=False, unattended=True)
        assert "Hand-back" not in out

    def test_one_thread_is_singular(self):
        assert "1 thread still" in metrics.format_hand_back(_record(remaining_actionable=1))

    def test_fixed_threads_left_open_are_not_handed_back_as_unfixed(self):
        # The flow resolves threads itself (--no-resolve-outdated), so a fixed
        # thread is still open on GitHub when the run ends.
        out = metrics.format_run_summary(_record(), unattended=True, fixed_open=1)
        assert "3 threads still open on GitHub: 2 not fixed, 1 fixed in this run" in out

    def test_fixed_count_never_exceeds_the_open_threads(self):
        assert "0 not fixed, 3 fixed" in metrics.format_hand_back(_record(), fixed_open=9)

    def test_findings_block_marks_a_fixed_open_thread(self):
        block = metrics.format_findings_block([
            {"path": "a.py", "line": 1, "severity": "medium", "likely_fixed": True},
            {"path": "b.py", "line": 2, "severity": "medium"},
        ])
        lines = block.splitlines()
        assert lines[1].endswith("fixed in this run, thread still open")
        assert "fixed in this run" not in lines[2]


class TestFixedFindingAcceptsWhatTheFetchPrints:
    THREAD = {
        "id": "PRRT_abc",
        "path": "a.py",
        "comments": {"nodes": [{
            "body": "bug here",
            "url": "https://github.com/o/r/pull/1#discussion_r4993333577",
        }]},
    }

    def _state(self, marker):
        states = fetch_gemini_threads.classify_remaining_finding_states(
            [self.THREAD], fixed_fingerprints={marker}, fixed_paths=set(),
            changed_paths=set(), prior_fingerprints=set(), judge_results={},
            cap_reached=False,
        )
        return states["PRRT_abc"]

    @pytest.mark.parametrize("marker", [
        "4993333577",
        "discussion_r4993333577",
        "https://github.com/o/r/pull/1#discussion_r4993333577",
        "PRRT_abc",
    ])
    def test_thread_ids_and_urls_mark_the_finding_fixed(self, marker):
        assert self._state(marker) == "fixed_locally"

    def test_fingerprint_still_works(self):
        marker = fetch_gemini_threads.finding_fingerprint(self.THREAD)
        assert self._state(marker) == "fixed_locally"

    def test_another_threads_id_does_not(self):
        assert self._state("4993333578") == "new_valid_actionable"


class TestCallerCommand:
    def test_passing_command_passes(self, tmp_path, capsys):
        code = run_profile.main(
            ["run_profile.py", "o/r", str(tmp_path), "--command", f"{sys.executable} -c pass"]
        )
        details = json.loads(capsys.readouterr().out)
        assert code == 0
        assert details["verification"] == "passed"

    def test_failing_command_fails_the_gate(self, tmp_path, capsys):
        code = run_profile.main(
            ["run_profile.py", "o/r", str(tmp_path), "--command",
             f"{sys.executable} -c 'raise SystemExit(3)'"]
        )
        details = json.loads(capsys.readouterr().out)
        assert code == 1
        assert details["verification"] == "failed"

    def test_command_runs_in_the_repo_root(self, tmp_path):
        command = f"{sys.executable} -c \"open('ran.txt', 'w').close()\""
        assert run_profile.main(["run_profile.py", "o/r", str(tmp_path), "--command", command]) == 0
        assert (tmp_path / "ran.txt").exists()

    def test_command_past_its_timeout_fails(self, tmp_path, capsys):
        code = run_profile.main(
            ["run_profile.py", "o/r", str(tmp_path), "--timeout", "1", "--command",
             f"{sys.executable} -c 'import time; time.sleep(30)'"]
        )
        assert code == 1
        assert json.loads(capsys.readouterr().out)["verification"] == "failed"

    def test_default_timeout_is_longer_than_a_profile_check(self):
        profile = run_profile.caller_command_profile("true", run_profile.CALLER_COMMAND_TIMEOUT_SECONDS)
        assert profile["timeout_seconds"] == 1800

    @pytest.mark.parametrize("extra", [
        ["--command"],
        ["--command", "  "],
        ["--command", "true", "--timeout", "0"],
        ["--command", "true", "--timeout", "soon"],
        ["--timeout", "5"],
    ])
    def test_bad_usage_is_refused(self, tmp_path, extra):
        assert run_profile.main(["run_profile.py", "o/r", str(tmp_path), *extra]) == 2

    def test_intro_block_gives_the_runner_command(self):
        block = metrics.format_caller_command_block(
            'bash gate.sh --callers "a b"', "o/r", script="/x/run_profile.py"
        )
        assert block.startswith("[loop] Verification: the caller's command")
        assert "python3 \"/x/run_profile.py\" o/r . --command 'bash gate.sh --callers \"a b\"'" in block


class TestVerifyCommandClearsTheEditGate:
    PR = PullRequest("o", "r", 1)

    def _active(self):
        save_sticky_state({"o/r#1": {"run": {"started_at": "2026-06-06T10:00:00Z", "update_seq": 1}}})

    def test_gate_blocks_a_first_run_without_a_command(self):
        self._active()
        assert profile_required_for_repo("o/r") is True

    def test_command_on_the_run_clears_the_gate(self):
        self._active()
        set_run_verify_command(self.PR, "bash gate.sh")
        assert load_sticky_state()["o/r#1"]["run"]["verify_command"] == "bash gate.sh"
        assert profile_required_for_repo("o/r") is False

    def test_a_fetch_without_the_flag_clears_the_command(self):
        self._active()
        set_run_verify_command(self.PR, "bash gate.sh")
        set_run_verify_command(self.PR, None)
        assert "verify_command" not in load_sticky_state()["o/r#1"]["run"]
        assert profile_required_for_repo("o/r") is True

    def test_no_run_means_nothing_is_recorded(self):
        set_run_verify_command(self.PR, "bash gate.sh")
        assert "o/r#1" not in load_sticky_state()
