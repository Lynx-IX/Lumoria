"""Projects and the looks library (see docs/projects-plan.md).

A project is one gig or show: its playlist in order, each look's transition and timing, copies of its looks (so one
file carries everything to another PC), the sources setup, tempo and transitions. It's one .lumatrx-project file in
Documents\\LumaTRX\\Projects. The open project's looks are worked on in the presets folder as always; opening a
project swaps them, saving writes them back into its file.

The library is every look you've saved, one .lumatrx-look file each in Documents\\LumaTRX\\Looks, to add to any
project. A project keeps its own copy, so changing a look in the library never changes a prepared gig.

Only the installed app uses the real Documents folder; a run from the source folder (and the self-test) keeps both
inside its own data folder, so a test copy never touches the user's files."""
import ctypes
import hashlib
import json
import os

PROJECT_EXT = ".lumatrx-project"
LOOK_EXT = ".lumatrx-look"
UNTITLED = "Untitled project"
RECENT_MAX = 8


def documents():
    """The user's Documents folder (wherever Windows keeps it, e.g. moved to OneDrive)."""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buf) == 0 and buf.value:   # CSIDL_PERSONAL
            return buf.value
    except (AttributeError, OSError):
        pass
    return os.path.join(os.path.expanduser("~"), "Documents")


def folders(data, real_documents):
    """(library folder, projects folder)."""
    base = os.path.join(documents(), "LumaTRX") if real_documents else os.path.join(data, "Documents")
    return os.path.join(base, "Looks"), os.path.join(base, "Projects")


def name_of(path):
    return os.path.splitext(os.path.basename(path))[0] if path else UNTITLED


def safe_name(text, fallback="Look"):
    return "".join(c for c in str(text) if c.isalnum() or c in " -_()").strip() or fallback


def read_project(path):
    """(look packages, settings) from a project file - or from a playlist / look file, which opens as a project
    with just its looks. ValueError if it's none of those."""
    with open(path, encoding="utf8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("not a LumaTRX project")
    kind = data.get("lumatrx", data.get("lumoria"))
    if kind in ("project", "playlist"):
        looks = data.get("looks") if isinstance(data.get("looks"), list) else []
    elif kind == "look":
        looks = [data]
    else:
        raise ValueError("not a LumaTRX project")
    settings = data.get("settings") if kind == "project" and isinstance(data.get("settings"), dict) else {}
    return [pkg for pkg in looks if isinstance(pkg, dict)], settings


def project_data(name, looks, settings):
    return dict(lumatrx="project", version=1, name=name, looks=looks, settings=settings)


def fingerprint(value):
    """A short digest of anything JSON can hold: two equal fingerprints mean nothing changed."""
    return hashlib.sha1(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def remember(recent, path):
    """The recent-projects list with path at the top."""
    keep = [p for p in recent if os.path.normcase(p) != os.path.normcase(path)]
    return [path] + keep[:RECENT_MAX - 1]


def free_path(folder, name, ext):
    """folder/name+ext, or with a number added if that's taken."""
    base, k = safe_name(name, "Untitled"), 2
    path = os.path.join(folder, base + ext)
    while os.path.exists(path):
        path, k = os.path.join(folder, f"{base} ({k}){ext}"), k + 1
    return path


def library_looks(folder):
    """[(name, path)] of the looks in the library, by name."""
    try:
        files = [f for f in os.listdir(folder) if f.lower().endswith(LOOK_EXT)]
    except OSError:
        return []
    return sorted(((f[:-len(LOOK_EXT)], os.path.join(folder, f)) for f in files), key=lambda x: x[0].lower())
