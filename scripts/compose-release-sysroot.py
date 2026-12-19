#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Export an application sysroot from pinned EmberBSD sets and a Ports runtime."""
import argparse
from pathlib import Path
import subprocess
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from emberbsd_sdk import jsonio, sysroot_composition, target_toolchain
from emberbsd_sdk.errors import SDKError
from emberbsd_sdk.host_prefix import load_host_prefix
from emberbsd_sdk.targets import target_definition


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('output', 'ports-source', 'host-prefix', 'target', 'git'):
        parser.add_argument('--' + name, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--release-kit', help='release kit directory; requires --manifest-sha256')
    source.add_argument('--sets', help='directory with base.tar.xz and comp.tar.xz of one OS build')
    parser.add_argument('--manifest-sha256', help='trusted pin of the release kit manifest')
    parser.add_argument('--build-receipt', help='.prebuild-sdk-build.json of the OS build of --sets')
    parser.add_argument('--base-sha256', help='trusted pin of base.tar.xz in --sets')
    parser.add_argument('--comp-sha256', help='trusted pin of comp.tar.xz in --sets')
    parser.add_argument('--runtime-stage', help='replace the runtime supplied in the pinned release sets')
    args = parser.parse_args()
    built = (args.build_receipt, args.base_sha256, args.comp_sha256)
    if args.release_kit and (not args.manifest_sha256 or any(built)):
        parser.error('--release-kit takes only --manifest-sha256 as its pin')
    if args.sets and (args.manifest_sha256 or not all(built)):
        parser.error('--sets requires --build-receipt, --base-sha256 and --comp-sha256')
    try:
        native = load_host_prefix(args.host_prefix, required_roles=('python',))
        compiler = target_toolchain.clang_compiler(args.host_prefix, target_definition(args.target)['triplet'],
            host=native.host, env={'PATH': native.path, 'LC_ALL': 'C'})
        revision = subprocess.check_output([args.git, '-C', str(Path(__file__).resolve().parents[1]),
                                            'rev-parse', 'HEAD'], text=True).strip()
        result = sysroot_composition.compose(args.release_kit or args.sets, args.output,
            manifest_sha256=args.manifest_sha256, build_receipt=args.build_receipt,
            set_pins={'base.tar.xz': args.base_sha256, 'comp.tar.xz': args.comp_sha256},
            runtime_stage=args.runtime_stage, ports_source=args.ports_source, target=args.target,
            compiler=compiler, sdk_revision=revision)
        sys.stdout.buffer.write(jsonio.json_bytes(result))
        return 0
    except (SDKError, OSError, ValueError, subprocess.CalledProcessError) as exc:
        print('compose-release-sysroot: ' + str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
