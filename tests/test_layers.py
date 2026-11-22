"""Sources as layers: a look can start from black, Source 1 can be placed like Sources 2-4 (its option index is 3,
after the older ones), the layers that place sources are found in order for the combined mask, and the Background
effect lands after them."""
import types
import unittest

import tests  # noqa: F401
import app
import lookcheck
from app import SRC1, Group, Pipeline


def media(letter, source, on=True, mix=1.0):
    return types.SimpleNamespace(id=f"media_{letter}", opts=[source, 1, 0], on=on, mix=mix, removing=False)


def effect(fid, first=False, mix=1.0):
    return types.SimpleNamespace(id=fid, opts=[0], on=True, mix=mix, removing=False, place_first=first)


class FakePipe(Pipeline):
    def __init__(self, order=None):   # no GPU: only the chain-structure methods are used
        self.order = order or []


class StartFrom(unittest.TestCase):
    def test_a_black_start_is_kept_in_a_look(self):
        out = lookcheck.clean_look(dict(version=2, effects=[], start="black"))
        self.assertEqual(out.get("start"), "black")

    def test_anything_else_starts_from_source_1(self):
        for start in ("source1", "white", 3, None):
            self.assertNotIn("start", lookcheck.clean_look(dict(version=2, effects=[], start=start)))

    def test_a_group_can_start_from_source_1(self):
        out = lookcheck.clean_look(dict(version=2, effects=[dict(group=True, name="g", source=SRC1, children=[])]))
        self.assertEqual(out["effects"][0]["source"], SRC1)


class Layers(unittest.TestCase):
    def test_source_1_comes_after_the_older_choices(self):
        """Looks saved before Source 1 could be a layer keep Sources 2-4 at 0-2."""
        import effects
        spec = next(s for s in effects.EFFECTS if s["id"] == "media_a")
        self.assertEqual(spec["options"][0][1], ["Source 2", "Source 3", "Source 4", "Source 1"])
        self.assertEqual(SRC1, 3)

    def test_placed_layers_in_chain_order(self):
        g = Group("from source 3")
        g.source, g.mix = 1, 1.0
        inner = Group("picture so far")
        inner.mix = 1.0
        inner.children = [media("c", SRC1)]
        hidden = Group("source group")   # a Media Layer inside a source group lands on that source, not the frame
        hidden.source, hidden.mix = 0, 1.0
        hidden.children = [media("b", 2)]
        p = FakePipe([media("a", SRC1), effect("glow"), g, inner, hidden, media("b", 0, mix=0.0)])
        got = [(app.source_index(x), getattr(x, "id", "")) for x in p.placed_layers()]
        self.assertEqual(got, [(SRC1, "media_a"), (1, g.id), (SRC1, "media_c"), (0, hidden.id)])

    def test_background_goes_after_the_layers(self):
        layer_a, layer_b, glow = media("a", SRC1), media("b", 0), effect("glow")
        bg = effect("cutout", first=True)
        fake = types.SimpleNamespace(pipe=FakePipe([layer_a, layer_b, glow]))
        app.App.add_effect(fake, bg)
        self.assertEqual(fake.pipe.order, [layer_a, layer_b, bg, glow])

    def test_background_still_goes_first_without_layers(self):
        glow, bg = effect("glow"), effect("cutout", first=True)
        fake = types.SimpleNamespace(pipe=FakePipe([glow]))
        app.App.add_effect(fake, bg)
        self.assertEqual(fake.pipe.order, [bg, glow])


if __name__ == "__main__":
    unittest.main()
