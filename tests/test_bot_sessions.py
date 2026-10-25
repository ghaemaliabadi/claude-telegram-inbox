"""Tests for the session commands the bot exposes in Telegram."""
import logging
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

logging.disable(logging.CRITICAL)

from fakes import (ALLOWED, FakeClock, FakeDeliver, FakeSessions,  # noqa: E402
                   FakeTelegram, callback_update, text_update)
from bot import InboxBot, build_continue_prompt  # noqa: E402
from deliver import Delivery  # noqa: E402
from sessions import Session, Turn  # noqa: E402
from store import InboxMessage, Store  # noqa: E402
from datetime import datetime, timezone  # noqa: E402


class BotSessionTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.workspace = self.tmp / "x"
        (self.workspace / "Alpha").mkdir(parents=True)
        (self.workspace / "Beta").mkdir(parents=True)
        self.store = Store(self.tmp / "inbox", workspace_roots=[self.workspace])
        self.store.set_config(allowed_user_ids=[ALLOWED], sticky_seconds=600)
        self.api = FakeTelegram()
        self.clock = FakeClock()
        self.alpha = Session("aaaa-1111", "alpha-1", self.workspace / "Alpha",
                             live=True, tmux_pane="%7", project="Alpha", updated_at=2000)
        self.beta = Session("bbbb-2222", "beta-1", self.workspace / "Beta",
                            live=False, project="Beta", updated_at=1000)
        self.sessions = FakeSessions([self.alpha, self.beta])
        self.deliver = FakeDeliver()
        self.bot = InboxBot(self.store, self.api, now=self.clock,
                            sessions=self.sessions, deliver=self.deliver)
        self._uid = 0

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def command(self, text):
        self._uid += 1
        self.api.push(text_update(self._uid, text, message_id=self._uid))
        self.bot.poll_once()

    def tap(self, data):
        self._uid += 1
        self.api.push(callback_update(self._uid, data, self.api.sent[-1]["message_id"]))
        self.bot.poll_once()

    def queue(self, project="Alpha", message_id=41, text="fix the header", media=()):
        message = InboxMessage(message_id=message_id, chat_id=ALLOWED,
                               date=datetime(2026, 8, 22, 10, 0, tzinfo=timezone.utc),
                               text=text)
        return self.store.save(project, message, media)


class TestSessionsCommand(BotSessionTestCase):
    def test_it_offers_a_button_per_session(self):
        self.command("/sessions")
        actions = [b["callback_data"]
                   for row in self.api.sent[-1]["reply_markup"]["inline_keyboard"] for b in row]
        self.assertIn("s:aaaa-1111", actions)
        self.assertIn("s:bbbb-2222", actions)

    def test_running_sessions_are_marked(self):
        self.command("/sessions")
        labels = [b["text"]
                  for row in self.api.sent[-1]["reply_markup"]["inline_keyboard"] for b in row]
        # live sessions carry a status colour, closed ones the black dot
        self.assertTrue(any("alpha-1" in l and "⚫️" not in l for l in labels))
        self.assertTrue(any("⚫️" in l and "beta-1" in l for l in labels))

    def test_with_no_sessions_at_all_it_says_so(self):
        self.bot.sessions = self.bot.hub.sessions = FakeSessions([])
        self.bot.hub.invalidate()
        self.command("/sessions")
        self.assertIsNone(self.api.sent[-1]["reply_markup"])


class TestChoosingASession(BotSessionTestCase):
    def test_tapping_stores_the_choice(self):
        self.command("/sessions")
        self.tap("s:bbbb-2222")
        self.assertEqual(self.store.state["selected_session"], "bbbb-2222")

    def test_tapping_also_selects_that_session_project(self):
        self.command("/sessions")
        self.tap("s:bbbb-2222")
        self.assertEqual(self.store.state["sticky_project"], "Beta")

    def test_tapping_confirms_which_session_is_active(self):
        self.command("/sessions")
        self.tap("s:aaaa-1111")
        # the choice is confirmed with the session's card and its buttons
        self.assertIn("alpha-1", self.api.sent[-1]["text"])
        self.assertTrue(self.api.sent[-1]["reply_markup"]["inline_keyboard"])

    def test_an_unknown_session_is_reported_not_stored(self):
        self.command("/sessions")
        self.tap("s:nope")
        self.assertIsNone(self.store.state["selected_session"])


class TestSessionCommand(BotSessionTestCase):
    def test_it_names_the_auto_detected_session(self):
        self.command("/session")
        self.assertIn("alpha-1", self.api.sent[-1]["text"])

    def test_it_names_the_chosen_one_once_picked(self):
        self.command("/sessions")
        self.tap("s:bbbb-2222")
        self.command("/session")
        self.assertIn("beta-1", self.api.sent[-1]["text"])


class TestLastCommand(BotSessionTestCase):
    def test_it_prints_the_recent_turns(self):
        self.sessions.turns = [Turn("user", "fix the header"),
                               Turn("assistant", "done, it was a float")]
        self.command("/last")
        body = self.api.sent[-1]["text"]
        self.assertIn("fix the header", body)
        self.assertIn("done, it was a float", body)

    def test_it_accepts_a_count(self):
        self.sessions.turns = [Turn("user", f"m{i}") for i in range(9)]
        self.command("/last 2")
        body = self.api.sent[-1]["text"]
        self.assertIn("m8", body)
        self.assertNotIn("m3", body)

    def test_an_empty_transcript_says_so(self):
        self.sessions.turns = []
        self.command("/last")
        self.assertTrue(self.api.sent[-1]["text"])

    def test_long_turns_are_trimmed(self):
        self.sessions.turns = [Turn("assistant", "x" * 4000)]
        self.command("/last")
        self.assertLess(len(self.api.sent[-1]["text"]), 4096)


class TestContinuePrompt(unittest.TestCase):
    def message(self, message_id, text, media):
        m = InboxMessage(message_id=message_id, chat_id=1,
                         date=datetime(2026, 8, 22, tzinfo=timezone.utc), text=text)
        m.path = Path(f"/inbox/pending/x--{message_id}.md")
        m.media = media
        return m

    def test_every_queued_message_is_listed_with_its_id(self):
        prompt = build_continue_prompt([self.message(41, "fix the header", [])])
        self.assertIn("41", prompt)
        self.assertIn("fix the header", prompt)

    def test_attachment_paths_are_absolute_and_present(self):
        prompt = build_continue_prompt([self.message(41, "look", ["a.jpg"])])
        self.assertIn("/inbox/pending/x--41/a.jpg", prompt)

    def test_the_extra_note_is_appended(self):
        prompt = build_continue_prompt([], note="start with the mobile view")
        self.assertIn("start with the mobile view", prompt)

    def test_claude_is_told_to_close_the_messages_out(self):
        prompt = build_continue_prompt([self.message(41, "x", [])])
        self.assertIn("inbox done", prompt)

    def test_an_empty_queue_still_produces_a_usable_prompt(self):
        self.assertTrue(build_continue_prompt([], note="carry on").strip())


class TestContinueUsesTheQueueProject(BotSessionTestCase):
    """The queue lives under the project you are sending to, not the session's."""

    def test_it_reads_the_queue_of_the_active_project(self):
        # messages are filed under Beta, but the only session runs in Alpha
        self.store.set_state(sticky_project="Beta", sticky_until=9e18)
        self.queue(project="Beta", text="fix the beta header")
        self.command("/continue")
        self.assertIn("fix the beta header", self.deliver.calls[-1]["text"])

    def test_it_says_which_project_it_looked_in_when_empty(self):
        self.store.set_state(sticky_project="Beta", sticky_until=9e18)
        self.command("/continue")
        self.assertIn("Beta", self.api.sent[-1]["text"])

    def test_a_mismatch_between_queue_and_session_is_pointed_out(self):
        self.store.set_state(sticky_project="Beta", sticky_until=9e18)
        self.queue(project="Beta")
        self.command("/continue")
        self.assertIn("Alpha", self.api.sent[-1]["text"])

    def test_without_a_sticky_project_it_uses_the_session_project(self):
        self.queue(project="Alpha")
        self.command("/continue")
        self.assertIn("fix the header", self.deliver.calls[-1]["text"])


class TestQueueCommand(BotSessionTestCase):
    """Each queued item is answered as a reply, so tapping it jumps there."""

    def test_every_pending_message_gets_a_reply_pointing_at_it(self):
        self.store.set_state(sticky_project="Alpha", sticky_until=9e18)
        self.queue(message_id=41)
        self.queue(message_id=42, text="and this one")
        self.command("/queue")
        replied = [m["reply_to_message_id"] for m in self.api.sent if m["reply_to_message_id"]]
        self.assertIn(41, replied)
        self.assertIn(42, replied)

    def test_the_reply_names_the_id(self):
        self.store.set_state(sticky_project="Alpha", sticky_until=9e18)
        self.queue(message_id=41)
        self.command("/queue")
        self.assertTrue(any("41" in m["text"] for m in self.api.sent))

    def test_an_empty_queue_just_says_so(self):
        self.store.set_state(sticky_project="Alpha", sticky_until=9e18)
        self.command("/queue")
        self.assertEqual([m for m in self.api.sent if m["reply_to_message_id"]], [])

    def test_a_huge_queue_is_capped(self):
        self.store.set_state(sticky_project="Alpha", sticky_until=9e18)
        for i in range(15):
            self.queue(message_id=100 + i)
        self.command("/queue")
        replies = [m for m in self.api.sent if m["reply_to_message_id"]]
        self.assertLessEqual(len(replies), 10)


class TestClearCommand(BotSessionTestCase):
    def test_it_asks_before_throwing_anything_away(self):
        self.store.set_state(sticky_project="Alpha", sticky_until=9e18)
        self.queue()
        self.command("/clear")
        self.assertIsNotNone(self.api.sent[-1]["reply_markup"])
        self.assertEqual(len(self.store.list_pending("Alpha")), 1)

    def test_confirming_empties_the_queue(self):
        self.store.set_state(sticky_project="Alpha", sticky_until=9e18)
        self.queue()
        self.command("/clear")
        self.tap("clear:Alpha")
        self.assertEqual(self.store.list_pending("Alpha"), [])

    def test_declining_keeps_everything(self):
        self.store.set_state(sticky_project="Alpha", sticky_until=9e18)
        self.queue()
        self.command("/clear")
        self.tap("clear:")
        self.assertEqual(len(self.store.list_pending("Alpha")), 1)

    def test_clearing_an_empty_queue_asks_nothing(self):
        self.store.set_state(sticky_project="Alpha", sticky_until=9e18)
        self.command("/clear")
        self.assertIsNone(self.api.sent[-1]["reply_markup"])


class TestContinueCommand(BotSessionTestCase):
    def test_it_delivers_to_the_detected_session(self):
        self.queue()
        self.command("/continue")
        self.assertEqual(self.deliver.calls[-1]["session"].name, "alpha-1")

    def test_the_delivered_text_carries_the_queued_work(self):
        self.queue(text="fix the header")
        self.command("/continue")
        self.assertIn("fix the header", self.deliver.calls[-1]["text"])

    def test_trailing_words_become_the_note(self):
        self.queue()
        self.command("/continue and start with mobile")
        self.assertIn("and start with mobile", self.deliver.calls[-1]["text"])

    def test_it_confirms_where_the_text_landed(self):
        self.queue()
        self.command("/continue")
        self.assertIn("alpha-1", self.api.sent[-1]["text"])
        self.assertIn("ترمینال", self.api.sent[-1]["text"])

    def test_queued_messages_stay_pending_for_claude_to_close(self):
        self.queue()
        self.command("/continue")
        self.assertEqual(len(self.store.list_pending("Alpha")), 1)

    def test_a_refusal_is_reported_and_nothing_is_claimed(self):
        self.deliver.result = Delivery(False, "none", "pane is busy", reason="busy")
        self.queue()
        self.command("/continue")
        self.assertNotIn("pane is busy", self.api.sent[-1]["text"])  # English detail, not for chat
        self.assertIn("تایپ", self.api.sent[-1]["text"])

    def test_an_unclear_pane_says_a_dialog_may_be_open(self):
        self.deliver.result = Delivery(False, "none", "cannot read the box", reason="unclear")
        self.queue()
        self.command("/continue")
        self.assertIn("دیالوگ", self.api.sent[-1]["text"])

    def test_a_draft_that_would_not_stash_points_to_the_channel(self):
        self.deliver.result = Delivery(False, "none", "pane is busy", reason="busy")
        self.queue()
        self.command("/continue")
        self.assertIn("کانال", self.api.sent[-1]["text"])

    def test_a_second_continue_does_not_resend_the_same_items(self):
        self.queue()
        self.command("/continue")
        self.assertEqual(len(self.deliver.calls), 1)
        self.command("/continue")
        self.assertEqual(len(self.deliver.calls), 1)
        self.assertIn("/continue!", self.api.sent[-1]["text"])

    def test_the_bang_form_resends_what_was_already_delivered(self):
        self.queue()
        self.command("/continue")
        self.command("/continue!")
        self.assertEqual(len(self.deliver.calls), 2)
        self.assertIn("fix the header", self.deliver.calls[-1]["text"])

    def test_the_bang_form_forces_delivery(self):
        self.queue()
        self.command("/continue!")
        self.assertTrue(self.deliver.calls[-1]["force"])

    def test_the_plain_form_does_not_force(self):
        self.queue()
        self.command("/continue")
        self.assertFalse(self.deliver.calls[-1]["force"])

    def test_the_bang_form_still_passes_a_note(self):
        self.queue()
        self.command("/continue! و از موبایل شروع کن")
        self.assertIn("و از موبایل شروع کن", self.deliver.calls[-1]["text"])

    def test_with_no_session_it_asks_which_one(self):
        self.bot.sessions = FakeSessions([])
        self.command("/continue")
        self.assertIn("/sessions", self.api.sent[-1]["text"])

    def test_an_empty_queue_with_nothing_to_add_is_refused(self):
        self.command("/continue")
        self.assertEqual(self.deliver.calls, [])
        self.assertIn("خالی", self.api.sent[-1]["text"])

    def test_an_empty_queue_still_delivers_a_written_note(self):
        self.command("/continue بریم سراغ تست‌ها")
        self.assertIn("بریم سراغ تست‌ها", self.deliver.calls[-1]["text"])

    def test_the_fallback_reason_is_explained_not_guessed(self):
        self.deliver.result = Delivery(True, "headless", "resuming", reason="no_tmux",
                                       command=["claude"], cwd=Path("/tmp"))
        self.bot.spawn_headless = lambda delivery, chat_id: None
        self.queue()
        self.command("/continue")
        self.assertIn("tmux", self.api.sent[-1]["text"])

    def test_headless_delivery_is_announced_and_started(self):
        started = []
        self.deliver.result = Delivery(True, "headless", "resuming aaaa-111 in a fork",
                                       reason="closed", command=["claude"], cwd=Path("/tmp"))
        self.bot.spawn_headless = lambda delivery, chat_id: started.append(delivery)
        self.queue()
        self.command("/continue")
        self.assertEqual(len(started), 1)
        self.assertIn("headless", self.api.sent[-1]["text"].lower())

    def test_headless_can_be_disabled_from_config(self):
        self.store.set_config(headless=False)
        self.queue()
        self.command("/continue")
        self.assertFalse(self.deliver.calls[-1]["allow_headless"])


if __name__ == "__main__":
    unittest.main()


class TestSessionCard(BotSessionTestCase):
    def setUp(self):
        super().setUp()
        self.slashed = []
        self.bot.hub.slash = lambda session, command: (
            self.slashed.append((session.session_id, command)) or Delivery(True, "channel"))

    def actions(self, markup):
        return [b.get("callback_data") for row in markup["inline_keyboard"] for b in row]

    def test_the_card_starts_short_with_a_more_button(self):
        self.store.set_state(selected_session="aaaa-1111")
        self.command("/session")
        actions = self.actions(self.api.sent[-1]["reply_markup"])
        self.assertIn("x:more:aaaa-111", actions)
        self.assertNotIn("x:compact:aaaa-111", actions)
        self.assertLessEqual(len(self.api.sent[-1]["reply_markup"]["inline_keyboard"]), 3)

    def test_more_opens_every_action_in_place_and_less_folds_it(self):
        self.store.set_state(selected_session="aaaa-1111")
        self.command("/session")
        self.tap("x:more:aaaa-111")
        markup = self.api.edited[-1]["reply_markup"]
        for action in ("compact", "commit", "diff", "model", "watch", "pilot", "close", "last"):
            self.assertIn(f"x:{action}:aaaa-111", self.actions(markup))
        self.tap("x:less:aaaa-111")
        self.assertIn("x:more:aaaa-111", self.actions(self.api.edited[-1]["reply_markup"]))

    def test_compact_asks_before_doing_anything(self):
        self.store.set_state(selected_session="aaaa-1111")
        self.command("/compact")
        self.assertEqual(self.slashed, [])
        self.assertIn("x:compactok:aaaa-111", self.actions(self.api.sent[-1]["reply_markup"]))

    def test_confirming_compacts_and_declining_does_not(self):
        self.store.set_state(selected_session="aaaa-1111")
        self.command("/compact")
        self.tap("x:compactno:aaaa-111")
        self.assertEqual(self.slashed, [])
        self.command("/compact")
        self.tap("x:compactok:aaaa-111")
        self.assertEqual(self.slashed, [("aaaa-1111", "/compact")])
