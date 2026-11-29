"""Every effect has its own name and id: two effects called the same (once both "Warp Tunnel") look like one
in the library and clash in the interface (Dear ImGui's "conflicting ID" warning)."""
import unittest
from collections import Counter

import tests  # noqa: F401
import effects


class EffectNames(unittest.TestCase):
    def test_names_are_unique(self):
        repeats = [n for n, k in Counter(s["name"] for s in effects.EFFECTS).items() if k > 1]
        self.assertEqual(repeats, [])

    def test_ids_are_unique(self):
        repeats = [i for i, k in Counter(s["id"] for s in effects.EFFECTS).items() if k > 1]
        self.assertEqual(repeats, [])


if __name__ == "__main__":
    unittest.main()
