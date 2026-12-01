"""A recording's sound: loud input is limited smoothly under the ceiling (no cut-off peaks: the clicks), quiet
input is left exactly as it is, and the audio thread never waits for the recording helper."""
import threading
import time
import unittest

import numpy as np

import tests  # noqa: F401
import recorder as R

RATE = 44100


def sine(secs, amp, hz=220.0, start=0):
    t = (np.arange(int(secs * RATE)) + start) / RATE
    s = (amp * np.sin(2 * np.pi * hz * t)).astype(np.float32)
    return np.stack([s, s], axis=1)


def run(lim, x, block=512):
    return np.concatenate([lim.process(x[i:i + block]) for i in range(0, len(x), block)])


class LimiterTest(unittest.TestCase):
    def test_quiet_sound_is_untouched(self):
        x = sine(1.0, 0.5)
        self.assertTrue(np.array_equal(run(R.Limiter(RATE), x), x))

    def test_loud_sound_stays_under_the_ceiling(self):
        y = run(R.Limiter(RATE), sine(1.0, 1.6))   # like "What you hear" on loud music: well over full volume
        self.assertLessEqual(float(np.abs(y).max()), R.CEILING + 1e-6)
        self.assertGreater(float(np.abs(y[RATE // 2:]).max()), 0.8)   # still loud: limited, not ducked

    def test_no_sudden_jumps(self):
        """Turning down must be a smooth bend, not a step (a step would be a click of its own)."""
        x = np.concatenate([sine(0.5, 0.3), sine(0.5, 1.8, start=RATE // 2)])
        y = run(R.Limiter(RATE), x)[:, 0]
        # the wave's own biggest step at 220 Hz is about 2*pi*220/44100 * 1.8 = 0.056
        self.assertLess(float(np.abs(np.diff(y)).max()), 0.08)

    def test_comes_back_up_after_the_loud_part(self):
        lim = R.Limiter(RATE)
        run(lim, sine(0.5, 1.8))
        self.assertLess(lim.gain, 0.6)
        run(lim, sine(2.0, 0.3))
        self.assertEqual(lim.gain, 1.0)   # back to untouched
        x = sine(0.2, 0.3)
        self.assertTrue(np.array_equal(run(lim, x), x))

    def test_soft_clip_only_bends_the_tips(self):
        x = np.array([[0.1, -0.5], [0.84, -0.84], [1.5, -3.0]], np.float32)
        y = R.soft_clip(x)
        self.assertTrue(np.array_equal(y[:2], x[:2]))             # below the knee: unchanged
        self.assertLessEqual(float(np.abs(y).max()), R.CEILING)  # above it: never over the ceiling


class HandOff(unittest.TestCase):
    def recorder(self, slow=0.0):
        r = R.Recorder.__new__(R.Recorder)   # (no helper process)
        r.ready, r.sound, r.t0, r._conn = True, True, 0.0, object()
        r._send_lock = threading.Lock()
        from collections import deque
        r._aq, r._aq_lock, r._aq_wake = deque(), threading.Lock(), threading.Event()
        r.sent = []

        def send(msg):
            time.sleep(slow)
            r.sent.append(msg)
        r._send = send
        return r

    def test_audio_thread_does_not_wait(self):
        r = self.recorder(slow=0.05)   # a helper busy for 50 ms
        t0 = time.perf_counter()
        for _ in range(20):
            r.push_sound(np.zeros((512, 2), np.float32))
        self.assertLess(time.perf_counter() - t0, 0.01)
        self.assertEqual(r.sent, [])   # nothing sent from this thread

    def test_flush_sends_everything_in_order(self):
        r = self.recorder()
        blocks = [np.full((512, 2), i, np.float32) for i in range(5)]
        for b in blocks:
            r.push_sound(b)
        r._send_sound()
        self.assertEqual(len(r.sent), 1)
        got = np.frombuffer(r.sent[0][1], np.float32).reshape(-1, 2)
        self.assertTrue(np.array_equal(got, np.concatenate(blocks)))


class WaveFormatLayout(unittest.TestCase):
    """Windows' WAVEFORMATEX(TENSIBLE) has no padding: a 4-byte shift made "What you hear" read float as integers."""
    def test_sizes_and_subformat_offset(self):
        import ctypes
        import loopback as LB
        self.assertEqual(ctypes.sizeof(LB.WAVEFORMATEX), 18)
        self.assertEqual(ctypes.sizeof(LB.WAVEFORMATEXTENSIBLE), 40)
        self.assertEqual(LB.WAVEFORMATEXTENSIBLE.SubFormat.offset, 24)

    def test_float_mix_format_is_recognised(self):
        import ctypes
        import struct
        import loopback as LB
        guid = bytes(LB.FLOAT_FORMAT)   # the GUID's 16 bytes as Windows lays them out
        raw = struct.pack("<HHIIHHH", 0xFFFE, 2, 48000, 48000 * 8, 8, 32, 22) + struct.pack("<HI", 32, 3) + guid
        buf = ctypes.create_string_buffer(raw, len(raw))
        fmt = LB.WAVEFORMATEXTENSIBLE.from_buffer(buf)
        self.assertEqual(fmt.Format.nSamplesPerSec, 48000)
        self.assertEqual(fmt.SubFormat, LB.FLOAT_FORMAT)


if __name__ == "__main__":
    unittest.main()
