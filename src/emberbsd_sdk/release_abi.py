# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Compare new NetBSD package objects with the supported system libraries."""

from dataclasses import dataclass
from pathlib import Path
import struct

from .elf import _dynamic_strings, _elf_dynamic_tags, _elf_file_offset, _elf_layout
from .errors import SDKError
from .paths import open_regular, verify_stable
from .requires import in_target, resolve_target

_RELEASES = {'11.1': 1101000000, '11.2': 1102000000}
_MAX_SYMBOLS = 1_000_000
_MAX_VERSIONS = 32768
_NETBSD_IDENT = struct.pack('<III', 7, 4, 1) + b'NetBSD\0\0'


def netbsd_version(data, start, end):
    """Read NT_NETBSD_IDENT from a PT_NOTE segment."""
    while start + 12 <= end:
        name_size, value_size = struct.unpack_from('<II', data, start)
        following = start + 12 + (name_size + 3 & ~3) + (value_size + 3 & ~3)
        if following > end:
            break
        if data[start:start + len(_NETBSD_IDENT)] == _NETBSD_IDENT:
            return struct.unpack_from('<I', data, start + len(_NETBSD_IDENT))[0]
        start = following
    return None


@dataclass
class Linkage:
    needed: tuple
    imports: set
    exports: set
    soname: str | None
    executable: bool
    version: int | None


def _symbol_count(tags, read, bits, label):
    # Use the loadable hash tables. Stripping section headers is valid.
    if 4 in tags:  # DT_HASH: one chain entry for each dynamic symbol
        count = struct.unpack('<II', read(tags[4][0], 8))[1]
        if not 0 < count <= _MAX_SYMBOLS:
            raise SDKError(f'invalid ELF symbol count: {label}')
        return count
    if 0x6ffffef5 not in tags:
        raise SDKError(f'missing ELF dynamic hash table: {label}')
    address = tags[0x6ffffef5][0]  # DT_GNU_HASH
    buckets, first, bloom, _ = struct.unpack('<IIII', read(address, 16))
    if not buckets or not bloom or max(buckets, first, bloom) > _MAX_SYMBOLS:
        raise SDKError(f'invalid ELF GNU hash header: {label}')
    address += 16 + bloom * (bits // 8)
    last = max(item[0] for item in struct.iter_unpack('<I', read(address, buckets * 4)))
    if not last:
        return first
    if last < first:
        raise SDKError(f'invalid ELF GNU hash bucket: {label}')
    address += 4 * (buckets + last - first)
    for i in range(last, _MAX_SYMBOLS):
        if read(address, 4)[0] & 1:
            return i + 1
        address += 4
    raise SDKError(f'unterminated ELF GNU hash chain: {label}')


def _versions(tags, read, string, label):
    """Map object-local version indexes to (provider SONAME, version name)."""
    names = {}
    for table, counter, definition in ((0x6ffffffc, 0x6ffffffd, True),
                                       (0x6ffffffe, 0x6fffffff, False)):
        if table not in tags and counter not in tags:
            continue
        count = tags.get(counter, [0])[0]
        if table not in tags or not 0 < count <= _MAX_VERSIONS:
            raise SDKError(f'invalid ELF symbol version table: {label}')
        addr = tags[table][0]
        for index in range(count):
            if definition:
                _, _, number, _, _, aux, step = struct.unpack('<HHHHIII', read(addr, 20))
                offset, _ = struct.unpack('<II', read(addr + aux, 8))
                names[number] = (None, string(offset))
            else:
                _, entries, file, aux, step = struct.unpack('<HHIII', read(addr, 16))
                if not entries or entries + len(names) > _MAX_VERSIONS:
                    raise SDKError(f'invalid ELF version requirement count: {label}')
                provider = string(file)
                cursor = addr + aux
                for j in range(entries):
                    _, _, number, offset, advance = struct.unpack('<IHHII', read(cursor, 16))
                    if number in names or (not advance and j + 1 < entries):
                        raise SDKError(f'invalid ELF version requirement: {label}')
                    names[number] = (provider, string(offset))
                    cursor += advance
            if not step and index + 1 < count:
                raise SDKError(f'truncated ELF symbol version table: {label}')
            addr += step
    return names


def linkage(handle, size, label, machine, *, provider=False):
    """Read dynamic imports or exports. Never run a package or use host libraries."""
    segments = []
    header, read_at, loads, dynamic, _, _ = _elf_layout(
        handle, size, label, machine, segments=segments)
    if not dynamic:
        return None
    bits = header['class']
    tags = _elf_dynamic_tags(read_at, dynamic, label, bits=bits)
    for tag in (4, 6, 11, 0x6ffffef5, 0x6ffffff0, 0x6ffffffc, 0x6ffffffd, 0x6ffffffe, 0x6fffffff):
        if len(tags.get(tag, ())) > 1:
            raise SDKError(f'duplicate ELF linkage tag {tag}: {label}')
    string = _dynamic_strings(read_at, loads, tags, label, bits)
    needed = tuple(string(offset) for offset in tags.get(1, ()))
    soname = string(tags[14][0]) if 14 in tags else None
    executable = header['type'] == 2 or any(kind == 3 for kind, _, _ in segments)
    version = None
    if provider:
        for kind, offset, length in segments:
            if kind == 4 and length <= 65536:
                version = netbsd_version(read_at(offset, length), 0, length)
                if version is not None:
                    break

    def read(address, length):
        return read_at(_elf_file_offset(loads, address, length, label, 'symbols', bits=bits), length)

    stride = 24 if bits == 64 else 16
    if 6 not in tags or tags.get(11) != [stride]:
        raise SDKError(f'invalid ELF dynamic symbol table: {label}')
    count = _symbol_count(tags, read, bits, label)
    symbols = read(tags[6][0], count * stride)
    versions = _versions(tags, read, string, label)
    indexes = read(tags[0x6ffffff0][0], count * 2) if 0x6ffffff0 in tags else None
    imports, exports = set(), set()
    for i in range(1, count):
        if bits == 64:
            name, info, other, section = struct.unpack_from('<IBBH', symbols, i * stride)
        else:
            name, info, other, section = struct.unpack_from('<I8xBBH', symbols, i * stride)
        binding = info >> 4
        if not name or binding not in (1, 2, 10) or (other & 3) in (1, 2):
            continue
        if provider != bool(section) or (not provider and binding == 2):
            continue  # Undefined weak symbols may remain unresolved.
        index = struct.unpack_from('<H', indexes, i * 2)[0] if indexes else 1
        number = index & 0x7fff
        if not number:
            continue  # VER_NDX_LOCAL
        if number > 1 and number not in versions:
            raise SDKError(f'unknown ELF symbol version index: {label}')
        owner, suffix = versions.get(number, (None, None)) if number > 1 else (None, None)
        symbol = string(name)
        if provider:
            if not index & 0x8000:
                exports.add(symbol)
            if suffix:
                exports.add(symbol + '@' + suffix)
        else:
            imports.add((owner, symbol + '@' + suffix if suffix else symbol))
    return Linkage(needed, imports, exports, soname, executable, version)


def reference_roots(repo):
    """These are local inputs. They never become package catalog fields."""
    if 'abi_roots' not in repo:
        return {}
    platform = repo.get('target') or repo.get('host') or {}
    roots = repo['abi_roots']
    if (platform.get('os', 'NetBSD') != 'NetBSD' or platform.get('abi') != 'netbsd-11'
            or not isinstance(roots, dict) or roots.keys() != _RELEASES.keys()
            or any(not isinstance(p, str) or not Path(p).is_absolute() for p in roots.values())):
        raise SDKError('netbsd-11 abi_roots requires absolute directories for 11.1 and 11.2')
    return roots


class _Base:
    """Read only libraries in the package's system dependency closure."""

    def __init__(self, root, version, machine):
        self.version = version
        self.machine = machine
        self.root = Path(root).resolve(strict=True)
        self.cache = {}
        self.required = set()
        libc = self.library('libc.so.12')
        if libc is None or libc.version != _RELEASES[version]:
            raise SDKError(f'expected NetBSD {version} identification in libc.so.12: {root}')

    def require(self, path):
        if path not in self.required:
            if not in_target(self.root, path):
                raise SDKError(f'NetBSD {self.version} lacks required file {path}')
            self.required.add(path)

    def library(self, name):
        if '/' in name or name in ('', '.', '..'):
            raise SDKError(f'invalid NetBSD library name: {name!r}')
        if name not in self.cache:
            path = (resolve_target(self.root, '/lib/' + name)
                    or resolve_target(self.root, '/usr/lib/' + name))
            item = None
            if path:
                handle, before = open_regular(path)
                with handle:
                    item = linkage(handle, before.st_size, str(path), self.machine, provider=True)
                verify_stable(path, before)
                if item is None or item.soname != name:
                    raise SDKError(f'invalid NetBSD {self.version} provider for {name}: {path}')
            self.cache[name] = item
        return self.cache[name]

    def closure(self, needed):
        result, pending = {}, list(needed)
        while pending:
            name = pending.pop()
            if name in result:
                continue
            item = self.library(name)
            if not item:
                raise SDKError(f'NetBSD {self.version} lacks library {name}')
            result[name] = item.exports
            pending.extend(item.needed)
        return result


class PackageABI:
    """One reference cache per repository. Check only new package payloads."""

    def __init__(self, roots, machine):
        self.roots, self.machine, self._bases = roots, machine, None

    def bases(self):
        if self._bases is None:
            if not self.roots:
                raise SDKError('netbsd-11 publication requires abi_roots for 11.1 and 11.2')
            self._bases = tuple(_Base(self.roots[v], v, self.machine) for v in _RELEASES)
        return self._bases

    def system_link(self, path):
        """A base library can have a link into the package prefix."""
        if not self.roots:
            return False
        for base in self.bases():
            target = resolve_target(base.root, path)
            if not target or not any(resolve_target(base.root, directory + Path(path).name) == target
                                     for directory in ('/lib/', '/usr/lib/')):
                return False
        return True

    def check(self, record, objects, *, providers=()):
        try:
            self._check(record, objects, providers)
        except (OSError, RuntimeError) as exc:
            raise SDKError(f'cannot read NetBSD reference libraries: {exc}') from exc

    def _check(self, record, objects, providers):
        # Use the same minor-version and symlink rules as target installation.
        requires = record.get('REQUIRES', ())
        for path in requires:
            if path.startswith(('/lib/', '/usr/lib/')):
                for base in self.bases():
                    base.require(path)
        if not objects:
            return
        # Do not resolve Ports libraries against an unrelated host or sysroot.
        # The package graph checks the package-prefix requirements separately.
        external = {Path(p).name for key in ('PROVIDES', 'REQUIRES') for p in record.get(key, ())
                    if not p.startswith(('/lib/', '/usr/lib/'))}
        external.update(obj.soname for _, obj in objects if obj.soname)
        # pkgsrc can omit REQUIRES for plugins. Use exact library names
        # from this consumer's runtime closure, never another selected root.
        packaged = {Path(p).name for p in providers if not p.startswith(('/lib/', '/usr/lib/'))}
        for member, obj in objects:
            if not obj.needed and not obj.imports:
                continue
            system = set()
            for soname in obj.needed:
                if any(p == soname or p.startswith(soname + '.') for p in external):
                    continue
                if soname in packaged and not any(base.library(soname) for base in self.bases()):
                    continue
                system.add(soname)
            if not system and not obj.imports:
                continue
            # A dlopen module can bind directly to the process's libc even
            # when it has no DT_NEEDED for libc. Check these imports too.
            base_names = system if obj.executable else system | {'libc.so.12'}
            complete = obj.executable and system == set(obj.needed)
            try:
                views = [(base.version, base.closure(base_names)) for base in self.bases()]
            except SDKError as exc:
                raise SDKError(f'{member}: {exc}') from exc
            for owner, symbol in obj.imports:
                if owner and owner not in base_names:
                    continue
                # Plugins can import symbols from their loader. With mixed
                # providers, attribute only imports known to a base library.
                available = [
                    symbol in exports[owner] if owner else
                    any(symbol in names for names in exports.values())
                    for _, exports in views]
                if not any(available) and not owner and not complete:
                    continue
                for (version, _), present in zip(views, available):
                    if not present:
                        source = owner or ', '.join(sorted(base_names))
                        raise SDKError(f'{member}: NetBSD {version} lacks symbol {symbol} ({source})')
