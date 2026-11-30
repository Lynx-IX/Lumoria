"""LumaTRX's own memory for the readout and tester notes: graphics memory counts only this process's instances,
RAM is read from Windows, and the text reads well (MB below a gigabyte, GB above)."""
import types
import unittest

import tests  # noqa: F401
import sysload
import ui


class Memory(unittest.TestCase):
    def test_only_our_graphics_memory_counts(self):
        mb = 1024 * 1024
        items = [("pid_42_luid_0x1_phys_0", 900 * mb), ("pid_42_luid_0x2_phys_0", 100 * mb),
                 ("pid_7_luid_0x1_phys_0", 5000 * mb), ("pid_420_luid_0x1_phys_0", 77 * mb)]
        self.assertEqual(sysload.vram_of(items, 42), 1000)

    def test_ram_is_read(self):
        ram = sysload.own_ram_mb()
        self.assertIsNotNone(ram)
        self.assertGreater(ram, 1)

    def test_text(self):
        saved = ui.S.load
        try:
            ui.S.load = types.SimpleNamespace(ram_mb=785.4, vram_mb=1946.0)
            self.assertEqual(ui.memory_text(), "785 MB of RAM, 1.9 GB of graphics memory")
            ui.S.load = types.SimpleNamespace(ram_mb=2100.0, vram_mb=None)
            self.assertEqual(ui.memory_text(), "2.1 GB of RAM")
            ui.S.load = None
            self.assertIsNone(ui.memory_text())
        finally:
            ui.S.load = saved


if __name__ == "__main__":
    unittest.main()
