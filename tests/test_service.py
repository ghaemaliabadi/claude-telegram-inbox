"""Tests for the daemon wrapper: single instance, clean pidfile handling."""
import logging
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

logging.disable(logging.CRITICAL)

from service import AlreadyRunning, pidfile  # noqa: E402
from store import Store  # noqa: E402


class ServiceTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(self.tmp / "inbox", workspace_roots=[self.tmp / "workspace"])

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    @property
    def pid_path(self):
        return self.store.root / "daemon.pid"


class TestPidfile(ServiceTestCase):
    def test_the_pidfile_holds_this_process_while_running(self):
        with pidfile(self.store):
            self.assertEqual(int(self.pid_path.read_text()), os.getpid())

    def test_the_pidfile_is_removed_on_exit(self):
        with pidfile(self.store):
            pass
        self.assertFalse(self.pid_path.exists())

    def test_the_pidfile_is_removed_even_after_a_crash(self):
        with self.assertRaises(RuntimeError):
            with pidfile(self.store):
                raise RuntimeError("boom")
        self.assertFalse(self.pid_path.exists())

    def test_a_second_live_instance_is_refused(self):
        with pidfile(self.store):
            with self.assertRaises(AlreadyRunning):
                with pidfile(self.store):
                    pass

    def test_a_stale_pidfile_does_not_block_startup(self):
        self.pid_path.write_text("999999")
        with pidfile(self.store):
            self.assertEqual(int(self.pid_path.read_text()), os.getpid())


if __name__ == "__main__":
    unittest.main()
