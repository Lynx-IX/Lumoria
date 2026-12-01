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


if __name__ == "__main__":
    unittest.main()
