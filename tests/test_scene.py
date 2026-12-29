"""Tests for the v6 scene model (read/write)."""

import sys
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rmcloud import lines, scene  # noqa: E402
from rmcloud.lines import Point, Stroke  # noqa: E402

ME = uuid.UUID("12345678-1234-5678-1234-567812345678").bytes


def stroke(x=100, y=100):
    return Stroke(15, 0, 2.0, [Point(x, y, 2, .5), Point(x + 50, y + 20, 2, .8)])


class SceneTest(unittest.TestCase):
    def roundtrip(self, sc):
        return scene.Scene.parse(sc.to_bytes())

    def test_blank_page(self):
        sc = self.roundtrip(scene.Scene.blank(ME))
        self.assertEqual([lay.label for lay in sc.layers()], ["Layer 1"])
        self.assertIn(ME, sc.authors.values())
        self.assertEqual(lines.parse(sc.to_bytes()), [])

    def test_strokes_and_tombstones(self):
        sc = scene.Scene.blank(ME)
        a = sc.author(ME)
        s1 = sc.add_stroke(a, scene.LAYER1, stroke())
        s2 = sc.add_stroke(a, scene.LAYER1, stroke(300))
        sc.delete_stroke(s1)
        sc.replace_stroke(a, s2, stroke(400))
        sc2 = self.roundtrip(sc)
        self.assertEqual([lr.item for lr in sc2.lines], [s2])
        self.assertAlmostEqual(sc2.lines[0].stroke.points[0].x, 400, places=3)
        self.assertEqual(len(lines.parse(sc2.to_bytes())), 1)

    def test_layers(self):
        sc = scene.Scene.blank(ME)
        a = sc.author(ME)
        node = sc.add_layer(a, "Sketch")
        sc.add_stroke(a, node, stroke())
        sc.update_layer(a, node, visible=False)
        sc.update_layer(a, scene.LAYER1, label="Base")
        sc2 = self.roundtrip(sc)
        self.assertEqual([(lay.label, lay.visible) for lay in sc2.layers()],
                         [("Base", True), ("Sketch", False)])
        self.assertEqual(sc2.layer_of(sc2.lines[0].parent), node)

    def test_text_edits(self):
        sc = scene.Scene.blank(ME)
        a = sc.author(ME)
        for text in ["hello world", "hello brave world", "hello world", "hi", "", "abc\ndef"]:
            sc.set_text(a, text)
            sc = self.roundtrip(sc)
            self.assertEqual(sc.plain_text(), text)

    def test_text_delete_inside_multichar_item(self):
        sc = scene.Scene.blank(ME)
        a = sc.author(ME)
        sc.set_text(a, "abcdefgh")  # one multi-character item
        sc = self.roundtrip(sc)
        sc.set_text(a, "abXYgh")
        sc = self.roundtrip(sc)
        self.assertEqual(sc.plain_text(), "abXYgh")
        sc.set_text(a, "abXYgh!")
        self.assertEqual(self.roundtrip(sc).plain_text(), "abXYgh!")

    def test_ids_unique_and_untouched_blocks_kept(self):
        sc = scene.Scene.blank(ME)
        a = sc.author(ME)
        for k in range(5):
            sc.add_stroke(a, scene.LAYER1, stroke(100 + k * 10))
        before = [b.encode() for b in sc.blocks]
        sc.set_text(a, "note")
        after = {b.encode() for b in self.roundtrip(sc).blocks}
        self.assertTrue(all(b in after for b in before if b[7] != scene.T_TEXT))
        ids = [lr.item for lr in sc.lines]
        self.assertEqual(len(ids), len(set(ids)))

    def test_v5_upgrade(self):
        sc = scene.Scene.from_strokes(ME, [stroke(), stroke(500)])
        self.assertEqual(len(lines.parse(self.roundtrip(sc).to_bytes())), 2)


if __name__ == "__main__":
    unittest.main()
