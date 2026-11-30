"""Turns a time range into a vertical clip: 9:16 layout, bouncy word captions, hook title, cover."""
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import config, roman
from .media import NO_WINDOW, retry_file_busy, run

W, H = config.OUT_W, config.OUT_H

# ASS colours are &HBBGGRR. `size` is the ASS font size (line height); _Font turns it into real pixels.
STYLES = {
    "bounce": {"label": "Прыгающие", "font": "Poppins ExtraBold", "size": 132, "base": "FFFFFF", "active": "00F0FF",
               "strong": "FFFFFF", "outline": 7, "pop": 112, "upper": True, "per": 3},
    "hype": {"label": "Акцентные", "font": "Anton", "size": 152, "base": "FFFFFF", "active": "3C3CFF",
             "strong": "00D7FF", "outline": 7, "pop": 114, "upper": True, "per": 2},
    "clean": {"label": "Простые", "font": "Poppins ExtraBold", "size": 100, "base": "FFFFFF", "active": "6BD7FF",
              "strong": "FFFFFF", "outline": 5, "pop": 106, "upper": False, "per": 4},
    "karaoke": {"label": "Караоке", "font": "Poppins ExtraBold", "size": 104, "base": "FFFFFF", "active": "A9F586",
                "strong": "FFFFFF", "outline": 5, "pop": 100, "upper": False, "per": 4},
    "neon": {"label": "Неон", "font": "Archivo Black", "size": 112, "base": "F9E9FF", "active": "FF9EDC",
             "strong": "F9E9FF", "outline": 6, "edge": "4D1542", "shadow": 5, "pop": 108, "upper": True, "per": 3},
    "cinema": {"label": "Кино", "font": "Poppins ExtraBold", "size": 84, "base": "F6F5FF", "outline": 4,
               "upper": False, "per": 5, "line": True, "box": "171717"},
    "mono": {"label": "Монохром", "font": "Archivo Black", "size": 104, "base": "111111", "outline": 0,
             "upper": True, "per": 3, "line": True, "box": "FFFFFF"},
}
HOOK = {"font": "Poppins ExtraBold", "size": 96, "ink": "14100E", "box": "FFFFFF", "pad_x": 36, "pad_y": 22, "radius": 26,
        "max_w": 900}
FONT_FILES = {"Poppins ExtraBold": "Poppins-ExtraBold.ttf", "Anton": "Anton-Regular.ttf", "Archivo Black": "ArchivoBlack-Regular.ttf"}
CAP_MAX_W = 960   # captions never run wider than this, whatever is said


class _Font:
    """Measures text exactly as the renderer will draw it, so every word can be placed by hand: the highlighted
    word can grow without pushing its neighbours, and the heading box fits its text."""
    _cache: dict = {}

    def __init__(self, name):
        import struct
        path = Path(__file__).resolve().parent / "fonts" / FONT_FILES.get(name, FONT_FILES["Poppins ExtraBold"])
        d = path.read_bytes()
        tables = {}
        for i in range(struct.unpack(">H", d[4:6])[0]):
            tag, _, off, _ = struct.unpack(">4sIII", d[12 + 16 * i: 28 + 16 * i])
            tables[tag] = off
        self.upm = struct.unpack(">H", d[tables[b"head"] + 18: tables[b"head"] + 20])[0]
        o = tables[b"OS/2"]
        self.asc, self.desc = struct.unpack(">HH", d[o + 74: o + 78])      # what the renderer sizes the font by
        self.cap = struct.unpack(">h", d[o + 88: o + 90])[0] or int(self.upm * 0.7)
        self.path = str(path)
        self._pil = {}

    @classmethod
    def get(cls, name):
        if name not in cls._cache:
            cls._cache[name] = cls(name)
        return cls._cache[name]

    def em(self, size):
        return size * self.upm / (self.asc + self.desc)

    def width(self, text, size):
        """Pixels wide at this ASS size."""
        try:
            from PIL import ImageFont
            if "f" not in self._pil:
                self._pil["f"] = ImageFont.truetype(self.path, 200)
            return self._pil["f"].getlength(text) * self.em(size) / 200
        except Exception:  # noqa: BLE001 - no measuring library: a fair estimate keeps clips rendering
            return len(text) * self.em(size) * 0.62

    def cap_shift(self, size):
        """How far below the anchor the middle of a capital letter sits when text is centred on a point."""
        return ((self.asc - self.desc) / 2 - self.cap / 2) * size / (self.asc + self.desc)


CAPTION_LEAD = 0.0  # measured: word stamps are within 0.15 s of the voice, so no shift is needed
def install_fonts():
    """Copy the bundled caption fonts next to the data, so captions look the same on every machine and server."""
    src = Path(__file__).resolve().parent / "fonts"
    for f in src.glob("*.ttf"):
        if not (config.FONTS_DIR / f.name).exists():
            shutil.copyfile(f, config.FONTS_DIR / f.name)


LAYOUTS = {"blur": "Full frame + blurred fill", "zoom": "Zoomed in + blurred fill", "crop": "Fill the screen (centre crop)",
           "left": "Fill the screen, keep the left side", "right": "Fill the screen, keep the right side",
           "fit": "Full frame on black", "split": "Split screen: left half on top, right half below (two people)",
           "gameplay": "Gameplay fills the screen, facecam in the corner"}
_FILLS = ("crop", "left", "right", "gameplay")      # layouts where the picture covers the whole frame


def _ts(t):
    t = max(0.0, t)
    h, m = int(t // 3600), int(t % 3600 // 60)
    return f"{h}:{m:02d}:{t % 60:05.2f}"


def _clean(text):
    return re.sub(r"[\x00-\x1f\x7f]+", " ", re.sub(r"[{}\\]", "", str(text))).strip()


def _key(word):
    return re.sub(r"[^a-z0-9']", "", word.lower())


def _groups(words, per):
    out, cur = [], []
    for w in words:
        if cur and (len(cur) >= per or sum(len(x["w"]) for x in cur) + len(w["w"]) > 16
                    or w["s"] - cur[-1]["e"] > 0.45 or cur[-1]["w"][-1:] in ".?!"):
            out.append(cur)
            cur = []
        cur.append(w)
    if cur:
        out.append(cur)
    return out


def geometry(src_w, src_h, layout):
    """Where the video sits in the 1080x1920 frame, and where hook and captions go."""
    if src_h >= src_w and layout != "crop":
        layout = "crop"  # already vertical or square: nothing to gain from a blurred fill
    if layout not in LAYOUTS:
        layout = "blur"
    if layout in ("blur", "fit"):
        fg_h = min(H, int(round(W * src_h / src_w / 2)) * 2)
    elif layout == "zoom":
        fg_h = 1000
    else:
        fg_h = H
    top = (H - fg_h) // 2
    if layout in _FILLS:
        return layout, fg_h, 300, 1380
    if layout == "split":
        return layout, fg_h, 230, H // 2        # captions sit on the line between the two people
    return layout, fg_h, max(230, top - 190), min(1640, top + fg_h + 180)


def _hook_events(hook, dur, y):
    """The heading: dark text in a white rounded box that fits it, on one line or two balanced ones."""
    f, size = _Font.get(HOOK["font"]), HOOK["size"]
    words = hook.split()
    if not words:
        return []
    lines = [" ".join(words)]
    if f.width(lines[0], size) > HOOK["max_w"] and len(words) > 1:      # two lines, split where they come out most even
        cut = min(range(1, len(words)), key=lambda i: max(f.width(" ".join(words[:i]), size), f.width(" ".join(words[i:]), size)))
        lines = [" ".join(words[:cut]), " ".join(words[cut:])]
    widest = max(f.width(l, size) for l in lines)
    if widest > HOOK["max_w"]:
        size = max(40, int(size * HOOK["max_w"] / widest))
        widest = max(f.width(l, size) for l in lines)
    line_h = f.em(size) * 1.16
    bw, bh = widest + 2 * HOOK["pad_x"], line_h * len(lines) + 2 * HOOK["pad_y"]
    x0, y0, r = (W - bw) / 2, y - bh / 2, min(HOOK["radius"], bh / 2)
    x1, y1 = x0 + bw, y0 + bh
    n = lambda v: f"{v:.0f}"                                                         # noqa: E731
    box = (f"m {n(x0 + r)} {n(y0)} l {n(x1 - r)} {n(y0)} b {n(x1)} {n(y0)} {n(x1)} {n(y0)} {n(x1)} {n(y0 + r)} "
           f"l {n(x1)} {n(y1 - r)} b {n(x1)} {n(y1)} {n(x1)} {n(y1)} {n(x1 - r)} {n(y1)} "
           f"l {n(x0 + r)} {n(y1)} b {n(x0)} {n(y1)} {n(x0)} {n(y1)} {n(x0)} {n(y1 - r)} "
           f"l {n(x0)} {n(y0 + r)} b {n(x0)} {n(y0)} {n(x0)} {n(y0)} {n(x0 + r)} {n(y0)}")
    span = f"{_ts(0)},{_ts(dur)}"
    ev = [f"Dialogue: 3,{span},Hook,,0,0,0,,{{\\an7\\pos(0,0)\\fad(160,0)\\c&H{HOOK['box']}&\\p1}}{box}{{\\p0}}"]
    for i, line in enumerate(lines):
        cy = y - line_h * (len(lines) - 1) / 2 + i * line_h - f.cap_shift(size)
        ev.append(f"Dialogue: 4,{span},Hook,,0,0,0,,{{\\an5\\pos({W // 2},{cy:.0f})\\fad(160,0)\\fs{size}}}{line}")
    return ev


def build_ass(words, start, end, hook, style_name, highlight, hook_y, cap_y) -> str:
    st = STYLES.get(style_name, STYLES["bounce"])
    words = [dict(w, s=w["s"] - CAPTION_LEAD, e=w["e"] - CAPTION_LEAD) for w in words]
    strong = {_key(h) for h in highlight if _key(h)}
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,{st['font']},{st['size']},&H00{st['base']},&H00{st['base']},&H00{st.get('edge', '000000')},&H00000000,0,0,0,0,100,100,0,0,{3 if st.get('line') else 1},{st['outline']},{st.get('shadow', 0)},5,0,0,0,1
Style: Hook,{HOOK['font']},{HOOK['size']},&H00{HOOK['ink']},&H00{HOOK['ink']},&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,5,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    dur = end - start
    ev = _hook_events(_clean(hook), dur, hook_y)
    f = _Font.get(st["font"])
    inside = [dict(w, w=_clean(w["w"])) for w in words if w["s"] >= start - 0.05 and w["s"] < end]
    inside = sorted((w for w in inside if w["w"]), key=lambda w: w["s"])
    for i, w in enumerate(inside[:-1]):
        w["e"] = max(w["s"], min(w["e"], inside[i + 1]["s"]))
    groups = _groups(inside, st["per"])
    for gi, g in enumerate(groups):
        g_start = max(0.0, g[0]["s"] - start)
        g_end = min(g[-1]["e"] + 0.25, groups[gi + 1][0]["s"] if gi + 1 < len(groups) else end) - start
        if g_end - g_start < 0.02:
            continue
        texts = []
        for x in g:
            t = re.sub(r"[.,;:]+$", "", x["w"])
            texts.append(t.upper() if st["upper"] else t)
        if st.get("line") and all(roman.drawable(t) for t in texts):
            line = " ".join(texts)
            size = st["size"]
            width = f.width(line, size)
            if width > CAP_MAX_W - 32:
                size = max(16, int(size * (CAP_MAX_W - 32) / width))
            pos = f"\\an5\\pos({W // 2},{cap_y - f.cap_shift(size):.0f})\\fs{size}\\fad(100,100)\\3c&H{st['box']}&\\bord{max(8, size // 5)}"
            ev.append(f"Dialogue: 1,{_ts(g_start)},{_ts(g_end)},Cap,,0,0,0,,{{{pos}}}{line}")
            continue
        if not all(roman.drawable(t) for t in texts):
            # A script the caption font cannot draw (Japanese, Thai, Chinese...): its words cannot be measured, so
            # they are not placed one by one. The line is drawn whole and centred, in a font the system has for it.
            line = " ".join(texts).replace("{", "｛").replace("}", "｝").replace(chr(92), "＼")
            fs = max(44, min(int(st["size"] * 0.7), int(1500 / max(1, len(line)) * 1.6)))
            ev.append(f"Dialogue: 1,{_ts(g_start)},{_ts(g_end)},Cap,,60,60,0,,{{\\an5\\pos({W // 2},{cap_y:.0f})\\q0\\fnArial\\fs{fs}}}{line}")
            continue
        size = st["size"]
        gap = f.width("n n", size) - 2 * f.width("n", size) + (2 * st["outline"] + 6) * size / st["size"]   # a space, plus room for both outlines
        total = sum(f.width(t, size) for t in texts) + gap * (len(texts) - 1)
        if total > CAP_MAX_W:                                  # a long phrase: shrink it to fit, never run off the frame
            size = max(36, int(size * CAP_MAX_W / total))
            gap = f.width("n n", size) - 2 * f.width("n", size) + (2 * st["outline"] + 6) * size / st["size"]   # a space, plus room for both outlines
            total = sum(f.width(t, size) for t in texts) + gap * (len(texts) - 1)
        cy = cap_y - f.cap_shift(size)
        x = (W - total) / 2
        p = st["pop"]
        for i, (w, t) in enumerate(zip(g, texts)):
            wd = f.width(t, size)
            p = max(104, min(st["pop"], 100 + int(2200 / max(wd, 1))))   # long words grow less, so they never touch their neighbours
            pos = f"\\an5\\pos({x + wd / 2:.0f},{cy:.0f})\\fs{size}"
            x += wd + gap
            a = max(g_start, w["s"] - start)
            b = (g[i + 1]["s"] - start) if i + 1 < len(g) else g_end
            base = st["strong"] if _key(w["w"]) in strong else st["base"]
            if a - g_start >= 0.02:                                                   # waiting to be said
                ev.append(f"Dialogue: 1,{_ts(g_start)},{_ts(a)},Cap,,0,0,0,,{{{pos}\\c&H{base}&}}{t}")
            if b - a >= 0.02:
                pop = "" if st["pop"] == 100 else (f"\\fscx94\\fscy94\\t(0,90,\\fscx{p}\\fscy{p})"
                                                     f"\\t(90,200,\\fscx{p - 5}\\fscy{p - 5})")
                ev.append(f"Dialogue: 2,{_ts(a)},{_ts(b)},Cap,,0,0,0,,{{{pos}\\c&H{st['active']}&{pop}}}{t}")
            if g_end - b >= 0.02:
                settle = "" if st["pop"] == 100 else f"\\fscx{p - 5}\\fscy{p - 5}\\t(0,90,\\fscx100\\fscy100)"
                ev.append(f"Dialogue: 1,{_ts(b)},{_ts(g_end)},Cap,,0,0,0,,{{{pos}\\c&H{base}&{settle}}}{t}")
    return head + "\n".join(ev) + "\n"


PIP_W = 380            # how wide the facecam is in the 1080-wide frame
PIP_MARGIN = 26


def _filter(layout, fg_h, facecam=None):
    if layout == "gameplay" and facecam:
        # The game fills the screen, and the webcam sits in the top corner of it, so a viewer sees
        # the play and the face at the same time.
        fx, fy, fw, fh = (int(v) for v in facecam)
        if fw > 8 and fh > 8:
            pip_h = max(2, int(round(PIP_W * fh / fw)))
            return (f"[0:v]fps={config.OUT_FPS},split=2[base][fc];"
                    f"[base]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1[b];"
                    f"[fc]crop={fw}:{fh}:{fx}:{fy},scale={PIP_W}:{pip_h},setsar=1[p];"
                    f"[b][p]overlay={W - PIP_W - PIP_MARGIN}:{PIP_MARGIN}[v0];")
    fill = f"[0:v]fps={config.OUT_FPS},scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}"
    if layout == "crop" or (layout == "gameplay" and not facecam):
        return fill + ",setsar=1[v0];"
    if layout == "left":
        return fill + ":0:0,setsar=1[v0];"
    if layout == "right":
        return fill + ":in_w-out_w:0,setsar=1[v0];"
    if layout == "fit":
        return f"[0:v]fps={config.OUT_FPS},scale={W}:{fg_h},pad={W}:{H}:0:(oh-ih)/2:black,setsar=1[v0];"
    if layout == "split":
        half = f"scale={W}:{H // 2}:force_original_aspect_ratio=increase,crop={W}:{H // 2}"
        return (f"[0:v]fps={config.OUT_FPS},split=2[l][r];[l]crop=iw/2:ih:0:0,{half}[t];"
                f"[r]crop=iw/2:ih:iw/2:0,{half}[u];[t][u]vstack,setsar=1[v0];")
    return (f"[0:v]fps={config.OUT_FPS},split=2[a][b];"
            f"[a]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,boxblur=6:2,"
            f"scale={W}:{H},eq=brightness=-0.14:saturation=1.15[bg];"
            f"[b]scale={W}:{fg_h}:force_original_aspect_ratio=increase,crop={W}:{fg_h}[fg];"
            f"[bg][fg]overlay=0:(H-h)/2,setsar=1[v0];")


def _hook_y(layout, hook_y, facecam=None):
    """Where the heading goes. In the gameplay layout the webcam sits in the top corner, so a heading
    across the top would run under it: it goes just below the picture instead."""
    if layout == "gameplay" and facecam and len(facecam) == 4 and facecam[2] > 8:
        return PIP_MARGIN + int(round(PIP_W * facecam[3] / facecam[2])) + 32
    return hook_y


_qsv_ok = None
RENDER_SECONDS = 600      # one clip's video encode; far beyond normal, so a frozen encoder is stopped, not waited on


def render_clip(src: Path, out_dir: Path, name: str, clip: dict, words: list, src_w: int, src_h: int) -> dict:
    """Writes <name>.mp4, <name>.jpg and <name>.ass into out_dir. Returns file names."""
    out_dir.mkdir(parents=True, exist_ok=True)
    start, end = clip["start"], clip["end"]
    layout, fg_h, hook_y, cap_y = geometry(src_w, src_h, clip.get("layout", "blur"))
    face = clip.get("facecam")
    if layout == "gameplay" and not (face and len(face) == 4):
        layout = "crop"     # no webcam found: the game fills the screen, which is still the right shape
    hook_y = _hook_y(layout, hook_y, face)
    ass = build_ass(words if clip.get("captions", True) else [], start, end, clip.get("hook", ""), clip.get("style", "bounce"),
                    clip.get("highlight_words", []), hook_y, cap_y)
    # The clip is made in a short work folder and moved into place afterwards. The caption step of ffmpeg cannot
    # open files whose full path is longer than 260 characters on Windows, which a data folder deep inside other
    # folders easily reaches. Inside the work folder every name is short and relative (a drive colon would also
    # break the filter syntax).
    work = Path(tempfile.mkdtemp(prefix="pk"))
    try:
        # The title and description are also written into the file itself, for any place that reads them from it.
        meta = {"title": clip.get("title") or "", "description": clip.get("description") or "", "comment": clip.get("description") or ""}
        return _render_in(work, src, out_dir, name, start, end, layout, fg_h, ass, face=face, meta=meta,
                          ad_path=clip.get("ad_path"), ad_position=clip.get("ad_position", 50),
                          postroll_path=clip.get("postroll_path"), has_audio=clip.get("has_audio", True))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _render_in(work: Path, src: Path, out_dir: Path, name: str, start, end, layout, fg_h, ass: str, face=None, meta=None, ad_path=None, ad_position=50, postroll_path=None, has_audio=True) -> dict:
    global _qsv_ok
    (work / f"{name}.ass").write_text(ass, encoding="utf-8")
    (work / "f").mkdir()
    for f in config.FONTS_DIR.glob("*.ttf"):
        shutil.copyfile(f, work / "f" / f.name)
    fc = _filter(layout, fg_h, face) + f"[v0]ass={name}.ass:fontsdir=f[v]"
    base = ["ffmpeg", "-y", "-v", "error", "-ss", f"{start:.2f}", "-t", f"{end - start:.2f}", "-i", str(src),
           ]
    if not has_audio:
        base += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
    base += ["-filter_complex", fc, "-map", "[v]", "-map", "0:a:0" if has_audio else "1:a:0",
             "-af", "loudnorm=I=-14:TP=-1.5:LRA=11" if has_audio else "anull",
            "-c:a", "aac", "-b:a", "160k", "-ar", "48000"]
    if not has_audio:
        base += ["-shortest"]
    for k, v in (meta or {}).items():
        if v:
            base += ["-metadata", f"{k}={v}"]
    base += ["-movflags", "+faststart", "-pix_fmt"]
    encoders = []
    if _qsv_ok is not False:
        encoders.append(("qsv", ["nv12", "-c:v", "h264_qsv", "-global_quality", "23", "-preset", "fast"]))
    encoders.append(("x264", ["yuv420p", "-c:v", "libx264", "-crf", "21", "-preset", "superfast"]))
    err = None
    for label, enc in encoders:
        p = subprocess.run(base + enc + [f"{name}.mp4"], cwd=work, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", creationflags=NO_WINDOW, timeout=RENDER_SECONDS)
        if p.returncode == 0:
            if label == "qsv":
                _qsv_ok = True
            break
        err = p.stderr[-1200:]
        if label == "qsv":
            _qsv_ok = False
    else:
        raise RuntimeError(f"Render failed: {err}")
    cover_t = min(1.2, (end - start) / 2)
    run(["ffmpeg", "-y", "-v", "error", "-ss", f"{cover_t:.2f}", "-i", f"{name}.mp4", "-frames:v", "1",
         "-q:v", "3", f"{name}.jpg"], cwd=work)
    cover_auto = False
    try:
        cover_auto = _auto_cover(work, name, (meta or {}).get("title"), end - start)
    except Exception:
        pass  # the ordinary poster remains usable if styling fails
    if ad_path:
        _add_video_ad(work, name, ad_path, ad_position)
    if postroll_path:
        _append_postroll(work, name, postroll_path)
    for ext in ("mp4", "jpg", "ass"):
        retry_file_busy(lambda: shutil.move(str(work / f"{name}.{ext}"), str(out_dir / f"{name}.{ext}")))
    return {"file": f"{name}.mp4", "cover": f"{name}.jpg", "layout_used": layout, "cover_auto": cover_auto}


def _auto_cover(work, name, title, duration):
    """Style a poster for this clip; do it before stitching in any ads."""
    from PIL import Image, ImageDraw, ImageFont, ImageOps

    title = " ".join(str(title or "").split())[:100]
    if not title:
        return False
    poster = work / f"{name}.jpg"
    font_files = [
        Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "arialbd.ttf",
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
        Path(__file__).resolve().parent / "fonts" / "Poppins-ExtraBold.ttf",
    ]
    font_file = next(path for path in font_files if path.is_file())
    with Image.open(poster) as image:
        canvas = ImageOps.fit(image.convert("RGB"), (1080, 1920))
    draw = ImageDraw.Draw(canvas, "RGBA")
    for y in range(760, 1920):
        alpha = round(238 * ((y - 760) / 1160) ** .85)
        draw.line((0, y, 1080, y), fill=(19, 12, 10, alpha))
    size = 112
    while True:
        font = ImageFont.truetype(str(font_file), size)
        rows, line = [], ""
        for word in title.upper().split():
            nxt = (line + " " + word).strip()
            if line and draw.textlength(nxt, font=font) > 930:
                rows.append(line)
                line = word
            else:
                line = nxt
        if line:
            rows.append(line)
        if (len(rows) <= 3 and max(draw.textlength(row, font=font) for row in rows) <= 930) or size <= 58:
            break
        size -= 6
    if len(rows) > 4:
        rows = rows[:4]
        rows[-1] += "…"
    for i, row in enumerate(rows):
        while row and draw.textlength(row, font=font) > 930:
            row = row[:-2].rstrip() + "…" if len(row) > 2 else ""
        rows[i] = row
    top = 1330 - (len(rows) - 1) * (size + 4)
    draw.rectangle((72, top - 36, 172, top - 29), fill="#ffbc58")
    for i, row in enumerate(rows):
        draw.text((72, top + i * (size + 4)), row, font=font, anchor="lt",
                  fill="#ffbc58" if i == len(rows) - 1 else "#fff3e1",
                  stroke_width=2, stroke_fill="#251910")
    if duration >= 2:
        for i, fraction in enumerate((.18, .77)):
            snap = work / f"auto-cover-{i}.jpg"
            try:
                run(["ffmpeg", "-y", "-v", "error", "-ss", f"{duration*fraction:.2f}", "-i", f"{name}.mp4",
                     "-frames:v", "1", "-vf", "scale=480:-2", str(snap)], cwd=work, timeout=10)
                with Image.open(snap) as image:
                    x = 72 + i * 484
                    draw.rectangle((x-3, 1517, x+455, 1795), fill="#fff3e1")
                    canvas.paste(ImageOps.fit(image.convert("RGB"), (452, 272)), (x, 1520))
            except Exception:
                continue
    dest = work / "styled-cover.jpg"
    canvas.save(dest, "JPEG", quality=90, optimize=True)
    dest.replace(poster)
    return True


def ad_info(path):
    data = json.loads(run(["ffprobe", "-v", "error", "-protocol_whitelist", "file",
                           "-format_whitelist", "mov,matroska,webm", "-show_streams", "-show_format", "-of", "json", str(path)],
                          timeout=10))
    streams = data["streams"]
    video = next((s for s in streams if s["codec_type"] == "video" and not s.get("disposition", {}).get("attached_pic")), None)
    duration = float(video.get("duration") or data["format"]["duration"]) if video else 0
    if not video or not .3 <= duration <= 30 or not 16 <= int(video["width"]) <= 3840 or not 16 <= int(video["height"]) <= 3840:
        raise ValueError("Неподдерживаемое рекламное видео.")
    return duration, any(s["codec_type"] == "audio" for s in streams), video["index"]


def _add_video_ad(work, name, ad_path, percent):
    clip = work / f"{name}.mp4"
    length = _clip_duration(clip)
    duration, has_audio, stream = ad_info(ad_path)
    frame = min(max(round(length * percent / 100 * 30), 1), max(round(length * 30) - 1, 1))
    point = frame / 30
    dim_w, dim_h = int(W * .84 // 2) * 2, int(H * .84 // 2) * 2
    audio = "aformat=sample_rates=48000:channel_layouts=stereo"
    f = [
        "[0:v:0]fps=30,setsar=1,format=yuv420p,split=3[before][frame][after]",
        f"[before]trim=end_frame={frame},setpts=PTS-STARTPTS[v0]",
        f"[frame]trim=start_frame={frame}:end_frame={frame + 1},setpts=PTS-STARTPTS,tpad=stop_mode=clone:stop_duration={duration},trim=duration={duration}[still]",
        f"[after]trim=start_frame={frame},setpts=PTS-STARTPTS[v2]",
        f"[1:{stream}]fps=30,scale={dim_w}:{dim_h}:force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1,format=rgba,colorkey=0x00FF00:0.27:0.09,setpts=PTS-STARTPTS[ad]",
        "[still][ad]overlay=(W-w)/2:(H-h)/2:shortest=0[v1]",
        f"[0:a:0]{audio},asplit=2[ab][aa]",
        f"[ab]atrim=end={point},asetpts=PTS-STARTPTS[a0]",
        f"[aa]atrim=start={point},asetpts=PTS-STARTPTS[a2]",
        (f"[1:a:0]{audio},asetpts=PTS-STARTPTS,apad,atrim=duration={duration}[a1]" if has_audio
         else f"anullsrc=r=48000:cl=stereo,atrim=duration={duration}[a1]"),
        "[v0][a0][v1][a1][v2][a2]concat=n=3:v=1:a=1[v][a]",
    ]
    run(["ffmpeg", "-v", "error", "-y", "-i", str(clip), "-protocol_whitelist", "file",
         "-format_whitelist", "mov,matroska,webm", "-i", str(ad_path), "-filter_complex_threads", "1",
         "-filter_complex", ";".join(f), "-map", "[v]", "-map", "[a]", "-map_metadata", "0",
         "-c:v", "libx264", "-preset", "superfast", "-crf", "21", "-c:a", "aac", "-movflags", "+faststart",
         str(work / "with-ad.mp4")], cwd=work, timeout=RENDER_SECONDS)
    (work / "with-ad.mp4").replace(clip)


def _append_postroll(work, name, ad_path):
    clip = work / f"{name}.mp4"
    output = work / "with-postroll.mp4"
    duration, has_audio, stream = ad_info(ad_path)
    audio = "aformat=sample_rates=48000:channel_layouts=stereo"
    scale = f"scale={W}:{H}:force_original_aspect_ratio=decrease:force_divisible_by=2,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2"
    filters = [
        "[0:v:0]fps=30,setsar=1,format=yuv420p,setpts=PTS-STARTPTS[v0]",
        f"[1:{stream}]fps=30,{scale},setsar=1,format=yuv420p,setpts=PTS-STARTPTS[v1]",
        f"[0:a:0]{audio},asetpts=PTS-STARTPTS[a0]",
        (f"[1:a:0]{audio},asetpts=PTS-STARTPTS,apad,atrim=duration={duration}[a1]" if has_audio
         else f"anullsrc=r=48000:cl=stereo,atrim=duration={duration}[a1]"),
        "[v0][a0][v1][a1]concat=n=2:v=1:a=1[v][a]",
    ]
    run(["ffmpeg", "-v", "error", "-y", "-i", str(clip), "-protocol_whitelist", "file",
         "-format_whitelist", "mov,matroska,webm", "-i", str(ad_path), "-filter_complex_threads", "1",
         "-filter_complex", ";".join(filters), "-map", "[v]", "-map", "[a]", "-map_metadata", "0",
         "-c:v", "libx264", "-preset", "superfast", "-crf", "21", "-c:a", "aac", "-movflags", "+faststart",
         str(output)], cwd=work, timeout=RENDER_SECONDS)
    output.replace(clip)


def _clip_duration(path):
    return float(run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                       "-of", "default=noprint_wrappers=1:nokey=1", str(path)], timeout=10))
