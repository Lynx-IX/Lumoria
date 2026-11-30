"""Sound and MIDI devices that come and go: an audio input that stops sending is closed and looked for by name until
it's back (also one that wasn't there at start-up), picking another input or Off stops the search, and MIDI
controllers are reopened when the list of ports changes. No real devices: everything is faked."""
import time
import types
import unittest
from unittest import mock

import tests  # noqa: F401
import app as L
import audio


class FakeStream:
    def __init__(self, *a, **k):
        self.closed = False

    def start(self):
        pass

    def stop(self):
        pass

    def close(self):
        self.closed = True


class AudioInput(unittest.TestCase):
    def setUp(self):
        self.a = audio.AudioAnalyzer()
        self.devices = [(3, "MOTU M2")]
        self.opened = []
        self.patches = [
            mock.patch.object(audio, "list_inputs", lambda: list(self.devices)),
            mock.patch.object(audio, "refresh_devices", lambda: None),
            mock.patch.object(audio.AudioAnalyzer, "RETRY", 0.02),
            mock.patch.object(audio.sd, "InputStream", FakeStream),
            mock.patch.object(audio.sd, "query_devices",
                              lambda d=None: dict(default_samplerate=48000, max_input_channels=2)),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        self.a.forget_lost()
        for p in self.patches:
            p.stop()

    def wait(self, cond, secs=2.0):
        end = time.time() + secs
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.01)
        return False

    def test_sending_input_is_fine(self):
        self.a.open(3, "MOTU M2")
        self.a.last_block = time.monotonic()
        self.assertIsNone(self.a.check())
        self.assertIsNone(self.a.lost)

    def test_silent_input_is_lost_then_found_again(self):
        self.a.open(3, "MOTU M2")
        self.devices = []                       # unplugged
        self.assertEqual(self.a.check(time.monotonic() + 5), "lost")
        self.assertEqual(self.a.lost, "MOTU M2")
        self.assertIsNone(self.a.stream)
        time.sleep(0.1)
        self.assertIsNone(self.a.stream, "not there: still looking")
        self.devices = [(7, "MOTU M2")]         # back, on another number
        self.assertTrue(self.wait(lambda: self.a.stream is not None))
        self.assertEqual(self.a.check(), "back")
        self.assertIsNone(self.a.lost)
        self.assertEqual(self.a.device_name, "MOTU M2")

    def test_picking_another_input_stops_the_search(self):
        self.a.open(3, "MOTU M2")
        self.devices = []
        self.a.check(time.monotonic() + 5)
        self.a.open(4, "Microphone")
        self.devices = [(7, "MOTU M2")]
        time.sleep(0.1)
        self.assertEqual(self.a.device_name, "Microphone", "the old input doesn't take over again")
        self.assertIsNone(self.a.lost)

    def test_missing_at_start_is_picked_up_when_plugged_in(self):
        self.devices = []
        self.a.wait_for("MOTU M2")
        time.sleep(0.05)
        self.devices = [(2, "MOTU M2")]
        self.assertTrue(self.wait(lambda: self.a.stream is not None))
        self.assertEqual(self.a.check(), "back")


class Midi(unittest.TestCase):
    def app(self, ports):
        a = types.SimpleNamespace(flashed=[], opened=0, rescanned=0, midi_check_t=-1e9, MIDI_CHECK_SECS=2.0)
        a.audio = types.SimpleNamespace(check=lambda: None)
        a.flash = lambda text, secs=2: a.flashed.append(text)

        def open_all():
            a.opened += 1
            a.midi.ports = [(n, 1, None) for n in self.names]
        a.midi = types.SimpleNamespace(ports=[(n, 1, None) for n in ports], open_all=open_all)
        a.rescan_midi_out = lambda: setattr(a, "rescanned", a.rescanned + 1)
        return a

    def run_watch(self, a, names, t):
        self.names = names
        with mock.patch.object(L.midi, "list_ports", lambda: list(names)):
            L.App.watch_devices(a, t)

    def test_unplugged_and_replugged_controller_is_reopened(self):
        a = self.app(["FL STUDIO FIRE", "MPK mini 3"])
        self.run_watch(a, ["MPK mini 3"], 10.0)
        self.assertEqual(a.opened, 1)
        self.assertIn("disconnected", a.flashed[-1])
        self.run_watch(a, ["MPK mini 3", "FL STUDIO FIRE"], 13.0)
        self.assertEqual(a.opened, 2)
        self.assertIn("connected: FL STUDIO FIRE", a.flashed[-1])
        self.assertEqual(a.rescanned, 2, "button lights reopen too")

    def test_nothing_changes_nothing_happens(self):
        a = self.app(["MIDI Mix"])
        self.run_watch(a, ["MIDI Mix"], 10.0)
        self.assertEqual((a.opened, a.flashed), (0, []))

    def test_ports_checked_only_every_few_seconds(self):
        a = self.app(["MIDI Mix"])
        self.run_watch(a, ["MIDI Mix"], 10.0)
        self.run_watch(a, [], 10.5)
        self.assertEqual(a.opened, 0)


if __name__ == "__main__":
    unittest.main()
