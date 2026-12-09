# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""The one rule for a package's REQUIRES files: by SONAME, minor at least.

A versioned shared library lib*.so.MAJOR.MINOR is met by the same library
directory and major with an equal or newer minor. Every other required file
must exist. in_target applies the rule to a target tree, in_provided to the
PROVIDES of selected packages.
"""

import os
from pathlib import PurePosixPath
import re
import stat

from .elf import read_elf_dynamic
from .errors import SDKError


def target_file(root, name):
    """Resolve absolute and relative target symlinks within the target root."""
    return resolve_target(root, name) is not None


def resolve_target(root, name):
    """Return the regular file that target path NAME resolves to inside ROOT, or None."""
    path = PurePosixPath(name)
    if not path.is_absolute() or '..' in path.parts:
        raise SDKError(f'invalid required target path: {name}')
    todo, resolved, links = list(path.parts[1:]), [], 0
    while todo:
        part = todo.pop(0)
        if part == '..':
            if resolved:
                resolved.pop()
            continue
        item = root.joinpath(*resolved, part)
        try:
            mode = item.lstat().st_mode
        except (FileNotFoundError, NotADirectoryError):
            return None
        if stat.S_ISLNK(mode):
            links += 1
            if links > 40:
                return None
            link = PurePosixPath(os.readlink(item))
            if link.is_absolute():
                resolved, todo = [], list(link.parts[1:]) + todo
            else:
                todo = list(link.parts) + todo
        else:
            if todo and not stat.S_ISDIR(mode):
                return None
            resolved.append(part)
    target = root.joinpath(*resolved)
    return target if target.is_file() else None


# A NetBSD shared library file: lib*.so.MAJOR.MINOR[.TEENY]; its SONAME is lib*.so.MAJOR.
VERSIONED_LIBRARY = re.compile(r'(lib[^/]+\.so\.[0-9]+)\.([0-9]+(?:\.[0-9]+)*)')


def in_target(root, name):
    """True when the target ROOT provides the REQUIRES file NAME.

    pkgsrc records the full file name of each needed shared library, for
    example /lib/libc.so.12.224, while the dynamic linker loads its SONAME
    libc.so.12. A minor version keeps the ABI of its major version, so the
    requirement is met when the SONAME link resolves in the target to a file
    of that major with an equal or newer minor that declares the SONAME.
    Other files must exist.
    """
    path = PurePosixPath(name)
    match = VERSIONED_LIBRARY.fullmatch(path.name)
    if match is None:
        return target_file(root, name)
    stable, required = match.group(1), minor(match.group(2))
    # The file that the dynamic linker loads, resolved inside the target.
    target = resolve_target(root, str(path.parent / stable))
    loaded = VERSIONED_LIBRARY.fullmatch(target.name) if target is not None else None
    if loaded is None or loaded.group(1) != stable or minor(loaded.group(2)) < required:
        return False
    try:
        return read_elf_dynamic(target).get('soname') == stable
    except Exception:  # Unreadable or malformed evidence keeps the refusal.
        return False


def provided(paths):
    """Index the PROVIDES file names PATHS for in_provided."""
    exact, newest = set(paths), {}
    for name in exact:
        path = PurePosixPath(name)
        match = VERSIONED_LIBRARY.fullmatch(path.name)
        if match is not None:
            key = (str(path.parent), match.group(1))
            newest[key] = max(newest.get(key, ()), minor(match.group(2)))
    return exact, newest


def in_provided(name, index):
    """True when the provided files INDEX (from provided) meet REQUIRES NAME.

    The same rule as in_target over package metadata: a versioned library is
    met by a provided file of the same directory and major with an equal or
    newer minor; other files must be provided.
    """
    exact, newest = index
    path = PurePosixPath(name)
    match = VERSIONED_LIBRARY.fullmatch(path.name)
    if match is None:
        return name in exact
    return newest.get((str(path.parent), match.group(1)), ()) >= minor(match.group(2))


def minor(text):
    return tuple(int(part) for part in text.split('.'))
