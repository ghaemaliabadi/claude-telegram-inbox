"""Tests for the on-disk inbox store."""
import logging
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

logging.disable(logging.CRITICAL)

from store import HOLDING, InboxMessage, Store  # noqa: E402


def msg(message_id=1, text="hello", when="2026-08-22T10:00:00Z", media_group_id=None):
    return InboxMessage(
        message_id=message_id,
        chat_id=1000001,
        date=datetime.strptime(when, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc),
        text=text,
        media_group_id=media_group_id,
    )


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.workspace = self.tmp / "workspace"
        (self.workspace / "AlphaSite").mkdir(parents=True)
        (self.workspace / "BetaShop").mkdir(parents=True)
        (self.workspace / ".hidden").mkdir(parents=True)
        (self.workspace / "loose.txt").write_text("not a project")
        self.store = Store(self.tmp / "inbox", workspace_roots=[self.workspace])

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestProjectDiscovery(StoreTestCase):
    def test_discovers_directories_under_workspace_roots(self):
        self.assertEqual(sorted(self.store.projects()), ["AlphaSite", "BetaShop"])

    def test_ignores_hidden_directories_and_files(self):
        self.assertNotIn(".hidden", self.store.projects())
        self.assertNotIn("loose.txt", self.store.projects())

    def test_explicitly_registered_project_outside_workspace_is_included(self):
        other = self.tmp / "elsewhere" / "Gamma"
        other.mkdir(parents=True)
        self.store.add_project("Gamma", other)
        self.assertIn("Gamma", self.store.projects())
        self.assertEqual(self.store.projects()["Gamma"], str(other))


class TestProjectOrder(StoreTestCase):
    def test_least_recently_modified_folder_comes_first(self):
        os.utime(self.workspace / "AlphaSite", (2000, 2000))
        os.utime(self.workspace / "BetaShop", (1000, 1000))
        self.assertEqual(self.store.projects_by_age(), ["BetaShop", "AlphaSite"])

    def test_folders_of_the_same_age_go_alphabetically(self):
        (self.workspace / "alpha2").mkdir()
        for name in ("BetaShop", "AlphaSite", "alpha2"):
            os.utime(self.workspace / name, (1000, 1000))
        self.assertEqual(self.store.projects_by_age(), ["alpha2", "AlphaSite", "BetaShop"])


class TestSaving(StoreTestCase):
    def test_saved_message_is_readable_back_with_text_and_id(self):
        path = self.store.save("AlphaSite", msg(message_id=77, text="سلام دنیا"))
        loaded = self.store.load(path)
        self.assertEqual(loaded.text, "سلام دنیا")
        self.assertEqual(loaded.message_id, 77)
        self.assertEqual(loaded.project, "AlphaSite")

    def test_filename_encodes_timestamp_and_message_id(self):
        path = self.store.save("AlphaSite", msg(message_id=42, when="2026-08-22T10:05:09Z"))
        self.assertEqual(path.name, "2026-08-22T10-05-09Z--42.md")

    def test_media_is_written_into_a_sidecar_directory(self):
        path = self.store.save(
            "AlphaSite", msg(message_id=5), media=[("photo-1.jpg", b"\xff\xd8binary")]
        )
        sidecar = path.with_suffix("")
        self.assertTrue((sidecar / "photo-1.jpg").exists())
        self.assertEqual((sidecar / "photo-1.jpg").read_bytes(), b"\xff\xd8binary")
        self.assertEqual(self.store.load(path).media, ["photo-1.jpg"])

    def test_no_sidecar_directory_when_message_has_no_media(self):
        path = self.store.save("AlphaSite", msg(message_id=6))
        self.assertFalse(path.with_suffix("").exists())

    def test_save_leaves_no_temporary_files_behind(self):
        self.store.save("AlphaSite", msg(message_id=8))
        leftovers = list(self.store.pending_dir("AlphaSite").glob("*.tmp*"))
        self.assertEqual(leftovers, [])

    def test_saving_creates_usermessages_symlink_in_the_project(self):
        self.store.save("AlphaSite", msg())
        link = self.workspace / "AlphaSite" / "userMessages"
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.resolve(), self.store.project_dir("AlphaSite").resolve())


class TestListing(StoreTestCase):
    def test_pending_is_listed_oldest_first(self):
        self.store.save("AlphaSite", msg(message_id=2, when="2026-08-22T11:00:00Z"))
        self.store.save("AlphaSite", msg(message_id=1, when="2026-08-22T09:00:00Z"))
        ids = [m.message_id for m in self.store.list_pending("AlphaSite")]
        self.assertEqual(ids, [1, 2])

    def test_listing_without_a_project_returns_every_project(self):
        self.store.save("AlphaSite", msg(message_id=1))
        self.store.save("BetaShop", msg(message_id=2))
        self.assertEqual(len(self.store.list_pending()), 2)

    def test_done_messages_are_not_pending(self):
        path = self.store.save("AlphaSite", msg(message_id=1))
        self.store.mark_done(path, note="fixed")
        self.assertEqual(self.store.list_pending("AlphaSite"), [])


class TestMarkingDone(StoreTestCase):
    def test_done_moves_the_file_into_the_done_folder(self):
        path = self.store.save("AlphaSite", msg(message_id=1))
        new_path = self.store.mark_done(path, note="fixed")
        self.assertFalse(path.exists())
        self.assertEqual(new_path.parent, self.store.done_dir("AlphaSite"))

    def test_done_records_the_note_and_a_timestamp(self):
        path = self.store.save("AlphaSite", msg(message_id=1))
        loaded = self.store.load(self.store.mark_done(path, note="ساخته شد"))
        self.assertEqual(loaded.meta["done_note"], "ساخته شد")
        self.assertIn("done_at", loaded.meta)

    def test_done_moves_the_media_sidecar_too(self):
        path = self.store.save("AlphaSite", msg(message_id=1), media=[("photo-1.jpg", b"x")])
        new_path = self.store.mark_done(path, note="ok")
        self.assertTrue((new_path.with_suffix("") / "photo-1.jpg").exists())
        self.assertFalse(path.with_suffix("").exists())


class TestHolding(StoreTestCase):
    def test_messages_can_be_parked_in_holding(self):
        self.store.save(HOLDING, msg(message_id=1))
        self.assertEqual(len(self.store.list_pending(HOLDING)), 1)

    def test_holding_is_not_offered_as_a_project(self):
        self.store.save(HOLDING, msg(message_id=1))
        self.assertNotIn(HOLDING, self.store.projects())

    def test_flushing_holding_moves_every_message_to_the_chosen_project(self):
        self.store.save(HOLDING, msg(message_id=1))
        self.store.save(HOLDING, msg(message_id=2, when="2026-08-22T10:01:00Z"))
        moved = self.store.flush_holding("BetaShop")
        self.assertEqual(len(moved), 2)
        self.assertEqual(len(self.store.list_pending(HOLDING)), 0)
        self.assertEqual(
            [m.message_id for m in self.store.list_pending("BetaShop")], [1, 2]
        )

    def test_flushed_message_records_its_new_project(self):
        self.store.save(HOLDING, msg(message_id=1))
        self.store.flush_holding("BetaShop")
        self.assertEqual(self.store.list_pending("BetaShop")[0].project, "BetaShop")

    def test_flushing_holding_carries_the_media_sidecar_along(self):
        self.store.save(HOLDING, msg(message_id=1), media=[("photo-1.jpg", b"x")])
        moved = self.store.flush_holding("BetaShop")
        self.assertTrue((moved[0].with_suffix("") / "photo-1.jpg").exists())


class TestState(StoreTestCase):
    def test_state_round_trips_through_disk(self):
        self.store.set_state(offset=99, sticky_project="AlphaSite")
        reopened = Store(self.tmp / "inbox", workspace_roots=[self.workspace])
        self.assertEqual(reopened.state["offset"], 99)
        self.assertEqual(reopened.state["sticky_project"], "AlphaSite")

    def test_unknown_state_keys_default_sensibly(self):
        self.assertEqual(self.store.state["offset"], 0)
        self.assertIsNone(self.store.state["sticky_project"])


if __name__ == "__main__":
    unittest.main()


class TestSafeFilename(unittest.TestCase):
    def test_persian_names_and_spaces_survive(self):
        from store import safe_filename
        self.assertEqual(safe_filename("طرح نهایی.pdf"), "طرح نهایی.pdf")

    def test_path_separators_are_removed(self):
        from store import safe_filename
        cleaned = safe_filename("../../etc/passwd")
        self.assertNotIn("/", cleaned)
        self.assertFalse(cleaned.startswith("."))

    def test_an_empty_name_falls_back(self):
        from store import safe_filename
        self.assertEqual(safe_filename(""), "file")

    def test_very_long_names_are_truncated(self):
        from store import safe_filename
        self.assertLessEqual(len(safe_filename("a" * 300)), 80)


class TestDaemonPid(StoreTestCase):
    def test_no_pidfile_means_no_daemon(self):
        self.assertIsNone(self.store.daemon_pid())

    def test_a_live_pidfile_reports_that_process(self):
        import os
        (self.store.root / "daemon.pid").write_text(str(os.getpid()))
        self.assertEqual(self.store.daemon_pid(), os.getpid())

    def test_a_stale_pidfile_is_treated_as_stopped(self):
        (self.store.root / "daemon.pid").write_text("999999")
        self.assertIsNone(self.store.daemon_pid())

    def test_a_corrupt_pidfile_is_treated_as_stopped(self):
        (self.store.root / "daemon.pid").write_text("not-a-pid")
        self.assertIsNone(self.store.daemon_pid())


class TestLinkHint(StoreTestCase):
    """`inbox link` has to say why a link could not be made, not just fail."""

    def test_no_hint_once_the_link_exists(self):
        self.store.ensure_project_link("AlphaSite")
        self.assertEqual(self.store.link_hint("AlphaSite"), "")

    def test_hint_when_the_project_folder_is_missing(self):
        self.store.add_project("Ghost", self.tmp / "nowhere")
        self.assertIn("not found", self.store.link_hint("Ghost"))

    def test_hint_when_a_real_folder_already_sits_there(self):
        (self.workspace / "AlphaSite" / "userMessages").mkdir()
        self.assertIn("already there", self.store.link_hint("AlphaSite"))

    def test_hint_when_the_filesystem_refuses_symlinks(self):
        import os
        project = self.workspace / "BetaShop"
        os.chmod(project, 0o500)
        try:
            hint = self.store.link_hint("BetaShop")
        finally:
            os.chmod(project, 0o755)
        self.assertIn("symlink", hint)


class TestClearing(StoreTestCase):
    def test_clearing_empties_the_pending_queue(self):
        self.store.save("AlphaSite", msg(message_id=1))
        self.store.save("AlphaSite", msg(message_id=2, when="2026-08-22T10:01:00Z"))
        self.assertEqual(len(self.store.clear_pending("AlphaSite")), 2)
        self.assertEqual(self.store.list_pending("AlphaSite"), [])

    def test_cleared_messages_are_archived_not_destroyed(self):
        self.store.save("AlphaSite", msg(message_id=1))
        self.store.clear_pending("AlphaSite")
        archived = self.store.list_done("AlphaSite")
        self.assertEqual(len(archived), 1)
        self.assertIn("cleared", archived[0].meta["done_note"].lower())

    def test_clearing_keeps_the_attachments(self):
        self.store.save("AlphaSite", msg(message_id=1), media=[("photo-1.jpg", b"x")])
        moved = self.store.clear_pending("AlphaSite")
        self.assertTrue((moved[0].with_suffix("") / "photo-1.jpg").exists())

    def test_clearing_an_empty_queue_is_harmless(self):
        self.assertEqual(self.store.clear_pending("AlphaSite"), [])

    def test_clearing_one_project_leaves_the_others_alone(self):
        self.store.save("AlphaSite", msg(message_id=1))
        self.store.save("BetaShop", msg(message_id=2))
        self.store.clear_pending("AlphaSite")
        self.assertEqual(len(self.store.list_pending("BetaShop")), 1)
