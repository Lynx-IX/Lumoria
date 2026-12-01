"""Airloom's visuals feed: packets parsed safely, hits found from the counter, levels smoothed, a quiet Airloom
counted as gone, and the real socket (on a spare port) read without ever holding up the caller."""
import json
import socket
import time
import unittest

import tests  # noqa: F401
import airloom
from lookcheck import clean_look


def packet(seq, sources, **kw):
    p = dict(app="Airloom", v=1, seq=seq, bpm=120.0, beat=8.0, beatsPerBar=4, running=True, sources=sources)
    p.update(kw)
    return json.dumps(p).encode("utf8")


def src(sid, level=0.0, hits=0, name=None, group="", kind="loop", on=True):
    return dict(id=sid, name=name or sid, group=group, kind=kind, level=level, hits=hits, on=on)


class FakeClock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def receiver():
    clock = FakeClock()
    return airloom.Receiver(start=False, clock=clock), clock


def run(r, clock, secs, fps=60):
    """Step the frame loop for secs."""
    for _ in range(round(secs * fps)):
        clock.t += 1 / fps
        r.update()


class TestParse(unittest.TestCase):
    def test_good_packet(self):
        p = airloom.parse_packet(packet(7, [src("ch:1", 0.4, 3, "Kick loop", "Drums"),
                                            src("master", 0.6, 9, "Master", kind="master")], beatsPerBar=6))
        self.assertEqual(p["seq"], 7)
        self.assertEqual(p["bpb"], 6)
        self.assertTrue(p["running"])
        self.assertEqual([s["id"] for s in p["sources"]], ["ch:1", "master"])
        self.assertEqual(p["sources"][0]["name"], "Kick loop")
        self.assertEqual(p["sources"][0]["group"], "Drums")
        self.assertAlmostEqual(p["sources"][0]["level"], 0.4)
        self.assertEqual(p["sources"][0]["hits"], 3)

    def test_rejects_what_isnt_the_feed(self):
        for bad in (b"", b"not json", b"\xff\xfe", b"[1,2]", json.dumps(dict(app="Other", v=1)).encode(),
                    json.dumps(dict(app="Airloom", v=2, sources=[])).encode()):
            self.assertIsNone(airloom.parse_packet(bad), bad)

    def test_bye(self):
        self.assertTrue(airloom.parse_packet(b'{"app":"Airloom","v":1,"bye":true}')["bye"])

    def test_broken_sources_are_cleaned(self):
        p = airloom.parse_packet(packet(1, [
            "junk", src("ch:1", level=float("nan") if False else 9.0), dict(name="no id"),
            src("ch:1", 0.2),                                       # duplicate id: the first wins
            dict(id="ch:2", level="loud", hits="many", on=1, kind=5),
        ], bpm="fast", beat=None, beatsPerBar=0))
        self.assertEqual([s["id"] for s in p["sources"]], ["ch:1", "ch:2"])
        self.assertEqual(p["sources"][0]["level"], 4.0)            # clipped
        self.assertEqual(p["sources"][1]["level"], 0.0)
        self.assertEqual(p["sources"][1]["hits"], 0)
        self.assertEqual(p["sources"][1]["kind"], "loop")
        self.assertEqual(p["sources"][1]["name"], "ch:2")          # no name: the id
        self.assertEqual(p["bpm"], 120.0)
        self.assertEqual(p["bpb"], 1)
        p = airloom.parse_packet(b'{"app":"Airloom","v":1,"sources":"nope"}')
        self.assertEqual(p["sources"], [])

    def test_keys(self):
        self.assertEqual(airloom.key_for("ch:4f1c"), "air:level:ch:4f1c")
        self.assertEqual(airloom.split_key("air:hits:ch:4f1c"), ("hits", "ch:4f1c"))
        for bad in (None, 3, "bass", "air:", "air:level:", "air:loud:ch:1"):
            self.assertFalse(airloom.is_key(bad), bad)


class TestHits(unittest.TestCase):
    def test_counter_going_up_is_a_hit(self):
        r, clock = receiver()
        key = airloom.key_for("ch:1", "hits")
        r.feed(packet(1, [src("ch:1", hits=5)]), clock())
        run(r, clock, 0.1)
        self.assertEqual(r.source(key)[0], 0.0)    # the first packet only sets where the count starts
        self.assertLess(r.source(key)[1], 0.01)
        r.feed(packet(2, [src("ch:1", hits=6)]), clock())
        run(r, clock, 1 / 60)
        target, level = r.source(key)
        self.assertEqual(target, 1.0)
        self.assertAlmostEqual(level, 1.0)
        run(r, clock, 0.1)                         # held briefly, then fades
        self.assertEqual(r.source(key)[0], 0.0)
        self.assertLess(r.source(key)[1], 0.7)
        run(r, clock, 1.0)
        self.assertLess(r.source(key)[1], 0.02)

    def test_lost_packets_still_count_and_the_same_count_doesnt(self):
        r, clock = receiver()
        key = airloom.key_for("ch:1", "hits")
        r.feed(packet(1, [src("ch:1", hits=5)]), clock())
        run(r, clock, 0.05)
        r.feed(packet(9, [src("ch:1", hits=8)]), clock())   # packets 2-8 never arrived
        run(r, clock, 1 / 60)
        self.assertEqual(r.source(key)[0], 1.0)
        run(r, clock, 0.5)
        r.feed(packet(10, [src("ch:1", hits=8)]), clock())
        run(r, clock, 1 / 60)
        self.assertEqual(r.source(key)[0], 0.0)

    def test_counter_going_down_is_a_restart_not_a_hit(self):
        r, clock = receiver()
        key = airloom.key_for("ch:1", "hits")
        r.feed(packet(1, [src("ch:1", hits=50)]), clock())
        run(r, clock, 0.1)
        r.feed(packet(2, [src("ch:1", hits=0)]), clock())
        run(r, clock, 1 / 60)
        self.assertEqual(r.source(key)[0], 0.0)
        r.feed(packet(3, [src("ch:1", hits=1)]), clock())
        run(r, clock, 1 / 60)
        self.assertEqual(r.source(key)[0], 1.0)

    def test_only_that_source(self):
        r, clock = receiver()
        r.feed(packet(1, [src("ch:1", hits=0), src("ch:2", hits=0)]), clock())
        run(r, clock, 0.05)
        r.feed(packet(2, [src("ch:1", hits=1), src("ch:2", hits=0)]), clock())
        run(r, clock, 1 / 60)
        self.assertEqual(r.source(airloom.key_for("ch:1", "hits"))[0], 1.0)
        self.assertEqual(r.source(airloom.key_for("ch:2", "hits"))[0], 0.0)


class TestSmoothing(unittest.TestCase):
    def test_fast_attack_slow_release(self):
        r, clock = receiver()
        key = airloom.key_for("ch:1")
        r.feed(packet(1, [src("ch:1", 0.8)]), clock())
        run(r, clock, 1 / 60)                     # one frame: almost all the way up
        self.assertGreater(r.source(key)[1], 0.75)
        self.assertEqual(r.source(key)[0], 0.8)
        run(r, clock, 0.1)
        r.feed(packet(2, [src("ch:1", 0.0)]), clock())
        run(r, clock, 0.15)                       # one release time constant: about 1/e of the way left
        self.assertAlmostEqual(r.source(key)[1], 0.8 * 0.368, delta=0.04)
        run(r, clock, 0.6)
        self.assertLess(r.source(key)[1], 0.02)

    def test_levels_above_one_are_capped(self):
        r, clock = receiver()
        r.feed(packet(1, [src("ch:1", 1.6)]), clock())
        run(r, clock, 0.2)
        self.assertLessEqual(r.source(airloom.key_for("ch:1"))[1], 1.0)

    def test_frame_rate_doesnt_change_the_release(self):
        out = []
        for fps in (30, 144):
            r, clock = receiver()
            r.feed(packet(1, [src("ch:1", 1.0)]), clock())
            run(r, clock, 0.2, fps)
            r.feed(packet(2, [src("ch:1", 0.0)]), clock())
            run(r, clock, 0.3, fps)
            out.append(r.source(airloom.key_for("ch:1"))[1])
        self.assertAlmostEqual(out[0], out[1], delta=0.01)

    def test_unknown_source_is_at_rest(self):
        r, clock = receiver()
        run(r, clock, 0.1)
        self.assertEqual(r.source("air:level:ch:nope"), (0.0, 0.0))
        self.assertEqual(r.source("bass"), (0.0, 0.0))


class TestTimeout(unittest.TestCase):
    def test_silence_means_gone_and_sliders_rest(self):
        r, clock = receiver()
        key = airloom.key_for("ch:1")
        self.assertFalse(r.connected)
        self.assertEqual(r.status(), "Airloom not running")
        for i in range(30):                       # half a second of feed at 60 packets a second... at 60 fps
            r.feed(packet(i, [src("ch:1", 0.9), src("ch:2", 0.1)]), clock())
            run(r, clock, 1 / 60)
        self.assertTrue(r.connected)
        self.assertEqual(r.status(), "Airloom connected - 2 sources")
        run(r, clock, 0.9)                        # still within the second
        self.assertTrue(r.connected)
        self.assertGreater(r.source(key)[1], 0.8)
        run(r, clock, 0.2)
        self.assertFalse(r.connected)
        self.assertEqual(r.sources, [])
        self.assertEqual(r.status(), "Airloom not running")
        run(r, clock, 1.0)
        self.assertLess(r.source(key)[1], 0.01)
        self.assertEqual(r.names["ch:1"], "ch:1")  # its name is remembered for the menus

    def test_bye_is_gone_at_once_and_a_restart_is_picked_up(self):
        r, clock = receiver()
        r.feed(packet(500, [src("ch:1", 0.5, hits=40)]), clock())
        run(r, clock, 0.05)
        self.assertTrue(r.connected)
        r.feed(b'{"app":"Airloom","v":1,"bye":true}', clock())
        run(r, clock, 1 / 60)
        self.assertFalse(r.connected)
        # Airloom opens again: its packets count from the start, its hit counter too
        r.feed(packet(0, [src("ch:1", 0.5, hits=0)]), clock())
        run(r, clock, 1 / 60)
        self.assertTrue(r.connected)
        self.assertEqual(r.source(airloom.key_for("ch:1", "hits"))[0], 0.0)

    def test_late_packets_are_dropped(self):
        r, clock = receiver()
        self.assertTrue(r.feed(packet(10, [src("ch:1", 0.5)]), clock()))
        self.assertFalse(r.feed(packet(9, [src("ch:1", 0.0)]), clock()))
        self.assertFalse(r.feed(packet(10, [src("ch:1", 0.0)]), clock()))
        self.assertTrue(r.feed(packet(11, [src("ch:1", 0.6)]), clock()))
        self.assertTrue(r.feed(packet(5000, [src("ch:1", 0.6)]), clock()))
        self.assertTrue(r.feed(packet(0, [src("ch:1", 0.6)]), clock()))   # far back: restarted, or wrapped

    def test_beat_runs_on_between_packets(self):
        r, clock = receiver()
        r.feed(packet(1, [], beat=37.5, bpm=120.0, beatsPerBar=4), clock())
        run(r, clock, 0.25)                       # half a beat at 120 BPM
        self.assertAlmostEqual(r.beat(), 38.0, delta=0.02)
        self.assertAlmostEqual(r.bar_phase(), 2.0 / 4, delta=0.01)
        r.feed(packet(2, [], beat=40.0, running=False), clock())
        run(r, clock, 0.25)
        self.assertAlmostEqual(r.beat(), 40.0)    # stopped: it doesn't run on


class TestMenu(unittest.TestCase):
    def test_grouped_by_group_then_kind(self):
        r, clock = receiver()
        r.feed(packet(1, [src("ch:1", name="Kick", group="Drums"), src("ch:2", name="Pad", group="Keys"),
                          src("ch:3", name="Hat", group="Drums", kind="sample"),
                          src("grp:1", name="Drums", kind="group"), src("in:1", name="Mic", kind="input"),
                          src("master", name="Master", kind="master"), src("x:1", name="New", kind="future")]),
               clock())
        run(r, clock, 1 / 60)
        got = [(h, [s["name"] for s in ss]) for h, ss in r.grouped()]
        self.assertEqual(got, [("Drums", ["Kick", "Hat"]), ("Keys", ["Pad"]), ("Groups", ["Drums"]),
                               ("Inputs", ["Mic"]), ("Master", ["Master"]), ("Other", ["New"])])
        self.assertEqual(r.name_of("air:hits:ch:1"), "Kick (hits)")
        self.assertEqual(r.name_of("air:level:ch:9", "Old loop"), "Old loop (level)")
        self.assertTrue(r.is_here("air:level:ch:1"))
        self.assertFalse(r.is_here("air:level:ch:9"))

    def test_group_headings_are_the_groups(self):
        """A heading named after an Airloom group is that group (clickable), and isn't listed again under Groups."""
        r, clock = receiver()
        r.feed(packet(1, [src("ch:1", name="Kick", group="Drums"), src("ch:2", name="Pad", group="Keys"),
                          src("grp:1", name="Drums", kind="group"), src("grp:2", name="Empty", kind="group"),
                          src("in:1", name="Mic", kind="input")]), clock())
        run(r, clock, 1 / 60)
        got = [(h, g and g["id"], [s["name"] for s in ss]) for h, g, ss in r.menu()]
        self.assertEqual(got, [("Drums", "grp:1", ["Kick"]),   # the heading is the Drums group
                               ("Keys", None, ["Pad"]),          # no Keys group sent: just a heading
                               ("Groups", None, ["Empty"]),      # Drums isn't listed twice
                               ("Inputs", None, ["Mic"])])

    def test_choice_survives_a_saved_look(self):
        look = dict(version=2, effects=[dict(id="glow", on=True, amt=0.5, listen="air:hits:grp:9",
                                             listen_name="Drums",
                                             autos={"amt": dict(shape=7, band=0, air="air:level:ch:4f1c",
                                                                air_name="Kick loop")})])
        e = clean_look(json.loads(json.dumps(look)))["effects"][0]
        self.assertEqual(e["autos"]["amt"]["air"], "air:level:ch:4f1c")
        self.assertEqual(e["autos"]["amt"]["air_name"], "Kick loop")
        self.assertEqual(e["listen"], "air:hits:grp:9")
        self.assertEqual(e["listen_name"], "Drums")


class TestSocket(unittest.TestCase):
    def free_port(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        return port

    def test_real_packets_arrive_and_update_never_waits(self):
        port = self.free_port()
        r = airloom.Receiver(port=port)
        try:
            self.assertIsNone(r.error)
            t0 = time.perf_counter()
            for _ in range(100):                  # nothing sent yet: each frame returns at once
                r.update()
            self.assertLess(time.perf_counter() - t0, 0.05)
            out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            for i in range(5):
                out.sendto(packet(i, [src("ch:1", 0.7, name="Bass loop")]), ("127.0.0.1", port))
            out.close()
            deadline = time.monotonic() + 2.0
            while not r.connected and time.monotonic() < deadline:
                time.sleep(0.01)
                r.update()
            self.assertTrue(r.connected)
            self.assertEqual(r.sources[0]["name"], "Bass loop")
        finally:
            r.close()

    def test_port_taken_is_reported_not_fatal(self):
        port = self.free_port()
        a = airloom.Receiver(port=port)
        b = airloom.Receiver(port=port)
        try:
            self.assertIsNone(a.error)
            self.assertIsNotNone(b.error)
            self.assertIn(str(port), b.status())
            b.update()                            # still usable: just never connected
            self.assertFalse(b.connected)
            self.assertEqual(b.source("air:level:ch:1"), (0.0, 0.0))
        finally:
            a.close()
            b.close()


if __name__ == "__main__":
    unittest.main()
