"""Opening LumaTRX files from Explorer: which files count, the hand-over inbox, and copying files into the library."""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import opener  # noqa: E402
import projects as PJ  # noqa: E402


class Opener(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def touch(self, name, data=None):
        p = os.path.join(self.d, name)
        with open(p, "w", encoding="utf8") as fh:
            json.dump(data or {}, fh)
        return p

    def test_kinds(self):
        self.assertEqual([opener.kind_of(f) for f in ("a.lumatrx-look", "b.LUMORIA-LOOK", "c.lumatrx-playlist",
                                                      "d.lumatrx-project", "e.png")],
                         ["look", "look", "playlist", "project", None])

    def test_files_from_argv(self):
        look = self.touch("Neon.lumatrx-look")
        other = self.touch("notes.txt")
        argv = ["LumaTRX.exe", "--selftest", look, other, os.path.join(self.d, "missing.lumatrx-look")]
        self.assertEqual(opener.files_from_argv(argv), [os.path.abspath(look)])

    def test_inbox_round_trip(self):
        inbox = os.path.join(self.d, "inbox")
        self.assertIsNone(opener.take(inbox))
        opener.hand_over(inbox, ["C:/a.lumatrx-look"])
        opener.hand_over(inbox, [])   # just "come to the front"
        reqs = opener.take(inbox)
        self.assertEqual(sorted(map(len, reqs)), [0, 1])
        self.assertIsNone(opener.take(inbox))   # taken requests are gone

    def test_one_instance_per_data_folder(self):
        if os.name != "nt":
            self.skipTest("Windows mutex")
        self.assertTrue(opener.first_instance(self.d))
        try:
            self.assertFalse(opener.first_instance(self.d))   # a second start with the same data folder
        finally:
            opener.release()
        self.assertTrue(opener.first_instance(self.d))   # released: it can start again
        opener.release()

    def test_import_to_library(self):
        root = os.path.join(self.d, "Looks")
        look = self.touch("x.lumatrx-look", dict(lumatrx="look", version=1, name="Neon", look={"effects": []}))
        pl = self.touch("p.lumatrx-playlist", dict(lumatrx="playlist", looks=[
            dict(name="Fog", look={"effects": []}), dict(name="Neon", look={"effects": []}), "junk"]))
        self.assertEqual(PJ.import_to_library(look, root, "Gig"), ["Neon"])
        self.assertEqual(PJ.import_to_library(pl, root, "Gig"), ["Fog", "Neon (2)"])   # nothing overwritten
        self.assertEqual(sorted(n for n, _p, f in PJ.all_library_looks(root) if f == "Gig"),
                         ["Fog", "Neon", "Neon (2)"])
        bad = self.touch("bad.lumatrx-look", dict(hello=1))
        with self.assertRaises(ValueError):
            PJ.import_to_library(bad, root)


class OpenRules(unittest.TestCase):
    """Where a look file goes: double-click -> the library; File > Import / dropped on the window -> the playlist
    and the library (unless that name is already there); dropped on the library -> the library."""
    def setUp(self):
        from unittest import mock
        import app as L
        self.L, self.mock = L, mock
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "Looks")
        self.patch = mock.patch.object(L, "LIBRARY_DIR", self.root)
        self.patch.start()
        self.a = mock.Mock(reveal_library=None)
        self.a.import_looks = lambda p: [PJ.name_of(p)]
        self.outside = self.look("Neon", self.tmp.name)

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def look(self, name, folder):
        os.makedirs(folder, exist_ok=True)
        p = os.path.join(folder, name + ".lumatrx-look")
        with open(p, "w", encoding="utf8") as fh:
            json.dump(dict(lumatrx="look", version=1, name=name, look={"effects": []}), fh)
        return p

    def lib(self):
        return sorted((n, f) for n, _p, f in PJ.all_library_looks(self.root))

    def test_double_click_goes_to_the_library_only(self):
        added, in_lib = self.L.App.open_files(self.a, [self.outside], double_click=True)
        self.assertEqual((added, in_lib), ([], ["Neon"]))
        self.assertEqual(self.lib(), [("Neon", "")])
        self.assertEqual(self.a.reveal_library, "")

    def test_double_click_on_a_library_file_just_shows_it(self):
        own = self.look("Fog", os.path.join(self.root, "Gig"))
        added, in_lib = self.L.App.open_files(self.a, [own], double_click=True)
        self.assertEqual((added, in_lib), ([], []))
        self.assertEqual(self.lib(), [("Fog", "Gig")])   # no copy made
        self.assertEqual(self.a.reveal_library, "Gig")

    def test_import_goes_to_playlist_and_library_once(self):
        added, in_lib = self.L.App.open_files(self.a, [self.outside])
        self.assertEqual((added, in_lib), (["Neon"], ["Neon"]))
        added, in_lib = self.L.App.open_files(self.a, [self.outside])   # again: playlist yes, library no
        self.assertEqual((added, in_lib), (["Neon"], []))
        self.assertEqual(self.lib(), [("Neon", "")])

    def test_dropped_on_a_library_folder(self):
        added, in_lib = self.L.App.open_files(self.a, [self.outside], library_folder="Gig")
        self.assertEqual((added, in_lib), ([], ["Neon"]))
        self.assertEqual(self.lib(), [("Neon", "Gig")])

    def test_in_library_dir(self):
        self.assertEqual(PJ.in_library_dir(os.path.join(self.root, "a.lumatrx-look"), self.root), "")
        self.assertEqual(PJ.in_library_dir(os.path.join(self.root, "Gig", "a.lumatrx-look"), self.root), "Gig")
        self.assertIsNone(PJ.in_library_dir(self.outside, self.root))


if __name__ == "__main__":
    unittest.main()
