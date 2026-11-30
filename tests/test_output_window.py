"""The output window comes back where it was: on the same screen (the projector), found again by its name and
resolution, full screen if it was. If that screen isn't connected it opens as a window and says why. No real
windows: glfw's screen and window calls are replaced by fakes."""
import types
import unittest
from unittest import mock

import tests  # noqa: F401
import app as L


def mode(w, h):
    return types.SimpleNamespace(size=types.SimpleNamespace(width=w, height=h), refresh_rate=60)


class FakeGlfw:
    """Two screens (a laptop and an Epson projector) and one window."""
    def __init__(self, screens):
        self.screens = screens   # {handle: (name, w, h, x, y)}
        self.full = None
        self.pos, self.size = [100, 100], [960, 540]
        self.calls = []

    def patches(self):
        g = L.glfw
        fake = {
            "get_monitors": lambda: list(self.screens),
            "get_monitor_name": lambda m: self.screens[m][0].encode(),
            "get_video_mode": lambda m: mode(*self.screens[m][1:3]),
            "get_monitor_pos": lambda m: self.screens[m][3:5],
            "get_primary_monitor": lambda: next(iter(self.screens)),
            "get_window_monitor": lambda w: self.full,
            "get_window_pos": lambda w: tuple(self.pos),
            "get_window_size": lambda w: tuple(self.size),
            "set_window_pos": lambda w, x, y: self.pos.__setitem__(slice(None), [x, y]),
            "set_window_size": lambda w, a, b: self.size.__setitem__(slice(None), [a, b]),
            "set_window_monitor": self.set_monitor,
            "show_window": lambda w: self.calls.append("show"),
            "hide_window": lambda w: self.calls.append("hide"),
        }
        return [mock.patch.object(g, k, v) for k, v in fake.items()]

    def set_monitor(self, w, m, x, y, a, b, rate):
        self.full = m
        self.calls.append(("full", m))


def window():
    o = L.OutputWindow.__new__(L.OutputWindow)   # (no real window)
    o.win, o.visible, o.saved = object(), True, None
    o._state, o._state_due = None, True
    return o


class OutputWindowMemory(unittest.TestCase):
    def run_with(self, screens, fn):
        g = FakeGlfw(screens)
        ps = g.patches()
        for p in ps:
            p.start()
        try:
            return g, fn()
        finally:
            for p in ps:
                p.stop()

    SCREENS = {"laptop": ("Built-in display", 1920, 1080, 0, 0), "proj": ("EPSON PJ", 1920, 1080, 1920, 0)}

    def test_full_screen_on_the_projector_comes_back(self):
        saved = dict(visible=True, fullscreen=True, rect=[2000, 50, 960, 540],
                     monitor=dict(name="EPSON PJ", w=1920, h=1080))
        g, note = self.run_with(self.SCREENS, lambda: window().restore(saved))
        self.assertIsNone(note)
        self.assertEqual(g.full, "proj")
        self.assertIn("show", g.calls)

    def test_projector_found_again_on_another_port(self):
        moved = {"laptop": self.SCREENS["laptop"], "p2": ("EPSON PJ", 1920, 1080, -1920, 0)}
        saved = dict(visible=True, fullscreen=True, rect=[2000, 50, 960, 540],
                     monitor=dict(name="EPSON PJ", w=1920, h=1080))
        g, _ = self.run_with(moved, lambda: window().restore(saved))
        self.assertEqual(g.full, "p2")

    def test_no_projector_opens_in_a_window_and_says_why(self):
        saved = dict(visible=True, fullscreen=True, rect=[2000, 50, 960, 540],
                     monitor=dict(name="EPSON PJ", w=1920, h=1080))
        g, note = self.run_with({"laptop": self.SCREENS["laptop"]}, lambda: window().restore(saved))
        self.assertIsNone(g.full)
        self.assertIn("EPSON PJ", note)
        self.assertEqual(g.pos, [100, 100], "not moved off to where the projector used to be")

    def test_hidden_stays_hidden(self):
        g, _ = self.run_with(self.SCREENS, lambda: window().restore(dict(visible=False)))
        self.assertIn("hide", g.calls)

    def test_state_round_trip(self):
        def go():
            o = window()
            return o.state()
        g, st = self.run_with(self.SCREENS, go)
        self.assertEqual(st["fullscreen"], False)
        self.assertEqual(st["monitor"]["name"], "Built-in display")
        self.assertEqual(st["rect"], [100, 100, 960, 540])

    def test_junk_is_ignored(self):
        for junk in (None, "x", dict(rect="no", monitor=5, fullscreen=True)):
            self.run_with(self.SCREENS, lambda: window().restore(junk))


if __name__ == "__main__":
    unittest.main()
