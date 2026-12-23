#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Maintainer-only: make the delta records of the OS sets of a release.

build: run on the build host after it makes the sets.  It gets the earlier
archives from the current release and the store, and writes the delta files.
add: add those files to a release draft before you seal it.  A composer that
is a Python program calls emberbsd_sdk.os_delta.add_records() instead.
The script does not publish.
"""

import argparse
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from emberbsd_sdk.errors import SDKError
from emberbsd_sdk.jsonio import json_bytes, read_json
from emberbsd_sdk import os_delta
from emberbsd_sdk.release_s3 import HTTPStore
from emberbsd_sdk.release_signing import ReleaseCrypto


def parse_set(value):
    name, separator, path = value.partition('=')
    profile, colon, role = name.partition(':')
    if not (separator and colon and profile and role and path):
        raise argparse.ArgumentTypeError(f'expected PROFILE:ROLE=FILE: {value}')
    return profile, role, Path(path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    commands = parser.add_subparsers(dest='command', required=True)
    build = commands.add_parser('build', help='write the delta files of new sets')
    build.add_argument('--host-prefix', required=True, help='prefix that has openssl')
    build.add_argument('--url', required=True, help='public HTTPS base URL of the release')
    build.add_argument('--prefix', default='', help='optional repository key prefix')
    build.add_argument('--trust-root', required=True, type=Path)
    build.add_argument('--tls-ca-file', type=Path, help='HTTPS trust bundle')
    build.add_argument('--tool', required=True, type=Path, help='ember-set-delta.py of EmberBSD')
    build.add_argument('--store', required=True, type=Path, help='directory that keeps earlier archives')
    build.add_argument('--output', required=True, type=Path, help='new directory for the delta files')
    build.add_argument('--set', required=True, action='append', type=parse_set, dest='sets',
                       metavar='PROFILE:ROLE=FILE', help='a new base, comp or boot archive')
    add = commands.add_parser('add', help='add the delta files to a release draft')
    add.add_argument('draft', type=Path, help='release draft JSON; the script rewrites it')
    add.add_argument('--directory', required=True, type=Path, help='payload root of the draft')
    add.add_argument('--deltas', required=True, type=Path, help='output directory of build')
    args = parser.parse_args(argv)
    try:
        if args.command == 'add':
            draft = read_json(args.draft)
            for name in os_delta.add_records(draft['artifacts'], args.directory, args.deltas):
                print('added', name)
            args.draft.write_bytes(json_bytes(draft))
            return 0
        crypto = ReleaseCrypto.from_prefix(args.host_prefix)
        with HTTPStore(args.url, ca_file=args.tls_ca_file) as public:
            table = os_delta.build_from_current(
                crypto, public, args.trust_root, os_delta.Store(args.store), args.sets,
                args.output, args.tool, prefix=args.prefix)
        for entry in table.values():
            print(f"{', '.join(entry['sets'])}: pack {entry['pack']['size']} bytes, "
                  f"older archives {len(entry['old'])}")
    except (OSError, SDKError) as exc:
        print(f'os-delta: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
