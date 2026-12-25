#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Compile the TS files of Qt Linguist for a native EmberBSD scene."""
import argparse
from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from emberbsd_sdk.qml import QmlError
from emberbsd_sdk.qml_output import check_paths, write_outputs
from emberbsd_sdk.qml_ts import compile_translations, read_ts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sources", type=Path, nargs="+", metavar="TS", help="one file for each language")
    parser.add_argument("-o", "--output", type=Path, required=True)
    parser.add_argument("--header", type=Path, help="also emit a C header")
    parser.add_argument("--name", default="app", help="NAME of the exported eqml_NAME_translations")
    parser.add_argument("--check-printf", action="store_true",
                        help="refuse a translation with other printf conversions than its source")
    args = parser.parse_args()
    place = args.output
    try:
        check_paths([*args.sources, args.output] + ([args.header] if args.header else []))
        files = []
        for place in args.sources:
            files.append(read_ts(place.read_bytes(), args.check_printf))
        place = args.output
        source, header = compile_translations(files, args.name)
        write_outputs([(args.output, source)] + ([(args.header, header)] if args.header else []))
    except (OSError, UnicodeError, QmlError) as error:
        print(f"{place}:{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
