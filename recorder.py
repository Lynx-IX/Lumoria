"""Recording the output, with sound, to one video file.

The writing happens in a small helper process (started quietly with LumaTRX), so starting an encoder and
encoding frames never stall the show: LumaTRX copies each frame into shared memory and sends a note down a pipe.
Frames arrive whenever LumaTRX renders one; the file runs at a fixed rate (30 or 60 fps), so a frame is written
as many times as the clock says (repeated if the app is running slower, skipped if faster) and the video plays
back at real speed. Sound comes from LumaTRX's audio input (the one picked under Audio), counted by its samples.

Written with PyAV (FFmpeg's libraries). H.264 uses the graphics card's own encoder when there is one (NVIDIA
NVENC, AMD AMF, Intel Quick Sync), else Windows' Media Foundation, else the x264 software encoder.

Run as `python recorder.py <pipe>` (or `LumaTRX.exe --record-worker <pipe>`) it is that helper.
"""
import math
import os
import subprocess
import sys
import threading
import time
from collections import deque
from multiprocessing import shared_memory
from multiprocessing.connection import Client, Listener

import numpy as np

# (name, extension, video codec, bits per pixel per frame, sound codec)
FORMATS = [("MP4 (H.264)", ".mp4", "h264", 0.12, "aac"),
           ("MP4 small", ".mp4", "h264", 0.04, "aac"),
           ("MOV for editing (MJPEG)", ".mov", "mjpeg", 0.8, "pcm_s16le")]
H264 = [("h264_nvenc", "nv12"), ("h264_amf", "nv12"), ("h264_qsv", "nv12"), ("h264_mf", "nv12"),
        ("libx264", "yuv420p")]
SLOTS = 6   # frames that can wait in shared memory for the helper
CEILING = 0.89   # recorded sound stays under this (-1 dB): AAC can overshoot a little when it's played back


def soft_clip(x, ceiling=CEILING, knee=0.95):
    """Above knee * ceiling, bend the wave smoothly toward the ceiling instead of cutting it off (a hard cut is
    what a player does to sound over full volume, and it crackles). Below that, nothing changes."""
    k = knee * ceiling
    a = np.abs(x)
    over = a > k
    if not over.any():
        return x
    y = x.copy()
    y[over] = np.sign(x[over]) * (k + (ceiling - k) * np.tanh((a[over] - k) / (ceiling - k)))
    return y


class Limiter:
    """Keeps a recording's sound under the ceiling, like the limiter Windows puts on what you hear (and on a mixing
    desk): when a block would go over, its gain comes down - quickly, over the first couple of ms - and comes back
    up slowly once the sound is quieter. Sound that never goes over is left exactly as it is. "What you hear"
    taps Windows' mix before Windows' own limiter, so loud music arrives well over full volume (peaks of 1.4+);
    recorded as it is, every one of those peaks is cut off on playback: the clicks and crackle."""

    def __init__(self, rate, ceiling=CEILING, release=0.25, attack=0.002):
        self.ceiling, self.gain = ceiling, 1.0
        self.rel = math.exp(-1.0 / (release * rate))   # how much of the gap to full gain is left after a sample
        self.att = max(1, int(attack * rate))

    def process(self, x):
        """frames x channels (float32) -> the same, limited."""
        n = x.shape[0]
        if n == 0:
            return x
        peak = float(np.abs(x).max())
        need = min(1.0, self.ceiling / peak) if peak > 0 else 1.0
        g0 = self.gain
        if need < g0:   # coming down: quickly from where it was, then held for the block
            ramp = np.full(n, need, np.float32)
            k = min(self.att, n)
            ramp[:k] = np.linspace(g0, need, k + 1, dtype=np.float32)[1:]
        else:           # going back up: slowly (only as far as this block allows)
            ramp = (need - (need - g0) * self.rel ** np.arange(1, n + 1)).astype(np.float32)
        self.gain = float(ramp[-1])
        if self.gain > 0.9995:   # back to full: from here on it's untouched again
            self.gain = 1.0
        if g0 >= 1.0 and need >= 1.0:   # never touched: pass it through as it is
            return x
        return soft_clip(x * ramp[:, None], self.ceiling)


class Recorder:
    """LumaTRX's side: starts the helper, hands it frames and sound, keeps the timer."""

    def __init__(self):
        self.path, self.error, self.encoder = None, None, ""
        self.found = None   # the H.264 encoder the helper picked on this PC ("" if none), once it knows
        self.ready = False   # the helper has the file open and takes frames
        self.fps, self.t0, self.dropped, self.sound = 30, None, 0, False
        self.padded = 0.0   # the last recording: seconds of silence added at the end (sound lost on the way)
        self._conn, self._proc, self._shm, self._free = None, None, None, []
        self._send_lock, self._state = threading.Lock(), "idle"   # idle / starting / recording / stopping
        self._launch_lock, self._t0_wall, self._length = threading.Lock(), 0.0, 0.0
        self._done = threading.Event()
        # sound is handed over on a thread of its own: the audio thread only drops each block in this queue, so it
        # never waits for the helper (busy encoding a frame) - waiting there made Windows lose sound
        self._aq, self._aq_lock, self._aq_wake = deque(), threading.Lock(), threading.Event()
        threading.Thread(target=self._audio_sender, daemon=True).start()
        threading.Thread(target=self._launch, daemon=True).start()   # warm up in the background

    @property
    def recording(self):
        return self._state in ("starting", "recording")

    def _launch(self):
        """Start the helper process and connect to it (once; again if it ever dies)."""
        with self._launch_lock:
            if not (self._proc and self._proc.poll() is None and self._conn):
                self._spawn()

    def _spawn(self):
        address = rf"\\.\pipe\lumatrx-rec-{os.getpid()}-{time.perf_counter_ns()}"
        listener = Listener(address, family="AF_PIPE")
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--record-worker", address]
        else:
            exe = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
            cmd = [exe if os.path.exists(exe) else sys.executable, os.path.abspath(__file__), address]
        self._proc = subprocess.Popen(cmd, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        conn = listener.accept()
        listener.close()
        self._conn = conn
        threading.Thread(target=self._listen, args=(conn,), daemon=True).start()

    def _listen(self, conn):
        """Replies from the helper: ready / a slot is free again / done / errors."""
        try:
            while True:
                msg = conn.recv()
                if msg[0] == "found":
                    self.found = msg[1]
                elif msg[0] == "ready":
                    self.encoder, self.ready, self._state = msg[1], True, "recording"
                elif msg[0] == "free":
                    self._free.append(msg[1])
                elif msg[0] == "error":
                    self.error, self.ready, self._state = msg[1], False, "idle"
                    self._release()
                elif msg[0] == "done":
                    if msg[1]:
                        self.error = msg[1]
                    self.padded = msg[2] if len(msg) > 2 else 0.0   # seconds of silence added so sound ends with the picture
                    self._done.set()
        except (EOFError, OSError):
            self._conn, self.ready = None, False
            if self._state != "idle":
                self.error, self._state = "The recording helper stopped unexpectedly", "idle"
            self._done.set()

    def _send(self, msg):
        with self._send_lock:
            self._conn.send(msg)

    def start(self, folder, size, fps, fmt, sound=None):
        """Begin a new file (named by date and time) in folder; returns its path. sound: (sample rate, channels)
        of the audio input, or None for video only. Problems end the recording with self.error set."""
        os.makedirs(folder, exist_ok=True)
        self.path = os.path.join(folder, time.strftime("LumaTRX %Y-%m-%d %H-%M-%S") + FORMATS[fmt][1])
        self.fps, self.error, self.ready, self.sound = fps, None, False, bool(sound)
        self.t0, self.dropped, self._state, self.padded = None, 0, "starting", 0.0
        self._aq.clear()
        w, h = size
        self._frame_bytes = w * h * 3
        self._shm = shared_memory.SharedMemory(create=True, size=self._frame_bytes * SLOTS)
        self._free = list(range(SLOTS))
        self._done.clear()

        def go():
            try:
                self._launch()
                self._send(("start", self.path, fmt, size, fps, sound, self._shm.name))
            except Exception as e:
                self.error, self._state = f"Recording couldn't start: {e}", "idle"
                self._release()
        threading.Thread(target=go, daemon=True).start()
        return self.path

    def push(self, rgb, t):
        """A rendered frame (RGB, top row first) at time t; dropped if the helper has fallen behind."""
        if not self.ready:
            return
        if self.t0 is None:
            self.t0, self._t0_wall = t, time.perf_counter()   # sound is taken from here on too
        if not self._free:
            self.dropped += 1
            return
        slot = self._free.pop(0)
        np.ndarray(rgb.shape, np.uint8, self._shm.buf, slot * self._frame_bytes)[:] = rgb
        try:
            self._send(("v", slot, t - self.t0))
        except OSError:
            pass

    def push_sound(self, samples):
        """A block of sound from the audio input (frames x channels, float32), called from its thread: queued,
        and sent on by _audio_sender, so the audio thread never waits."""
        if self.ready and self.sound and self.t0 is not None:
            self._aq.append(np.asarray(samples, np.float32))
            self._aq_wake.set()

    def _audio_sender(self):
        while True:
            self._aq_wake.wait()
            self._aq_wake.clear()
            self._send_sound()

    def _send_sound(self):
        """Everything queued so far, as one message, in order (the lock keeps a flush from stop() in line)."""
        with self._aq_lock:
            blocks = []
            while self._aq:
                blocks.append(self._aq.popleft())
            if not blocks or not self._conn:
                return
            data = blocks[0] if len(blocks) == 1 else np.concatenate(blocks)
            try:
                self._send(("a", np.ascontiguousarray(data, np.float32).tobytes(), data.shape[1]))
            except OSError:
                pass

    def seconds(self):
        if self.t0 is None:
            return 0.0
        return time.perf_counter() - self._t0_wall if self.recording else self._length

    def failed(self):
        """The error, once, if the recording couldn't start or broke off (it has then stopped by itself)."""
        if self.error and self._state == "idle":
            err, self.error = self.error, None
            return err
        return None

    def stop(self):
        if not self.recording:
            return None
        self._length = self.seconds()
        was_ready, self.ready, self._state = self.ready, False, "stopping"
        if was_ready and self._conn:
            self._send_sound()   # the last of the sound goes in before the file is closed
            try:
                self._send(("stop",))
                self._done.wait(15)
            except OSError:
                pass
        self._state = "idle"
        self._release()
        return self.path

    def _release(self):
        if self._shm:
            try:
                self._shm.close()
                self._shm.unlink()
            except (OSError, FileNotFoundError):
                pass
            self._shm = None

    def close(self):
        """LumaTRX is quitting: finish any file and let the helper go."""
        self.stop()
        if self._conn:
            try:
                self._send(("quit",))
            except OSError:
                pass
        if self._proc:
            try:
                self._proc.wait(3)
            except subprocess.TimeoutExpired:
                self._proc.kill()


# ---------------------------------------------------------------- the helper process

def h264_encoder():
    """(codec name, pixel format) of the best H.264 encoder that opens on this PC: hardware first."""
    import av
    from fractions import Fraction
    for name, pix in H264:
        try:
            cc = av.CodecContext.create(name, "w")
            cc.width, cc.height, cc.pix_fmt, cc.time_base = 640, 360, pix, Fraction(1, 30)
            cc.bit_rate = 2_000_000
            cc.open()
            return name, pix
        except Exception:
            continue
    return "", ""


def worker_main(address):
    import av
    from fractions import Fraction
    conn = Client(address, family="AF_PIPE")
    h264 = h264_encoder()   # find it now, while nobody is waiting
    conn.send(("found", h264[0]))
    while True:
        try:
            msg = conn.recv()
        except (EOFError, OSError):
            return
        if msg[0] == "quit":
            return
        if msg[0] != "start":
            continue
        _, path, fmt, (w, h), fps, sound, shm_name = msg
        name, _, vcodec, bpp, acodec = FORMATS[fmt]
        shm = box = None
        try:
            shm = shared_memory.SharedMemory(name=shm_name)
            if vcodec == "h264":
                h264 = h264 or h264_encoder()
                vcodec, pix = h264
                if not vcodec:
                    raise RuntimeError("no H.264 encoder")
            else:
                pix = "yuvj420p"
            box = av.open(path, "w")
            video = box.add_stream(vcodec, rate=fps)
            video.width, video.height, video.pix_fmt = w, h, pix
            video.bit_rate = int(max(2e6, w * h * fps * bpp))
            video.time_base = Fraction(1, fps)
            audio, layout = None, "mono"
            if sound:
                rate, channels = sound
                layout = "stereo" if channels > 1 else "mono"
                audio = box.add_stream(acodec, rate=rate, layout=layout)
                if acodec == "aac":
                    audio.bit_rate = 192_000
            video.codec_context.open()   # start the encoder now (it can take a moment), not on the first frame
        except Exception as e:
            conn.send(("error", f"{name} recording isn't available on this PC ({e})"))
            if box:
                box.close()
            if shm:
                shm.close()
            continue
        conn.send(("ready", vcodec))
        written, samples, error, rgb, padded = 0, 0, None, None, 0.0
        limiter = Limiter(audio.rate) if audio else None
        frame_bytes = w * h * 3

        def put_sound(data):
            nonlocal samples
            frame = av.AudioFrame.from_ndarray(np.ascontiguousarray(data.reshape(1, -1)), format="flt", layout=layout)
            frame.sample_rate, frame.pts = audio.rate, samples
            frame.time_base = Fraction(1, audio.rate)
            samples += data.shape[0]
            box.mux(audio.encode(frame))
        try:
            while True:
                msg = conn.recv()
                if msg[0] == "stop":
                    break
                if msg[0] == "a":
                    put_sound(limiter.process(np.frombuffer(msg[1], np.float32).reshape(-1, msg[2])))
                    continue
                _, slot, t = msg
                start = slot * frame_bytes
                rgb = np.frombuffer(shm.buf[start:start + frame_bytes], np.uint8).reshape(h, w, 3)
                due = int(t * fps) + 1   # frames the file should have by now
                n = max(0, min(due - written, 10))
                frame = av.VideoFrame.from_ndarray(rgb, format="rgb24").reformat(format=pix) if n else None
                conn.send(("free", slot))
                for _ in range(n):
                    frame.pts = written
                    box.mux(video.encode(frame))
                    written += 1
            box.mux(video.encode())
            if audio:
                # the sound ends with the picture: whatever it's short of (sound lost on the way) becomes silence at
                # the end, so a player never runs out of sound early. Reported, so it isn't a surprise.
                short = int(written / fps * audio.rate) - samples
                if short > audio.rate // 20:   # (under 50 ms is just where the two happened to start)
                    padded = short / audio.rate
                    chans = 2 if layout == "stereo" else 1
                    for i in range(0, short, 4096):
                        put_sound(np.zeros((min(4096, short - i), chans), np.float32))
                box.mux(audio.encode())
        except Exception as e:
            error = f"Recording stopped: {e}"
        finally:
            try:
                box.close()
            except Exception:
                pass
            rgb = None   # let go of the shared memory view before closing it
            shm.close()
        conn.send(("done", error, padded))


if __name__ == "__main__":
    worker_main(sys.argv[1])
