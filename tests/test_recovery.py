"""A night that survives hiccups: a camera that stops sending holds its last picture and comes back by itself (found
again by name), a camera that isn't there yet waits for it, and the panic keys (Blackout, Safe look) do what they
say. No real camera: cv2.VideoCapture is replaced by a fake one the test switches on and off."""
import threading
import time
import types
import unittest
from unittest import mock

import numpy as np

import tests  # noqa: F401
import app as L
import lookcheck
import sources


class FakeCamera:
    """Stands in for cv2.VideoCapture: sends frames while `plugged` is set."""
    plugged = threading.Event()
    opened = 0

    def __init__(self, index, api=None):
        self.ok = FakeCamera.plugged.is_set()
        if self.ok:
            FakeCamera.opened += 1

    def isOpened(self):
        return self.ok

    def set(self, *a):
        return True

    def read(self):
        time.sleep(0.005)
        if self.ok and FakeCamera.plugged.is_set():
            return True, np.zeros((4, 4, 3), np.uint8)
        self.ok = False   # unplugged: this handle never works again (like a real one)
        return False, None

    def release(self):
        pass


class Camera(unittest.TestCase):
    def setUp(self):
        FakeCamera.plugged.set()
        FakeCamera.opened = 0
        self.patch = mock.patch.object(sources.cv2, "VideoCapture", FakeCamera)
        self.patch.start()
        self.lost_after = mock.patch.object(sources.CameraSource, "LOST_AFTER", 0.1)
        self.retry = mock.patch.object(sources.CameraSource, "RETRY", 0.05)
        self.lost_after.start()
        self.retry.start()

    def tearDown(self):
        if getattr(self, "src", None):
            self.src.close()
        for p in (self.patch, self.lost_after, self.retry):
            p.stop()

    def wait(self, cond, secs=3.0):
        end = time.time() + secs
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.01)
        return False

    def test_unplugged_then_back(self):
        self.src = sources.CameraSource("Cam", [(0, 0)], finder=lambda: [(0, 1)])
        self.assertTrue(self.wait(lambda: self.src.latest() is not None))
        FakeCamera.plugged.clear()
        self.assertTrue(self.wait(lambda: self.src.lost), "it notices the camera is gone")
        self.assertIsNone(self.src.error, "never an error: it waits instead")
        FakeCamera.plugged.set()
        self.assertTrue(self.wait(lambda: not self.src.lost), "it comes back by itself")
        self.src.latest()
        self.assertTrue(self.wait(lambda: self.src.latest() is not None), "and sends pictures again")
        self.assertGreaterEqual(FakeCamera.opened, 2)

    def test_not_connected_yet_waits_for_it(self):
        FakeCamera.plugged.clear()
        found = []
        self.src = sources.CameraSource("Cam", [], finder=lambda: found)
        self.assertTrue(self.wait(lambda: self.src.lost))
        FakeCamera.plugged.set()
        found.append((0, 0))   # plugged in: the camera list has it now
        self.assertTrue(self.wait(lambda: not self.src.lost))
        self.assertIsNone(self.src.error)


class WifiCamera(FakeCamera):
    """A phone / Wi-Fi webcam app's virtual camera: it never stops sending, but while the connection is down it
    sends the same "no connection" picture over and over."""
    def read(self):
        time.sleep(0.005)
        if FakeCamera.plugged.is_set():
            return True, np.random.randint(0, 255, (4, 4, 3), np.uint8)   # a live picture: never the same twice
        return True, np.full((4, 4, 3), 7, np.uint8)                       # the app's placeholder


class WifiCam(Camera):
    def setUp(self):
        super().setUp()
        self.patch.stop()
        self.patch = mock.patch.object(sources.cv2, "VideoCapture", WifiCamera)
        self.patch.start()

    def test_a_placeholder_picture_counts_as_lost_and_the_last_real_one_holds(self):
        self.src = sources.CameraSource("Phone", [(0, 0)])
        self.assertTrue(self.wait(lambda: self.src.latest() is not None))
        time.sleep(0.05)
        FakeCamera.plugged.clear()   # the Wi-Fi drops: the app shows its placeholder
        self.assertTrue(self.wait(lambda: self.src.lost), "a picture that never changes means it's gone")
        held = self.src._frame
        self.assertFalse((held == 7).all(), "the last real picture goes back up, not the placeholder")
        time.sleep(0.1)
        self.assertIs(self.src._frame, held, "and it holds while the placeholder keeps coming")
        opened = FakeCamera.opened
        FakeCamera.plugged.set()     # Wi-Fi back: live pictures again, on the same open device
        self.assertTrue(self.wait(lambda: not self.src.lost))
        self.assertEqual(FakeCamera.opened, opened, "the device stays open (the app carries on on it)")

    test_not_connected_yet_waits_for_it = None   # (the plain camera cases run in Camera)
    test_unplugged_then_back = None


def fake_app(playlist, meta=None):
    a = types.SimpleNamespace(playlist=list(playlist), look_meta=meta or {}, flashed=[], loaded=[])
    a.pipe = types.SimpleNamespace(blackout=False)
    a.flash = lambda text, secs=2: a.flashed.append(text)
    a.save_playlist = lambda: None
    a.meta = lambda name: L.App.meta(a, name)
    a.set_meta = lambda name, **v: L.App.set_meta(a, name, **v)
    a.load_preset = lambda name, now=False: a.loaded.append((name, now))
    a.safe_look = lambda: L.App.safe_look(a)
    return a


class Panic(unittest.TestCase):
    def test_blackout_toggles(self):
        a = fake_app([])
        L.App.toggle_blackout(a)
        self.assertTrue(a.pipe.blackout)
        L.App.toggle_blackout(a)
        self.assertFalse(a.pipe.blackout)
        L.App.toggle_blackout(a, True)
        L.App.toggle_blackout(a, True)
        self.assertTrue(a.pipe.blackout)

    def test_one_safe_look_at_a_time(self):
        a = fake_app(["A", "B"])
        with mock.patch.object(L, "save_json"):
            L.App.set_safe_look(a, "A")
            L.App.set_safe_look(a, "B")
        self.assertEqual(L.App.safe_look(a), "B")
        self.assertFalse(a.look_meta.get("A", {}).get("safe"))
        L.App.set_safe_look(a, None)
        self.assertIsNone(L.App.safe_look(a))

    def test_safe_goes_on_now_and_lifts_a_blackout(self):
        a = fake_app(["A", "B"], {"B": dict(safe=True)})
        a.pipe.blackout = True
        L.App.go_safe(a)
        self.assertEqual(a.loaded, [("B", True)])
        self.assertFalse(a.pipe.blackout)

    def test_no_safe_look_says_how_to_set_one(self):
        a = fake_app(["A"])
        L.App.go_safe(a)
        self.assertEqual(a.loaded, [])
        self.assertIn("Use as safe look", a.flashed[-1])

    def test_safe_look_travels_with_a_project(self):
        self.assertEqual(lookcheck.clean_meta(dict(safe=True, fade=2.0)), dict(safe=True, fade=2.0))
        self.assertNotIn("safe", lookcheck.clean_meta(dict(safe="yes")))


if __name__ == "__main__":
    unittest.main()
