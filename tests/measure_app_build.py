#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Measure warm app builds with the selected SDK, CMake and Ninja."""

import argparse
from pathlib import Path
from statistics import median
import subprocess
import sys
import tempfile
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True, help='SDK client configuration')
    parser.add_argument('--target', required=True, help='target with a prepared sysroot')
    args = parser.parse_args()
    client = Path(__file__).resolve().parents[1] / 'scripts/packages.py'
    command = [sys.executable, '-IS', client, '--config', args.config.resolve(strict=True), 'app']

    def run(project, *argv):
        subprocess.run([*command, *argv], cwd=project, check=True, stdout=subprocess.DEVNULL)

    def objects(project):
        work = project / '.ember-build' / args.target / 'debug'
        return {p.name: p.stat().st_mtime_ns for p in work.rglob('*.c.o')}

    def measure(project, label, expected, update=None):
        times = []
        for index in range(5):
            if update:
                update(index)
            before = objects(project)
            start = time.monotonic_ns()
            run(project, 'build')
            times.append((time.monotonic_ns() - start) / 1_000_000)
            after = objects(project)
            changed = {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}
            if changed != expected:
                raise RuntimeError(f'{label} expected {expected}, changed {changed}')
        print(f'{project.name} {label}  {median(times):.2f} ms  {len(expected)} objects')

    with tempfile.TemporaryDirectory(prefix='sdk-app-') as tmp:
        small, split = (Path(tmp) / name for name in ('small', 'split'))
        small.mkdir()
        split.mkdir()
        (split / 'CMakeLists.txt').write_text(
            'cmake_minimum_required(VERSION 3.22)\nproject(split LANGUAGES C)\n'
            'add_executable(split main.c left.c right.c extra.c)\n')
        (split / 'main.c').write_text(
            'int left(void);\nint right(void);\nint extra(void);\n'
            'int main(void) { return left() + right() - extra(); }\n')
        (split / 'left.c').write_text('#include "pair.h"\nint left(void) { return SCALE; }\n')
        (split / 'right.c').write_text('#include "pair.h"\nint right(void) { return SCALE * 2; }\n')
        seed = time.time_ns() % 100_000_000

        def edit(i):
            (split / 'extra.c').write_text(f'int extra(void) {{ return {seed + i}; }}\n')

        def header(i):
            (split / 'pair.h').write_text(f'#define SCALE {seed + i}\n')

        edit(-1)
        header(-1)
        for project, count in ((small, 1), (split, 4)):
            run(project, 'init', '--target', args.target, '--backend', 'cmake')
            run(project, 'build')
            if len(objects(project)) != count:
                raise RuntimeError(f'expected {count} objects for {project.name}')
            measure(project, 'repeat', set())
        measure(split, 'edit source', {'extra.c.o'}, edit)
        pair = {'left.c.o', 'right.c.o'}
        measure(split, 'edit header', pair, header)
        measure(split, 'restore header', pair, lambda i: header(3 - i))


if __name__ == '__main__':
    main()
