"""Tester notes (feedback.py): only a real Discord webhook link is used, a note always fits one Discord message and
can't ping everyone, every note is saved, and sending reports back sent / failed. Nothing is really posted: the
curl call is faked."""
import json
import os
import tempfile
import time
import types
import unittest
from unittest import mock

import tests  # noqa: F401
import feedback as FB


class Link(unittest.TestCase):
    def test_only_a_discord_webhook_counts(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, FB.WEBHOOK_FILE)
            for text, ok in (("https://discord.com/api/webhooks/123/abc\n", True), ("https://evil.example/x", False),
                             ("", False), ("https://discord.com/api/webhooks/1/a b", False)):
                with open(path, "w") as fh:
                    fh.write(text)
                self.assertEqual(FB.webhook_url(d) is not None, ok, text)

    def test_no_file_no_link(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(FB.webhook_url(d, os.path.join(d, "nope")))


class Message(unittest.TestCase):
    def test_fits_one_message(self):
        text = FB.compose("x" * 5000, "Sam", {"Effects": "y" * 3000, "LumaTRX": "0.13.1"})
        self.assertLessEqual(len(text), 2000)
        self.assertTrue(text.startswith("**Note from Sam**"))

    def test_details_and_empty_values(self):
        text = FB.compose("It froze", "", {"LumaTRX": "0.13.1", "Last crash": None})
        self.assertIn("a tester", text)
        self.assertIn("LumaTRX: 0.13.1", text)
        self.assertNotIn("Last crash", text)

    def test_nobody_gets_pinged(self):
        self.assertEqual(FB.payload("@everyone look")["allowed_mentions"], dict(parse=[]))

    def test_old_crash_is_left_out(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "crash.log")
            with open(p, "w") as fh:
                fh.write("line 1\nTraceback\nKeyError: x\n")
            self.assertIn("KeyError", FB.crash_tail(p))
            old = time.time() - 10 * 86400
            os.utime(p, (old, old))
            self.assertIsNone(FB.crash_tail(p))


class SavingAndSending(unittest.TestCase):
    def setUp(self):
        FB.Sender.last_sent = -1e9

    def wait(self, sender):
        end = time.time() + 3
        while sender.state == "sending" and time.time() < end:
            time.sleep(0.01)
        return sender.state

    def test_every_note_is_saved_with_its_screenshot(self):
        with tempfile.TemporaryDirectory() as d:
            path = FB.save_copy(d, "hello", b"\x89PNG fake")
            self.assertTrue(os.path.exists(path))
            self.assertTrue(os.path.exists(path[:-4] + ".png"))

    def test_sent(self):
        seen = {}

        def fake_run(args, **kw):
            seen["args"] = args
            pj = next(a for a in args if a.startswith("payload_json=<"))[len("payload_json=<"):]
            with open(pj, encoding="utf8") as fh:
                seen["payload"] = json.load(fh)
            return types.SimpleNamespace(returncode=0, stderr=b"")
        s = FB.Sender("https://discord.com/api/webhooks/1/a", "note text", b"png", run=fake_run)
        self.assertEqual(self.wait(s), "sent")
        self.assertEqual(seen["payload"]["content"], "note text")
        self.assertTrue(any(a.startswith("files[0]=@") for a in seen["args"]), "the screenshot goes with it")
        self.assertEqual(seen["args"][-1], "https://discord.com/api/webhooks/1/a")

    def test_failed_says_why(self):
        fake_run = lambda args, **kw: types.SimpleNamespace(returncode=6, stderr=b"Could not resolve host")
        s = FB.Sender("https://discord.com/api/webhooks/1/a", "t", None, run=fake_run)
        self.assertEqual(self.wait(s), "failed")
        self.assertIn("resolve", s.error)

    def test_no_curl_is_a_failure_not_a_crash(self):
        def boom(args, **kw):
            raise FileNotFoundError("curl.exe")
        s = FB.Sender("https://discord.com/api/webhooks/1/a", "t", None, run=boom)
        self.assertEqual(self.wait(s), "failed")

    def test_one_note_per_twenty_seconds(self):
        FB.Sender("https://discord.com/api/webhooks/1/a", "t", None,
                  run=lambda a, **k: types.SimpleNamespace(returncode=0, stderr=b""))
        self.assertTrue(FB.Sender.too_soon())
        with mock.patch.object(FB.time, "monotonic", lambda: FB.Sender.last_sent + FB.MIN_GAP + 1):
            self.assertFalse(FB.Sender.too_soon())


if __name__ == "__main__":
    unittest.main()
