#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Compile a QML file to a native EmberBSD scene."""
import argparse
from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from emberbsd_sdk.qml import compile_scene, compile_scene_with_header
from emberbsd_sdk.qml_font import FontAssets
from emberbsd_sdk.qml_image import BitmapAssets
from emberbsd_sdk.qml_output import check_paths, write_outputs
from emberbsd_sdk.qml_ts import read_ts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("-o", "--output", type=Path, required=True)
    parser.add_argument("--header", type=Path, help="also emit a C header with scene and application bindings")
    parser.add_argument("--name", default="app", help="suffix of the exported eqml_ symbol")
    parser.add_argument("--pngtopam", type=Path, help="absolute native Netpbm PNG decoder for Image assets")
    parser.add_argument("--freetype", type=Path, help="absolute path of the native FreeType library for FontLoader")
    parser.add_argument("--harfbuzz", type=Path, help="absolute path of the native HarfBuzz library for the kerning")
    parser.add_argument("--ts", type=Path, action="append", default=[],
                        help="a TS file of Qt Linguist: the fonts get the letters of its texts")
    parser.add_argument("--pack-images", action="store_true",
                        help="make images with at most 256 colors smaller; the CPU draws them slower")
    args = parser.parse_args()
    try:
        check_paths([args.source, args.output] + ([args.header] if args.header else []))
        source = args.source.read_text(encoding="utf-8")
        # As QFileInfo::baseName(), which lupdate uses.
        context = args.source.name.split(".")[0]
        assets = BitmapAssets(args.source.parent, args.pngtopam, args.pack_images)
        messages = [read_ts(path.read_bytes())[1] for path in args.ts]
        fonts = FontAssets(args.source.parent, args.freetype,
                           {letter for table in messages for (text, *_), other in table.items()
                            for letter in text + (other or "")}, args.harfbuzz)
        if args.header is None:
            outputs = [(args.output, compile_scene(source, args.name, assets=assets, context=context,
                                                    fonts=fonts, messages=messages,
                                                    folder=args.source.parent))]
        else:
            scene, header = compile_scene_with_header(source, args.name, assets=assets, context=context,
                                                    fonts=fonts, messages=messages,
                                                    folder=args.source.parent)
            outputs = [(args.output, scene), (args.header, header)]
        write_outputs(outputs)
    except (OSError, ValueError) as error:  # also QmlError and UnicodeError
        print(f"{args.source}:{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
