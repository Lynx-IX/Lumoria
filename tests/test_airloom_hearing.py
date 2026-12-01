"""What an effect's own built-in reactions hear when Airloom is involved: a slider that follows an Airloom source
doesn't open the effect up to the whole mix, and an effect listening to an Airloom source hears only that one."""
import types
import unittest

import tests  # noqa: F401
import app as L


def effect(mod=0, listen=None, autos=None):
    return types.SimpleNamespace(always_hears=False, mod=mod, listen=listen, autos=autos or {})


MIX = dict(bands=(0.9, 0.8, 0.7), hits=(1.0, 1.0, 1.0, 1.0), slow=(0.6, 0.5, 0.4, 0.5), width=0.3,
           swell=(0.2, 0.2, 0.2, 0.2), music=(0.5, 0.5, 0.5, 0.5), count=12.0, since=0.1, len=0.5)


class Hears(unittest.TestCase):
    def hears(self, f):
        return L.Effect.hears(f)

    def test_slider_on_airloom_does_not_switch_on_the_mix(self):
        f = effect(autos={"p0": dict(shape=7, air="air:level:ch:pad")})
        self.assertFalse(self.hears(f))

    def test_slider_on_the_mix_still_does(self):
        self.assertTrue(self.hears(effect(autos={"p0": dict(shape=7, band=0)})))
        self.assertTrue(self.hears(effect(autos={"p0": dict(shape=7, air="air:level:ch:pad"),
                                                 "p1": dict(shape=7, band=4)})))

    def test_music_switch_on_still_hears(self):
        self.assertTrue(self.hears(effect(mod=L.MOD_AUDIO)))


class BeatFor(unittest.TestCase):
    def pipe(self, air):
        p = types.SimpleNamespace(beat=MIX, air_of=lambda f: air)
        p.beat_for = lambda f: L.Pipeline.beat_for(p, f)
        return p

    def test_effect_listening_to_airloom_hears_only_that_source(self):
        p = self.pipe((0.4, 0.0))
        b = p.beat_for(effect(mod=L.MOD_AUDIO, listen="air:level:ch:pad"))
        self.assertEqual(b["bands"], (0.4, 0.4, 0.4))
        self.assertEqual(b["hits"], (0.0, 0.0, 0.0, 0.0))   # the drums' hits don't get through
        self.assertEqual(b["count"], MIX["count"])           # the tempo clock still does

    def test_mix_effects_unchanged(self):
        p = self.pipe(None)
        self.assertIs(p.beat_for(effect(mod=L.MOD_AUDIO)), MIX)
        p2 = self.pipe((0.4, 0.0))
        self.assertIs(p2.beat_for(effect(mod=0, listen="air:level:ch:pad")), MIX)   # music switch off: as before


if __name__ == "__main__":
    unittest.main()
