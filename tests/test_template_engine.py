"""Tests for the template renderer, using small hand-written definitions (no official data)."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rmcloud import template_engine as TE  # noqa: E402


class ExprTest(unittest.TestCase):
    def test_expressions(self):
        env = {"templateWidth": 1404.0, "templateHeight": 1872.0, "k": 10.0}
        cases = {"1 + 2 * 3": 7, "(1 + 2) * 3": 9, "templateWidth / 2 - templateHeight / 2 + 464": 230,
                 "templateWidth > 1000 ? 176 : 160": 176, "templateWidth < 1000 || k > 5 ? 1 : 2": 1,
                 "-k + 3": -7, "k >= 10 && k <= 10 ? 4 : 5": 4, "58.4 * 2": 116.8}
        for expr, want in cases.items():
            self.assertAlmostEqual(TE.evaluate(expr, env), want, places=6, msg=expr)

    def test_rejects_unknown_names_and_code(self):
        with self.assertRaises(TE.ExprError):
            TE.evaluate("nope + 1", {})
        with self.assertRaises(TE.ExprError):
            TE.evaluate("__import__('os')", {})


class RenderTest(unittest.TestCase):
    def test_repeat_down_lines(self):
        try:
            import cairo
        except ImportError:
            self.skipTest("pycairo not available")
        tdef = {"orientation": "portrait", "constants": [{"top": "templateWidth > 1000 ? 100 : 50"}],
                "items": [{"type": "group", "repeat": {"rows": "down"},
                           "boundingBox": {"x": 0, "y": "top", "width": "templateWidth", "height": 40},
                           "children": [{"type": "path", "data": ["M", 0, 0, "L", "parentWidth", 0]}]}]}
        TE.TEMPLATE_ALPHA = 1.0
        TE.FILL_ALPHA = 1.0
        surf = cairo.ImageSurface(cairo.FORMAT_RGB24, 200, 400)
        cr = cairo.Context(surf)
        cr.set_source_rgb(1, 1, 1)
        cr.paint()
        TE.Renderer(cr).render(tdef, 1404, 400)
        surf.flush()
        d, st = surf.get_data(), surf.get_stride()
        dark = [y for y in range(400) if d[y * st + 100 * 4] < 200]
        rows = sorted({y - (y % 2) for y in dark})
        self.assertTrue(any(abs(r - 100) <= 1 for r in rows))
        self.assertFalse(any(r < 98 for r in dark))  # nothing above the first row
        self.assertTrue(any(abs(r - 380) <= 1 for r in rows))
