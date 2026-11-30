"""Groups of looks that are gone hand their full-size pictures back (the slow video-memory climb in long runs)."""
import os
import sys
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as L  # noqa: E402


class FakeTarget:
    def __init__(self):
        self.released = False

    def release(self):
        self.released = True


def group(children=()):
    g = L.Group("g")
    g.children = list(children)
    g.ping, g.src = [FakeTarget(), FakeTarget()], FakeTarget()
    return g


class GroupSweep(unittest.TestCase):
    def pipe(self, order, outgoing=None, live=()):
        p = types.SimpleNamespace(order=order, outgoing=outgoing, live_groups=set(live))
        p.sweep = lambda: L.Pipeline.sweep_groups(p)
        return p

    def test_old_look_groups_are_released(self):
        old, new = group(), group()
        p = self.pipe([new], live=[old, new])
        held = old.ping + [old.src]
        p.sweep()
        self.assertTrue(all(t.released for t in held))
        self.assertEqual((old.ping, old.src), ([], None))
        self.assertFalse(new.src.released)
        self.assertEqual(p.live_groups, {new})

    def test_fading_out_and_nested_groups_are_kept(self):
        inner = group()
        outer = group([inner])
        fading = group()
        p = self.pipe([outer], outgoing=dict(order=[fading]), live=[outer, inner, fading])
        p.sweep()
        self.assertFalse(any(t.released for g in (outer, inner, fading) for t in g.ping + [g.src]))
        self.assertEqual(len(p.live_groups), 3)


class CopyRelease(unittest.TestCase):
    def test_dropped_copy_hands_back_its_chosen_layer(self):
        acc = FakeTarget()
        f = types.SimpleNamespace(prog=FakeTarget(), vao=FakeTarget(), state_passes=[], state=[], points=None,
                                  mesh=None, acc=acc)
        L.Effect.release(f)
        self.assertTrue(acc.released)
        self.assertIsNone(f.acc)


if __name__ == "__main__":
    unittest.main()
