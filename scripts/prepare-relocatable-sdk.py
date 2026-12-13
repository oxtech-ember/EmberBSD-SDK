#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Prepare a movable local SDK from an initialized native tool prefix."""

import argparse
import json
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from emberbsd_sdk.errors import SDKError
from emberbsd_sdk.relocatable import prepare_copy


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prefix', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True, help='new directory outside the source')
    parser.add_argument('--darwin-sdk', type=Path, help='Darwin platform headers and libraries')
    parser.add_argument('--linux-config', type=Path, help='client configuration for a Ports Linux prefix')
    parser.add_argument('--codesign', type=Path, help='absolute Darwin signing service path')
    parser.add_argument('--patchelf', type=Path, help='absolute SDK patchelf for Linux image edits')
    parser.add_argument('--jobs', type=int, help='default: SDK CPU capacity')
    args = parser.parse_args()
    try:
        print(json.dumps(prepare_copy(**vars(args)), sort_keys=True))
    except (SDKError, OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()
