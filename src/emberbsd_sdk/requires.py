# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""The one rule for a package's REQUIRES files in a target tree.

A required file is met when it exists. A versioned shared library
lib*.so.MAJOR.MINOR is also met by its SONAME link lib*.so.MAJOR when that
link names a file of the same major with an equal or newer minor that
declares the SONAME. pkg_add in Ports applies the same rule.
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
    libc.so.12. The recorded file meets the requirement. The file name does
    not always give the SONAME (libLLVM.so.23.1 is its own SONAME,
    libsqlite3.so.3.54.1 declares libsqlite3.so.0), so only the NetBSD form
    lib*.so.MAJOR.MINOR with the SONAME lib*.so.MAJOR accepts a newer minor:
    the SONAME link must resolve in the target to a file of that major with
    an equal or newer minor that declares the SONAME.
    """
    if target_file(root, name):
        return True
    path = PurePosixPath(name)
    match = VERSIONED_LIBRARY.fullmatch(path.name)
    if match is None:
        return False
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


def minor(text):
    return tuple(int(part) for part in text.split('.'))
