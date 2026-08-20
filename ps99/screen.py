"""The vision plane: capture, template matching and digit reading. Spec 7.1.

The core principle (1) still holds -- anything the API or the log can answer must
never be answered by OCR. This module exists for the one thing neither plane can
reach: **what is on a booth sign right now.**

That gap is worth stating plainly, because it decides the whole automation
design. The public API exposes booth *history* -- completed sales, with a
timestamp and a price. It exposes **no live listings endpoint**. There is no way
to ask "who is selling a Huge Chill Parrot for under 8M right now". So a buyer
has to read the stand, and reading the stand means pixels.

Implementation notes:

- **No OpenCV.** `matchTemplate`'s `TM_CCOEFF_NORMED` is reimplemented on numpy
  with an FFT correlation and integral images for the local mean and variance.
  Same result, one less dependency, and the project stays installable on a bare
  Python.
- **Capture is PIL `ImageGrab`** at ~0.1 s for a full screen, which is ample --
  nothing here needs a frame rate. `dxcam` is faster but currently drags in cv2,
  so it is an optional upgrade rather than a requirement.
- **Coordinates are window-relative fractions, never screen pixels** (7.1).
  Roblox rescales its UI; a hardcoded pixel rots the first time the window
  changes size. Regions are stored as `(x0, y0, x1, y1)` in 0..1.
- **Digits come from a glyph atlas, not Tesseract** (7.1) -- PS99's stylised
  font defeats general OCR. The atlas has to be taught the glyphs once, from
  labelled crops; until it is, price reading honestly reports that it cannot
  read rather than guessing. A confident wrong price is far worse than no price.
"""
import json
import time
from pathlib import Path

import numpy as np

from . import config

try:
    from PIL import Image, ImageGrab
    HAVE_PIL = True
except ImportError:                                     # pragma: no cover
    HAVE_PIL = False

ASSETS = Path(config.DATA) / "vision"
TEMPLATES = ASSETS / "templates"
GLYPHS = ASSETS / "glyphs"


def ensure_dirs():
    for p in (ASSETS, TEMPLATES, GLYPHS):
        p.mkdir(parents=True, exist_ok=True)


# --- capture ----------------------------------------------------------------

def grab(rect=None):
    """Grayscale float32 frame. `rect` is absolute (l, t, r, b) or None."""
    if not HAVE_PIL:
        raise RuntimeError("Pillow is required for the vision plane")
    im = ImageGrab.grab(bbox=rect) if rect else ImageGrab.grab()
    a = np.asarray(im.convert("L"), dtype=np.float32)
    return a


def grab_window(match="Roblox"):
    """Frame plus the rect it came from, so fractions can be mapped back."""
    from .hid import find_roblox_window
    w = find_roblox_window(match)
    if not w:
        return None, None
    rect = w[2]
    # A minimised or zero-area window grabs nothing useful.
    if rect[2] - rect[0] < 200 or rect[3] - rect[1] < 200:
        return None, rect
    return grab(rect), rect


def frame_png(match="Roblox"):
    """The current window as PNG bytes, for the calibrator to draw boxes on.

    The calibrator has to show the operator exactly what the matcher sees, so
    this is the *same* greyscale frame the rest of the module works from rather
    than a fresh colour grab -- a box drawn over a prettier picture than the one
    being matched against is a box drawn in the wrong place.
    """
    frame, rect = grab_window(match)
    if frame is None:
        return None, rect
    import io
    buf = io.BytesIO()
    Image.fromarray(frame.astype(np.uint8)).save(buf, format="PNG")
    return buf.getvalue(), rect


def probe(name=None, frac=None, match="Roblox"):
    """Read a region, or locate a template, against a live frame.

    Calibration without a read-back is guesswork: a box that is two pixels off
    reads `32,500` instead of `325,000` and nothing says so until a routine acts
    on it. This is the button that says so.
    """
    frame, rect = grab_window(match)
    if frame is None:
        return {"error": "Roblox window not found"}
    if frac is None and name:
        frac = regions().get(name)
    if frac is not None:
        r = read_number(frame, frac)
        r["frac"] = list(frac)
        r["region"] = name
        return r
    if name and name in templates():
        return find(name, frame=frame, rect=rect)
    if name:
        return {"error": f"{name!r} is neither a saved region nor a saved template",
                "regions": sorted(regions()), "templates": templates()}
    return {"error": "give a region name or a frac"}


def region_px(rect, frac):
    """Window-relative fractions -> absolute pixel box."""
    l, t, r, b = rect
    w, h = r - l, b - t
    x0, y0, x1, y1 = frac
    return (int(l + x0 * w), int(t + y0 * h), int(l + x1 * w), int(t + y1 * h))


def crop_frac(frame, frac):
    h, w = frame.shape[:2]
    x0, y0, x1, y1 = frac
    return frame[int(y0 * h):int(y1 * h), int(x0 * w):int(x1 * w)]


# --- normalized cross correlation (cv2.matchTemplate, TM_CCOEFF_NORMED) -----

def _integral(a):
    return np.pad(np.cumsum(np.cumsum(a, axis=0), axis=1), ((1, 0), (1, 0)))


def _box_sum(ii, th, tw):
    return (ii[th:, tw:] - ii[:-th, tw:] - ii[th:, :-tw] + ii[:-th, :-tw])


def match(frame, template, threshold=0.75):
    """Return [(score, x, y)] for peaks above `threshold`, best first.

    x, y are the template's top-left in `frame` coordinates.
    """
    if frame is None or template is None:
        return []
    fh, fw = frame.shape
    th, tw = template.shape
    if th > fh or tw > fw:
        return []

    t = template - template.mean()
    t_ss = float((t * t).sum())
    if t_ss <= 0:
        return []                                  # a flat template matches nothing

    # numerator: correlation of the frame with the zero-mean template, via FFT
    sh = (fh, fw)
    F = np.fft.rfft2(frame, sh)
    T = np.fft.rfft2(t[::-1, ::-1], sh)
    corr = np.fft.irfft2(F * T, sh)[th - 1:, tw - 1:]

    # denominator: local variance of the frame under the template window
    ii = _integral(frame)
    ii2 = _integral(frame * frame)
    n = th * tw
    s1 = _box_sum(ii, th, tw)
    s2 = _box_sum(ii2, th, tw)
    var = s2 - (s1 * s1) / n

    # A window with no contrast in it -- a patch of sky, the white inside a UI
    # banner -- has a variance of nearly zero, and dividing by that turns float
    # noise in the numerator into an enormous "score". Clamping the denominator
    # does not fix it; it *is* the bug, because the clamp is what makes the
    # ratio explode. So flat windows are scored as what they are: no match.
    # Left unfixed this reads as a confident hit on a blank wall -- a phantom
    # digit in a price, a booth template matched against the sky.
    flat = var < n                                  # < 1 grey level of deviation
    ncc = corr / np.sqrt(np.maximum(var, 1e-6) * t_ss)
    ncc[flat] = 0.0
    np.clip(ncc, -1.0, 1.0, out=ncc)                # NCC is a correlation, by definition

    ys, xs = np.where(ncc >= threshold)
    hits = sorted(((float(ncc[y, x]), int(x), int(y)) for y, x in zip(ys, xs)),
                  reverse=True)
    return _suppress(hits, tw, th)


def _suppress(hits, tw, th, overlap=0.5):
    """Non-maximum suppression -- one hit per object, not a cluster of them."""
    kept = []
    for s, x, y in hits:
        if all(abs(x - kx) > tw * overlap or abs(y - ky) > th * overlap
               for _, kx, ky in kept):
            kept.append((s, x, y))
        if len(kept) >= 40:
            break
    return kept


def best(frame, template):
    hits = match(frame, template, threshold=-1.0)
    return hits[0] if hits else None


# --- template store ---------------------------------------------------------

def save_template(name, frame, frac):
    """Teach the app a landmark by cropping one from a live frame."""
    ensure_dirs()
    patch = crop_frac(frame, frac)
    Image.fromarray(patch.astype(np.uint8)).save(TEMPLATES / f"{name}.png")
    return {"name": name, "shape": list(patch.shape)}


def load_template(name):
    p = TEMPLATES / f"{name}.png"
    if not p.exists():
        return None
    return np.asarray(Image.open(p).convert("L"), dtype=np.float32)


def templates():
    ensure_dirs()
    return sorted(p.stem for p in TEMPLATES.glob("*.png"))


def find(name, frame=None, threshold=0.75, rect=None):
    """Locate a named landmark. Returns hits with window-relative centres."""
    tpl = load_template(name)
    if tpl is None:
        return {"error": f"no template named {name!r}", "hits": []}
    if frame is None:
        frame, rect = grab_window()
    if frame is None:
        return {"error": "Roblox window not found", "hits": []}
    th, tw = tpl.shape
    fh, fw = frame.shape
    hits = [{"score": round(s, 4), "x": x, "y": y,
             "cx": (x + tw / 2) / fw, "cy": (y + th / 2) / fh}
            for s, x, y in match(frame, tpl, threshold)]
    return {"template": name, "hits": hits, "frame": [fh, fw]}


# --- digits -----------------------------------------------------------------

DIGIT_SET = "0123456789.,KMBTkmbt "


def save_glyph(ch, frame, frac):
    ensure_dirs()
    patch = crop_frac(frame, frac)
    safe = {".": "dot", ",": "comma", " ": "space"}.get(ch, ch)
    Image.fromarray(patch.astype(np.uint8)).save(GLYPHS / f"{safe}.png")
    return {"glyph": ch, "shape": list(patch.shape)}


def _glyph_atlas():
    ensure_dirs()
    atlas = {}
    inv = {"dot": ".", "comma": ",", "space": " "}
    for p in GLYPHS.glob("*.png"):
        ch = inv.get(p.stem, p.stem)
        if len(ch) == 1:
            atlas[ch] = np.asarray(Image.open(p).convert("L"), dtype=np.float32)
    return atlas


def read_number(frame, frac, min_score=0.62):
    """Read a numeric readout from a region using the glyph atlas.

    Returns `{"value": float|None, "text": str, "confidence": float, ...}`.
    **`value` is None whenever the atlas is untaught or a glyph scores below
    `min_score`.** Guessing a price is worse than admitting we cannot read one:
    a misread digit is an order of magnitude, and this module is wired to a
    module that spends currency.
    """
    atlas = _glyph_atlas()
    if not atlas:
        return {"value": None, "text": "", "confidence": 0.0,
                "reason": "glyph atlas is empty — teach digits before reading prices"}
    # A *partial* atlas is worse than an empty one, and this is the failure mode
    # that looks like success. With no '5' taught, `374,258` matches every glyph
    # but that one, the sequence closes up to `374,28`, and `parse_amount`
    # returns a perfectly plausible 37,428. Nothing downstream can tell that
    # from a real reading -- so an incomplete atlas refuses outright.
    missing = [d for d in "0123456789" if d not in atlas]
    if missing:
        return {"value": None, "text": "", "confidence": 0.0,
                "reason": f"glyph atlas is missing {', '.join(missing)} — a digit with "
                          f"no glyph drops out of the number silently, so nothing is "
                          f"read until all ten are taught"}
    patch = crop_frac(frame, frac)
    if patch.size == 0:
        return {"value": None, "text": "", "confidence": 0.0, "reason": "empty region"}

    found = []
    for ch, g in atlas.items():
        if g.shape[0] > patch.shape[0] or g.shape[1] > patch.shape[1]:
            continue
        for s, x, y in match(patch, g, threshold=min_score):
            found.append((x, ch, s, g.shape[1]))
    if not found:
        return {"value": None, "text": "", "confidence": 0.0,
                "reason": "no glyph matched above threshold"}

    # left-to-right, dropping overlaps (keep the stronger match)
    found.sort()
    seq, boxes, last_x, last_w = [], [], -999, 0
    for x, ch, s, w in found:
        if x < last_x + last_w * 0.6:
            if seq and s > seq[-1][1]:
                seq[-1] = (ch, s)
                boxes[-1] = (x, w)
                last_x, last_w = x, w
            continue
        seq.append((ch, s))
        boxes.append((x, w))
        last_x, last_w = x, w

    text = "".join(c for c, _ in seq)
    conf = float(np.mean([s for _, s in seq])) if seq else 0.0

    # Same hazard from the other direction: a taught glyph that scores below
    # threshold on *this* frame leaves a hole, and the survivors close up into a
    # smaller, entirely believable number. A hole is a gap with room for a whole
    # extra glyph in it, which is measured against the spacing this readout
    # actually uses rather than against a guess -- kerning differs per font, and
    # a fixed threshold either misses holes or rejects good reads.
    #
    # Known limit, stated rather than papered over: this finds holes *between*
    # matches. A glyph that fails at either end leaves no gap and shifts the
    # magnitude undetectably, which is why callers that act on the number verify
    # it moved the way they expected instead of trusting one read.
    gaps = [x_next - (x_prev + w_prev)
            for (x_prev, w_prev), (x_next, _) in zip(boxes, boxes[1:])]
    if len(gaps) >= 2:
        widths = sorted(w for _, w in boxes)
        typical = widths[len(widths) // 2]
        normal = sorted(gaps)[len(gaps) // 2]
        for i, g in enumerate(gaps):
            if g > normal + typical * 0.5:
                return {"value": None, "text": text, "confidence": round(conf, 4),
                        "glyphs": len(seq),
                        "reason": f"a glyph is missing after {text[:i + 1]!r} — there is a "
                                  f"hole in the number, and closing it up would read a "
                                  f"different one"}

    return {"value": parse_amount(text), "text": text,
            "confidence": round(conf, 4), "glyphs": len(seq)}


def parse_amount(text):
    """'12.4M' -> 12400000. Returns None on anything it cannot parse cleanly."""
    if not text:
        return None
    t = text.strip().replace(",", "").replace(" ", "")
    mult = 1
    if t and t[-1] in "kKmMbBtT":
        mult = {"k": 1e3, "m": 1e6, "b": 1e9, "t": 1e12}[t[-1].lower()]
        t = t[:-1]
    if not t or any(c not in "0123456789." for c in t) or t.count(".") > 1:
        return None
    try:
        return float(t) * mult
    except ValueError:
        return None


# --- calibration state ------------------------------------------------------

REGIONS_PATH = ASSETS / "regions.json"


def regions():
    if REGIONS_PATH.exists():
        try:
            return json.loads(REGIONS_PATH.read_text("utf-8"))
        except ValueError:
            pass
    return {}


def set_region(name, frac):
    ensure_dirs()
    r = regions()
    r[name] = list(frac)
    REGIONS_PATH.write_text(json.dumps(r, indent=2), "utf-8")
    return r


DIGITS = "0123456789"


def missing_glyphs():
    """Digits with no glyph taught. Any of these makes every read untrustworthy,
    because an unmatched digit drops out of the number instead of failing it."""
    atlas = _glyph_atlas()
    return [d for d in DIGITS if d not in atlas]


def status():
    ensure_dirs()
    frame, rect = (None, None)
    try:
        frame, rect = grab_window()
    except Exception as exc:                       # capture must never crash a caller
        return {"error": f"{type(exc).__name__}: {exc}", "pil": HAVE_PIL}
    return {
        "pil": HAVE_PIL,
        "window": list(rect) if rect else None,
        "frame": list(frame.shape) if frame is not None else None,
        "templates": templates(),
        "glyphs": sorted(_glyph_atlas().keys()),
        "regions": regions(),
        "missing_glyphs": missing_glyphs(),
        # Not "any glyph taught" -- all ten. A partial atlas reads numbers that
        # are wrong rather than numbers that fail, so it is not readiness.
        "can_read_prices": not missing_glyphs(),
    }


def selftest_match():
    """Prove the matcher on synthetic data -- no game, no window needed."""
    rng = np.random.default_rng(7)
    frame = rng.uniform(0, 255, (240, 320)).astype(np.float32)
    tpl = rng.uniform(0, 255, (24, 32)).astype(np.float32)
    frame[100:124, 60:92] = tpl                    # plant it at (60, 100)
    hits = match(frame, tpl, threshold=0.9)
    t0 = time.time()
    match(frame, tpl, threshold=0.9)
    return {"hits": len(hits), "top": hits[0] if hits else None,
            "ms": round((time.time() - t0) * 1000, 1)}
