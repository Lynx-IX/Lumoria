"""Tester notes, straight to the developer: F9 (or File > Send feedback) writes a note, with a screenshot and the
details that help (version, graphics card, frame rate, the effects in use, the last crash), and sends it to a
Discord channel through its webhook. Every note is also kept in the data folder's "feedback" folder, so nothing is
lost when a venue has no internet.

The webhook link is not in the code (the code is public): it's a one-line file, feedback_webhook.txt, next to
app.py, which build.py puts into the installer. No link: notes are only saved.

Sending uses Windows' own curl.exe (Windows 10 and later), which uses Windows' certificates - Python's own HTTPS
can trip over an out-of-date certificate store on some PCs. It runs on a thread: a show never waits for it."""
import datetime
import json
import os
import platform
import subprocess
import tempfile
import threading
import time

WEBHOOK_FILE = "feedback_webhook.txt"
PREFIXES = ("https://discord.com/api/webhooks/", "https://discordapp.com/api/webhooks/",
            "https://ptb.discord.com/api/webhooks/", "https://canary.discord.com/api/webhooks/")
MAX_NOTE = 1500          # Discord takes 2000 characters per message; the details need the rest
MIN_GAP = 20.0           # seconds between two sends (a stuck key or an impatient tester can't flood the channel)
CURL = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "curl.exe")
NO_WINDOW = 0x08000000   # CREATE_NO_WINDOW: no console flashing up


def webhook_url(*folders):
    """The Discord webhook link from feedback_webhook.txt in the first folder that has one, or None."""
    for folder in folders:
        try:
            with open(os.path.join(folder, WEBHOOK_FILE), encoding="utf8") as fh:
                url = fh.read().strip()
        except OSError:
            continue
        if url.startswith(PREFIXES) and " " not in url and len(url) < 300:
            return url
    return None


def compose(note, name, details):
    """The message: who, what they wrote, then the details in a block. Fits one Discord message."""
    note = (note or "").strip()[:MAX_NOTE]
    who = (name or "").strip()[:40] or "a tester"
    lines = "\n".join(f"{k}: {v}" for k, v in details.items() if v not in (None, ""))
    text = f"**Note from {who}**\n{note or '(no text)'}\n```\n{lines}\n```"
    if len(text) > 1990:
        text = text[:1980] + "\n```"
    return text


def crash_tail(path, lines=8, max_age_days=2):
    """The last lines of the crash log, if it's recent (an old crash isn't news)."""
    try:
        if time.time() - os.path.getmtime(path) > max_age_days * 86400:
            return None
        with open(path, encoding="utf8", errors="replace") as fh:
            tail = fh.read().strip().splitlines()[-lines:]
        return " | ".join(s.strip() for s in tail)[-600:] or None
    except OSError:
        return None


def system_line():
    return f"{platform.system()} {platform.release()} ({platform.version()})"


def save_copy(folder, text, png):
    """Keep the note (and its screenshot) in folder/feedback; returns the note's path."""
    folder = os.path.join(folder, "feedback")
    os.makedirs(folder, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H-%M-%S")
    path = os.path.join(folder, f"note {stamp}.txt")
    with open(path, "w", encoding="utf8") as fh:
        fh.write(text)
    if png:
        with open(path[:-4] + ".png", "wb") as fh:
            fh.write(png)
    return path


def curl_args(url, payload_file, png_file):
    args = [CURL, "-sS", "-f", "-m", "30", "-F", f"payload_json=<{payload_file}"]
    if png_file:
        args += ["-F", f"files[0]=@{png_file};type=image/png;filename=screenshot.png"]
    return args + [url]


def payload(text):
    # allowed_mentions: a tester's "@everyone" stays plain text
    return dict(content=text, username="LumaTRX tester", allowed_mentions=dict(parse=[]))


class Sender:
    """Sends one note on a thread. `state`: "sending", then "sent" or "failed" (`error` says why)."""
    last_sent = -1e9

    def __init__(self, url, text, png, run=subprocess.run):
        self.url, self.text, self.png, self._run = url, text, png, run
        self.state, self.error = "sending", None
        Sender.last_sent = time.monotonic()
        threading.Thread(target=self._send, daemon=True).start()

    @classmethod
    def too_soon(cls):
        return time.monotonic() - cls.last_sent < MIN_GAP

    def _send(self):
        tmp = tempfile.mkdtemp(prefix="lumatrx-note-")
        try:
            pj = os.path.join(tmp, "payload.json")
            with open(pj, "w", encoding="utf8") as fh:
                json.dump(payload(self.text), fh)
            png_file = None
            if self.png:
                png_file = os.path.join(tmp, "screenshot.png")
                with open(png_file, "wb") as fh:
                    fh.write(self.png)
            r = self._run(curl_args(self.url, pj, png_file), capture_output=True, timeout=40,
                          creationflags=NO_WINDOW if os.name == "nt" else 0)
            if r.returncode == 0:
                self.state = "sent"
            else:
                err = (r.stderr or b"").decode("utf8", "replace").strip()
                self.state, self.error = "failed", err[-200:] or f"curl exit {r.returncode}"
        except Exception as e:   # no curl, no internet, a timeout: the saved copy is still there
            self.state, self.error = "failed", str(e)[-200:]
        finally:
            for f in os.listdir(tmp):
                try:
                    os.remove(os.path.join(tmp, f))
                except OSError:
                    pass
            try:
                os.rmdir(tmp)
            except OSError:
                pass
