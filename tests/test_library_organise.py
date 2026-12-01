"""Organising the Looks library: folders, rename, duplicate, move, and delete to Recently deleted."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import projects as PJ  # noqa: E402

EXT = PJ.LOOK_EXT


def write_look(folder, name, **extra):
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, name + EXT)
    with open(path, "w", encoding="utf8") as fh:
        json.dump(dict(lumatrx="look", version=1, name=name, effects=[{"id": "glow"}], **extra), fh)
    return path


def name_inside(path):
    with open(path, encoding="utf8") as fh:
        return json.load(fh)["name"]


class LibraryOrganise(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "Looks")
        os.makedirs(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_folders_and_all_looks(self):
        write_look(self.root, "Neon")
        PJ.make_folder(self.root, "Ambient")
        write_look(os.path.join(self.root, "Ambient"), "Fog")
        self.assertEqual(PJ.library_folders(self.root), ["Ambient"])
        self.assertEqual([(n, f) for n, _p, f in PJ.all_library_looks(self.root)], [("Fog", "Ambient"), ("Neon", "")])

    def test_new_playlist_default_name(self):
        ext = PJ.PROJECT_EXT
        self.assertEqual(PJ.next_numbered(self.root, "Playlist", ext), "Playlist 1")
        for n in ("Playlist 1", "Playlist 3"):
            open(os.path.join(self.root, n + ext), "w").close()
        self.assertEqual(PJ.next_numbered(self.root, "Playlist", ext), "Playlist 2")

    def test_make_folder_numbers_a_taken_name(self):
        PJ.make_folder(self.root, "Gig")
        self.assertEqual(os.path.basename(PJ.make_folder(self.root, "Gig")), "Gig (2)")

    def test_rename_changes_file_and_name_inside(self):
        p = write_look(self.root, "Neon", thumb="abc")
        q = PJ.rename_look(p, "Neon Rain")
        self.assertFalse(os.path.exists(p))
        self.assertEqual(os.path.basename(q), "Neon Rain" + EXT)
        self.assertEqual(name_inside(q), "Neon Rain")
        with open(q, encoding="utf8") as fh:
            self.assertEqual(json.load(fh)["thumb"], "abc")   # everything else kept

    def test_rename_refuses_a_taken_name(self):
        p = write_look(self.root, "Neon")
        write_look(self.root, "Fog")
        with self.assertRaises(ValueError):
            PJ.rename_look(p, "Fog")
        self.assertTrue(os.path.exists(p))

    def test_rename_to_same_name_is_nothing(self):
        p = write_look(self.root, "Neon")
        self.assertEqual(PJ.rename_look(p, "Neon"), p)

    def test_duplicate(self):
        p = write_look(self.root, "Neon")
        q = PJ.duplicate_look(p)
        self.assertTrue(os.path.exists(p))
        self.assertEqual(name_inside(q), "Neon (2)")

    def test_move_into_folder_and_back(self):
        p = write_look(self.root, "Neon")
        q = PJ.move_look(p, self.root, "Ambient")
        self.assertFalse(os.path.exists(p))
        self.assertEqual(os.path.dirname(q), os.path.join(self.root, "Ambient"))
        write_look(self.root, "Neon")   # a look with the same name is already back home
        r = PJ.move_look(q, self.root, "")
        self.assertEqual(name_inside(r), "Neon (2)")

    def test_rename_folder(self):
        PJ.make_folder(self.root, "Gig")
        write_look(os.path.join(self.root, "Gig"), "Neon")
        self.assertEqual(PJ.rename_folder(self.root, "Gig", "Saturday gig"), "Saturday gig")
        self.assertEqual([(n, f) for n, _p, f in PJ.all_library_looks(self.root)], [("Neon", "Saturday gig")])
        PJ.make_folder(self.root, "Ambient")
        with self.assertRaises(ValueError):
            PJ.rename_folder(self.root, "Ambient", "Saturday gig")

    def test_remove_folder_keeps_its_looks(self):
        write_look(self.root, "Neon")
        PJ.make_folder(self.root, "Gig")
        write_look(os.path.join(self.root, "Gig"), "Neon")
        write_look(os.path.join(self.root, "Gig"), "Fog")
        self.assertEqual(PJ.remove_folder(self.root, "Gig"), 2)
        self.assertEqual(PJ.library_folders(self.root), [])
        self.assertEqual([n for n, _p in PJ.library_looks(self.root)], ["Fog", "Neon", "Neon (2)"])

    def test_bury_moves_to_recently_deleted(self):
        p = write_look(self.root, "Neon")
        dead = os.path.join(self.tmp.name, "deleted")
        q = PJ.bury_look(p, dead, "2026-11-30 07-40-00")
        self.assertFalse(os.path.exists(p))
        with open(q, encoding="utf8") as fh:
            data = json.load(fh)
        self.assertEqual((data["name"], data["deleted"]), ("Neon", "2026-11-30 07-40-00"))

    def test_app_delete_library_look_is_restorable(self):
        import app as L
        dead = os.path.join(self.tmp.name, "deleted")
        p = write_look(self.root, "Neon")
        a = mock.Mock(LOOK_EXT=L.App.LOOK_EXT)
        a.deleted_looks = lambda: L.App.deleted_looks(a)
        a.trim_deleted = lambda: L.App.trim_deleted(a)
        with mock.patch.object(L, "DELETED_DIR", dead):
            q = L.App.delete_library_look(a, p)
            listed = L.App.deleted_looks(a)
        self.assertEqual([(x[0], x[1]) for x in listed], [(q, "Neon")])


class AddToLibrary(unittest.TestCase):
    """A playlist look put into the library: new, into a folder, or updated where it already is."""
    def setUp(self):
        import app as L
        self.L = L
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "Looks")
        self.patch = mock.patch.object(L, "LIBRARY_DIR", self.root)
        self.patch.start()
        self.a = mock.Mock()
        self.a.look_package = lambda n: dict(name=n, look={"effects": []}, meta={})

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def add(self, name, folder=None):
        return self.L.App.add_to_library(self.a, name, folder)

    def test_new_look_lands_at_the_top(self):
        p = self.add("Neon")
        self.assertEqual(os.path.dirname(p), self.root)
        self.assertTrue(self.L.App.in_library(self.a, "neon"))

    def test_into_a_folder(self):
        p = self.add("Neon", "Gig")
        self.assertEqual(os.path.dirname(p), os.path.join(self.root, "Gig"))

    def test_update_stays_in_its_folder(self):
        self.add("Neon", "Gig")
        p = self.add("Neon")   # a later Save look of the same name
        self.assertEqual(os.path.dirname(p), os.path.join(self.root, "Gig"))
        self.assertEqual([n for n, _p, _f in PJ.all_library_looks(self.root)], ["Neon"])   # no second copy


if __name__ == "__main__":
    unittest.main()
