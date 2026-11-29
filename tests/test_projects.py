"""Projects and the looks library (projects.py): which files open as a project, the recent list, names that never
overwrite, the library listing, and that a run from the source folder keeps its library and projects inside its own
data folder (never the user's real Documents)."""
import json
import os
import tempfile
import unittest

import tests  # noqa: F401
import projects as PJ


class Files(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, data):
        path = os.path.join(self.dir, name)
        with open(path, "w", encoding="utf8") as fh:
            fh.write(data if isinstance(data, str) else json.dumps(data))
        return path

    def test_a_project_brings_its_looks_and_settings(self):
        look = dict(name="A", look=dict(version=2, effects=[]), meta={})
        path = self.write("Gig" + PJ.PROJECT_EXT, PJ.project_data("Gig", [look, "junk"], dict(transition=1)))
        looks, settings = PJ.read_project(path)
        self.assertEqual([x["name"] for x in looks], ["A"])
        self.assertEqual(settings, dict(transition=1))

    def test_playlists_and_looks_open_as_projects_without_settings(self):
        look = dict(name="A", look=dict(version=2, effects=[]))
        for kind, data in (("playlist", dict(lumatrx="playlist", looks=[look])), ("look", dict(lumatrx="look", **look)),
                           ("old playlist", dict(lumoria="playlist", looks=[look]))):
            looks, settings = PJ.read_project(self.write(f"{kind}.json", data))
            self.assertEqual(([x["name"] for x in looks], settings), (["A"], {}), kind)

    def test_other_files_are_refused(self):
        for name, data in (("a", [1, 2]), ("b", dict(hello=1)), ("c", "not json")):
            with self.assertRaises(ValueError):
                PJ.read_project(self.write(name, data))

    def test_free_path_never_overwrites(self):
        first = PJ.free_path(self.dir, "My looks", PJ.PROJECT_EXT)
        self.write(os.path.basename(first), "{}")
        second = PJ.free_path(self.dir, "My looks", PJ.PROJECT_EXT)
        self.assertNotEqual(first, second)
        self.assertTrue(second.endswith("My looks (2)" + PJ.PROJECT_EXT))

    def test_library_lists_only_looks_by_name(self):
        for n in ("beta", "Alpha"):
            self.write(n + PJ.LOOK_EXT, "{}")
        self.write("notes.txt", "x")
        self.assertEqual([n for n, _p in PJ.library_looks(self.dir)], ["Alpha", "beta"])
        self.assertEqual(PJ.library_looks(os.path.join(self.dir, "missing")), [])


class Names(unittest.TestCase):
    def test_recent_puts_the_newest_first_once(self):
        recent = PJ.remember(["a", "b", "c"], "b")
        self.assertEqual(recent, ["b", "a", "c"])
        many = ["p%d" % i for i in range(20)]
        self.assertEqual(len(PJ.remember(many, "new")), PJ.RECENT_MAX)

    def test_untitled_and_safe_names(self):
        self.assertEqual(PJ.name_of(None), PJ.UNTITLED)
        self.assertEqual(PJ.name_of(r"C:\\x\\Friday gig" + PJ.PROJECT_EXT), "Friday gig")
        self.assertEqual(PJ.safe_name('bad/<name>:"x"'), "badnamex")
        self.assertEqual(PJ.safe_name("///", "Look"), "Look")

    def test_fingerprint_changes_with_content(self):
        a = PJ.fingerprint(dict(order=["a", "b"]))
        self.assertEqual(a, PJ.fingerprint(dict(order=["a", "b"])))
        self.assertNotEqual(a, PJ.fingerprint(dict(order=["b", "a"])))

    def test_a_source_run_keeps_its_files_in_its_own_data_folder(self):
        lib, proj = PJ.folders("C:\\data", real_documents=False)
        self.assertTrue(lib.startswith("C:\\data") and proj.startswith("C:\\data"))
        lib, proj = PJ.folders("C:\\data", real_documents=True)
        self.assertTrue(lib.endswith(os.path.join("LumaTRX", "Looks")))


if __name__ == "__main__":
    unittest.main()
