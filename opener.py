"""Opening LumaTRX files from outside: double-clicked in Explorer (the installer registers the file types) or
dragged onto the window.

Only one LumaTRX runs per data folder. A second start (a double-clicked look while LumaTRX is open, or the Start
menu again) hands its files to the running one through a small inbox folder, and quits; the running one picks them
up within a moment and comes to the front. The test copy and the installed app have different data folders, so
they never get in each other's way."""
import ctypes
import hashlib
import json
import os
import time
import uuid

LOOK_EXTS = (".lumatrx-look", ".lumoria-look")
PLAYLIST_EXTS = (".lumatrx-playlist", ".lumoria-playlist")
PROJECT_EXTS = (".lumatrx-project",)
KNOWN = LOOK_EXTS + PLAYLIST_EXTS + PROJECT_EXTS

_mutex = None


def kind_of(path):
    """"look", "playlist", "project" or None (not a LumaTRX file)."""
    ext = os.path.splitext(path)[1].lower()
    return ("look" if ext in LOOK_EXTS else "playlist" if ext in PLAYLIST_EXTS else
            "project" if ext in PROJECT_EXTS else None)


def files_from_argv(argv):
    """The LumaTRX files LumaTRX was started with (Explorer passes a double-clicked file as an argument)."""
    return [os.path.abspath(a) for a in argv[1:] if not a.startswith("--") and kind_of(a) and os.path.isfile(a)]


def first_instance(data):
    """True if this is the only LumaTRX using this data folder (it then holds a named mutex until it quits or
    release() is called). Not on Windows, or if asking fails: True, so LumaTRX always starts."""
    global _mutex
    if os.name != "nt":
        return True
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = ctypes.c_void_p
        name = "Local\\LumaTRX-" + hashlib.sha1(os.path.normcase(os.path.abspath(data)).encode()).hexdigest()[:16]
        handle = k32.CreateMutexW(None, False, name)
        if not handle:
            return True
        if ctypes.get_last_error() == 183:   # ERROR_ALREADY_EXISTS: another LumaTRX has it
            k32.CloseHandle(ctypes.c_void_p(handle))
            return False
        _mutex = handle
        return True
    except (AttributeError, OSError):
        return True


def release():
    """Let go of the one-LumaTRX mutex (before relaunching with new code, so the new one starts properly)."""
    global _mutex
    if _mutex and os.name == "nt":
        try:
            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(_mutex))
        except (AttributeError, OSError):
            pass
    _mutex = None


def hand_over(inbox, paths):
    """Leave paths for the running LumaTRX (an empty list just brings it to the front)."""
    os.makedirs(inbox, exist_ok=True)
    tmp = os.path.join(inbox, f"{uuid.uuid4().hex}.tmp")
    with open(tmp, "w", encoding="utf8") as fh:
        json.dump(dict(paths=list(paths), at=time.time()), fh)
    os.replace(tmp, tmp[:-4] + ".json")   # appears whole, never half-written


def take(inbox):
    """The requests waiting in the inbox, oldest first, as (paths, ...) - each request a list of paths (maybe
    empty: "come to the front"). Returns None when there's nothing. Taken requests are removed."""
    try:
        names = [n for n in os.listdir(inbox) if n.endswith(".json")]
    except OSError:
        return None
    if not names:
        return None
    out = []
    for n in sorted(names, key=lambda n: os.path.getmtime(os.path.join(inbox, n))):
        p = os.path.join(inbox, n)
        try:
            with open(p, encoding="utf8") as fh:
                req = json.load(fh)
            out.append([q for q in req.get("paths", []) if isinstance(q, str)])
        except (OSError, ValueError, AttributeError):
            pass
        try:
            os.remove(p)
        except OSError:
            pass
    return out
