"""Tests for the on-disk thumbnail cache."""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class ThumbCacheTest(unittest.TestCase):
    def test_roundtrip_and_keys(self):
        try:
            import cairo
        except ImportError:
            self.skipTest("pycairo not available")
        from rmcloud import thumbcache
        tmp = Path(tempfile.mkdtemp())
        old = thumbcache.THUMB_DIR
        thumbcache.THUMB_DIR = tmp / "thumbnails"
        try:
            k = thumbcache.key("a" * 64, True)
            self.assertNotEqual(k, thumbcache.key("b" * 64, True))  # document changed
            self.assertNotEqual(k, thumbcache.key("a" * 64, False))  # templates toggled
            self.assertIsNone(thumbcache.load(k))
            surf = cairo.ImageSurface(cairo.FORMAT_RGB24, 40, 56)
            thumbcache.save(k, surf)
            got = thumbcache.load(k)
            self.assertEqual((got.get_width(), got.get_height()), (40, 56))
            self.assertGreater(thumbcache.size(), 0)
            thumbcache.clear()
            self.assertIsNone(thumbcache.load(k))
            self.assertEqual(thumbcache.size(), 0)
        finally:
            thumbcache.THUMB_DIR = old


if __name__ == "__main__":
    unittest.main()
