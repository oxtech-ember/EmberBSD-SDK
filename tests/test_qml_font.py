# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""FreeType glyphs. Set EMBER_TEST_FREETYPE and EMBER_TEST_HARFBUZZ to the libraries, and EMBER_TEST_FONT to a TTF file."""
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from emberbsd_sdk.qml_font import FontAssets, kerning_classes

LIBRARY, FONT = os.environ.get("EMBER_TEST_FREETYPE"), os.environ.get("EMBER_TEST_FONT")
HARFBUZZ = os.environ.get("EMBER_TEST_HARFBUZZ")


class FontPathTest(unittest.TestCase):
    def test_paths(self):
        with tempfile.TemporaryDirectory() as work:
            (Path(work) / "a.ttf").write_bytes(b"")
            assets = FontAssets(work, None)
            for name in ("/a.ttf", "../a.ttf", "qrc:a.ttf", "a.woff"):
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, "local relative"):
                    assets.load(name)
            with self.assertRaisesRegex(ValueError, "--freetype"):
                assets.load("a.ttf")


class KerningTest(unittest.TestCase):
    def test_classes(self):
        distances = {("A", "V"): -20, ("A", "W"): -20, ("B", "V"): -20, ("B", "W"): -20, ("V", "A"): 3}
        classes, rows = kerning_classes("ABCVW", distances)
        self.assertEqual(classes[0][0], classes[1][0])
        self.assertEqual(classes[3][1], classes[4][1])
        self.assertEqual(classes[2], (0, 0))
        for i, left in enumerate("ABCVW"):
            for j, right in enumerate("ABCVW"):
                self.assertEqual(rows[classes[i][0]][classes[j][1]], distances.get((left, right), 0))
        self.assertEqual((len(rows), len(rows[0])), (3, 3))

    @unittest.skipUnless(LIBRARY and FONT and HARFBUZZ, "no HarfBuzz library")
    def test_font(self):
        with tempfile.TemporaryDirectory() as work:
            shutil.copy(FONT, Path(work) / "a.ttf")
            assets = FontAssets(work, LIBRARY, (), HARFBUZZ)
            family = assets.load("a.ttf")
            symbol = assets.use(family, 32, None, {}, "AVIH")
            text = "\n".join(assets.lines())
            data, known = assets.files[family]
            values = {tag: default for tag, (_, default, _) in known.items()}
            pairs = assets.harfbuzz.pairs(data, 32, values, "AVIH")
            self.assertIn(f".kerning = {symbol}_kerning", text)
            # A and V are nearer by more than one pixel, and straight letters are not.
            self.assertTrue(pairs["A", "V"] < -16 and pairs["V", "A"] < -16)
            self.assertNotIn(("I", "H"), pairs)


@unittest.skipUnless(LIBRARY and FONT, "no FreeType library and font")
class FontTest(unittest.TestCase):
    def test_glyphs(self):
        with tempfile.TemporaryDirectory() as work:
            shutil.copy(FONT, Path(work) / "a.ttf")
            assets = FontAssets(work, LIBRARY, "Ω")
            family = assets.load("a.ttf")
            symbol = assets.use(family, 24, None, {}, "IH I")
            self.assertEqual(assets.use(family, 24, None, {}, "l"), symbol)
            self.assertNotEqual(assets.use(family, 25, None, {}, None), symbol)
            with self.assertRaisesRegex(ValueError, "no FontLoader"):
                assets.use("Other", 24, None, {}, "a")
            with self.assertRaisesRegex(ValueError, "no axis"):
                assets.use(family, 24, None, {"zzzz": 1}, "a")
            text = "\n".join(assets.lines())
            table = text[text.index(f"{symbol}_glyphs"):text.index(f"{symbol}_pixels")]
            glyphs = [tuple(map(int, row)) for row in re.findall("{ " + ", ".join([r"(-?\d+)"] * 7) + " }", table)]
            self.assertEqual([glyph[0] for glyph in glyphs], sorted(map(ord, " ?HIl…")))
            _, advance, width, height, left, top, _ = glyphs[2]
            self.assertTrue(10 < height < 24 and 8 < width <= advance / 64 and 0 <= left < 6 and 0 < top < 12)
            self.assertIn(f"static const struct eqml_font {symbol} = {{", text)
            # The font for labels that change has the letters of the translations.
            self.assertIn(f"{{ {ord('Ω')}, ", text)


if __name__ == "__main__":
    unittest.main()
