#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Prepare the shared pkgsrc export and start an explicit Linux bootstrap."""

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from emberbsd_sdk.errors import SDKError


def absolute_file(value, role, executable=False):
    path = Path(value)
    if not path.is_absolute() or not path.is_file():
        raise ValueError(f'{role} must be an absolute file path')
    if executable and not os.access(path, os.X_OK):
        raise ValueError(f'{role} must be executable')
    if any(ch.isspace() for ch in str(path)):
        raise ValueError(f'{role} path must not contain whitespace: {path}')
    path.resolve(strict=True)
    return path.absolute()


def check_empty_prefix(prefix):
    """Refuse an invalid or populated prefix before exporting or building."""
    if prefix.is_symlink():
        raise ValueError(f'prefix must not be a symlink: {prefix}')
    if prefix.exists():
        if not prefix.is_dir():
            raise ValueError(f'prefix must be a directory: {prefix}')
        if any(prefix.iterdir()):
            raise ValueError(f'prefix must be absent or empty: {prefix}')


def exported_bootstrap(result_text, stages):
    """Validate the exporter's JSON and select its bootstrap by fingerprint."""
    try:
        result = json.loads(result_text)
        fingerprint = result['fingerprint']
        directory = Path(result['directory'])
    except (json.JSONDecodeError, KeyError, OSError, TypeError) as error:
        raise ValueError(f'pkgsrc export returned invalid JSON: {error}') from error
    if not isinstance(fingerprint, str) or re.fullmatch(r'[0-9a-f]{64}', fingerprint) is None:
        raise ValueError('pkgsrc export returned an invalid fingerprint')
    stages = stages.resolve()
    if not directory.is_absolute():
        raise ValueError('pkgsrc export returned a non-absolute stage directory')
    directory = directory.resolve(strict=True)
    if directory.parent != stages or directory.name != fingerprint:
        raise ValueError('pkgsrc export stage does not match its root and fingerprint')
    tree = directory / 'pkgsrc'
    bootstrap = tree / 'bootstrap' / 'bootstrap'
    if tree.is_symlink() or not tree.is_dir():
        raise ValueError('pkgsrc export lacks its pkgsrc tree')
    if bootstrap.is_symlink() or not bootstrap.is_file() or not os.access(bootstrap, os.X_OK):
        raise ValueError('pkgsrc export lacks an executable bootstrap command')
    return tree, bootstrap


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sdk-source', required=True, help='SDK checkout')
    parser.add_argument('--ports-source', required=True, help='Ports checkout')
    parser.add_argument('--python', required=True, help='CPython 3.15 executable')
    parser.add_argument('--git', required=True, help='selected Git executable')
    parser.add_argument('--patch', required=True, help='selected patch executable')
    parser.add_argument('--seed-prefix', required=True, help='official native Clang seed root')
    parser.add_argument('--clang', required=True, help='seed clang executable')
    parser.add_argument('--clangxx', required=True, help='seed clang++ executable')
    parser.add_argument('--readelf', required=True, help='seed readelf-compatible executable')
    parser.add_argument('--export-stages', required=True, help='one shared pkgsrc export stage root')
    parser.add_argument('--prefix', required=True, help='new native Ports prefix')
    parser.add_argument('--workdir', required=True, help='pkgsrc bootstrap work directory')
    parser.add_argument('--pkgdbdir', required=True, help='pkgsrc package database directory')
    parser.add_argument('--bootstrap-fragment', required=True,
                        help='private bootstrap-only make fragment; must set TOOLS_PATH.readelf')
    parser.add_argument('--mk-fragment', required=True,
                        help='installed package configuration with exported defaults')
    parser.add_argument('--plan', action='store_true', help='print commands without changing files')
    args = parser.parse_args(argv)
    try:
        if not sys.platform.startswith('linux'):
            raise ValueError('Linux bootstrap runs on a Linux host')
        sdk = Path(args.sdk_source).resolve(strict=True)
        ports = Path(args.ports_source).resolve(strict=True)
        python = absolute_file(args.python, 'CPython', True)
        git = absolute_file(args.git, 'Git', True)
        patch = absolute_file(args.patch, 'patch', True)
        clang = absolute_file(args.clang, 'Clang', True)
        clangxx = absolute_file(args.clangxx, 'Clang++', True)
        readelf = absolute_file(args.readelf, 'readelf', True)
        seed = Path(args.seed_prefix).resolve(strict=True)
        stages = Path(args.export_stages).resolve()
        prefix = Path(args.prefix).absolute()
        work = Path(args.workdir).absolute()
        pkgdb = Path(args.pkgdbdir).absolute()
        bootstrap_fragment = absolute_file(args.bootstrap_fragment, 'bootstrap fragment')
        mk_fragment = absolute_file(args.mk_fragment, 'installed package fragment')
        if python.name != 'python3.15':
            raise ValueError('select a CPython 3.15 executable named python3.15')
        seed_real = seed.resolve(strict=True)
        if not seed.is_dir() or any(
                not path.resolve(strict=True).is_relative_to(seed_real)
                for path in (clang, clangxx, readelf)):
            raise ValueError('selected compiler and readelf tools must be inside the seed prefix')
        for value in (args.export_stages, args.prefix, args.workdir, args.pkgdbdir):
            if any(ch.isspace() for ch in value):
                raise ValueError('bootstrap paths must not contain whitespace')
        readelf_line = 'TOOLS_PATH.readelf=' + str(readelf)
        if readelf_line not in bootstrap_fragment.read_text():
            raise ValueError('bootstrap fragment must contain the exact selected TOOLS_PATH.readelf assignment')
        check_empty_prefix(prefix)
        probe = subprocess.run([str(python), '-c',
            'import sys,ctypes,ssl,zlib,lzma,bz2; assert sys.version_info[:2] == (3,15)'],
            check=False)
        if probe.returncode:
            raise ValueError('selected Python must provide CPython 3.15 and ctypes, ssl, zlib, lzma, bz2')
        if not (ports / 'scripts/pkgsrc-export-stage.py').is_file():
            raise ValueError('Ports checkout lacks scripts/pkgsrc-export-stage.py')
        export = [str(python), '-B', str(ports / 'scripts/pkgsrc-export-stage.py'),
                  'prepare', str(stages), '--sdk-source', str(sdk), '--git', str(git),
                  '--patch', str(patch)]
        bootstrap_path = stages / '<fingerprint>' / 'pkgsrc' / 'bootstrap' / 'bootstrap'
        if not args.plan:
            result = subprocess.run(export, check=True, text=True, stdout=subprocess.PIPE)
            tree, bootstrap = exported_bootstrap(result.stdout, stages)
            bootstrap_path = bootstrap
        command = [str(bootstrap_path), '--unprivileged', '--compiler', 'clang', '--prefix', str(prefix),
                   '--workdir', str(work), '--pkgdbdir', str(pkgdb),
                   '--bootstrap-mk-fragment', str(bootstrap_fragment), '--mk-fragment', str(mk_fragment)]
        env = dict(os.environ, CC=str(clang), CXX=str(clangxx), CPP=f'{clang} -E',
                   CLANGBASE=str(seed))
        if args.plan:
            print('export:', shlex.join(export))
            print('bootstrap:', shlex.join(command))
            print('environment:', f'CC={clang} CXX={clangxx} CPP={clang} -E CLANGBASE={seed}')
            return 0
        for directory in (prefix, work, pkgdb):
            directory.parent.mkdir(parents=True, exist_ok=True)
        with ExitStack() as stack:
            from emberbsd_sdk import workspace
            workspace.lock_source_query(tree, ports, stack)
            help_result = subprocess.run([str(bootstrap), '--help'], check=True,
                                         text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            help_text = help_result.stdout + help_result.stderr
            for option in ('--unprivileged', '--compiler', '--prefix', '--workdir',
                           '--pkgdbdir', '--bootstrap-mk-fragment', '--mk-fragment'):
                if option not in help_text:
                    raise ValueError(f'exported pkgsrc bootstrap does not support {option}')
            subprocess.run(command, check=True, env=env)
        from emberbsd_sdk.bootstrap_bundle import configure_package_trust
        configure_package_trust(prefix)
        print('pkgsrc bootstrap completed. Continue with the shared native Ports recipes.')
        return 0
    except (OSError, ValueError, subprocess.CalledProcessError, KeyError, SDKError) as error:
        print(f'linux-bootstrap: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
