"""Page templates (ruled, grid, dots, …) drawn from the template *name* stored per page.

These are rmcloud's own stationery patterns. The official template artwork is not
copied. The geometry (line spacing, where the lines fall, where the margin is) was
calibrated against handwriting on real pages: letters written on a template sit on its
lines, so the bottoms of small strokes cluster at the line positions. Measured families:

  name             spacing  line y (mod spacing)  margin x
  P US College       62.00          51               238
  P US Legal         56.45          15               203
  P Lines small      52.20          47                 -
  P Checklist        97.05          33        (boxes before x≈195)
  P Grid small       51.95           0                 -
  P Grid medium      79.00          72                 -
  P Dots S           42.55           0                 -
  P Dots large       77.40          68                 -

Other names are parsed for kind / size / orientation and use per-size defaults taken
from the measured families. Unknown names render blank. Units: tablet px (226 dpi,
portrait page 1404 x 1872).
"""

from __future__ import annotations

import re

SCREEN_W, SCREEN_H = 1404, 1872
INK = (0.70, 0.72, 0.76)
INK_STRONG = (0.55, 0.58, 0.63)

# kind -> size -> spacing (px), from the measured families above
SPACING = {
    "lines": {"small": 52.2, "medium": 62.0, "large": 79.0},
    "checklist": {"small": 79.0, "medium": 97.05, "large": 120.0},
    "grid": {"small": 51.95, "medium": 79.0, "large": 104.0},
    "dots": {"small": 42.55, "medium": 60.0, "large": 77.4},
}
CALIBRATED = {  # name: (kind, spacing, line phase, margin x or None, first line y)
    "p us college": ("lines", 62.0, 52.0, 230.0, 176.0),
    "p us legal": ("lines", 56.5, 16.5, 206.0, 186.0),
    "p lines small": ("lines", 52.0, 0.0, None, 52.0),
    "p checklist": ("checklist", 97.4, 33.0, None, 325.0),
    "p grid small": ("grid", 52.0, 0.0, None, 0.0),
    "p grid medium": ("grid", 78.3, 0.0, None, 0.0),
    "p dots s": ("dots", 42.5, 0.0, None, 0.0),
    "p dots large": ("dots", 78.0, 0.0, None, 0.0),
}


def parse(name: str) -> dict:
    n = (name or "").strip()
    low = re.sub(r"\s+", " ", n.lower())
    landscape = bool(re.match(r"^e?ls\b", low))
    spec = {"name": n, "kind": "blank", "spacing": 62.0, "phase": None, "margin": None,
            "landscape": landscape, "heading": "heading" in low}
    if low in CALIBRATED:
        kind, sp, ph, mx, first = CALIBRATED[low]
        spec.update(kind=kind, spacing=sp, phase=ph, margin=mx, first=first)
        return spec
    words = low.split(" ")[1:] if low[:2] in ("p ", "ls") or low[:3] in ("ep ", "els") else low.split(" ")
    size = "medium"
    if any(w in ("small", "s") for w in words):
        size = "small"
    elif any(w in ("large", "l") for w in words):
        size = "large"
    if "college" in low:
        spec.update(kind="lines", spacing=62.0, phase=51.0, margin=238.0)
    elif "legal" in low:
        spec.update(kind="lines", spacing=56.45, phase=15.0, margin=203.0)
    elif "checklist" in low:
        spec.update(kind="checklist", spacing=SPACING["checklist"][size])
    elif "grid" in low:
        spec.update(kind="grid", spacing=SPACING["grid"][size])
    elif "dot" in low:
        spec.update(kind="dots", spacing=SPACING["dots"][size])
    elif "line" in low or "margin" in low:
        spec.update(kind="lines", spacing=SPACING["lines"][size])
        if "margin" in low:
            spec["margin"] = 238.0
    return spec


def _ys(spec, h, start):
    """Line positions: phase + k * spacing, from ``start`` down to the page bottom."""
    s = spec["spacing"]
    ph = spec["phase"] if spec["phase"] is not None else (start % s)
    y = ph % s
    while y < start - 1e-6:
        y += s
    out = []
    while y < h - 4:
        out.append(y)
        y += s
    return out


def draw(cr, name: str, height_px: float = SCREEN_H) -> None:
    """Draw the template named ``name`` onto a page 1404 px wide and ``height_px`` tall.

    Uses the official definition when the user has imported them (official_templates);
    otherwise rmcloud's own approximation below.
    """
    from . import official_templates, template_engine
    tdef = official_templates.definition(name)
    if tdef is not None:
        cr.save()
        if tdef.get("orientation") == "landscape":
            cr.translate(SCREEN_W, 0)
            cr.rotate(1.5707963267948966)
            template_engine.Renderer(cr).render(tdef, SCREEN_H, SCREEN_W)
        else:
            template_engine.Renderer(cr).render(tdef, SCREEN_W, SCREEN_H, cover_height=height_px)
        cr.restore()
        return
    spec = parse(name)
    if spec["kind"] == "blank" and not spec["heading"]:
        return
    cr.save()
    w, h = SCREEN_W, max(height_px, SCREEN_H)
    if spec["landscape"]:  # landscape templates are drawn rotated on the portrait page
        cr.translate(w, 0)
        cr.rotate(1.5707963267948966)
        w, h = h, w
    s, kind = spec["spacing"], spec["kind"]
    cr.set_line_width(1.6)
    cr.set_source_rgb(*INK)
    if kind in ("lines", "checklist"):
        top = spec.get("first") or (200.0 if spec["heading"] else 30.0)
        ys = _ys(spec, h, top)
        for y in ys:
            cr.move_to(0, y)
            cr.line_to(w, y)
        cr.stroke()
        if spec["margin"]:  # double margin rule, 10 px apart
            cr.set_source_rgb(*INK_STRONG)
            for mx in (spec["margin"], spec["margin"] + 10):
                cr.move_to(mx, 0)
                cr.line_to(mx, h)
            cr.stroke()
        if kind == "checklist":
            cr.set_source_rgb(*INK_STRONG)
            box = min(44.0, s * 0.45)
            for y in ys:
                cr.rectangle(150 - box / 2, y - box - 8, box, box)
            cr.stroke()
        if spec["heading"]:
            cr.set_source_rgb(*INK_STRONG)
            cr.set_line_width(3.0)
            cr.move_to(0, top - s * 0.6)
            cr.line_to(w, top - s * 0.6)
            cr.stroke()
    elif kind == "grid":
        x0 = (w % s) / 2  # columns centred on the page
        x = x0
        while x <= w:
            cr.move_to(x, 0)
            cr.line_to(x, h)
            x += s
        for y in _ys(spec, h, 0.5):
            cr.move_to(0, y)
            cr.line_to(w, y)
        cr.stroke()
    elif kind == "dots":
        cr.set_source_rgb(*INK_STRONG)
        r = 2.6 if s < 60 else 3.4
        x0 = (w % s) / 2 or s / 2
        for y in _ys(spec, h, 0.5):
            x = x0
            while x < w:
                cr.new_sub_path()
                cr.arc(x, y, r, 0, 6.283185307179586)
                x += s
        cr.fill()
    cr.restore()


def for_pages(content: dict, page_ids: list, pagedata: bytes | None) -> dict:
    """{page_id: template name} from .content cPages, falling back to .pagedata lines."""
    out = {}
    for p in (content.get("cPages") or {}).get("pages", []) or []:
        t = (p.get("template") or {}).get("value")
        if p.get("id") and t:
            out[p["id"]] = t
    if pagedata and not out:
        names = pagedata.decode("utf-8", "replace").splitlines()
        for pid, name in zip(page_ids, names):
            if name.strip():
                out[pid] = name.strip()
    return out
