"""Tests for the .rm stroke parser and page layout."""

import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rmcloud import lines, mock, pages  # noqa: E402


def _varuint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _tag(idx, typ):
    return _varuint(idx << 4 | typ)


def _id(idx, a, b):
    return _tag(idx, 0xF) + bytes([a]) + _varuint(b)


def _sub(idx, payload):
    return _tag(idx, 0xC) + struct.pack("<I", len(payload)) + payload


def v6_file(strokes, extra_block=True):
    """Minimal v6 encoder: [(tool, color, [(x_centered, y, width_px, pressure)])]."""
    out = bytearray(b"reMarkable .lines file, version=6          ")

    def block(btype, payload, ver=2):
        out.extend(struct.pack("<IBBBB", len(payload), 0, 1, ver, btype) + payload)
    if extra_block:
        block(0x09, b"\x01\x02\x03")  # some other block type: must be skipped
    for k, (tool, color, pts) in enumerate(strokes):
        pdata = b"".join(struct.pack("<ffHHBB", x, y, 0, int(w * 4), 0, int(p * 255))
                         for x, y, w, p in pts)
        value = (bytes([3]) + _tag(1, 4) + struct.pack("<I", tool) + _tag(2, 4) + struct.pack("<I", color)
                 + _tag(3, 8) + struct.pack("<d", 1.0) + _tag(4, 4) + struct.pack("<f", 0)
                 + _sub(5, pdata) + _id(6, 1, 300 + k))
        payload = (_id(1, 0, 11) + _id(2, 1, 100 + k) + _id(3, 0, 0) + _id(4, 0, 0)
                   + _tag(5, 4) + struct.pack("<I", 0) + _sub(6, value))
        block(0x05, payload)
    # a deleted line item (no value sub-block) must be ignored
    block(0x05, _id(1, 0, 11) + _id(2, 1, 999) + _id(3, 0, 0) + _id(4, 0, 0)
          + _tag(5, 4) + struct.pack("<I", 1))
    return bytes(out)


class LinesTest(unittest.TestCase):
    def test_v6_parse(self):
        data = v6_file([(15, 6, [(-702, 10, 2.0, 0.5), (0, 20, 3.0, 1.0)]),
                        (18, 3, [(100, 500, 30.0, 0.9)])])
        version, st = lines.load(data)
        self.assertEqual(version, 6)
        self.assertEqual(len(st), 2)
        a = st[0]
        self.assertEqual((a.tool, a.color), (15, 6))
        self.assertAlmostEqual(a.points[0].x, 0)  # centred x shifted to left origin
        self.assertAlmostEqual(a.points[1].x, 702)
        self.assertAlmostEqual(a.points[1].width, 3.0)
        self.assertAlmostEqual(a.points[1].pressure, 1.0)

    def test_v5_roundtrip(self):
        version, st = lines.load(mock.SKETCH_RM)
        self.assertEqual(version, 5)
        self.assertEqual([s.tool for s in st], [17, 15, 15])

    def test_v5_rejects_trailing_bytes(self):
        with self.assertRaises(lines.LinesError):
            lines.load(mock.SKETCH_RM + b"\0\0")

    def test_bad_header(self):
        with self.assertRaises(lines.LinesError):
            lines.load(b"not a lines file" + b" " * 40)
        self.assertEqual(lines.load_safe(b"junk"), (6, []))

    def test_pdf_placement(self):
        s, x0 = lines.pdf_placement(6, 612, 792)
        self.assertAlmostEqual(s, 226 / 72)
        self.assertAlmostEqual(x0, (1404 - 612 * s) / 2)
        s, x0 = lines.pdf_placement(5, 612, 792)
        self.assertAlmostEqual(792 * s, 1872)


class PagesTest(unittest.TestCase):
    def test_v1_redirection(self):
        refs = pages.layout({"pages": ["a", "b", "c"], "redirectionPageMap": [0, -1, 1]}, pdf_pages=2)
        self.assertEqual([(r.page_id, r.pdf_index) for r in refs], [("a", 0), ("b", None), ("c", 1)])

    def test_v2_cpages_order_and_deleted(self):
        content = {"cPages": {"pages": [
            {"id": "z", "idx": {"value": "bb"}, "redir": {"value": 1}},
            {"id": "y", "idx": {"value": "ba"}, "redir": {"value": 0}},
            {"id": "x", "idx": {"value": "bc"}, "deleted": {"value": 1}},
            {"id": "w", "idx": {"value": "bd"}},
        ]}}
        refs = pages.layout(content, pdf_pages=2)
        self.assertEqual([(r.page_id, r.pdf_index) for r in refs], [("y", 0), ("z", 1), ("w", None)])

    def test_unreferenced_pdf_pages_kept(self):
        refs = pages.layout({"pages": ["a"], "redirectionPageMap": [0]}, pdf_pages=3)
        self.assertEqual([r.pdf_index for r in refs], [0, 1, 2])

    def test_plain_pdf(self):
        self.assertEqual([r.pdf_index for r in pages.layout({}, pdf_pages=3)], [0, 1, 2])


if __name__ == "__main__":
    unittest.main()


class TemplateTest(unittest.TestCase):
    def test_parse_names_in_use(self):
        from rmcloud import templates as T
        cases = {"Blank": "blank", "P US College": "lines", "P Grid small": "grid",
                 "P US Legal": "lines", "P Dots large": "dots", "P Dots S": "dots",
                 "P Checklist": "checklist", "P Lined heading": "lines", "P Lines small": "lines",
                 "P Grid medium": "grid", "LS Grid large": "grid", "Something new": "blank"}
        for name, kind in cases.items():
            self.assertEqual(T.parse(name)["kind"], kind, name)
        self.assertLess(T.parse("P Dots S")["spacing"], T.parse("P Dots large")["spacing"])
        self.assertTrue(T.parse("P US College")["margin"])
        self.assertTrue(T.parse("P Lined heading")["heading"])
        self.assertTrue(T.parse("LS Grid large")["landscape"])
        self.assertFalse(T.parse("P Grid large")["landscape"])

    def test_for_pages(self):
        from rmcloud import templates as T
        c = {"cPages": {"pages": [{"id": "a", "template": {"value": "P Grid small"}}]}}
        self.assertEqual(T.for_pages(c, ["a"], None), {"a": "P Grid small"})
        self.assertEqual(T.for_pages({}, ["a", "b"], b"P Dots S\nBlank\n"), {"a": "P Dots S", "b": "Blank"})
