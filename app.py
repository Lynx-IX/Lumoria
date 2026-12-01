"""LumaTRX Visual FX Engine: real-time GPU video effects for OBS and friends.

Control window (preview + settings) and a clean "LumaTRX Output" window for OBS Window Capture.
Can also publish to the OBS Virtual Camera for Discord / Zoom / etc.
"""
import sys

if __name__ == "__main__" and "--record-worker" in sys.argv:   # LumaTRX.exe as the recording helper (recorder.py)
    import recorder
    recorder.worker_main(sys.argv[sys.argv.index("--record-worker") + 1])
    raise SystemExit

import base64
import ctypes
import json
import math
import os
import queue
import random
import shutil
import subprocess
import threading
import time

import cv2
import glfw  # import before imgui_bundle so we use the standard glfw
import moderngl
import numpy as np
import OpenGL
OpenGL.ERROR_CHECKING = False  # else PyOpenGL raises on any stale GL error; we log them instead
import OpenGL.GL as GL
from imgui_bundle import imgui
from imgui_bundle import portable_file_dialogs as pfd
from imgui_bundle.python_backends.glfw_backend import GlfwRenderer

import effects as E
import ui
import airloom
import audio as A
from audio import AudioAnalyzer, list_inputs
import feedback as FB
import projects as PJ
import opener
from shared import (AUTO_OFF, AUTO_PLAYLIST, AUTO_RANDOM, DATA, FROZEN, HERE, LOOK_MORPH, MOD_AUDIO, MOD_OFF, MOD_WAVE,
                    RESOLUTIONS, TRANSITIONS, VERSION, save_json, save_text)
from lookcheck import clean_look, clean_meta, clean_thumb
from segment import MODELS as SEG_MODELS, QUALITY as SEG_QUALITY, Segmenter


def mask_kind(desc):
    """A source's AI mask setting: "person" (the default), "subject" (whatever the picture is about: a pet, an
    object...) or None (Off). Kept in the source's description as "mask"."""
    m = desc.get("mask")
    return None if m == "off" else ("subject" if m == "subject" else "person")


def new_segmenter(kind):
    seg = Segmenter(os.path.join(HERE, "models", SEG_MODELS[kind]), kind)
    seg.start()
    return seg
import midi
import recorder
import sources
import tempo
import timeline
from sources import (CameraSource, VideoFileSource, describe, list_cameras, list_screens, list_windows,
                     open_source)

PRESET_DIR = os.path.join(DATA, "presets")
PLAYLIST_FILE = os.path.join(PRESET_DIR, "_playlist.json")
# the looks library and project files: Documents\LumaTRX for the installed app, else inside the data folder
LIBRARY_DIR, PROJECTS_DIR = PJ.folders(DATA, FROZEN and "--selftest" not in sys.argv)
MIDI_FILE = os.path.join(DATA, "midi_map.json")   # MIDI mappings (global, not per look)
MIDI_OUT_FILE = os.path.join(DATA, "midi_out.json")   # which MIDI outputs get button lights (see midi_feedback)
DELETED_DIR = os.path.join(DATA, "Recently deleted")   # deleted looks wait here (Restore brings one back)
INBOX = os.path.join(DATA, "open-inbox")   # files a second start hands to the running LumaTRX (opener.py)
DELETED_KEEP = 50                                    # how many are kept (the oldest go first)
RUNNING_FILE = os.path.join(DATA, ".running")   # exists while LumaTRX runs (see App.unclean)
VCAM_FPS = 60
DEFAULT_COLOURS = [(1.0, 0.16, 0.6), (0.55, 0.2, 1.0), (0.0, 0.9, 1.0)]   # starting "Custom" palette


def set_u(prog, name, value):
    if name in prog:
        prog[name].value = value


# ---------------------------------------------------------------- GPU pipeline

class Target:
    def __init__(self, ctx, w, h, dtype="f1", clear_alpha=1.0):
        self.tex = ctx.texture((w, h), 4, dtype=dtype)
        self.tex.repeat_x = self.tex.repeat_y = False
        self.fbo = ctx.framebuffer(color_attachments=[self.tex])
        self.fbo.clear(0, 0, 0, clear_alpha)

    def release(self):
        self.fbo.release()
        self.tex.release()


def state_dims(k, w, h):
    """A state buffer's size: a multiple of the output, or a fixed (w, h) in pixels (a few values kept between
    frames, like a camera's position)."""
    return (int(k[0]), int(k[1])) if isinstance(k, (tuple, list)) else (w * k, h * k)


def glide_target(f, dt, secs):
    """Move an item's Apply-to weights (everywhere, subject, background) toward its current choice over
    about secs, so switching All / Subject / Background crossfades. Returns them for u_tw."""
    goal = target_weights(0 if getattr(f, "needs_mask", False) else f.target)
    k = 1.0 if secs <= 0 else 1.0 - np.exp(-4.0 * dt / secs)
    f.tw = [g if abs(g - w) < 1e-3 else w + (g - w) * k for w, g in zip(f.tw, goal)]
    return tuple(f.tw)


def target_weights(target):
    return [1.0 if i == target else 0.0 for i in range(3)]


def ease(x):
    return x * x * (3 - 2 * x)


class Effect:
    def __init__(self, ctx, spec, copy_no=1):
        # copy_no > 1: an extra copy made with Duplicate, with its own settings ("edges#2", "Neon Edges 2")
        self.spec, self.kind, self.copy_no = spec, spec["id"], copy_no
        self.id = spec["id"] if copy_no == 1 else f"{spec['id']}#{copy_no}"
        self.name = spec["name"] if copy_no == 1 else f"{spec['name']} {copy_no}"
        self.cat = spec.get("cat", "Other")
        self.amt, self.on = spec["amt"], False
        self.expanded = False        # settings card open in the UI
        self.removing = False        # fading out, then leaves the chain
        self.xf_keep = False         # in both looks of a running look crossfade (not ramped by Grow)
        self.keep_out = False        # left out of Trails' "Final output" feedback, with everything after it
        self.autos = {}              # automation: setting key ("amt", "p2"...) -> its LFO (see App.automate)
        self.morph = None            # (from, to, start time, seconds) while a Morph transition slides it
        self.mod = MOD_AUDIO if spec.get("react") else MOD_OFF
        # Audio and 3D effects choose what the music does in their own settings, so they always hear it; any
        # other effect hears it only when its music switch is on (or a slider of it follows the sound)
        self.always_hears = spec.get("cat") in ("Audio", "3D")
        # what an Audio-driven effect follows: None = the main "React to" setting, else an audio.SOURCES key;
        # rng = its frequency range (Hz) for "range"; resp = None (the main smoothing) or [attack, release] in s
        self.listen, self.rng, self.resp = None, [80.0, 250.0], None
        self.listen_name = None      # an Airloom source's name, for when Airloom isn't open ("air:..." listen keys)
        self.follow, self.follow_t = 0.0, None   # its own smoothed level, when resp is set
        self.char, self.mresp = spec.get("char", 0), 0.5   # Music character (0 Reactive, 1 Swell, 2 Flow, 3 Rhythmic), response time 0..1
        self.live = 0.0
        self.mix = 0.0               # 0..1 fade position, eases toward on/off
        self.opacity = 1.0           # how much of the effect shows over its input
        self.blend = 0               # index into effects.BLEND_MODES
        self.has_centre = spec.get("center", False)
        self.centre = [0.5, 0.5]     # image coords, (0,0) = top-left
        self.amt_smooth = self.amt   # glides toward amt so preset changes don't jump
        # dropdown options, passed to the shader as u_opt0, u_opt1, ...
        self.options = spec.get("options", [])
        self.opts = [default for _label, _choices, default in self.options]
        # extra sliders, passed as u_p0, u_p1, ...: (label, default, min, max, format)
        self.params = [(p[0], p[1], p[2] if len(p) > 2 else 0.0, p[3] if len(p) > 3 else 1.0,
                        p[4] if len(p) > 4 else "%.2f") for p in spec.get("params", [])]
        self.pvals = [p[1] for p in self.params]
        self.amt_label = spec.get("amt_label", "")
        # animated effects run on their own clock so Speed can slow, freeze or reverse them
        self.has_speed = spec.get("speed", False)
        self.pick = False            # "Affects: Chosen": works only on what the chosen effects above it contributed
        self.chosen = []             # their keys (effect id, or "g:" + a group's name)
        self.xform = spec.get("xform", False) or spec.get("xform3d", False)   # shared Scale / Rotate about the Centre (see effects.xform_code; 3D effects place their scene instead)
        self.xs, self.xr = 1.0, 0.0
        self.music = spec.get("music", False)   # shows the Music character controls even before audio is on
        self.speed, self.clock = 1.0, 0.0
        # wrap the effect so it can be faded against its input (u_mix)
        body = E.xform_code(spec["code"]) if spec.get("xform") else spec["code"]
        code = body.replace("void main()", "void fx_main()", 1) + E.BLEND_WRAPPER
        self.prog = ctx.program(vertex_shader=E.VERT, fragment_shader=E.HEAD + code)
        self.vao = ctx.vertex_array(self.prog, [])
        # effects with memory: each "state" pass updates its own float buffer every frame and can
        # read the others as u_s0, u_s1 (earlier passes already updated this frame)
        self.state_passes = []
        for state_code in spec.get("state", []):
            prog = ctx.program(vertex_shader=E.VERT, fragment_shader=E.HEAD + state_code)
            self.state_passes.append((prog, ctx.vertex_array(prog, [])))
        # per pass: (size multiple of the output, texture type); default same size, half-float
        self.state_size = spec.get("state_size", [(1, "f2")] * len(self.state_passes))
        self.state, self.parity = [], 0
        for prog in [self.prog] + [p for p, _ in self.state_passes]:
            for name, unit in (("u_tex", 0), ("u_prev", 1), ("u_clean", 2), ("u_mask", 3),
                               ("u_s0", 4), ("u_s1", 5), ("u_m0", 6), ("u_m1", 7), ("u_m2", 8),
                               ("u_audiotex", 9), ("u_plate", 11), ("u_cut", 12)):
                set_u(prog, name, unit)
        # the effect's own colours for the "Custom" palette (2 to effects.MAX_COLOURS)
        self.colours = [list(c) for c in DEFAULT_COLOURS]
        # person mask: some effects always need it; any effect can target subject/background with it
        self.needs_mask = spec.get("mask", False)
        self.mask_when = spec.get("mask_when")   # (option index, choices) that use the mask, e.g. person outline
        # point particles: real particles kept in a small float texture (one texel each), moved by an update
        # pass, then drawn as glowing points over the effect's picture (see effects.PARTICLES)
        self.points = None
        if "points" in spec:
            pts = spec["points"]
            n = pts["n"]
            upd = ctx.program(vertex_shader=E.VERT, fragment_shader=E.HEAD + pts["update"])
            drw = ctx.program(vertex_shader=pts["vert"], fragment_shader=E.HEAD + pts["frag"])
            self.points = dict(n=n, update=(upd, ctx.vertex_array(upd, [])), draw=(drw, ctx.vertex_array(drw, [])),
                               pos=[Target(ctx, n, n, "f4", 0.0) for _ in range(2)], cur=0)
            for prog in (upd, drw):
                for name, unit in (("u_tex", 0), ("u_prev", 1), ("u_clean", 2), ("u_mask", 3), ("u_s0", 4),
                                   ("u_s1", 5), ("u_audiotex", 9), ("u_pos", 10)):
                    set_u(prog, name, unit)
        # 3D: thousands of copies of one small shape (instancing), drawn with depth into the shared scene, which
        # the effect's own pass then reads as u_scene (see effects3d.py)
        self.mesh = None
        if "mesh" in spec:
            m = spec["mesh"]
            vbo = ctx.buffer(E.geometry_3d(m["shape"]).tobytes())
            prog = ctx.program(vertex_shader=E.MESH_VHEAD + m["vert"], fragment_shader=E.HEAD + m["frag"])
            # a shader that never uses the normal has it optimised away: skip those bytes instead
            layout = (vbo, "3f 3f", "in_pos", "in_nrm") if "in_nrm" in prog else (vbo, "3f 12x", "in_pos")
            vao = ctx.vertex_array(prog, [layout])
            for name, unit in (("u_tex", 0), ("u_prev", 1), ("u_clean", 2), ("u_mask", 3), ("u_s0", 4),
                               ("u_s1", 5), ("u_m0", 6), ("u_m1", 7), ("u_m2", 8), ("u_audiotex", 9),
                               ("u_plate", 11)):
                set_u(prog, name, unit)
            self.mesh = dict(prog=prog, vao=vao, vbo=vbo, verts=vbo.size // 24, count=m["count"],
                             add=m.get("blend") == "add", fog=E.FOG_3D.get(spec["id"], 0.2))
            set_u(self.prog, "u_scene", 13)
        self.target = 0              # 0 everything, 1 subject only, 2 background only
        self.tw = [1.0, 0.0, 0.0]    # the same as gliding weights, see glide_target
        self.place_first = spec.get("first", False)

    def release(self):
        """Free the GPU side of an extra copy that's no longer used."""
        objs = [self.prog, self.vao] + [o for pv in self.state_passes for o in pv]
        objs += [t for pair in self.state for t in pair]
        if self.points:
            objs += [o for k in ("update", "draw") for o in self.points[k]] + self.points["pos"]
        if self.mesh:
            objs += [self.mesh["prog"], self.mesh["vao"], self.mesh["vbo"]]
        if getattr(self, "acc", None) is not None:   # its "Affects: Chosen" layer (full-size: the long-run leak)
            objs.append(self.acc)
            self.acc = None
        for o in objs:
            o.release()

    def copy_settings(self, f):
        """Take over another effect's settings (for Duplicate)."""
        self.amt = self.amt_smooth = f.amt
        self.mod, self.opacity, self.blend, self.speed = f.mod, f.opacity, f.blend, f.speed
        self.centre, self.opts, self.pvals = list(f.centre), list(f.opts), list(f.pvals)
        self.colours = [list(c) for c in f.colours]
        self.target, self.tw, self.expanded, self.keep_out = f.target, list(f.tw), f.expanded, f.keep_out
        self.autos = copy_autos(f.autos)
        self.listen, self.rng, self.resp = f.listen, list(f.rng), list(f.resp) if f.resp else None
        self.listen_name = f.listen_name
        self.char, self.mresp = f.char, f.mresp
        self.xs, self.xr = f.xs, f.xr
        self.pick, self.chosen = f.pick, list(f.chosen)

    def char_resp(self):
        """[attack, release] seconds an audio-following setting uses when it has none of its own: set by this
        effect's Music character and Response time. None = the main Smoothness."""
        r = 0.4 * 6.25 ** self.mresp   # 0.4x .. 2.5x, the middle is about 1x
        base = {1: (0.35, 1.8), 2: (0.8, 2.6), 3: (0.0, 0.14)}.get(self.char)
        if base is None:
            return None if abs(self.mresp - 0.5) < 0.01 else [0.03 * r, 0.14 * r]
        return [base[0] * r, base[1] * r]

    def hears(self):
        """Whether the music reaches this effect at all (off: its shader hears silence). A slider that follows an
        Airloom source doesn't count: it follows that source, and the effect's own built-in reactions (kick
        pulses and the like) must not start hearing the whole mix because of it."""
        return self.always_hears or self.mod == MOD_AUDIO or any(
            a.get("shape") == 7 and not airloom.is_key(a.get("air")) for a in self.autos.values())

    def apply_uniforms(self, prog, size, dt, level, beat):
        set_u(prog, "u_res", size)
        set_u(prog, "u_time", self.clock)
        set_u(prog, "u_dt", dt)
        set_u(prog, "u_speed", self.speed)
        set_u(prog, "u_amt", self.live)
        set_u(prog, "u_audio", level)
        set_u(prog, "u_centre", tuple(self.centre))
        for i, v in enumerate(self.opts):
            set_u(prog, f"u_opt{i}", v)
        for i, v in enumerate(self.pvals):
            set_u(prog, f"u_p{i}", v)
        cols = [tuple(c) for c in self.colours][:E.MAX_COLOURS]
        set_u(prog, "u_cols", cols + [cols[-1]] * (E.MAX_COLOURS - len(cols)))   # the array is always full
        set_u(prog, "u_ncols", len(cols))
        if self.hears():
            set_u(prog, "u_mute", 0.0)
            set_u(prog, "u_bands", beat["bands"])
            set_u(prog, "u_hits", beat["hits"])
            set_u(prog, "u_slow", beat["slow"])
            set_u(prog, "u_width", beat["width"])
            set_u(prog, "u_swell", beat["swell"])
            set_u(prog, "u_music", beat["music"])
        else:   # not listening: silence (the tempo clock, which can be tapped or set by hand, still runs)
            set_u(prog, "u_mute", 1.0)
            set_u(prog, "u_audio", 0.0)
            set_u(prog, "u_bands", (0.0, 0.0, 0.0))
            set_u(prog, "u_hits", (0.0, 0.0, 0.0, 0.0))
            set_u(prog, "u_slow", (0.0, 0.0, 0.0, 0.5))
            set_u(prog, "u_width", 0.0)
            set_u(prog, "u_swell", (0.0, 0.0, 0.0, 0.0))
            set_u(prog, "u_music", (0.0, 0.0, 0.0, 0.0))
        set_u(prog, "u_char", self.char)
        set_u(prog, "u_xf", (self.xs, math.radians(self.xr)))
        set_u(prog, "u_beats", beat["count"])
        set_u(prog, "u_since", beat["since"])
        set_u(prog, "u_beatlen", beat["len"])


class SourceMask:
    """The AI person mask for one of Sources 2-4 (for source groups and Media Layers set to Person only): the raw
    mask from its own segmenter, refined and stabilised against that source's own picture (stretched to the frame,
    `frame`) like the main camera's, plus a small copy of the picture for the segmenter (read back a frame later
    so the GPU never stalls)."""

    def __init__(self, ctx, size, small_size):
        self.raw = ctx.texture((32, 32), 1, bytes(32 * 32))
        self.refs = [Target(ctx, *size) for _ in range(2)]
        self.frame = Target(ctx, *size)
        self.i, self.fresh, self.tex = 0, True, None
        self.small = Target(ctx, *small_size)
        self.pbo, self.full, self.ready = [ctx.buffer(reserve=small_size[0] * small_size[1] * 3) for _ in range(2)], \
            [False, False], None
        self.active = False   # wanted this frame (the App decides)

    def upload(self, mask):
        h, w = mask.shape
        if self.raw.size != (w, h):
            ctx = self.raw.ctx
            self.raw.release()
            self.raw = ctx.texture((w, h), 1, alignment=1)
        self.raw.write(np.ascontiguousarray(mask), alignment=1)

    def release(self):
        for o in [self.raw, self.small, self.frame] + self.refs + self.pbo:
            o.release()


SRC1 = 3   # a layer's source index for Source 1 (0-2 are Sources 2-4; 3 came last so older looks keep their choice)


class Group:
    """A layer: runs its own effects on a copy of the picture, then blends the result back
    (with opacity, blend mode, apply-to and fades, like a single effect). With `source` set (0-2 = Source 2-4)
    it starts from that video alone instead, so its effects touch nothing else, and places the result in the
    picture like a Media Layer (size, fit, position, rotation, rounded corners, border)."""
    _next = 1

    def __init__(self, name=None):
        self.uid = 10000 + Group._next          # effects use their library index as uid
        self.id = f"group{Group._next}"
        self.name = name or f"Group {Group._next}"
        Group._next += 1
        self.children = []
        self.on, self.mix, self.removing, self.expanded = True, 0.0, False, True
        self.keep_out = False
        self.opacity, self.blend, self.target = 1.0, 0, 0
        self.tw = [1.0, 0.0, 0.0]
        self.amt = self.amt_smooth = self.live = 1.0
        self.mod, self.needs_mask = MOD_OFF, False
        self.ping = []                           # its own ping-pong buffers, made by Pipeline
        self.src = None                          # the source copied to frame size (source groups)
        self.source = -1                         # -1: the picture so far; 0-2: Source 2-4, 3: Source 1, on its own
        self.cutout = False                      # source groups: place only the person (that source's AI mask)
        self.size, self.centre, self.fit = 0.6, [0.5, 0.5], 1
        self.rotate, self.rounded, self.border = 0.0, 0.0, 0.0


def source_index(layer):
    """The source a placed layer shows: a source group's source, or a Media Layer's Source option."""
    return layer.source if isinstance(layer, Group) else layer.opts[0]


def walk(items):
    """Every effect and group in a chain, depth first."""
    for it in items:
        yield it
        if isinstance(it, Group):
            yield from walk(it.children)


class Pipeline:
    _next_uid = 5000   # extra copies' uids (originals use their library index)

    def __init__(self, ctx):
        self.ctx = ctx
        self.src_prog = ctx.program(vertex_shader=E.VERT, fragment_shader=E.HEAD + E.SOURCE)
        self.copy_prog = ctx.program(vertex_shader=E.VERT, fragment_shader=E.HEAD + E.COPY)
        self.src_vao = ctx.vertex_array(self.src_prog, [])
        set_u(self.src_prog, "u_from", 4)
        set_u(self.src_prog, "u_xf", 1.0)
        self.src_from, self.src_fade = None, None   # Make main: the old main's last picture, and (start, secs, style)
        self.copy_vao = ctx.vertex_array(self.copy_prog, [])
        # a group's finished picture (unit 4) blended over its input with the usual blend wrapper
        self.group_prog = ctx.program(vertex_shader=E.VERT, fragment_shader=E.HEAD
                                      + "void fx_main(){ o = texture(u_s0, v_uv); }" + E.BLEND_WRAPPER)
        for name, unit in (("u_tex", 0), ("u_mask", 3), ("u_s0", 4)):
            set_u(self.group_prog, name, unit)
        self.group_vao = ctx.vertex_array(self.group_prog, [])
        self.place_prog = ctx.program(vertex_shader=E.VERT, fragment_shader=E.HEAD + E.GROUP_PLACE + E.BLEND_WRAPPER)
        for name, unit in (("u_tex", 0), ("u_mask", 3), ("u_s0", 4)):
            set_u(self.place_prog, name, unit)
        self.place_vao = ctx.vertex_array(self.place_prog, [])
        set_u(self.place_prog, "u_cut", 12)
        # "Affects: Chosen": what a chosen effect contributed (its output minus its input, signed) is gathered into
        # a half-float layer; the effect that picked it works on that layer alone; then the layer is swapped in.
        self.delta_prog = ctx.program(vertex_shader=E.VERT, fragment_shader=E.HEAD
                                      + "uniform float u_pos; void main(){ vec3 d = texture(u_tex, v_uv).rgb - texture(u_s0, v_uv).rgb;"
                                      " o = vec4(u_pos > .5 ? max(d, 0.) : d, 0.); }")
        self.enc_prog = ctx.program(vertex_shader=E.VERT, fragment_shader=E.HEAD
                                    + "void main(){ o = vec4(texture(u_tex, v_uv).rgb*.5 + .5, 1.); }")
        self.comb_prog = ctx.program(vertex_shader=E.VERT, fragment_shader=E.HEAD
                                     + "uniform sampler2D u_dw; void main(){ o = vec4(clamp(texture(u_tex, v_uv).rgb"
                                       " - texture(u_s0, v_uv).rgb + (texture(u_dw, v_uv).rgb - .5)*2., 0., 1.), 1.); }")
        for prog in (self.delta_prog, self.enc_prog, self.comb_prog):
            for name, unit in (("u_tex", 0), ("u_s0", 4), ("u_dw", 5)):
                set_u(prog, name, unit)
        self.delta_vao, self.enc_vao, self.comb_vao = (ctx.vertex_array(p, []) for p in
                                                       (self.delta_prog, self.enc_prog, self.comb_prog))
        self.lay = []   # shared scratch layers (encoded input, worked result)
        self.alpha_prog = ctx.program(vertex_shader=E.VERT, fragment_shader=E.HEAD + E.ALPHA_OUT)
        for name, unit in (("u_tex", 0), ("u_mask", 3)):
            set_u(self.alpha_prog, name, unit)
        self.alpha_vao = ctx.vertex_array(self.alpha_prog, [])
        self.dark_prog = ctx.program(vertex_shader=E.VERT, fragment_shader=E.HEAD
                                     + "uniform float u_k; void main(){ o = vec4(0., 0., 0., u_k); }")
        self.dark_vao = ctx.vertex_array(self.dark_prog, [])
        self.alpha_out = None              # (edge softness, matte middle) while an eraser makes the background transparent
        self.slot_masks = [None] * 3       # SourceMask per Source 2-4, made when a source group needs one
        self.main_mask = None              # the texture on unit 3: the mask as the picture stands (see place_mask)
        self.src1_mask = None              # Source 1's own refined mask (its Media Layers / groups cut out with it)
        self.mask_wanted = False           # something uses the mask this frame (the App decides)
        self.mask_place_prog = ctx.program(vertex_shader=E.VERT, fragment_shader=E.HEAD + E.MASK_PLACE)
        for name, unit in (("u_tex", 0), ("u_cut", 12)):
            set_u(self.mask_place_prog, name, unit)
        self.mask_place_vao = ctx.vertex_array(self.mask_place_prog, [])
        self.scene_masks = []
        self.full_mask = ctx.texture((1, 1), 1, bytes([255]))   # a source's mask switched off: all of it is "person"
        self.mask_off = False              # Source 1's AI mask is set to Off (Input card)
        self.blackout, self.black_level = False, 0.0   # Blackout: fading the output to black (0..1 how dark)
        self.BLACK_FADE = 0.4                              # seconds for the fade either way
        self.start_black = False           # the look starts from black, not Source 1 full frame (its sources are
        #                                    all placed with Media Layers / source groups)
        self.src1_live, self.src1_asp = 0.0, 16 / 9   # Source 1 as a layer source: has a picture; its aspect
        # two complete effect sets, so the outgoing look can keep running while the next one fades in
        # (extra copies made with Duplicate are appended to these, see new_copy)
        self.libs = [[Effect(ctx, s) for s in E.EFFECTS] for _ in range(2)]
        for lib in self.libs:
            for i, f in enumerate(lib):
                f.uid = i
        self.lib_i = 0
        self.order = []                                      # the chain: effects and groups, top to bottom
        self.outgoing = None   # the previous look while a look crossfade runs (see crossfade_to)
        self.mix_prog = ctx.program(vertex_shader=E.VERT, fragment_shader=E.HEAD + E.LOOK_MIX)
        set_u(self.mix_prog, "u_tex", 0)
        set_u(self.mix_prog, "u_s0", 4)
        self.mix_vao = ctx.vertex_array(self.mix_prog, [])
        self.ping_out = []
        self.src_tex = None
        self.ping, self.clean, self.out, self.size = [], None, None, None
        self.seg_small, self.mask_tex = None, None
        self.seg_pbo, self.seg_pbo_full = [], [False, False]   # see grab_small_async
        # extra sources (Source 2-4) for Media Layer effects; a black pixel stands in until one has a frame
        self.blank = ctx.texture((1, 1), 3, bytes(3))
        # AI mask refinement (full-res, edge-snapped, stabilised): a two-pass guided filter, see effects.GUIDED_A/B
        self.gf_progs = []
        for code in (E.GUIDED_A, E.GUIDED_B):
            prog = ctx.program(vertex_shader=E.VERT, fragment_shader=E.HEAD + code)
            for name, unit in (("u_tex", 0), ("u_clean", 2), ("u_s0", 4), ("u_s1", 5), ("u_plate", 11)):
                set_u(prog, name, unit)
            self.gf_progs.append((prog, ctx.vertex_array(prog, [])))
        self.gf_ab = None
        self.gf_rad, self.gf_eps = 0.0, 0.0012   # radius override (0 = from Edge refine), edge sensitivity
        self.mask_ref, self.ref_i, self.ref_fresh = [], 0, True
        self.mask_active, self.refine, self.stability = False, 0.9, 0.5
        # clean plate: the empty room, averaged over a second of frames. It sharpens the AI mask (anything
        # that changed near the person is the person) and lets the eraser make the person invisible.
        self.plate, self.plate_acc, self.plate_new, self.plate_left = None, [], [], 0
        self.plate_strength, self.plate_small = 0.7, None
        self.plate_prog = ctx.program(vertex_shader=E.VERT, fragment_shader=E.HEAD + E.PLATE_ACC)
        for name, unit in (("u_clean", 2), ("u_s0", 4)):
            set_u(self.plate_prog, name, unit)
        self.plate_vao = ctx.vertex_array(self.plate_prog, [])
        self.seg_long = 640          # segmenter input size (long side): the AI Mask quality
        self.media_tex, self.media_asp, self.media_live = [None] * 3, [16 / 9] * 3, [0.0] * 3
        # the texture units effects sample from: 0 input, 1 last output, 2 clean feed, 3 person mask,
        # 4-5 effect memory, 6-8 extra sources
        # audio for the shaders: a 128 x 2 float texture (row 0 spectrum, row 1 waveform) on unit 9, and
        # beat timing (bass, mid, high levels; beats counted; seconds since the last; seconds per beat)
        self.audio_tex = ctx.texture((128, 4), 1, dtype="f4")   # rows: spectrum, waveform, left, right
        self.beat = dict(bands=(0.0, 0.0, 0.0), hits=(0.0, 0.0, 0.0, 0.0), slow=(0.0, 0.0, 0.0, 0.5), width=0.0,
                         swell=(0.0, 0.0, 0.0, 0.0), music=(0.0, 0.0, 0.0, 0.0),
                         count=0.0, since=10.0, len=0.5)
        self.level_of = None   # (effect, t) -> its audio level, for effects that listen to their own source
        self.air_of = None     # effect -> (level, hit) of the Airloom source it listens to, or None (beat_for)
        self.transition, self.trans_time, self.wave_rate = 0, 1.0, 0.25
        self.trans_unit, self.trans_secs = 0, 1.0   # trans_time is in seconds / beats / bars; trans_secs = seconds
        self.override = None   # (style, seconds, until time) while a look with its own transition fades in
        self.resize(1280, 720)

    @property
    def effects(self):
        """The effect set the live chain uses (the library the UI shows)."""
        return self.libs[self.lib_i]

    def resize(self, w, h):
        for t in self.ping + self.ping_out + [t for t in (self.clean, self.out) if t]:   # seg_small: resize_seg
            t.release()
        self.ping = [Target(self.ctx, w, h) for _ in range(2)]
        self.ping_out = [Target(self.ctx, w, h) for _ in range(2)]   # for the outgoing look
        self.clean = Target(self.ctx, w, h)  # the untouched feed, available to every effect
        self.out = Target(self.ctx, w, h)
        if getattr(self, "black", None):
            self.black.release()
        self.black = Target(self.ctx, w, h)   # a look's starting picture when it starts from black
        self.black.fbo.clear(0.0, 0.0, 0.0, 1.0)
        # what feedback effects (u_prev) see of the last frame: the output, or, when an effect is marked
        # "keep out of trails", the picture just before it (written to one buffer while the other is read)
        for t in getattr(self, "fb", []):
            t.release()
        self.fb, self.fb_w, self.fb_ready = [Target(self.ctx, w, h) for _ in range(2)], 0, False
        self.size = (w, h)
        # small copy of the clean feed for the segmenter (~640 px on the long side, multiples of 32)
        self.resize_seg()
        for t in self.mask_ref + ([self.gf_ab] if self.gf_ab else []):
            t.release()
        self.mask_ref, self.ref_fresh = [Target(self.ctx, w, h) for _ in range(2)], True
        self.gf_ab = Target(self.ctx, w, h, "f2")
        if self.mask_tex is None:
            self.upload_mask(np.zeros((32, 32), np.uint8))
        self.clear_plate()   # a plate only fits the frame size it was captured at
        for i, sm in enumerate(getattr(self, "slot_masks", [])):   # per-source masks: remade at the new size
            if sm:
                sm.release()
                self.slot_masks[i] = None
        for f in self.libs[0] + self.libs[1]:  # memory buffers: half-float so slow fades don't stick at 8-bit
            for pair in f.state:
                for t in pair:
                    t.release()
            f.state = [[Target(self.ctx, *state_dims(k, w, h), dtype, 0.0) for _ in range(2)] for k, dtype in f.state_size]
        self.outgoing = None
        for g in walk(self.order):
            if isinstance(g, Group):
                self.alloc_group(g)

    def new_copy(self, lib, kind, copy_no=None):
        """Add an extra copy of effect `kind` to effect set `lib` (the next free number unless given)."""
        effects = self.libs[lib]
        taken = {f.copy_no for f in effects if f.kind == kind}
        copy_no = copy_no or next(n for n in range(2, 1000) if n not in taken)
        spec = next(f.spec for f in effects if f.kind == kind)
        f = Effect(self.ctx, spec, copy_no)
        Pipeline._next_uid += 1
        f.uid = Pipeline._next_uid
        w, h = self.size
        f.state = [[Target(self.ctx, *state_dims(k, w, h), dtype, 0.0) for _ in range(2)] for k, dtype in f.state_size]
        effects.append(f)
        return f

    def ensure_effects(self, lib, ids):
        """Make sure effect set `lib` has every effect a look names, creating copies like "edges#2"."""
        have = {f.id for f in self.libs[lib]}
        kinds = {f.kind for f in self.libs[lib]}
        for i in ids:
            kind, _, n = i.partition("#")
            if i not in have and kind in kinds and n.isdigit():
                self.new_copy(lib, kind, int(n))

    def drop_unused_copies(self, keep):
        """Free extra copies that are in neither chain (keep = items still in use)."""
        for lib in self.libs:
            for f in [f for f in lib if f.copy_no > 1 and f not in keep]:
                lib.remove(f)
                f.release()

    def alloc_group(self, g):
        for t in g.ping + ([g.src] if g.src else []):
            t.release()
        g.ping = [Target(self.ctx, *self.size) for _ in range(2)]
        g.src = Target(self.ctx, *self.size)
        if not hasattr(self, "live_groups"):
            self.live_groups = set()
        self.live_groups.add(g)

    def sweep_groups(self):
        """Hand back the pictures of groups that are in neither the running look nor the one fading out. Every
        look load builds its groups anew, so without this each one left three full-size pictures behind on the
        graphics card (the slow climb in long runs). A group that's used again just gets new ones."""
        live = getattr(self, "live_groups", None)
        if not live:
            return
        keep = {id(g) for g in walk(self.order)}
        if self.outgoing:
            keep |= {id(g) for g in walk(self.outgoing["order"])}
        for g in [g for g in live if id(g) not in keep]:
            for t in g.ping + ([g.src] if g.src else []):
                t.release()
            g.ping, g.src = [], None
            live.discard(g)

    # --- chain structure
    def container_of(self, item, items=None):
        """The list (top-level chain or a group's children) that holds item, or None."""
        items = self.order if items is None else items
        if item in items:
            return items
        for it in items:
            if isinstance(it, Group) and (found := self.container_of(item, it.children)) is not None:
                return found
        return None

    def find(self, uid):
        return next((it for it in walk(self.order) if it.uid == uid), None)

    def move_item(self, item, dest, index=None):
        """Move item into list dest (before index, or to the end). Refuses to put a group inside itself."""
        if isinstance(item, Group) and (dest is item.children or any(
                dest is g.children for g in walk(item.children) if isinstance(g, Group))):
            return
        src = self.container_of(item)
        if src is not None:
            if src is dest and index is not None and src.index(item) < index:
                index -= 1
            src.remove(item)
        dest.insert(len(dest) if index is None else index, item)

    def start_source_fade(self, t, secs, style):
        """Make main: hold the main picture as it is now (the clean feed), for the new main source to come in over -
        a dissolve, or growing from the middle (style 1), over secs. Cut (style 2): no fade."""
        if style == 2 or secs < 0.05 or self.clean is None:
            self.src_fade = None
            return
        if self.src_from is None or self.src_from.tex.size != self.size:
            if self.src_from is not None:
                self.src_from.release()
            self.src_from = Target(self.ctx, *self.size)
        self.src_from.fbo.use()
        self.clean.tex.use(0)
        set_u(self.copy_prog, "u_tex", 0)
        self.copy_vao.render(vertices=3)
        self.src_fade = (t, secs, style)

    def upload(self, frame):
        h, w = frame.shape[:2]
        if self.src_tex is None or self.src_tex.size != (w, h):
            if self.src_tex:
                self.src_tex.release()
            self.src_tex = self.ctx.texture((w, h), 3, alignment=1)
            self.src_tex.swizzle = "BGR1"  # OpenCV frames are BGR
            self.src_tex.repeat_x = self.src_tex.repeat_y = False
        self.src_tex.write(np.ascontiguousarray(frame), alignment=1)

    def upload_media(self, slot, frame):
        """New frame for an extra source (BGR, top row first); None clears the slot."""
        if frame is None:
            self.media_live[slot] = 0.0
            return
        h, w = frame.shape[:2]
        tex = self.media_tex[slot]
        if tex is None or tex.size != (w, h):
            if tex:
                tex.release()
            tex = self.media_tex[slot] = self.ctx.texture((w, h), 3, alignment=1)
            tex.swizzle = "BGR1"
            tex.repeat_x = tex.repeat_y = False
        tex.write(np.ascontiguousarray(frame), alignment=1)
        self.media_asp[slot], self.media_live[slot] = w / h, 1.0

    def upload_mask(self, mask):
        h, w = mask.shape
        if self.mask_tex is None or self.mask_tex.size != (w, h):
            if self.mask_tex:
                self.mask_tex.release()
            self.mask_tex = self.ctx.texture((w, h), 1, alignment=1)
            self.mask_tex.repeat_x = self.mask_tex.repeat_y = False
        self.mask_tex.write(np.ascontiguousarray(mask), alignment=1)

    PLATE_FRAMES = 30

    def capture_plate(self):
        """Start averaging the next PLATE_FRAMES clean frames into a new plate. A plate already captured stays
        in use (and in memory) until the new one is finished."""
        for t in self.plate_new:
            t.release()
        self.plate_new = [Target(self.ctx, *self.size, "f2") for _ in range(2)]
        self.plate_left = self.PLATE_FRAMES

    def clear_plate(self):
        for t in self.plate_acc + self.plate_new:
            t.release()
        self.plate, self.plate_acc, self.plate_new, self.plate_left, self.plate_small = None, [], [], 0, None

    def _plate_step(self):
        """One frame of plate capture (after the clean feed is drawn)."""
        n = self.PLATE_FRAMES - self.plate_left
        src, dst = self.plate_new[n % 2], self.plate_new[1 - n % 2]
        dst.fbo.use()
        src.tex.use(4)
        set_u(self.plate_prog, "u_k", 1.0 / (n + 1))
        self.plate_vao.render(vertices=3)
        self.plate_left -= 1
        if self.plate_left == 0:   # done: swap it in, then let the old plate go
            for t in self.plate_acc:
                t.release()
            self.plate_acc, self.plate_new, self.plate = self.plate_new, [], dst
            self.plate_small = self.grab_small(dst.tex).astype(np.int16)

    def plate_drift(self, mask):
        """How far the background has moved away from the plate (0 = same; ~0.1+ = camera moved or the
        lighting/exposure changed), judged on pixels the AI mask calls background."""
        cur = self.grab_small().astype(np.int16)
        h, w = cur.shape[:2]
        if self.plate_small.shape != cur.shape:   # AI Mask quality changed since the capture
            self.plate_small = cv2.resize(self.plate_small, (w, h))
        bg = cv2.resize(mask, (w, h)) < 40
        if bg.sum() < w * h * 0.1:
            return 0.0
        return float(np.median(np.abs(cur - self.plate_small).mean(axis=2)[bg])) / 255

    def resize_seg(self):
        """Small copy of the clean feed for the segmenter: seg_long px on the long side, multiples of 32."""
        if self.seg_small:
            self.seg_small.release()
        w, h = self.size
        k = self.seg_long / max(w, h)
        self.seg_small = Target(self.ctx, max(32, round(w * k / 32) * 32), max(32, round(h * k / 32) * 32))

    def refine_mask(self):
        """Low-res AI mask -> full-res edge-snapped, stabilised mask; returns the texture effects should read."""
        tex, self.ref_i, self.ref_fresh = self.refine_into(self.mask_tex, self.mask_ref, self.ref_i, self.ref_fresh)
        return tex

    def refine_into(self, raw, refs, i, fresh, guide=None):
        """The refinement for any mask: raw (low res) -> refs[1 - i], guided by the picture `guide` (default the
        clean feed, on unit 2). Returns (texture, new i, new fresh)."""
        if guide is not None:
            guide.use(2)
        W, H = self.size
        # Edge refine sets how far the filter reaches to fix the AI's edge (window radius, px at 720p)
        rad = (self.gf_rad or 8.0 + 16.0 * self.refine) * H / 720
        raw.use(0)
        (pa, va), (pb, vb) = self.gf_progs
        self.gf_ab.fbo.use()
        set_u(pa, "u_res", (W, H))
        set_u(pa, "u_rad", rad)
        set_u(pa, "u_eps", self.gf_eps)
        va.render(vertices=3)
        dst = refs[1 - i]
        dst.fbo.use()
        self.gf_ab.tex.use(5)
        refs[i].tex.use(4)
        set_u(pb, "u_res", (W, H))
        set_u(pb, "u_rad", rad)
        set_u(pb, "u_refine", min(1.0, self.refine * 1.5))
        set_u(pb, "u_stable", self.stability)
        set_u(pb, "u_first", 1.0 if fresh else 0.0)
        vb.render(vertices=3)
        if guide is not None:
            self.clean.tex.use(2)
        return dst.tex, 1 - i, False

    def grab_small(self, tex=None):
        """The current clean frame (or tex), shrunk for the segmenter, as RGB uint8 (top row first)."""
        self.seg_small.fbo.use()
        (tex or self.clean.tex).use(0)
        set_u(self.copy_prog, "u_tex", 0)
        self.copy_vao.render(vertices=3)
        w, h = self.seg_small.tex.size
        return np.frombuffer(self.seg_small.fbo.read(components=3, alignment=1), np.uint8).reshape(h, w, 3)

    def grab_slot_small(self, sm, tex):
        """Copy a source's frame into its small buffer and start reading it back (ready next frame)."""
        w, h = sm.small.tex.size
        if sm.full[1]:
            sm.ready = np.frombuffer(sm.pbo[1].read(), np.uint8).reshape(h, w, 3)
        sm.small.fbo.use()
        tex.use(0)
        set_u(self.copy_prog, "u_tex", 0)
        self.copy_vao.render(vertices=3)
        sm.small.fbo.read_into(sm.pbo[0], components=3, alignment=1)
        sm.pbo.reverse()
        sm.full = [sm.full[1], True]

    def read_out_async(self):
        """The output frame (RGB, top row first) via a two-buffer read-back: starts copying this frame and returns
        the previous one, so recording never stalls the GPU."""
        W, H = self.size
        if not getattr(self, "out_pbo", None) or self.out_pbo[0].size != W * H * 3:
            for b in getattr(self, "out_pbo", None) or []:   # a new size: let go of the old pair
                b.release()
            self.out_pbo, self.out_full = [self.ctx.buffer(reserve=W * H * 3) for _ in range(2)], [False, False]
        ready = np.frombuffer(self.out_pbo[1].read(), np.uint8).reshape(H, W, 3) if self.out_full[1] else None
        self.out.fbo.read_into(self.out_pbo[0], components=3, alignment=1)
        self.out_pbo.reverse()
        self.out_full = [self.out_full[1], True]
        return ready

    def grab_small_async(self):
        """Like grab_small, but without waiting for the GPU: starts copying this frame into a buffer and
        returns the copy started on the previous call (None the first time). Reading straight back stalls
        the CPU until the GPU catches up, which cost about half of every frame."""
        w, h = self.seg_small.tex.size
        size = w * h * 3
        if not self.seg_pbo or self.seg_pbo[0].size != size:
            for b in self.seg_pbo:
                b.release()
            self.seg_pbo, self.seg_pbo_full = [self.ctx.buffer(reserve=size) for _ in range(2)], [False, False]
        ready = None
        if self.seg_pbo_full[1]:
            ready = np.frombuffer(self.seg_pbo[1].read(), np.uint8).reshape(h, w, 3)
        self.seg_small.fbo.use()
        self.clean.tex.use(0)
        set_u(self.copy_prog, "u_tex", 0)
        self.copy_vao.render(vertices=3)
        self.seg_small.fbo.read_into(self.seg_pbo[0], components=3, alignment=1)
        self.seg_pbo.reverse()
        self.seg_pbo_full = [self.seg_pbo_full[1], True]
        return ready

    def forget_source(self):
        """Drop Source 1's last picture (a newly chosen source shows black until its first frame)."""
        if self.src_tex is not None:
            self.src_tex.release()
            self.src_tex = None

    def render(self, t, dt, level, test_pattern):
        self.render_frame(t, dt, level, test_pattern)
        # Blackout: everything that leaves (output window, Spout, virtual cam, recording) fades to black
        step = dt / max(self.BLACK_FADE, 0.01)
        self.black_level = min(1.0, self.black_level + step) if self.blackout else max(0.0, self.black_level - step)
        if self.black_level > 0:
            ctx = self.ctx
            self.out.fbo.use()
            ctx.enable(moderngl.BLEND)
            ctx.blend_func = moderngl.ZERO, moderngl.ONE_MINUS_SRC_ALPHA   # out = out x (1 - level), alpha too
            set_u(self.dark_prog, "u_k", ease(self.black_level))
            self.dark_vao.render(vertices=3)
            ctx.disable(moderngl.BLEND)

    def render_frame(self, t, dt, level, test_pattern):
        ctx = self.ctx
        GL.glDisable(GL.GL_SCISSOR_TEST)  # left on by the imgui renderer
        ctx.disable(moderngl.BLEND | moderngl.DEPTH_TEST | moderngl.CULL_FACE)
        W, H = self.size

        # source -> clean, cover-fitted to the output frame
        p = self.src_prog
        self.clean.fbo.use()
        use_tex = self.src_tex is not None and not test_pattern
        if use_tex:
            self.src_tex.use(0)
            sw, sh = self.src_tex.size
            sa, oa = sw / sh, W / H
            set_u(p, "u_scale", (oa / sa, 1.0) if sa > oa else (1.0, sa / oa))
        set_u(p, "u_mode", 0 if use_tex else 1)
        set_u(p, "u_res", (W, H))
        set_u(p, "u_time", t)
        xf = 1.0
        if self.src_fade and self.src_from is not None and self.src_from.tex.size == (W, H):
            t0, secs, style = self.src_fade
            xf = min(1.0, max(0.0, (t - t0) / max(secs, 1e-3)))
            self.src_from.tex.use(4)
            set_u(p, "u_xf_style", style)
            if xf >= 1.0:
                self.src_fade = None
        set_u(p, "u_xf", xf)
        if use_tex or test_pattern:
            self.src_vao.render(vertices=3)
        else:   # a source that hasn't sent a picture yet (a camera still connecting): black, not the test pattern
            self.clean.fbo.clear(0.0, 0.0, 0.0, 1.0)
        # Source 1 as a layer source is this untouched feed, so it's frame-shaped
        self.src1_live, self.src1_asp = (1.0 if use_tex else 0.0), W / H

        # effect chain; u_prev is last frame's output for feedback effects
        self.clean.tex.use(2)
        if self.plate_left:
            self._plate_step()
        (self.plate.tex if self.plate else self.blank).use(11)
        plate_on = 1.0 if self.plate else 0.0
        for prog, _ in self.gf_progs:
            set_u(prog, "u_plate_on", plate_on)
            set_u(prog, "u_plate_k", self.plate_strength)
        for slot, sm in enumerate(self.slot_masks):   # Sources 2-4 with their own person mask running
            if sm and sm.active:
                live = self.media_live[slot] and self.media_tex[slot] is not None
                sm.frame.fbo.use()
                (self.media_tex[slot] if live else self.blank).use(0)
                set_u(self.copy_prog, "u_tex", 0)
                self.copy_vao.render(vertices=3)
                sm.tex, sm.i, sm.fresh = self.refine_into(sm.raw, sm.refs, sm.i, sm.fresh, sm.frame.tex)
                self.grab_slot_small(sm, sm.frame.tex)
        if self.mask_off:
            self.src1_mask = self.full_mask
            self.ref_fresh = True
        elif self.mask_active:
            self.src1_mask = self.refine_mask()
        else:
            self.src1_mask = self.mask_tex
            self.ref_fresh = True
        self.start_mask()
        (self.fb[1 - self.fb_w].tex if self.fb_ready else self.out.tex).use(1)
        self.fb_taken = False
        for i, tex in enumerate(self.media_tex):
            (tex if tex and self.media_live[i] else self.blank).use(6 + i)
        self.audio_tex.use(9)
        # a look can bring its own transition, used only while it fades in
        style, ttime = self.transition, self.trans_secs
        if self.override and t < self.override[2]:
            style, ttime = self.override[0], self.override[1]
        cut = style == 2
        self._frame = dict(t=t, dt=dt, level=level, style=style, step=1.0 if cut else dt / max(ttime, 0.01),
                           glide=1.0 if cut else min(1.0, dt * 3 / max(ttime, 0.01)))
        og = self.outgoing
        if og and og.get("manual"):   # the crossfader holds it where the fader is (App.crossfader_step)
            p = og["p"]
        else:
            p = min(1.0, (t - og["start"]) / max(og["dur"], 0.01)) if og else 1.0
        if og and p >= 1.0:   # crossfade finished: the old look's effects go idle
            for f in walk(og["order"]):
                f.on, f.mix, f.removing = False, 0.0, False
            for f in walk(self.order):
                f.xf_keep = False
            self.outgoing = og = None
        self.sweep_groups()   # (cheap: a walk over the chain)
        grow = og is not None and og["style"] == 1
        start = self.black.tex if self.start_black else self.clean.tex
        inp = self.run_chain(self.order, start, self.ping, ease(p) if grow else 1.0)
        self.fb_ready = self.fb_taken
        if self.fb_taken:
            self.fb_w = 1 - self.fb_w

        if og:   # look crossfade: the outgoing look still runs, and the two pictures are mixed
            self.start_mask()   # (its own layers place their masks from the start again)
            old = self.run_chain(og["order"], self.black.tex if og.get("black") else self.clean.tex, self.ping_out,
                                 1 - ease(p) if grow else 1.0)
            self.out.fbo.use()
            inp.use(0)
            old.use(4)
            set_u(self.mix_prog, "u_p", p)
            set_u(self.mix_prog, "u_style", og["style"])
            self.mix_vao.render(vertices=3)
            return
        self.out.fbo.use()
        inp.use(0)
        if self.alpha_out:   # Background > Transparent: the alpha travels out (Spout)
            set_u(self.alpha_prog, "u_soft", self.alpha_out[0])
            set_u(self.alpha_prog, "u_mid", self.alpha_out[1])
            self.alpha_vao.render(vertices=3)
            return
        set_u(self.copy_prog, "u_tex", 0)
        self.copy_vao.render(vertices=3)

    def crossfade_to(self, new_order, style, seconds, t):
        """Swap in a look built from the other effect set, while the current one keeps running and fades out.
        If a crossfade was still running, its outgoing look is simply dropped: its effect set is the one
        new_order was just built on, so those effects must not be touched here."""
        self.outgoing = dict(order=[f for f in self.order if not f.removing], start=t, dur=seconds, style=style,
                             black=self.start_black)
        self.order = new_order

    @staticmethod
    def item_key(x):
        return f"g:{x.name}" if isinstance(x, Group) else x.id

    def layer_claims(self, items):
        """Which effects hand their contribution to a later effect that picked them (Affects: Chosen). Returns
        ({id of the chosen item: the picker}, {ids of pickers that got something}); each picker's layer is cleared."""
        claims, claimers = {}, set()
        for j, b in enumerate(items):
            if isinstance(b, Group) or not b.pick or not b.on or b.removing:
                continue
            want = set(b.chosen)
            for x in items[:j]:
                if id(x) not in claims and not x.removing and x.on and self.item_key(x) in want:
                    claims[id(x)] = b
                    claimers.add(id(b))
            if id(b) in claimers:
                if getattr(b, "acc", None) is None or b.acc.tex.size != self.size:
                    if getattr(b, "acc", None) is not None:
                        b.acc.release()
                    b.acc = Target(self.ctx, *self.size, "f2", 0.0)
                b.acc.fbo.clear(0, 0, 0, 0)
        return claims, claimers

    def layer_add(self, picker, before, after, light=False):
        """Add what an effect changed (after - before) into its picker's layer."""
        picker.acc.fbo.use()
        after.use(0)
        before.use(4)
        self.ctx.enable(moderngl.BLEND)
        self.ctx.blend_func = moderngl.ONE, moderngl.ONE
        set_u(self.delta_prog, "u_pos", 1.0 if light else 0.0)
        self.delta_vao.render(vertices=3)
        self.ctx.disable(moderngl.BLEND)

    def layer_input(self, picker):
        """Encode the picker's layer (0.5 = no change) for it to work on; returns (that texture, where it draws)."""
        if len(self.lay) != 2 or self.lay[0].tex.size != self.size:
            for t in self.lay:
                t.release()
            self.lay = [Target(self.ctx, *self.size, "f2", 0.0) for _ in range(2)]
        enc, work = self.lay
        enc.fbo.use()
        picker.acc.tex.use(0)
        self.enc_vao.render(vertices=3)
        return enc.tex, work

    def layer_combine(self, picker, inp, work, target):
        """The picture with the picker's layer swapped for its worked version: picture - layer + worked layer."""
        target.fbo.use()
        inp.use(0)
        picker.acc.tex.use(4)
        work.tex.use(5)
        self.comb_vao.render(vertices=3)

    def beat_for(self, f):
        """What an effect's shader hears of the music. An Audio effect that listens to an Airloom source hears only
        that source: its level stands in for bass / mids / highs and its hits for every drum hit, and the mix's
        slower measures are quiet - so a pad-driven effect doesn't pulse on the drums. Otherwise the whole mix."""
        air = self.air_of(f) if self.air_of and f.mod == MOD_AUDIO else None
        if air is None:
            return self.beat
        lv, hit = air
        return dict(self.beat, bands=(lv, lv, lv), hits=(hit, hit, hit, hit), slow=(lv, 0.0, 0.0, 0.5),
                    width=0.0, swell=(0.0, 0.0, 0.0, 0.0), music=(0.0, 0.0, 0.0, 0.0))

    def run_chain(self, items, inp, ping, scale=1.0, frame=True):
        """Run a list of effects/groups over inp, ping-ponging between the two targets; returns the result.
        scale multiplies every effect's amount (look crossfades use it for Grow). frame: this chain works on the
        frame (not inside a source group, whose effects work on that source's own picture), so the layers in it
        add their sources' masks to the frame's mask (place_mask)."""
        W, H = self.size
        fr = self._frame
        t, dt, level = fr["t"], fr["dt"], fr["level"]
        pi = 0
        claims, claimers = self.layer_claims(items)
        for idx, f in enumerate(list(items)):
            f.mix = min(1.0, f.mix + fr["step"]) if f.on else max(0.0, f.mix - fr["step"])
            f.amt_smooth += (f.amt - f.amt_smooth) * fr["glide"]
            if f.mix <= 0:
                f.live = 0.0
                if f.removing:  # finished fading out
                    f.removing = False
                    items.remove(f)
                continue
            fade = ease(f.mix)
            if f.keep_out and items is self.order and not self.fb_taken:
                # feedback (Trails "Final output") gets the picture as it is before this effect
                self.fb[self.fb_w].fbo.use()
                inp.use(0)
                set_u(self.copy_prog, "u_tex", 0)
                self.copy_vao.render(vertices=3)
                self.fb_taken = True
            if isinstance(f, Group):
                if not f.ping:
                    self.alloc_group(f)
                f.live = fade
                if f.source == SRC1:   # start from Source 1 alone (the untouched feed), with its own mask
                    live, asp = self.src1_live, self.src1_asp
                    res = self.run_chain(f.children, self.clean.tex, f.ping, scale, frame=False)
                    prog, vao = self.place_prog, self.place_vao
                    cut = bool(f.cutout and self.mask_active and not self.mask_off)
                    (self.src1_mask if cut else self.blank).use(12)
                elif f.source >= 0:   # start from that source alone, stretched to the frame
                    slot = f.source
                    live = self.media_live[slot] and self.media_tex[slot] is not None
                    asp = self.media_asp[slot]
                    f.src.fbo.use()
                    (self.media_tex[slot] if live else self.blank).use(0)
                    set_u(self.copy_prog, "u_tex", 0)
                    self.copy_vao.render(vertices=3)
                    sm = self.slot_masks[slot]
                    # this source's own person mask, for its group's effects and Cut out (off: all "person")
                    (sm.tex if sm and sm.active and sm.tex else self.full_mask).use(3)
                    res = self.run_chain(f.children, f.src.tex, f.ping, scale, frame=False)
                    self.main_mask.use(3)
                    prog, vao = self.place_prog, self.place_vao
                    cut = bool(f.cutout and sm and sm.active and sm.tex)
                    (sm.tex if cut else self.blank).use(12)
                if f.source >= 0:   # placed in the picture like a Media Layer
                    set_u(prog, "u_cut_on", 1.0 if cut else 0.0)
                    set_u(prog, "u_res", (W, H))
                    set_u(prog, "u_amt", f.size)
                    set_u(prog, "u_centre", tuple(f.centre))
                    set_u(prog, "u_p0", f.rotate)
                    set_u(prog, "u_p1", f.rounded)
                    set_u(prog, "u_p2", f.border)
                    set_u(prog, "u_opt1", f.fit)
                    set_u(prog, "u_masp", (asp,) * 4)
                    set_u(prog, "u_mlive", (1.0 if live else 0.0,) * 4)
                else:
                    res = self.run_chain(f.children, inp, f.ping, scale, frame)
                    prog, vao = self.group_prog, self.group_vao
                ping[pi].fbo.use()
                inp.use(0)
                res.use(4)
                set_u(prog, "u_mix", fade * f.opacity)
                set_u(prog, "u_blend", f.blend)
                set_u(prog, "u_tw", glide_target(f, dt, self.trans_secs))
                vao.render(vertices=3)
                if id(f) in claims:
                    self.layer_add(claims[id(f)], inp, ping[pi].tex)
                if f.source >= 0 and frame and self.mask_wanted:
                    self.place_mask(f)
                inp, pi = ping[pi].tex, pi ^ 1
                continue
            lv = self.level_of(f, t) if self.level_of and f.mod == MOD_AUDIO else level
            if f.mod == MOD_AUDIO:
                k = min(1.6, 0.1 + lv * 1.2)
            elif f.mod == MOD_WAVE:  # phase offset per slot so waves don't all move together
                k = 0.1 + 0.9 * (0.5 + 0.5 * np.sin(2 * np.pi * self.wave_rate * t + idx * 1.7))
            else:
                k = 1.0
            # Grow ramps effects between looks, but one both looks share stays at full strength in each,
            # else the plain feed shows through the middle of the transition
            f.live = f.amt_smooth * k * (fade if fr["style"] == 1 else 1.0) * (1.0 if f.xf_keep else scale)
            f.clock += dt * f.speed
            lay = None
            if f.pick:   # Affects: Chosen: works on the chosen effects' layer only (nothing chosen: nothing to do)
                if id(f) not in claimers:
                    f.live = 0.0
                    continue
                lay = self.layer_input(f)
            src, dst = (lay[0], lay[1]) if lay else (inp, ping[pi])
            src.use(0)
            if f.state_passes:
                new = 1 - f.parity
                for s, (sprog, svao) in enumerate(f.state_passes):
                    for j, pair in enumerate(f.state):
                        pair[new if j < s else f.parity].tex.use(4 + j)
                    f.state[s][new].fbo.use()
                    f.apply_uniforms(sprog, (W, H), dt, lv, self.beat_for(f))
                    set_u(sprog, "u_plate_on", 1.0 if self.plate else 0.0)
                    svao.render(vertices=3)
                f.parity = new
                for j, pair in enumerate(f.state):
                    pair[f.parity].tex.use(4 + j)
            if f.mesh:
                self.run_mesh(f, (W, H), dt, lv)
            dst.fbo.use()
            f.apply_uniforms(f.prog, (W, H), dt, lv, self.beat_for(f))
            set_u(f.prog, "u_masp", self.layer_asp())
            set_u(f.prog, "u_mlive", self.layer_live())
            set_u(f.prog, "u_plate_on", 1.0 if self.plate else 0.0)
            if f.id.startswith("media_"):   # Show: Person / subject only - its source's own mask
                if f.opts[0] == SRC1:
                    cut = f.opts[2] == 1 and self.mask_active and not self.mask_off
                    (self.src1_mask if cut else self.blank).use(12)
                else:
                    sm = self.slot_masks[f.opts[0]]
                    cut = f.opts[2] == 1 and sm is not None and sm.active and sm.tex is not None
                    (sm.tex if cut else self.blank).use(12)
                set_u(f.prog, "u_cut_on", 1.0 if cut else 0.0)
            set_u(f.prog, "u_mix", fade * f.opacity)
            set_u(f.prog, "u_blend", 0 if lay else f.blend)
            # eraser/tracers work from the mask themselves; limiting them to subject/background would hide them
            set_u(f.prog, "u_tw", glide_target(f, dt, self.trans_secs))
            f.vao.render(vertices=3)
            if f.points:
                self.run_points(f, dst.fbo, (W, H), dt, level, fade * f.opacity)
            if lay:
                self.layer_combine(f, inp, dst, ping[pi])
            if id(f) in claims:
                self.layer_add(claims[id(f)], inp, ping[pi].tex, f.cat in ("Overlay", "Audio"))
            if frame and self.mask_wanted and f.id.startswith("media_"):
                self.place_mask(f)
            inp, pi = ping[pi].tex, pi ^ 1
        return inp

    def placed_layers(self, items=None):
        """The Media Layers and source groups that put a source in the picture, in the chain's order (inside groups
        that work on the picture so far too, but not inside a source group: those land on that source's own picture)."""
        for it in (self.order if items is None else items):
            if it.mix <= 0:
                continue
            if isinstance(it, Group):
                if it.source >= 0:
                    yield it
                else:
                    yield from self.placed_layers(it.children)
            elif it.id.startswith("media_"):
                yield it

    def start_mask(self):
        """The mask as a look starts: Source 1's, or nothing when it starts from black. The layers then add theirs
        as the chain runs (place_mask)."""
        self.main_mask = (self.blank if self.start_black else self.src1_mask) if self.mask_wanted else self.src1_mask
        self.main_mask.use(3)

    def place_mask(self, it):
        """The mask follows the picture: after a Media Layer / source group has put its source in the picture, its
        source's own mask goes where it put that source (same box, fit, rotation, corners), over the mask so far -
        so every person / subject in the picture counts wherever its layer sits, a layer covers the mask under it
        like it covers the picture, and each effect sees the mask as the picture stands at its place in the chain."""
        if isinstance(it, Group):
            src, size, centre, rot_, rounded, fit, cut = (it.source, it.size, it.centre, it.rotate, it.rounded,
                                                           it.fit, it.cutout)
        else:
            src, size, centre, rot_, rounded, fit, cut = (it.opts[0], it.live, it.centre, it.pvals[0], it.pvals[1],
                                                           it.opts[1], it.opts[2] == 1)
        if src == SRC1:
            live, asp = self.src1_live, self.src1_asp
            mask = self.src1_mask if (self.mask_active and not self.mask_off) else None
        else:
            live = self.media_live[src] if self.media_tex[src] is not None else 0.0
            asp, sm = self.media_asp[src], self.slot_masks[src]
            mask = sm.tex if (sm and sm.active and sm.tex) else None
        if len(self.scene_masks) != 2 or self.scene_masks[0].tex.size != self.size:
            for t in self.scene_masks:
                t.release()
            self.scene_masks = [Target(self.ctx, *self.size) for _ in range(2)]
        out = self.scene_masks[1] if self.main_mask is self.scene_masks[0].tex else self.scene_masks[0]
        prog, (W, H) = self.mask_place_prog, self.size
        out.fbo.use()
        self.main_mask.use(0)
        (mask or self.blank).use(12)
        set_u(prog, "u_has", 1.0 if mask else 0.0)
        set_u(prog, "u_cut_on", 1.0 if cut else 0.0)
        set_u(prog, "u_mix", ease(it.mix) * it.opacity)
        set_u(prog, "u_tw", tuple(it.tw))   # Apply to: a layer behind you (Background) doesn't cover you
        set_u(prog, "u_res", (W, H))
        set_u(prog, "u_amt", size)
        set_u(prog, "u_centre", tuple(centre))
        set_u(prog, "u_p0", rot_)
        set_u(prog, "u_p1", rounded)
        set_u(prog, "u_opt1", fit)
        set_u(prog, "u_masp", (asp,) * 4)
        set_u(prog, "u_mlive", (live,) * 4)
        self.mask_place_vao.render(vertices=3)
        self.main_mask = out.tex
        self.main_mask.use(3)

    def layer_asp(self):
        """Aspect of each layer source, in the shaders' order: Sources 2-4, then Source 1."""
        return tuple(self.media_asp) + (self.src1_asp,)

    def layer_live(self):
        return tuple(self.media_live) + (self.src1_live,)

    def scene_target(self, w, h):
        """The shared 3D scene: a multisampled colour + depth target to draw into, resolved into a mipmapped
        texture (the mips give the glow its blur)."""
        sc = getattr(self, "scene", None)
        if sc and sc["size"] == (w, h):
            return sc
        if sc:
            for k in ("ms", "col", "dep", "res", "tex"):
                sc[k].release()
        ctx = self.ctx
        samples = min(4, ctx.max_samples)
        col = ctx.renderbuffer((w, h), 4, samples=samples, dtype="f2")
        dep = ctx.depth_renderbuffer((w, h), samples=samples)
        tex = ctx.texture((w, h), 4, dtype="f2")
        tex.repeat_x = tex.repeat_y = False
        tex.filter = (moderngl.LINEAR_MIPMAP_LINEAR, moderngl.LINEAR)
        self.scene = dict(size=(w, h), col=col, dep=dep, ms=ctx.framebuffer([col], dep), tex=tex,
                          res=ctx.framebuffer([tex]))
        return self.scene

    def run_mesh(self, f, size, dt, level):
        """Draw an effect's 3D shapes into the scene and leave the result on texture unit 13 (u_scene)."""
        m, sc, ctx = f.mesh, self.scene_target(*size), self.ctx
        count = m["count"](f) if callable(m["count"]) else m["count"]
        prog = m["prog"]
        sc["ms"].use()
        sc["ms"].clear(0.0, 0.0, 0.0, 0.0, depth=1.0)
        f.apply_uniforms(prog, size, dt, level, self.beat_for(f))
        set_u(prog, "u_fog", m["fog"])
        set_u(prog, "u_mlive", self.layer_live())
        set_u(prog, "u_plate_on", 1.0 if self.plate else 0.0)
        if m["add"]:   # light that adds up: no depth sorting needed
            ctx.enable(moderngl.BLEND)
            ctx.blend_func = moderngl.ONE, moderngl.ONE
            m["vao"].render(moderngl.TRIANGLES, vertices=m["verts"], instances=count)
            ctx.disable(moderngl.BLEND)
        else:
            ctx.enable(moderngl.DEPTH_TEST)
            m["vao"].render(moderngl.TRIANGLES, vertices=m["verts"], instances=count)
            ctx.disable(moderngl.DEPTH_TEST)
        ctx.copy_framebuffer(sc["res"], sc["ms"])
        sc["tex"].build_mipmaps()
        sc["tex"].use(13)

    def run_points(self, f, target, size, dt, level, mix):
        """Move an effect's point particles (its state 0 is the velocity field), then add them as glowing
        points onto target, which already holds the effect's picture."""
        pts = f.points
        old, new = pts["pos"][pts["cur"]], pts["pos"][1 - pts["cur"]]
        prog, vao = pts["update"]
        old.tex.use(10)
        new.fbo.use()
        f.apply_uniforms(prog, size, dt, level, self.beat_for(f))
        vao.render(vertices=3)
        pts["cur"] = 1 - pts["cur"]
        target.use()
        new.tex.use(10)
        prog, vao = pts["draw"]
        f.apply_uniforms(prog, size, dt, level, self.beat_for(f))
        set_u(prog, "u_mix", mix)
        set_u(prog, "u_tw", tuple(f.tw))
        self.ctx.enable(moderngl.BLEND | moderngl.PROGRAM_POINT_SIZE)
        self.ctx.blend_func = moderngl.ONE, moderngl.ONE
        vao.render(mode=moderngl.POINTS, vertices=pts["n"] * pts["n"])
        self.ctx.disable(moderngl.BLEND | moderngl.PROGRAM_POINT_SIZE)

    def read_rgb(self):
        W, H = self.size
        data = self.out.fbo.read(components=3, alignment=1)
        return np.frombuffer(data, np.uint8).reshape(H, W, 3)


# ---------------------------------------------------------------- outputs

class OutputWindow:
    """Borderless-capable window showing only the processed video. OBS: Window Capture -> 'LumaTRX Output'."""

    def __init__(self, share):
        glfw.window_hint(glfw.AUTO_ICONIFY, False)  # stay up when fullscreen loses focus
        self.win = glfw.create_window(960, 540, "LumaTRX Output", None, share)
        glfw.make_context_current(self.win)
        glfw.swap_interval(0)  # the control window already syncs to vblank
        self.ctx = moderngl.create_context()
        self.prog = self.ctx.program(vertex_shader=E.VERT, fragment_shader=E.HEAD + E.BLIT)
        set_u(self.prog, "u_tex", 0)
        self.vao = self.ctx.vertex_array(self.prog, [])
        self.tex, self.tex_key = None, None
        self.visible, self.saved = True, None
        self._last_click = 0.0
        glfw.set_window_close_callback(self.win, self._on_close)
        glfw.set_key_callback(self.win, self._on_key)
        glfw.set_mouse_button_callback(self.win, self._on_click)
        # where it is, kept up to date only when it moves / resizes / changes full screen: asking Windows about
        # screens every few seconds (for the session save) clashed with the AI mask on the graphics card
        self._state, self._state_due = None, True
        glfw.set_window_pos_callback(self.win, lambda *_: self._moved())
        glfw.set_window_size_callback(self.win, lambda *_: self._moved())

    def _on_close(self, win):
        glfw.set_window_should_close(win, False)
        self.set_visible(False)

    def _on_key(self, win, key, _sc, action, _mods):
        if action == glfw.PRESS and key in (glfw.KEY_F11, glfw.KEY_F, glfw.KEY_ENTER):
            self.toggle_fullscreen()
        elif action == glfw.PRESS and key == glfw.KEY_ESCAPE and glfw.get_window_monitor(win):
            self.toggle_fullscreen()

    def _on_click(self, win, button, action, _mods):
        if button == glfw.MOUSE_BUTTON_LEFT and action == glfw.PRESS:
            now = glfw.get_time()
            if now - self._last_click < 0.35:
                self.toggle_fullscreen()
            self._last_click = now

    def set_visible(self, v):
        self.visible = v
        (glfw.show_window if v else glfw.hide_window)(self.win)

    def _monitor_under_window(self):
        x, y = glfw.get_window_pos(self.win)
        w, h = glfw.get_window_size(self.win)
        cx, cy = x + w // 2, y + h // 2
        for m in glfw.get_monitors():
            mx, my = glfw.get_monitor_pos(m)
            mode = glfw.get_video_mode(m)
            if mx <= cx < mx + mode.size.width and my <= cy < my + mode.size.height:
                return m
        return glfw.get_primary_monitor()

    # --- remembered between launches: which screen (the projector), full screen or not, the window's place
    @staticmethod
    def monitor_key(m):
        """A screen's name and resolution (a projector is found again by these, wherever Windows puts it)."""
        name = glfw.get_monitor_name(m)
        name = name.decode("utf8", "replace") if isinstance(name, bytes) else str(name)
        mode = glfw.get_video_mode(m)
        return dict(name=name, w=mode.size.width, h=mode.size.height)

    @classmethod
    def find_monitor(cls, want):
        """The connected screen matching a saved one: same name and resolution, else the same name; or None."""
        if not isinstance(want, dict):
            return None
        mons = glfw.get_monitors() or []
        keys = [(m, cls.monitor_key(m)) for m in mons]
        for test in (lambda k: k == {**k, **{x: want.get(x) for x in ("name", "w", "h")}},
                     lambda k: k["name"] == want.get("name")):
            hit = next((m for m, k in keys if test(k)), None)
            if hit is not None:
                return hit
        return None

    def _moved(self):
        """It moved, resized or changed full screen: note where it is now (right away, so the regular session save
        never has to ask Windows about screens)."""
        self._state_due = True
        self.state()

    def state(self):
        """Where the output is (for the session): the answer from its last move."""
        if self._state_due or self._state is None:
            full = glfw.get_window_monitor(self.win)
            rect = self.saved if full and self.saved else (*glfw.get_window_pos(self.win),
                                                           *glfw.get_window_size(self.win))
            self._state = dict(fullscreen=bool(full), rect=[int(v) for v in rect],
                               monitor=self.monitor_key(full or self._monitor_under_window()))
            self._state_due = False
        return dict(self._state, visible=self.visible)

    def restore(self, st):
        """Put the output back where it was: on the same screen, full screen if it was. Returns a note when that
        screen isn't connected (it then opens as a window on the main screen), else None."""
        if not isinstance(st, dict):
            return None
        note = None
        mon = self.find_monitor(st.get("monitor"))
        rect = st.get("rect")
        if isinstance(rect, list) and len(rect) == 4 and all(isinstance(v, (int, float)) for v in rect):
            x, y, w, h = (int(v) for v in rect)
            if mon is not None and w >= 160 and h >= 90:   # only where that screen still is
                glfw.set_window_pos(self.win, x, y)
                glfw.set_window_size(self.win, w, h)
        if st.get("fullscreen"):
            if mon is not None:
                self.saved = (*glfw.get_window_pos(self.win), *glfw.get_window_size(self.win))
                mode = glfw.get_video_mode(mon)
                glfw.set_window_monitor(self.win, mon, 0, 0, mode.size.width, mode.size.height, mode.refresh_rate)
            else:
                want = st.get("monitor") if isinstance(st.get("monitor"), dict) else {}
                name = want.get("name", "its screen")
                note = (f"The output was full screen on \"{name}\", which isn't connected: it's in a window for now "
                        "(double-click it, or F11, for full screen)")
        self.set_visible(bool(st.get("visible", True)))
        self._moved()
        return note

    def toggle_fullscreen(self):
        self._toggle_fullscreen()
        self._moved()

    def _toggle_fullscreen(self):
        if glfw.get_window_monitor(self.win):
            glfw.set_window_monitor(self.win, None, *self.saved, 0)
        else:
            self.saved = (*glfw.get_window_pos(self.win), *glfw.get_window_size(self.win))
            m = self._monitor_under_window()
            mode = glfw.get_video_mode(m)
            glfw.set_window_monitor(self.win, m, 0, 0, mode.size.width, mode.size.height, mode.refresh_rate)

    def draw(self, tex):
        if not self.visible:
            return
        glfw.make_context_current(self.win)
        key = (tex.glo, tex.size)
        if key != self.tex_key:
            self.tex = self.ctx.external_texture(tex.glo, tex.size, 4, 0, "f1")
            self.tex_key = key
        fw, fh = glfw.get_framebuffer_size(self.win)
        if fw and fh:
            self.ctx.screen.use()
            self.ctx.clear(0, 0, 0, 1)
            tw, th = tex.size
            k = min(fw / tw, fh / th)
            vw, vh = int(tw * k), int(th * k)
            self.ctx.viewport = ((fw - vw) // 2, (fh - vh) // 2, vw, vh)
            self.tex.use(0)
            self.vao.render(vertices=3)
            glfw.swap_buffers(self.win)


class VirtualCam:
    """Publishes frames to the OBS Virtual Camera device (vcam.py) from a worker thread."""

    def __init__(self, w, h):
        import vcam
        self.cam = vcam.VirtualCamera(w, h, VCAM_FPS)
        self.q = queue.Queue(maxsize=1)
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        while (frame := self.q.get()) is not None:
            self.cam.send(frame)

    def send(self, frame):
        try:
            self.q.get_nowait()  # drop a stale frame rather than lag
        except queue.Empty:
            pass
        self.q.put(frame)

    def close(self):
        self.send(None)
        self.thread.join(timeout=2)
        self.cam.close()


# ---------------------------------------------------------------- app + UI

def copy_autos(autos):
    """A copy of an effect's automations that shares no lists (the frequency range, the response times)."""
    return {k: {kk: (list(v) if isinstance(v, list) else v) for kk, v in a.items()} for k, a in autos.items()}


class App:
    def __init__(self, ctx, out_win):
        self.pipe = Pipeline(ctx)
        self.pipe.level_of = self.effect_level
        self.pipe.air_of = self.air_hearing
        self.auto_state = {}   # (effect uid, setting) -> [smoothed level, last time]: audio-driven sliders' own meters
        self.auto_live = {}    # (effect uid, setting) -> (what it hears, what it drives 0..1), for the menu's meters
        self.out_win = out_win
        self.audio = AudioAnalyzer()
        self.airloom = airloom.Receiver()   # Airloom's per-loop levels and hits (if it's open and sending)
        self.air_was = False
        if self.airloom.error:
            print(f"[airloom] {self.airloom.error}", flush=True)
        self.cameras = list_cameras()
        self.audio_devs = list_inputs()
        self.source, self.source_label = None, "Test pattern"
        self.source_desc = {"kind": "test"}
        # Sources 2-4, shown by Media Layer effects
        self.extra, self.extra_desc = [None] * 3, [{"kind": "none"} for _ in range(3)]
        # a screen or window that failed: when to try it again (target -> time); cameras retry by themselves
        self.retry_at, self.was_lost = {}, {}
        self.started = time.monotonic()   # for tester notes: how long it had been running
        self.screens = list_screens()
        self.windows, self.windows_t = [], 0.0   # open windows, refreshed while the source menu is open
        self.cropping = None   # while choosing a crop: dict(target, rect, before, drag)
        self.flip_preview, self.band, self.gain = False, "bass", 1.0
        self.res_idx = 0
        self.vcam, self.vcam_last = None, 0.0
        self.recorder = recorder.Recorder()
        self.rec_folder = os.path.join(os.path.expanduser("~"), "Videos", "LumaTRX")
        self.rec_format, self.rec_fps, self.rec_sound = 0, 60, True
        self.rec_lost0 = 0   # the input's lost-sound count when the recording started
        self.spout = None   # Spout sender while on (spout.SpoutSender)
        self.file_dialog = None   # (target: "main" or slot 0-2, kind "video"/"image", dialog)
        self.share_dialog = None  # ("export"/"import", dialog, details) while a look/playlist file dialog is open
        self.reveal_library = None   # a library folder to open the Looks library at (a double-clicked look file)
        self.thumb_tried, self.preset_t = set(), 0.0   # looks thumbnailed this run; when the current look was fired
        self.msg, self.msg_until = "", 0.0
        self.playlist = self.load_playlist()   # saved looks, in show order
        self.current_preset = None
        self.frames, self.fps, self.fps_t = 0, 0, 0.0
        self.last_t = None
        # auto-play: change the look every N seconds or N beats
        self.auto_mode, self.auto_every, self.auto_unit = AUTO_OFF, 8, 0   # unit: 0 = seconds, 1 = beats
        self.auto_kind_last = AUTO_PLAYLIST   # what MIDI play/pause starts (the UI keeps it up to date)
        self.auto_progress = 0.0
        self.beat_armed, self.beat_until = True, 0.0
        self.tempo = tempo.Tempo()   # the beat clock (tempo.py): beat effects, auto-play, look timing in beats/bars
        self.quantize = 0            # launching a look: 0 at once, 1 on the next beat, 2 on the next bar
        self.pending_look = None     # (name, beat it starts on) while a quantized launch waits
        self.timeline = None         # the look on air's timeline (timeline.py), or None
        self.playhead = None         # where that look is in it: started when the look comes on
        self.lane_keys = set()       # (effect id, key) its lanes move: their waves wait meanwhile
        self.leaving = None          # {name, next_at}: the look on air is playing its outro, then `name` comes in
        self.out_playhead = None     # (playhead, effects) of a look fading out while it plays its outro
        self.timeline_name = None    # the look whose timeline is playing (still known after a MIDI tweak)
        self.depth_keys = set()      # (effect id, key) whose wave's swing a depth lane sets
        self.lane_hold = {}          # (effect id, key) -> elapsed time until its lane takes the slider back
        self.tl_recording = False    # armed: moving a slider by hand writes its lane (record_value)
        self.rec_touch = {}          # (effect id, key) -> the touch being recorded on it now
        self.tl_rev = 0              # goes up each time a recorded touch changes the timeline
        # cue and crossfader: a look lined up without firing, then Taken (on the launch beat / bar / phrase) or
        # faded in by hand. The fader's direction flips each time it brings a look fully in, like A / B decks.
        self.cued = None
        self.xfader, self.xf_dir, self.xf_armed = 0.0, 1, True
        self.xf_live = None          # while the fader is part-way: (look it came from, band, gain) to go back to
        self.picking, self.pick_dragging = None, False   # effect whose centre is being placed on the preview
        self.segmenter, self.seg_error_shown = None, False  # AI person mask, started on first use
        self.mask_quality = 1   # index into segment.QUALITY
        # Capture background: a countdown so you can step out, then the plate is averaged (see Pipeline)
        self.plate_at, self.plate_busy, self.plate_delay = None, False, 5.0
        self.plate_drift, self.plate_check_t, self.last_mask = 0.0, 0.0, None
        self.slot_segs = [None] * 3   # AI segmenters for Sources 2-4 (see update_source_masks)
        # MIDI: every input port is opened; mappings link a knob/fader/pad to a control (see midi_control)
        self.midi = midi.MidiIn()
        try:
            self.midi.open_all()
        except Exception as e:   # no MIDI system: the rest of the app doesn't need it
            print(f"[LumaTRX] MIDI unavailable: {e}", flush=True)
        self.midi_map = self.load_midi_map()   # [{"src": [kind, channel, number], "target": [scope, key]}]
        self.midi_learn, self.learn_target, self.midi_seen, self.midi_cc = False, None, 0.0, {}
        # button lights: sent only to the outputs ticked in Settings > MIDI (a synth on another port never hears it)
        self.midi_out, self.lights_sent, self.out_names = midi.MidiOut(), {}, []
        self.light_ports = self.load_light_ports()
        self.rescan_midi_out()
        # notice when LumaTRX's own code changes on disk, so a stale copy doesn't keep running
        self.code_stamp, self.code_check_t = code_stamp(), 0.0
        self.update_ready, self.restart_requested = False, False
        self.session_text, self.session_t = "", 0.0
        # a marker file that exists only while LumaTRX runs: still there at start = it didn't close properly
        self.unclean = os.path.exists(RUNNING_FILE)
        self.crash_note = self.last_crash() if self.unclean else ""
        self.held_session = None   # the last setup, waiting for "Restore?" after an unexpected close
        try:
            with open(RUNNING_FILE, "w") as fh:
                fh.write(str(os.getpid()))
        except OSError:
            pass
        self.restore_session()
        self.start_projects()
        # undo: snapshots of the effect chain (see track_undo)
        self.undo_stack, self.redo_stack = [], []
        self.undo_committed = self.undo_pending = self.chain_state()
        self.undo_t = self.undo_pending_t = 0.0

    # --- actions
    def flash(self, msg, secs=5):
        self.msg, self.msg_until = msg, glfw.get_time() + secs

    def choose_source(self, target, desc):
        """Switch the main source (target "main") or Source 2-4 (target 0-2) to a description."""
        if self.cropping and self.cropping["target"] == target:
            self.cropping = None
        self.retry_at.pop(target, None)
        if target == "main":
            self.pipe.forget_source()   # a new source that never sends shows black, not the old one's last picture
            self.source_desc = desc
            self.set_source(open_source(desc, self.cameras), describe(desc))
            self.flip_preview = desc.get("kind") == "camera"
        else:
            if self.extra[target]:
                self.extra[target].close()
            self.extra_desc[target] = desc
            self.extra[target] = open_source(desc, self.cameras) if desc.get("kind") != "test" else None
            self.pipe.upload_media(target, None)
            users = self.slot_users(target)
            if users and desc.get("kind", "none") != "none":   # it goes straight into the picture: say where
                self.flash(f"Source {target + 2} is now showing in {', '.join(users)}", 4)

    def slot_users(self, slot):
        """The names of what's showing a source in the chain (slot 0-2 = Source 2-4, SRC1 = Source 1): Media Layers
        set to it, groups starting from it (only the ones that are on)."""
        names = []
        for f in walk(self.pipe.order):
            if f.removing or not f.on:
                continue
            if isinstance(f, Group):
                if f.source == slot:
                    names.append(f"group {f.name}")
            elif f.id.startswith("media_") and f.opts[0] == slot:
                names.append(f.name)
        return names

    def source_of(self, target):
        return (self.source, self.source_desc) if target == "main" else (self.extra[target], self.extra_desc[target])

    def media_slots_used(self):
        """Which of Sources 2-4 a Media Layer in the chain is showing (Source 1 always runs)."""
        return ({f.opts[0] for f in walk(self.pipe.order)
                 if not isinstance(f, Group) and f.id.startswith("media_") and not f.removing and f.on}
                | {g.source for g in walk(self.pipe.order)
                   if isinstance(g, Group) and g.source >= 0 and not g.removing and g.on}) - {SRC1}

    def refresh_windows(self, t):
        if t - self.windows_t > 1.0:
            self.windows, self.windows_t = list_windows(), t

    # --- crop: the source shows uncropped on the preview while a box is dragged over it
    def start_crop(self, target):
        src, desc = self.source_of(target)
        if src is None:
            return
        before = desc.get("crop")
        self.cropping = dict(target=target, rect=list(before or (0.0, 0.0, 1.0, 1.0)), before=before, drag=None)
        src.set_crop(None)

    def finish_crop(self, apply):
        c, self.cropping = self.cropping, None
        src, desc = self.source_of(c["target"])
        if apply:
            x0, y0, x1, y1 = c["rect"]
            full = x1 - x0 > 0.99 and y1 - y0 > 0.99
            desc.pop("crop", None) if full else desc.update(crop=[round(v, 4) for v in c["rect"]])
        if src is not None:
            src.set_crop(desc.get("crop"))
        if c["target"] == "main":
            self.source_label = describe(desc)

    # --- sharing: looks and whole playlists as files (each look with its transition and timing)
    LOOK_EXT, PLAYLIST_EXT = ".lumatrx-look", ".lumatrx-playlist"
    OLD_LOOK_EXT, OLD_PLAYLIST_EXT = ".lumoria-look", ".lumoria-playlist"   # from before the rename: still open

    # --- projects (projects.py): the open project's looks are the playlist's, worked on in PRESET_DIR as always
    def project_state_file(self):
        return os.path.join(PRESET_DIR, "_project.json")

    def load_project_state(self):
        """The open project (its file, or None while untitled), what it was when last saved, recent projects.
        False on the first start with projects (nothing saved yet)."""
        self.project = dict(path=None, saved=None, recent=[])
        self.project_dirty, self.project_question, self.after_save = False, None, None
        try:
            with open(self.project_state_file(), encoding="utf8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return False
        if not isinstance(data, dict):
            return False
        path = data.get("path")
        self.project.update(path=path if isinstance(path, str) else None,
                            saved=data.get("saved") if isinstance(data.get("saved"), str) else None,
                            recent=[r for r in data.get("recent", []) if isinstance(r, str)][:PJ.RECENT_MAX])
        return True

    def save_project_state(self):
        save_json(self.project_state_file(), self.project)

    def project_name(self):
        return PJ.name_of(self.project["path"])

    def project_settings(self):
        """What a project keeps besides its looks: the sources setup, transitions and tempo (MIDI mappings and the
        interface stay with the computer)."""
        p = self.pipe
        return dict(source=self.source_desc, extra_sources=self.extra_desc,
                    transition=p.transition, trans_time=p.trans_time, trans_unit=p.trans_unit, wave_rate=p.wave_rate,
                    tempo=dict(bpm=round(self.tempo.bpm, 2), mult=self.tempo.mult, bar=self.tempo.beats_per_bar,
                               quantize=self.quantize),
                    auto=dict(every=self.auto_every, unit=self.auto_unit))

    def project_fingerprint(self):
        files = []
        for n in self.playlist:
            for path in (os.path.join(PRESET_DIR, n + ".json"), self.thumb_path(n)):
                try:
                    st = os.stat(path)
                    files.append((n, st.st_mtime_ns, st.st_size))
                except OSError:
                    files.append((n, None))
        return PJ.fingerprint(dict(order=self.playlist, meta=self.look_meta, files=files,
                                   settings=self.project_settings()))

    def check_project(self):
        """Has the project changed since it was saved (the dot in the title)? An untitled one with looks has."""
        if self.project["path"] is None:   # untitled: unsaved once it has looks (an empty new one has nothing to lose)
            self.project_dirty = bool(self.playlist)
        else:
            self.project_dirty = self.project_fingerprint() != self.project["saved"]

    def start_projects(self):
        """At start-up. The first start with projects turns the playlist you have into the project "Playlist 1"
        (opened) and copies its looks into the library, so nothing has to be redone."""
        if not self.load_project_state():
            os.makedirs(PROJECTS_DIR, exist_ok=True)
            if self.playlist:
                for name in self.playlist:
                    self.add_to_library(name)
                name = PJ.next_numbered(PROJECTS_DIR, "Playlist", PJ.PROJECT_EXT)
                self.save_project(os.path.join(PROJECTS_DIR, name + PJ.PROJECT_EXT), quiet=True)
            else:
                self.save_project_state()
        self.check_project()

    def add_to_library(self, name, folder=None):
        """Copy a look into the library. A look of that name already there (in any folder) is updated where it
        is; folder ("" = not in a folder, else a folder's name) puts it there. Its library path, or None."""
        try:
            pkg = self.look_package(name)
        except (OSError, ValueError):
            return None
        safe = PJ.safe_name(name)
        path = next((p for n, p, _f in PJ.all_library_looks(LIBRARY_DIR) if n.lower() == safe.lower()),
                    os.path.join(LIBRARY_DIR, safe + PJ.LOOK_EXT))
        try:
            os.makedirs(LIBRARY_DIR, exist_ok=True)
            save_json(path, dict(lumatrx="look", version=1, **pkg))
            if folder is not None:
                path = PJ.move_look(path, LIBRARY_DIR, folder)
        except (OSError, ValueError):
            return None
        return path

    def in_library(self, name):
        safe = PJ.safe_name(name).lower()
        return any(n.lower() == safe for n, _p, _f in PJ.all_library_looks(LIBRARY_DIR))

    def save_project(self, path=None, quiet=False):
        """Write the project file: its looks (copies), their transitions and timing, and the settings. Untitled:
        asks where first. True once saved."""
        path = path or self.project["path"]
        if path is None:
            self.ask_save_project_as()
            return False
        looks = [self.look_package(n) for n in self.playlist if os.path.exists(os.path.join(PRESET_DIR, n + ".json"))]
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            save_json(path, PJ.project_data(PJ.name_of(path), looks, self.project_settings()))
        except OSError as e:
            self.flash(f"Couldn't save the project: {e}", 6)
            return False
        self.project.update(path=path, saved=self.project_fingerprint(),
                            recent=PJ.remember(self.project["recent"], path))
        self.save_project_state()
        self.check_project()
        if not quiet:
            self.flash(f"Saved project '{PJ.name_of(path)}'", 3)
        return True

    def clear_working_set(self):
        """Empty the playlist and its look files (the open project's working copy) for another project."""
        for f in os.listdir(PRESET_DIR):
            if not f.startswith("_") and f.lower().endswith((".json", ".png")):
                try:
                    os.remove(os.path.join(PRESET_DIR, f))
                except OSError:
                    pass
        self.playlist, self.look_meta = [], {}
        self.current_preset, self.cued = None, None
        self.save_playlist()

    def open_project(self, path):
        """Open a project file in place of the open one (a playlist file opens as an untitled project). The effects
        on screen keep playing until you pick a look."""
        try:
            looks, settings = PJ.read_project(path)
        except (OSError, ValueError) as e:
            self.flash(f"Couldn't open {os.path.basename(path)}: {e}", 6)
            return False
        self.clear_working_set()
        added = self.add_packages(looks)
        self.apply_project_settings(settings)
        is_project = path.lower().endswith(PJ.PROJECT_EXT)
        self.project["path"] = path if is_project else None
        if is_project:
            self.project["recent"] = PJ.remember(self.project["recent"], path)
        self.project["saved"] = self.project_fingerprint() if is_project else None
        self.save_project_state()
        self.check_project()
        self.flash(f"Opened '{PJ.name_of(path)}': {len(added)} look{'s' if len(added) != 1 else ''}", 4)
        return True

    def new_project(self):
        self.clear_working_set()
        self.project.update(path=None, saved=None)
        self.save_project_state()
        self.check_project()
        self.flash("New project: save looks into its playlist, or add them from the Looks library", 5)

    def apply_project_settings(self, s):
        """A project's sources, transitions and tempo (anything missing or odd is left as it is)."""
        def num(v, lo, hi, default):
            return min(hi, max(lo, float(v))) if isinstance(v, (int, float)) and not isinstance(v, bool) else default
        p = self.pipe
        p.transition = int(num(s.get("transition"), 0, len(TRANSITIONS) - 1, p.transition))
        p.trans_time = num(s.get("trans_time"), 0.0, 600.0, p.trans_time)
        p.trans_unit = int(num(s.get("trans_unit"), 0, 2, p.trans_unit))
        p.wave_rate = num(s.get("wave_rate"), 0.01, 20.0, p.wave_rate)
        tm = s.get("tempo") if isinstance(s.get("tempo"), dict) else {}
        self.tempo.bpm = num(tm.get("bpm"), 20.0, 400.0, self.tempo.bpm)
        self.tempo.beats_per_bar = int(num(tm.get("bar"), 1, 16, self.tempo.beats_per_bar))
        self.tempo.mult = tm.get("mult") if tm.get("mult") in (0.5, 1.0, 2.0) else self.tempo.mult
        if "quantize" in tm and isinstance(tm["quantize"], type(self.quantize)):
            self.quantize = tm["quantize"]
        au = s.get("auto") if isinstance(s.get("auto"), dict) else {}
        self.auto_every = num(au.get("every"), 0.1, 10_000.0, self.auto_every)
        self.auto_unit = int(num(au.get("unit"), 0, 2, self.auto_unit))
        main = s.get("source")
        if isinstance(main, dict) and isinstance(main.get("kind"), str):
            self.choose_source("main", main if main["kind"] != "test" else {"kind": "test"})
        for slot, desc in enumerate((s.get("extra_sources") or [])[:3] if isinstance(s.get("extra_sources"), list) else []):
            if isinstance(desc, dict) and isinstance(desc.get("kind", "none"), str):
                self.choose_source(slot, desc if desc.get("kind", "none") != "none" else {"kind": "none"})

    def project_action(self, action, arg=None):
        """New / Open / a recent project - asking first if the open one has unsaved changes."""
        if self.project_dirty and action != "save_as":
            self.project_question = (action, arg)
            return
        self.do_project_action(action, arg)

    def do_project_action(self, action, arg=None):
        if action == "new":
            self.new_project()
        elif action == "open":
            self.ask_open_project()
        elif action == "recent" and arg:
            if os.path.exists(arg):
                self.open_project(arg)
            else:
                self.project["recent"] = [r for r in self.project["recent"] if r != arg]
                self.save_project_state()
                self.flash(f"'{PJ.name_of(arg)}' isn't there any more (moved or deleted?)", 5)

    def answer_project_question(self, answer):
        """The "Save changes first?" question: save, dont, or cancel."""
        question, self.project_question = self.project_question, None
        if not question or answer == "cancel":
            return
        if answer == "save":
            if self.project["path"] is None:   # untitled: name it first, then carry on
                self.after_save = question
                self.ask_save_project_as()
                return
            if not self.save_project():
                return
        self.do_project_action(*question)

    def ask_open_project(self):
        self.share_dialog = ("open_project", pfd.open_file(
            "Open project", PROJECTS_DIR if os.path.isdir(PROJECTS_DIR) else os.path.expanduser("~"),
            ["LumaTRX projects (and playlists)",
             f"*{PJ.PROJECT_EXT} *{self.PLAYLIST_EXT} *{self.OLD_PLAYLIST_EXT}", "All files", "*"]), None)

    def ask_save_project_as(self):
        os.makedirs(PROJECTS_DIR, exist_ok=True)
        name = (self.project_name() if self.project["path"] else
                PJ.next_numbered(PROJECTS_DIR, "Playlist", PJ.PROJECT_EXT))   # untitled: Playlist 1, 2...
        default = os.path.join(PROJECTS_DIR, PJ.safe_name(name, "Playlist") + PJ.PROJECT_EXT)
        self.share_dialog = ("save_project", pfd.save_file("Save project as", default,
                                                           ["LumaTRX project", "*" + PJ.PROJECT_EXT]), None)

    def look_package(self, name):
        with open(os.path.join(PRESET_DIR, name + ".json")) as fh:
            pkg = dict(name=name, look=json.load(fh), meta=self.look_meta.get(name, {}))
        try:
            with open(self.thumb_path(name), "rb") as fh:
                pkg["thumb"] = base64.b64encode(fh.read()).decode("ascii")
        except OSError:
            pass
        return pkg

    def export_looks(self, path, names=None):
        """Write one look (names = [one]) or the whole playlist (names None) to a file; returns how many."""
        names = list(self.playlist) if names is None else names
        looks = [self.look_package(n) for n in names
                 if os.path.exists(os.path.join(PRESET_DIR, n + ".json"))]
        if names is not None and len(names) == 1 and looks:
            data = dict(lumatrx="look", version=1, **looks[0])
        else:
            data = dict(lumatrx="playlist", version=1, looks=looks)
        save_json(path, data)
        return len(looks)

    def open_files(self, paths, library_folder=None, double_click=False):
        """LumaTRX look, playlist and project files from outside. A project opens (asking first if this one has
        unsaved changes). Looks and playlists:
        - double-clicked in Explorer: into the Looks library (not in a folder; a name already there is left
          alone) and the library window opens - or, for one of the library's own files, it just opens there;
        - dropped on the Looks library (library_folder: "" = not in a folder, else a folder's name): into it;
        - File > Import, or dropped anywhere else: the end of the playlist, and into the library unless a look of
          that name is already there."""
        added, in_lib, known = [], [], []
        for p in paths:
            kind = opener.kind_of(p)
            try:
                if kind is None:
                    self.flash(f"'{os.path.basename(p)}' isn't a LumaTRX look, playlist or project", 5)
                elif kind == "project":
                    self.project_action("recent", p)
                elif library_folder is not None:
                    in_lib += PJ.import_to_library(p, LIBRARY_DIR, library_folder)
                elif double_click:
                    where = PJ.in_library_dir(p, LIBRARY_DIR)
                    if where is not None:   # already one of the library's files: show it there
                        known.append(PJ.name_of(p))
                        self.reveal_library = where
                    else:
                        new = PJ.import_to_library(p, LIBRARY_DIR, "", skip_existing=True)
                        in_lib += new
                        known += [] if new else [PJ.name_of(p)]
                        self.reveal_library = ""
                else:
                    added += self.import_looks(p)
                    in_lib += PJ.import_to_library(p, LIBRARY_DIR, "", skip_existing=True)
            except (OSError, ValueError) as e:
                self.flash(f"Couldn't open {os.path.basename(p)}: {e}", 6)
        listed = lambda names: f"{', '.join(names[:4])}{'...' if len(names) > 4 else ''}"
        if added:
            self.check_project()
            self.flash(f"Added {listed(added)} to the playlist"
                       + (" and the Looks library" if in_lib else " (already in the Looks library)"), 5)
        elif in_lib:
            self.flash(f"Put {listed(in_lib)} into the Looks library"
                       + (f" ('{library_folder}')" if library_folder else ""), 5)
        elif known:
            self.flash(f"{listed(known)} {'is' if len(known) == 1 else 'are'} already in the Looks library", 4)
        return added, in_lib

    def import_looks(self, path):
        """Add the look(s) in a .lumatrx-look / .lumatrx-playlist file to the end of the playlist. Names that are
        already taken get a number, so nothing of yours is overwritten. Returns the names added."""
        with open(path, encoding="utf8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError("not a LumaTRX look or playlist file")
        kind = data.get("lumatrx", data.get("lumoria"))   # files from before the rename (Lumoria) open too
        if kind == "look":
            looks = [data]
        elif kind == "playlist":
            looks = data.get("looks", []) if isinstance(data.get("looks"), list) else []
        elif isinstance(data, dict) and "effects" in data:   # a bare look file from a presets folder
            looks = [dict(name=os.path.splitext(os.path.basename(path))[0], look=data, meta={})]
        else:
            raise ValueError("not a LumaTRX look or playlist file")
        return self.add_packages(looks)

    def add_packages(self, looks):
        """Add looks (name, look, meta, thumb packages) to the end of the playlist; names already taken get a
        number, so nothing is overwritten. Returns the names added."""
        added = []
        for pkg in looks:
            if not isinstance(pkg, dict):
                continue
            try:
                look = clean_look(pkg.get("look"))
            except ValueError:
                continue
            if not look["effects"]:
                continue
            base = "".join(c for c in str(pkg.get("name", "Look")) if c.isalnum() or c in " -_").strip() or "Look"
            name, k = base, 2
            while os.path.exists(os.path.join(PRESET_DIR, name + ".json")) or name in added:
                name, k = f"{base} ({k})", k + 1
            save_json(os.path.join(PRESET_DIR, name + ".json"), look)
            thumb = clean_thumb(pkg.get("thumb"))
            if thumb:
                try:
                    with open(self.thumb_path(name), "wb") as fh:
                        fh.write(thumb)
                except OSError:
                    pass
            self.playlist.append(name)
            meta = clean_meta(pkg.get("meta"))
            if meta:
                self.look_meta[name] = {**self.meta(name), **meta}
            added.append(name)
        self.save_playlist()
        return added

    # sample looks shipped with LumaTRX (samples/: look + thumbnail), in the order they're offered
    SAMPLES = ["Neon Lines", "Kaleido Dream", "Warp Speed", "Comic Book", "Matrix", "Old Film", "Ember Storm",
               "Glitch VHS"]

    def samples_missing(self):
        return [n for n in self.SAMPLES if n not in self.playlist
                and os.path.exists(os.path.join(HERE, "samples", n + ".json"))]

    def add_samples(self):
        """Add the sample looks that aren't in the playlist yet (with their thumbnails); returns how many."""
        added = self.samples_missing()
        for name in added:
            for ext in (".json", ".png"):
                src = os.path.join(HERE, "samples", name + ext)
                if os.path.exists(src):
                    shutil.copyfile(src, os.path.join(PRESET_DIR, name + ext))
            self.playlist.append(name)
        if added:
            self.save_playlist()
        return len(added)

    def ask_export(self, names=None):
        """Save dialog for one look (names = [it]) or the playlist (None); the answer is handled in process."""
        one = names is not None and len(names) == 1
        ext = self.LOOK_EXT if one else self.PLAYLIST_EXT
        default = os.path.join(os.path.expanduser("~"), "Documents", (names[0] if one else "LumaTRX playlist") + ext)
        kind = "LumaTRX look" if one else "LumaTRX playlist"
        self.share_dialog = ("export", pfd.save_file(f"Export {'look' if one else 'playlist'}", default,
                                                     [kind, "*" + ext]), (names, ext))

    def ask_import(self):
        self.share_dialog = ("import", pfd.open_file(
            "Import looks or a playlist", os.path.join(os.path.expanduser("~"), "Documents"),
            ["LumaTRX looks and playlists",
             f"*{self.LOOK_EXT} *{self.PLAYLIST_EXT} *{self.OLD_LOOK_EXT} *{self.OLD_PLAYLIST_EXT}", "All files", "*"],
            pfd.opt.multiselect), None)

    def finish_share_dialog(self):
        if not (self.share_dialog and self.share_dialog[1].ready()):
            return
        (action, dialog, extra), self.share_dialog = self.share_dialog, None
        result = dialog.result()
        try:
            if action == "export" and result:
                names, ext = extra
                path = result if result.lower().endswith(ext) else result + ext
                n = self.export_looks(path, names)
                self.flash(f"Exported {n} look{'s' if n != 1 else ''} to {os.path.basename(path)}", 4)
            elif action == "open_project" and result:
                self.open_project(result[0])
            elif action == "save_project":
                if result:
                    path = result if result.lower().endswith(PJ.PROJECT_EXT) else result + PJ.PROJECT_EXT
                    if self.save_project(path) and self.after_save:
                        self.do_project_action(*self.after_save)
                self.after_save = None
            elif action == "import" and result:   # into the playlist, and the library if they're not there yet
                self.open_files(result)
        except (OSError, ValueError) as e:
            self.flash(f"{'Export' if action == 'export' else 'Import'} failed: {e}", 6)

    def pick_file(self, target, kind):
        filters = (["Video", "*.mp4 *.mov *.mkv *.avi *.webm *.wmv *.m4v", "All files", "*"] if kind == "video"
                   else ["Image", "*.png *.jpg *.jpeg *.bmp *.webp *.tif *.tiff", "All files", "*"])
        self.file_dialog = (target, kind, pfd.open_file(f"Choose {'a video' if kind == 'video' else 'an image'}",
                                                        os.path.expanduser("~") if FROZEN else HERE, filters))

    def set_source(self, src, label):
        if self.source:
            self.source.close()
        self.source, self.source_label = src, label
        if self.segmenter:
            self.segmenter.reset()

    def make_main(self, slot):
        """Make Source 2-4 (slot 0-2) the main source: the two swap places (each keeps running, with its crop and
        person mask setting), and the new one comes in with the Transitions setting (Dissolve / Grow / Cut and its
        time), over the old one's last picture."""
        desc = self.extra_desc[slot]
        if desc.get("kind", "none") == "none":
            self.flash(f"Pick something for Source {slot + 2} first", 3)
            return
        if self.cropping and self.cropping["target"] in ("main", slot):
            self.cropping = None
        self.pipe.start_source_fade(glfw.get_time(), self.pipe.trans_secs, self.pipe.transition)
        old_src, old_desc = self.source, self.source_desc
        self.source, self.source_desc = self.extra[slot], desc
        if self.source is not None:
            self.source.paused = False   # it may have been resting while no layer showed it
        self.source_label = describe(desc)
        self.flip_preview = desc.get("kind") == "camera"
        if old_desc.get("kind") == "test":   # the test pattern isn't a Source 2-4 choice: that slot is left empty
            old_src, old_desc = None, {"kind": "none"}
        self.extra[slot], self.extra_desc[slot] = old_src, old_desc
        if old_src is not None:
            old_src.paused = False
        self.pipe.upload_media(slot, None)   # its picture comes from its new source from the next frame
        for src in (self.source, old_src):   # both send their picture again, to their new places
            if src is not None and hasattr(src, "resend"):
                src.resend()
        if self.segmenter:
            self.segmenter.reset()
        if self.slot_segs[slot] is not None:
            self.slot_segs[slot].reset()
        self.flash(f"Main source: {self.source_label}", 2)

    def set_resolution(self, idx):
        self.res_idx = idx
        _, w, h = RESOLUTIONS[idx]
        self.pipe.resize(w, h)
        if self.vcam:  # virtual camera size is fixed at start, so restart it
            self.toggle_vcam()
            self.toggle_vcam()

    def toggle_spout(self, on=None):
        """Start or stop the Spout sender "LumaTRX" (OBS with the Spout2 plugin, Resolume, TouchDesigner...)."""
        on = self.spout is None if on is None else on
        if not on and self.spout:
            self.spout.close()
            self.spout = None
        elif on and self.spout is None:
            try:
                import spout
                self.spout = spout.SpoutSender("LumaTRX")
            except Exception as e:
                self.flash(f"Spout failed: {e}", 8)

    def toggle_record(self):
        """Start or stop recording the output to a video file (Settings > Output: folder, format, rate)."""
        rec = self.recorder
        if rec.recording:
            self.audio.tap = None
            path = rec.stop()
            lost_s = (getattr(self.audio.stream, "lost_frames", 0) - self.rec_lost0) / max(self.audio.rate, 1)
            gone = max(lost_s, rec.padded)   # sound that didn't arrive in time: filled with silence, so it stays in sync
            self.flash(f"Saved {os.path.basename(path)} ({rec.seconds():.0f} s)"
                       + (f", {rec.dropped} frames skipped" if rec.dropped > 10 else "")
                       + (f". {gone * 1000:.0f} ms of sound didn't arrive in time (filled with silence, so it stays "
                          f"in sync)" if gone >= 0.05 else ""), 8 if gone >= 0.05 else 5)
            if gone >= 0.05:
                print(f"[record] {gone:.3f} s of sound filled with silence ({path})", flush=True)
            return
        self.rec_lost0 = getattr(self.audio.stream, "lost_frames", 0)
        self.pipe.out_full = [False, False]   # nothing left over from the last recording
        sound = (self.audio.rate, self.audio.channels) if self.rec_sound and self.audio.stream else None
        rec.start(self.rec_folder, self.pipe.size, self.rec_fps, self.rec_format, sound)
        self.audio.tap = rec.push_sound if sound else None
        note = "" if sound or not self.rec_sound else " (no sound: pick an audio input under Audio)"
        self.flash(f"Recording to {os.path.basename(rec.path)}{note}", 4 if note else 2)

    def toggle_vcam(self):
        if self.vcam:
            self.vcam.close()
            self.vcam = None
            return
        try:
            self.vcam = VirtualCam(*self.pipe.size)
        except Exception as e:
            self.flash(f"Virtual camera failed: {e}\n(Stop OBS's own 'Start Virtual Camera' first.)", 8)

    # --- effect chain
    def add_effect(self, f, into=None):
        """Add (or re-enable) an effect at the end of a chain: the top level, or a group's children."""
        dest = self.pipe.order if into is None else into
        if self.pipe.container_of(f) is not dest:
            if self.pipe.container_of(f) is None:
                f.mix = 0.0
            # the eraser sets the stage (new background), so everything else should run after it - but after the
            # layers that place the sources, so it has someone to cut out (a look starting from black has only those)
            at = None
            if f.place_first:
                at = 0
                for k, it in enumerate(dest):
                    if not it.removing and (it.source >= 0 if isinstance(it, Group) else it.id.startswith("media_")):
                        at = k + 1
            self.pipe.move_item(f, dest, at)
        f.on, f.removing = True, False

    # --- unexpected closes
    def last_crash(self):
        """The last error in crash.log, if it was written during the run that didn't close properly."""
        path = os.path.join(DATA, "crash.log")
        try:
            if os.path.getmtime(path) < os.path.getmtime(RUNNING_FILE):
                return ""
            with open(path, encoding="utf8") as fh:
                lines = [l.strip() for l in fh if l.strip()]
            return lines[-1][:160] if lines else ""
        except OSError:
            return ""

    def answer_restore(self, restore):
        """The user's answer to "restore the last setup?" after an unexpected close."""
        data, self.held_session = self.held_session, None
        if restore and data:
            self.apply_look(data)
            self.start_timeline(data.get("timeline"))
        self.unclean = False

    def clean_exit(self):
        try:
            os.remove(RUNNING_FILE)
        except OSError:
            pass

    # --- undo / redo: the effect chain (effects, groups, every setting), what the look starts from, the sources
    # (and each one's AI mask) and the playlist's order - snapshotted once a change settles
    UNDO_STEPS = 100

    def chain_state(self):
        def strip(e):   # opening/closing a card isn't worth an undo step
            e = {k: v for k, v in e.items() if k != "expanded"}
            if "children" in e:
                e["children"] = [strip(c) for c in e["children"]]
            return e
        return json.dumps(dict(chain=[strip(self.item_to_dict(f)) for f in self.pipe.order if not f.removing],
                               start=self.pipe.start_black,
                               sources=[self.source_desc] + list(self.extra_desc),
                               playlist=list(self.playlist)), sort_keys=True)

    def apply_undo_state(self, state):
        """Put a snapshot back - only the parts that differ, so undoing an effect tweak never reopens a camera."""
        data = json.loads(state)
        if isinstance(data, list):   # (a chain-only snapshot)
            data = dict(chain=data)
        self.apply_look(dict(version=2, effects=data.get("chain", []),
                             **({"start": "black"} if data.get("start") else {})))
        sources = data.get("sources")
        if isinstance(sources, list) and len(sources) == 4:
            for target, desc in zip(["main", 0, 1, 2], sources):
                _src, now = self.source_of(target)
                if isinstance(desc, dict) and desc != now:
                    self.choose_source(target, dict(desc))
        order = data.get("playlist")
        if isinstance(order, list) and order != self.playlist:   # (looks deleted since stay deleted: Recently deleted)
            kept = [n for n in order if n in self.playlist]
            self.playlist = kept + [n for n in self.playlist if n not in kept]
            self.save_playlist()

    def track_undo(self, t, force=False):
        """Record a step once the chain has stopped changing for half a second (a knob turned, a slider dragged
        or a look loaded is one step, not hundreds). force: record any change right now."""
        if not force and t - self.undo_t < 0.25:
            return
        self.undo_t = t
        cur = self.chain_state()
        if cur != self.undo_pending:
            self.undo_pending, self.undo_pending_t = cur, t
            if not force:
                return
        if cur != self.undo_committed and (force or t - self.undo_pending_t >= 0.5):
            self.undo_stack = (self.undo_stack + [self.undo_committed])[-self.UNDO_STEPS:]
            self.redo_stack.clear()
            self.undo_committed = cur

    def undo(self, redo=False):
        self.track_undo(glfw.get_time(), force=True)
        src, dst = (self.redo_stack, self.undo_stack) if redo else (self.undo_stack, self.redo_stack)
        if not src:
            self.flash("Nothing to redo" if redo else "Nothing to undo", 1.5)
            return
        dst.append(self.undo_committed)
        state = src.pop()
        self.apply_undo_state(state)
        for g in walk(self.pipe.order):   # rebuilt groups shouldn't fade in again
            if isinstance(g, Group) and g.on:
                g.mix = 1.0
        self.undo_committed = self.undo_pending = state
        self.current_preset = None
        self.flash(("Redo" if redo else "Undo") + f"  ({len(self.undo_stack)} back, {len(self.redo_stack)} forward)", 1.2)

    # --- MIDI
    def load_midi_map(self):
        try:
            with open(MIDI_FILE) as fh:
                return [m for m in json.load(fh) if len(m.get("src", [])) == 3 and len(m.get("target", [])) == 2
                        and m["target"] != ["app", "wave"]]   # Wave speed: retired with Wave mode
        except (OSError, ValueError, AttributeError):
            return []

    def save_midi_map(self):
        try:
            save_json(MIDI_FILE, self.midi_map)
        except OSError:
            pass

    def load_light_ports(self):
        try:
            with open(MIDI_OUT_FILE) as fh:
                return [n for n in json.load(fh).get("lights", []) if isinstance(n, str)]
        except (OSError, ValueError, AttributeError):
            return []

    MIDI_CHECK_SECS = 2.0   # how often the list of MIDI ports is looked at (controllers plugged / unplugged)

    def watch_devices(self, t):
        """Sound and MIDI devices that come and go: the audio input reconnects by itself (AudioAnalyzer.check), and
        MIDI controllers are reopened when the ports change, so pads and knobs carry on after a re-plug."""
        change = self.audio.check()
        if change == "lost":
            self.flash(f"Audio input {self.audio.lost} stopped - reconnecting (effects don't react to sound meanwhile)", 6)
        elif change == "back":
            self.flash(f"Audio input {self.audio.device_name} is back", 3)
        if t - getattr(self, "midi_check_t", -1e9) < self.MIDI_CHECK_SECS:
            return
        self.midi_check_t = t
        try:
            names = midi.list_ports()
        except Exception:
            return
        have = [n for n, _h, _e in self.midi.ports]
        if names == have:
            return
        gone = [n for n in have if n not in names]
        new = [n for n in names if n not in have]
        try:
            self.midi.open_all()
        except Exception:
            return
        self.rescan_midi_out()
        if new:
            self.flash(f"MIDI connected: {', '.join(new)}", 3)
        elif gone:
            self.flash(f"MIDI disconnected: {', '.join(gone)} - it's picked up again when it's plugged back in", 5)

    def rescan_midi_out(self):
        """List the MIDI outputs again and reopen the ones ticked for button lights."""
        self.lights_off()
        try:
            self.out_names = midi.list_out_ports()
            self.midi_out.open(self.light_ports)
        except Exception as e:   # no MIDI system: the rest of the app doesn't need it
            print(f"[LumaTRX] MIDI output unavailable: {e}", flush=True)

    def set_light_port(self, name, on):
        """Tick or untick an output port for button lights (Settings > MIDI); remembered by its name."""
        self.lights_off()
        self.light_ports = [n for n in self.light_ports if n != name] + ([name] if on else [])
        try:
            save_json(MIDI_OUT_FILE, dict(lights=self.light_ports))
        except OSError:
            pass
        self.midi_out.open(self.light_ports)
        self.lights_sent = {}   # everything is sent afresh to the newly opened ports

    def midi_lit(self, target):
        """Whether a linked control's button light should be on, or None for controls without a light
        (knobs, faders and one-shot buttons)."""
        scope, key = target
        if scope == "look":
            return self.current_preset == key
        if scope == "app":
            return {"play": lambda: bool(self.auto_mode), "record": lambda: self.recorder.recording,
                    "take": lambda: bool(self.cued or self.xf_live), "blackout": lambda: self.pipe.blackout,
                    "outro": lambda: bool(self.leaving)}.get(key, lambda: None)()
        c = self.midi_control(target)
        return bool(c[3]()) if c and c[0] == "toggle" else None

    def midi_feedback(self):
        """Light the controller's buttons to match what they switch: sends a note-on (127 lit, 0 dark) or a CC
        (127 / 0), the same kind and number the button sends, and only when a light changes."""
        if not self.midi_out.active:
            return
        now = {}
        for m in self.midi_map:
            lit = self.midi_lit(tuple(m["target"]))
            if lit is not None:
                now[tuple(m["src"])] = 127 if lit else 0
        for src in [s for s in self.lights_sent if s not in now]:   # unlinked: its light goes out, then forgotten
            if self.lights_sent.pop(src):
                self.midi_out.send(*src, 0)
        for src, val in now.items():
            if self.lights_sent.get(src) != val:
                self.midi_out.send(*src, val)
                self.lights_sent[src] = val

    def lights_off(self):
        for src, val in self.lights_sent.items():
            if val:
                self.midi_out.send(*src, 0)
        self.lights_sent = {}

    def midi_binding(self, target):
        """The MIDI source linked to a control, or None."""
        return next((m["src"] for m in self.midi_map if m["target"] == list(target)), None)

    @staticmethod
    def midi_name(src):
        kind, ch, num = src
        return f"{'CC' if kind == 'cc' else 'Note'} {num}" + (f" ch{ch}" if ch != 1 else "")

    def midi_control(self, target):
        """What a mappable control is: (kind, lo, hi, get, set or fire, label), or None if it doesn't exist.
        target = (scope, key): an effect id ("edges", "edges#2") with amt / opacity / speed / p<i> / opt<i> /
        on / xs / xr / cx / cy (Scale, Rotate, Centre x and y) / mod (its music switch) / auto_<key> (pause or
        resume that slider's automation); "app" with gain / ttime / prev / next / play / random / clear / tap /
        record / resync; or "look" with a look's name."""
        scope, key = target
        p = self.pipe
        if scope == "look":
            return ("trigger", 0, 1, None, lambda: self.load_preset(key), f"Look '{key}'") \
                if key in self.playlist else None
        if scope == "app":
            def play():
                self.auto_progress = 0.0
                self.auto_mode = AUTO_OFF if self.auto_mode else (self.auto_kind_last or AUTO_PLAYLIST)
            return {
                "gain": ("range", 0.2, 3.0, lambda: self.gain, lambda v: setattr(self, "gain", v), "Audio sensitivity"),
                "ttime": ("range", 0.1, 5.0, lambda: p.trans_time, lambda v: setattr(p, "trans_time", v),
                          "Transition time"),
                "prev": ("trigger", 0, 1, None, lambda: self.playlist_step(-1), "Previous look"),
                "next": ("trigger", 0, 1, None, lambda: self.playlist_step(1), "Next look"),
                "play": ("trigger", 0, 1, None, play, "Play / pause"),
                "random": ("trigger", 0, 1, None, self.randomize, "Random look"),
                "clear": ("trigger", 0, 1, None, self.clear, "Clear all effects"),
                "tap": ("trigger", 0, 1, None, lambda: self.tempo.tap(glfw.get_time()), "Tap tempo"),
                "xfade": ("range", 0.0, 1.0, lambda: self.xfader, self.set_xfader, "Crossfader"),
                "take": ("trigger", 0, 1, None, self.take, "Take (bring the cued look on)"),
                "outro": ("trigger", 0, 1, None, lambda: self.go_outro(), "Outro (the look leaves through its outro now)"),
                "cue_next": ("trigger", 0, 1, None, lambda: self.cue_step(1), "Cue next look"),
                "cue_prev": ("trigger", 0, 1, None, lambda: self.cue_step(-1), "Cue previous look"),
                "record": ("trigger", 0, 1, None, self.toggle_record, "Record on / off"),
                "resync": ("trigger", 0, 1, None, lambda: self.resync_bar(), "Beat 1 (re-sync bar)"),
                "main2": ("trigger", 0, 1, None, lambda: self.make_main(0), "Swap Source 2 into Source 1"),
                "main3": ("trigger", 0, 1, None, lambda: self.make_main(1), "Swap Source 3 into Source 1"),
                "main4": ("trigger", 0, 1, None, lambda: self.make_main(2), "Swap Source 4 into Source 1"),
                "blackout": ("toggle", 0, 1, lambda: p.blackout, lambda v: self.toggle_blackout(bool(v)),
                             "Blackout (fade the output to black / back)"),
                "safe": ("trigger", 0, 1, None, lambda: self.go_safe(), "Safe look (bring it on now)"),
                "tl_record": ("toggle", 0, 1, lambda: self.tl_recording, lambda v: self.set_tl_recording(v),
                              "Record into the look's timeline"),
            }.get(key)
        f = next((f for f in p.effects if f.id == scope), None)
        if f is None:
            return None
        def attr(name, lo, hi, label):
            return ("range", lo, hi, lambda: getattr(f, name), lambda v: setattr(f, name, v), f"{f.name} · {label}")
        if key == "amt":
            return attr("amt", 0.0, 1.0, f.amt_label or "Amount")
        if key == "opacity":
            return attr("opacity", 0.0, 1.0, "Opacity")
        if key == "speed":
            return attr("speed", -3.0, 3.0, "Speed")
        if key == "on":
            return ("toggle", 0, 1, lambda: f.on, lambda v: setattr(f, "on", v), f"{f.name} · On/off")
        if key == "mod":
            return ("toggle", 0, 1, lambda: f.mod == MOD_AUDIO,
                    lambda v: setattr(f, "mod", MOD_AUDIO if v else MOD_OFF), f"{f.name} · Music on/off")
        if key == "xs" and f.xform:   # a knob runs along the slider's log scale, so 1x sits near the middle
            lo, hi = math.log(0.1), math.log(8.0)
            return ("range", 0.0, 1.0, lambda: (math.log(max(f.xs, 0.1)) - lo) / (hi - lo),
                    lambda v: setattr(f, "xs", math.exp(lo + (hi - lo) * v)), f"{f.name} · Scale")
        if key == "xr" and f.xform:
            return attr("xr", -360.0, 360.0, "Rotate")
        if key in ("cx", "cy") and f.has_centre:
            i = key == "cy"
            def put_centre(v):
                f.centre = list(f.centre)
                f.centre[i] = v
                if "centre" in f.autos:   # floating: it moves the point it floats round, as the slider does
                    base = list(f.autos["centre"].get("base", [0.5, 0.5]))
                    base[i] = v
                    f.autos["centre"]["base"] = base
            return ("range", 0.0, 1.0, lambda: f.centre[i], put_centre, f"{f.name} · Centre {'y' if i else 'x'}")
        if key[:5] == "auto_" and self.automatable(f, key[5:]):
            k = key[5:]
            def put_auto(v):
                if k in f.autos:   # pausing keeps every setting; with no automation set up there's nothing to do
                    f.autos[k]["paused"] = not v
            name = {"amt": f.amt_label or "Amount", "opacity": "Opacity", "speed": "Speed", "xs": "Scale",
                    "xr": "Rotate", "centre": "Centre"}.get(k) or f.params[int(k[1:])][0]
            return ("toggle", 0, 1, lambda: k in f.autos and not f.autos[k].get("paused"), put_auto,
                    f"{f.name} · {name} automation")
        if key[:1] == "p" and key[1:].isdigit() and int(key[1:]) < len(f.params):
            j = int(key[1:])
            name, _d, lo, hi, _fmt = f.params[j]
            return ("range", lo, hi, lambda: f.pvals[j], lambda v: f.pvals.__setitem__(j, v), f"{f.name} · {name}")
        if key[:3] == "opt" and key[3:].isdigit() and int(key[3:]) < len(f.options):
            j = int(key[3:])
            name, choices, _d = f.options[j]
            return ("index", 0, len(choices) - 1, lambda: f.opts[j], lambda v: f.opts.__setitem__(j, v),
                    f"{f.name} · {name}")
        return None

    @staticmethod
    def automatable(f, key):
        """Whether f has a slider with this key that can move on its own."""
        if key in ("amt", "opacity"):
            return True
        if key == "speed":
            return f.has_speed
        if key in ("xs", "xr"):
            return f.xform
        if key == "centre":
            return f.has_centre
        return key[:1] == "p" and key[1:].isdigit() and int(key[1:]) < len(f.params)

    def handle_midi(self, msg, t):
        kind, ch, num, val = msg
        if kind in ("clock", "start", "continue", "stop"):   # a DAW's tempo (see tempo.py)
            if kind == "clock":
                self.tempo.midi_clock(val, t)
            elif kind == "start":
                self.tempo.midi_start()
            elif kind == "continue":
                self.tempo.clock_running = True
            else:
                self.tempo.midi_stop()
            return
        src = [kind, ch, num]
        self.midi_seen = t
        prev = self.midi_cc.get(tuple(src), 0)
        self.midi_cc[tuple(src)] = val
        if self.midi_learn:
            if self.learn_target is not None and (kind == "cc" or val > 0):
                target = list(self.learn_target)
                self.midi_map = [m for m in self.midi_map if m["src"] != src and m["target"] != target]
                self.midi_map.append(dict(src=src, target=target))
                self.save_midi_map()
                c = self.midi_control(self.learn_target)
                self.flash(f"MIDI: {self.midi_name(src)}  ->  {c[5] if c else target}", 3)
                self.learn_target = None
            return
        for m in self.midi_map:
            if m["src"] != src or (c := self.midi_control(tuple(m["target"]))) is None:
                continue
            ctl, lo, hi, get, put, _label = c
            pressed = val > 0 if kind == "note" else (prev < 64 <= val)
            if ctl == "range":
                if kind == "cc":
                    put(lo + (hi - lo) * val / 127)
                elif val > 0:
                    put(lo + (hi - lo) * val / 127)   # pads: velocity sets the value
            elif ctl == "index":
                if kind == "cc":
                    put(min(hi, val * (hi + 1) // 128))
                elif val > 0:
                    put((get() + 1) % (hi + 1))      # pads step through the choices
            elif ctl == "toggle":
                if kind == "cc":
                    put(val >= 64)
                elif val > 0:
                    put(not get())
            elif ctl == "trigger" and pressed:
                put()
            if self.tl_recording and ctl == "range" and get is not None:   # armed: it writes its lane
                fx = next((x for x in walk(self.pipe.order) if not isinstance(x, Group) and x.id == m["target"][0]
                           and not x.removing), None)
                if fx is not None:
                    self.record_value(fx, m["target"][1], get(), t)
            elif tuple(m["target"]) in self.lane_keys:   # a slider the look's timeline moves: yours for now
                self.lane_takeover(m["target"][0], m["target"][1], t)
            if m["target"][0] not in ("app", "look"):
                self.current_preset = None

    def covers(self, f):
        """How f hides the picture coming into it: "redraws" (see effects.REDRAWS), "covers" (a full-frame
        Media Layer), "smears" (strong Trails: mostly its own memory, so brief things fade into it) or None."""
        if isinstance(f, Group) or not f.on or f.removing:
            return None
        if f.kind == "trails" and f.opts[0] == 0 and f.amt >= 0.8 and f.opacity >= 0.95:
            return "smears"
        if f.opacity < 0.95 or f.blend or f.target or f.mod:   # partial, blended or limited: others still show
            return None
        r = E.REDRAWS.get(f.kind)
        if r and f.opts[r[0]] in r[1] and (not r[2] or f.amt >= 0.9):
            return "redraws"
        if f.kind.startswith("media_") and f.opts[1] == 0 and f.amt >= 0.99:
            return "covers"
        return None

    def covered_by(self, item, container):
        """The first effect after item in its list that hides it (see covers), or None."""
        for later in container[container.index(item) + 1:]:
            if self.covers(later):
                return later
        return None

    def duplicate_effect(self, f):
        """An independent copy of f, with the same settings, placed right after it."""
        c = self.pipe.new_copy(self.pipe.lib_i, f.kind)
        c.copy_settings(f)
        dest = self.pipe.container_of(f)
        dest.insert(dest.index(f) + 1, c)
        c.on, c.mix, c.removing = True, 0.0, False
        self.current_preset = None
        return c

    def new_group(self, into=None):
        g = Group()
        (self.pipe.order if into is None else into).append(g)
        self.pipe.alloc_group(g)
        return g

    def remove_effect(self, f):
        f.on, f.removing = False, True   # the pipeline drops it once faded out
        if self.picking is f:
            self.picking = None

    def randomize(self):
        picks = random.sample([f for f in self.pipe.effects if f.copy_no == 1], random.randint(2, 4))
        for f in self.pipe.order:
            if f not in picks:
                self.remove_effect(f)
        for f in picks:
            f.amt = random.uniform(.2, .9)
            f.mod = random.choice((MOD_OFF, MOD_AUDIO))
            self.add_effect(f)
        self.current_preset = None

    def clear(self):
        for f in self.pipe.order:
            self.remove_effect(f)
        self.current_preset = None

    # --- looks: the chain as JSON
    def item_to_dict(self, f):
        if isinstance(f, Group):
            return dict(group=True, name=f.name, on=f.on, opacity=f.opacity, blend=f.blend, target=f.target,
                        expanded=f.expanded, source=f.source, size=f.size, centre=f.centre, fit=f.fit,
                        rotate=f.rotate, rounded=f.rounded, border=f.border, cutout=f.cutout,
                        children=[self.item_to_dict(c) for c in f.children if not c.removing])
        return dict(id=f.id, on=f.on, amt=f.amt, mod=f.mod, opacity=f.opacity, blend=f.blend,
                    centre=f.centre, opts=f.opts, params=f.pvals, speed=f.speed,
                    target=f.target, expanded=f.expanded, colours=f.colours, keep_out=f.keep_out, autos=f.autos,
                    listen=f.listen, listen_name=f.listen_name, rng=f.rng, resp=f.resp, char=f.char, mresp=f.mresp, xs=f.xs, xr=f.xr,
                    pick=f.pick, chosen=f.chosen)

    def item_from_dict(self, e, by_id, used):
        """Build a chain item from a look; effects are reused objects (one of each exists)."""
        if e.get("group"):
            g = Group(e.get("name"))
            g.on, g.opacity, g.blend = e.get("on", True), e.get("opacity", 1.0), e.get("blend", 0)
            g.target, g.expanded = e.get("target", 0), e.get("expanded", True)
            g.tw = target_weights(g.target)
            g.source, g.size, g.fit = e.get("source", -1), e.get("size", 0.6), e.get("fit", 1)
            g.centre = list(e.get("centre", [0.5, 0.5]))
            g.rotate, g.rounded, g.border = e.get("rotate", 0.0), e.get("rounded", 0.0), e.get("border", 0.0)
            g.cutout = e.get("cutout", False)
            g.children = [c for c in (self.item_from_dict(x, by_id, used) for x in e.get("children", [])) if c]
            self.pipe.alloc_group(g)
            return g
        f = by_id.get(e["id"])
        if f is None or f in used:
            return None
        used.add(f)
        if self.pipe.container_of(f) is None:
            f.mix = 0.0
        f.on, f.removing, f.amt = e["on"], False, e["amt"]
        f.expanded = e.get("expanded", f.expanded)
        f.mod = e.get("mod", MOD_AUDIO if e.get("react") else MOD_OFF)
        f.opacity = e.get("opacity", 1.0)
        f.blend = min(e.get("blend", 0), len(E.BLEND_MODES) - 1)
        f.centre = list(e.get("centre", [0.5, 0.5]))
        saved = e.get("opts", [])
        f.opts = [min(saved[i], len(choices) - 1) if i < len(saved) else default
                  for i, (_label, choices, default) in enumerate(f.options)]
        saved = e.get("params", [])
        f.pvals = [min(hi, max(lo, saved[i])) if i < len(saved) else default
                   for i, (_label, default, lo, hi, _fmt) in enumerate(f.params)]
        f.speed = e.get("speed", 1.0)
        f.colours = [list(c) for c in e.get("colours", DEFAULT_COLOURS)]
        f.target = 0 if f.needs_mask else e.get("target", 0)
        f.tw = target_weights(f.target)   # a look arrives with its own setting, no glide
        f.keep_out = e.get("keep_out", False)
        f.autos = copy_autos(e.get("autos", {}))
        f.intro_reset = True   # a look's Intros play from the start each time it loads
        if f.mod == MOD_WAVE:   # the old Wave mode is now an automation on the Amount: same swell, more control
            f.mod = MOD_OFF
            f.autos.setdefault("amt", dict(shape=0, rate=1.0 / max(self.pipe.wave_rate, 0.01), unit=0,
                                           lo=f.amt * 0.1, hi=f.amt, phase=0.0, band=0))
        f.listen = e.get("listen") if e.get("listen") in A.SOURCE_KEYS or airloom.is_key(e.get("listen")) else None
        f.listen_name = e.get("listen_name") if isinstance(e.get("listen_name"), str) else None
        f.rng = [float(x) for x in e.get("rng", [80.0, 250.0])][:2]
        f.resp = [float(x) for x in e["resp"]][:2] if e.get("resp") else None
        f.char, f.mresp = int(e.get("char", 0)), float(e.get("mresp", 0.5))
        f.xs, f.xr = float(e.get("xs", 1.0)), float(e.get("xr", 0.0))
        f.pick, f.chosen = bool(e.get("pick", False)), [str(k) for k in e.get("chosen", [])]
        return f

    # --- auto-play
    def auto_step(self, direction=1):
        if self.auto_mode == AUTO_RANDOM:
            self.randomize()
        else:
            self.playlist_step(direction)

    def auto_timeline_step(self, t):
        """Auto-play on a look with a timeline: it stays for whole loop passes (the timeline's own count, else as many
        as fit "every"), then moves on - with an outro, the request goes in during the last pass so the pass
        finishes and the outro plays; without one, the next look comes in as the pass ends."""
        if self.leaving or len(self.playlist) < 2:   # one look only: its timeline just keeps looping
            return
        ph, tp = self.playhead, self.tempo
        ph.beats_per_bar = tp.beats_per_bar
        every, unit = self.hold_time()
        secs = ph.tl.get("unit") == "seconds"
        every_units = (tp.seconds(every, unit) if secs else
                       every / (1 if unit == 2 else tp.beats_per_bar) if unit else every * tp.bpm / 60.0 / tp.beats_per_bar)
        n_pass = timeline.loop_passes(ph.tl, every_units)
        pos, section, n = ph.where(tp.phase, t)
        a, b, _ = timeline.lane_sections(ph.tl, timeline.lead_lane(ph.tl))
        frac = (pos - a) / (b - a) if section == "loop" else 0.0
        self.auto_progress = min(1.0, (n + frac) / n_pass)
        if section != "loop":
            return
        if ph.has_outro() and n >= n_pass - 1 and frac > 0.01:   # into the last pass (not its first instant,
            self.auto_step()                                     # which would count as the end of the one before)
        elif not ph.has_outro() and n >= n_pass:
            self.auto_progress = 0.0
            self.auto_step()

    def hold_time(self):
        """How long auto-play stays on the current look: (count, unit 0 = seconds / 1 = beats)."""
        if self.auto_mode == AUTO_PLAYLIST and self.current_preset:
            m = self.meta(self.current_preset)
            if m["hold"] > 0:
                return m["hold"], m["unit"]
        return self.auto_every, self.auto_unit

    # --- cue, Take and the crossfader
    def cue(self, name):
        """Line a look up to go next (Shift-click or right-click a tile, a MIDI pad), without firing it."""
        if self.xf_live:
            self.cancel_fade()
        self.cued = name if name in self.playlist else None

    def cue_step(self, direction=1):
        """Cue the next / previous look in the playlist (from the cued one, else the one on air)."""
        if not self.playlist:
            return
        ref = self.cued or self.current_preset
        i = self.playlist.index(ref) if ref in self.playlist else -1
        self.cue(self.playlist[(i + direction) % len(self.playlist)])

    def take(self):
        """Bring the cued look on: with its own transition, on the launch beat / bar / phrase. Mid-crossfade,
        it finishes the fade from where the fader is."""
        og = self.pipe.outgoing
        if self.xf_live and og and og.get("manual"):
            secs = max(self.pipe.trans_secs, 0.2)
            og.update(manual=False, dur=secs, start=glfw.get_time() - og["p"] * secs)
            self.fade_done()
            return
        if not self.cued:
            self.flash("Cue a look first: Shift-click its tile (or right-click > Cue).", 3)
            return
        name, self.cued = self.cued, None
        self.load_preset(name)

    def set_xfader(self, v):
        self.xfader = min(1.0, max(0.0, v))

    def fade_done(self):
        """A crossfade by hand is complete: the cued look is on air. Whichever end the fader is nearer is now
        its start, so the next look comes in by moving away from it (after a full fade: the way it came back)."""
        self.xf_live, self.cued = None, None
        self.xf_dir = 1 if self.xfader < 0.5 else -1
        self.xf_armed = min(self.xfader, 1.0 - self.xfader) <= 0.02
        self.auto_progress = 0.0

    def cancel_fade(self):
        """Put the look the fader came from back on air, and set the half-faded one aside."""
        p, og = self.pipe, self.pipe.outgoing
        if og and og.get("manual"):
            for f in walk(p.order):
                f.on, f.mix, f.removing = False, 0.0, False
            p.order, p.outgoing = og["order"], None
            p.lib_i ^= 1
            for f in walk(p.order):
                f.xf_keep = False
        if self.xf_live:
            self.current_preset, self.band, self.gain = self.xf_live
        self.xf_live = None
        self.xf_armed = False   # the fader has to come back to its start before it fades again

    def crossfader_step(self):
        """Once a frame: follow the fader. Moving it off its start fades the cued look in; at the far end it's on."""
        prog = self.xfader if self.xf_dir > 0 else 1.0 - self.xfader
        if not self.xf_live:
            if prog <= 0.02:
                self.xf_armed = True
            if not (self.xf_armed and prog > 0.02 and self.cued and self.pipe.outgoing is None
                    and not self.pending_look):
                return
            name, self.xf_armed = self.cued, False
            self._load_preset(name, manual=True)   # and on to place it where the fader is, this frame
        og = self.pipe.outgoing
        if not og or not og.get("manual"):   # finished another way (Take)
            self.xf_live = None
            return
        og["p"] = min(prog, 0.999)
        if prog >= 0.98:
            og["p"] = 1.0   # the pipeline sets the old look aside on its next frame
            self.fade_done()

    def playlist_step(self, direction=1):
        if not self.playlist:
            self.flash("Save some looks to the playlist first (+ Save look).")
            return
        ref = self.leaving["name"] if self.leaving else self.current_preset   # on its way out: from where it's going
        i = self.playlist.index(ref) if ref in self.playlist else -1
        if i < 0 and direction < 0:
            i = 0
        self.load_preset(self.playlist[(i + direction) % len(self.playlist)])

    # --- presets ("looks") and the playlist
    def load_playlist(self):
        """Look names in show order; also loads each look's transition/timing into self.look_meta."""
        os.makedirs(PRESET_DIR, exist_ok=True)
        on_disk = sorted(n[:-5] for n in os.listdir(PRESET_DIR) if n.endswith(".json") and not n.startswith("_"))
        try:
            with open(PLAYLIST_FILE) as fh:
                saved = json.load(fh)
        except (OSError, ValueError):
            saved = []
        if isinstance(saved, list):   # older files were just the order
            saved = dict(order=saved, meta={})
        self.look_meta = {n: m for n, m in saved.get("meta", {}).items() if n in on_disk}
        order = saved.get("order", [])
        return [n for n in order if n in on_disk] + [n for n in on_disk if n not in order]

    def save_playlist(self):
        save_json(PLAYLIST_FILE, dict(order=self.playlist, meta=self.look_meta))

    def meta(self, name):
        """A look's own transition and timing. transition -1 / hold 0 mean 'use the defaults'."""
        return {**dict(transition=-1, fade=1.0, fade_unit=0, hold=0, unit=0), **self.look_meta.get(name, {})}

    def set_meta(self, name, **values):
        self.look_meta[name] = {**self.meta(name), **values}
        self.save_playlist()

    def save_preset(self, name):
        name = "".join(c for c in name if c.isalnum() or c in " -_").strip()
        if not name:
            return
        data = dict(version=2, band=self.band, gain=self.gain,
                    effects=[self.item_to_dict(f) for f in self.pipe.order if not f.removing])
        if self.pipe.start_black:
            data["start"] = "black"
        if self.timeline:
            data["timeline"] = self.timeline
        save_json(os.path.join(PRESET_DIR, name + ".json"), data)
        if name not in self.playlist:
            self.playlist.append(name)
            self.save_playlist()
        self.current_preset = name
        self.save_thumb(name)
        in_library = self.add_to_library(name)
        self.check_project()
        self.flash(f"Saved look '{name}'" + (" (also in the Looks library)" if in_library else ""))

    THUMB_W = 320   # thumbnail width in px (16:9 or the output's own shape)

    def thumb_path(self, name):
        return os.path.join(PRESET_DIR, name + ".png")

    def save_thumb(self, name):
        """A small snapshot of the output, shown on the look's playlist tile."""
        img = self.pipe.read_rgb()
        h, w = img.shape[:2]
        small = cv2.resize(img, (self.THUMB_W, max(1, round(h * self.THUMB_W / w))), interpolation=cv2.INTER_AREA)
        try:
            cv2.imwrite(self.thumb_path(name), cv2.cvtColor(small, cv2.COLOR_RGB2BGR))
        except cv2.error:
            pass
        self.thumb_tried.add(name)

    def delete_preset(self, name):
        """Take a look out of the playlist. It goes to Recently deleted first (Restore brings it back)."""
        self.keep_deleted(name)
        for path in (os.path.join(PRESET_DIR, name + ".json"), self.thumb_path(name)):
            try:
                os.remove(path)
            except OSError:
                pass
        if name in self.playlist:
            self.playlist.remove(name)
            self.look_meta.pop(name, None)
            self.save_playlist()
        if self.current_preset == name:
            self.current_preset = None

    # --- Recently deleted: a deleted look waits here as a look file (with its thumbnail, transition and timing)
    def keep_deleted(self, name):
        try:
            pkg = self.look_package(name)
        except (OSError, ValueError):
            return None
        stamp = time.strftime("%Y-%m-%d %H-%M-%S")
        path = os.path.join(DELETED_DIR, f"{PJ.safe_name(name)} ({stamp}){self.LOOK_EXT}")
        try:
            os.makedirs(DELETED_DIR, exist_ok=True)
            save_json(path, dict(lumatrx="look", version=1, deleted=stamp, **pkg))
        except OSError:
            return None
        self.trim_deleted()
        return path

    def trim_deleted(self):
        for old, _n, _w in self.deleted_looks()[DELETED_KEEP:]:   # only the newest are kept
            try:
                os.remove(old)
            except OSError:
                pass

    def delete_library_look(self, path):
        """Take a look out of the Looks library into Recently deleted (projects keep their own copies)."""
        try:
            dst = PJ.bury_look(path, DELETED_DIR, time.strftime("%Y-%m-%d %H-%M-%S"))
        except (OSError, ValueError) as e:
            self.flash(f"Couldn't delete it: {e}", 5)
            return None
        self.trim_deleted()
        self.flash(f"Moved '{PJ.name_of(path)}' to Recently deleted (File menu)", 3)
        return dst

    def deleted_looks(self):
        """[(path, look name, when deleted)], newest first."""
        out = []
        try:
            files = [f for f in os.listdir(DELETED_DIR) if f.lower().endswith(self.LOOK_EXT)]
        except OSError:
            return []
        for f in files:
            path = os.path.join(DELETED_DIR, f)
            try:
                with open(path, encoding="utf8") as fh:
                    data = json.load(fh)
                out.append((path, str(data.get("name", f)), str(data.get("deleted", ""))))
            except (OSError, ValueError, AttributeError):
                continue
        return sorted(out, key=lambda x: x[2], reverse=True)

    def restore_deleted(self, path):
        """Bring a deleted look back to the end of the playlist (a name in use gets a number)."""
        try:
            added = self.import_looks(path)
        except (OSError, ValueError) as e:
            self.flash(f"Couldn't restore it: {e}", 5)
            return None
        if added:
            try:
                os.remove(path)
            except OSError:
                pass
            self.check_project()
            self.flash(f"Restored '{added[0]}' to the playlist", 3)
            return added[0]
        return None

    def load_preset(self, name, now=False, jump=False):
        """Fire a look. If the look on air has an outro, it plays that first (see plan_leave). Otherwise, with launch
        quantize on (and not now), it waits for the next beat or bar."""
        if not now and self.plan_leave(name, glfw.get_time(), jump):
            return
        if self.quantize and not now:
            self.pending_look = (name, self.tempo.next_boundary(self.quantize))
            if self.tempo.phase >= self.pending_look[1] - 1e-6:   # right on a boundary already
                self.pending_look = None
            else:
                return
        self._load_preset(name)

    def look_style(self, name):
        """(transition style, seconds) a look comes in with: its own, or the sidebar's."""
        m = self.meta(name)
        return ((m["transition"], self.tempo.seconds(m["fade"], m["fade_unit"])) if m["transition"] >= 0
                else (self.pipe.transition, self.pipe.trans_secs))

    def plan_leave(self, name, t, jump=False):
        """The look on air is told to give way to `name`. If its timeline has an outro, schedule the handover: the
        outro starts when the loop pass finishes (or now, for a jump / a look set to jump), timed to end on the
        launch boundary when launch quantize is on, and `name` starts coming in so that its transition overlaps
        the outro's end. Returns False when there's no outro to play (the look loads the usual way)."""
        ph = self.playhead
        if ph is None or name in (self.current_preset, self.timeline_name) or not ph.has_outro():
            return False
        if self.leaving:   # already on its way out: just change where it's going
            self.leaving["name"] = name
            return True
        tp = self.tempo
        ph.beats_per_bar = tp.beats_per_bar
        grid = 0 if not self.quantize else (1 if self.quantize == 1
                                             else tp.beats_per_bar * tempo.PHRASE_BARS[self.quantize])
        style, secs = self.look_style(name)
        overlap = 0.0 if style in (2, LOOK_MORPH) else (
            secs if ph.tl.get("unit") == "seconds" else secs * tp.bpm / 60.0 / max(1, tp.beats_per_bar))
        plan = timeline.plan_outro(ph, tp.phase, t, jump or ph.tl.get("on_leave") == "jump", grid, tp.bar_origin,
                                   overlap)
        if plan is None:
            return False
        ph.outro_at, next_at = plan
        self.leaving = dict(name=name, next_at=next_at)
        self.pending_look = None
        return True

    def go_outro(self):
        """The Outro key / pad: the look on air leaves through its outro now (on the launch beat, bar or phrase if
        set), and the cued look - or else the next one in the playlist - comes in."""
        ph = self.playhead
        if ph is None or not ph.has_outro():
            return
        here = self.timeline_name or self.current_preset
        name = (self.leaving or {}).get("name") or self.cued
        if name is None and here in self.playlist and len(self.playlist) > 1:
            name = self.playlist[(self.playlist.index(here) + 1) % len(self.playlist)]
        if name is None or name == here:
            self.flash("Cue a look first (or add another to the playlist): the outro leads into it", 3)
            return
        if self.cued == name:
            self.cued = None
        self.leaving, ph.outro_at = None, None   # a finish-the-pass handover already waiting becomes a jump
        self.load_preset(name, jump=True)

    def leave_step(self, t):
        """Once a frame: when a look leaving through its outro reaches the moment, bring the next one in. The old
        look keeps playing its outro (its playhead goes with it) while it fades out."""
        if not self.leaving or self.playhead is None:
            self.leaving = None
            return
        ph = self.playhead
        if ph.elapsed(self.tempo.phase, t) < self.leaving["next_at"] - 1e-9:
            return
        name, self.leaving = self.leaving["name"], None
        self._load_preset(name)
        og = self.pipe.outgoing
        self.out_playhead = (ph, og["order"]) if og and not og.get("manual") else None

    def _load_preset(self, name, manual=False):
        self.leaving = None   # whatever loads now replaces a handover that was waiting
        if self.xf_live and not manual:   # a hand crossfade part-way: back to where it came from first
            self.cancel_fade()
        try:
            with open(os.path.join(PRESET_DIR, name + ".json")) as fh:
                data = clean_look(json.load(fh))
        except (OSError, ValueError) as e:
            self.flash(f"Couldn't load '{name}': {e}")
            return
        # this look's own transition, or the sidebar's; used for clicks and auto-play alike
        style, secs = self.look_style(name)
        if manual:   # the crossfader: a picture crossfade in the look's style (Morph and Cut fade as Dissolve)
            self.xf_live = (self.current_preset, self.band, self.gain)
            self.pipe.override = None
            self.crossfade_look(data, style if style in (1, 3, 4) else 0, 1.0)
            self.pipe.outgoing.update(manual=True, p=0.0)
        elif style == LOOK_MORPH and secs >= 0.05:
            self.morph_look(data, secs)
        elif style == 2 or secs < 0.05 or not any(not f.removing for f in self.pipe.order):
            self.pipe.override = (2, 0.0, glfw.get_time() + 0.1)   # Cut (or nothing on screen yet): instant
            self.apply_look(data)
        else:
            self.pipe.override = None
            self.crossfade_look(data, style, secs)
        self.current_preset = name
        self.preset_t = glfw.get_time()
        self.start_timeline(data.get("timeline"), name)

    def start_timeline(self, tl, name=None):
        """The look now on air brings its timeline (or none): it starts from the top, on the tempo clock - on the
        nearest beat 1, so its bars are the music's bars."""
        if self.rec_touch:   # a take still going on the look before: keep it first
            self.rec_end_all(glfw.get_time())
        self.timeline_name = (name or self.current_preset) if tl else None
        self.lane_hold, self.rec_touch = {}, {}
        self.timeline = tl or None
        tp = self.tempo
        bpb = max(1, tp.beats_per_bar)
        start = tp.bar_origin + math.floor((tp.phase - tp.bar_origin) / bpb + 0.5) * bpb
        self.playhead = (timeline.Playhead(tl, start, glfw.get_time(), bpb)
                         if tl and tl.get("lanes") is not None else None)
        self.set_lane_keys(tl)

    def resync_bar(self):
        """Beat 1 (B, its key, a MIDI pad): the nearest beat becomes beat 1 of the bar, and a timeline playing moves
        with it, so its bars stay the music's bars."""
        tp = self.tempo
        tp.resync_bar()
        ph = self.playhead
        if ph is not None and ph.tl.get("unit") != "seconds":
            bpb = max(1, tp.beats_per_bar)
            ph.start_beat = tp.bar_origin + math.floor((ph.start_beat - tp.bar_origin) / bpb + 0.5) * bpb

    # --- recording into the look's timeline: armed, moving a slider (MIDI or its card) writes its lane
    def set_tl_recording(self, on):
        self.tl_recording = bool(on)
        if not on:
            self.rec_end_all(glfw.get_time())

    def record_value(self, f, key, v, t):
        """While recording, a slider moved by hand writes its lane at the playhead (a new lane if it has none):
        the points it passes over are replaced, as on a DAW's automation in touch mode."""
        ph, tl = self.playhead, self.timeline
        if not self.tl_recording or ph is None or tl is None or not timeline.valid_key(key):
            return
        lane = next((ln for ln in tl["lanes"] if ln["effect"] == f.id and ln["key"] == key
                     and ln.get("mode", "value") == "value"), None)
        if lane is None:
            lane = dict(effect=f.id, key=key, mode="value", mute=False, points=[])
            tl["lanes"].append(lane)
            self.set_lane_keys(tl)
        pos = ph.lane_where(lane, ph.elapsed(self.tempo.phase, t))[0]   # where this lane is (its own sections)
        touch = self.rec_touch.get((f.id, key))
        step = 1 / 32 if tl.get("unit") != "seconds" else 0.05   # a point at most every 1/32 bar (or 50 ms)
        pts = lane["points"]
        if touch is None or pos < touch["pos"] - 1e-9:   # a new touch, or the loop came round
            pts[:] = [p for p in pts if abs(p[0] - pos) > step / 2]
        else:   # the stretch it moved over since the last value is replaced
            pts[:] = [p for p in pts if not (touch["pos"] + 1e-9 < p[0] <= pos + step / 2)]
            if pos - touch["pos"] < step:   # too soon after the last point: wait (the take's end writes it)
                self.rec_touch[(f.id, key)] = dict(touch, t=t, waiting=(pos, v))
                return
        p = [pos, v, "ramp"]
        pts.append(p)
        pts.sort(key=lambda q: q[0])
        self.rec_touch[(f.id, key)] = dict(pos=pos, t=t, point=p, lo=v, hi=v)
        self.lane_hold[(f.id, key)] = float("inf")   # the lane doesn't fight the hand while it's moving

    def rec_step(self, t):
        """Once a frame: a touch that's been still for a moment ends - its lane is tidied, kept and played again."""
        for k in [k for k, tc in self.rec_touch.items() if t - tc["t"] > 0.35]:
            self.rec_end(k)

    def rec_end_all(self, t):
        for k in list(self.rec_touch):
            self.rec_end(k)

    def rec_end(self, k):
        touch = self.rec_touch.pop(k, None)
        self.lane_hold.pop(k, None)
        tl = self.timeline
        lane = next((ln for ln in (tl or {}).get("lanes", []) if (ln["effect"], ln["key"]) == k
                     and ln.get("mode", "value") == "value"), None)
        if lane is not None:
            if touch and touch.get("waiting"):   # where the hand stopped
                pos, v = touch["waiting"]
                lane["points"] = [p for p in lane["points"] if not (touch["pos"] + 1e-9 < p[0] <= pos + 1e-9)]
                lane["points"].append([pos, v, "ramp"])
                lane["points"].sort(key=lambda q: q[0])
            lane["points"] = timeline.simplify(lane["points"])
            self.tl_rev += 1   # the editor (if open on this look) picks it up as one undo step
            if self.timeline_name:
                self.edit_timeline(self.timeline_name, tl)

    def set_lane_keys(self, tl):
        lanes = [ln for ln in (tl or {}).get("lanes", []) if not ln.get("mute")]
        self.lane_keys = {(ln["effect"], ln["key"]) for ln in lanes if ln.get("mode", "value") == "value"}
        self.depth_keys = {(ln["effect"], ln["key"]) for ln in lanes if ln.get("mode") == "depth"}

    def lane_takeover(self, eid, key, t):
        """A slider a value lane moves was moved by hand (MIDI or its card): it's yours until the lane's next point."""
        if self.playhead is not None and (eid, key) in self.lane_keys:
            self.lane_hold[(eid, key)] = self.playhead.hold_until(eid, key, self.tempo.phase, t)

    def lane_held(self, eid, key, t):
        """This slider's lane is letting go of it for now (someone took it over)."""
        until = self.lane_hold.get((eid, key))
        return until is not None and self.playhead is not None and \
            self.playhead.elapsed(self.tempo.phase, t) < until

    def edit_timeline(self, name, tl):
        """The timeline editor changed look `name`'s timeline (None: removed it). Keep it in the look file; if the
        look is on air, play the new version from where it is (a new timeline starts now)."""
        path = os.path.join(PRESET_DIR, name + ".json")
        try:
            with open(path) as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                return
            if tl:
                data["timeline"] = tl
            else:
                data.pop("timeline", None)
            save_json(path, data)
        except (OSError, ValueError):
            self.flash(f"Couldn't save the timeline of '{name}'", 4)
        if name not in (self.current_preset, self.timeline_name):
            return
        self.timeline = tl or None
        if not tl:
            self.playhead, self.timeline_name = None, None
            self.set_lane_keys(None)
            return
        if self.playhead is None:
            self.start_timeline(tl, name)
            return
        self.playhead.tl = tl
        self.set_lane_keys(tl)

    def look_timeline(self, name):
        """(a look's timeline or None, its effect ids in chain order) - from the effects on air for the look on air,
        else from its file."""
        if name in (self.current_preset, self.timeline_name):
            return self.timeline, [f.id for f in walk(self.pipe.order) if not isinstance(f, Group) and not f.removing]
        try:
            with open(os.path.join(PRESET_DIR, name + ".json")) as fh:
                data = clean_look(json.load(fh))
        except (OSError, ValueError):
            return None, []

        def ids(entries):
            for e in entries:
                if e.get("group"):
                    yield from ids(e.get("children", []))
                elif "id" in e:
                    yield e["id"]
        return data.get("timeline"), list(ids(data.get("effects", [])))

    def timeline_step(self, t):
        """Once a frame, after the waves: the look's lanes set their sliders; a look fading out after its outro
        started keeps playing it on its own effects."""
        out = getattr(self, "out_playhead", None)
        if out and self.pipe.outgoing is not None and out[1] is self.pipe.outgoing["order"]:
            self.apply_lanes(out[0], out[1], t)
        else:
            self.out_playhead = None
        if self.playhead is not None:
            self.apply_lanes(self.playhead, self.pipe.order, t, getattr(self, "lane_hold", None))

    def apply_lanes(self, ph, order, t, holds=None):
        ph.beats_per_bar = self.tempo.beats_per_bar
        vals = ph.values(self.tempo.phase, t, holds=holds)
        if not vals:
            return
        for f in walk(order):
            if isinstance(f, Group) or f.removing:
                continue
            for (eid, key), v in vals.items():
                if eid == f.id:
                    self.set_auto_value(f, key, v)

    @staticmethod
    def settings_of(f):
        return dict(amt=f.amt, opacity=f.opacity, speed=f.speed, centre=list(f.centre), pvals=list(f.pvals),
                    colours=[list(c) for c in f.colours], opts=list(f.opts))

    def morph_look(self, data, seconds):
        """Morph: effects in both looks keep running and slide every setting from the old look's value to the
        new one over the transition (dropdown choices switch halfway); effects in only one look fade in / out."""
        before = {f.id: self.settings_of(f) for f in walk(self.pipe.order)
                  if not isinstance(f, Group) and not f.removing}
        now = glfw.get_time()
        self.pipe.override = (0, seconds, now + seconds)
        self.apply_look(data)
        for f in walk(self.pipe.order):
            if not isinstance(f, Group) and not f.removing and f.id in before:
                f.morph = (before[f.id], self.settings_of(f), now, seconds)
        self.morph_step(now)

    def morph_step(self, t):
        for f in walk(self.pipe.order):
            if isinstance(f, Group) or not f.morph:
                continue
            a, b, t0, secs = f.morph
            k = min(1.0, (t - t0) / max(secs, 1e-3))
            e = k * k * (3 - 2 * k)
            lerp = lambda x, y: x + (y - x) * e
            f.amt = f.amt_smooth = lerp(a["amt"], b["amt"])
            f.opacity, f.speed = lerp(a["opacity"], b["opacity"]), lerp(a["speed"], b["speed"])
            f.centre = [lerp(x, y) for x, y in zip(a["centre"], b["centre"])]
            f.pvals = [lerp(x, y) for x, y in zip(a["pvals"], b["pvals"])]
            f.colours = [[lerp(x, y) for x, y in zip(c0, c1)] for c0, c1 in zip(a["colours"], b["colours"])] \
                if len(a["colours"]) == len(b["colours"]) else b["colours"]
            f.opts = list(a["opts"] if k < 0.5 else b["opts"])
            if k >= 1.0:
                f.morph = None

    # --- automation: any effect setting can move on its own, like an LFO, timed by the tempo clock
    AUTO_SHAPES = ["Sine", "Triangle", "Ramp up", "Ramp down", "Square", "Random steps", "Smooth random", "Audio",
                   "Spin", "Intro"]
    # Spin: keeps going one way forever (Rotate wraps round seamlessly; other sliders run From -> To and start over).
    # Intro: when the effect comes on (or its look loads), glides From -> To over "Every", then holds there.
    INTRO_EASES = ["Smooth", "Fast start", "Slow start", "Linear"]
    # what an Intro does once it arrives: hold, or carry on as a wave between To and "Then to"
    INTRO_THEN = ["Hold", "Sine", "Triangle", "Ramp up", "Ramp down", "Square", "Random steps", "Smooth random", "Spin"]
    THEN_SHAPES = [None, 0, 1, 2, 3, 4, 5, 6, 8]
    # position automation (the Centre): the path it floats along
    CENTRE_PATHS = ["Drift", "Orbit", "Figure 8", "Bounce", "Hop on the beat"]

    def centre_path(self, a, cyc, beats):
        """Where an automated Centre is now: its path round the base point, size in frame heights."""
        bx, by = a.get("base", [0.5, 0.5])
        size, path = a.get("size", 0.2), a.get("path", 0)
        w, h = self.pipe.size or (16, 9)
        asp = w / max(h, 1)
        tau = 2 * math.pi
        if path == 0:     # drift: slow, wandering, never quite repeating
            dx = 0.6 * math.sin(tau * cyc) + 0.4 * math.sin(tau * cyc * 1.618 + 1.3)
            dy = 0.6 * math.sin(tau * cyc * 0.83 + 2.1) + 0.4 * math.sin(tau * cyc * 1.37 + 0.4)
        elif path == 1:   # orbit
            dx, dy = math.cos(tau * cyc), math.sin(tau * cyc)
        elif path == 2:   # figure 8
            dx, dy = math.sin(tau * cyc), math.sin(2 * tau * cyc) * 0.5
        elif path == 3:   # bounce off the edges of its box
            tri = lambda x: 4 * abs((x % 1.0) - 0.5) - 1
            dx, dy = tri(cyc), tri(cyc * 0.731 + 0.25)
        else:             # hop: a new spot on each beat, gliding there quickly
            rnd = lambda i, sd: (math.sin(i * 12.9898 + sd * 78.233) * 43758.5453) % 1.0
            i, fr = math.floor(beats), beats % 1.0
            k = min(1.0, fr / 0.3)
            k = k * k * (3 - 2 * k)
            px, py = rnd(i - 1, 1) * 2 - 1, rnd(i - 1, 2) * 2 - 1
            nx, ny = rnd(i, 1) * 2 - 1, rnd(i, 2) * 2 - 1
            dx, dy = px + (nx - px) * k, py + (ny - py) * k
        return [bx + dx * size / asp, by + dy * size]

    def air_hearing(self, f):
        """(level, hit) of the Airloom source an effect listens to (its own Listens to), or None if it listens to
        the mix. Both come from the one source, whichever of its level or hits the effect picked."""
        k = airloom.split_key(f.listen)
        if not k:
            return None
        return (self.airloom.source(airloom.key_for(k[1], "level"))[1],
                self.airloom.source(airloom.key_for(k[1], "hits"))[1])

    def effect_level(self, f, t):
        """The audio level an Audio-driven effect follows: its own source (or the main React to), smoothed by
        the main meter smoothing or its own attack / release."""
        target, level = self.hear(f.listen or self.band, f.rng)
        resp = f.resp or f.char_resp()
        if not resp:
            return level * self.gain
        if f.follow_t != t:   # once a frame, even if it's drawn twice (in both looks of a crossfade)
            dt = 1 / 60 if f.follow_t is None else min(max(t - f.follow_t, 0.0), 0.1)
            f.follow_t = t
            tau = resp[0] if target > f.follow else resp[1]
            f.follow = target if tau <= 1e-3 else f.follow + (target - f.follow) * (1 - math.exp(-dt / tau))
        return f.follow * self.gain

    def hear(self, key, rng=None):
        """(target, level) for anything a slider or effect can follow: one of audio.SOURCES, or an Airloom source
        ("air:level:<id>" / "air:hits:<id>", at rest while Airloom isn't sending)."""
        if airloom.is_key(key):
            return self.airloom.source(key)
        return self.audio.source(key, rng)

    AUDIO_FEELS = {   # one-click starting points for an audio-driven slider: attack, release (s), threshold, curve
        "Subtle": dict(resp=[0.12, 0.9], gain=1.0, gate=0.0, curve=-0.3),
        "Punchy": dict(resp=[0.004, 0.16], gain=1.0, gate=0.12, curve=0.35),
        "Hit": dict(resp=[0.0, 0.07], gain=1.0, gate=0.45, curve=0.8),
    }

    def audio_drive(self, f, key, a, t):
        """0..1 for a slider set to follow the sound: its source (a band, a drum, the beat or a frequency range),
        smoothed by its own attack / release (or the main smoothing), then shaped by Sensitivity, Threshold and
        Curve. A small Threshold ignores the quiet noise floor; a Curve above 0 lets only the loud parts move it,
        below 0 lets quiet details move it too."""
        src = a.get("air") if airloom.is_key(a.get("air")) else A.SOURCE_KEYS[min(a.get("band", 0), len(A.SOURCE_KEYS) - 1)]
        target, level = self.hear(src, a.get("rng", [80.0, 250.0]))
        resp = a.get("resp") or f.char_resp()
        if resp:
            st = self.auto_state.setdefault((f.uid, key), [0.0, None])
            if st[1] != t:   # once a frame, even if it's drawn twice (both looks of a crossfade)
                dt = 1 / 60 if st[1] is None else min(max(t - st[1], 0.0), 0.1)
                st[1] = t
                tau = resp[0] if target > st[0] else resp[1]
                st[0] = target if tau <= 1e-3 else st[0] + (target - st[0]) * (1 - math.exp(-dt / tau))
            heard = st[0]
        else:
            heard = level
        w = heard * a.get("gain", 1.0) * self.gain
        gate = min(0.95, max(0.0, a.get("gate", 0.0)))
        if gate > 0:
            w = (w - gate) / (1 - gate)
        w = min(1.0, max(0.0, w))
        curve = a.get("curve", 0.0)
        if curve:
            w = w ** (2.0 ** (curve * 1.6))
        self.auto_live[(f.uid, key)] = (min(1.0, heard), w)
        return w

    def automate(self, t):
        tp = self.tempo
        ph = getattr(self, "playhead", None)
        depth = ph.values(tp.phase, t, mode="depth") if ph is not None else {}

        def swing(f, key, v, lo, hi):   # a depth lane: 1 = the full From-To range, 0 = held in its middle
            d = depth.get((f.id, key))
            if d is None:
                return v
            mid = (lo + hi) / 2
            return mid + (v - mid) * max(0.0, d)
        rnd = lambda i, seed: (math.sin(i * 12.9898 + seed * 78.233) * 43758.5453) % 1.0
        for f in walk(self.pipe.order):
            if isinstance(f, Group) or not f.autos or f.morph:
                continue
            if getattr(f, "intro_reset", False) or not f.on or f.removing:   # Intros start again next time it's on
                f.intro_reset = False
                for k in [k for k in self.auto_state if k[0] == f.uid and k[-1] == "intro"]:
                    del self.auto_state[k]
                if not f.on or f.removing:
                    continue
            for key, a in f.autos.items():
                if a.get("paused"):   # held where it is (a MIDI toggle or the menu), settings kept
                    continue
                if (f.id, key) in self.lane_keys:   # the look's timeline has this slider: its lane moves it
                    continue
                rate = max(a["rate"], 0.01)
                raw = t / rate if a["unit"] == 0 else tp.phase / (rate * (1 if a["unit"] == 1 else tp.beats_per_bar))
                cyc = raw + a.get("phase", 0.0)
                if key == "centre":
                    f.centre = self.centre_path(a, cyc, tp.phase)
                    continue
                x, s, seed = cyc % 1.0, a["shape"], len(key) + ord(key[-1])
                if s == 0:
                    w = 0.5 - 0.5 * math.cos(2 * math.pi * x)
                elif s == 1:
                    w = 1 - abs(2 * x - 1)
                elif s == 2:
                    w = x
                elif s == 3:
                    w = 1 - x
                elif s == 4:
                    w = 1.0 if x < 0.5 else 0.0
                elif s == 5:
                    w = rnd(math.floor(cyc), seed)
                elif s == 6:
                    i, fr = math.floor(cyc), cyc % 1.0
                    w = rnd(i, seed) + (rnd(i + 1, seed) - rnd(i, seed)) * fr * fr * (3 - 2 * fr)
                elif s == 8:   # spin: one way, forever
                    turn = cyc if a.get("dir", 0) == 0 else -cyc
                    if key == "xr":   # Rotate: whole turns, wrapped inside the slider so it never jumps
                        f.xr = (turn * 360.0 + 360.0) % 720.0 - 360.0
                        continue
                    w = turn % 1.0
                elif s == 9:   # intro: From -> To once, from when it came on; then hold, or hand over to a wave
                    st = self.auto_state.setdefault((f.uid, key, "intro"), [raw, None])
                    u = min(1.0, max(0.0, raw - st[0]))
                    then = a.get("then", 0)
                    if u >= 1.0 and then:
                        if st[1] is None:   # the moment it arrived: the wave starts from here
                            st[1] = (t, tp.phase)
                        rate2 = max(a.get("then_rate", 1.0), 0.01)
                        unit2 = a.get("then_unit", 1)
                        c2 = (t - st[1][0]) / rate2 if unit2 == 0 else \
                            (tp.phase - st[1][1]) / (rate2 * (1 if unit2 == 1 else tp.beats_per_bar))
                        s2 = self.THEN_SHAPES[min(then, len(self.THEN_SHAPES) - 1)]
                        w2 = (c2 % 1.0) if s2 == 8 else self.wave(s2, c2, seed + 7)
                        v = a["hi"] + (a.get("then_to", a["hi"]) - a["hi"]) * w2
                        self.set_auto_value(f, key, swing(f, key, v, a["hi"], a.get("then_to", a["hi"])))
                        continue
                    e = a.get("ease", 0)
                    w = u * u * (3 - 2 * u) if e == 0 else 1 - (1 - u) ** 3 if e == 1 else u ** 3 if e == 2 else u
                else:
                    w = self.audio_drive(f, key, a, t)
                self.set_auto_value(f, key, swing(f, key, a["lo"] + (a["hi"] - a["lo"]) * w, a["lo"], a["hi"]))

    @staticmethod
    def set_auto_value(f, key, v):
        if key == "amt":
            f.amt = f.amt_smooth = v
        elif key in ("opacity", "speed", "xs", "xr"):
            setattr(f, key, v)
        elif key[:1] == "p" and key[1:].isdigit() and int(key[1:]) < len(f.pvals):
            f.pvals[int(key[1:])] = v

    @staticmethod
    def wave(s, cyc, seed):
        """0..1 for the LFO shapes 0-6 at cycle position cyc."""
        rnd = lambda i, sd: (math.sin(i * 12.9898 + sd * 78.233) * 43758.5453) % 1.0
        x = cyc % 1.0
        if s == 0:
            return 0.5 - 0.5 * math.cos(2 * math.pi * x)
        if s == 1:
            return 1 - abs(2 * x - 1)
        if s == 2:
            return x
        if s == 3:
            return 1 - x
        if s == 4:
            return 1.0 if x < 0.5 else 0.0
        if s == 5:
            return rnd(math.floor(cyc), seed)
        i, fr = math.floor(cyc), x
        return rnd(i, seed) + (rnd(i + 1, seed) - rnd(i, seed)) * fr * fr * (3 - 2 * fr)

    def crossfade_look(self, data, style, seconds):
        """Build the look on the idle effect set and crossfade to it; the current look keeps running meanwhile."""
        p = self.pipe
        old_by_id = {f.id: f for f in p.effects}
        p.lib_i ^= 1
        p.ensure_effects(p.lib_i, self.look_ids(data))
        for f in p.effects:
            f.on, f.mix, f.removing = False, 0.0, False
        by_id, used = {f.id: f for f in p.effects}, set()
        chain = [it for it in (self.item_from_dict(e, by_id, used) for e in self.look_entries(data)) if it]
        old_on = {f.id for f in walk(p.order) if not isinstance(f, Group) and f.on and not f.removing}
        new_on = {f.id for f in walk(chain) if not isinstance(f, Group) and f.on}
        for f in old_by_id.values():   # effects in both looks don't ramp during Grow
            f.xf_keep = f.id in new_on
        for it in walk(chain):   # fully on at once: the crossfade itself does the fading
            it.mix = 1.0 if it.on else 0.0
            it.amt_smooth = it.amt
            if not isinstance(it, Group):
                it.xf_keep = it.id in old_on
                if it.id in old_by_id:   # keep animations (spin, zoom...) continuous
                    it.clock = old_by_id[it.id].clock
        p.crossfade_to(chain, style, seconds, glfw.get_time())
        p.start_black = data.get("start") == "black"   # (the outgoing look keeps its own start)
        self.band, self.gain = data.get("band", self.band), data.get("gain", self.gain)
        self.picking = None
        self.auto_progress = 0.0

    def look_ids(self, data):
        """Every effect id a look uses, inside groups too."""
        def ids(entries):
            for e in entries:
                if e.get("group"):
                    yield from ids(e.get("children", []))
                else:
                    yield e["id"]
        return set(ids(self.look_entries(data)))

    @staticmethod
    def look_entries(data):
        old_format = data.get("version", 1) < 2   # v1 listed every effect; only the 'on' ones form the chain
        return [e for e in data["effects"] if not (old_format and not e["on"])]

    # --- session: the current setup is saved continuously and restored on the next launch
    def session_data(self):
        p = self.pipe
        return dict(version=2, band=self.band, gain=self.gain, hit_sens=dict(self.audio.sens), smooth=self.audio.smooth,
                    current=self.current_preset,
                    audio_input=self.audio.device_name if self.audio.stream else None,
                    transition=p.transition, trans_time=p.trans_time, trans_unit=p.trans_unit, wave_rate=p.wave_rate,
                    tempo=dict(bpm=round(self.tempo.bpm, 2), source=self.tempo.source, mult=self.tempo.mult,
                               bar=self.tempo.beats_per_bar, quantize=self.quantize),
                    auto=dict(every=self.auto_every, unit=self.auto_unit),
                    record=dict(folder=self.rec_folder, format=self.rec_format, fps=self.rec_fps,
                                sound=self.rec_sound),
                    source=self.source_desc, extra_sources=self.extra_desc,
                    output=self.out_win.state(),
                    mask=dict(quality=self.mask_quality, refine=p.refine, stability=p.stability,
                              plate=p.plate_strength, plate_delay=self.plate_delay), spout=self.spout is not None,
                    effects=[self.item_to_dict(f) for f in p.order if not f.removing],
                    **({"start": "black"} if p.start_black else {}),
                    **({"timeline": self.timeline} if self.timeline else {}))

    def save_session(self):
        if self.held_session is not None:   # don't overwrite the setup we're offering to restore
            return
        text = json.dumps(self.session_data(), indent=1)
        if text == self.session_text:
            return
        try:
            save_text(os.path.join(PRESET_DIR, "_session.json"), text)
            self.session_text = text
        except OSError:
            pass

    def restore_session(self):
        try:
            with open(os.path.join(PRESET_DIR, "_session.json")) as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        try:
            data.update(clean_look(data))   # the effects part is a look: checked the same way
        except ValueError:
            data["effects"] = []
        if self.unclean:   # maybe this setup is what crashed it: ask first (the UI shows the question)
            self.held_session = data
        else:
            self.apply_look(data)
            self.start_timeline(data.get("timeline"))
        p = self.pipe
        p.transition = data.get("transition", p.transition)
        p.trans_time, p.wave_rate = data.get("trans_time", p.trans_time), data.get("wave_rate", p.wave_rate)
        p.trans_unit = data.get("trans_unit", p.trans_unit)
        self.audio.set_sens(data.get("hit_sens", self.audio.sens))
        self.audio.smooth = float(data.get("smooth", self.audio.smooth))
        tm = data.get("tempo", {})
        self.tempo.bpm = tm.get("bpm", self.tempo.bpm)
        self.tempo.source = tm.get("source", self.tempo.source)
        self.tempo.beats_per_bar = tm.get("bar", self.tempo.beats_per_bar)
        self.tempo.mult = tm.get("mult") if tm.get("mult") in (0.5, 1.0, 2.0) else 1.0
        self.quantize = tm.get("quantize", self.quantize)
        rc = data.get("record", {})
        self.rec_folder = rc.get("folder", self.rec_folder)
        self.rec_format, self.rec_fps = rc.get("format", self.rec_format), rc.get("fps", self.rec_fps)
        self.rec_sound = rc.get("sound", self.rec_sound)
        au = data.get("auto", {})
        self.auto_every, self.auto_unit = au.get("every", self.auto_every), au.get("unit", self.auto_unit)
        m = data.get("mask", {})
        p.refine, p.stability = m.get("refine", p.refine), m.get("stability", p.stability)
        p.plate_strength = m.get("plate", p.plate_strength)
        self.plate_delay = m.get("plate_delay", self.plate_delay)
        name = data.get("audio_input")   # the same audio input as last time, if it's still there
        dev = next((d for d, n in self.audio_devs if n == name), None) if name else None
        if dev is not None:
            self.audio.open(dev, name)
        elif name:   # not plugged in (yet): it's picked up as soon as it is
            self.audio.wait_for(name)
        note = self.out_win.restore(data.get("output"))   # the projector: same screen, full screen if it was
        if note:
            self.flash(note, 8)
        if data.get("spout"):   # it was sending when LumaTRX closed: OBS is probably expecting it
            self.toggle_spout(True)
        if m.get("quality", self.mask_quality) != self.mask_quality:
            self.set_mask_quality(min(m["quality"], len(SEG_QUALITY) - 1))
        self.current_preset = data.get("current") if data.get("current") in self.playlist else None
        # reopen the sources that were in use (a camera that's gone just shows a message)
        if data.get("source", {}).get("kind", "test") != "test":
            self.choose_source("main", data["source"])
        for slot, desc in enumerate(data.get("extra_sources", [])[:3]):
            if desc.get("kind", "none") != "none":
                self.choose_source(slot, desc)
        self.session_text = json.dumps(self.session_data(), indent=1)

    def apply_look(self, data):
        self.auto_progress = 0.0
        self.pipe.ensure_effects(self.pipe.lib_i, self.look_ids(data))
        by_id = {f.id: f for f in self.pipe.effects}
        entries = self.look_entries(data)
        used = set()

        def build(e):
            try:
                return self.item_from_dict(e, by_id, used)
            except Exception:   # something in this entry LumaTRX can't use: leave it out, keep the rest
                return None
        chain = [it for it in (build(e) for e in entries) if it]
        for f in used:   # effects the new look reuses leave wherever they were in the old chain
            if (old := self.pipe.container_of(f)) is not None:
                old.remove(f)
        leaving = list(self.pipe.order)   # whatever is left of the old chain (incl. old groups)
        for f in leaving:
            self.remove_effect(f)
        self.pipe.order = chain + leaving   # leaving ones fade out at the bottom, then drop
        self.pipe.start_black = data.get("start") == "black"
        band = data.get("band", self.band)
        self.band = band if band in A.SOURCE_KEYS else self.band
        self.gain = float(data.get("gain", self.gain))

    # --- per frame
    def mask_needed(self):
        def uses_mask(f):
            if f.needs_mask or f.target or f.tw[0] < 0.999:   # (still fading back to All)
                return True
            when = getattr(f, "mask_when", None) or []
            if when and isinstance(when[0], int):   # one (option, choices) pair, or a list of them
                when = [when]
            if f.id.startswith("media_") and f.opts[0] == SRC1 and f.opts[2] == 1:
                return True   # a Media Layer showing only the person / subject from Source 1
            return any(f.opts[i] in choices for i, choices in when)

        def group_uses(g):   # a group from Source 1 cutting out its person / subject
            return isinstance(g, Group) and g.source == SRC1 and g.cutout
        items = list(walk(self.pipe.order))
        if self.pipe.outgoing:   # a look still fading out may be using it too
            items += list(walk(self.pipe.outgoing["order"]))
        return any(f.mix > 0 and (group_uses(f) or uses_mask(f)) for f in items)

    def set_mask_quality(self, idx):
        self.mask_quality = idx
        _label, long_side, ratio = SEG_QUALITY[idx]
        self.pipe.seg_long = long_side
        self.pipe.resize_seg()
        if self.segmenter:
            self.segmenter.ratio = ratio
            self.segmenter.reset()

    PLATE_DELAYS = (3.0, 5.0, 10.0, 15.0)

    def capture_background(self):
        """Count down so the person can step out of frame, then capture the empty room."""
        self.plate_at = glfw.get_time() + self.plate_delay

    def cancel_capture(self):
        self.plate_at = None
        self.flash("Background capture cancelled", 2)

    def plate_tick(self, t):
        if self.plate_at is not None:
            left = self.plate_at - t
            if left > 0:
                self.flash("Step out of frame...", 1)
            else:
                self.plate_at, self.plate_busy, self.plate_drift = None, True, 0.0
                self.pipe.capture_plate()
                self.flash("Capturing the background... stay out of frame", 2)
        elif self.plate_busy and self.pipe.plate:
            self.plate_busy = False
            self.flash("Background captured. You can step back in.", 4)
        # every second, check the camera/lighting still matches the plate
        if self.pipe.plate and self.pipe.mask_active and self.last_mask is not None and t - self.plate_check_t > 1:
            self.plate_check_t = t
            d = self.pipe.plate_drift(self.last_mask)
            self.plate_drift += (d - self.plate_drift) * 0.5

    def update_source_masks(self):
        """Run an AI segmenter for each of Sources 2-4 that a source group needs a person mask for (Cut out,
        or effects in the group that use the mask); idle ones cost nothing."""
        def uses(it):
            return it.needs_mask or it.target or any(it.opts[i] in ch for i, ch in
                                                     ([it.mask_when] if it.mask_when and isinstance(it.mask_when[0], int)
                                                      else (it.mask_when or [])))
        need = set()
        for g in walk(self.pipe.order):
            if isinstance(g, Group) and 0 <= g.source < SRC1 and g.on and not g.removing and (
                    g.cutout or any(not isinstance(c, Group) and c.on and uses(c) for c in walk(g.children))):
                need.add(g.source)
            elif not isinstance(g, Group) and g.id.startswith("media_") and g.on and not g.removing and g.opts[2] == 1:
                need.add(g.opts[0])   # a Media Layer showing only the person from its source
        if self.pipe.mask_wanted:   # the combined mask: every placed source's own mask
            need |= {source_index(it) for it in self.pipe.placed_layers()}
        need.discard(SRC1)   # Source 1's mask is the main one (see mask_needed)
        need -= {slot for slot in range(3) if mask_kind(self.extra_desc[slot]) is None}   # AI mask: Off
        p = self.pipe
        for slot in range(3):
            sm = p.slot_masks[slot]
            if slot not in need:
                if sm:
                    sm.active = False
                continue
            if sm is None:
                sm = p.slot_masks[slot] = SourceMask(p.ctx, p.size, p.seg_small.tex.size)
            kind = mask_kind(self.extra_desc[slot])
            if self.slot_segs[slot] is not None and self.slot_segs[slot].kind != kind:   # switched Person <-> Subject
                self.slot_segs[slot].stop()
                self.slot_segs[slot] = None
            if self.slot_segs[slot] is None:
                self.slot_segs[slot] = new_segmenter(kind)
            sm.active = True
            seg = self.slot_segs[slot]
            seg.ratio = SEG_QUALITY[self.mask_quality][2]
            if (mask := seg.take_mask()) is not None:
                sm.upload(mask)
            if sm.ready is not None and seg.wants_frame():
                seg.submit(sm.ready)
                sm.ready = None

    def update_segmenter(self):
        """Start the person segmenter when an effect needs it (unless the main source's Person mask is Off);
        bring in its newest mask."""
        kind = mask_kind(self.source_desc)
        self.pipe.mask_off = kind is None
        p = self.pipe
        p.mask_wanted = self.mask_needed()
        # Source 1's own mask: wanted when the look starts from it, or a layer places it
        shown = not p.start_black or any(source_index(it) == SRC1 for it in p.placed_layers())
        p.mask_active = not p.mask_off and p.mask_wanted and shown
        if not self.pipe.mask_active:
            return None
        if self.segmenter is not None and self.segmenter.kind != kind:   # switched Person <-> Subject
            self.segmenter.stop()
            self.segmenter, self.seg_error_shown = None, False
        if self.segmenter is None:
            self.segmenter = Segmenter(os.path.join(HERE, "models", SEG_MODELS[kind]), kind)
            self.segmenter.ratio = SEG_QUALITY[self.mask_quality][2]
            self.segmenter.start()
            self.flash("Loading the subject mask..." if kind == "subject" else "Loading background removal...", 3)
        seg = self.segmenter
        if seg.error and not self.seg_error_shown:
            self.flash(seg.error, 10)
            self.seg_error_shown = True
        note = seg.take_notice()
        if note:
            self.flash(note, 6)
        if (mask := seg.take_mask()) is not None:
            self.pipe.upload_mask(mask)
            self.last_mask = mask
        return seg

    # --- tester notes (feedback.py): F9 sends one to the developer's Discord, with a screenshot and the details
    feedback_sender = None

    def feedback_details(self):
        """What helps with a report - and nothing private: source kinds only (no window titles, file names or
        camera names), no looks' contents."""
        p = self.pipe
        info = p.ctx.info
        chain = [it.name for it in walk(p.order) if not it.removing and getattr(it, "on", True)]
        kinds = [f"{n}: {d.get('kind', 'none')}" for n, d in
                 [(1, self.source_desc)] + [(i + 2, d) for i, d in enumerate(self.extra_desc)]
                 if d.get("kind", "none") != "none"]
        seg = self.segmenter
        return {"LumaTRX": VERSION, "Windows": FB.system_line(),
                "Graphics": f"{info.get('GL_RENDERER', '?')} ({info.get('GL_VERSION', '?')})",
                "Frame rate": f"{self.fps} fps at {p.size[0]}x{p.size[1]}",
                "Look": self.current_preset or "-", "Effects": ", ".join(chain)[:400] or "-",
                "Start from": "black" if p.start_black else "Source 1",
                "Sources": ", ".join(kinds) or "-",
                "Audio input": "on" if self.audio.stream else ("reconnecting" if self.audio.lost else "off"),
                "AI mask": f"{seg.kind}, {seg.ms_avg:.0f} ms" if seg and seg.loaded else "off",
                "Output": ("window" if self.out_win.visible else "hidden") + (", Spout" if self.spout else "")
                + (", virtual cam" if self.vcam else "") + (", recording" if self.recorder.recording else ""),
                "Memory": ui.memory_text(),
                "Running for": f"{(time.monotonic() - self.started) / 60:.0f} min",
                "Last crash": FB.crash_tail(os.path.join(DATA, "crash.log"))}

    def send_feedback(self, note, name, png):
        """Keep the note, and send it if this copy knows where to (the webhook file); the result comes back as a
        message on screen."""
        text = FB.compose(note, name, self.feedback_details())
        try:
            FB.save_copy(DATA, text, png)
        except OSError:
            pass
        url = FB.webhook_url(HERE, DATA)
        if not url:
            self.flash("Your note is saved in the LumaTRX folder (sending isn't set up in this copy)", 5)
        elif FB.Sender.too_soon():
            self.flash("Saved - but only one note every 20 seconds is sent, so this one stays here", 5)
        else:
            self.feedback_sender = FB.Sender(url, text, png)
            self.flash("Sending your note...", 3)

    def check_feedback(self):
        s = self.feedback_sender
        if s is None or s.state == "sending":
            return
        self.feedback_sender = None
        if s.state == "sent":
            self.flash("Note sent - thank you!", 4)
        else:
            self.flash(f"Couldn't send the note ({s.error}). It's saved in the LumaTRX folder.", 7)

    # --- panic keys: for when something looks wrong in front of a crowd
    def toggle_blackout(self, on=None):
        """Fade everything that leaves (output window, Spout, virtual cam, recording) to black, or back."""
        p = self.pipe
        p.blackout = (not p.blackout) if on is None else bool(on)
        self.flash("Blackout" if p.blackout else "Blackout off", 2)

    def safe_look(self):
        """The look marked "Use as safe look" (one per project), or None."""
        return next((n for n in self.playlist if self.look_meta.get(n, {}).get("safe")), None)

    def set_safe_look(self, name):
        """Mark one look as the safe look (None: no safe look)."""
        for meta in self.look_meta.values():
            meta.pop("safe", None)
        if name:
            self.set_meta(name, safe=True)
        else:
            self.save_playlist()

    def go_safe(self):
        """Bring on the safe look straight away (and lift a blackout)."""
        name = self.safe_look()
        if not name:
            self.flash("No safe look yet: a look tile's menu > Use as safe look", 5)
            return
        self.pipe.blackout = False
        self.load_preset(name, now=True)
        self.flash(f"Safe look: {name}", 2)

    RETRY_SECS = 3.0   # a lost screen / window is looked for again this often

    def source_lost(self, target):
        """A short note when a chosen source isn't sending: lost and coming back, or None. The picture holds its
        last frame meanwhile (black if it never had one) - never the test pattern."""
        src, desc = self.source_of(target)
        kind = desc.get("kind", "none")
        if kind in ("none", "test"):
            return None
        if getattr(src, "lost", False):
            return "reconnecting..."
        if target in self.retry_at:
            return "lost - looking for it again" if kind in ("screen", "window") else "couldn't open it"
        return None

    def lost_source(self, target, src, desc):
        """A source failed: say so, and for a screen or window keep trying (it may come back: a window reopened,
        a screen after a display change). Its last picture stays meanwhile."""
        name = "Source 1" if target == "main" else f"Source {target + 2}"
        self.flash(f"{name}: {src.error}" + (" - trying again..." if desc.get("kind") in ("screen", "window") else ""), 6)
        try:
            src.close()
        except Exception:
            pass
        if target == "main":
            self.source = None
        else:
            self.extra[target] = None
        self.retry_at[target] = glfw.get_time() + self.RETRY_SECS

    def retry_sources(self, t):
        for target, when in list(self.retry_at.items()):
            src, desc = self.source_of(target)
            if src is not None or desc.get("kind") not in ("screen", "window"):
                if src is not None or desc.get("kind") in ("none", "test"):
                    self.retry_at.pop(target, None)   # replaced meanwhile (or gave up: a file that isn't there)
                continue
            if t < when:
                continue
            new = open_source(desc, self.cameras)
            if new is None or new.error:   # still not there
                if new is not None:
                    new.close()
                self.retry_at[target] = t + self.RETRY_SECS
                continue
            self.retry_at.pop(target, None)
            if target == "main":
                self.source = new
                if self.segmenter:
                    self.segmenter.reset()
            else:
                self.extra[target] = new
            self.flash(f"{'Source 1' if target == 'main' else f'Source {target + 2}'} is back", 3)

    def note_lost_cameras(self):
        """Say once when a camera goes and when it comes back (the same camera: picking another isn't "back")."""
        for target in ["main", 0, 1, 2]:
            src, _desc = self.source_of(target)
            lost = bool(getattr(src, "lost", False))
            before = self.was_lost.get(target)
            if before and before[0] is src and before[1] != lost or (not before or before[0] is not src) and lost:
                name = "Source 1" if target == "main" else f"Source {target + 2}"
                self.flash(f"{name}: {src.name} isn't sending - reconnecting (its last picture holds)"
                           if lost else f"{name}: {src.name} is back", 6 if lost else 3)
            self.was_lost[target] = (src, lost)

    def process(self, t):
        if self.source:
            if self.source.error:
                self.lost_source("main", self.source, self.source_desc)
            elif (frame := self.source.latest()) is not None:
                self.pipe.upload(frame)
        self.retry_sources(t)
        self.note_lost_cameras()
        if self.share_dialog or self.file_dialog:
            raise_dialogs()
        self.finish_share_dialog()
        if self.file_dialog and self.file_dialog[2].ready():
            (target, kind, dialog), self.file_dialog = self.file_dialog, None
            if files := dialog.result():
                self.choose_source(target, {"kind": kind, "path": files[0]})
        used = self.media_slots_used()
        for slot, src in enumerate(self.extra):   # Sources 2-4
            if src is None:
                continue
            # a source no Media Layer is showing pauses (a whole-screen grab costs most of a CPU core)
            src.paused = slot not in used and not (self.cropping and self.cropping["target"] == slot)
            if src.error:   # (its last picture stays in its layers meanwhile)
                self.lost_source(slot, src, self.extra_desc[slot])
            elif (frame := src.latest()) is not None:
                self.pipe.upload_media(slot, frame)

        dt = 0.0 if self.last_t is None else min(t - self.last_t, 0.1)
        self.last_t = t
        au = self.audio
        au.update(t)
        self.airloom.update()   # its own clock (the thread stamps packets with it)
        if self.airloom.connected != self.air_was:   # Airloom opened or closed (or its feed was switched)
            self.air_was = self.airloom.connected
            self.flash(self.airloom.status() if self.air_was else "Airloom stopped sending: its sliders rest", 3)
        if self.band not in au.level:
            self.band = "bass"

        # the tempo follows the kick drum; music with no kick for a while falls back to bass swells
        # (a simple detector with hysteresis, so one swell counts once)
        beat = au.hit_now["kick"]
        bass = au.fast["bass"] if au.stream else 0.0   # the snappy level, whatever Smoothness is set to
        swell = False
        if self.beat_armed and bass > 0.65:
            swell, self.beat_armed = True, False
        elif bass < 0.35:
            self.beat_armed = True
        if swell and t - au.last_kick > 4.0:
            beat = True
        if beat:
            self.beat_until = t + 0.12
        # the beat clock: follows the bass hits (Audio), taps, a set BPM or MIDI clock; shaders and auto-play
        # count its beats, so they keep steady time even when the music goes quiet
        tp = self.tempo
        if tp.source == tempo.MIDI_CLOCK and t - tp.clock_seen > 1.0:
            tp.clock_running = False   # the DAW stopped sending: run on freely
        au.beat_mult = tp.mult
        tp.advance(dt, t, onset=beat, est=au.beat_est if au.stream else None, now=time.perf_counter())
        beat = tp.beat_now
        if beat:
            self.beat_until = t + 0.12
            au.pulse("beat", t)
        level = au.level[self.band] * self.gain
        b = self.pipe.beat
        b["count"], b["since"], b["len"] = float(int(tp.phase)), (tp.phase % 1.0) * tp.beat_len, tp.beat_len
        self.pipe.trans_secs = tp.seconds(self.pipe.trans_time, self.pipe.trans_unit)
        if self.pending_look and tp.phase >= self.pending_look[1] - 1e-6:   # a quantized launch's moment
            name, self.pending_look = self.pending_look[0], None
            self.load_preset(name, now=True)
        self.leave_step(t)
        if self.rec_touch:
            self.rec_step(t)
        lv = self.audio.level
        b["bands"] = (lv["bass"] * self.gain, lv["mid"] * self.gain, lv["high"] * self.gain)
        b["hits"] = (lv["kick"], lv["snare"], lv["hat"], lv["accent"])
        b["slow"] = (lv["energy"], lv["bright"], lv["busy"], lv["pan"])
        b["width"] = lv["width"]
        sw = self.audio.swell
        ph = tp.phase
        fr = ph % 1.0
        b["swell"] = (sw[0] * self.gain, sw[1] * self.gain, sw[2] * self.gain, sw[3] * self.gain)
        # flow clock, beat clock (steps one beat at a time, eased, so a motion lands on every beat), bar position
        b["music"] = (self.audio.flow, math.floor(ph) + fr * fr * (3 - 2 * fr), (ph / tp.beats_per_bar) % 1.0, 0.0)
        self.pipe.audio_tex.write(self.audio.shader_data(t).tobytes())
        if self.auto_mode == AUTO_PLAYLIST and self.playhead is not None:
            self.auto_timeline_step(t)
        elif self.auto_mode:
            every, unit = self.hold_time()
            self.auto_progress += dt / every if unit == 0 else beat / (every * (1 if unit == 1 else tp.beats_per_bar))
            if self.auto_progress >= 1:
                self.auto_progress = 0.0
                self.auto_step()

        self.watch_devices(t)
        self.check_feedback()
        for msg in self.midi.poll():
            self.handle_midi(msg, t)
        self.crossfader_step()
        self.midi_feedback()
        self.track_undo(t)
        cur = self.current_preset
        if (cur and cur not in self.thumb_tried and not self.pipe.outgoing and t - self.preset_t > 1.5
                and not os.path.exists(self.thumb_path(cur))):
            self.save_thumb(cur)
        seg = self.update_segmenter()
        self.update_source_masks()
        er = next((f for f in self.pipe.order if not isinstance(f, Group) and f.id == "cutout" and f.on
                   and not f.removing and f.opts[0] == 7), None)
        self.pipe.alpha_out = (0.02 + 0.23 * er.pvals[0], 0.5 - er.pvals[1] * 0.35) if er else None
        self.plate_tick(t)
        self.morph_step(t)
        self.automate(t)
        self.timeline_step(t)
        # the test pattern only when it's chosen (or nothing is): a lost source holds its last picture instead
        self.pipe.render(t, dt, level, self.source_desc.get("kind", "test") in ("test", "none"))
        if seg and seg.loaded:
            # copy a frame every frame without waiting; hand the previous one over when the AI is free
            small = self.pipe.grab_small_async()
            if small is not None and seg.wants_frame():
                seg.submit(small)

        if self.spout:
            self.spout.send(self.pipe.out.fbo.glo, *self.pipe.size)
            if self.spout.error:
                self.flash(f"Spout stopped: {self.spout.error}", 8)
                self.toggle_spout(False)
        # the recording and the virtual camera share one copy of the output, read back without waiting for the
        # GPU (it arrives a frame late, which nobody can see; waiting for it could stall the whole frame)
        cam_due = self.vcam is not None and t - self.vcam_last >= 1 / VCAM_FPS - 0.002
        frame = self.pipe.read_out_async() if (self.recorder.ready or cam_due) else None
        if self.recorder.ready and frame is not None:
            self.recorder.push(frame, t)
        err = self.recorder.failed()
        if err:
            self.audio.tap = None
            self.flash(err, 6)

        if cam_due:
            self.vcam_last = t
            if frame is not None:
                self.vcam.send(frame)

        if t - self.code_check_t > 2.0:
            self.code_check_t = t
            self.update_ready = code_stamp() != self.code_stamp
        if t - self.session_t > 3.0:
            self.session_t = t
            self.save_session()
            self.check_project()
            in_use = set(walk(self.pipe.order))
            if self.pipe.outgoing:
                in_use |= set(walk(self.pipe.outgoing["order"]))
            if self.picking:
                in_use.add(self.picking)
            self.pipe.drop_unused_copies(in_use)

        self.frames += 1
        if t - self.fps_t >= 1:
            self.fps, self.frames, self.fps_t = self.frames, 0, t



# ---------------------------------------------------------------- main loop

_gl_errors_seen = set()


def run_selftest(app, frame):
    """LumaTRX.exe --selftest: run a few seconds with the AI mask, an effect and Spout on, then write
    selftest.json (in the data folder) and quit. Proves a build has its DLLs, fonts, shaders and model."""
    if frame == 1:
        app.held_session = None
        by_id = {f.id: f for f in app.pipe.effects}
        for fid in ("cutout", "edges"):
            app.add_effect(by_id[fid])
        app.toggle_spout(True)
        app.selftest_subject = new_segmenter("subject")   # the Subject mask model too (no source needs it here)
    subj = app.selftest_subject
    if subj.wants_frame():
        subj.submit(np.random.randint(0, 255, (180, 320, 3), np.uint8))
    subj.take_mask()
    if frame < 300:
        return False
    subj.stop()
    seg = app.segmenter
    report = dict(frozen=FROZEN, fps=app.fps, effects_compiled=len(app.pipe.effects),
                  ai_mask_loaded=bool(seg and seg.loaded), ai_mask_error=seg.error if seg else "not started",
                  ai_mask_ms=round(seg.ms, 1) if seg else None,
                  subject_mask_loaded=subj.loaded and subj.ms > 0, subject_mask_error=subj.error,
                  subject_mask_ms=round(subj.ms, 1),
                  spout=bool(app.spout and not app.spout.error), midi_ports=[n for n, h, _ in app.midi.ports if h],
                  font_ok=bool(ui.S.mono), logo_ok=bool(ui.S.brand), fast_capture=sources.fast_capture_ok(),
                  recording=app.recorder.found, what_you_hear=selftest_loopback())
    info = app.pipe.ctx.info
    report.update(gpu=info.get("GL_RENDERER", "?"), gpu_vendor=info.get("GL_VENDOR", "?"),
                  gl_version=info.get("GL_VERSION", "?"), lumatrx_version=VERSION)
    with open(os.path.join(DATA, "selftest.json"), "w") as fh:
        json.dump(report, fh, indent=1)
    if "--report" in sys.argv:   # the Start menu's "LumaTRX Self-Test": a plain report to read and send back
        ok = lambda v: "OK" if v else "FAILED"
        lines = [f"LumaTRX {VERSION} self-test", "",
                 f"Graphics card:   {report['gpu']}  ({report['gpu_vendor']})",
                 f"OpenGL:          {report['gl_version']}",
                 f"Frame rate:      {report['fps']} fps",
                 f"Effects:         {report['effects_compiled']} compiled",
                 f"AI mask:         {ok(report['ai_mask_loaded'])}" + (f"  ({report['ai_mask_ms']} ms per mask)"
                                                                       if report["ai_mask_loaded"] else
                                                                       f"  {report['ai_mask_error']}"),
                 f"Subject mask:    {ok(report['subject_mask_loaded'])}" + (
                     f"  ({report['subject_mask_ms']} ms per mask)" if report["subject_mask_loaded"] else
                     f"  {report['subject_mask_error'] or ''}"),
                 f"Spout:           {ok(report['spout'])}",
                 f"Screen capture:  {'60 fps (fast)' if report['fast_capture'] else 'standard (about 30 fps)'}",
                 f"What you hear:   {ok(report['what_you_hear'])}",
                 f"Recording:       {report['recording'] or 'FAILED (no H.264 encoder)' if report['recording'] is not None else 'not checked'}",
                 f"Fonts / logo:    {ok(report['font_ok'])} / {ok(report['logo_ok'])}",
                 f"MIDI inputs:     {', '.join(report['midi_ports']) or 'none'}", "",
                 "Please send this to whoever gave you LumaTRX. Thanks for testing!"]
        path = os.path.join(DATA, "LumaTRX self-test.txt")
        with open(path, "w", encoding="utf8") as fh:
            fh.write("\n".join(lines) + "\n")
        try:
            os.startfile(path)
        except OSError:
            pass
    return True


_raised = set()


def raise_dialogs():
    """Bring LumaTRX's open file dialogs in front once each. They open from a helper thread, so Windows can put
    them behind LumaTRX's own windows, where they're easy to miss while LumaTRX waits for an answer."""
    if os.name != "nt":
        return
    user32, me = ctypes.windll.user32, os.getpid()
    found = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def visit(hwnd, _):
        pid = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(pid))
        cls = ctypes.create_unicode_buffer(16)
        user32.GetClassNameW(ctypes.c_void_p(hwnd), cls, 16)
        if pid.value == me and cls.value == "#32770" and user32.IsWindowVisible(ctypes.c_void_p(hwnd)):
            found.append(hwnd)   # a standard dialog window of ours
        return True

    user32.EnumWindows(visit, None)
    for hwnd in found:
        if hwnd in _raised:
            continue
        _raised.add(hwnd)
        h = ctypes.c_void_p(hwnd)
        flags = 0x0001 | 0x0002 | 0x0040   # keep size and position, show
        user32.SetWindowPos(h, ctypes.c_void_p(-1), 0, 0, 0, 0, flags)   # on top of everything,
        user32.SetWindowPos(h, ctypes.c_void_p(-2), 0, 0, 0, 0, flags)   # then an ordinary window again
        user32.SetForegroundWindow(h)


def selftest_loopback():
    """Whether "What you hear" can listen to Windows' default output (briefly opens it)."""
    try:
        import loopback
        outs = loopback.list_outputs()
        if not outs:
            return False
        loopback.LoopbackStream(outs[0][0], lambda *a: None).close()
        return True
    except Exception:
        return False


def set_app_icon(win):
    """LumaTRX's icon (the original artwork) on a window's title bar and taskbar button."""
    icons = {}
    for key, name in (("small", "lumatrx_icon"), ("big", "lumatrx_icon")):
        img = cv2.imread(os.path.join(HERE, "assets", name + ".png"), cv2.IMREAD_UNCHANGED)
        if img is None or img.ndim != 3 or img.shape[2] != 4:
            return
        icons[key] = img
    sizes = (16, 24, 32, 48, 64, 128, 256)   # Windows picks per spot and display scale (taskbar, Alt+Tab, title)
    glfw.set_window_icon(win, len(sizes), [
        (s, s, cv2.cvtColor(cv2.resize(icons["small" if s <= 32 else "big"], (s, s), interpolation=cv2.INTER_AREA),
                            cv2.COLOR_BGRA2RGBA))
        for s in sizes])


def set_taskbar_icon(win):
    """The taskbar button's icon. Run from source, Windows would take it from the Python launcher, not the window,
    so give the window LumaTRX's app ID plus a relaunch command and icon (what a pinned button uses too). Must be
    set before the window is first shown."""
    if os.name != "nt":
        return
    icon = os.path.join(HERE, "assets", "lumatrx.ico")
    if FROZEN:
        command = f'"{sys.executable}"'
    else:
        exe = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        command = f'"{exe if os.path.exists(exe) else sys.executable}" "{os.path.join(HERE, "app.py")}"'

    class GUID(ctypes.Structure):
        _fields_ = [("d1", ctypes.c_ulong), ("d2", ctypes.c_ushort), ("d3", ctypes.c_ushort), ("d4", ctypes.c_ubyte * 8)]

    class PROPERTYKEY(ctypes.Structure):
        _fields_ = [("fmtid", GUID), ("pid", ctypes.c_ulong)]

    class PROPVARIANT(ctypes.Structure):   # only the VT_LPWSTR case is used here
        _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort), ("r2", ctypes.c_ushort),
                    ("r3", ctypes.c_ushort), ("val", ctypes.c_void_p), ("pad", ctypes.c_void_p)]

    def guid(text):
        g = GUID()
        ctypes.windll.ole32.CLSIDFromString(ctypes.c_wchar_p(text), ctypes.byref(g))
        return g

    try:
        hwnd = glfw.get_win32_window(win)
        store = ctypes.c_void_p()
        iid = guid("{886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99}")   # IPropertyStore
        if ctypes.windll.shell32.SHGetPropertyStoreForWindow(ctypes.c_void_p(hwnd), ctypes.byref(iid),
                                                             ctypes.byref(store)) != 0:
            return
        vtbl = ctypes.cast(store, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        set_value = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(PROPERTYKEY),
                                       ctypes.POINTER(PROPVARIANT))(vtbl[6])
        release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtbl[2])
        app_model = guid("{9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3}")   # PKEY_AppUserModel_*
        texts = []
        for pid, text in ((5, APP_ID), (2, command), (3, icon + ",0"), (4, "LumaTRX")):
            buf = ctypes.create_unicode_buffer(text)
            texts.append(buf)
            set_value(store, ctypes.byref(PROPERTYKEY(app_model, pid)),
                      ctypes.byref(PROPVARIANT(31, 0, 0, 0, ctypes.cast(buf, ctypes.c_void_p), None)))
        release(store)
    except (OSError, AttributeError, ValueError):
        pass


def log_gl_errors(stage):
    """Report (once each) GL errors raised during a stage, without crashing the show."""
    while (err := GL.glGetError()) != GL.GL_NO_ERROR:
        if (stage, err) not in _gl_errors_seen:
            _gl_errors_seen.add((stage, err))
            print(f"[LumaTRX] OpenGL error {err} during {stage} (ignored, please report)", flush=True)


def code_stamp():
    """Modification times of LumaTRX's own source files (none when installed: it updates by reinstalling)."""
    stamps = {}
    if FROZEN:
        return stamps
    for name in os.listdir(HERE):
        if name.endswith(".py"):
            try:
                stamps[name] = os.path.getmtime(os.path.join(HERE, name))
            except OSError:
                pass
    return stamps


APP_ID = "LumaTRX.VisualFXEngine"


def main():
    # double-clicked files (Explorer passes them as arguments). One LumaTRX per data folder: a second start hands
    # its files to the running one and quits (opener.py); the self-test always runs on its own.
    selftest_run = "--selftest" in sys.argv
    start_files = opener.files_from_argv(sys.argv)
    if not selftest_run and not opener.first_instance(DATA):
        opener.hand_over(INBOX, start_files)
        return
    # our own taskbar identity: without it Windows files the windows under python.exe and shows Python's icon
    if os.name == "nt":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
        except (AttributeError, OSError):
            pass
    if not glfw.init():
        raise SystemExit("Couldn't start GLFW")
    for hint, v in ((glfw.CONTEXT_VERSION_MAJOR, 3), (glfw.CONTEXT_VERSION_MINOR, 3),
                    (glfw.OPENGL_PROFILE, glfw.OPENGL_CORE_PROFILE), (glfw.OPENGL_FORWARD_COMPAT, True)):
        glfw.window_hint(hint, v)
    glfw.window_hint(glfw.VISIBLE, False)   # shown once the taskbar knows its icon (set_taskbar_icon)
    win = glfw.create_window(1600, 960, "LumaTRX Visual FX Engine", None, None)
    glfw.make_context_current(win)
    glfw.swap_interval(1)

    imgui.create_context()
    imgui.get_io().set_ini_filename("")
    impl = GlfwRenderer(win)
    ui.setup_style()
    ctx = moderngl.create_context()

    out_win = OutputWindow(share=win)
    ui.S.windows = [win, out_win.win]
    ui.tint_title_bars()   # before they're shown, so they never flash white
    for w in (out_win.win, win):
        set_app_icon(w)
        set_taskbar_icon(w)
        glfw.show_window(w)
    x, y = glfw.get_window_pos(win)
    glfw.set_window_pos(out_win.win, x + 420, y + 120)
    glfw.make_context_current(win)
    glfw.focus_window(win)

    app = App(ctx, out_win)
    selftest = 0 if selftest_run else None   # build check: see run_selftest
    dropped = []   # files dragged onto the window from Explorer (taken after poll_events)
    glfw.set_drop_callback(win, lambda _w, paths: dropped.extend(paths))
    if start_files:
        app.open_files(start_files, double_click=True)
    inbox_t = 0.0
    try:
        while not glfw.window_should_close(win) and not app.restart_requested:
            if selftest is not None:
                selftest += 1
                if run_selftest(app, selftest):
                    break
            glfw.poll_events()
            if dropped:   # onto the Looks library window: into the library; anywhere else: the playlist
                paths, dropped[:] = list(dropped), []
                app.open_files(paths, ui.library_drop_folder(*glfw.get_cursor_pos(win)))
            if glfw.get_time() - inbox_t > 0.5:   # a double-clicked file handed over by a second start
                inbox_t = glfw.get_time()
                for paths in opener.take(INBOX) or []:
                    if glfw.get_window_attrib(win, glfw.ICONIFIED):
                        glfw.restore_window(win)
                    glfw.focus_window(win)
                    glfw.request_window_attention(win)   # (Windows may not let it jump in front: it flashes)
                    if paths:   # double-clicked in Explorer while this LumaTRX was open
                        app.open_files(paths, double_click=True)
            impl.process_inputs()
            glfw.make_context_current(win)

            log_gl_errors("output window / frame start")
            app.process(glfw.get_time())
            log_gl_errors("effects")

            imgui.new_frame()
            ui.draw(app)
            imgui.render()
            ctx.screen.use()
            ctx.clear(0.027, 0.027, 0.043, 1)
            impl.render(imgui.get_draw_data())
            if ui.S.feedback_grab:   # F9: this frame, as it was, for the note's screenshot
                ui.grab_feedback_shot(ctx, win)
            log_gl_errors("UI drawing")
            glfw.swap_buffers(win)

            out_win.draw(app.pipe.out.tex)
        app.clean_exit()   # only reached when the loop ends normally (not on a crash)
    finally:
        app.save_session()   # so closing or restarting never loses the current setup
        app.set_source(None, "")
        for src in app.extra:
            if src:
                src.close()
        app.audio.close()
        app.airloom.close()
        app.midi.close()   # free the ports, so a relaunch (or another program) can open them
        app.lights_off()
        app.midi_out.close()
        app.audio.tap = None
        app.recorder.close()   # finish the file properly and let the recording helper go
        if app.spout:
            app.spout.close()   # unlists "LumaTRX" so receivers don't wait for it
        if app.vcam:
            app.vcam.close()
        if app.segmenter:
            app.segmenter.stop()   # let the background-removal worker finish cleanly
        impl.shutdown()
        glfw.terminate()
    if app.restart_requested:  # relaunch with the updated code (camera and windows are released above)
        opener.release()   # or the new one would think this one is still running and hand over to it
        subprocess.Popen([sys.executable] if FROZEN else [sys.executable, os.path.join(HERE, "app.py")],
                         cwd=DATA if FROZEN else HERE)


if __name__ == "__main__":
    try:
        main()
    except Exception:   # a relaunched LumaTRX has no console, so keep the error somewhere findable
        import traceback
        with open(os.path.join(DATA, "crash.log"), "a", encoding="utf8") as fh:
            fh.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')}\n{traceback.format_exc()}")
        raise
