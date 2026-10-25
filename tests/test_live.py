"""Tests for the transcript reader, the live monitor, the hub and the mini app API."""
import json
import logging
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

logging.disable(logging.CRITICAL)

from fakes import ALLOWED, FakeDeliver, FakeSessions, FakeTelegram  # noqa: E402
from activity import TranscriptWatcher, clean_prompt, summarise_tool  # noqa: E402
from control import Hub, build_item_prompt  # noqa: E402
from deliver import Delivery, input_box_state, strip_dim  # noqa: E402
from live import Monitor  # noqa: E402
from sessions import Session  # noqa: E402
from store import InboxMessage, Store  # noqa: E402
from webapp import ApiError, WebApp, check_init_data, sign_init_data  # noqa: E402
from bot import parse_later  # noqa: E402

TOKEN = "123456:TEST-TOKEN"


def record(kind, **extra):
    base = {"type": kind, "timestamp": "2026-10-25T10:00:00.000Z", "isSidechain": False}
    base.update(extra)
    return json.dumps(base)


def prompt(text, at="2026-10-25T10:00:00.000Z", origin="human"):
    return record("user", timestamp=at, origin={"kind": origin},
                  message={"role": "user", "content": text})


def tool_use(tool_id, name, data, at="2026-10-25T10:00:05.000Z"):
    return record("assistant", timestamp=at, message={
        "model": "claude-opus-5-5", "role": "assistant",
        "usage": {"input_tokens": 10, "cache_read_input_tokens": 50000, "output_tokens": 20},
        "content": [{"type": "tool_use", "id": tool_id, "name": name, "input": data}]})


def tool_result(tool_id, error=False):
    return record("user", toolUseResult={"ok": True}, message={"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": tool_id, "is_error": error, "content": "x"}]})


def said(text, at="2026-10-25T10:01:00.000Z"):
    return record("assistant", timestamp=at, message={
        "model": "claude-opus-5-5", "role": "assistant",
        "content": [{"type": "text", "text": text}]})


def turn_done(ms=61000, at="2026-10-25T10:01:01.000Z"):
    return record("system", subtype="turn_duration", durationMs=ms, timestamp=at)


class TempCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.workspace = self.tmp / "ws"
        (self.workspace / "Alpha").mkdir(parents=True)
        (self.workspace / "Beta").mkdir(parents=True)
        self.store = Store(self.tmp / "inbox", workspace_roots=[self.workspace])
        self.store.set_config(allowed_user_ids=[ALLOWED])
        self.transcript = self.tmp / "t.jsonl"
        self.transcript.write_text("")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def append(self, *lines):
        with self.transcript.open("a") as handle:
            for line in lines:
                handle.write(line + "\n")


class TestTranscriptWatcher(TempCase):
    def test_a_turn_collects_tools_files_todos_and_words(self):
        self.append(
            prompt("fix the header"),
            tool_use("t1", "Edit", {"file_path": str(self.workspace / "Alpha/app.css")}),
            tool_result("t1"),
            tool_use("t2", "TodoWrite", {"todos": [
                {"content": "a", "status": "completed", "activeForm": "A-ing"},
                {"content": "b", "status": "in_progress", "activeForm": "B-ing"}]}),
            tool_use("t3", "Bash", {"command": "pytest", "description": "Run tests"}),
            tool_result("t3", error=True),
            said("all done"),
        )
        act = TranscriptWatcher().read(self.transcript, str(self.workspace / "Alpha"))
        self.assertEqual(act.prompt, "fix the header")
        self.assertTrue(act.working)
        self.assertEqual(act.files, ["app.css"])
        self.assertEqual([t.status for t in act.todos], ["completed", "in_progress"])
        self.assertEqual(act.tools[-1].summary, "Run tests")
        self.assertFalse(act.tools[-1].ok)
        self.assertTrue(act.tools[0].ok)
        self.assertEqual(act.last_text, "all done")
        self.assertEqual(act.context_tokens, 50010)

    def test_the_turn_ends_with_its_duration(self):
        self.append(prompt("go"), said("ok"), turn_done(4200))
        act = TranscriptWatcher().read(self.transcript)
        self.assertFalse(act.working)
        self.assertEqual(act.turn_ms, 4200)

    def test_reading_is_incremental(self):
        watcher = TranscriptWatcher()
        self.append(prompt("first"))
        self.assertEqual(watcher.read(self.transcript).prompt, "first")
        self.append(said("x"), turn_done(), prompt("second", at="2026-10-25T11:00:00.000Z"))
        act = watcher.read(self.transcript)
        self.assertEqual(act.prompt, "second")
        self.assertEqual([t.role for t in act.turns], ["user", "assistant", "user"])

    def test_a_half_written_line_waits_for_the_rest(self):
        watcher = TranscriptWatcher()
        line = prompt("complete me")
        with self.transcript.open("a") as handle:
            handle.write(line[:20])
        self.assertEqual(watcher.read(self.transcript).prompt, "")
        with self.transcript.open("a") as handle:
            handle.write(line[20:] + "\n")
        self.assertEqual(watcher.read(self.transcript).prompt, "complete me")

    def test_channel_prompts_are_unwrapped(self):
        text, via = clean_prompt('<channel source="inbox" kind="continue">\nhello\n</channel>')
        self.assertEqual((text, via), ("hello", "channel"))

    def test_tool_output_is_not_mistaken_for_a_prompt(self):
        self.append(prompt("real"), tool_use("t1", "Read", {"file_path": "/x"}), tool_result("t1"))
        self.assertEqual(TranscriptWatcher().read(self.transcript).prompt, "real")

    def test_a_pending_question_is_exposed_until_answered(self):
        self.append(prompt("q"), tool_use("q1", "AskUserQuestion", {"questions": [
            {"question": "Which?", "options": [{"label": "A"}, {"label": "B"}]}]}))
        watcher = TranscriptWatcher()
        self.assertEqual(watcher.read(self.transcript).question["options"], ["A", "B"])
        self.append(tool_result("q1"))
        self.assertIsNone(watcher.read(self.transcript).question)

    def test_tools_read_like_a_person_would_say_them(self):
        self.assertEqual(summarise_tool("Bash", {"command": "ls", "description": "List"})[1], "List")
        self.assertEqual(summarise_tool("Edit", {"file_path": "/w/A/x.py"}, "/w/A")[1], "x.py")
        self.assertIn("db", summarise_tool("mcp__db__query", {})[1])


class TestPlaceholderIsNotADraft(unittest.TestCase):
    def test_dim_placeholder_reads_as_empty(self):
        rule = "─" * 40
        ansi = f"{rule}\n\x1b[39m❯\xa0\x1b[2mTry \"fix lint errors\"\x1b[0m\n{rule}\n"
        self.assertEqual(input_box_state(ansi.replace("\x1b[2m", "").replace("\x1b[39m", "")
                                         .replace("\x1b[0m", "")), "draft")
        self.assertEqual(input_box_state(strip_dim(ansi)), "empty")

    def test_real_text_still_reads_as_a_draft(self):
        rule = "─" * 40
        self.assertEqual(input_box_state(strip_dim(f"{rule}\n❯ my words\n{rule}\n")), "draft")


class HubCase(TempCase):
    def setUp(self):
        super().setUp()
        self.session = Session("aaaa-1111-2222", "alpha-1", self.workspace / "Alpha", status="busy",
                                live=True, tmux_pane="%7", project="Alpha", updated_at=2000,
                                transcript=self.transcript, pid=99)
        self.sessions = FakeSessions([self.session])
        self.deliver = FakeDeliver(Delivery(True, "channel", "pushed"))
        self.hub = Hub(self.store, sessions=self.sessions, deliver=self.deliver)

    def queue(self, message_id=41, text="fix it", project="Alpha"):
        message = InboxMessage(message_id=message_id, chat_id=ALLOWED,
                               date=datetime(2026, 10, 25, 9, 0, tzinfo=timezone.utc), text=text)
        return self.store.save(project, message)


class TestHub(HubCase):
    def test_delivered_items_are_stamped_and_not_sent_twice(self):
        self.queue()
        result, handed = self.hub.continue_queue(self.session, "Alpha")
        self.assertTrue(result.ok)
        self.assertEqual(len(handed), 1)
        self.assertTrue(self.store.list_pending("Alpha")[0].meta.get("delivered_at"))
        result, handed = self.hub.continue_queue(self.session, "Alpha")
        self.assertIsNone(result)

    def test_a_delivery_starts_watching_the_session(self):
        self.hub.deliver(self.session, "hello")
        self.assertIn(self.session.session_id, self.store.state["watched"])

    def test_priority_moves_an_item_to_the_front(self):
        self.queue(41, "old")
        self.queue(42, "new")
        self.hub.bump(self.store.find_pending(42))
        self.assertEqual([m.message_id for m in self.store.list_pending("Alpha")], [42, 41])

    def test_moving_an_item_keeps_it_queued_elsewhere(self):
        self.queue(41)
        self.hub.move(self.store.find_pending(41), "Beta")
        self.assertEqual(self.store.list_pending("Alpha"), [])
        self.assertEqual(self.store.list_pending("Beta")[0].project, "Beta")

    def test_only_safe_keys_reach_the_terminal(self):
        pressed = []
        import control
        original = control.send_keys
        control.send_keys = lambda session, *keys, run=None: pressed.append(keys) or True
        try:
            self.assertFalse(self.hub.press(self.session, ["rm -rf /"]))
            self.assertTrue(self.hub.press(self.session, ["Escape", "evil", "2"]))
        finally:
            control.send_keys = original
        self.assertEqual(pressed, [("Escape", "2")])

    def test_unknown_models_are_refused(self):
        self.assertFalse(self.hub.set_model(self.session, "gpt").ok)

    def test_a_single_item_prompt_names_its_files_and_the_receipt_command(self):
        path = self.queue()
        text = build_item_prompt(self.store.load(path))
        self.assertIn("#41", text)
        self.assertIn("inbox done 41", text)

    def test_schedules_come_due(self):
        entry = self.hub.schedule(0, "later text", None, "Alpha")
        self.assertEqual(self.hub.due()[0]["id"], entry["id"])
        self.hub.unschedule(entry["id"])
        self.assertEqual(self.hub.due(), [])


class TestMonitor(HubCase):
    def setUp(self):
        super().setUp()
        self.api = FakeTelegram()
        self.api.get_me = lambda: {"has_topics_enabled": False}
        import time as _time
        self.now = [_time.time()]
        self.monitor = Monitor(self.store, self.api, self.hub, now=lambda: self.now[0],
                               webapp_url=lambda: "https://panel.example")
        self.hub.watch(self.session.session_id, True)
        import live
        live.time.sleep = lambda s: None  # no real waiting while streaming drafts

    def tick(self, advance=5):
        self.now[0] += advance
        self.monitor._next_send = 0
        self.monitor.tick()

    def test_a_working_session_gets_one_dashboard_that_is_edited(self):
        self.append(prompt("build it"), tool_use("t1", "Bash", {"description": "Build"}))
        self.tick()
        self.assertEqual(len(self.api.sent), 1)
        self.assertIn("build it", self.api.sent[0]["text"])
        self.assertEqual(self.api.sent[0]["parse_mode"], "HTML")
        self.append(tool_use("t2", "Edit", {"file_path": str(self.workspace / "Alpha/x.py")}))
        self.tick()
        self.assertEqual(len(self.api.sent), 1)
        self.assertIn("x.py", self.api.edited[-1]["text"])

    def test_finishing_sends_a_done_card_with_buttons(self):
        self.append(prompt("build it"), tool_use("t1", "Bash", {"description": "Build"}))
        self.tick()
        self.append(tool_result("t1"), said("Built and tested. " * 5), turn_done(90000))
        self.session.status = "idle"
        self.tick()
        done = self.api.sent[-1]
        self.assertIn("تمام شد", done["text"])
        self.assertIn("Built and tested", done["text"])
        buttons = [b.get("callback_data") for row in done["reply_markup"]["inline_keyboard"] for b in row]
        self.assertIn(f"x:diff:{self.session.session_id[:8]}", buttons)
        self.assertTrue(getattr(self.api, "drafts", []))  # the answer streamed in first

    def test_unwatched_sessions_stay_quiet(self):
        self.hub.watch(self.session.session_id, False)
        self.append(prompt("x"))
        self.tick()
        self.assertEqual(self.api.sent, [])

    def test_a_question_comes_with_one_button_per_option(self):
        self.append(prompt("q"), tool_use("q1", "AskUserQuestion", {"questions": [
            {"question": "Which db?", "options": [{"label": "Postgres"}, {"label": "MySQL"}]}]}))
        self.tick()
        question = [m for m in self.api.sent if "سؤال" in m["text"]]
        self.assertEqual(len(question), 1)
        data = [b["callback_data"] for row in question[0]["reply_markup"]["inline_keyboard"]
                for b in row]
        self.assertIn(f"q:{self.session.session_id[:8]}:2", data)

    def test_autopilot_feeds_the_next_item_when_the_session_goes_idle(self):
        self.queue(41, "next job")
        self.hub.set_autopilot("Alpha", self.session.session_id)
        self.append(prompt("x"))
        self.tick()
        self.append(turn_done())
        self.session.status = "idle"
        self.tick()
        self.assertIn("next job", self.deliver.calls[-1]["text"])
        self.assertTrue(self.store.list_pending("Alpha")[0].meta.get("delivered_at"))

    def test_scheduled_messages_fire(self):
        self.hub.schedule(self.now[0] - 1, "run the report", self.session.session_id, "Alpha")
        self.tick()
        self.assertEqual(self.deliver.calls[-1]["text"], "run the report")
        self.assertEqual(self.store.state.get("scheduled"), [])


class TestWebAppAuth(unittest.TestCase):
    def test_a_signed_init_data_is_accepted(self):
        data = sign_init_data({"id": 7, "first_name": "G"}, TOKEN)
        self.assertEqual(check_init_data(data, TOKEN)["id"], 7)

    def test_a_tampered_init_data_is_refused(self):
        data = sign_init_data({"id": 7}, TOKEN).replace("%3A7", "%3A8")
        self.assertIsNone(check_init_data(data, TOKEN))

    def test_another_bots_signature_is_refused(self):
        self.assertIsNone(check_init_data(sign_init_data({"id": 7}, "999:OTHER"), TOKEN))

    def test_stale_init_data_is_refused(self):
        data = sign_init_data({"id": 7}, TOKEN, auth_date=1000)
        self.assertIsNone(check_init_data(data, TOKEN))


class TestWebAppApi(HubCase):
    def setUp(self):
        super().setUp()
        self.app = WebApp(self.store, self.hub, api=FakeTelegram(), bot_token=TOKEN, port=1)

    def test_only_allowlisted_users_get_a_token(self):
        with self.assertRaises(ApiError):
            self.app.login(sign_init_data({"id": 424242}, TOKEN))
        token = self.app.login(sign_init_data({"id": ALLOWED}, TOKEN))["token"]
        self.assertTrue(self.app.authorised(token))
        self.assertFalse(self.app.authorised("guess"))

    def test_overview_lists_sessions_and_projects(self):
        data = self.app.get("/api/overview", {})
        self.assertEqual(data["sessions"][0]["name"], "alpha-1")
        self.assertIn("Alpha", [p["name"] for p in data["projects"]])

    def test_sending_goes_through_the_hub(self):
        result = self.app.post("/api/send", {"id": self.session.session_id, "text": "hi"})
        self.assertTrue(result["ok"])
        self.assertEqual(self.deliver.calls[-1]["text"], "hi")

    def test_queue_items_can_be_added_and_removed(self):
        added = self.app.post("/api/queue/add", {"project": "Alpha", "text": "from the app"})
        item = added["item"]["id"]
        self.assertEqual(self.app.get("/api/queue", {"project": "Alpha"})["items"][0]["text"],
                         "from the app")
        self.app.post("/api/queue/item", {"item": item, "action": "delete"})
        self.assertEqual(self.app.get("/api/queue", {"project": "Alpha"})["items"], [])

    def test_compact_is_refused_without_the_confirmation(self):
        called = []
        self.hub.slash = lambda session, command: called.append(command) or Delivery(True, "channel")
        with self.assertRaises(ApiError):
            self.app.post("/api/action", {"id": self.session.session_id, "action": "compact"})
        self.assertEqual(called, [])
        self.app.post("/api/action", {"id": self.session.session_id, "action": "compact",
                                      "value": "confirmed"})
        self.assertEqual(called, ["/compact"])

    def test_media_cannot_escape_the_store(self):
        path = self.queue()
        message = self.store.load(path)
        with self.assertRaises(ApiError):
            self.app.media({"m": str(message.message_id), "f": "../../config.json"})

    def test_repeated_bad_logins_are_throttled(self):
        for _ in range(10):
            with self.assertRaises(ApiError) as caught:
                self.app.login(sign_init_data({"id": 424242}, TOKEN))
            self.assertEqual(caught.exception.status, 403)
        with self.assertRaises(ApiError) as caught:
            self.app.login(sign_init_data({"id": ALLOWED}, TOKEN))
        self.assertEqual(caught.exception.status, 429)

    def test_the_tunnel_stands_in_until_the_domain_answers(self):
        self.store.set_config(webapp={"public_url": "https://panel.example/"})
        self.app.tunnel = type("T", (), {"url": "https://x.trycloudflare.com"})()
        self.assertEqual(self.app.public_url(), "https://x.trycloudflare.com")
        self.app.domain_ok = True
        self.assertEqual(self.app.public_url(), "https://panel.example")

    def test_served_over_http_with_a_strict_policy(self):
        import threading
        from urllib.request import urlopen
        self.store.set_config(webapp={"host": "127.0.0.1"})
        app = WebApp(self.store, self.hub, bot_token=TOKEN, port=0)
        from http.server import ThreadingHTTPServer
        from webapp import RequestHandler

        class Handler(RequestHandler):
            webapp = app

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{server.server_address[1]}"
            with urlopen(base + "/healthz") as response:
                self.assertIn(app.instance, response.read().decode())
                self.assertIn("frame-ancestors", response.headers["Content-Security-Policy"])
            with urlopen(base + "/") as response:
                page = response.read().decode()
            self.assertNotIn("https://", page.split("<body>")[0])
        finally:
            server.shutdown()
            server.server_close()


class TestLater(unittest.TestCase):
    def test_relative_and_clock_times(self):
        at, text = parse_later("2h run tests", 1000.0)
        self.assertEqual((at, text), (1000.0 + 7200, "run tests"))
        at, text = parse_later("21:30 report", 1_800_000_000.0)
        self.assertGreater(at, 1_800_000_000.0)
        self.assertEqual(text, "report")
        self.assertIsNone(parse_later("whenever", 0))


if __name__ == "__main__":
    unittest.main()
