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


def next_numbered(folder, base, ext):
    """'base 1', 'base 2'...: the first one with no file in folder (the default name for a new playlist)."""
    k = 1
    while os.path.exists(os.path.join(folder, f"{base} {k}{ext}")):
        k += 1
    return f"{base} {k}"


def library_looks(folder):
    """[(name, path)] of the looks in the library, by name."""
    try:
        files = [f for f in os.listdir(folder) if f.lower().endswith(LOOK_EXT)]
    except OSError:
        return []
    return sorted(((f[:-len(LOOK_EXT)], os.path.join(folder, f)) for f in files), key=lambda x: x[0].lower())


# --- Organising the library: folders are real sub-folders of the Looks folder (one level deep), so they also make
# sense in Explorer. "" is the Looks folder itself.
def library_folders(root):
    """The library's folder names, by name ("" not included)."""
    try:
        return sorted((d for d in os.listdir(root) if os.path.isdir(os.path.join(root, d))), key=str.lower)
    except OSError:
        return []


def all_library_looks(root):
    """[(name, path, folder)] of every look in the library and its folders, by name."""
    out = [(n, p, "") for n, p in library_looks(root)]
    for sub in library_folders(root):
        out += [(n, p, sub) for n, p in library_looks(os.path.join(root, sub))]
    return sorted(out, key=lambda x: (x[0].lower(), x[2].lower()))


def make_folder(root, name):
    """A new library folder (a number added if the name is taken); its path."""
    path = free_path(root, safe_name(name, "New folder"), "")
    os.makedirs(path)
    return path


def rename_folder(root, old, new):
    """Rename a library folder; its new name. ValueError if that name is taken."""
    name = safe_name(new, "New folder")
    if name == old:
        return old
    dst = os.path.join(root, name)
    if os.path.exists(dst) and os.path.normcase(dst) != os.path.normcase(os.path.join(root, old)):
        raise ValueError(f"there's already a folder called '{name}'")
    os.rename(os.path.join(root, old), dst)
    return name


def remove_folder(root, name):
    """Remove a library folder: its looks go back to the Looks folder itself (numbered if a name is taken), so
    nothing is lost. Returns how many looks moved."""
    folder = os.path.join(root, name)
    looks = library_looks(folder)
    for _n, path in looks:
        move_look(path, root, "")
    try:
        os.rmdir(folder)
    except OSError:
        pass   # something else is in it (not a look): leave the folder, it shows again
    return len(looks)


def _rewrite_look(src, dst, name):
    """Copy a look file to dst with its name set to name."""
    with open(src, encoding="utf8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("not a LumaTRX look")
    data["name"] = name
    with open(dst, "w", encoding="utf8") as fh:
        json.dump(data, fh)


def rename_look(path, new_name):
    """Rename a library look (file and the name inside it); its new path. ValueError if the name is taken."""
    name = safe_name(new_name)
    dst = os.path.join(os.path.dirname(path), name + LOOK_EXT)
    if os.path.normcase(dst) == os.path.normcase(path):
        return path
    if os.path.exists(dst):
        raise ValueError(f"there's already a look called '{name}' here")
    _rewrite_look(path, dst, name)
    os.remove(path)
    return dst


def duplicate_look(path):
    """A copy of a library look next to it, as 'Name (2)'; its path."""
    dst = free_path(os.path.dirname(path), name_of(path), LOOK_EXT)
    _rewrite_look(path, dst, name_of(dst))
    return dst


def move_look(path, root, folder):
    """Move a library look into a library folder ("" = the Looks folder); its new path (numbered if taken)."""
    dest = os.path.join(root, folder) if folder else root
    if os.path.normcase(os.path.dirname(path)) == os.path.normcase(dest):
        return path
    os.makedirs(dest, exist_ok=True)
    dst = free_path(dest, name_of(path), LOOK_EXT)
    _rewrite_look(path, dst, name_of(dst))
    os.remove(path)
    return dst


def in_library_dir(path, root):
    """The library folder ("" or a folder's name) a file sits in, if it's one of the library's own; else None."""
    try:
        rel = os.path.relpath(os.path.abspath(path), os.path.abspath(root))
    except ValueError:   # another drive
        return None
    parts = rel.split(os.sep)
    if rel.startswith("..") or len(parts) > 2:
        return None
    return parts[0] if len(parts) == 2 else ""


def import_to_library(src, root, folder="", skip_existing=False):
    """Copy the look(s) in a look or playlist file (from anywhere, e.g. dragged in from Explorer) into the library
    folder ("" = not in a folder). A name that's taken gets a number: nothing is overwritten - or, with
    skip_existing, a look whose name is already anywhere in the library is left out. Returns the names copied."""
    with open(src, encoding="utf8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("not a LumaTRX look or playlist file")
    kind = data.get("lumatrx", data.get("lumoria"))
    if kind == "look":
        looks = [data]
    elif kind in ("playlist", "project"):
        looks = [x for x in data.get("looks", []) if isinstance(x, dict)] if isinstance(data.get("looks"), list) else []
    else:
        raise ValueError("not a LumaTRX look or playlist file")
    dest = os.path.join(root, folder) if folder else root
    os.makedirs(dest, exist_ok=True)
    have = {n.lower() for n, _p, _f in all_library_looks(root)} if skip_existing else set()
    names = []
    for pkg in looks:
        if not isinstance(pkg.get("look"), dict):
            continue
        if safe_name(pkg.get("name") or name_of(src)).lower() in have:
            continue
        dst = free_path(dest, pkg.get("name") or name_of(src), LOOK_EXT)
        out = {k: v for k, v in pkg.items() if k not in ("lumatrx", "lumoria", "version", "deleted")}
        out["name"] = name_of(dst)
        with open(dst, "w", encoding="utf8") as fh:
            json.dump(dict(lumatrx="look", version=1, **out), fh)
        names.append(name_of(dst))
    return names


def bury_look(path, deleted_dir, stamp):
    """Move a library look to Recently deleted, marked with when; its path there."""
    with open(path, encoding="utf8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("not a LumaTRX look")
    data.setdefault("name", name_of(path))
    data["deleted"] = stamp
    os.makedirs(deleted_dir, exist_ok=True)
    dst = os.path.join(deleted_dir, f"{safe_name(name_of(path))} ({stamp}){LOOK_EXT}")
    with open(dst, "w", encoding="utf8") as fh:
        json.dump(data, fh)
    os.remove(path)
    return dst
