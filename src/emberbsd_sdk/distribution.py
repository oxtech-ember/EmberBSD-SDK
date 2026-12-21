# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Seed an incremental profile from the last ordinary OS installation."""

import json
import os
from pathlib import Path
import shutil
import stat

from . import jsonio, paths
from .errors import SDKError


RECORD = '.distribution.json'
LOG = '.distribution.metalog'


def _stamp(info):
    return list(paths.stable_identity(info))


def _inputs(builder, signature):
    # Use the same component and BUILDID rules as the object directory.
    # Keep the Python executable identity, without the SDK revision.
    inputs = builder.reuse_signature(signature)
    inputs.get('python', {}).pop('modules', None)
    return inputs


def remember(builder):
    """Save exactly the ordinary installation, before the LLVM overlay."""
    output = Path(builder.paths['destination'])
    root = output / 'dest'
    entries = {}
    for here, dirs, files in os.walk(root, onerror=_raise):
        for name in dirs + files:
            file = Path(here, name)
            rel = file.relative_to(root).as_posix()
            # checkflist and makesetfiles rewrite these lists after LLVM import.
            if rel == 'METALOG' or rel.startswith(('METALOG.', 'SETS.', 'etc/mtree/set.')):
                continue
            info = file.lstat()
            if stat.S_ISDIR(info.st_mode):
                # Adding the runtime changes parent directory times.
                entries[rel] = [info.st_dev, info.st_ino, info.st_mode]
            elif stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                entries[rel] = _stamp(info)
            else:
                return
    shutil.copyfile(root / 'METALOG', output / LOG)
    jsonio.write_json(output / RECORD, dict(version=1, entries=entries,
                      metalog=_stamp((output / LOG).stat())), exclusive=True)


def _raise(exc):
    raise exc


def _compatible(builder, previous):
    saved = jsonio.read_json(previous / builder.RECEIPT)
    if saved.get('qualification') != 'built-and-inspected':
        return False
    current_signature = json.loads(jsonio.json_bytes(builder.signature))
    if _inputs(builder, saved['signature']) != _inputs(builder, current_signature):
        return False
    old = saved['sources']['os']['commit']
    current = builder.sources['os']['commit']
    if old == current:
        return True
    # A deletion, rename, makefile or set-list edit can remove installed
    # files. Start from an empty root in those cases.
    changes = builder.git(builder.paths['os'], 'diff-tree', '--no-commit-id',
                          '--no-renames', '-r', '--name-status', old, current)
    return all(_update_only(line) for line in changes.splitlines())


def _update_only(change):
    """Allow edits to existing sources, documentation and kernel test inputs."""
    status, _, path = change.partition('\t')
    if status != 'M':
        return False
    if path.endswith(('.c', '.cc', '.cpp', '.S', '.h', '.md')):
        return True
    # A script elsewhere can generate installation rules or set lists.
    return (path.startswith('sys/') and '/tests/' in path and
            path.endswith(('.inc', '.py', '.sh')))


def restore(builder):
    """Add missing files after libs and libtool have used a clean foundation."""
    output = Path(builder.paths['destination'])
    previous = output.with_suffix('.previous')
    root = previous / 'dest'
    dest = output / 'dest'
    try:
        if (previous.is_symlink() or not (previous / RECORD).is_file()
                or not _compatible(builder, previous)):
            return False
        saved = jsonio.read_json(previous / RECORD)
        if (saved['version'] != 1 or saved['metalog'] != _stamp((previous / LOG).lstat())
                or not stat.S_ISDIR(root.lstat().st_mode)
                or not stat.S_ISDIR(dest.lstat().st_mode)
                or not stat.S_ISREG((dest / 'METALOG').lstat().st_mode)):
            return False
        entries = saved['entries']
        if not isinstance(entries, dict) or not entries:
            return False
        # Validate parent directories before following child paths. Never
        # accept new overlay files or links that replace ordinary directories.
        directories = {''}
        missing = {}
        links = {}
        for rel in sorted(entries):
            parent, _, leaf = rel.rpartition('/')
            if parent not in directories or not leaf or leaf in ('.', '..') or rel.startswith('/'):
                return False
            info = (root / rel).lstat()
            expected = _stamp(info)
            if stat.S_ISDIR(info.st_mode):
                directories.add(rel)
                expected = expected[:3]
            elif not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                return False
            if entries[rel] != expected:
                return False
            try:
                installed = (dest / rel).lstat()
            except FileNotFoundError:
                missing[rel] = expected
            else:
                if stat.S_ISDIR(installed.st_mode) != stat.S_ISDIR(info.st_mode):
                    return False
                if stat.S_ISREG(info.st_mode) and stat.S_ISREG(installed.st_mode):
                    links[info.st_dev, info.st_ino] = dest / rel
    except (OSError, SDKError, TypeError, KeyError, ValueError, AttributeError):
        return False

    # MKUPDATE keeps the last record for each path. The fresh libraries and
    # headers must win. Any write error aborts the outer stage transaction.
    _copy(root, dest, missing, links)
    merged = output / '.distribution.tmp'
    with merged.open('xb') as stream:
        for log in (previous / LOG, dest / 'METALOG'):
            with log.open('rb') as source:
                shutil.copyfileobj(source, stream)
    merged.replace(dest / 'METALOG')
    return True


def _copy(root, dest, entries, links):
    # Unprivileged builds take ownership from METALOG, not the host UID.
    modes = {}
    for rel in entries:
        src, dst = root / rel, dest / rel
        dev, ino, mode = entries[rel][:3]
        if stat.S_ISDIR(mode):
            dst.mkdir(mode=0o700)
            modes[dst] = stat.S_IMODE(mode)
        elif stat.S_ISLNK(mode):
            os.symlink(os.readlink(src), dst)
        elif (dev, ino) in links:
            os.link(links[dev, ino], dst)
        else:
            shutil.copy2(src, dst)
            links[dev, ino] = dst
    for directory in reversed(modes):
        directory.chmod(modes[directory])
