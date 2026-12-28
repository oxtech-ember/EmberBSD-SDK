# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Pack complete Ports packages into one movable native SDK prefix."""

from contextlib import ExitStack
import hashlib
import io
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import struct
import subprocess
import tarfile
import tempfile
import zipfile

from .binary_catalog import MAX_PACKING_LIST
from .binary_release import _package_payload, prefix_pattern, scan_prefix_paths
from .darwin_runtime import read_macho_runtime
from .errors import SDKError
from .release_catalog import _pattern, _SLUG
from .jsonio import read_json, write_json

from .client_entry import MANIFEST, check_prefix, client_main, initialize
_TOKEN = b'@EMBERBSD_SDK_ROOT@'
_COUNTERS = ('pkgdb.refcount/dirs/', 'pkgdb.refcount/files/')
_SYSTEM = ('/usr/lib/', '/System/Library/')
_MACHO = (b'\xcf\xfa\xed\xfe', b'\xfe\xed\xfa\xcf', b'\xca\xfe\xba\xbe', b'\xca\xfe\xba\xbf')
_FAT_ARCHIVES = {
    b'\xca\xfe\xba\xbe': ('>', 20),
    b'\xca\xfe\xba\xbf': ('>', 32),
}
_PRODUCER_PATH = re.compile(
    rb'(?:^|[\s=,:])(?:-[A-Za-z][A-Za-z0-9-]*\s*)?["\']?'
    rb'(/[A-Za-z0-9_+.,@%=-]+(?:/[A-Za-z0-9_+.,@%=-]+)*)')
_SAFE_BUILD_PATHS = ('/usr/pkg', '/usr/lib', '/usr/include', '/usr/bin', '/usr/sbin',
                     '/System', '/Library/Developer', '/bin', '/sbin', '/etc')
_BUILD_PATH_FIELDS = {b'CFLAGS', b'CPPFLAGS', b'LDFLAGS', b'CONFIGURE_ENV',
                      b'CONFIGURE_ARGS', b'CMAKE_CONFIGURE_ARGS', b'MAKEFLAGS',
                      b'BUILD_MAKE_ARGS', b'CC', b'CXX', b'LD'}


def _producer_tokens(contents, build_info):
    """Return private producer identifiers from staged package metadata."""
    tokens = set()
    for line in contents.decode('utf-8').splitlines():
        if line.startswith('@cwd '):
            prefix = line[5:]
            if prefix != '/usr/pkg':
                tokens.add(prefix.encode())
    systems = {b'darwin', b'netbsd', b'linux', b'freebsd', b'openbsd', b'windows', b'macos'}
    machines = {b'arm64', b'aarch64', b'x86_64', b'amd64', b'i386', b'riscv32', b'riscv64'}
    for line in build_info.splitlines():
        key, separator, value = line.partition(b'=')
        if not separator:
            continue
        if key == b'BUILD_HOST' and value:
            fields = value.split()
            if len(fields) > 1 and fields[0].lower() in systems:
                # pkgsrc historically recorded `uname -a` (OS, nodename,
                # release, version, machine). Current producers use `uname -sm`.
                if fields[1].lower() not in systems | machines:
                    tokens.add(fields[1])
            elif len(fields) == 1 and fields[0].lower() not in systems | machines:
                tokens.add(fields[0])
        if key not in _BUILD_PATH_FIELDS and not key.endswith((b'_FLAGS', b'_ARGS', b'_ENV')):
            continue
        for match in _PRODUCER_PATH.findall(value):
            path = match.decode('utf-8', 'ignore')
            if any(path == safe or path.startswith(safe + '/') for safe in _SAFE_BUILD_PATHS):
                continue
            parts = path.split('/')
            root_depth = {'Users': 4, 'Volumes': 3, 'private': 3,
                          'tmp': 2, 'home': 3, 'build': 3,
                          'work': 2}.get(parts[1], 4)
            tokens.add('/'.join(parts[:root_depth + 1]).encode())
    return {token for token in tokens if token}


def _check_archive_tokens(path, forbidden_tokens):
    tokens = tuple(token.encode() if isinstance(token, str) else token
                   for token in forbidden_tokens if token)
    with tarfile.open(path, 'r:gz') as archive:
        for member in archive:
            if member.uid != 0 or member.gid != 0 or member.uname or member.gname:
                raise SDKError('non-canonical owner metadata in bootstrap archive')
            if tokens and any(token in member.name.encode() or token in member.linkname.encode()
                              for token in tokens):
                raise SDKError('producer material in bootstrap archive')
            if tokens and any(token in key.encode() or token in value.encode()
                              for token in tokens
                              for key, value in member.pax_headers.items()):
                raise SDKError('producer material in bootstrap archive')
            if tokens and member.isfile():
                stream = archive.extractfile(member)
                carry = b''
                payload = io.BytesIO() if member.name.endswith('/ember-sdk.pyz') else None
                while True:
                    block = stream.read(1024 * 1024)
                    if not block:
                        break
                    if payload is not None:
                        payload.write(block)
                    combined = carry + block
                    if any(token in combined for token in tokens):
                        raise SDKError('producer material in bootstrap archive')
                    overlap = max(map(len, tokens)) - 1
                    carry = combined[-overlap:] if overlap else b''
                if payload is not None:
                    try:
                        with zipfile.ZipFile(payload) as client:
                            for nested in client.infolist():
                                name = nested.filename.encode()
                                content = client.read(nested)
                                if any(token in name or token in content for token in tokens):
                                    raise SDKError('producer material in bootstrap archive')
                    except (OSError, zipfile.BadZipFile) as exc:
                        raise SDKError('invalid bundled client archive') from exc


def _sanitize_build_info(path, source, prefix, host, forbidden_tokens):
    """Retain package and ABI metadata without producer settings or identities."""
    if not path.is_file():
        raise SDKError('bootstrap package lacks build metadata')
    original = path.read_bytes()
    updated = []
    omitted = {b'CONFIGURE_ENV'}
    relocated = (b'LOCALBASE=', b'REQUIRES=', b'PROVIDES=')
    tokens = tuple(token.encode() if isinstance(token, str) else token
                   for token in forbidden_tokens if token)
    for line in original.splitlines(keepends=True):
        key, separator, _ = line.partition(b'=')
        if not separator or key in omitted or key.endswith(b'_CONFIGURE_ARGS') or key == b'CONFIGURE_ARGS':
            continue
        if key == b'BUILD_HOST':
            line = b'BUILD_HOST=' + str(host['os']).encode() + b' ' + str(host['arch']).encode() + \
                   (b'\n' if line.endswith(b'\n') else b'')
        elif line.startswith(relocated):
            line = relocate_text(line, source.encode(), prefix.encode())
        if any(token in line for token in tokens):
            continue
        updated.append(line)
    _replace_file(path, b''.join(updated))


def relative_path(value):
    path = PurePosixPath(value)
    if not value or path.is_absolute() or '..' in path.parts or '\\' in value:
        raise SDKError('unsafe bootstrap member: ' + value)
    return Path(*path.parts)


def _destination(root, name):
    path = root / relative_path(name)
    if not path.parent.resolve().is_relative_to(root.resolve()):
        raise SDKError('bootstrap member crosses an external link: ' + name)
    return path


def unpack_package(archive_path, root):
    """Read local producer packages. Distribution authentication is separate."""
    with ExitStack() as stack:
        stream = stack.enter_context(open(archive_path, 'rb'))
        archive = stack.enter_context(tarfile.open(fileobj=_package_payload(stream), mode='r|*'))
        metadata, package, prefix, owned = {}, None, None, set()
        for member in archive:
            name = member.name.removeprefix('./')
            relative_path(name)
            if name.startswith('+'):
                limit = MAX_PACKING_LIST if name == '+CONTENTS' else 8 * 1024 * 1024
                if '/' in name or not member.isfile() or member.size > limit:
                    raise SDKError('invalid package metadata member: ' + name)
                content = archive.extractfile(member).read()
                metadata[name] = (content, member.mode & 0o777)
                if name == '+CONTENTS':
                    for line in content.decode().splitlines():
                        if line.startswith('@cwd '):
                            if prefix is not None and prefix != line[5:]:
                                raise SDKError('bootstrap package has multiple prefixes')
                            prefix = line[5:]
                        elif line.startswith('@name '):
                            package = line[6:]
                continue
            if not package or not prefix:
                raise SDKError('package payload precedes its identity')
            destination = _destination(root, name)
            destination.parent.mkdir(parents=True, exist_ok=True)
            if os.path.lexists(destination):
                if member.isdir() and destination.is_dir() and not destination.is_symlink():
                    continue
                inode = destination.lstat().st_ino
                if inode in owned and member.issym() and destination.is_symlink() and \
                        os.readlink(destination) == member.linkname:
                    continue
                if inode in owned and not destination.is_symlink():
                    # pkgsrc has case aliases, for example OpenSSL manual pages.
                    # Accept identical entries in this package on Darwin's usual FS.
                    if member.isfile() and destination.read_bytes() == archive.extractfile(member).read():
                        continue
                    if member.islnk() and os.path.samefile(destination, _destination(root, member.linkname)):
                        continue
                raise SDKError('bootstrap packages overlap: ' + name)
            if member.isdir():
                destination.mkdir(mode=member.mode & 0o777)
            elif member.isfile():
                with destination.open('xb') as output:
                    shutil.copyfileobj(archive.extractfile(member), output)
                destination.chmod(member.mode & 0o777)
            elif member.issym():
                target = Path(member.linkname)
                if target.is_absolute():
                    try:
                        target = root / target.relative_to(prefix)
                    except ValueError as exc:
                        raise SDKError('external bootstrap link: ' + name) from exc
                else:
                    target = destination.parent / target
                if not target.resolve().is_relative_to(root.resolve()):
                    raise SDKError('escaping bootstrap link: ' + name)
                destination.symlink_to(os.path.relpath(target, destination.parent))
            elif member.islnk():
                target = _destination(root, member.linkname)
                if target.is_symlink() or not target.is_file():
                    raise SDKError('bootstrap hardlink target must precede its member')
                # Mutable installed files must not share an inode.
                shutil.copy2(target, destination)
            else:
                raise SDKError('unsupported bootstrap file: ' + name)
            if member.isfile() or member.islnk():
                # Python timestamp caches and build inputs retain package times.
                os.utime(destination, (member.mtime, member.mtime))
            owned.add(destination.lstat().st_ino)
        if not package or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9+_.-]*', package):
            raise SDKError('invalid bootstrap package name')
        if not prefix or not Path(prefix).is_absolute() or prefix == '/':
            raise SDKError('invalid bootstrap source prefix')
        database = root / 'pkgdb' / package
        database.mkdir(parents=True, exist_ok=False)
        for name, (content, mode) in metadata.items():
            if name not in ('+REQUIRED_BY', '+INSTALLED_INFO'):
                (database / name).write_bytes(content)
                (database / name).chmod(mode)
        return package, prefix


def _local_reference(name, relative, prefix, image):
    original = Path(prefix) / relative
    if name == '@loader_path':
        return original.parent
    if name.startswith('@loader_path/'):
        return original.parent / name[len('@loader_path/'):]
    if name == '@executable_path' and image['filetype'] == 2:
        return original.parent
    if name.startswith('@executable_path/') and image['filetype'] == 2:
        return original.parent / name[len('@executable_path/'):]
    if name.startswith('/'):
        return Path(name)
    raise SDKError('unsupported native runtime reference: ' + name)


def _native_fat_archive(path, host):
    """Accept one native FAT slice only when its payload is a plain ar archive."""
    with path.open('rb') as stream:
        before = os.fstat(stream.fileno())
        magic = stream.read(8)
        layout = _FAT_ARCHIVES.get(magic[:4])
        if layout is None:
            return False
        if len(magic) != 8:
            raise SDKError('truncated native static archive FAT header')
        endian, entry_size = layout
        count = struct.unpack_from(endian + 'I', magic, 4)[0]
        table_end = 8 + count * entry_size
        if count != 1 or table_end > before.st_size:
            raise SDKError('runtime packaging requires one valid native static archive slice')
        entry = stream.read(entry_size)
        if len(entry) != entry_size:
            raise SDKError('truncated native static archive slice table')
        if entry_size == 20:
            cpu, subtype, offset, extent, alignment = struct.unpack(endian + '5I', entry)
        else:
            cpu, subtype, offset, extent, alignment, reserved = struct.unpack(endian + 'IIQQII', entry)
            if reserved != 0:
                raise SDKError('invalid native static archive slice table')
        expected = {'arm64': (0x100000c, 0), 'aarch64': (0x100000c, 0),
                    'x86_64': (0x1000007, 3), 'amd64': (0x1000007, 3)}.get(host.get('cpu'))
        if host.get('os') != 'Darwin' or expected is None or (cpu, subtype) != expected:
            raise SDKError('static archive FAT slice does not match the native host')
        if (alignment > 31 or offset < table_end or offset % (1 << alignment) != 0 or
                extent < 8 or offset > before.st_size or extent > before.st_size - offset or
                offset + extent != before.st_size):
            raise SDKError('invalid native static archive FAT slice bounds')
        stream.seek(offset)
        archive_magic = stream.read(8)
        if archive_magic != b'!<arch>\n':
            return False
        after = os.fstat(stream.fileno())
        identity = lambda stat_result: (stat_result.st_dev, stat_result.st_ino,
                                        stat_result.st_size, stat_result.st_mtime_ns,
                                        stat_result.st_ctime_ns)
        if identity(before) != identity(after):
            raise SDKError('native static archive changed during inspection')
        return True


def _relocate_cmake_sonames(exports, identities):
    """Keep CMake's generated import properties consistent with the packaged dylibs."""
    property_line = re.compile(
        rb'(?m)^([ \t]*IMPORTED_SONAME(?:_[A-Za-z0-9_.+-]+)?[ \t]+")([^"\r\n]+)"')
    for path in exports:
        original = path.read_bytes()
        updated = property_line.sub(
            lambda match: match[1] + identities.get(match[2], match[2]) + b'"', original)
        if updated != original:
            _replace_file(path, updated)


def make_relative(root, prefix, host, install_name_tool, codesign, *, dependency_root=None,
                  dependency_files=None, verified_rpaths=None, files=None):
    """Rewrite native load commands before release signing, never on a client."""
    changed = []
    cmake_exports = []
    identities = {}
    dependency_root = dependency_root or root
    for path in sorted(root.rglob('*') if files is None else files):
        if path.is_symlink() or not path.is_file():
            continue
        with path.open('rb') as stream:
            header = stream.read(16)
            magic = header[:4]
        if magic not in _MACHO:
            if path.suffix == '.cmake':
                cmake_exports.append(path)
            continue
        if magic in _FAT_ARCHIVES and _native_fat_archive(path, host):
            continue  # Static archives have no runtime load commands to relocate.
        if magic == b'\xcf\xfa\xed\xfe' and len(header) == 16 and struct.unpack_from('<I', header, 12)[0] == 1:
            continue  # Installed development objects have no runtime load commands.
        relative = path.relative_to(root)
        image = read_macho_runtime(path, host)
        options = []
        for load in image['loads']:
            name = load['name']
            if name.startswith(_SYSTEM):
                continue
            if name.startswith('@rpath/'):
                candidates = set()
                for rpath in image['rpaths']:
                    reference = _local_reference(rpath, relative, prefix, image) / name[len('@rpath/'):]
                    normalized = Path(os.path.normpath(reference))
                    if not reference.is_relative_to(prefix) or not normalized.is_relative_to(prefix):
                        continue
                    for directory in (root, dependency_root):
                        provider = directory / reference.relative_to(prefix)
                        if provider.is_file():
                            if provider.resolve() != (directory / normalized.relative_to(prefix)).resolve():
                                raise SDKError('runtime RPATH traverses a directory link: ' + str(relative))
                            candidates.add(normalized)
                            break
                if len(candidates) != 1:
                    raise SDKError('ambiguous or missing runtime RPATH: ' + str(relative))
                dependency = candidates.pop()
            else:
                dependency = _local_reference(name, relative, prefix, image)
            dependency = Path(os.path.normpath(dependency))
            if not dependency.is_relative_to(prefix):
                raise SDKError('external native library: ' + name)
            target = root / dependency.relative_to(prefix)
            provider = target if target.is_file() else dependency_root / dependency.relative_to(prefix)
            if provider != target and dependency_files is not None and dependency.relative_to(prefix).as_posix() not in dependency_files:
                raise SDKError('native library lacks a declared package dependency: ' + name)
            if not provider.is_file() or not provider.resolve().is_relative_to(
                    root.resolve() if provider == target else dependency_root.resolve()):
                raise SDKError('bootstrap lacks native library: ' + name)
            if verified_rpaths is not None and name.startswith('@rpath/'):
                verified_rpaths.setdefault(name, set()).add(dependency.relative_to(prefix).as_posix())
            new = '@loader_path/' + os.path.relpath(target, path.parent)
            if new != name:
                options += ['-change', name, new]
        if image['install_name']:
            # Linkers copy this ID into new consumers. A loader-relative ID
            # would then resolve against that consumer (for example bin/),
            # rather than the provider directory supplied by its link RPATH.
            original_id = image['install_name']
            if original_id == relative.name:
                # Some loadable modules use their own filename as LC_ID_DYLIB.
                # Check the same owned alias as for absolute install names.
                basename = original_id
            elif original_id.startswith('@rpath/'):
                basename = original_id[len('@rpath/'):]
                if '/' in basename or basename in ('.', '..'):
                    raise SDKError('native library install ID is not a local basename: ' + str(relative))
            else:
                identifier = Path(original_id)
                if (not identifier.is_absolute() or '..' in identifier.parts or
                        not identifier.is_relative_to(prefix)):
                    raise SDKError('native library install ID escapes its producer prefix: ' + str(relative))
                if identifier.parent != Path(prefix) / relative.parent:
                    raise SDKError('native library install ID differs from its directory: ' + str(relative))
                basename = identifier.name
            alias = path.parent / basename
            if (not alias.is_file() or not alias.resolve().is_relative_to(root.resolve()) or
                    not alias.samefile(path)):
                raise SDKError('native library install ID has no owned binding: ' + str(relative))
            # Keep a declared stable alias such as libfoo.1.dylib instead of
            # exposing the versioned implementation filename to new clients.
            install_name = '@rpath/' + basename
            library = relative.parent / basename
            identities[os.fsencode(Path(prefix) / library)] = os.fsencode(install_name)
            identities[b'${_IMPORT_PREFIX}/' + os.fsencode(library)] = os.fsencode(install_name)
            if image['install_name'] != install_name:
                options += ['-id', install_name]
        relocated_rpaths = []
        for rpath in image['rpaths']:
            if rpath.startswith(_SYSTEM):
                relocated_rpaths.append(rpath)
                continue
            reference = _local_reference(rpath, relative, prefix, image)
            local = Path(os.path.normpath(reference))
            if not reference.is_relative_to(prefix) or not local.is_relative_to(prefix):
                raise SDKError('external native RPATH: ' + rpath)
            anchor = root / reference.relative_to(prefix)
            if not anchor.resolve().is_relative_to(root.resolve()):
                raise SDKError('escaping native RPATH: ' + rpath)
            if rpath.startswith('/'):
                rpath = '@loader_path/' + os.path.relpath(anchor.resolve(), path.parent.resolve())
            relocated_rpaths.append(rpath)
        originals = image['rpaths']
        if relocated_rpaths != originals:
            ordered = list(dict.fromkeys(relocated_rpaths))
            if len(ordered) < len(relocated_rpaths):
                # install_name_tool rejects replacing a path with an existing one.
                # Restore the original search precedence after removing equivalent entries.
                remove = [arg for entry in dict.fromkeys(originals) for arg in ('-delete_rpath', entry)]
                subprocess.run([str(install_name_tool), *remove, str(path)], check=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                for entry in ordered:
                    options += ['-add_rpath', entry]
            else:
                for before, after in zip(originals, relocated_rpaths):
                    if before != after:
                        options += ['-rpath', before, after]
        if options:
            subprocess.run([str(install_name_tool), *options, str(path)], check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            # macOS requires a valid code directory after load-command edits.
            # This ad-hoc signature is separate from the EmberBSD release seal.
            subprocess.run([str(codesign), '--force', '--sign', '-', str(path)], check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            changed.append(relative.as_posix())
        result = read_macho_runtime(path, host) if options else image
        if any(not load['name'].startswith(('@loader_path/', *_SYSTEM)) for load in result['loads']):
            raise SDKError('native library remains outside the runtime: ' + str(relative))
    if identities:
        _relocate_cmake_sonames(cmake_exports, identities)
    return changed


def relocate_build_info(path, old, new):
    """Update installed lookup fields; retain compiler flags as build provenance."""
    if not path.is_file():
        return
    before = path.read_bytes()
    content = b''.join(relocate_text(line, old, new)
        if line.startswith((b'LOCALBASE=', b'REQUIRES=', b'PROVIDES=')) else line
        for line in before.splitlines(keepends=True))
    if content != before:
        _replace_file(path, content)


def refresh_checksums(root, packages, *, database=None, selected=None):
    """Keep pkg_tools ownership and installed MD5 records after relocation."""
    database = root / 'pkgdb' if database is None else Path(database)
    for name in packages:
        path = database / name / '+CONTENTS'
        lines, previous, ignored = [], None, False
        original = path.read_text()
        for line in original.splitlines():
            if line == '@ignore':
                ignored = True
            elif line and not line.startswith('@'):
                previous = None if ignored or (selected is not None and line not in selected) else _destination(root, line)
                ignored = False
            elif line.startswith('@comment MD5:') and previous is not None:
                if previous.is_symlink():
                    # pkg_create uses the literal link value for SYMLINK records.
                    raise SDKError('unexpected MD5 record for symlink: ' + str(previous))
                with previous.open('rb') as stream:
                    line = '@comment MD5:' + hashlib.file_digest(stream, 'md5').hexdigest()
            elif line.startswith('@comment Symlink:') and previous is not None:
                line = '@comment Symlink:' + os.readlink(previous)
            lines.append(line)
        updated = '\n'.join(lines) + '\n'
        if updated != original:
            _replace_file(path, updated.encode())


def _replace_file(path, content, *, mode=None):
    if mode is None:
        mode = stat.S_IMODE(path.stat().st_mode)
    descriptor, temporary = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'wb') as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _prefix_pattern(prefix):
    return prefix_pattern((os.fsencode(prefix),))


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


def relocate_text(content, old, new):
    """Replace path tokens. Overlapping prefixes cannot be retried unambiguously."""
    if b'\0' in content:
        raise SDKError('bootstrap text contains a NUL byte')
    if new.startswith(old + b'/'):
        raise SDKError('SDK destination must not be inside its producer prefix')
    token = _prefix_pattern(old)
    if new != old and token.search(new):
        raise SDKError('SDK destination must not repeat its producer prefix')
    # A repeated pass must not discover the old token across either edge of
    # the replacement, for example /opt/sdk -> /opt with a /sdk/... suffix.
    if new != old:
        boundaries = [index for index, byte in enumerate(old) if byte == ord('/') and index]
        if new in old or any(new.endswith(old[:index]) or
               re.match(re.escape(old[index:]) + rb'(?=$|[^A-Za-z0-9_.-])', new)
               for index in boundaries):
            raise SDKError('SDK destination overlaps its producer prefix')
    content = token.sub(lambda _: new, content)
    return content


def package_paths(root, packages, *, database=None, include_roots=None):
    """Return exact owned payload paths, excluding ignored packing-list entries."""
    database = root / 'pkgdb' if database is None else Path(database)
    paths = {}
    for package in packages:
        ignored = False
        for line in (database / package / '+CONTENTS').read_text().splitlines():
            if line == '@ignore':
                ignored = True
            elif line and not line.startswith('@'):
                if ignored:
                    ignored = False
                    continue
                if include_roots is not None and line.partition('/')[0] not in include_roots:
                    continue
                path = _destination(root, line)
                if not os.path.lexists(path):
                    raise SDKError('bootstrap package member is missing: ' + line)
                paths[path.relative_to(root).as_posix()] = path
    return [paths[name] for name in sorted(paths)]


def bundle_paths(root, packages):
    """Include every exact package spelling, even on a case-insensitive stage."""
    paths = {path.relative_to(root).as_posix(): path for path in root.rglob('*')}
    for path in package_paths(root, packages):
        while path != root:
            paths[path.relative_to(root).as_posix()] = path
            path = path.parent
    return [paths[name] for name in sorted(paths)]


def write_archive(root, output, packages, *, forbidden_tokens=()):
    """Serialize package names rather than the staging filesystem's case folding."""
    paths = [root, *bundle_paths(root, packages)]
    with Path(output).open('xb') as stream:
        with tarfile.open(fileobj=stream, mode='w:gz', compresslevel=6,
                          dereference=False) as archive:
            for path in paths:
                relative = path.relative_to(root)
                name = 'ember-sdk' if path == root else 'ember-sdk/' + relative.as_posix()
                member = archive.gettarinfo(str(path), arcname=name)
                member.uid = member.gid = 0
                member.uname = member.gname = ''
                if member.isreg() or member.islnk():
                    # Case aliases must not become self-hardlinks on the consumer FS.
                    member.type, member.linkname = tarfile.REGTYPE, ''
                    member.size = path.stat().st_size
                    with path.open('rb') as payload:
                        archive.addfile(member, payload)
                else:
                    archive.addfile(member)
    try:
        _check_archive_tokens(output, forbidden_tokens)
    except Exception:
        Path(output).unlink(missing_ok=True)
        raise


def text_references(root, prefix, packages):
    result = []
    for path in bundle_paths(root, packages):
        if (not path.is_file() or path.is_symlink() or path.stat().st_size > 8 * 1024 * 1024 or
                path.name in ('+BUILD_INFO', '+BUILD_VERSION') or path == root / MANIFEST):
            continue
        content = path.read_bytes()
        if prefix.encode() not in content or b'\0' in content:
            continue
        try:
            content.decode('utf-8')
        except UnicodeError:
            continue
        result.append(path.relative_to(root).as_posix())
    return result


def run_install_hooks(root, database, name):
    """Run qualified package configuration after its files have been relocated.

    The producer must check that both phases work after extraction and may be
    repeated. Host POSIX utilities are installation services, not build tools.
    """
    root, database = Path(root), Path(database)
    metadata = database / name
    script = metadata / '+INSTALL'
    if not script.exists():
        return
    environment = {'PATH': str(root / 'bin') + ':' + str(root / 'sbin') + ':/usr/bin:/bin:/usr/sbin:/sbin',
                   'LC_ALL': 'C', 'PKG_PREFIX': str(root), 'PKG_DBDIR': str(database),
                   'PKG_REFCOUNT_DBDIR': str(database.parent / (database.name + '.refcount')),
                   'PKG_REGISTER_SHELLS': 'NO', 'PKG_METADATA_DIR': str(metadata)}
    for stage in ('PRE-INSTALL', 'POST-INSTALL'):
        result = subprocess.run([str(script), name, stage], cwd=metadata,
                                env=environment, capture_output=True)
        if result.returncode:
            raise SDKError('package configuration failed: ' + name + ': ' +
                           result.stderr[-4096:].decode('utf-8', 'replace'))


def refresh_bytecode(root, packages, changed_sources, *, database=None, only_changed=False,
                     bytecode_root=None, indexed_paths=None):
    """Refresh owned caches using this interpreter's checked cache format.

    Bootstrap validates all caches; package relocation limits the operation to
    caches of its declared, owned sources, including interrupted text edits.
    """
    import importlib.util
    import py_compile

    changed = set()
    owned = set(package_paths(root, packages, database=database) if indexed_paths is None
                else indexed_paths)
    for path in sorted(owned):
        if path.suffix != '.pyc' or path.is_symlink():
            continue
        try:
            source = Path(importlib.util.source_from_cache(str(path)))
        except ValueError as exc:
            raise SDKError('unsupported bootstrap bytecode path: ' + str(path)) from exc
        if only_changed and (source not in changed_sources or source not in owned):
            continue
        _destination(root, source.relative_to(root).as_posix())
        if not source.is_file() or source.is_symlink():
            raise SDKError('bootstrap bytecode lacks its source: ' + str(path))
        optimization = path.stem.rsplit('.opt-', 1)[1] if '.opt-' in path.stem else ''
        if optimization not in ('', '1', '2') or Path(importlib.util.cache_from_source(
                str(source), optimization=optimization)) != path:
            raise SDKError('bootstrap bytecode targets a different Python: ' + str(path))
        with path.open('rb') as cache:
            header = cache.read(16)
        flags = int.from_bytes(header[4:8], 'little')
        mode = py_compile.PycInvalidationMode.TIMESTAMP
        valid = len(header) == 16 and header[:4] == importlib.util.MAGIC_NUMBER
        if flags in (1, 3):
            mode = (py_compile.PycInvalidationMode.CHECKED_HASH if flags == 3 else
                    py_compile.PycInvalidationMode.UNCHECKED_HASH)
            valid = valid and header[8:16] == importlib.util.source_hash(source.read_bytes())
        elif flags == 0:
            info = source.stat()
            valid = valid and header[8:16] == struct.pack('<II',
                int(info.st_mtime) & 0xffffffff, info.st_size & 0xffffffff)
        else:
            valid = False
        if source in changed_sources or not valid:
            display = None if bytecode_root is None else str(Path(bytecode_root) / source.relative_to(root))
            py_compile.compile(str(source), cfile=str(path), dfile=display, doraise=True,
                               optimize=int(optimization or '0'), invalidation_mode=mode)
            changed.add(path.relative_to(root).as_posix())
    return changed


def register_packages(root):
    """Rebuild the installed file index and the reverse dependencies."""
    command = [str(root / 'sbin/pkg_admin'), '-K', str(root / 'pkgdb')]
    env = {'PATH': os.pathsep.join(str(root / p) for p in ('bin', 'sbin')), 'LC_ALL': 'C'}
    for action in ('rebuild', 'rebuild-tree'):
        result = subprocess.run(command + [action], env=env, capture_output=True)
        if result.returncode:
            raise SDKError('cannot register bootstrap packages: ' + result.stderr.decode('utf-8', 'replace'))


def check_copy(root, forbidden_prefixes, *, jobs=None):
    """Check all payload bytes once at the copy or qualification boundary."""
    found = scan_prefix_paths(root, forbidden_prefixes, jobs=jobs)
    if found:
        raise SDKError('previous SDK prefix in ' + str(len(found)) + ' files:\n' + '\n'.join(found))


def _live_text(root, packages):
    """Pick up added packages and the records created by install hooks."""
    from .package_relocation import declaration
    files = set()
    for package in packages:
        directory = root / 'pkgdb' / package
        contents = directory / '+CONTENTS'
        files.add(contents.relative_to(root).as_posix())
        selected = declaration(contents.read_text().splitlines())
        if selected:
            files.update(selected[1])
        for path in directory.glob('+*'):
            if path.name in ('+BUILD_INFO', '+BUILD_VERSION', '+COMMENT', '+DESC'):
                continue
            if path.is_symlink() or not path.is_file():
                raise SDKError('unsafe installed package metadata: ' + path.name)
            files.add(path.relative_to(root).as_posix())
    return files


def configure_package_trust(root, previous=None):
    """Give native pkg_info the SDK release root through its default configuration."""
    from .client_bundle import release_root

    directory = root / 'etc'
    config = directory / 'pkg_install.conf'
    anchor = directory / 'emberbsd-release-root.pem'
    for path in (directory, config, anchor):
        if path.is_symlink() or (path != directory and path.exists() and not path.is_file()):
            raise SDKError('unsafe SDK package trust path: ' + str(path))
    directory.mkdir(exist_ok=True)
    key = b'CERTIFICATE_ANCHOR_PKGS='
    setting = key + os.fsencode(anchor)
    original = config.read_bytes() if config.exists() else b''
    lines = original.splitlines(keepends=True)
    settings = [i for i, line in enumerate(lines) if line.startswith(key)]
    if len(settings) > 1:
        raise SDKError('multiple CERTIFICATE_ANCHOR_PKGS entries in ' + str(config))
    if settings:
        index = settings[0]
        current = lines[index].rstrip(b'\r\n')
        old = key + os.fsencode(Path(previous or root) / 'etc' / anchor.name)
        if current not in (setting, old):
            return 'owner'  # Preserve an explicit package trust policy.
        lines[index] = setting + lines[index][len(current):]
    else:
        if original and not original.endswith(b'\n'):
            lines.append(b'\n')
        lines.append(setting + b'\n')

    certificate = release_root()
    if anchor.exists():
        if anchor.read_bytes() != certificate:
            raise SDKError('SDK package trust root differs: ' + str(anchor))
    else:
        _replace_file(anchor, certificate, mode=0o644)
    updated = b''.join(lines)
    if updated != original:
        _replace_file(config, updated, mode=None if config.exists() else 0o644)
    return 'sdk'


def _bind(root, metadata):
    """Bind the same manifest for installation and for every subsequent move."""
    previous, here = metadata['prefix'], str(root)
    fresh = not metadata.get('initialized')
    if previous != _TOKEN.decode() and (not Path(previous).is_absolute() or
            previous == '/' or '..' in Path(previous).parts or str(Path(previous)) != previous):
        raise SDKError('unsafe previous SDK prefix')
    old, new = os.fsencode(previous), os.fsencode(here)
    relocate_text(b'', old, new)
    files = set(metadata['text_files'])
    packages = metadata['packages']
    if not fresh:
        live = _packages(root)
        if not live:
            raise SDKError('empty SDK package selection')
        if set(live) != set(packages):
            # Drop deleted package entries. A surviving payload must still
            # belong to the installed selection before we modify it.
            owned = {path.relative_to(root).as_posix() for path in package_paths(root, live)}
            files.intersection_update(owned)
        if previous != _TOKEN.decode():
            files.update(_live_text(root, live))
        packages = live
    if previous != here:
        _move_counters(root, previous, here)
    # Counter records refer to the owning package by absolute path. Install
    # hooks can create and remove them after the manifest was written.
    files = {name for name in files if not name.startswith(_COUNTERS)}
    counters = set()
    for parent in _COUNTERS:
        directory = _destination(root, parent + here.lstrip('/'))
        if directory.is_symlink():
            raise SDKError('unsafe SDK reference counter directory')
        for path in directory.rglob('*'):
            if not path.is_dir() or path.is_symlink():
                counters.add(path.relative_to(root).as_posix())
    changed = set()
    for name in sorted(files | counters):
        path = _destination(root, name)
        if path.is_symlink() or not path.is_file():
            raise SDKError('bootstrap text file changed type: ' + name)
        content = path.read_bytes()
        updated = relocate_text(content, old, new)
        if updated != content:
            _replace_file(path, updated)
        # Include files already replaced by a previous interrupted attempt.
        changed.add(name)
    for name in packages:
        relocate_build_info(root / 'pkgdb' / name / '+BUILD_INFO', old, new)
    sources = {root / name for name in changed if name.endswith('.py')}
    if fresh or sources:
        changed.update(refresh_bytecode(root, packages, sources, only_changed=not fresh,
                                        bytecode_root='.'))
    refresh_checksums(root, packages, selected=None if fresh else changed)
    if fresh:
        from .package_relocation import complete_bootstrap
        for name in packages:
            run_install_hooks(root, root / 'pkgdb', name)
            complete_bootstrap(root, root / 'pkgdb', name)
    metadata['package_trust'] = configure_package_trust(root, previous)
    register_packages(root)
    metadata.update(prefix=here, initialized=True, text_files=sorted(files), packages=packages)
    write_json(root / MANIFEST, metadata, exclusive=False)
    return metadata


def prepare(root, archives, crypto, *, trust, host, repository, install_name_tool, codesign, https_ca,
            client_pyz=None, client_sha256=None):
    """Assemble a fresh bundle; keep whole packages and one package database."""
    _pattern(repository, _SLUG, 'repository id')
    # Verify and consume the same private copies throughout all three passes.
    # Copying before verification also rejects a source changed during copying.
    root = Path(root)
    root.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.bootstrap-inputs-', dir=root.parent) as temporary:
        copies = []
        for index, archive in enumerate(archives):
            copy = Path(temporary) / str(index)
            shutil.copyfile(archive, copy)
            crypto.verify_package(copy, trust)
            copies.append(copy)
        return _prepare_verified(root, copies, crypto, host=host, repository=repository,
                                 install_name_tool=install_name_tool, codesign=codesign, https_ca=https_ca,
                                 client_pyz=client_pyz, client_sha256=client_sha256)


def _install_client(root, client_pyz=None, client_sha256=None):
    from .client_bundle import package_client
    (root / 'share/emberbsd').mkdir(parents=True, exist_ok=True)
    client = root / 'share/emberbsd/ember-sdk.pyz'
    client.unlink(missing_ok=True)
    if (client_pyz is None) != (client_sha256 is None):
        raise SDKError('select both a client archive and its SHA256')
    if client_pyz is None:
        package_client(client, bootstrap=True)
        with client.open('rb') as stream:
            client_sha256 = hashlib.file_digest(stream, 'sha256').hexdigest()
    else:
        client_pyz = Path(client_pyz)
        if not re.fullmatch(r'[0-9a-f]{64}', client_sha256):
            raise SDKError('invalid client archive SHA256')
        shutil.copyfile(client_pyz, client)
        with client.open('rb') as source:
            if hashlib.file_digest(source, 'sha256').hexdigest() != client_sha256:
                client.unlink(missing_ok=True)
                raise SDKError('client archive SHA256 mismatch')
    launcher = root / 'bin/ember-sdk'
    launcher.unlink(missing_ok=True)
    launcher.write_text('#!/bin/sh\nset -eu\nroot=$(CDPATH= cd -- "${0%/*}/.." && pwd -P)\n'
                        'exec "$root/bin/python3.15" -I -B "$root/share/emberbsd/ember-sdk.pyz" "$@"\n')
    launcher.chmod(0o755)
    return client_sha256


def _prepare_verified(root, archives, crypto, *, host, repository, install_name_tool, codesign, https_ca,
                      client_pyz=None, client_sha256=None):
    from .binary_release import _matches
    from .package_install import inspect_install_paths
    from . import package_relocation
    root.mkdir(parents=True, exist_ok=False)
    packages, source_prefixes, forbidden_tokens = [], set(), set()
    prefix = package_relocation.ARCHIVE_PREFIX
    for archive in archives:
        package, source = unpack_package(archive, root)
        packages.append(package)
        source_prefixes.add(source)
        if inspect_install_paths(archive, {'prefix': source, 'pkgdb': source + '/pkgdb'}) is None:
            raise SDKError('bootstrap package requires a portable declaration: ' + package)
        database = root / 'pkgdb' / package
        contents = database / '+CONTENTS'
        build_info = database / '+BUILD_INFO'
        forbidden_tokens.update(_producer_tokens(contents.read_bytes(), build_info.read_bytes()))
        lines = contents.read_text().splitlines()
        independent = lines.count(package_relocation.INDEPENDENT)
        markers = lines.count(package_relocation.MARKER)
        selected = package_relocation.declaration(lines)
        if independent + markers != 1 or (markers and (selected is None or selected[0] != source)):
            raise SDKError('bootstrap package requires one matching portable declaration: ' + package)
        if any((database / member).exists() for member in ('+INSTALL', '+DEINSTALL')) and package_relocation.HOOKS not in lines:
            raise SDKError('bootstrap package has undeclared hooks: ' + package)
        if selected:
            package_relocation.relocate_declared_text(root, selected[1], source, prefix)
        _sanitize_build_info(database / '+BUILD_INFO', source, prefix, host, forbidden_tokens)
        if package_relocation.HOOKS in lines:
            for member in ('+INSTALL', '+DEINSTALL'):
                hook = database / member
                if hook.is_symlink():
                    raise SDKError('bootstrap hook is not a regular file')
                if hook.exists():
                    if not hook.is_file() or hook.stat().st_size > 8 * 1024 * 1024:
                        raise SDKError('invalid bootstrap hook')
                    _replace_file(hook, relocate_text(hook.read_bytes(), source.encode(), prefix.encode()))
        for index, line in enumerate(lines):
            if line.startswith('@cwd '):
                if line != '@cwd ' + source:
                    raise SDKError('bootstrap package has an external cwd: ' + package)
                lines[index] = '@cwd ' + prefix
            elif line.startswith(package_relocation.SOURCE):
                lines[index] = package_relocation.SOURCE + prefix
        _replace_file(contents, ('\n'.join(lines) + '\n').encode())
    if not packages:
        raise SDKError('bootstrap needs at least one package')
    forbidden_tokens.update(value.encode() for value in source_prefixes if value != prefix)
    for name in packages:
        for line in (root / 'pkgdb' / name / '+CONTENTS').read_text().splitlines():
            if line.startswith('@pkgdep ') and not any(_matches(crypto, line[8:], item) for item in packages):
                raise SDKError('bootstrap lacks package dependency: ' + line[8:])
    for member in ('bin/python3.15', 'bin/openssl', 'sbin/pkg_add', 'sbin/pkg_admin', 'sbin/pkg_info'):
        if not (root / member).is_file():
            raise SDKError('bootstrap lacks ' + member)
    make_relative(root, prefix, {'os': host['os'], 'cpu': host['arch']}, install_name_tool, codesign)
    refresh_checksums(root, packages)
    text_files = text_references(root, prefix, packages)
    client_sha256 = _install_client(root, client_pyz, client_sha256)
    metadata = dict(schema='emberbsd.bootstrap.v1', prefix=prefix, initialized=False, host=host, repository=repository,
                    https_ca=https_ca, packages=packages, text_files=text_files,
                    client_sha256=client_sha256, _producer_tokens=sorted(token.decode('utf-8', 'replace')
                                                                         for token in forbidden_tokens))
    public_metadata = {key: value for key, value in metadata.items() if not key.startswith('_')}
    write_json(root / MANIFEST, public_metadata)
    return metadata
