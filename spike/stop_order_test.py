"""次の発言の受け付けと、前の直接の指示の送信の確定の順を、待ち受けなしの WebSocket と偽の herdr で確かめる（codex-review 7d4ea62）。"""
import contextlib
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

tmp = tempfile.TemporaryDirectory()
os.environ.update(VL_CONFIG_DIR=f"{tmp.name}/cfg", VL_STATE_DIR=f"{tmp.name}/state",
                  VL_HERMES_HOME=f"{tmp.name}/hermes", VL_HERMES_URL="http://127.0.0.1:9",
                  VL_VOICE_URL="http://127.0.0.1:9", VL_WHISPER="http://127.0.0.1:9")
os.environ.pop("VL_HUB", None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server as s  # noqa: E402

HOST = "http://127.0.0.1:8790"
HEADERS = {"host": "127.0.0.1:8790"}
PANE = "w9:p1"
AGENT = {"pane": PANE, "session": "s1", "cwd": "/fake/test", "kind": "claude", "status": "idle", "title": "試験"}


@contextlib.asynccontextmanager
async def no_lifespan(_app):
    yield


def receive(ws, kind):
    for _ in range(20):
        msg = ws.receive_json()
        if msg["type"] == kind:
            return msg
    raise AssertionError(f"{kind} が届かなかった")


class StopOrderTest(unittest.TestCase):
    def test_old_direct_send_after_other_screen_admission(self):
        self.check_superseded_send()

    def check_superseded_send(self):
        worker_waiting, release_worker, worker_finished = (threading.Event() for _ in range(3))
        notified = threading.Event()
        gated, pre_admit = s._herdr_gated, s.pre_admit
        original_send = s.Client.send
        popen = Mock(return_value=Mock(communicate=Mock(return_value=(
            '{"result":{"agent":{"agent_status":"blocked"}}}', "")), returncode=0))

        async def observe_notice(client, **msg):
            await original_send(client, **msg)
            if msg.get("type") == "notice" and client.win == "testwindow001":
                notified.set()

        def send_when_released(*args, **kwargs):
            worker_waiting.set()
            try:
                if not release_worker.wait(3):
                    raise AssertionError("送信側を再開できなかった")
                return gated(*args, **kwargs)
            finally:
                worker_finished.set()

        @contextlib.contextmanager
        def admit_while_sending(*args, **kwargs):
            with pre_admit(*args, **kwargs) as acc:
                release_worker.set()
                self.assertTrue(worker_finished.wait(3))
                yield acc

        with (patch.object(s.app.router, "lifespan_context", no_lifespan),
              patch.object(s, "list_agents", return_value=[AGENT]),
              patch.object(s, "jsonl_path", return_value=None),
              patch.object(s, "read_prompt", return_value=""),
              patch.object(s, "_herdr_gated", send_when_released),
              patch.object(s.Client, "send", observe_notice),
              patch.object(s.subprocess, "Popen", popen),
              TestClient(s.app, base_url=HOST) as client):
            with client.websocket_connect("/ws", headers=HEADERS) as first, client.websocket_connect("/ws", headers=HEADERS) as second:
                for ws, win in ((first, "testwindow001"), (second, "testwindow002")):
                    ws.send_json({"type": "hello", "win": win, "speaker": 0, "voice": False})
                    receive(ws, "stopgen")
                generation = s.STOP_GEN["n"]
                first.send_json({"type": "begin", "pane": PANE, "sg": generation, "b": 1})
                first.send_json({"type": "text", "pane": PANE, "begin": 1, "speaker": 0, "text": "古い指示"})
                self.assertTrue(worker_waiting.wait(3))
                newer = {"type": "begin", "pane": PANE, "sg": generation, "b": 99}
                with patch.object(s, "pre_admit", admit_while_sending):
                    second.send_json(newer)
                    self.assertTrue(worker_finished.wait(4))
                self.assertEqual(popen.call_count, 0, "古い直接指示で herdr を起動した回数")
                self.assertTrue(notified.wait(3), "元の画面に未送信通知が届かなかった")
                notice = receive(first, "notice")
                self.assertEqual(notice["b"], 1)
                self.assertIn("送っていません", notice["text"])

    def test_uncertain_stop_warning_expires_after_sixty_seconds(self):
        with (patch.object(s.app.router, "lifespan_context", no_lifespan),
              patch.object(s, "UNSURE_UNTIL", {"t": 0.0}),
              patch.object(s, "time", Mock(wraps=s.time)) as clock,
              patch.object(s.subprocess, "Popen") as popen,
              TestClient(s.app, base_url=HOST) as client):
            clock.monotonic.return_value = 100
            popen.return_value.returncode = -9
            popen.return_value.communicate.side_effect = [s.subprocess.TimeoutExpired("herdr", 15), ("", "")]
            result = s._if_still(lambda: True, s._HERDR, "agent", "send-keys", PANE, "1")
            self.assertTrue(result.get("timeout"))
            self.assertEqual(s.UNSURE_UNTIL["t"], 160)
            with client.websocket_connect("/ws", headers=HEADERS) as ws:
                for number, now, unsure in ((1, 159.9, True), (2, 160.1, False)):
                    with self.subTest(elapsed=now - 100):
                        clock.monotonic.return_value = now
                        ws.send_json({"type": "stop", "n": number})
                        reply = receive(ws, "stopped")
                        self.assertEqual((reply["n"], reply.get("unsure", False)), (number, unsure))


if __name__ == "__main__":
    unittest.main()
