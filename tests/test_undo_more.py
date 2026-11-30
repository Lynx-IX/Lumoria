"""Undo covers more than the effects: what the look starts from, the sources (and their AI mask) and the playlist's
order - and puts back only what changed, so undoing an effect tweak never reopens a camera. Deleted looks wait in
Recently deleted and come back with Restore; only the newest are kept."""
import json
import os
import tempfile
import types
import unittest
from unittest import mock

import tests  # noqa: F401
import app as L


def fake_app(playlist=()):
    a = types.SimpleNamespace(playlist=list(playlist), look_meta={}, flashed=[], applied=[], chosen=[])
    a.pipe = types.SimpleNamespace(start_black=False, order=[])
    a.source_desc = {"kind": "camera", "name": "Cam"}
    a.extra_desc = [{"kind": "none"}, {"kind": "screen", "index": 1}, {"kind": "none"}]
    a.flash = lambda text, secs=2: a.flashed.append(text)
    a.save_playlist = lambda: None
    a.item_to_dict = lambda f: f
    a.source_of = lambda t: L.App.source_of(a, t)
    a.source = None
    a.extra = [None] * 3

    def apply_look(data):
        a.applied.append(data)
        a.pipe.start_black = data.get("start") == "black"
    a.apply_look = apply_look

    def choose_source(target, desc):
        a.chosen.append((target, desc))
        if target == "main":
            a.source_desc = desc
        else:
            a.extra_desc[target] = desc
    a.choose_source = choose_source
    return a


class Undo(unittest.TestCase):
    def test_start_from_and_mask_and_order_are_in_the_snapshot(self):
        a = fake_app(["A", "B"])
        before = L.App.chain_state(a)
        a.pipe.start_black = True
        a.extra_desc[1] = {**a.extra_desc[1], "mask": "subject"}
        a.playlist = ["B", "A"]
        self.assertNotEqual(L.App.chain_state(a), before)
        L.App.apply_undo_state(a, before)
        self.assertFalse(a.pipe.start_black)
        self.assertEqual(a.extra_desc[1].get("mask"), None)
        self.assertEqual(a.playlist, ["A", "B"])

    def test_unchanged_sources_are_not_reopened(self):
        a = fake_app()
        state = L.App.chain_state(a)
        L.App.apply_undo_state(a, state)
        self.assertEqual(a.chosen, [], "nothing reopened when the sources didn't change")
        a.source_desc = {"kind": "test"}
        L.App.apply_undo_state(a, state)
        self.assertEqual(a.chosen, [("main", {"kind": "camera", "name": "Cam"})])

    def test_a_deleted_look_is_not_brought_back_by_undoing_the_order(self):
        a = fake_app(["A", "B", "C"])
        state = L.App.chain_state(a)
        a.playlist = ["C", "A"]          # B deleted, order changed
        L.App.apply_undo_state(a, state)
        self.assertEqual(a.playlist, ["A", "C"])

    def test_old_chain_only_snapshots_still_work(self):
        a = fake_app()
        L.App.apply_undo_state(a, json.dumps([{"id": "glow"}]))
        self.assertEqual(a.applied[-1]["effects"], [{"id": "glow"}])


class RecentlyDeleted(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.presets = os.path.join(self.tmp.name, "presets")
        os.makedirs(self.presets)
        self.patches = [mock.patch.object(L, "PRESET_DIR", self.presets),
                        mock.patch.object(L, "DELETED_DIR", os.path.join(self.tmp.name, "deleted"))]
        for p in self.patches:
            p.start()
        self.a = fake_app()
        a = self.a
        a.LOOK_EXT = L.App.LOOK_EXT
        a.current_preset = None
        a.thumb_path = lambda n: os.path.join(self.presets, n + ".png")
        a.meta = lambda n: L.App.meta(a, n)
        a.look_package = lambda n: L.App.look_package(a, n)
        a.deleted_looks = lambda: L.App.deleted_looks(a)
        a.keep_deleted = lambda n: L.App.keep_deleted(a, n)
        a.trim_deleted = lambda: L.App.trim_deleted(a)
        a.add_packages = lambda looks: L.App.add_packages(a, looks)
        a.import_looks = lambda path: L.App.import_looks(a, path)
        a.check_project = lambda: None

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def save(self, name):
        with open(os.path.join(self.presets, name + ".json"), "w") as fh:
            json.dump(dict(version=2, effects=[dict(id="glow", on=True, amt=0.5)]), fh)
        self.a.playlist.append(name)

    def test_delete_then_restore(self):
        self.save("Party")
        L.App.delete_preset(self.a, "Party")
        self.assertEqual(self.a.playlist, [])
        found = L.App.deleted_looks(self.a)
        self.assertEqual([n for _p, n, _w in found], ["Party"])
        self.assertEqual(L.App.restore_deleted(self.a, found[0][0]), "Party")
        self.assertEqual(self.a.playlist, ["Party"])
        self.assertEqual(L.App.deleted_looks(self.a), [], "restored: it's gone from Recently deleted")

    def test_only_the_newest_are_kept(self):
        with mock.patch.object(L, "DELETED_KEEP", 3):
            for i in range(5):
                self.save(f"L{i}")
                with mock.patch.object(L.time, "strftime", lambda fmt, i=i: f"2026-11-30 10-00-0{i}"):
                    L.App.delete_preset(self.a, f"L{i}")
        names = [n for _p, n, _w in L.App.deleted_looks(self.a)]
        self.assertEqual(names, ["L4", "L3", "L2"])


if __name__ == "__main__":
    unittest.main()
