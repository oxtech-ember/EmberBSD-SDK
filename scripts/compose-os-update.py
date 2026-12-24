#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Maintainer-only: compose and sign the next OS update of one device profile.

The snapshot comes from "s3-release.py fetch".  The script writes a new signed
candidate release to the output directory.  It does not publish.
"""

import argparse
import datetime
import shutil
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from emberbsd_sdk import os_compose
from emberbsd_sdk.errors import SDKError
from emberbsd_sdk.jsonio import json_bytes
from emberbsd_sdk.release_catalog import file_reference, parse_release
from emberbsd_sdk.release_cli import seal_release
from emberbsd_sdk.release_signing import ReleaseCrypto, SigningIdentity, read_bytes


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--host-prefix', required=True, help='prefix that has openssl and pkg_install')
    parser.add_argument('--trust-root', required=True, type=Path)
    parser.add_argument('--signer-directory', required=True, type=Path)
    parser.add_argument('--snapshot', required=True, type=Path, help='directory of s3-release.py fetch')
    parser.add_argument('--sets', required=True, type=Path,
                        help='directory with base, comp, etc .tar.xz and BUILDID of one OS build')
    parser.add_argument('--boot-set', required=True, type=Path, help='boot-set directory of the same commit')
    parser.add_argument('--deltas', type=Path, help='output directory of "os-delta.py build"')
    parser.add_argument('--min-generation', type=int,
                        help='generation that installed devices need at least; see docs/os-update-compose.md')
    parser.add_argument('--release-id', help='default: netbsd-ARCH-DATE-os-update-PROFILE-COMMIT')
    parser.add_argument('--output', required=True, type=Path, help='new directory for the candidate')
    args = parser.parse_args(argv)
    try:
        if args.output.exists() or args.output.is_symlink():
            raise SDKError(f'output already exists: {args.output}')
        crypto = ReleaseCrypto.from_prefix(args.host_prefix)
        envelope = args.snapshot / 'release.p7m'
        previous = parse_release(crypto.verify_cms(read_bytes(envelope), args.trust_root))
        # The snapshot keeps the package indexes that the next release still needs.
        shutil.copytree(args.snapshot, args.output,
                        ignore=shutil.ignore_patterns('release.p7m', 'current.p7m'))
        draft, summary = os_compose.compose(
            previous, args.sets, args.boot_set, args.output,
            date=datetime.date.today().strftime('%Y%m%d'), min_generation=args.min_generation,
            release_id=args.release_id, deltas=args.deltas)
        identity = SigningIdentity(args.signer_directory / 'certificate.pem',
                                   args.signer_directory / 'private-key.pem')
        seal_release(crypto, json_bytes(draft), args.output, identity, args.trust_root,
                     args.output / 'release.p7m', reuse_current=envelope)
        summary['expected_current'] = file_reference(args.snapshot / 'current.p7m')['sha256']
    except (OSError, SDKError, ValueError, KeyError) as exc:
        print(f'compose-os-update: {exc}', file=sys.stderr)
        return 1
    sys.stdout.buffer.write(json_bytes(summary))
    return 0


if __name__ == '__main__':
    sys.exit(main())
