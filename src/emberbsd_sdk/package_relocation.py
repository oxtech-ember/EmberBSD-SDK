# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Finish a signed package's declared textual prefix relocation after pkg_add."""

from pathlib import Path

from .bootstrap_bundle import (_replace_file, relative_path, relocate_text,
                               refresh_bytecode, refresh_checksums, relocate_build_info, run_install_hooks)
from .errors import SDKError

ARCHIVE_PREFIX = '/usr/pkg'
INDEPENDENT = '@comment emberbsd-prefix-independent-v1'
MARKER = '@comment emberbsd-prefix-relocation-v1'
SOURCE = '@comment emberbsd-relocation-prefix='
TEXT = '@comment emberbsd-relocation-text='
READY = '+EMBERBSD_RELOCATION_READY'
HOOKS = '@comment emberbsd-deferred-hooks-v1'


_C_SPACE = ' \t\n\v\f\r'
CWD_COMMANDS = ('cwd', 'cd')


def packing_lines(text):
    """Split a packing list at newlines only, as pkg_install reads it.

    str.splitlines also splits at \\x1c, \\x85 and other separators that
    pkg_install keeps inside one line.
    """
    return text.split('\n')


def plist_command(line):
    """Return (command, argument) of an '@' line, split at C whitespace."""
    if not line.startswith('@'):
        return None
    end = next((index for index, char in enumerate(line) if index and char in _C_SPACE), len(line))
    return line[1:end], line[end:].strip(_C_SPACE)


def plist_commands(lines, names):
    """Arguments of the packing-list commands in names, as pkg_install sees them."""
    result = []
    for line in lines:
        parsed = plist_command(line)
        if parsed is not None and parsed[0] in names:
            result.append(parsed[1])
    return result


def declaration(lines):
    if MARKER not in lines:
        if HOOKS in lines:
            raise SDKError('deferred hooks require package text relocation')
        return None
    prefixes = [line[len(SOURCE):] for line in lines if line.startswith(SOURCE)]
    names = [line[len(TEXT):] for line in lines if line.startswith(TEXT)]
    owned = {line for line in lines if line and not line.startswith(('@', '+'))}
    if (len(prefixes) != 1 or not Path(prefixes[0]).is_absolute() or prefixes[0] == '/' or
            len(names) != len(set(names)) or any(name not in owned for name in names)):
        raise SDKError('invalid package relocation declaration')
    for name in names:
        relative_path(name)
    return prefixes[0], names


def installed_source_prefix(metadata):
    info = metadata / '+BUILD_INFO'
    if info.is_file():
        for line in info.read_text().splitlines():
            if line.startswith('LOCALBASE='):
                value = line[len('LOCALBASE='):]
                if not Path(value).is_absolute() or value == '/':
                    raise SDKError('invalid installed package LOCALBASE: ' + metadata.name)
                return value
    return None


def complete(prefix, metadata, lines):
    """Commit completed relocation only after payload and hooks have succeeded."""
    contents = metadata / '+CONTENTS'
    lines = [SOURCE + str(prefix) if line.startswith(SOURCE) else line for line in lines if line != HOOKS]
    _replace_file(contents, ('\n'.join(lines) + '\n').encode())
    (metadata / READY).unlink(missing_ok=True)


def complete_bootstrap(prefix, database, name):
    """Complete deferred package hooks already run by bootstrap initialization."""
    metadata = Path(database) / name
    lines = (metadata / '+CONTENTS').read_text().splitlines()
    selected = declaration(lines)
    if selected is None:
        return
    if selected[0] != str(prefix):
        raise SDKError('bootstrap package relocation prefix differs: ' + name)
    if HOOKS in lines or (metadata / READY).exists():
        complete(prefix, metadata, lines)


def relocate_declared_text(prefix, names, original, logical_prefix):
    """Relocate validated owned text in a verified unpacked package."""
    prefix = Path(prefix)
    relocate_text(b'', original.encode(), str(logical_prefix).encode())
    for name in names:
        path = prefix / relative_path(name)
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(prefix.resolve()):
            raise SDKError('package relocation text is not a contained regular file: ' + name)
        if path.stat().st_size > 8 * 1024 * 1024:
            raise SDKError('package relocation text exceeds size limit: ' + name)
        content = path.read_bytes()
        updated = relocate_text(content, original.encode(), str(logical_prefix).encode())
        if content != updated:
            _replace_file(path, updated)


def finish(prefix, database, name, *, configure=True, logical_prefix=None):
    """Idempotent: the source-prefix comment changes only after all file edits."""
    prefix, database = Path(prefix), Path(database)
    logical_prefix = prefix if logical_prefix is None else Path(logical_prefix)
    if logical_prefix != prefix and configure:
        raise SDKError('staged package relocation must not execute hooks or bytecode')
    metadata = database / name
    contents = metadata / '+CONTENTS'
    lines = contents.read_text().splitlines()
    selected = declaration(lines)
    if selected is None or (selected[0] == str(logical_prefix) and HOOKS not in lines):
        if selected is not None or INDEPENDENT in lines:
            original = installed_source_prefix(metadata)
            if original is not None and original != str(logical_prefix):
                relocate_build_info(metadata / '+BUILD_INFO', original.encode(), str(logical_prefix).encode())
        if selected is not None:
            (metadata / READY).unlink(missing_ok=True)
        return
    original, names = selected
    ready = metadata / READY
    if not ready.is_file() or ready.read_text() != original + '\n':
        raise SDKError('pkg_add did not complete; repair the incomplete package before relocation: ' + metadata.name)
    relocate_declared_text(prefix, names, original, logical_prefix)
    relocate_build_info(metadata / '+BUILD_INFO', original.encode(), str(logical_prefix).encode())
    # Keep the declared sources on retries too: the text may already have been
    # moved before interruption, while its caches still contain producer paths.
    python_sources = {prefix / name for name in names if name.endswith('.py')}
    caches = set()
    if configure and python_sources:
        caches = refresh_bytecode(prefix, [metadata.name], python_sources,
                                  database=database, only_changed=True)
    if HOOKS in lines and configure:
        for member in ('+INSTALL', '+DEINSTALL'):
            path = metadata / member
            if path.is_symlink():
                raise SDKError('package hook is not a regular file')
            if path.exists():
                if not path.is_file() or path.stat().st_size > 8 * 1024 * 1024:
                    raise SDKError('invalid package hook')
                content = path.read_bytes()
                updated = relocate_text(content, original.encode(), str(logical_prefix).encode())
                if content != updated:
                    _replace_file(path, updated)
        run_install_hooks(prefix, database, metadata.name)
    refresh_checksums(prefix, [metadata.name], database=database, selected=set(names) | caches)
    if not configure and (HOOKS in lines or python_sources):
        return
    lines = contents.read_text().splitlines()
    complete(logical_prefix, metadata, lines)


def pending(prefix, database):
    """Small pkgdb-only scan; never rescan installed compiler payloads."""
    for path in sorted(Path(database).glob('*/+CONTENTS')):
        lines = path.read_text().splitlines()
        selected = declaration(lines)
        if selected is not None and (selected[0] != str(prefix) or HOOKS in lines or (path.parent / READY).exists()):
            yield path.parent.name
        elif selected is not None or INDEPENDENT in lines:
            original = installed_source_prefix(path.parent)
            if original is not None and original != str(prefix):
                yield path.parent.name
