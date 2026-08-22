"""Tests for handing a prompt to a Claude Code session."""
import logging
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

logging.disable(logging.CRITICAL)

from deliver import deliver, input_box_busy  # noqa: E402
from sessions import Session  # noqa: E402


class FakeRun:
    """Stands in for subprocess.run; scripted per tmux subcommand."""

    def __init__(self, pane_exists=True, pane_text="❯ \xa0"):
        self.calls: list[list[str]] = []
        self.pane_exists = pane_exists
        self.pane_text = pane_text

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        stdout, code = "", 0
        if "display-message" in argv:
            stdout, code = ("%7\n", 0) if self.pane_exists else ("", 1)
        elif "capture-pane" in argv:
            stdout = self.pane_text
        return type("R", (), {"returncode": code, "stdout": stdout, "stderr": ""})()

    def sent(self):
        return [c for c in self.calls if "send-keys" in c]


class DeliverTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cwd = self.tmp / "Alpha"
        self.cwd.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def session(self, live=True, pane="%7"):
        return Session(session_id="aaaa-1111", name="alpha-1", cwd=self.cwd,
                       live=live, tmux_pane=pane, project="Alpha")


class TestTmuxDelivery(DeliverTestCase):
    def test_a_live_pane_gets_the_text_typed_into_it(self):
        run = FakeRun()
        result = deliver(self.session(), "carry on please", run=run)
        self.assertTrue(result.ok)
        self.assertEqual(result.method, "tmux")
        self.assertIn(["tmux", "send-keys", "-t", "%7", "-l", "--", "carry on please"],
                      run.sent())

    def test_the_text_is_submitted_with_a_separate_enter(self):
        run = FakeRun()
        deliver(self.session(), "hello", run=run)
        self.assertEqual(run.sent()[-1], ["tmux", "send-keys", "-t", "%7", "Enter"])

    def test_the_pane_is_checked_before_anything_is_typed(self):
        run = FakeRun()
        deliver(self.session(), "hello", run=run)
        self.assertIn("display-message", run.calls[0])

    def test_newlines_are_flattened_so_nothing_submits_early(self):
        run = FakeRun()
        deliver(self.session(), "line one\nline two\n\nline three", run=run)
        typed = run.sent()[0][-1]
        self.assertNotIn("\n", typed)
        self.assertIn("line one", typed)
        self.assertIn("line three", typed)

    def test_a_half_typed_prompt_in_the_pane_blocks_delivery(self):
        run = FakeRun(pane_text="❯ half written thought")
        result = deliver(self.session(), "hello", run=run)
        self.assertFalse(result.ok)
        self.assertEqual(run.sent(), [])

    def test_a_vanished_pane_falls_back_to_headless(self):
        run = FakeRun(pane_exists=False)
        result = deliver(self.session(), "hello", run=run)
        self.assertEqual(result.method, "headless")
        self.assertEqual(run.sent(), [])


class TestHeadlessDelivery(DeliverTestCase):
    def test_a_closed_session_is_resumed_headlessly(self):
        result = deliver(self.session(live=False, pane=None), "carry on", run=FakeRun())
        self.assertTrue(result.ok)
        self.assertEqual(result.method, "headless")

    def test_the_command_resumes_that_session_in_a_fork(self):
        result = deliver(self.session(live=False, pane=None), "carry on", run=FakeRun())
        self.assertIn("--resume", result.command)
        self.assertIn("aaaa-1111", result.command)
        self.assertIn("--fork-session", result.command)

    def test_the_prompt_is_passed_to_the_command(self):
        result = deliver(self.session(live=False, pane=None), "carry on", run=FakeRun())
        self.assertIn("carry on", result.command)

    def test_it_runs_in_the_session_working_directory(self):
        result = deliver(self.session(live=False, pane=None), "carry on", run=FakeRun())
        self.assertEqual(result.cwd, self.cwd)

    def test_headless_is_never_started_by_deliver_itself(self):
        run = FakeRun()
        deliver(self.session(live=False, pane=None), "carry on", run=run)
        self.assertEqual(run.calls, [])

    def test_headless_can_be_switched_off(self):
        result = deliver(self.session(live=False, pane=None), "carry on",
                         run=FakeRun(), allow_headless=False)
        self.assertFalse(result.ok)
        self.assertEqual(result.method, "none")


class TestRefusals(DeliverTestCase):
    def test_a_session_whose_directory_is_gone_is_refused(self):
        shutil.rmtree(self.cwd)
        result = deliver(self.session(), "hello", run=FakeRun())
        self.assertFalse(result.ok)
        self.assertIn("working directory", result.detail)

    def test_a_session_with_no_known_directory_is_refused(self):
        session = self.session()
        session.cwd = None
        result = deliver(session, "hello", run=FakeRun())
        self.assertFalse(result.ok)
        self.assertIn("working directory", result.detail)

    def test_empty_text_is_refused(self):
        result = deliver(self.session(), "   ", run=FakeRun())
        self.assertFalse(result.ok)


class TestInputBoxDetection(unittest.TestCase):
    def test_an_empty_prompt_box_is_not_busy(self):
        self.assertFalse(input_box_busy("some output\n───────\n❯ \xa0\n───────\n"))

    def test_typed_text_makes_it_busy(self):
        self.assertTrue(input_box_busy("───────\n❯ fix the thing\n───────\n"))

    def test_only_the_last_prompt_line_counts(self):
        pane = "❯ /ultrareview\n  ...output...\n───────\n❯ \xa0\n───────\n"
        self.assertFalse(input_box_busy(pane))

    def test_a_pane_with_no_prompt_marker_is_not_busy(self):
        self.assertFalse(input_box_busy("just some scrollback\n"))


if __name__ == "__main__":
    unittest.main()
