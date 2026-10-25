"""Tests for handing a prompt to a Claude Code session."""
import logging
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

logging.disable(logging.CRITICAL)

from deliver import (deliver, input_box_busy, input_box_state,  # noqa: E402
                     resolve_claude)
from sessions import Session  # noqa: E402


# what a real Claude pane looks like with an empty prompt
EMPTY_BOX = "\u2500" * 40 + "\n\u276f \xa0\n" + "\u2500" * 40 + "\n"


class FakeRun:
    """Stands in for subprocess.run; scripted per tmux subcommand."""

    def __init__(self, pane_exists=True, pane_text=EMPTY_BOX, stashes=False):
        self.calls: list[list[str]] = []
        self.pane_exists = pane_exists
        self.pane_text = pane_text
        # whether Ctrl+S empties the box, as Claude Code's prompt stash does
        self.stashes = stashes

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        if argv[-1] == "C-s" and self.stashes:
            self.pane_text = EMPTY_BOX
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

    def test_a_draft_that_will_not_stash_blocks_delivery(self):
        run = FakeRun(pane_text="\u2500" * 40 + "\n❯ half written thought\n" + "\u2500" * 40)
        result = deliver(self.session(), "hello", run=run, sleep=lambda _: None)
        self.assertFalse(result.ok)
        # it tried the stash, and typed nothing on top of the draft
        self.assertEqual(run.sent(), [["tmux", "send-keys", "-t", "%7", "C-s"]])

    def test_a_draft_is_stashed_so_only_the_prompt_is_sent(self):
        run = FakeRun(pane_text="\u2500" * 40 + "\n❯ half written thought\n" + "\u2500" * 40,
                      stashes=True)
        result = deliver(self.session(), "hello", run=run, sleep=lambda _: None)
        self.assertTrue(result.ok)
        self.assertEqual(result.reason, "stashed")
        self.assertEqual(run.sent(), [
            ["tmux", "send-keys", "-t", "%7", "C-s"],
            ["tmux", "send-keys", "-t", "%7", "-l", "--", "hello"],
            ["tmux", "send-keys", "-t", "%7", "Enter"],
        ])

    def test_a_vanished_pane_falls_back_to_headless(self):
        run = FakeRun(pane_exists=False)
        result = deliver(self.session(), "hello", run=run)
        self.assertEqual(result.method, "headless")
        self.assertEqual(run.sent(), [])


class TestFindingTheClaudeBinary(DeliverTestCase):
    """systemd gives the daemon a bare PATH, and claude usually lives in ~/.local/bin."""

    def test_the_path_is_used_when_it_has_claude(self):
        self.assertEqual(resolve_claude(which=lambda n: "/usr/bin/claude"), "/usr/bin/claude")

    def test_a_known_location_is_used_when_the_path_has_nothing(self):
        installed = self.tmp / "claude"
        installed.write_text("#!/bin/sh\n")
        installed.chmod(0o755)
        self.assertEqual(resolve_claude(which=lambda n: None, candidates=[installed]),
                         str(installed))

    def test_a_candidate_that_does_not_exist_is_skipped(self):
        self.assertIsNone(resolve_claude(which=lambda n: None,
                                         candidates=[self.tmp / "nope"]))

    def test_the_resolved_path_is_what_gets_run(self):
        installed = self.tmp / "claude"
        installed.write_text("#!/bin/sh\n")
        installed.chmod(0o755)
        result = deliver(self.session(live=False, pane=None), "carry on", run=FakeRun(),
                         claude_bin=str(installed))
        self.assertEqual(result.command[0], str(installed))

    def test_delivery_fails_cleanly_when_claude_cannot_be_found(self):
        result = deliver(self.session(live=False, pane=None), "carry on",
                         run=FakeRun(), claude_bin=None)
        self.assertFalse(result.ok)
        self.assertIn("claude", result.detail.lower())


class TestWhyItWentHeadless(DeliverTestCase):
    """The bot explains the fallback to the user, so the cause has to be exact."""

    def test_a_live_session_outside_tmux_says_so(self):
        session = self.session(pane=None)
        self.assertEqual(deliver(session, "hi", run=FakeRun()).reason, "no_tmux")

    def test_a_closed_session_says_it_is_closed(self):
        session = self.session(live=False, pane=None)
        self.assertEqual(deliver(session, "hi", run=FakeRun()).reason, "closed")

    def test_a_pane_that_disappeared_says_so(self):
        result = deliver(self.session(), "hi", run=FakeRun(pane_exists=False))
        self.assertEqual(result.reason, "pane_gone")

    def test_a_successful_tmux_delivery_has_no_fallback_reason(self):
        self.assertEqual(deliver(self.session(), "hi", run=FakeRun()).reason, "")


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


RULE = "─" * 40


class TestInputBoxDetection(unittest.TestCase):
    """The box is the region between the last two rule lines the TUI draws."""

    def test_an_empty_prompt_box_is_not_busy(self):
        self.assertFalse(input_box_busy(f"some output\n{RULE}\n❯ \xa0\n{RULE}\n"))

    def test_typed_text_makes_it_busy(self):
        self.assertTrue(input_box_busy(f"{RULE}\n❯ fix the thing\n{RULE}\n"))

    def test_an_echoed_command_above_the_box_is_ignored(self):
        pane = f"❯ /ultrareview\n  ...output...\n{RULE}\n❯ \xa0\n{RULE}\n"
        self.assertFalse(input_box_busy(pane))

    def test_a_draft_that_wrapped_onto_more_lines_is_still_seen(self):
        pane = f"{RULE}\n❯ the first half of a long\n  and here is the rest\n{RULE}\n"
        self.assertTrue(input_box_busy(pane))

    def test_the_status_line_under_the_box_is_not_a_draft(self):
        pane = (f"{RULE}\n❯ \xa0\n{RULE}\n"
                "  ⏵⏵ bypass permissions on (shift+tab to cycle) · esc to interrupt\n")
        self.assertFalse(input_box_busy(pane))

    def test_an_open_dialog_is_not_mistaken_for_a_draft(self):
        # "❯" also marks the selected option in Claude Code's modals
        trust = ("─" * 40 + "\n Quick safety check: is this a project you trust?\n"
                 " ❯ 1. Yes, I trust this folder\n   2. No, exit\n"
                 " Enter to confirm · Esc to cancel\n")
        self.assertEqual(input_box_state(trust), "unknown")

    def test_a_pane_that_has_not_painted_yet_is_unknown(self):
        self.assertEqual(input_box_state("\n\n\n"), "unknown")

    def test_a_titled_border_still_counts_as_the_box_edge(self):
        # Claude Code writes the session name into the top border
        titled = "─" * 30 + " karno " + "─" * 30
        self.assertEqual(input_box_state(f"{titled}\n❯ \xa0\n{RULE}\n"), "empty")
        self.assertEqual(input_box_state(f"{titled}\n❯ hello\n{RULE}\n"), "draft")

    def test_prose_is_not_mistaken_for_a_border(self):
        prose = "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents"
        self.assertEqual(input_box_state(f"{prose}\n❯ \xa0\n{prose}\n"), "unknown")

    def test_the_three_states_are_named(self):
        self.assertEqual(input_box_state(f"{RULE}\n❯ \xa0\n{RULE}\n"), "empty")
        self.assertEqual(input_box_state(f"{RULE}\n❯ hello\n{RULE}\n"), "draft")

    def test_busy_is_true_for_anything_that_is_not_a_clean_empty_box(self):
        self.assertFalse(input_box_busy(f"{RULE}\n❯ \xa0\n{RULE}\n"))
        self.assertTrue(input_box_busy(f"{RULE}\n❯ hello\n{RULE}\n"))
        self.assertTrue(input_box_busy("just some scrollback\n"))


class TestForcingPastTheBusyCheck(DeliverTestCase):
    """A rendered-text heuristic must never be a dead end."""

    def test_a_draft_that_cannot_be_stashed_refuses(self):
        run = FakeRun(pane_text=f"{RULE}\n❯ half a thought\n{RULE}\n")
        result = deliver(self.session(), "hello", run=run, sleep=lambda _: None)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "busy")

    def test_an_unreadable_pane_refuses_with_its_own_reason(self):
        run = FakeRun(pane_text=" ❯ 1. Yes, I trust this folder\n   2. No, exit\n")
        result = deliver(self.session(), "hello", run=run)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "unclear")

    def test_force_types_anyway(self):
        run = FakeRun(pane_text=" ❯ 1. Yes, I trust this folder\n   2. No, exit\n")
        result = deliver(self.session(), "hello", run=run, force=True)
        self.assertTrue(result.ok)
        self.assertEqual(result.method, "tmux")

    def test_force_does_not_skip_the_pane_existence_check(self):
        run = FakeRun(pane_exists=False)
        result = deliver(self.session(), "hello", run=run, force=True)
        self.assertEqual(result.method, "headless")


class TestChannelDelivery(DeliverTestCase):
    """The channel route never touches the pane at all."""

    def session(self, live=True, pane="%7", pid=4242):
        return Session(session_id="aaaa-1111", name="alpha-1", cwd=self.cwd,
                       live=live, tmux_pane=pane, project="Alpha", pid=pid)

    def test_a_session_with_the_channel_gets_it_without_keystrokes(self):
        from deliver import Delivery
        run = FakeRun(pane_text=f"{RULE}\n❯ my draft\n{RULE}\n")
        pushed = []

        def channel(session, text, meta):
            pushed.append((text, meta))
            return Delivery(True, "channel", "pushed")

        result = deliver(self.session(), "line one\nline two", run=run, channel=channel,
                         meta={"kind": "continue"})
        self.assertEqual(result.method, "channel")
        self.assertEqual(run.sent(), [])
        # newlines survive: a channel event is not typed, so Enter cannot fire early
        self.assertEqual(pushed, [("line one\nline two", {"kind": "continue"})])

    def test_no_channel_falls_back_to_tmux(self):
        run = FakeRun()
        result = deliver(self.session(), "hello", run=run, channel=lambda *a: None)
        self.assertEqual(result.method, "tmux")

    def test_channel_flag_is_read_from_the_command_line(self):
        from deliver import channel_enabled
        dev = ["claude", "--dangerously-load-development-channels", "server:inbox", "--resume", "x"]
        both = ["claude", "--channels=plugin:telegram@x,server:inbox"]
        plain = ["claude", "--resume", "x"]
        other = ["claude", "--channels", "plugin:telegram@claude-plugins-official"]
        self.assertTrue(channel_enabled(1, cmdline=lambda pid: dev))
        self.assertTrue(channel_enabled(1, cmdline=lambda pid: both))
        self.assertFalse(channel_enabled(1, cmdline=lambda pid: plain))
        self.assertFalse(channel_enabled(1, cmdline=lambda pid: other))
        self.assertFalse(channel_enabled(None))

    def test_a_real_socket_round_trip(self):
        import threading
        from channel_server import Relay
        import channel_server
        import deliver as deliver_module

        sent = []
        channel_server._send = sent.append
        folder = Path(tempfile.mkdtemp(dir="/tmp"))
        self.addCleanup(shutil.rmtree, folder, True)
        relay = Relay(4242)
        relay.path = folder / "4242.sock"
        channel_server.CHANNELS_DIR = folder
        relay.start()
        self.addCleanup(relay.stop)
        result = deliver_module.push_channel(self.session(), "hi there", {"msg_id": "7"},
                                             channels_dir=folder, enabled=lambda pid: True)
        self.assertTrue(result and result.ok)
        self.assertEqual(sent[0]["method"], "notifications/claude/channel")
        self.assertEqual(sent[0]["params"], {"content": "hi there", "meta": {"msg_id": "7"}})


if __name__ == "__main__":
    unittest.main()
