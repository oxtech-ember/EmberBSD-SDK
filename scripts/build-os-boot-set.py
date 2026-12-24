#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Build the boot set of a device profile with the inputs of an OS release stage.

The sets and the boot set of one OS update must come from one OS commit and
from the same prepared sources.  This command takes all of them from the
receipt of the release stage and runs ember/build-kernel.sh of that OS source.
"""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from emberbsd_sdk.errors import SDKError
from emberbsd_sdk.jsonio import read_json
from emberbsd_sdk.sysroot_builder import SysrootBuilder

# Kernel target names of ember/build-kernel.sh.
TARGETS = {'aarch64': 'aarch64', 'x86_64': 'amd64'}
# build-kernel.sh variable -> path name of the release receipt.
INPUTS = {
    'EMBERBSD_SDK_SOURCE': 'sdk-source',
    'EMBER_EXTERNAL_TOOLCHAIN': 'compiler',
    'EMBER_HOST_PREFIX': 'host-prefix',
    'EMBER_LLVM_SOURCE': 'llvm-source',
    'EMBER_BYACC_SOURCE': 'byacc-source',
    'EMBER_HEIMDAL_SOURCE': 'heimdal-source',
    'EMBER_ZLIB_SOURCE': 'zlib-source',
}


def environment(receipt, profile, target, jobs):
    paths = receipt['paths']
    host = paths['host-prefix']
    env = {name: paths[key] for name, key in INPUTS.items()}
    env.update(
        PATH=f'{host}/bin:{host}/gnu/bin:{host}/sbin:/sbin:/usr/sbin:/bin:/usr/bin',
        HOME=os.environ.get('HOME', '/'), LANG='en_US.UTF-8', PYTHONDONTWRITEBYTECODE='1',
        EMBER_HOST_BFD_CONFIG=paths['host-binutils'] + '/host-bfd.mk',
        EMBER_HOST_COMPILER_FAMILY='clang', EMBER_BUILD_MODE='cross',
        EMBER_KERNEL_TARGET=target, EMBER_KERNEL_BOOT_SET=profile, NETBSD2_JOBS=str(jobs))
    return env


def build(stage, profile, output, jobs):
    receipt = read_json(stage / SysrootBuilder.RECEIPT)
    if receipt.get('qualification') != 'built-and-inspected' or 'error' in receipt:
        raise SDKError('the release stage has not completed its build and inspection')
    source = Path(receipt['paths']['os'])
    commit = receipt['sources']['os']['commit']
    head = subprocess.check_output([receipt['paths'].get('git', 'git'), '-C', str(source),
                                    'rev-parse', 'HEAD'], text=True).strip()
    if head != commit:
        raise SDKError(f'the OS source is at {head}, the release stage was built from {commit}')
    with (source / 'ember/image/os-profiles' / f'{profile}.json').open() as stream:
        slots = json.load(stream)['slots']
    target = TARGETS.get(slots['target']['arch'])
    if target is None:
        raise SDKError(f'no kernel target for this architecture: {slots["target"]["arch"]}')
    if output.exists() or output.is_symlink():
        raise SDKError(f'output already exists: {output}')
    env = environment(receipt, profile, target, jobs)
    subprocess.run(['/bin/sh', str(source / 'ember/build-kernel.sh'), str(output),
                    slots['kernel'].strip('()')], env=env, cwd=source, check=True)
    subprocess.run([env['EMBER_HOST_PREFIX'] + '/bin/python3.15', '-B',
                    str(source / 'ember/tools/boot-set.py'), str(output / 'boot-set'), commit],
                   env=env, check=True)
    return output / 'boot-set'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--release-stage', required=True, type=Path,
                        help='destination directory of a finished build-os-release.py run')
    parser.add_argument('--profile', required=True, help='name in ember/image/os-profiles')
    parser.add_argument('--output', required=True, type=Path, help='new kernel build directory')
    parser.add_argument('--jobs', type=int, default=8)
    args = parser.parse_args(argv)
    try:
        if args.jobs < 1:
            raise SDKError('--jobs must be positive')
        result = build(args.release_stage.resolve(), args.profile, args.output.absolute(), args.jobs)
    except (OSError, SDKError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        print(f'build-os-boot-set: {exc}', file=sys.stderr)
        return 1
    print(result)
    return 0


if __name__ == '__main__':
    sys.exit(main())
