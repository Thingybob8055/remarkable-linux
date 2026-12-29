"""Parser and cairo renderer for reMarkable stroke files ("reMarkable .lines file").

Supports version 5 (fixed layout) and version 6 (tagged CRDT blocks). Output is a
list of strokes in tablet screen pixels: x 0..1404 (left origin), y downward from
the top of the page; 226 px per inch.

Typed text (v6 RootText) and text-anchored layer offsets aren't rendered yet.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

SCREEN_W, SCREEN_H, DPI = 1404, 1872, 226
PT_PER_PX = 72 / DPI
HEADER_LEN = 43


@dataclass
class Point:
    x: float
    y: float
    width: float
    pressure: float  # 0..1


@dataclass
class Stroke:
    tool: int
    color: int
    thickness: float
    points: list[Point] = field(default_factory=list)
    argb: int | None = None


class LinesError(ValueError):
    pass


def parse(data: bytes) -> list[Stroke]:
    return load(data)[1]


def load(data: bytes) -> tuple[int, list[Stroke]]:
    """(file version, strokes)."""
    head = data[:HEADER_LEN].decode("latin-1")
    if not head.startswith("reMarkable .lines file, version="):
        raise LinesError("not a .lines file")
    version = int(head.split("=")[1].split()[0])
    if version in (3, 5):
        return version, _parse_v5(data[HEADER_LEN:], version)
    if version == 6:
        return version, _parse_v6(data[HEADER_LEN:])
    raise LinesError(f"unsupported .lines version {version}")


def pdf_placement(version: int, page_w_pt: float, page_h_pt: float) -> tuple[float, float]:
    """(tablet px per PDF point, x offset of the page's left edge in tablet px).

    Measured against real annotated documents (fraction of ink outside the page):
    v6 places the page at the tablet's native 226 dpi, horizontally centred (0.10 %);
    v5 scales the page so its height fills the 1872 px screen, centred (0.14 %).
    """
    s = DPI / 72 if version >= 6 else SCREEN_H / page_h_pt
    return s, (SCREEN_W - page_w_pt * s) / 2


# ---- v5 ----------------------------------------------------------------------------

def _parse_v5(buf: bytes, version: int) -> list[Stroke]:
    off = 0

    def u32():
        nonlocal off
        v = struct.unpack_from("<I", buf, off)[0]
        off += 4
        return v
    strokes = []
    for _ in range(u32()):  # layers
        for _ in range(u32()):  # lines
            tool, color, _unk = u32(), u32(), u32()
            thickness = struct.unpack_from("<f", buf, off)[0]
            off += 4
            if version >= 5:
                off += 4  # unknown field added in v5
            n = u32()
            s = Stroke(tool, color, thickness)
            for _ in range(n):
                x, y, _speed, _dir, width, pressure = struct.unpack_from("<6f", buf, off)
                off += 24
                s.points.append(Point(x, y, width, pressure))
            strokes.append(s)
    if off != len(buf):
        raise LinesError(f"v5: {len(buf) - off} trailing bytes")
    return strokes


# ---- v6 ----------------------------------------------------------------------------

class _Reader:
    def __init__(self, data: bytes):
        self.b, self.off = data, 0

    def eof(self):
        return self.off >= len(self.b)

    def take(self, n):
        if self.off + n > len(self.b):
            raise LinesError("truncated block")
        v = self.b[self.off:self.off + n]
        self.off += n
        return v

    def u8(self):
        return self.take(1)[0]

    def varuint(self):
        shift = result = 0
        while True:
            byte = self.u8()
            result |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return result
            shift += 7

    def tagged(self) -> dict[int, list]:
        """Read every tagged value up to the end: {index: [(type, value), ...]}."""
        out: dict[int, list] = {}
        while not self.eof():
            tag = self.varuint()
            idx, typ = tag >> 4, tag & 0xF
            if typ == 0xF:  # CRDT id
                val = (self.u8(), self.varuint())
            elif typ == 0xC:  # length-prefixed sub-block
                val = self.take(struct.unpack("<I", self.take(4))[0])
            elif typ == 0x8:
                val = self.take(8)
            elif typ == 0x4:
                val = self.take(4)
            elif typ == 0x1:
                val = self.take(1)
            else:
                raise LinesError(f"unknown tag type {typ:#x}")
            out.setdefault(idx, []).append((typ, val))
        return out


LINE_BLOCK = 0x05


def _parse_v6(buf: bytes) -> list[Stroke]:
    strokes = []
    off = 0
    while off < len(buf):
        if off + 8 > len(buf):
            raise LinesError("truncated block header")
        length, _unk, _minv, curv, btype = struct.unpack_from("<IBBBB", buf, off)
        off += 8
        payload = buf[off:off + length]
        if len(payload) != length:
            raise LinesError("truncated block payload")
        off += length
        if btype != LINE_BLOCK:
            continue
        fields = _Reader(payload).tagged()
        sub = fields.get(6)
        if not sub:
            continue  # deleted item (no value)
        val = _Reader(sub[0][1])
        val.u8()  # item type
        lf = val.tagged()

        def i32(k, default=0):
            return struct.unpack("<I", lf[k][0][1])[0] if k in lf else default
        tool, color = i32(1), i32(2)
        thickness = struct.unpack("<d", lf[3][0][1])[0] if 3 in lf else 1.0
        pts = lf.get(5, [(0, b"")])[0][1]
        s = Stroke(tool, color, thickness, argb=i32(8, None) if 8 in lf else None)
        if curv >= 2 and len(pts) % 14 == 0:
            for x, y, _sp, w, _d, p in struct.iter_unpack("<ffHHBB", pts):
                s.points.append(Point(x + SCREEN_W / 2, y, w / 4, p / 255))
        elif len(pts) % 24 == 0:
            for x, y, _sp, _d, w, p in struct.iter_unpack("<6f", pts):
                s.points.append(Point(x + SCREEN_W / 2, y, w, p))
        else:
            raise LinesError(f"bad point data size {len(pts)}")
        strokes.append(s)
    return strokes


# ---- rendering -------------------------------------------------------------------------

COLORS = {0: (0.08, 0.08, 0.08), 1: (0.56, 0.56, 0.56), 2: (1, 1, 1), 3: (0.98, 0.91, 0.30),
          4: (0.30, 0.69, 0.33), 5: (0.93, 0.40, 0.60), 6: (0.20, 0.40, 0.86), 7: (0.85, 0.20, 0.20),
          8: (0.50, 0.50, 0.50), 9: (0.98, 0.91, 0.30), 10: (0.55, 0.80, 0.35),
          11: (0.30, 0.75, 0.85), 12: (0.80, 0.30, 0.75), 13: (0.98, 0.85, 0.30)}
HIGHLIGHTERS = {5, 18}
SHADERS = {23}
ERASERS = {6, 8, 9}
PENCILS = {1, 7, 13, 14}


def bbox(strokes: list[Stroke]):
    xs = [p.x for s in strokes for p in s.points]
    ys = [p.y for s in strokes for p in s.points]
    return (min(xs), min(ys), max(xs), max(ys)) if xs else None


def render(cr, strokes: list[Stroke]) -> None:
    """Draw strokes on a cairo context whose user space is tablet pixels."""
    import cairo
    cr.save()
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    cr.set_line_join(cairo.LINE_JOIN_ROUND)
    for s in strokes:
        if s.tool in ERASERS or len(s.points) == 0:
            continue
        rgb = COLORS.get(s.color, COLORS[0])
        if s.argb is not None and s.color == 9:
            rgb = ((s.argb >> 16 & 255) / 255, (s.argb >> 8 & 255) / 255, (s.argb & 255) / 255)
        if s.tool in HIGHLIGHTERS or s.tool in SHADERS:
            cr.set_operator(cairo.OPERATOR_MULTIPLY)
            cr.set_source_rgba(*rgb, 0.45 if s.tool in HIGHLIGHTERS else 0.18)
            cr.set_line_cap(cairo.LINE_CAP_SQUARE)
            w = max(p.width for p in s.points) or 30
            cr.set_line_width(max(w, 8))
            cr.move_to(s.points[0].x, s.points[0].y)
            for p in s.points[1:]:
                cr.line_to(p.x, p.y)
            cr.stroke()
            cr.set_operator(cairo.OPERATOR_OVER)
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            continue
        if len(s.points) == 1:
            p = s.points[0]
            cr.set_source_rgb(*rgb)
            cr.arc(p.x, p.y, max(p.width, 1) / 2, 0, 6.2832)
            cr.fill()
            continue
        # per-segment width (and alpha for pencils) follows pressure-derived width
        pencil = s.tool in PENCILS
        for a, b in zip(s.points, s.points[1:]):
            w = max((a.width + b.width) / 2, 0.8)
            cr.set_source_rgba(*rgb, (0.35 + 0.6 * b.pressure) if pencil else 1.0)
            cr.set_line_width(w)
            cr.move_to(a.x, a.y)
            cr.line_to(b.x, b.y)
            cr.stroke()
    cr.restore()


def load_safe(data: bytes) -> tuple[int, list[Stroke]]:
    try:
        return load(data)
    except (LinesError, struct.error, ValueError):
        return 6, []


__all__ = ["Point", "Stroke", "parse", "load", "load_safe", "pdf_placement", "render", "bbox", "SCREEN_W", "SCREEN_H",
           "PT_PER_PX", "LinesError"]
