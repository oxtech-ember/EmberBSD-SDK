# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Prepare a local SDK image. The installed producer remains unchanged."""

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import os
from pathlib import Path
import re
import shutil
import tempfile

from .bootstrap_bundle import (MANIFEST, _TOKEN, _destination, _install_client, _move_counters,
                               _packages, _prefix_pattern, _replace_file, check_copy, check_prefix,
                               make_relative, package_paths, refresh_bytecode, refresh_checksums,
                               relocate_text)
from .cpu_capacity import resolve_jobs
from .errors import SDKError
from .jsonio import read_json, write_json
from .prefix_lock import reading
from .relocate_elf import make_elf_relative

# These belong to a running installation, not to its distributable inputs.
_LOCAL = {'var', 'build', 'pkgdb.readers', 'pkgdb.writer'}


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


def _convert(root, prefix, path, pattern):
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
    # A kernel shebang needs a literal interpreter. The bootstrap binds it
    # with the other text fields before the first command at the new prefix.
    _replace_file(path, relocate_text(data, os.fsencode(prefix), _TOKEN))
    return name, name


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


def _prepare(prefix, stage, metadata, codesign, patchelf, pool):
    host = metadata['host']
    packages = _packages(stage)
    if not packages or not (stage / 'sbin/pkg_admin').is_file():
        raise SDKError('the SDK requires a complete installed package database')
    for required in ('bin/python3.15', 'bin/mksh'):
        if not (stage / required).is_file():
            raise SDKError('incomplete native SDK: ' + required)
    for part in ('bin', 'share', 'share/emberbsd', 'pkgdb'):
        directory = stage / part
        if directory.is_symlink() or not directory.is_dir():
            raise SDKError(f'invalid SDK directory: {part}')
    # Check links before any native editor can follow a path outside the stage.
    _move_counters(stage, str(prefix), _TOKEN.decode())
    debugger_files = _gdb_scripts(stage, packages, host['os'])
    paths = [p for p in stage.rglob('*') if not p.is_dir() or p.is_symlink()]
    pattern = _prefix_pattern(prefix)
    links = [p for p in paths if p.is_symlink()]
    for path in links:
        _convert(stage, prefix, path, pattern)
    if host['os'] == 'Darwin':
        editor = prefix / 'bin/llvm-install-name-tool'
        # A signed minimal prefix already has relative loads. It does not
        # ship the LLVM editor. Only a native edit invokes that exact tool.
        if not codesign or not Path(codesign).is_absolute():
            raise SDKError('select an absolute codesign path')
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
    files = (p for p in paths if not p.is_symlink())
    converted = pool.map(lambda p: _convert(stage, prefix, p, pattern), files, buffersize=128)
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
    metadata = dict(schema='emberbsd.bootstrap.v1', prefix=_TOKEN.decode(), initialized=True,
                    host=host, repository=metadata['repository'], https_ca=metadata['https_ca'],
                    packages=packages, text_files=sorted(bindings), client_sha256=_install_client(stage))
    write_json(stage / MANIFEST, metadata, exclusive=not (stage / MANIFEST).exists())
    refresh_checksums(stage, packages, selected=touched)
    return dict(packages=len(packages), native_edits=len(changed),
                converted=len(touched), bindings=len(bindings), host=host)


def prepare_copy(prefix, output, *, codesign=None, patchelf=None, jobs=None,
                 linux_config=None):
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
                result = _prepare(prefix, stage, metadata, codesign, patchelf, pool)
            check_copy(stage, [prefix], jobs=workers)
            if output.exists() or output.is_symlink():
                raise SDKError('SDK destination appeared during preparation')
            stage.rename(output)
    return dict(result, jobs=workers)
