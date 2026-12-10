"""Unit tests for the Stop-hook backstop decision logic.

The hook itself shells out to fetch_gemini_threads.py; these tests cover the
pure decision — given local state and a repo, which PR (if any) needs a
backstop summary — without any network or subprocess.
"""

import io
import json
import os
import time

from fetch_gemini_threads import save_sticky_state
from loop_state import SENTINEL_TTL_SECONDS, sentinel_path, touch_sentinel
import loop_summary_hook
from loop_summary_hook import backstop_args, build_hook_output, main as summary_hook_main
from loop_summary_hook import select_backstop_pr


class TestStaleSentinelReap:
    def test_stale_sentinel_skips_backstop_and_is_reaped(
        self, tmp_path, monkeypatch
    ):
        # #103: the shell guard is existence-only, so the Stop hook must
        # disarm a crashed loop itself — and stand down before any repo
        # resolution (resolve_current_repo would trip the hermetic-gh guard).
        monkeypatch.setenv("GGRL_STATE_DIR", str(tmp_path))
        save_sticky_state({
            "o/r#7": {"run": {
                "started_at": "2026-06-06T10:00:00Z",
                "update_seq": 2, "last_summary_seq": 1,
            }},
        })
        touch_sentinel()
        old = time.time() - SENTINEL_TTL_SECONDS - 60
        os.utime(sentinel_path(), (old, old))
        monkeypatch.setattr("sys.stdin", io.StringIO("{}"))

        assert summary_hook_main() == 0
        assert not sentinel_path().exists()


class TestSelectBackstopPr:
    def test_none_when_no_active_run(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GGRL_STATE_DIR", str(tmp_path))
        assert select_backstop_pr("o/r") is None

    def test_none_when_active_but_already_summarized(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GGRL_STATE_DIR", str(tmp_path))
        save_sticky_state({
            "o/r#7": {"run": {
                "started_at": "2026-06-06T10:00:00Z",
                "update_seq": 2, "last_summary_seq": 2,
            }},
        })
        assert select_backstop_pr("o/r") is None

    def test_returns_pr_when_advanced_without_summary(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GGRL_STATE_DIR", str(tmp_path))
        save_sticky_state({
            "o/r#7": {"run": {
                "started_at": "2026-06-06T10:00:00Z",
                "update_seq": 2, "last_summary_seq": 1,
            }},
        })
        assert select_backstop_pr("o/r") == 7

    def test_ignores_active_loop_in_other_repo(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GGRL_STATE_DIR", str(tmp_path))
        save_sticky_state({
            "other/repo#1": {"run": {
                "started_at": "2026-06-06T10:00:00Z", "update_seq": 2,
            }},
        })
        assert select_backstop_pr("o/r") is None


class TestBuildHookOutput:
    """A Stop hook's bare stdout is NOT shown to the user (debug log only).
    The summary must be returned as the `systemMessage` JSON field, which
    Claude Code surfaces in the chat."""

    def test_none_for_empty_summary(self):
        assert build_hook_output("") is None
        assert build_hook_output("   \n  ") is None

    def test_wraps_summary_in_system_message_json(self):
        summary = "[loop] Summary\nFindings fetched: 6\nFixed: 6"
        out = build_hook_output(summary)
        parsed = json.loads(out)
        assert parsed["systemMessage"] == summary

    def test_output_is_valid_json_single_line(self):
        # Claude Code parses stdout as JSON on exit 0; must be one parseable doc.
        out = build_hook_output("[loop] Summary\nx: 1")
        assert "\n" not in out.rstrip("\n")  # newlines only inside the JSON string
        json.loads(out)  # does not raise


class TestBackstopIsReadOnly:
    """A Stop hook runs with no agent in the loop. Whatever the fetch does by
    default, the hook's run must only read the PR."""

    def test_backstop_args_turn_off_every_write_and_the_judge(self):
        args = backstop_args("https://github.com/o/r/pull/7")
        assert args[:2] == ["--pr", "https://github.com/o/r/pull/7"]
        assert "--cycle-summary" in args and "--auto-snapshot" in args
        assert "--no-resolve-outdated" in args
        assert "--no-resolve-addressed-by-reply" in args
        assert args[args.index("--judge-mode") + 1] == "off"
        # Nothing that asks for a write.
        for flag in ("--record-run", "--sticky-receipt", "--post-receipt", "--resolve-outdated"):
            assert flag not in args

    def test_the_hook_runs_the_fetch_with_exactly_those_args(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv("GGRL_STATE_DIR", str(tmp_path))
        save_sticky_state({
            "o/r#7": {"run": {
                "started_at": "2026-06-06T10:00:00Z",
                "update_seq": 2, "last_summary_seq": 1,
            }},
        })
        touch_sentinel()
        monkeypatch.setattr("sys.stdin", io.StringIO("{}"))
        monkeypatch.setattr(loop_summary_hook, "resolve_current_repo", lambda: "o/r")
        calls: list = []

        class _Done:
            stdout = "[loop] Summary (auto): open 0\n"

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return _Done()

        monkeypatch.setattr(loop_summary_hook.subprocess, "run", fake_run)

        assert summary_hook_main() == 0

        assert len(calls) == 1
        cmd = calls[0]
        assert cmd[1].endswith("fetch_gemini_threads.py")
        assert cmd[2:] == backstop_args("https://github.com/o/r/pull/7")
        assert json.loads(capsys.readouterr().out) == {"systemMessage": "[loop] Summary (auto): open 0"}
