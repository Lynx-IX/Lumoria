"""Listening to Airloom, the live looper: what each loop, sample, group, input and instrument is doing, so a slider
can follow one loop instead of the whole mix.

Airloom (Settings > Sync > Send to visuals) sends small JSON packets over UDP to 127.0.0.1:9123, about 30 a second:
the tempo, the beat, and for every source its level (0..1), a hit counter and whether it's playing. Numbers, not
audio. The format is in Airloom's docs/visuals-feed.md. A {"bye": true} packet means it stopped; so does about a
second of silence.

A background thread reads the socket and keeps only the newest packet, so the render loop never waits on it.
Once a frame, update() turns that packet into per-source levels (fast attack, ~150 ms release) and hit pulses (the
hit counter went up). A source that isn't there - Airloom closed, or that loop deleted - settles to rest (0).

Slider keys: "air:level:<id>" follows a source's level, "air:hits:<id>" pulses on each of its hits.
"""
import json
import math
import socket
import threading
import time

HOST, PORT = "127.0.0.1", 9123
VERSION = 1          # the feed format this understands; newer packets are ignored
TIMEOUT = 1.0        # seconds of silence that count as "Airloom gone"
ATTACK = 0.005       # level smoothing, seconds (time constants)
RELEASE = 0.15
HOLD = 0.05          # a hit's target stays at 1 this long (as audio.HOLD)
FADE = 0.22          # a hit's meter-style level fades with this time constant (as audio.FADE)
PREFIX = "air:"
KINDS = [("loop", "Loops"), ("sample", "Samples"), ("group", "Groups"), ("livegroup", "Live groups"),
         ("input", "Inputs"), ("instrument", "Instruments"), ("master", "Master")]
KIND_NAMES = dict(KINDS)


def parse_packet(data):
    """A packet's bytes -> a clean dict (bpm, beat, bpb, running, seq, bye, sources: [dict(id, name, group, kind,
    level, hits, on)]), or None if it isn't an Airloom feed packet this version understands."""
    try:
        p = json.loads(data.decode("utf8") if isinstance(data, (bytes, bytearray)) else data)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(p, dict) or p.get("app") != "Airloom":
        return None
    v = p.get("v", 1)
    if not isinstance(v, (int, float)) or v > VERSION:
        return None

    def num(x, d, lo=-1e9, hi=1e9):
        if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x):
            return d
        return min(hi, max(lo, float(x)))

    def text(x, d=""):
        return x[:200] if isinstance(x, str) else d

    seq = p.get("seq")
    out = dict(seq=int(seq) if isinstance(seq, (int, float)) and not isinstance(seq, bool) else None,
               bye=bool(p.get("bye")), bpm=num(p.get("bpm"), 120.0, 20.0, 999.0),
               beat=num(p.get("beat"), 0.0), bpb=int(num(p.get("beatsPerBar"), 4, 1, 32)),
               running=bool(p.get("running")), sources=[])
    seen = set()
    for s in p.get("sources") or [] if isinstance(p.get("sources"), list) else []:
        if not isinstance(s, dict):
            continue
        sid = text(s.get("id"))
        if not sid or sid in seen:
            continue
        seen.add(sid)
        hits = s.get("hits")
        out["sources"].append(dict(
            id=sid, name=text(s.get("name")) or sid, group=text(s.get("group")), kind=text(s.get("kind"), "loop"),
            level=num(s.get("level"), 0.0, 0.0, 4.0),
            hits=int(hits) if isinstance(hits, (int, float)) and not isinstance(hits, bool) and math.isfinite(hits)
            else 0, on=bool(s.get("on", True))))
    return out


def key_for(sid, mode="level"):
    return f"{PREFIX}{'hits' if mode == 'hits' else 'level'}:{sid}"


def split_key(key):
    """"air:level:ch:4f1c" -> ("level", "ch:4f1c"); None for anything else."""
    if not isinstance(key, str) or not key.startswith(PREFIX):
        return None
    mode, _, sid = key[len(PREFIX):].partition(":")
    return (mode, sid) if mode in ("level", "hits") and sid else None


def is_key(key):
    return split_key(key) is not None


class Track:
    """One source's smoothed level and hit pulse, as LumaTRX's own audio levels: target (right now; hits: 1 for a
    moment) and level (smoothed; hits fade out)."""
    __slots__ = ("raw", "level", "hits", "hit_t", "hit_level", "seen")

    def __init__(self):
        self.raw = self.level = self.hit_level = 0.0
        self.hits = None        # the last hit counter seen (None until the first packet)
        self.hit_t = -1e9
        self.seen = False       # in the newest packet


class Receiver:
    """Airloom's feed, read on a background thread. Call update(now) once a frame, then source(key)."""

    def __init__(self, port=PORT, host=HOST, start=True, clock=time.monotonic):
        self.host, self.port, self.clock = host, port, clock
        self.error = None            # e.g. the port is taken: shown in the status, LumaTRX carries on
        self.sources = []            # the newest packet's sources (dicts), in Airloom's order
        self.names = {}              # id -> name, for every source seen this session (and from looks)
        self.bpm, self.beat_at, self.bpb, self.running = 120.0, 0.0, 4, False
        self.tracks = {}             # id -> Track
        self._lock = threading.Lock()
        self._newest = None          # (packet, time received), swapped in by the thread
        self._last_seq = None
        self._got_t = None           # when the newest packet arrived
        self._bye = False
        self._t = None
        self._alive = False
        self._sock = None
        self._stop = threading.Event()
        self._thread = None
        if start:
            self.start()

    # --- the socket, on its own thread
    def start(self):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.bind((self.host, self.port))
            sock.settimeout(0.25)   # the thread wakes up now and then to see if it should stop
        except OSError as e:
            self.error = (f"Can't listen for Airloom on port {self.port} (another program has it?)"
                          if getattr(e, "winerror", None) == 10048 or getattr(e, "errno", None) in (98, 10048)
                          else f"Can't listen for Airloom: {e}")
            return False
        self._sock = sock
        self._thread = threading.Thread(target=self._run, name="airloom", daemon=True)
        self._thread.start()
        return True

    def _run(self):
        while not self._stop.is_set():
            try:
                data = self._sock.recv(65536)
            except socket.timeout:
                continue
            except OSError:   # Windows reports an earlier send's ICMP "unreachable" here: harmless, keep going
                if self._stop.is_set():
                    break
                time.sleep(0.01)
                continue
            self.feed(data, self.clock())

    def close(self):
        self._stop.set()
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
        if self._thread:
            self._thread.join(timeout=1.0)
        self._sock = self._thread = None

    def feed(self, data, now):
        """One datagram (also how the tests drive it). Keeps it if it's newer than the last."""
        p = parse_packet(data)
        if p is None:
            return False
        with self._lock:
            seq, last = p["seq"], self._last_seq
            fresh = self._got_t is None or now - self._got_t > TIMEOUT or self._bye
            # late or repeated packets are dropped; a big jump back is Airloom restarting (or the counter wrapping)
            if not p["bye"] and not fresh and seq is not None and last is not None and last - 1000 < seq <= last:
                return False
            if p["bye"]:
                self._bye = True
                self._newest = None
                self._last_seq = None
                return True
            self._bye = False
            self._last_seq = seq
            self._newest = (p, now)
            self._got_t = now
        return True

    # --- once a frame, on the render thread
    @property
    def connected(self):
        """Whether Airloom was sending as of the last update() (so it always agrees with sources)."""
        return self._alive

    def update(self, now=None):
        now = self.clock() if now is None else now
        dt = 1 / 60 if self._t is None else min(max(now - self._t, 0.0), 0.1)
        self._t = now
        with self._lock:
            newest = self._newest
            got_t = self._got_t
        alive = self._alive = newest is not None and got_t is not None and now - got_t <= TIMEOUT
        if alive:
            p, _ = newest
            self.sources = p["sources"]
            self.bpm, self.bpb, self.running = p["bpm"], p["bpb"], p["running"]
            self.beat_at = (p["beat"], got_t)
        else:
            self.sources, self.running = [], False
        for t in self.tracks.values():
            t.seen = False
        for s in self.sources:
            self.names[s["id"]] = s["name"]
            tr = self.tracks.get(s["id"])
            if tr is None:
                tr = self.tracks[s["id"]] = Track()
            tr.seen = True
            tr.raw = min(1.0, s["level"])
            if tr.hits is not None and s["hits"] > tr.hits:   # the counter went up: a hit (lost packets lose none)
                tr.hit_t = now
                tr.hit_level = 1.0
            tr.hits = s["hits"]   # a counter that went down is a restarted Airloom: just the new count
        up, down = 1 - math.exp(-dt / ATTACK), 1 - math.exp(-dt / RELEASE)
        fade = math.exp(-dt / FADE)
        for sid, tr in self.tracks.items():
            if not tr.seen:   # gone: settle to rest; a fresh start counts its hits from the next packet
                tr.raw, tr.hits = 0.0, None
            if tr.hit_t != now:
                tr.hit_level *= fade
            tr.level += (tr.raw - tr.level) * (up if tr.raw > tr.level else down)

    def beat(self, now=None):
        """Airloom's beat count (fractional), run on between packets at its tempo."""
        if not isinstance(self.beat_at, tuple):
            return 0.0
        b, at = self.beat_at
        now = self._t if now is None else now
        if self.running and now is not None:
            b += min(max(now - at, 0.0), TIMEOUT) * self.bpm / 60.0
        return b

    def beat_phase(self, now=None):
        return self.beat(now) % 1.0

    def bar_phase(self, now=None):
        return (self.beat(now) % self.bpb) / self.bpb

    def source(self, key):
        """(target, level) for an "air:..." key, like AudioAnalyzer.source. (0, 0) for a source that isn't there."""
        k = split_key(key)
        tr = self.tracks.get(k[1]) if k else None
        if tr is None:
            return 0.0, 0.0
        if k[0] == "hits":
            return (1.0 if (self._t or 0.0) - tr.hit_t < HOLD else 0.0), tr.hit_level
        return tr.raw, tr.level

    def name_of(self, key, fallback=None):
        k = split_key(key)
        if not k:
            return fallback or ""
        name = self.names.get(k[1]) or fallback or k[1]
        return f"{name} ({'hits' if k[0] == 'hits' else 'level'})"

    def is_here(self, key):
        k = split_key(key)
        return bool(k) and self.connected and any(s["id"] == k[1] for s in self.sources)

    def grouped(self):
        """The current sources for a menu: [(heading, [source, ...])], channels under their Airloom group, then
        groups, inputs, instruments and the master."""
        sections, order = {}, []

        def put(head, s):
            if head not in sections:
                sections[head] = []
                order.append(head)
            sections[head].append(s)

        chans = [s for s in self.sources if s["kind"] in ("loop", "sample")]
        for s in chans:
            put(s["group"] or "Loops and samples", s)
        for kind, head in KINDS[2:]:
            for s in self.sources:
                if s["kind"] == kind:
                    put(head, s)
        for s in self.sources:   # a kind this version doesn't know
            if s["kind"] not in KIND_NAMES:
                put("Other", s)
        return [(h, sections[h]) for h in order]

    def menu(self):
        """grouped() for the Listens to menu, where a heading named after one of Airloom's groups IS that group (so
        the whole group can be followed right where its loops are listed), and such a group isn't listed again
        under Groups. [(heading, the group's source or None, [sources])]."""
        groups = {s["name"]: s for s in self.sources if s["kind"] in ("group", "livegroup")}
        rows, used = [], set()
        for head, srcs in self.grouped():
            g = groups.get(head) if head not in KIND_NAMES.values() and head != "Loops and samples" else None
            if g and g["id"] not in used:
                used.add(g["id"])
            else:
                g = None
            rows.append((head, g, srcs))
        rows = [(h, g, [s for s in srcs if s["id"] not in used]) for h, g, srcs in rows]
        return [(h, g, srcs) for h, g, srcs in rows if g or srcs]

    def status(self):
        if self.error:
            return self.error
        if self.connected:
            n = len(self.sources)
            return f"Airloom connected - {n} source{'' if n == 1 else 's'}"
        return "Airloom not running"
