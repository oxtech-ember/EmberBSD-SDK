# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""FreeType glyphs. Set EMBER_TEST_FREETYPE to the library and EMBER_TEST_FONT to a TTF file."""
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from emberbsd_sdk.qml_font import FontAssets

LIBRARY, FONT = os.environ.get("EMBER_TEST_FREETYPE"), os.environ.get("EMBER_TEST_FONT")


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
