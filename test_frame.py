import json
import os
import re
import tempfile
import time
import unittest
from unittest import mock

import main


class FrameStateTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.orig_data_dir = main.DATA_DIR
        main.DATA_DIR = self.tmpdir.name

    def tearDown(self):
        main.DATA_DIR = self.orig_data_dir
        self.tmpdir.cleanup()

    def test_defaults(self):
        st = main._load_frame_state()
        self.assertEqual(st["mode"], "photos")
        self.assertEqual(st["camera"], "")
        self.assertEqual(st["message"], "")
        self.assertTrue(st["motion_alerts"])
        self.assertIsNone(st["expires_at"])

    def test_mode_switch_and_aliases(self):
        res = main._update_frame_state(mode="grocery", source="test")
        self.assertTrue(res["ok"])
        self.assertEqual(res["state"]["mode"], "kitchen")
        self.assertIsNotNone(res["state"]["expires_at"])

        res2 = main._update_frame_state(mode="meals", message="Tacos tonight", source="voice")
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["state"]["mode"], "kitchen")
        self.assertEqual(res2["state"]["message"], "Tacos tonight")

        res3 = main._update_frame_state(mode="invalid_xyz", source="test")
        self.assertFalse(res3["ok"])
        self.assertIn("Unknown frame mode", res3["error"])

    def test_motion_alerts_toggle_preserves_mode(self):
        main._update_frame_state(mode="kitchen", sticky=True)
        res = main._update_frame_state(motion_alerts=False)
        self.assertTrue(res["ok"])
        self.assertEqual(res["state"]["mode"], "kitchen")
        self.assertFalse(res["state"]["motion_alerts"])

    def test_duration_expiry_reverts_to_photos(self):
        res = main._update_frame_state(mode="chores", duration_sec=0.05)
        self.assertTrue(res["ok"])
        self.assertEqual(res["state"]["mode"], "chores")
        time.sleep(0.08)
        st = main._load_frame_state()
        self.assertEqual(st["mode"], "photos")
        self.assertEqual(st["source"], "auto_expire")
        self.assertIsNone(st["expires_at"])

    def test_clear_frame_state(self):
        main._update_frame_state(mode="alert", camera="front", message="Hi", sticky=True)
        res = main.clear_frame_state()
        self.assertTrue(res["ok"])
        self.assertEqual(res["state"]["mode"], "photos")
        self.assertEqual(res["state"]["camera"], "")
        self.assertEqual(res["state"]["message"], "")
        self.assertIsNone(res["state"]["expires_at"])

    def test_run_tool_control_frame(self):
        with mock.patch.object(main.cameras, "resolve_camera", return_value="front_door"):
            msg = main._run_tool("control_frame", {"mode": "cameras", "camera": "front"})
        self.assertIn("front_door", msg)
        st = main._load_frame_state()
        self.assertEqual(st["mode"], "cameras")
        self.assertEqual(st["camera"], "front_door")

        msg2 = main._run_tool("control_frame", {"motion_alerts": False})
        self.assertIn("off", msg2)
        self.assertFalse(main._load_frame_state()["motion_alerts"])

    def test_frame_html_is_chromium_39_safe(self):
        html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "frame.html")
        with open(html_path, encoding="utf-8") as f:
            html = f.read()

        style_blocks = re.findall(r"<style[^>]*>(.*?)</style>", html, re.S | re.I)
        script_blocks = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S | re.I)
        self.assertTrue(style_blocks)
        self.assertTrue(script_blocks)

        css = "\n".join(style_blocks)
        self.assertNotIn("var(--", css, "CSS custom properties unsupported in Chromium 39")
        self.assertNotRegex(css, r"display\s*:\s*grid", "CSS Grid unsupported in Chromium 39")
        self.assertNotRegex(css, r"\bgap\s*:", "Flexbox gap unsupported in Chromium 39")
        self.assertNotRegex(css, r"\binset\s*:", "inset shorthand unsupported in Chromium 39")
        self.assertNotIn("aspect-ratio", css, "aspect-ratio unsupported in Chromium 39")

        js = "\n".join(script_blocks)
        self.assertNotRegex(js, r"\blet\s+", "ES6 let unsupported in Chromium 39")
        self.assertNotRegex(js, r"\bconst\s+", "ES6 const unsupported in Chromium 39")
        self.assertNotIn("=>", js, "Arrow functions unsupported in Chromium 39")
        self.assertNotIn("`", js, "Template literals unsupported in Chromium 39")
        self.assertNotRegex(js, r"\basync\s+", "async/await unsupported in Chromium 39")
        self.assertNotIn("fetch(", js, "fetch() unsupported in Chromium 39")


class LocalOllamaFailoverTests(unittest.TestCase):
    def test_failover_to_fallback_host_on_connection_error(self):
        import llm

        calls = []

        def fake_chat_ollama(messages, model, host, key, tools, options, timeout=None):
            calls.append(host)
            if len(calls) == 1:
                raise ConnectionError("Failed to connect to Ollama")
            return llm.ChatResult("ok", [], model)

        env = {
            "OLLAMA_HOST": "http://10.0.0.247:11434",
            "OLLAMA_FALLBACK_HOST": "http://100.78.121.20:11434",
        }
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch.object(llm, "_chat_ollama", side_effect=fake_chat_ollama):
            res = llm.chat(
                [{"role": "user", "content": "hi"}],
                settings={"llm_provider": "local", "llm_model": "qwen2.5:7b", "llm_num_ctx": 8192},
            )
        self.assertEqual(res.content, "ok")
        self.assertEqual(calls, ["http://10.0.0.247:11434", "http://100.78.121.20:11434"])


if __name__ == "__main__":
    unittest.main()
