# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Seed an incremental profile from the last ordinary OS installation."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat

from . import jsonio, paths
from .errors import SDKError


RECORD = '.distribution.json'
LOG = '.distribution.metalog'
HANDOFF = '.distribution-buildid'
TREES = ('dest', 'llvm-sets', 'release')


def _stamp(info):
    return list(paths.stable_identity(info))


def _inputs(builder, signature):
    # Use the same component and BUILDID rules as the object directory.
    # Keep the Python executable identity, without the SDK revision.
    inputs = builder.reuse_signature(signature)
    inputs.get('python', {}).pop('modules', None)
    return inputs


def _installed(root):
    """Identify the completed installation, overlay, archives and sidecars."""
    return _tree_identity(root, TREES, _buildid(root))


def _tree_identity(root, trees, excluded):
    digest = hashlib.sha256()
    skip = str(excluded)
    for tree in trees:
        start = root / tree
        paths.real_directory(start)
        for here, dirs, files in os.walk(start, onerror=_raise):
            dirs.sort()
            # A link to the old destination can move between dirs and files
            # when the stage rotates. Order entries by name in both cases.
            for name in sorted(dirs + files):
                path = os.path.join(here, name)
                if path == skip:
                    continue
                info = os.lstat(path)
                identity = paths.stable_identity(info)
                if stat.S_ISDIR(info.st_mode):
                    identity = identity[:3]
                elif tree == 'release' and name.endswith('.tar.xz') and stat.S_ISREG(info.st_mode):
                    # Retiring the old hard link changes ctime after inspection.
                    # The inspector also verifies the archive bytes on reuse.
                    identity = identity[:-1]
                elif not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                    raise SDKError('unexpected installation entry: ' + path)
                digest.update(os.fsencode(path[len(str(root)):]) + b'\0' + str(identity).encode())
    return digest.hexdigest()


def _tools(builder):
    """The SDK updates the context file separately under the object lease."""
    if 'tools' not in builder.paths:
        return None
    root = Path(builder.paths['tools'])
    try:
        paths.real_directory(root / 'bin')
        return _tree_identity(root, ('.',), root / builder.CONTEXT)
    except (OSError, SDKError, ValueError):
        return None


def kernel_commands(commands, reuse_tools):
    command = commands[0]
    if reuse_tools:
        if command[-2] != 'tools' or not command[-1].startswith('kernel='):
            raise SDKError('unexpected kernel producer command')
        command = command[:-2] + command[-1:]
    return [command]


def _shared_sources(objects):
    """Some kernel files also enter userland through .PATH or an include."""
    paths.regular_file(objects / 'lib/libc/.depend')
    shared = set()
    for here, dirs, files in os.walk(objects, onerror=_raise):
        if here == str(objects) and 'kernels' in dirs:
            dirs.remove('kernels')
        if '.depend' not in files:
            continue
        deps = Path(here, '.depend').read_bytes()
        for name in re.findall(rb'/sys/[^\s\\]*\.c(?=\s|$)', deps):
            shared.add(os.path.normpath(os.fsdecode(name)))
    return sorted(shared)


def _drivers_only(builder, old, shared):
    from .os_release_builder import KERNEL_CONFIGS

    root = builder.paths['os']
    kernel = Path(builder.paths['objects'], 'kernels', KERNEL_CONFIGS[builder.options['target']])
    changes = builder.git(root, 'diff-tree', '--no-commit-id', '--no-renames', '-r',
                          '--name-status', old, builder.sources['os']['commit'], '--')
    if not changes or not isinstance(shared, list):
        return False
    for change in changes.splitlines():
        status, _, path = change.partition('\t')
        if (status != 'M' or not re.fullmatch(r'sys/(?:arch|dev)/[\w./+-]+\.c', path)
                or '/' + path in shared):
            return False
        # Require an actual kernel translation unit, not just a path prefix.
        dependency = kernel / (Path(path).stem + '.d')
        paths.regular_file(dependency)
        sources = (word for word in dependency.read_bytes().split() if word.endswith(b'.c'))
        if next(sources, None) != os.fsencode(os.path.join(root, path)):
            return False
    return True


def record(builder, key, outputs):
    """Remember an inspected development tree. Index userland only on install."""
    output = Path(builder.paths['destination'])
    tools = _tools(builder)
    reuse = builder.receipt.get('reused_distribution')
    if reuse is not None:
        if reuse['archives'] != {k: v for k, v in outputs.items() if k.startswith('release/')}:
            raise SDKError('reused set archives changed during the build')
        builder.receipt['distribution_inputs']['tools'] = tools
        return
    try:
        shared = _shared_sources(Path(builder.paths['objects']))
        installed = _installed(output)
    except (OSError, SDKError, ValueError):
        return
    builder.receipt['distribution_inputs'] = dict(key=key, shared=shared, installed=installed, tools=tools)


def _candidate(builder, previous, key):
    paths.real_directory(previous)
    saved = jsonio.read_json(previous / builder.RECEIPT)
    old = saved['sources']['os']['commit']
    state = saved['distribution_inputs']
    if (saved['qualification'] != 'built-and-inspected' or state['key'] != key or
            not saved['signature'].get('distribution_after_libs') or
            not {'MKKMOD=no', 'MKRUMP=no'} <= set(builder.flags) or
            {'MKKMOD=yes', 'MKRUMP=yes'}.intersection(builder.flags) or
            builder.receipt.get('prepared_source_refresh') or
            (previous / builder.MARKER).exists() or
            (previous / 'build-success').read_text() != old + '\n'):
        return None
    current = json.loads(jsonio.json_bytes(builder.signature))
    if (_inputs(builder, saved['signature']) != _inputs(builder, current)
            or not _drivers_only(builder, old, state['shared'])
            or _installed(previous) != state['installed']):
        return None
    return saved


def _buildid(root):
    sets, = root.glob('release/evbarm-*/binary/sets')
    return sets / 'BUILDID'


def reuse(builder, key):
    """Build the kernel with verified tools. Transfer immutable trees under the stage lock."""
    output = Path(builder.paths['destination'])
    previous = output.with_suffix('.previous')
    try:
        saved = _candidate(builder, previous, key)
        if not saved:
            return False
        original = _buildid(previous)
        paths.regular_file(original)
        if original.read_text() != saved['sources']['os']['commit'] + '\n':
            return False
        seed = jsonio.read_json(previous / RECORD)
        if seed['metalog'] != _stamp(paths.regular_file(previous / LOG)):
            return False
    except (OSError, SDKError, ValueError, TypeError, KeyError, AttributeError):
        return False

    tools = saved['distribution_inputs'].get('tools')
    reuse_tools = bool(tools and builder.contexts['tools'] is not None
                       and not getattr(builder, 'pending_native_refresh', None)
                       and tools == _tools(builder))
    builder.release_commands = kernel_commands(builder.release_commands, reuse_tools)
    builder.receipt['plan'] = [builder.runtime_command, *builder.release_commands]
    builder.dispatch(builder.release_commands[0])
    # The old BUILDID also marks an interrupted directory transfer.
    original.rename(previous / HANDOFF)
    for name in TREES:
        (previous / name).rename(output / name)
    _buildid(output).write_text(builder.sources['os']['commit'] + '\n')
    shutil.copyfile(previous / LOG, output / LOG)
    seed['metalog'] = _stamp((output / LOG).stat())
    jsonio.write_json(output / RECORD, seed, exclusive=True)
    builder.receipt['distribution_inputs'] = saved['distribution_inputs']
    builder.receipt['reused_distribution'] = dict(
        source_commit=saved.get('reused_distribution', {}).get('source_commit', saved['sources']['os']['commit']),
        archives={k: v for k, v in saved['outputs'].items() if k.startswith('release/')})
    if reuse_tools:
        builder.receipt['reused_distribution']['tools'] = tools
    return True


def rollback(previous, output):
    """Undo any prefix of the handoff before deleting the incomplete stage."""
    marker = previous / HANDOFF
    if marker.exists():
        for name in TREES:
            if not (previous / name).exists():
                (output / name).rename(previous / name)
        marker.replace(_buildid(previous))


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
