# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Prepare a local SDK image. The installed producer remains unchanged."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import importlib.util
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile

from .bootstrap_bundle import (MANIFEST, _destination, _replace_file, check_prefix,
                               make_relative, package_paths, refresh_bytecode, refresh_checksums,
                               register_packages, relative_path)
from .client_bundle import package_client
from .cpu_capacity import resolve_jobs
from .errors import SDKError
from .jsonio import read_json, write_json
from .prefix_lock import reading
from .relocate_elf import make_elf_relative

_TOKEN = b'@EMBERBSD_SDK_ROOT@'
_FORMAT = 'emberbsd.movable.v1'
_PAYLOAD = 'libexec/emberbsd-commands'
_STATE = 'var/sdk'
_COUNTERS = ('pkgdb.refcount/dirs/', 'pkgdb.refcount/files/')
# These belong to a running installation, not to its distributable inputs.
_LOCAL = {'var', 'build', 'pkgdb.readers', 'pkgdb.writer'}
_PATH = re.compile(r'[A-Za-z0-9_./+-]+')


_START = 'set -eu\nroot=$1\nshift\n'


def _compile_launcher(prefix, output, host, darwin_sdk):
    # One native executable serves every command. Do not compile per script.
    tools = prefix / 'bin'
    args = [str(tools / 'clang'), '-O2', '-Wall', '-Wextra', '-Werror']
    if host['os'] == 'Darwin':
        if not darwin_sdk:
            raise SDKError('select the Darwin platform SDK to build the command launcher')
        args += ['-isysroot', str(Path(darwin_sdk).resolve(strict=True)),
                 '--ld-path=' + str(tools / 'ld64.lld')]
    else:
        args += ['--ld-path=' + str(tools / 'ld.lld')]
    source = Path(__file__).resolve().parents[2] / 'src/sdk-command.c'
    subprocess.run([*args, str(source), '-o', str(output)], check=True,
                   env={'PATH': str(tools), 'LC_ALL': 'C'})


def _dispatch(root, path, launcher, program):
    run = root / _PAYLOAD / (path.relative_to(root).as_posix() + '.run')
    run.parent.mkdir(parents=True, exist_ok=True)
    with run.open('xb') as stream:
        stream.write(program)
    path.unlink(missing_ok=True)
    os.link(launcher, path)


def _command(name, interpreter, options):
    """Keep the interpreter and the script payload in the same moved SDK."""
    if not _PATH.fullmatch(name):
        raise SDKError(f'unsupported SDK command path: {name}')
    program = '"$root/' + interpreter + '"' if not interpreter.startswith('/') else interpreter
    return (_START + '''
current=
if [ -f "$root/var/sdk/location" ]; then
    IFS= read -r current < "$root/var/sdk/location" || :
fi
if [ "$current" != "$root" ]; then
    "$root/bin/ember-sdk" --help >/dev/null
fi
''' + 'exec ' + program + ' ' + shlex.join(options) +
            ' "$root/' + _PAYLOAD + '/' + name + '" "$@"\n').encode()


def _script(data, prefix):
    first, _, body = data.partition(b'\n')
    if not first.startswith(b'#!'):
        return None
    args = os.fsdecode(first[2:]).split()
    if not args:
        return None
    path = Path(args[0])
    if path.is_relative_to(prefix):
        program = str(path.relative_to(prefix))
        relative_path(program)
        if not _PATH.fullmatch(program):
            raise SDKError(f'invalid SDK interpreter path: {program}')
    elif str(path) == '/bin/sh':
        program = 'bin/mksh'
    elif str(path) == '/bin/bash':
        program = 'bin/bash'
    else:
        return None
    return program, args[1:], body


def _metadata(name, data, pattern):
    """Use each consumer's own file-location variable where available."""
    relative = '/'.join('..' for _ in Path(name).parent.parts)
    if name.endswith('.pc'):
        # A generated OpenSSL modulesdir can walk up to the old filesystem
        # root and then spell the complete producer prefix again.
        base = b'${pcfiledir}/' + relative.encode()
        data = re.sub(rb'\$\{libdir\}(?:/\.\.)+(?=' + pattern.pattern + rb')', b'', data)
        return pattern.sub(lambda _: base, data)
    if name.endswith('.cmake'):
        base = b'${CMAKE_CURRENT_LIST_DIR}/' + relative.encode()
        return pattern.sub(lambda _: base, data)
    if Path(name).name.startswith('_sysconfigdata_') and name.endswith('.py'):
        data = pattern.sub(_TOKEN, data)
        return data + ('''
# Resolve installed build variables when this Python imports sysconfig.
import os as _sdk_os
_sdk_root = _sdk_os.path.realpath(_sdk_os.path.join(_sdk_os.path.dirname(__file__), %r))
build_time_vars = {k: v.replace(%r, _sdk_root) if isinstance(v, str) else v
                   for k, v in build_time_vars.items()}
''' % (relative, _TOKEN.decode())).encode()
    return None


def _convert(root, prefix, path, pattern, launcher):
    name = path.relative_to(root).as_posix()
    if path.is_symlink():
        link = Path(os.readlink(path))
        if link.is_absolute():
            if not link.is_relative_to(prefix):
                raise SDKError(f'external SDK symlink: {name}')
            target = root / link.relative_to(prefix)
            link = Path(os.path.relpath(target, path.parent))
            path.unlink()
            path.symlink_to(link)
        if not path.resolve().is_relative_to(root) or not path.exists():
            raise SDKError(f'broken or escaping SDK symlink: {name}')
        return name, False
    if not path.is_file() or name == MANIFEST:
        return None
    if path.suffix == '.pyc':
        # Packages can carry co_filename from a builder older than this
        # installation. Match its path suffix without loading foreign code.
        data = path.read_bytes()
        source = importlib.util.source_from_cache(name)
        if os.fsencode(prefix) in data or b'/' + os.fsencode(source) in data:
            return name, False
        return None
    with path.open('rb') as stream:
        head = stream.read(4096)
        if b'\0' in head or head.startswith((b'!<arch>', b'\x7fELF')):
            return None
        data = head + stream.read()
    if name == 'bin/ember-sdk' or not pattern.search(data) or b'\0' in data:
        return None
    if _TOKEN in data:
        raise SDKError(f'conflicting SDK relocation token: {name}')
    metadata = _metadata(name, data, pattern)
    if metadata is not None:
        _replace_file(path, metadata)
        return name, False
    # An executable library module (for example encodings/rot_13.py) is
    # still importable source. Only replace actual command entry points.
    if name.startswith(('bin/', 'sbin/', 'libexec/')) or '/bin/' in name:
        script = _script(data, prefix) if path.stat().st_mode & 0o111 else None
        if script:
            interpreter, options, body = script
            if not interpreter.startswith('/') and not (root / interpreter).is_file():
                raise SDKError(f'missing SDK interpreter for {name}: {interpreter}')
            destination = root / _PAYLOAD / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            # A Perl interpreter must not dispatch to the old shebang.
            with destination.open('xb') as stream:
                stream.write(pattern.sub(_TOKEN, body))
            _dispatch(root, path, launcher, _command(name, interpreter, options))
            return name, destination.relative_to(root).as_posix() if pattern.search(body) else False
    # The package database, libtool archives and several language runtimes
    # require literal paths. Bind these on the first invocation at each root.
    _replace_file(path, pattern.sub(_TOKEN, data))
    return name, name


def _prefix_pattern(prefix):
    return re.compile(re.escape(os.fsencode(prefix)) + rb'(?=$|[^A-Za-z0-9_.-])')


def _move_counters(root, previous, here):
    """pkg_tools uses the absolute install path as part of the directory name."""
    for parent in _COUNTERS:
        source = _destination(root, parent + previous.lstrip('/'))
        target = _destination(root, parent + here.lstrip('/'))
        if source.is_symlink() or target.is_symlink():
            raise SDKError('unsafe SDK reference counter directory')
        if not source.exists():
            continue  # The counter is optional. A retry can also find it moved.
        if not source.is_dir() or target.exists():
            raise SDKError('conflicting SDK reference counters')
        target.parent.mkdir(parents=True, exist_ok=True)
        source.rename(target)
        directory = source.parent
        while directory != root / parent:
            try:
                directory.rmdir()
            except OSError:
                break
            directory = directory.parent


def _packages(root):
    packages = []
    if (root / 'pkgdb').is_symlink():
        raise SDKError('unsafe SDK package database')
    for path in (root / 'pkgdb').glob('*/+CONTENTS'):
        name = path.parent.name
        if (path.parent.is_symlink() or path.is_symlink() or not path.is_file() or
                not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9+_.-]*', name)):
            raise SDKError('invalid installed package record')
        packages.append(name)
    return sorted(packages)


def _gdb_scripts(root, packages, host):
    """Keep GDB objfile scripts next to the library owned by the same package."""
    base = root / 'share/gdb/auto-load'
    if not base.is_dir():
        return set()
    changed = set()
    for package in packages:
        record = root / 'pkgdb' / package / '+CONTENTS'
        data = record.read_bytes()
        if b'share/gdb/auto-load/' not in data:
            continue
        members = set(data.decode().splitlines())
        for name in sorted(members):
            if not (name.startswith('share/gdb/auto-load/') and name.endswith('-gdb.py')):
                continue
            source = _destination(root, name)
            if source.parent.name not in ('lib', 'lib64'):
                continue
            library = source.name.removesuffix('-gdb.py')
            if host == 'Darwin':
                # Some upstream installers use the ELF name on all hosts.
                library = re.sub(r'\.so\.(\d+)(?:\.\d+)*$', r'.\1.dylib', library)
            provider = _destination(root, source.parent.name + '/' + library)
            target = provider.with_name(library + '-gdb.py')
            if (provider.relative_to(root).as_posix() not in members or not provider.is_file()
                    or source.is_symlink() or not source.is_file() or os.path.lexists(target)):
                raise SDKError('cannot bind SDK debugger script: ' + name)
            source.rename(target)
            directory = source.parent
            while directory != base:
                try:
                    directory.rmdir()
                except OSError:
                    break
                directory = directory.parent
            new = target.relative_to(root).as_posix()
            data = data.replace(name.encode() + b'\n', new.encode() + b'\n')
            changed.add(new)
        _replace_file(record, data)
    return changed


def _rebind(root, metadata):
    """Update only indexed, fixed-format fields. Do not replay package hooks."""
    marker = root / _STATE / 'location'
    here = str(root)
    if marker.is_symlink() or (marker.exists() and not marker.is_file()):
        raise SDKError('unsafe SDK location marker')
    previous = marker.read_text().strip() if marker.is_file() else None
    if previous == here:
        return
    if previous and (not _PATH.fullmatch(previous) or not Path(previous).is_absolute()
                     or '..' in Path(previous).parts or str(Path(previous)) != previous
                     or previous == '/' or root.is_relative_to(previous)
                     or Path(previous).is_relative_to(root)):
        raise SDKError('unsafe previous SDK prefix')
    if not metadata['packages'] or _packages(root) != metadata['packages']:
        raise SDKError('package selection changed: prepare a new copy from the updated SDK')
    _move_counters(root, previous or _TOKEN.decode(), here)
    pattern = _prefix_pattern(previous) if previous else re.compile(_TOKEN)
    changed = set()
    for name in metadata['bindings']:
        if name.startswith(_COUNTERS):
            name = name.replace(_TOKEN.decode(), here.lstrip('/'), 1)
        path = _destination(root, name)
        if path.is_symlink() or not path.is_file():
            raise SDKError(f'missing or invalid SDK binding: {name}')
        data = path.read_bytes()
        if b'\0' in data:
            raise SDKError(f'invalid text binding: {name}')
        result = pattern.sub(lambda _: os.fsencode(here), data)
        if result != data:
            _replace_file(path, result)
        # Include files from a prior interrupted pass.
        changed.add(name)
    if metadata['bytecode']:
        sources = {root / name for name in changed if name.endswith('.py')}
        caches = {_destination(root, name) for name in metadata['bytecode']}
        changed.update(refresh_bytecode(root, metadata['packages'], sources, only_changed=True,
                                        bytecode_root='.', indexed_paths=sources | caches))
    refresh_checksums(root, metadata['packages'], selected=changed)
    register_packages(root)
    if not marker.exists():
        marker.touch(exist_ok=False)
    _replace_file(marker, (here + '\n').encode())


def _copy(prefix, stage, pool):
    """Copy only a native tool prefix. Keep locks, build trees and caches local."""
    def ignore(directory, names):
        rel = Path(directory).relative_to(prefix)
        if rel == Path('pkgdb'):
            return {'pkgdb.byfile.db'}
        if rel == Path('etc/openssl'):
            return {'private'}
        return set()

    def copy(item):
        target = stage / item.name
        if item.is_symlink():
            target.symlink_to(os.readlink(item))
        elif item.is_dir():
            shutil.copytree(item, target, symlinks=True, ignore=ignore)
        else:
            shutil.copy2(item, target)
    list(pool.map(copy, (p for p in prefix.iterdir() if p.name not in _LOCAL)))
    # A package can own a file such as build/native/hiredis.targets. Copy
    # the declared payload without importing the surrounding workspace.
    for path in package_paths(prefix, _packages(prefix), include_roots={'build', 'var'}):
        target = stage / path.relative_to(prefix)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target, follow_symlinks=False)


def _linux_image(stage, prefix, path, machine, patchelf):
    if path.is_symlink() or not path.is_file():
        return False
    with path.open('rb') as stream:
        header = stream.read(20)
    if not header.startswith(b'\x7fELF') or header[16:18] == b'\x01\x00':
        return False
    return make_elf_relative(stage, str(prefix), path, machine, patchelf)


def _prepare(prefix, stage, metadata, codesign, patchelf, pool, darwin_sdk):
    host = metadata['host']
    packages = _packages(stage)
    if not packages or not (stage / 'sbin/pkg_admin').is_file():
        raise SDKError('the SDK requires a complete installed package database')
    for required in ('bin/python3.15', 'bin/mksh', 'bin/clang'):
        if not (stage / required).is_file():
            raise SDKError('incomplete native SDK: ' + required)
    for part in ('bin', 'libexec', 'share', 'share/emberbsd', 'pkgdb'):
        directory = stage / part
        if directory.is_symlink() or not directory.is_dir():
            raise SDKError(f'invalid SDK directory: {part}')
    if (stage / _PAYLOAD).exists() or (stage / _PAYLOAD).is_symlink():
        raise SDKError('the native prefix already contains an SDK command payload')
    # Check links before any native editor can follow a path outside the stage.
    _move_counters(stage, str(prefix), _TOKEN.decode())
    debugger_files = _gdb_scripts(stage, packages, host['os'])
    paths = [p for p in stage.rglob('*') if not p.is_dir() or p.is_symlink()]
    pattern = _prefix_pattern(prefix)
    links = [p for p in paths if p.is_symlink()]
    launcher = stage.parent / 'sdk-command'
    for path in links:
        _convert(stage, prefix, path, pattern, launcher)
    if host['os'] == 'Darwin':
        editor = prefix / 'bin/llvm-install-name-tool'
        if not editor.is_file() or not codesign or not Path(codesign).is_absolute():
            raise SDKError('select the SDK install-name tool and an absolute codesign path')
        changed = make_relative(stage, str(prefix), {'os': 'Darwin', 'cpu': host['arch']},
                                editor, codesign, files=paths)
    elif host['os'] == 'Linux':
        machine = {'x86_64': 62, 'amd64': 62, 'aarch64': 183, 'arm64': 183}.get(host['arch'])
        if not machine:
            raise SDKError('unsupported Linux host CPU')
        edited = pool.map(lambda p: _linux_image(stage, prefix, p, machine, patchelf), paths,
                          buffersize=128)
        changed = [p.relative_to(stage).as_posix() for p, edit in zip(paths, edited) if edit]
    else:
        raise SDKError('unsupported host for a movable SDK')
    # Read each candidate once. Do not re-hash every installed package on a move.
    _compile_launcher(prefix, launcher, host, darwin_sdk)
    files = (p for p in paths if not p.is_symlink())
    converted = pool.map(lambda p: _convert(stage, prefix, p, pattern, launcher), files, buffersize=128)
    bindings = []
    touched = set(changed) | debugger_files
    for item in converted:
        if item:
            name, bind = item
            touched.add(name)
            if bind:
                bindings.append(bind)
    # Reuse the stage inventory. Do not scan every package again for a few
    # Python sources. Keep code-object filenames independent of the stage.
    sources = {stage / name for name in touched if name.endswith('.py')}
    for name in touched:
        if name.endswith('.pyc'):
            sources.add(Path(importlib.util.source_from_cache(str(stage / name))))
    touched.update(refresh_bytecode(stage, packages, sources, only_changed=True,
                                    bytecode_root='.', indexed_paths=paths))
    bytecode = [name for name in touched if name.endswith('.pyc') and
                importlib.util.source_from_cache(name) in bindings]
    client = stage / 'share/emberbsd/ember-sdk.pyz'
    client.unlink(missing_ok=True)
    package_client(client, bootstrap=True)
    _dispatch(stage, stage / 'bin/ember-sdk', launcher, (_START +
                  'exec "$root/bin/python3.15" -I -B "$root/share/emberbsd/ember-sdk.pyz" "$@"\n').encode())
    with client.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    metadata = dict(schema='emberbsd.bootstrap.v1', relocation=_FORMAT, prefix='.', initialized=True,
                    host=host, repository=metadata['repository'], https_ca=metadata['https_ca'],
                    packages=packages, bindings=sorted(bindings), bytecode=sorted(bytecode),
                    client_sha256=digest)
    write_json(stage / MANIFEST, metadata, exclusive=not (stage / MANIFEST).exists())
    refresh_checksums(stage, packages, selected=touched)
    return dict(packages=len(packages), native_edits=len(changed),
                converted=len(touched), bindings=len(bindings), host=host)


def prepare_copy(prefix, output, *, codesign=None, patchelf=None, jobs=None,
                 darwin_sdk=None, linux_config=None):
    """Stage away from a shared prefix. Publish only a complete local copy."""
    prefix, output = Path(prefix).resolve(strict=True), Path(output).absolute()
    check_prefix(output.resolve())
    if output.exists() or output.is_symlink() or output.resolve().is_relative_to(prefix):
        raise SDKError('select a new SDK directory outside the source')
    workers = resolve_jobs(jobs)
    with reading([prefix / 'pkgdb']):
        if linux_config is not None:
            from .sdk_client import load_config
            config = load_config(linux_config)
            choices = [(key, repo) for key, repo in config['repositories'].items()
                       if repo.get('host', {}).get('os') == 'Linux' and
                       Path(repo['prefix']).resolve() == prefix and
                       Path(repo['pkgdb']).resolve() == prefix / 'pkgdb']
            if len(choices) != 1 or Path(config['host_prefix']).resolve() != prefix:
                raise SDKError('select one matching Linux host repository and prefix')
            repository, repo = choices[0]
            ca = Path(config.get('https_ca', prefix / 'etc/openssl/certs/ca-certificates.crt'))
            if not ca.is_file() or not ca.resolve().is_relative_to(prefix):
                raise SDKError('the Linux SDK needs its own public CA bundle')
            metadata = dict(schema='emberbsd.bootstrap.v1', initialized=True, prefix=str(prefix),
                            repository=repository, host=repo['host'],
                            https_ca=ca.resolve().relative_to(prefix).as_posix())
        else:
            metadata = read_json(prefix / MANIFEST)
        if (metadata.get('schema') != 'emberbsd.bootstrap.v1' or not metadata.get('initialized')
                or metadata.get('prefix') != str(prefix)):
            raise SDKError('select an initialized SDK at its registered prefix')
        with tempfile.TemporaryDirectory(dir=output.parent, prefix='.sdk-copy-') as temporary:
            stage = Path(temporary) / 'image'
            stage.mkdir()
            with ThreadPoolExecutor(max_workers=workers) as pool:
                _copy(prefix, stage, pool)
                if linux_config is not None:
                    for name in ('share', 'share/emberbsd', 'libexec'):
                        if (stage / name).is_symlink():
                            raise SDKError('invalid Linux SDK directory: ' + name)
                        (stage / name).mkdir(exist_ok=True)
                result = _prepare(prefix, stage, metadata, codesign, patchelf, pool, darwin_sdk)
            if output.exists() or output.is_symlink():
                raise SDKError('SDK destination appeared during preparation')
            stage.rename(output)
    return dict(result, jobs=workers)
