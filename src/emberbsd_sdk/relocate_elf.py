# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Bind Linux SDK executables and DSOs to their own library directories."""

import os
from pathlib import Path
import subprocess

from .elf import read_elf_dynamic
from .errors import SDKError


_SYSTEM = (Path('/lib'), Path('/lib64'), Path('/usr/lib'), Path('/usr/lib64'))


def make_elf_relative(root: Path, prefix: str, image: Path, machine: int, patchelf: Path | None):
    """Repair one staged file. Never execute it or use the producer's ld.so."""
    root, prefix, image = Path(root).resolve(), Path(prefix), Path(image).absolute()
    if (not prefix.is_absolute() or prefix == Path('/') or image.is_symlink() or
            not image.resolve().is_relative_to(root)):
        raise SDKError(f'invalid ELF relocation roots: {image}')

    def local(value):
        ref = Path(value)
        if ref.is_absolute() and ref.is_relative_to(prefix):
            target = root / ref.relative_to(prefix)
        elif ref.parts and ref.parts[0] in ('$ORIGIN', '${ORIGIN}'):
            target = image.parent.joinpath(*ref.parts[1:])
        elif ref.is_absolute() and '..' not in ref.parts and any(ref.is_relative_to(d) for d in _SYSTEM):
            return None
        else:
            raise SDKError(f'external or relative ELF runtime path: {value}')
        if not target.resolve().is_relative_to(root):
            raise SDKError(f'ELF runtime path escapes the SDK: {value}')
        return target

    def origin(directory):
        relative = os.path.relpath(directory.resolve(), image.parent.resolve())
        return '$ORIGIN' if relative == '.' else '$ORIGIN/' + relative

    info = read_elf_dynamic(image, machine=machine)
    if info['runpath'] is not None and info['rpath'] is not None:
        raise SDKError(f'ambiguous ELF RPATH and RUNPATH: {image}')
    search = info['runpath'] if info['runpath'] is not None else info['rpath']
    paths = []
    if search is not None:
        for item in search.split(':'):
            if not item:
                raise SDKError(f'empty ELF search path: {image}')
            directory = local(item)
            paths.append(item if directory is None else origin(directory))
    args, needed = [], []
    for name in info['needed']:
        if '/' in name:
            target = local(name)
            if target is not None:
                if not target.is_file():
                    raise SDKError(f'missing SDK library: {name}')
                # Bind the exact provider even if two directories have the same basename.
                paths.insert(0, origin(target.parent))
                args.extend(('--replace-needed', name, target.name))
                name = target.name
        needed.append(name)
    soname = info['soname']
    if soname and '/' in soname:
        alias = local(soname)
        if alias is None or not alias.is_file() or not alias.samefile(image):
            raise SDKError(f'ELF SONAME is not a local alias: {soname}')
        soname = alias.name
        args.extend(('--set-soname', soname))
    paths = list(dict.fromkeys(paths))
    for name in needed:
        if '/' in name:
            continue
        candidates = [directory / name for directory in (root / 'lib', root / 'lib64')]
        for directory in paths:
            if directory.startswith('$ORIGIN'):
                candidate = local(directory) / name
                if candidate.is_file():
                    if not candidate.resolve().is_relative_to(root):
                        raise SDKError(f'ELF dependency escapes the SDK: {name}')
                    break
        else:
            matches = [p for p in candidates if p.is_file()]
            if len(matches) > 1 or any(not p.resolve().is_relative_to(root) for p in matches):
                raise SDKError(f'ambiguous or external ELF dependency: {name}')
            if matches:
                paths.insert(0, origin(matches[0].parent))
    updated = ':'.join(dict.fromkeys(paths)) or None
    if updated != search:
        if info['rpath'] is not None:
            args.append('--force-rpath')
        args.extend(('--set-rpath', updated))
    if not args:
        return False
    if not patchelf or not Path(patchelf).is_absolute():
        raise SDKError(f'select an absolute SDK patchelf to relocate {image}')
    subprocess.run([str(patchelf), *args, str(image)], check=True, capture_output=True)
    result = read_elf_dynamic(image, machine=machine)
    if (result['needed'] != needed or result['soname'] != soname or
            (result['runpath'] or result['rpath']) != updated):
        raise SDKError(f'ELF relocation verification failed: {image}')
    return True
