"""Tests for the polling bot: access control, routing, media, offsets."""
import logging
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

logging.disable(logging.CRITICAL)

from fakes import (ALLOWED, FakeClock, FakeTelegram, callback_update,  # noqa: E402
                   document_update, photo_update, text_update)
from bot import InboxBot  # noqa: E402
from store import HOLDING, Store  # noqa: E402


class BotTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.workspace = self.tmp / "workspace"
        (self.workspace / "AlphaSite").mkdir(parents=True)
        (self.workspace / "BetaShop").mkdir(parents=True)
        self.store = Store(self.tmp / "inbox", workspace_roots=[self.workspace])
        self.store.set_config(allowed_user_ids=[ALLOWED], sticky_seconds=600)
        self.api = FakeTelegram()
        self.clock = FakeClock()
        self.bot = InboxBot(self.store, self.api, now=self.clock, album_debounce=2.0)
        self._uid = 0

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # --- helpers: update ids must keep climbing, like the real API ---------
    def uid(self):
        self._uid += 1
        return self._uid

    def send_text(self, text, sender=ALLOWED):
        u = self.uid()
        self.api.push(text_update(u, text, message_id=u, sender=sender))
        return u

    def send_photo(self, file_id, caption="", media_group_id=None):
        u = self.uid()
        self.api.push(photo_update(u, file_id, caption=caption, message_id=u,
                                   media_group_id=media_group_id))
        return u

    def send_document(self, file_id, file_name):
        u = self.uid()
        self.api.push(document_update(u, file_id, file_name))
        return u

    def choose(self, project):
        prompt_id = self.api.sent[-1]["message_id"]
        u = self.uid()
        self.api.push(callback_update(u, f"p:{project}", prompt_id))
        self.bot.poll_once()
        return u

    def pending(self, project=None):
        return self.store.list_pending(project)

    def arm(self, project="AlphaSite"):
        """Get past the first project question so the sticky window is open."""
        self.send_text("اولین کار")
        self.bot.poll_once()
        self.choose(project)


class TestAccessControl(BotTestCase):
    def test_message_from_an_unknown_sender_is_not_stored(self):
        self.send_text("hello", sender=999)
        self.bot.poll_once()
        self.assertEqual(self.pending(), [])

    def test_unknown_sender_gets_no_reply(self):
        self.send_text("hello", sender=999)
        self.bot.poll_once()
        self.assertEqual(self.api.sent, [])

    def test_unknown_sender_update_is_still_acknowledged(self):
        last = self.send_text("hello", sender=999)
        self.bot.poll_once()
        self.assertEqual(self.store.state["offset"], last + 1)


class TestProjectPrompt(BotTestCase):
    def test_first_message_waits_in_holding(self):
        self.send_text("یه کاری برام بکن")
        self.bot.poll_once()
        self.assertEqual(len(self.pending(HOLDING)), 1)

    def test_first_message_triggers_a_question_with_project_buttons(self):
        self.send_text("کار")
        self.bot.poll_once()
        self.assertEqual(len(self.api.sent), 1)
        keyboard = self.api.sent[0]["reply_markup"]["inline_keyboard"]
        actions = [button["callback_data"] for row in keyboard for button in row]
        self.assertIn("p:AlphaSite", actions)
        self.assertIn("p:BetaShop", actions)

    def test_further_messages_edit_the_question_instead_of_asking_again(self):
        self.send_text("اول")
        self.bot.poll_once()
        self.send_text("دوم")
        self.bot.poll_once()
        self.assertEqual(len(self.api.sent), 1)
        self.assertIn("۲", self.api.edited[-1]["text"])

    def test_choosing_a_project_empties_holding(self):
        self.send_text("اول")
        self.bot.poll_once()
        self.choose("BetaShop")
        self.assertEqual(self.pending(HOLDING), [])
        self.assertEqual(len(self.pending("BetaShop")), 1)

    def test_choosing_a_project_answers_the_callback(self):
        self.send_text("اول")
        self.bot.poll_once()
        self.choose("BetaShop")
        self.assertEqual(len(self.api.answers), 1)

    def test_choosing_an_unknown_project_keeps_the_messages_in_holding(self):
        self.send_text("اول")
        self.bot.poll_once()
        self.choose("NoSuchProject")
        self.assertEqual(len(self.pending(HOLDING)), 1)


class TestStickyWindow(BotTestCase):
    def test_a_message_inside_the_window_is_not_questioned(self):
        self.arm()
        self.clock.advance(300)
        self.send_text("دوم")
        self.bot.poll_once()
        self.assertNotIn("کدام پروژه", self.api.sent[-1]["text"])
        # the receipt has its own buttons (send now / move / delete), but no project picker
        buttons = [b["callback_data"] for row in self.api.sent[-1]["reply_markup"]["inline_keyboard"]
                   for b in row]
        self.assertFalse(any(b.startswith("p:") for b in buttons))

    def test_a_message_inside_the_window_lands_in_the_sticky_project(self):
        self.arm()
        self.clock.advance(300)
        self.send_text("دوم")
        self.bot.poll_once()
        self.assertEqual(len(self.pending("AlphaSite")), 2)

    def test_a_message_after_the_window_is_questioned_again(self):
        self.arm()
        self.clock.advance(601)
        self.send_text("دوم")
        self.bot.poll_once()
        self.assertEqual(len(self.pending(HOLDING)), 1)
        self.assertEqual(len(self.api.sent), 2)

    def test_every_message_extends_the_window(self):
        self.arm()
        for _ in range(2):
            self.clock.advance(500)
            self.send_text("باز هم")
            self.bot.poll_once()
        self.assertEqual(len(self.pending("AlphaSite")), 3)

    def test_a_stored_message_is_acknowledged_with_a_reaction(self):
        self.arm()
        self.clock.advance(10)
        message_id = self.send_text("دوم")
        self.bot.poll_once()
        self.assertEqual(self.api.reactions[-1]["message_id"], message_id)


class TestMedia(BotTestCase):
    def test_a_photo_is_downloaded_beside_its_message(self):
        self.arm()
        self.api.register_file("pic1", b"JPEGDATA")
        self.send_photo("pic1", caption="این عکس")
        self.bot.poll_once()
        message = self.pending("AlphaSite")[-1]
        self.assertEqual(message.media, ["photo-1.jpg"])
        self.assertEqual(message.media_paths()[0].read_bytes(), b"JPEGDATA")

    def test_a_caption_becomes_the_message_text(self):
        self.arm()
        self.api.register_file("pic1", b"JPEGDATA")
        self.send_photo("pic1", caption="این عکس")
        self.bot.poll_once()
        self.assertEqual(self.pending("AlphaSite")[-1].text, "این عکس")

    def test_the_largest_photo_size_is_the_one_downloaded(self):
        self.arm()
        self.api.register_file("pic1", b"BIG")
        self.send_photo("pic1")
        self.bot.poll_once()
        self.assertEqual(self.pending("AlphaSite")[-1].media_paths()[0].read_bytes(), b"BIG")

    def test_a_document_keeps_its_own_filename(self):
        self.arm()
        self.api.register_file("doc1", b"PDF")
        self.send_document("doc1", "طرح نهایی.pdf")
        self.bot.poll_once()
        self.assertEqual(self.pending("AlphaSite")[-1].media, ["طرح نهایی.pdf"])

    def test_an_album_is_stored_as_one_message_with_every_photo(self):
        self.arm()
        self.api.register_file("a", b"A")
        self.api.register_file("b", b"B")
        self.send_photo("a", caption="سه‌تا عکس", media_group_id="G1")
        self.send_photo("b", media_group_id="G1")
        self.bot.poll_once()
        self.clock.advance(3)
        self.bot.poll_once()
        stored = self.pending("AlphaSite")
        self.assertEqual(len(stored), 2)  # the arming message plus one album
        self.assertEqual(stored[-1].media, ["photo-1.jpg", "photo-2.jpg"])
        self.assertEqual(stored[-1].text, "سه‌تا عکس")

    def test_an_album_is_not_stored_before_its_parts_settle(self):
        self.arm()
        self.api.register_file("a", b"A")
        self.send_photo("a", media_group_id="G1")
        self.bot.poll_once()
        self.assertEqual(len(self.pending("AlphaSite")), 1)

    def test_a_redelivered_album_part_is_not_buffered_twice(self):
        self.arm()
        self.api.register_file("a", b"A")
        self.send_photo("a", media_group_id="G1")
        self.bot.poll_once()
        self.bot.poll_once()  # offset was held back, so Telegram resends the part
        self.clock.advance(3)
        self.bot.poll_once()
        self.assertEqual(self.pending("AlphaSite")[-1].media, ["photo-1.jpg"])

    def test_a_failed_download_still_stores_the_message_text(self):
        self.arm()
        self.send_photo("missing", caption="متن مهم")  # never registered
        self.bot.poll_once()
        message = self.pending("AlphaSite")[-1]
        self.assertEqual(message.text, "متن مهم")
        self.assertTrue(message.meta.get("media_errors"))


class TestReceipts(BotTestCase):
    """Every stored message gets an answer saying what the bot understood."""

    def test_a_text_message_is_acknowledged_as_text(self):
        self.arm()
        self.send_text("یک کار")
        self.bot.poll_once()
        self.assertIn("متن", self.api.sent[-1]["text"])

    def test_the_receipt_names_the_project(self):
        self.arm()
        self.send_text("یک کار")
        self.bot.poll_once()
        self.assertIn("AlphaSite", self.api.sent[-1]["text"])

    def test_the_receipt_replies_to_the_message_it_describes(self):
        self.arm()
        message_id = self.send_text("یک کار")
        self.bot.poll_once()
        self.assertEqual(self.api.sent[-1]["reply_to_message_id"], message_id)

    def test_a_photo_with_a_caption_is_acknowledged_as_both(self):
        self.arm()
        self.api.register_file("pic", b"JPEG")
        self.send_photo("pic", caption="این را درست کن")
        self.bot.poll_once()
        receipt = self.api.sent[-1]["text"]
        self.assertIn("عکس", receipt)
        self.assertIn("کپشن", receipt)

    def test_a_photo_without_a_caption_does_not_claim_a_caption(self):
        self.arm()
        self.api.register_file("pic", b"JPEG")
        self.send_photo("pic")
        self.bot.poll_once()
        receipt = self.api.sent[-1]["text"]
        self.assertIn("عکس", receipt)
        self.assertNotIn("کپشن", receipt)

    def test_an_album_receipt_counts_the_photos(self):
        self.arm()
        self.api.register_file("a", b"A")
        self.api.register_file("b", b"B")
        self.send_photo("a", caption="اینها", media_group_id="G1")
        self.send_photo("b", media_group_id="G1")
        self.bot.poll_once()
        self.clock.advance(3)
        self.bot.poll_once()
        self.assertIn("۲ عکس", self.api.sent[-1]["text"])

    def test_a_document_receipt_names_the_file(self):
        self.arm()
        self.api.register_file("doc", b"PDF")
        self.send_document("doc", "طرح نهایی.pdf")
        self.bot.poll_once()
        self.assertIn("طرح نهایی.pdf", self.api.sent[-1]["text"])

    def test_the_receipt_reports_the_queue_position(self):
        self.arm()
        self.send_text("دومین کار")
        self.bot.poll_once()
        self.assertIn("۲", self.api.sent[-1]["text"])

    def test_a_failed_download_is_reported_in_the_receipt(self):
        self.arm()
        self.send_photo("missing", caption="متن")
        self.bot.poll_once()
        self.assertIn("⚠", self.api.sent[-1]["text"])

    def test_the_project_question_describes_what_is_waiting(self):
        self.api.register_file("pic", b"JPEG")
        self.send_photo("pic", caption="یک عکس")
        self.bot.poll_once()
        question = self.api.sent[-1]["text"]
        self.assertIn("عکس", question)
        self.assertIn("کپشن", question)
        self.assertIn("کدام پروژه", question)


class TestOffsets(BotTestCase):
    def test_offset_moves_past_handled_updates(self):
        last = self.send_text("کار")
        self.bot.poll_once()
        self.assertEqual(self.store.state["offset"], last + 1)

    def test_a_redelivered_update_is_not_stored_twice(self):
        last = self.send_text("کار")
        self.bot.poll_once()
        self.store.set_state(offset=last)  # pretend the confirmation was lost
        self.bot.poll_once()
        self.assertEqual(len(self.pending(HOLDING)), 1)

    def test_offset_is_held_back_while_an_album_is_still_buffering(self):
        self.arm()
        self.api.register_file("a", b"A")
        album_uid = self.send_photo("a", media_group_id="G1")
        self.bot.poll_once()
        self.assertEqual(self.store.state["offset"], album_uid)

    def test_offset_catches_up_once_the_album_is_written(self):
        self.arm()
        self.api.register_file("a", b"A")
        album_uid = self.send_photo("a", media_group_id="G1")
        self.bot.poll_once()
        self.clock.advance(3)
        self.bot.poll_once()
        self.assertEqual(self.store.state["offset"], album_uid + 1)


class TestCommands(BotTestCase):
    def test_status_reports_the_pending_count(self):
        self.arm()
        self.send_text("/status")
        self.bot.poll_once()
        self.assertIn("AlphaSite", self.api.sent[-1]["text"])
        self.assertIn("۱", self.api.sent[-1]["text"])

    def test_the_project_command_selects_the_active_project(self):
        self.send_text("/project BetaShop")
        self.bot.poll_once()
        self.assertEqual(self.store.state["sticky_project"], "BetaShop")

    def test_the_project_command_flushes_whatever_was_waiting(self):
        self.send_text("کار")
        self.bot.poll_once()
        self.send_text("/project BetaShop")
        self.bot.poll_once()
        self.assertEqual(len(self.pending("BetaShop")), 1)

    def test_a_command_is_never_stored_as_a_task(self):
        self.send_text("/status")
        self.bot.poll_once()
        self.assertEqual(self.store.list_pending(), [])

    def test_the_projects_command_shows_the_buttons(self):
        self.send_text("/projects")
        self.bot.poll_once()
        self.assertIsNotNone(self.api.sent[-1]["reply_markup"])

    def test_an_unknown_command_gets_help(self):
        self.send_text("/wat")
        self.bot.poll_once()
        self.assertIn("/status", self.api.sent[-1]["text"])


if __name__ == "__main__":
    unittest.main()
