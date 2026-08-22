"""Tests for the `inbox` command line that Claude drives."""
import io
import json
import logging
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

logging.disable(logging.CRITICAL)

from fakes import (ALLOWED, FakeDeliver, FakeSessions, FakeTelegram,  # noqa: E402
                   text_update)
import inbox  # noqa: E402
from store import InboxMessage, Store  # noqa: E402


class CliTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.workspace = self.tmp / "workspace"
        (self.workspace / "AlphaSite" / "src").mkdir(parents=True)
        (self.workspace / "BetaShop").mkdir(parents=True)
        self.store = Store(self.tmp / "inbox", workspace_roots=[self.workspace])
        self.store.set_config(allowed_user_ids=[ALLOWED])
        self.api = FakeTelegram()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def add(self, project="AlphaSite", message_id=42, text="کار اول", media=(), meta=None):
        message = InboxMessage(
            message_id=message_id,
            chat_id=ALLOWED,
            date=datetime(2026, 8, 22, 10, 0, 0, tzinfo=timezone.utc),
            text=text,
            meta=meta or {},
        )
        return self.store.save(project, message, media)

    def run_cli(self, *argv, cwd=None):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = inbox.main(
                list(argv), store=self.store, api=self.api, cwd=cwd or self.tmp,
                sessions=getattr(self, "sessions", None),
                deliver=getattr(self, "deliver", None),
            )
        return code, out.getvalue()


class TestList(CliTestCase):
    def test_json_output_lists_pending_messages(self):
        self.add()
        _, out = self.run_cli("list", "--json")
        payload = json.loads(out)
        self.assertEqual(len(payload), 1)
        self.assertEqual(payload[0]["text"], "کار اول")
        self.assertEqual(payload[0]["project"], "AlphaSite")

    def test_listing_is_scoped_to_the_project_of_the_current_directory(self):
        self.add(project="AlphaSite", message_id=1)
        self.add(project="BetaShop", message_id=2)
        _, out = self.run_cli("list", "--json", cwd=self.workspace / "AlphaSite" / "src")
        payload = json.loads(out)
        self.assertEqual([m["project"] for m in payload], ["AlphaSite"])

    def test_all_overrides_the_current_directory(self):
        self.add(project="AlphaSite", message_id=1)
        self.add(project="BetaShop", message_id=2)
        _, out = self.run_cli("list", "--json", "--all", cwd=self.workspace / "AlphaSite")
        self.assertEqual(len(json.loads(out)), 2)

    def test_media_is_reported_as_absolute_paths(self):
        self.add(media=[("photo-1.jpg", b"x")])
        _, out = self.run_cli("list", "--json")
        path = Path(json.loads(out)[0]["media"][0])
        self.assertTrue(path.is_absolute())
        self.assertTrue(path.exists())

    def test_an_empty_queue_is_reported_plainly(self):
        code, out = self.run_cli("list")
        self.assertEqual(code, 0)
        self.assertIn("0", out)


class TestShow(CliTestCase):
    def test_show_prints_the_full_text(self):
        self.add(text="یک متن طولانی برای تست")
        _, out = self.run_cli("show", "42")
        self.assertIn("یک متن طولانی برای تست", out)

    def test_show_accepts_the_file_stem_as_an_id(self):
        path = self.add()
        _, out = self.run_cli("show", path.stem)
        self.assertIn("کار اول", out)

    def test_show_of_an_unknown_id_fails(self):
        code, _ = self.run_cli("show", "999")
        self.assertEqual(code, 1)


class TestDone(CliTestCase):
    def test_done_moves_the_message_out_of_pending(self):
        self.add()
        self.run_cli("done", "42", "--note", "انجام شد")
        self.assertEqual(self.store.list_pending(), [])

    def test_done_replies_to_the_original_telegram_message(self):
        self.add()
        self.run_cli("done", "42", "--note", "فرم ساخته شد")
        self.assertEqual(self.api.sent[-1]["reply_to_message_id"], 42)
        self.assertIn("فرم ساخته شد", self.api.sent[-1]["text"])

    def test_done_keeps_the_note_in_the_archived_file(self):
        self.add()
        self.run_cli("done", "42", "--note", "یادداشت")
        archived = self.store.list_done("AlphaSite")[0]
        self.assertEqual(archived.meta["done_note"], "یادداشت")

    def test_done_without_telegram_still_archives(self):
        self.add()
        code, _ = self.run_cli("done", "42", "--note", "بدون شبکه", "--quiet")
        self.assertEqual(code, 0)
        self.assertEqual(self.api.sent, [])
        self.assertEqual(self.store.list_pending(), [])

    def test_done_on_an_unknown_id_fails_without_touching_the_queue(self):
        self.add()
        code, _ = self.run_cli("done", "777", "--note", "x")
        self.assertEqual(code, 1)
        self.assertEqual(len(self.store.list_pending()), 1)


    def test_the_reply_reports_what_was_attached(self):
        self.add(media=[("photo-1.jpg", b"x")], meta={"kinds": {"photo": 1}})
        self.run_cli("done", "42", "--note", "درست شد")
        self.assertIn("عکس", self.api.sent[-1]["text"])

    def test_a_text_only_message_gets_no_attachment_line(self):
        self.add()
        self.run_cli("done", "42", "--note", "درست شد")
        self.assertNotIn("ضمیمه", self.api.sent[-1]["text"])


class TestAsk(CliTestCase):
    def test_ask_sends_a_question_as_a_reply(self):
        self.add()
        self.run_cli("ask", "42", "کدام صفحه؟")
        self.assertEqual(self.api.sent[-1]["reply_to_message_id"], 42)
        self.assertIn("کدام صفحه؟", self.api.sent[-1]["text"])

    def test_ask_leaves_the_message_pending(self):
        self.add()
        self.run_cli("ask", "42", "کدام صفحه؟")
        self.assertEqual(len(self.store.list_pending()), 1)


class TestProjectsAndStatus(CliTestCase):
    def test_projects_lists_the_discovered_projects(self):
        _, out = self.run_cli("projects")
        self.assertIn("AlphaSite", out)
        self.assertIn("BetaShop", out)

    def test_status_reports_the_queue_size(self):
        self.add()
        _, out = self.run_cli("status")
        self.assertIn("AlphaSite", out)
        self.assertIn("1", out)


class TestFetch(CliTestCase):
    def test_fetch_pulls_waiting_messages_without_the_daemon(self):
        self.api.push(text_update(1, "پیام تازه"))
        self.store.set_state(sticky_project="AlphaSite", sticky_until=9e18)
        self.run_cli("fetch")
        self.assertEqual(len(self.store.list_pending("AlphaSite")), 1)


class TestSend(CliTestCase):
    """Claude hands a rendered chart or screenshot back through the same bot."""

    def file(self, name="chart.png", blob=b"PNG"):
        path = self.tmp / name
        path.write_bytes(blob)
        return path

    def test_a_file_is_uploaded_as_a_document(self):
        code, _ = self.run_cli("send", str(self.file()))
        self.assertEqual(code, 0)
        self.assertEqual(self.api.uploads[-1]["kind"], "document")
        self.assertTrue(self.api.uploads[-1]["path"].endswith("chart.png"))

    def test_documents_are_the_default_so_screenshots_keep_full_resolution(self):
        self.run_cli("send", str(self.file()))
        self.assertNotEqual(self.api.uploads[-1]["kind"], "photo")

    def test_the_photo_flag_sends_a_compressed_photo_instead(self):
        self.run_cli("send", str(self.file()), "--photo")
        self.assertEqual(self.api.uploads[-1]["kind"], "photo")

    def test_the_caption_is_passed_along(self):
        self.run_cli("send", str(self.file()), "--caption", "نمودار فروش")
        self.assertEqual(self.api.uploads[-1]["caption"], "نمودار فروش")

    def test_it_goes_to_the_allowed_user_by_default(self):
        self.run_cli("send", str(self.file()))
        self.assertEqual(self.api.uploads[-1]["chat_id"], ALLOWED)

    def test_several_files_are_sent_in_one_call(self):
        self.run_cli("send", str(self.file("a.png")), str(self.file("b.png")))
        self.assertEqual(len(self.api.uploads), 2)

    def test_a_missing_file_fails_without_uploading_anything(self):
        code, _ = self.run_cli("send", str(self.tmp / "nope.png"))
        self.assertEqual(code, 1)
        self.assertEqual(self.api.uploads, [])


class TestSessionCommands(CliTestCase):
    def setUp(self):
        super().setUp()
        from sessions import Session, Turn
        self.alpha = Session("aaaa-1111", "alpha-1", self.workspace / "AlphaSite",
                             live=True, tmux_pane="%7", project="AlphaSite")
        self.sessions = FakeSessions([self.alpha],
                                     turns=[Turn("user", "fix it"), Turn("assistant", "fixed")])
        self.deliver = FakeDeliver()

    def test_sessions_lists_what_is_running(self):
        _, out = self.run_cli("sessions")
        self.assertIn("alpha-1", out)
        self.assertIn("AlphaSite", out)

    def test_sessions_json_is_machine_readable(self):
        _, out = self.run_cli("sessions", "--json")
        payload = json.loads(out)
        self.assertEqual(payload[0]["name"], "alpha-1")
        self.assertTrue(payload[0]["live"])

    def test_tail_prints_the_recent_turns(self):
        _, out = self.run_cli("tail", "alpha-1")
        self.assertIn("fix it", out)
        self.assertIn("fixed", out)

    def test_tail_of_an_unknown_session_fails(self):
        code, _ = self.run_cli("tail", "ghost")
        self.assertEqual(code, 1)

    def test_deliver_hands_the_text_to_the_session(self):
        code, out = self.run_cli("deliver", "alpha-1", "carry on")
        self.assertEqual(code, 0)
        self.assertEqual(self.deliver.calls[-1]["text"], "carry on")
        self.assertIn("%7", out)

    def test_deliver_to_an_unknown_session_fails(self):
        code, _ = self.run_cli("deliver", "ghost", "carry on")
        self.assertEqual(code, 1)
        self.assertEqual(self.deliver.calls, [])

    def test_a_refused_delivery_exits_non_zero(self):
        from deliver import Delivery
        self.deliver.result = Delivery(False, "none", "pane is busy")
        code, _ = self.run_cli("deliver", "alpha-1", "carry on")
        self.assertEqual(code, 1)


class TestClear(CliTestCase):
    def test_clear_needs_confirmation(self):
        self.add()
        code, out = self.run_cli("clear", "--project", "AlphaSite")
        self.assertEqual(code, 1)
        self.assertEqual(len(self.store.list_pending()), 1)

    def test_clear_with_yes_empties_the_queue(self):
        self.add()
        code, _ = self.run_cli("clear", "--project", "AlphaSite", "--yes")
        self.assertEqual(code, 0)
        self.assertEqual(self.store.list_pending(), [])

    def test_cleared_messages_are_archived(self):
        self.add()
        self.run_cli("clear", "--project", "AlphaSite", "--yes")
        self.assertEqual(len(self.store.list_done("AlphaSite")), 1)


class TestMaintenance(CliTestCase):
    def test_link_creates_usermessages_symlinks_for_every_project(self):
        self.run_cli("link")
        self.assertTrue((self.workspace / "AlphaSite" / "userMessages").is_symlink())
        self.assertTrue((self.workspace / "BetaShop" / "userMessages").is_symlink())

    def test_doctor_reports_the_bot_identity(self):
        _, out = self.run_cli("doctor")
        self.assertIn("example_inbox_bot", out)


if __name__ == "__main__":
    unittest.main()
