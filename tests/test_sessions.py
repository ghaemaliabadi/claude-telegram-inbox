"""Tests for reading Claude Code's own session state."""
import json
import logging
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

logging.disable(logging.CRITICAL)

from sessions import SessionIndex  # noqa: E402
from store import Store  # noqa: E402


def turn(kind, text, prompt_source=None, sidechain=False, timestamp="2026-08-22T10:00:00.000Z"):
    content = text if kind == "user" and isinstance(text, str) else [
        {"type": "text", "text": text}
    ]
    record = {
        "type": kind,
        "timestamp": timestamp,
        "isSidechain": sidechain,
        "cwd": "/tmp/x/Alpha",
        "message": {"content": content},
    }
    if prompt_source:
        record["promptSource"] = prompt_source
    return json.dumps(record, ensure_ascii=False)


class SessionTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.workspace = self.tmp / "x"
        (self.workspace / "Alpha").mkdir(parents=True)
        (self.workspace / "Beta").mkdir(parents=True)
        self.home = self.tmp / "claude"
        (self.home / "sessions").mkdir(parents=True)
        (self.home / "projects").mkdir(parents=True)
        self.store = Store(self.tmp / "inbox", workspace_roots=[self.workspace])
        self.alive_pids = set()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def descriptor(self, pid, session_id, cwd, name, status="idle", pane="%7", updated=1000,
                   alive=True, **extra):
        payload = {
            "pid": pid, "sessionId": session_id, "cwd": str(cwd), "name": name,
            "status": status, "tmux": f"7:@7.{pane}", "updatedAt": updated,
            "kind": "interactive",
        }
        payload.update(extra)
        (self.home / "sessions" / f"{pid}.json").write_text(json.dumps(payload))
        if alive:
            self.alive_pids.add(pid)

    def transcript(self, session_id, cwd, lines=()):
        folder = self.home / "projects" / str(cwd).replace("/", "-")
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{session_id}.jsonl"
        path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        return path

    def index(self):
        return SessionIndex(self.store, claude_home=self.home,
                            alive=lambda pid: pid in self.alive_pids)


class TestLiveSessions(SessionTestCase):
    def test_a_running_session_is_listed(self):
        self.descriptor(111, "aaa", self.workspace / "Alpha", "alpha-1")
        self.assertEqual([s.name for s in self.index().live()], ["alpha-1"])

    def test_a_descriptor_whose_process_is_gone_is_dropped(self):
        self.descriptor(222, "bbb", self.workspace / "Beta", "beta-1", alive=False)
        self.assertEqual(self.index().live(), [])

    def test_live_sessions_come_newest_first(self):
        self.descriptor(111, "aaa", self.workspace / "Alpha", "older", updated=1000)
        self.descriptor(112, "ccc", self.workspace / "Beta", "newer", updated=2000)
        self.assertEqual([s.name for s in self.index().live()], ["newer", "older"])

    def test_the_project_is_resolved_from_the_working_directory(self):
        self.descriptor(111, "aaa", self.workspace / "Alpha", "alpha-1")
        self.assertEqual(self.index().live()[0].project, "Alpha")

    def test_a_session_outside_any_project_still_lists(self):
        self.descriptor(111, "aaa", self.tmp / "elsewhere", "stray")
        session = self.index().live()[0]
        self.assertIsNone(session.project)

    def test_the_tmux_pane_is_extracted(self):
        self.descriptor(111, "aaa", self.workspace / "Alpha", "alpha-1", pane="%9")
        self.assertEqual(self.index().live()[0].tmux_pane, "%9")

    def test_a_pane_on_another_tmux_server_is_not_ours(self):
        import os
        me = os.getpid()
        self.descriptor(me, "aaa", self.workspace / "Alpha", "mine", pane="%9")
        index = SessionIndex(self.store, claude_home=self.home, alive=lambda pid: True,
                             panes=lambda: {"%9": 999999})
        self.assertIsNone(index.live()[0].tmux_pane)
        index.panes = lambda: {"%9": os.getppid()}
        self.assertEqual(index.live()[0].tmux_pane, "%9")

    def test_a_session_without_tmux_has_no_pane(self):
        self.descriptor(111, "aaa", self.workspace / "Alpha", "alpha-1")
        (self.home / "sessions" / "111.json").write_text(json.dumps(
            {"pid": 111, "sessionId": "aaa", "cwd": str(self.workspace / "Alpha"),
             "name": "alpha-1", "updatedAt": 1}))
        self.assertIsNone(self.index().live()[0].tmux_pane)

    def test_a_corrupt_descriptor_is_skipped_not_fatal(self):
        (self.home / "sessions" / "999.json").write_text("{not json")
        self.descriptor(111, "aaa", self.workspace / "Alpha", "alpha-1")
        self.assertEqual(len(self.index().live()), 1)

    def test_no_sessions_directory_at_all_is_fine(self):
        shutil.rmtree(self.home / "sessions")
        self.assertEqual(self.index().live(), [])


class TestRecentSessions(SessionTestCase):
    def test_a_closed_session_is_found_through_its_transcript(self):
        self.transcript("bbb", self.workspace / "Beta", [turn("user", "hi", "typed")])
        names = [s.session_id for s in self.index().recent()]
        self.assertIn("bbb", names)

    def test_closed_sessions_are_marked_not_live(self):
        self.transcript("bbb", self.workspace / "Beta", [turn("user", "hi", "typed")])
        self.assertFalse(self.index().recent()[0].live)

    def test_live_sessions_are_listed_before_closed_ones(self):
        self.transcript("bbb", self.workspace / "Beta", [turn("user", "hi", "typed")])
        self.descriptor(111, "aaa", self.workspace / "Alpha", "alpha-1")
        self.transcript("aaa", self.workspace / "Alpha", [turn("user", "hi", "typed")])
        self.assertTrue(self.index().recent()[0].live)

    def test_a_live_session_is_not_listed_twice(self):
        self.descriptor(111, "aaa", self.workspace / "Alpha", "alpha-1")
        self.transcript("aaa", self.workspace / "Alpha", [turn("user", "hi", "typed")])
        ids = [s.session_id for s in self.index().recent()]
        self.assertEqual(ids.count("aaa"), 1)

    def test_the_limit_is_honoured(self):
        for i in range(5):
            self.transcript(f"s{i}", self.workspace / "Beta", [turn("user", "hi", "typed")])
        self.assertEqual(len(self.index().recent(limit=3)), 3)

    def test_a_transcript_with_no_recorded_cwd_has_no_cwd(self):
        # "." would exist, so a headless run would fire in the wrong directory
        folder = self.home / "projects" / "-somewhere"
        folder.mkdir(parents=True)
        (folder / "ccc.jsonl").write_text('{"type":"summary"}\n', encoding="utf-8")
        session = [s for s in self.index().recent() if s.session_id == "ccc"][0]
        self.assertIsNone(session.cwd)

    def test_a_closed_session_learns_its_cwd_from_the_transcript(self):
        self.transcript("bbb", self.workspace / "Alpha", [turn("user", "hi", "typed")])
        self.assertEqual(self.index().recent()[0].cwd, Path("/tmp/x/Alpha"))


class TestFinding(SessionTestCase):
    def setUp(self):
        super().setUp()
        self.descriptor(111, "aaaaaaaa-1111", self.workspace / "Alpha", "alpha-1")
        self.descriptor(112, "bbbbbbbb-2222", self.workspace / "Beta", "beta-1", updated=900)

    def test_find_by_full_id(self):
        self.assertEqual(self.index().find("aaaaaaaa-1111").name, "alpha-1")

    def test_find_by_id_prefix(self):
        self.assertEqual(self.index().find("aaaa").name, "alpha-1")

    def test_find_by_name(self):
        self.assertEqual(self.index().find("beta-1").session_id, "bbbbbbbb-2222")

    def test_an_unknown_reference_finds_nothing(self):
        self.assertIsNone(self.index().find("nope"))


class TestLatest(SessionTestCase):
    def test_the_newest_live_session_wins(self):
        self.descriptor(111, "aaa", self.workspace / "Alpha", "old", updated=1000)
        self.descriptor(112, "bbb", self.workspace / "Beta", "new", updated=2000)
        self.assertEqual(self.index().latest().name, "new")

    def test_a_session_in_the_wanted_project_is_preferred_over_a_newer_one(self):
        self.descriptor(111, "aaa", self.workspace / "Alpha", "alpha-1", updated=1000)
        self.descriptor(112, "bbb", self.workspace / "Beta", "beta-1", updated=2000)
        self.assertEqual(self.index().latest(project="Alpha").name, "alpha-1")

    def test_it_falls_back_to_the_newest_when_the_project_has_none(self):
        self.descriptor(112, "bbb", self.workspace / "Beta", "beta-1", updated=2000)
        self.assertEqual(self.index().latest(project="Alpha").name, "beta-1")

    def test_nothing_running_and_nothing_recorded_gives_nothing(self):
        self.assertIsNone(self.index().latest())


class TestTail(SessionTestCase):
    def tail(self, lines, n=5):
        self.descriptor(111, "aaa", self.workspace / "Alpha", "alpha-1")
        self.transcript("aaa", self.workspace / "Alpha", lines)
        index = self.index()
        return index.tail(index.find("aaa"), n)

    def test_real_user_prompts_and_assistant_replies_are_returned(self):
        turns = self.tail([turn("user", "fix the header", "typed"),
                           turn("assistant", "done, it was a float")])
        self.assertEqual([(t.role, t.text) for t in turns],
                         [("user", "fix the header"), ("assistant", "done, it was a float")])

    def test_tool_results_are_not_mistaken_for_user_messages(self):
        turns = self.tail([turn("user", "real one", "typed"),
                           turn("user", "tool output here")])  # no promptSource
        self.assertEqual([t.text for t in turns], ["real one"])

    def test_subagent_traffic_is_excluded(self):
        turns = self.tail([turn("user", "mine", "typed"),
                           turn("assistant", "subagent chatter", sidechain=True)])
        self.assertEqual([t.text for t in turns], ["mine"])

    def test_only_the_last_n_are_returned(self):
        lines = [turn("user", f"msg {i}", "typed") for i in range(10)]
        turns = self.tail(lines, n=3)
        self.assertEqual([t.text for t in turns], ["msg 7", "msg 8", "msg 9"])

    def test_the_oldest_of_the_tail_comes_first(self):
        turns = self.tail([turn("user", "first", "typed"), turn("user", "second", "typed")])
        self.assertEqual(turns[0].text, "first")

    def test_a_broken_line_does_not_stop_the_parse(self):
        self.descriptor(111, "aaa", self.workspace / "Alpha", "alpha-1")
        folder = self.home / "projects" / "-tmp-x-Alpha"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "aaa.jsonl").write_text(
            turn("user", "before", "typed") + "\n{oops\n" + turn("user", "after", "typed") + "\n",
            encoding="utf-8")
        index = self.index()
        self.assertEqual([t.text for t in index.tail(index.find("aaa"), 5)],
                         ["before", "after"])

    def test_an_empty_assistant_turn_is_dropped(self):
        turns = self.tail([turn("user", "hi", "typed"), turn("assistant", "   ")])
        self.assertEqual([t.text for t in turns], ["hi"])

    def test_a_session_with_no_transcript_tails_to_nothing(self):
        self.descriptor(111, "aaa", self.workspace / "Alpha", "alpha-1")
        index = self.index()
        self.assertEqual(index.tail(index.find("aaa"), 5), [])


if __name__ == "__main__":
    unittest.main()
