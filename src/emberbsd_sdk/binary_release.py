# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Compose signed package repositories from existing Ports graphs and archives."""

from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
import gzip
import hashlib
import io
import os
from pathlib import Path
import posixpath
import re
import shutil
import stat
import struct
import sys
import tarfile
import tempfile

from .binary_catalog import (CATALOG_SCHEMA, EXACT_PREFIX_FIELD, MAX_PACKING_LIST, REUSE_FIELD, load_release_catalogs, node_root,
                             parse_catalog, parse_exact_prefix, parse_summary, runtime_projection, scalar)
from .elf import MAX_HEADERS, parse_elf_header
from .cpu_capacity import resolve_jobs
from .errors import SDKError
from .jsonio import json_bytes, read_json
from .package_selection import _package_sets, _parse_root, _read_roots
from .package_withdrawals import (extend_withdrawals, matches as _matches, newer_package,
                                  parse_withdrawals)
from .paths import open_regular, regular_file, verify_stable
from .publication import publish_directory_noreplace
from .release_abi import PackageABI, linkage, netbsd_version, reference_roots
from .release_catalog import (_object, _pattern, _SHA256, _SLUG, file_reference, local_artifact,
                              parse_release)
from .release_cli import seal_release
from .release_signing import read_bytes, write_new

from .client_config import _arch

_MACHINES = {'aarch64': 183, 'x86_64': 62, 'i386': 3, 'earmv7hf': 40, 'riscv64': 243, 'riscv32': 243}
_NETBSD_OSABI = (0, 2)  # SYSV, as in NetBSD amd64 binaries, and ELFOSABI_NETBSD
# lld and GNU ld set this byte for GNU section and symbol kinds, such as a
# SHF_GNU_RETAIN section, also in a NetBSD link.
_GNU_OSABI = 3
_NETBSD_LOADERS = (b'/libexec/ld.elf_so', b'/usr/libexec/ld.elf_so')
_MACHO = {b'\xcf\xfa\xed\xfe', b'\xce\xfa\xed\xfe', b'\xfe\xed\xfa\xcf', b'\xfe\xed\xfa\xce'}

# QEMU installs these ELF files in its data directory for guest loaders.
# Take the sizes and SHA256 digests from pc-bios in the QEMU release tarball.
# For Alpha, the Ports recipe replaces palcode-clipper with the NetBSD
# palcode-clipper-qemu-5.2.0nb8 distfile. Check both distfiles against distinfo.
_QEMU_COMMON_FIRMWARE = {
    'share/qemu/openbios-ppc':
        (673104, '032884eab588cd8d45903ed7be718f7a23fecaa4fc45c2dbf18c1220f13218ef'),
    'share/qemu/openbios-sparc32':
        (382048, 'bf6e231eeea72b17f97055a20de1195005cf79cbd6c118b7ca89287b4a77fd1f'),
    'share/qemu/openbios-sparc64':
        (1593408, '0f9a2ef7db57d9c4ece8e94fdc1a35c7e127288034001f149192c4c9a0cef23f'),
    'share/qemu/palcode-clipper':
        (159808, '9884528c6ea1e4794a892cdaa22956b935ff7db78314e17c5fb88a15791252b4'),
    'share/qemu/u-boot.e500':
        (421720, 'f0250e391566bca7b5e643c43b761ab9629a0b82427792a772e80c8b97836425'),
}
_GUEST_FIRMWARE = {
    ('emulators/qemu', 'qemu-11.1.4'): {
        **_QEMU_COMMON_FIRMWARE,
        'share/qemu/hppa-firmware.img':
            (633992, '04f20553e93b723cdfc252ca098c50ed4d950920d0e26b4ae50fadee26b1a98d'),
        'share/qemu/hppa-firmware64.img':
            (666392, 'ae9ddea11aad5c059625fd52e123f5d285b62b92ef7b810087bb467b3786e4a1'),
        'share/qemu/s390-ccw.img':
            (104216, '9c2fcdee7d89d7804f5711c20af352aeb17bb5bdb67618bdbecb03666533dfc4'),
    },
    ('emulators/qemu', 'qemu-11.2.0'): {
        **_QEMU_COMMON_FIRMWARE,
        'share/qemu/hexagon_booter_qcs6490_cdsp':
            (285292, 'b1142add36b5a4756d6f6aa4ca5a46a690d056c435406ed6655c0339b2f7ec84'),
        'share/qemu/hexagon_booter_sa8775p_cdsp':
            (281224, 'ef07ff371d0a12263d34e4bcab5a70c96f302df1233299d3fd61f3258842bbc9'),
        'share/qemu/hexagon_booter_sa8797p_nsp0':
            (288904, '8de829d832c7de31461bc7bd48a1b7e4f8e81f64ce8f4e97cf5b418c449a923c'),
        'share/qemu/hexagon_booter_sc8480xp_nsp0':
            (288908, '7cf0d4e0cebdcbcb02017e37a84ad81cd9c2e0aeeb3b0b15dae8268896cdfc44'),
        'share/qemu/hexagon_booter_sm8975_nsp':
            (288900, '48823f1eeb1c217ff5612f650fee27f5d1ceed963a906e2b92ed6b462d25b28c'),
        'share/qemu/hexagon_loadlinux_qcs6490_cdsp':
            (200428, '04f6deae289a28853360dfcc13d933a050901c46d3995dcf5f9c1a48d858f58c'),
        'share/qemu/hexagon_loadlinux_sa8775p_cdsp':
            (200456, 'f0fd876e8eb7e6d9bd2380db9cbdc69020feca48afe3cb2dedc894390c5f0cca'),
        'share/qemu/hexagon_loadlinux_sa8797p_nsp0':
            (208136, '72ed3ce5d28a839290b0077e97c14c785a238e371357515fac34cc140ff14815'),
        'share/qemu/hexagon_loadlinux_sc8480xp_nsp0':
            (208140, '232006aed2b3e07d3ee0da2cc6dfda1f91a1fa1b9167c66ac4a7dd550b8339dc'),
        'share/qemu/hexagon_loadlinux_sm8975_nsp':
            (208132, '75fc84614520c42f55a75ddd3052846c4f2281683614d6842478047a31abb0dd'),
        'share/qemu/hppa-firmware.img':
            (634968, '6cfd9447b0a81a23f7492cccb193f1784f99225be2505e59b386c833218146d1'),
        'share/qemu/hppa-firmware64.img':
            (682880, '0e025fbeae6f0b7481556cad010ea8f4a349f0848acc58b43c8f78f178dfd555'),
        'share/qemu/s390-ccw.img':
            (112408, '501969ce16467ceb759577e3c92abea329723ef4a7a09682860188ba74863fe3'),
    },
    # The PowerVR driver loads these ELF32 MIPS images into the GPU.
    # Take the sizes and SHA256 digests from the recipe distfiles.
    ('sysutils/powervr-firmware', 'powervr-firmware-1.1.6976702'): {
        'libdata/firmware/powervr/rogue_22.102.54.38_v1.fw':
            (118784, 'b571cdd90312c20fe87f14aae43484f7279859921ae3abe58e935412040c7f98'),
        'libdata/firmware/powervr/rogue_36.56.104.183_v1.fw':
            (131072, '1db1c399c17401d1f79d46c880db81c724d748c784d4639433b076aba2f9c0d2'),
    },
    # The nouveau driver loads these GSP images into the GPU: the FMC is an
    # ELF32 file and the GSP-RM is a RISC-V ELF64 file. Take the sizes and
    # SHA256 digests from the recipe distfiles.
    ('sysutils/nvidia-gsp-firmware', 'nvidia-gsp-firmware-570.144'): {
        'libdata/firmware/nouveaukms/nvidia/gb202/gsp/bootloader-570.144.bin':
            (200812, 'd40b48e431d1707dc77af3605db358ed7a32ebfc2830eb74de2eddb4d3025071'),
        'libdata/firmware/nouveaukms/nvidia/gb202/gsp/fmc-570.144.bin':
            (199820, 'cb59a35c1d4bd1274d7267fd10243c29f843ff41c851b9cbd59f5af2ddd7fece'),
        'libdata/firmware/nouveaukms/nvidia/gb202/gsp/gsp-570.144.bin':
            (63571696, 'a8c3ebeed280323aedb51c061f321e73379cce7a9ae643a33dd03915df027f7f'),
    },
}


def _guest_firmware(package):
    """Return the pinned guest firmware of a (PKGPATH, PKGNAME) pair.

    A PKGREVISION rebuilds the same release files, so it keeps the same pins.
    """
    if not package:
        return {}
    pkgpath, pkgname = package
    return _GUEST_FIRMWARE.get((pkgpath, re.sub(r'nb[0-9]+$', '', pkgname)), {})


def _artifact(repository, identity, path, kind, *, size=0, depends=(), licenses=('2-clause-bsd',)):
    return dict(id=identity, path=path, kind=kind, host=repository['host'], target=repository['target'],
                size=0, sha256='0' * 64, unpacked_size=size, depends=list(depends), licenses=list(licenses))


class _PayloadReader:
    def __init__(self, stream, remaining):
        self.stream, self.remaining = stream, remaining

    def read(self, size=-1):
        size = self.remaining if size < 0 else min(size, self.remaining)
        data = self.stream.read(size)
        self.remaining -= len(data)
        return data


def _package_payload(stream):
    """Locate TAR bytes inside pkg_tools' BSD ar X.509 wrapper, without extraction.

    This parses the container only. The caller authenticates signed inputs with
    pkg_admin before treating their contents as a reusable producer package.
    """
    if stream.read(8) != b'!<arch>\n':
        stream.seek(0)
        return stream
    for number in range(3):
        header = stream.read(60)
        if len(header) != 60 or header[58:] != b'`\n' or not header[48:58].strip().isdigit():
            raise SDKError('invalid pkg_tools signature container')
        size = int(header[48:58])
        end = stream.tell() + size + size % 2
        name = header[:16].rstrip(b' ')
        if name.startswith(b'#1/'):
            length = name[3:]
            if not length.isdigit() or not 0 < int(length) <= min(size, 4096):
                raise SDKError('invalid BSD ar member name')
            length = int(length)
            name = stream.read(length).rstrip(b'\0')
            size -= length
        if number < 2:
            if name != (b'+PKG_HASH', b'+PKG_SIGNATURE')[number]:
                raise SDKError('expected pkg_tools X.509 signature members')
            stream.seek(end)
        else:
            return _PayloadReader(stream, size)


def local_producer_prefixes(prefixes, inputs):
    """Include the account home when it contains local producer inputs."""
    values = set(map(str, prefixes))
    home = Path.home()
    if home.is_absolute() and home != Path(home.anchor):
        resolved = home.resolve()
        if (resolved != Path(resolved.anchor) and resolved != Path('/usr/pkg') and
                any(Path(path).resolve().is_relative_to(resolved) for path in inputs)):
            values.add(str(home))
    return sorted(values)


def _publication_prefixes(prefixes, *, roots=(), files=(), host_prefix=None):
    """Include actual publisher roots in package inspection."""
    values = set(map(str, prefixes))
    automatic = [Path(root).absolute() for root in roots]
    if host_prefix is not None:
        automatic.append(Path(host_prefix).absolute())
    for path in automatic:
        path = Path(os.path.normpath(str(path)))
        # /usr/pkg is the shared package prefix, not a private producer root.
        if path != Path('/') and path != Path('/usr/pkg'):
            values.add(str(path))
    return local_producer_prefixes(values, [*roots, *files, *([host_prefix] if host_prefix else [])])


def _crypto_host_prefix(crypto):
    """Return an SDK prefix when the publisher exposes one."""
    value = getattr(getattr(crypto, 'prefix', None), 'bundle_root', None)
    try:
        return os.fspath(value) if value is not None else None
    except TypeError:
        return None


def prefix_pattern(prefixes, *, streaming=False):
    # Treat the end of a stream as a boundary only after the final read.
    suffix = rb'(?=[^A-Za-z0-9_.-])' if streaming else rb'(?=$|[^A-Za-z0-9_.-])'
    return re.compile(b'(?:' + b'|'.join(map(re.escape, prefixes)) + b')' + suffix)


def _producer_paths(prefixes):
    values = set()
    for value in prefixes:
        path = Path(value)
        if not path.is_absolute() or path == Path('/') or '..' in path.parts:
            raise SDKError('forbidden prefix must be a non-root absolute path')
        values.update((os.fsencode(path), os.fsencode(path.resolve())))
    if not values:
        return None, 0
    # A sibling directory can start with the same characters.
    return prefix_pattern(sorted(values), streaming=True), max(map(len, values))


def _contains_member_path(stream, initial, pattern, overlap, capture=None):
    if pattern is None and capture is None:
        return False
    if capture is not None:
        capture.write(initial)
    tail = initial
    while True:
        chunk = stream.read(1024 * 1024)
        data = tail + chunk
        if capture is not None:
            capture.write(chunk)
        if pattern and pattern.search(data):
            return True
        if not chunk:
            return bool(pattern and pattern.search(tail + b'\0'))
        tail = data[-overlap:]


class _ProducerPathScanner:
    """Scan file-tree entries and streamed package members with one matcher."""

    def __init__(self, prefixes):
        self.pattern, self.overlap = _producer_paths(prefixes)

    def text(self, data):
        return bool(self.pattern and self.pattern.search(data + b'\0'))

    def stream(self, source, initial=b'', *, capture=None):
        return _contains_member_path(source, initial, self.pattern, self.overlap, capture)


def scan_prefix_paths(root, forbidden_prefixes, *, jobs=None):
    """Return every relative file or symlink path containing a forbidden prefix.

    Regular files are opened without following links and scanned in bounded
    chunks. Symlink text is checked separately; the tree walk scans real targets
    through their own in-root directory entries.
    """
    root = Path(root)
    try:
        root = root.resolve(strict=True)
        if not root.is_dir():
            raise SDKError(f'expected a directory: {root}')
    except OSError as exc:
        raise SDKError(f'cannot inspect scan root {root}: {exc}') from exc
    scanner = _ProducerPathScanner(forbidden_prefixes)
    if scanner.pattern is None:
        return []
    workers = resolve_jobs(jobs)

    def on_walk_error(error):
        raise SDKError(f'cannot inspect scan tree: {error}') from error

    def walk():
        # Path.walk lists directory symlinks as files unless asked to follow them.
        for directory, _, files in root.walk(on_error=on_walk_error):
            for name in files:
                yield directory / name

    def check(path):
        relative = path.relative_to(root).as_posix()
        try:
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                target = os.fsencode(os.readlink(path))
                return relative if scanner.text(target) else None
            if not stat.S_ISREG(mode):
                return None
            stream, before = open_regular(path)
            with stream:
                matched = scanner.stream(stream)
            verify_stable(path, before)
        except OSError as exc:
            raise SDKError(f'cannot read {relative}: {exc}') from exc
        return relative if matched else None

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = pool.map(check, walk(), buffersize=workers * 4)
        return sorted(name for name in results if name is not None)


def _require_exact_prefix(lines, prefix, hooks):
    """Check one packing list, read as pkg_install reads it, for this prefix.

    Every cwd command must be the canonical line for the prefix, so no other
    spelling of @cwd can move the installation. Installation commands are
    allowed and are listed in hooks.
    """
    from . import package_relocation as relocation
    cwd = []
    for line in lines:
        parsed = relocation.plist_command(line)
        if parsed is None:
            continue
        command, argument = parsed
        if command == 'comment' and argument.startswith('emberbsd-'):
            raise SDKError('exact-prefix package must not declare relocation')
        if command in relocation.CWD_COMMANDS:
            cwd.append(line)
        elif command in ('exec', 'unexec'):
            hooks.append('@' + command + ' ' + argument[:80])
    if not cwd or any(line != '@cwd ' + prefix for line in cwd):
        raise SDKError('package is not built for the exact prefix ' + prefix)


def _require_exact_build_info(data, prefix, abi):
    """Exactly one LOCALBASE for the prefix and one OS_VERSION for the host label."""
    from .package_install import native_abi
    fields = data.decode('utf-8').split('\n')
    if [line[len('LOCALBASE='):] for line in fields if line.startswith('LOCALBASE=')] != [prefix]:
        raise SDKError('package build info needs one LOCALBASE equal to the exact prefix ' + prefix)
    versions = [line[len('OS_VERSION='):] for line in fields if line.startswith('OS_VERSION=')]
    if len(versions) != 1 or native_abi(versions[0]) != abi:
        raise SDKError('package build info OS_VERSION does not give the host ABI ' + abi)


def _never_loaded(name, header):
    """Say whether a host package file is only linker input or test data.

    A linker reads a relocatable object file, as it reads a member of a static
    archive. A kernel module is also relocatable, so only object file names
    qualify. Go keeps programs for other systems in testdata directories below
    its src directory. Python installers carry Windows .exe launchers.
    """
    parts = name.split('/')
    if '..' in parts:
        return False
    if 'src' in parts and 'testdata' in parts[parts.index('src') + 1:-1]:
        return True
    if header.startswith(b'MZ') and name.endswith('.exe'):
        return True
    if not name.endswith(('.o', '.syso')):
        return False
    if header.startswith(b'\x7fELF') and len(header) >= 18:
        order = {1: 'little', 2: 'big'}.get(header[5])
        return order is not None and int.from_bytes(header[16:18], order) == 1  # ET_REL
    if header[:4] in _MACHO and len(header) >= 16:
        order = 'little' if header[3] == 0xfe else 'big'
        return int.from_bytes(header[12:16], order) == 1  # MH_OBJECT
    return False


def _netbsd_gnu_elf(data):
    """Say why an ELF file with the GNU OS/ABI byte is not a NetBSD file.

    Return None for a NetBSD file. The byte does not tell the system then.
    The file must have the NetBSD identification note, which the startup
    objects add to each program and shared library. A program interpreter
    must be the NetBSD ld.elf_so.
    """
    wide = data[4] == 2
    offset = struct.unpack_from('<Q' if wide else '<I', data, 32 if wide else 28)[0]
    size, count = struct.unpack_from('<HH', data, 54 if wide else 42)
    if not count or count > MAX_HEADERS or size < (56 if wide else 32) or offset + size * count > len(data):
        return 'no complete program header table'
    identified, interpreters = False, 0
    for start in range(offset, offset + size * count, size):
        kind = struct.unpack_from('<I', data, start)[0]
        if kind not in (3, 4):  # PT_INTERP, PT_NOTE
            continue
        begin = struct.unpack_from('<Q' if wide else '<I', data, start + (8 if wide else 4))[0]
        length = struct.unpack_from('<Q' if wide else '<I', data, start + (32 if wide else 16))[0]
        if begin + length > len(data):
            return 'a segment is outside the file'
        if kind == 3:
            interpreters += 1
            if interpreters > 1 or length > 64 or bytes(data[begin:begin + length]).rstrip(b'\0') not in _NETBSD_LOADERS:
                return 'the program interpreter is not the NetBSD ld.elf_so'
        elif netbsd_version(data, begin, begin + length) is not None:
            identified = True
    return None if identified else 'no NetBSD identification note'


def _repository_abi(repo):
    roots = reference_roots(repo)
    platform = repo['host'] or repo['target']
    if platform.get('os', 'NetBSD') == 'NetBSD' and platform['abi'] == 'netbsd-11':
        return PackageABI(roots, _MACHINES.get(_arch(platform['arch'])))
    return None


def inspect_package(path, target, *, require_native_relocation=False, forbidden_prefixes=(),
                    exact_prefix=None, host=None, hooks=None, package=None, abi=None, providers=()):
    """Inspect producer tar payloads without extracting or executing them.

    Header checks catch foreign dynamic payloads. They do not replace the recipe's
    target linkage/ABI checks or inspect objects nested in static archives.
    For a target package, package is the checked (PKGPATH, PKGNAME) pair.
    Known guest firmware must be plain data files with the exact release bytes.

    A native package normally declares prefix independence or text relocation.
    With exact_prefix it must instead be built for that prefix and for the
    host ABI, and carry no relocation declaration. The first 64 bytes of each
    regular file must be a valid header of the host: an ELF file needs the host
    CPU, class, byte order and a SYSV or NetBSD OS/ABI byte. A file with the GNU
    byte is read whole and needs the NetBSD note. Mach-O and PE files
    are refused. Object files, Go test data and Windows .exe files are not
    checked, and no other member may link to them. Static archives are not opened. Installation
    commands and scripts are appended to hooks, if it is a list.
    """
    platform = target or (host if exact_prefix is not None or abi else None)
    objects, requirements = [], {'REQUIRES': [], 'PROVIDES': []}
    require_native_relocation = require_native_relocation or exact_prefix is not None
    hooks = [] if hooks is None else hooks
    info_seen = False
    unchecked, links = set(), []
    firmware = _guest_firmware(package) if target else {}
    firmware_seen = set()
    prefixes = local_producer_prefixes(forbidden_prefixes, [path])
    scanner = _ProducerPathScanner(prefixes)
    handle, before = open_regular(path)
    payload_size = 0
    contents_seen = False
    try:
        with handle, tarfile.open(fileobj=_package_payload(handle), mode='r|*') as archive:
            for member in archive:
                name = member.name.removeprefix('./')
                if scanner.text(os.fsencode(name + '\0' + member.linkname)):
                    raise SDKError(f'package header contains a producer path: {name}')
                if name == '+CONTENTS':
                    if contents_seen or not member.isfile() or member.size > MAX_PACKING_LIST:
                        raise SDKError('invalid or duplicate package packing list')
                    contents_seen = True
                if require_native_relocation and name == '+CONTENTS':
                    from . import package_relocation
                    stream = archive.extractfile(member)
                    data = stream.read()
                    if scanner.stream(stream, data):
                        raise SDKError(f'package member contains a producer path: {name}')
                    if exact_prefix is not None:
                        from .package_relocation import packing_lines
                        _require_exact_prefix(packing_lines(data.decode('utf-8')), exact_prefix, hooks)
                        continue
                    lines = data.decode('utf-8').splitlines()
                    independent = lines.count(package_relocation.INDEPENDENT)
                    markers = lines.count(package_relocation.MARKER)
                    declaration = package_relocation.declaration(lines)
                    if independent + markers != 1 or (markers == 1 and declaration is None):
                        raise SDKError('native package requires one qualified relocation declaration')
                    continue
                if member.issym() or member.islnk():
                    links.append((name, posixpath.normpath(
                        posixpath.join(posixpath.dirname(name), member.linkname) if member.issym()
                        else member.linkname.removeprefix('./'))))
                firmware_name = posixpath.normpath(name) if firmware else name
                firmware_entry = firmware.get(firmware_name)
                if firmware_entry is not None:
                    size, digest = firmware_entry
                    if (name != firmware_name or name in firmware_seen or
                            member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE) or
                            member.mode != 0o644 or member.size != size):
                        raise SDKError(f'invalid guest firmware member: {name}')
                    firmware_seen.add(name)
                if not member.isfile():
                    continue
                stream = archive.extractfile(member)
                initial = b''
                if exact_prefix is not None and name in ('+INSTALL', '+DEINSTALL'):
                    hooks.append(name)
                if name == '+BUILD_INFO':
                    if member.size > 1024 * 1024:
                        raise SDKError('package build info exceeds size limit')
                    if exact_prefix is not None and info_seen:
                        raise SDKError('package has more than one build info')
                    info_seen = True
                    initial = stream.read()
                    if exact_prefix is not None:
                        _require_exact_build_info(initial, exact_prefix, host['abi'])
                    fields = initial.decode('utf-8').splitlines()
                    for line in fields:
                        key, separator, value = line.partition('=')
                        if abi and separator and key in requirements:
                            requirements[key].append(value)
                        if (separator and key in ('CONFIGURE_ENV', 'CONFIGURE_ARGS', 'CMAKE_CONFIGURE_ARGS')
                                and value.strip()):
                            raise SDKError(f'public package contains a producer {key}')
                        if (separator and key == 'BUILD_HOST' and
                                not re.fullmatch(r'[A-Za-z0-9_-]+ [A-Za-z0-9_-]+', value)):
                            raise SDKError('public BUILD_HOST must contain only the host OS and architecture')
                        if separator and key in ('NO_BIN_ON_FTP', 'RESTRICTED') and value.strip():
                            raise SDKError(f'package redistribution restriction: {path}: {key}')
                elif not name.startswith('+'):
                    payload_size += member.size
                    if firmware_entry is not None:
                        initial = stream.read()
                        if hashlib.sha256(initial).hexdigest() != digest:
                            raise SDKError(f'guest firmware differs from its release: {name}')
                    elif platform:
                        header = stream.read(64)
                        initial = header
                        if exact_prefix is not None and _never_loaded(name, header):
                            unchecked.add(name)
                        elif header[:4] in _MACHO or header.startswith(b'MZ'):
                            raise SDKError(f'foreign host binary in target package: {name}')
                        elif header.startswith(b'\x7fELF'):
                            machine = _MACHINES.get(_arch(platform['arch']))
                            if machine is None:
                                raise SDKError('binary inspection does not support this architecture yet')
                            parsed = parse_elf_header(header, label=name, machine=machine)
                            if exact_prefix is not None and header[7] not in _NETBSD_OSABI:
                                reason = f'OS/ABI {header[7]}'
                                if header[7] == _GNU_OSABI:
                                    # The note can be far from the start.
                                    initial = bytearray(header)
                                    initial += stream.read()
                                    reason = _netbsd_gnu_elf(initial)
                                if reason:
                                    raise SDKError(f'ELF file is not for SYSV or NetBSD ({reason}): {name}')
                            if abi and parsed['type'] in (2, 3):
                                # Reuse the streaming path scan. Never unpack a member by its name.
                                with tempfile.SpooledTemporaryFile(max_size=8 << 20) as handle:
                                    if scanner.stream(stream, initial, capture=handle):
                                        raise SDKError(f'package member contains a producer path: {name}')
                                    obj = linkage(handle, member.size, name, machine)
                                if obj:
                                    objects.append((name, obj))
                                continue
                if scanner.stream(stream, initial):
                    raise SDKError(f'package member contains a producer path: {name}')
    except (tarfile.TarError, UnicodeError) as exc:
        raise SDKError(f'expected a pkg_tools producer archive: {path}: {exc}') from exc
    for name, destination in links:
        if firmware and (posixpath.normpath(name) in ('share', 'share/qemu') or
                         destination in firmware or
                         (destination.startswith('/') and '/'.join(destination.split('/')[-3:]) in firmware)):
            raise SDKError(f'link aliases guest firmware: {name}')
        if destination in unchecked and name not in unchecked:
            raise SDKError(f'link to a file that is not checked for the host: {name}')
    if require_native_relocation and not contents_seen:
        raise SDKError('native package missing packing list')
    if exact_prefix is not None and not info_seen:
        raise SDKError('package has no build info')
    if abi:
        if exact_prefix is not None:
            missing = _missing_prefix_file(requirements, exact_prefix, providers, abi)
            if missing:
                raise SDKError(f'package runtime file absent from dependency closure: {missing}')
        abi.check(requirements, objects, providers=providers)
    verify_stable(path, before)
    return payload_size


def _newer_than(crypto, name, version):
    base, current = name.rsplit('-', 1)
    return current != version and _matches(crypto, base + '>' + version, name)


def _package_license(record):
    """Represent omitted package metadata without asserting license terms."""
    values = record.get('LICENSE', [])
    if len(values) > 1:
        raise SDKError('pkg_summary has duplicate LICENSE')
    if not values or values[0] == '':
        return 'NOASSERTION'
    if not values[0].strip():
        raise SDKError('pkg_summary has malformed LICENSE')
    return values[0]


def _source_reuse_key(path, name, digest):
    """Bind the Ports producer receipt to this exact unsigned archive in O(1)."""
    root = path.parent.parent
    reverse = root / 'reuse-by-name' / name
    if not reverse.is_file():
        return None
    fields = read_bytes(reverse, limit=160).decode('ascii').split()
    if len(fields) != 2 or not all(re.fullmatch('[0-9a-f]{64}', field) for field in fields):
        raise SDKError('invalid Ports reuse key record')
    key, expected = fields
    if digest is None:
        with path.open('rb') as archive:
            digest = hashlib.file_digest(archive, 'sha256').hexdigest()
    if digest != expected:
        print(f'warning: {name} has a stale Ports reuse digest', file=sys.stderr)
        return None  # A prior build of the same name cannot label new bytes.
    forward = root / 'reuse-keys' / key
    if not forward.is_file() or read_bytes(forward, limit=1024).decode('ascii').split() != [name, digest]:
        print(f'warning: {name} has no matching forward Ports reuse record', file=sys.stderr)
        return None
    return key


def _prepare_repository(crypto, spec, ports_root, sources, trust, previous=None, *, additions=False,
                        checksums=None, forbidden_prefixes=()):
    fields = ('id', 'host', 'target', 'graph', 'packages', 'sets')
    optional = [name for name in ('roots', 'exact_prefix', 'sysroot', 'abi_roots')
                if isinstance(spec, dict) and name in spec]
    _object(spec, (*fields, *optional), 'package repository')
    if 'sysroot' in spec:
        _sysroot_input(spec)
    _pattern(spec['id'], _SLUG, 'repository id')
    # Reuse the release contract for platform shape and role checks.
    role = 'host' if spec['host'] is not None else 'target'
    probe = _artifact(spec, spec['id'], spec['id'] + '/probe', role + '-package')
    parse_release(json_bytes(dict(schema='emberbsd.release.v1', release_id='probe', created_at=1,
                                  sources=sources, artifacts=[probe])))
    abi = _repository_abi(spec)
    if abi:
        forbidden_prefixes = (*forbidden_prefixes, *abi.roots.values())
    exact = None
    if 'exact_prefix' in spec:
        # Only a NetBSD host may publish non-relocatable ELF packages. Other
        # hosts stay with prefix independence or declared text relocation.
        if role != 'host' or spec['host']['os'] != 'NetBSD':
            raise SDKError('exact_prefix applies only to a NetBSD host repository')
        exact = parse_exact_prefix(spec['exact_prefix'])
        if any(Path(exact).is_relative_to(prefix) for prefix in map(Path, forbidden_prefixes)):
            raise SDKError('forbidden producer prefix contains the exact package prefix')
    explicit = spec.get('roots', [])
    if (not isinstance(spec['packages'], dict) or not isinstance(spec['sets'], list) or
            not isinstance(explicit, list) or not all(isinstance(root, str) for root in explicit)):
        raise SDKError('repository requires package paths, selected sets and valid roots')
    try:
        explicit = [_parse_root(root, 'package repository') for root in explicit]
    except ValueError as exc:
        raise SDKError(str(exc)) from exc
    if any(root.endswith('@native') != (role == 'host') for root in explicit):
        raise SDKError('package root has a different repository role')
    graph = read_json(spec['graph'])
    if graph.get('provenance', {}).get('revision') != sources['ports']:
        raise SDKError('graph Ports revision differs from release sources')
    if spec['target'] is not None:
        context, target = graph['context'], spec['target']
        if _arch(context['target']) != _arch(target['arch']) or context['triplet'] != target['triplet']:
            raise SDKError('graph target architecture/triplet differs from repository')
    sets = {}
    available = _package_sets(Path(ports_root))
    for name in spec['sets']:
        if not isinstance(name, str) or name not in available:
            raise SDKError('unknown Ports package set')
        roots = [root for root in _read_roots(available[name])
                 if root.endswith('@native') == (role == 'host')]
        if roots:
            sets[name] = roots
    # Match roots to resolved graph IDs, including native generator contexts.
    by_root = {}
    for node in graph['nodes']:
        if node['id'].startswith(role + ':'):
            by_root.setdefault(node_root(node['id']), []).append(node['id'])
    roots = set(explicit) | {root for group in sets.values() for root in group}
    if not roots:
        raise SDKError('package repository requires at least one selected root')
    selected = []
    for root in sorted(roots):
        candidates = by_root.get(root, [])
        if len(candidates) != 1:
            raise SDKError(f'missing or ambiguous graph root: {root}')
        selected.extend(candidates)
    projection = runtime_projection(graph, selected, role)
    previous = previous or {}
    for item in previous.values():
        if item['record'].get(EXACT_PREFIX_FIELD, [None])[0] != exact:
            raise SDKError('repository exact prefix cannot change: ' + spec['id'])
    # The signed current artifact owns its existing runtime edges. Source
    # edges apply only to a new artifact, not a reused one. Explicit
    # roots remain independent even if another root reaches a reused node.
    def reuses_current(identity, node):
        old = previous.get(node['root'])
        if old is None:
            return False
        same_version = old['name'].rsplit('-', 1)[-1] == node['version']
        if identity not in spec['packages']:
            # Source versions select requested roots and supplied archives.
            # An unchanged dependency keeps its signed version and edges;
            # compose checks its actual DEPENDS and required runtime files.
            return identity not in selected or same_version
        return (additions and same_version and
                Path(spec['packages'][identity]).name == old['name'] + '.tgz')

    pending, nodes = list(selected), {}
    while pending:
        identity = pending.pop()
        if identity in nodes:
            continue
        node = projection[identity]
        nodes[identity] = node
        if reuses_current(identity, node):
            continue
        pending.extend(node['dependencies'])
    nodes = dict(sorted(nodes.items()))
    paths, reused = [], {}
    for identity in nodes:
        old = previous.get(nodes[identity]['root'])
        reuse = reuses_current(identity, nodes[identity])
        if old and not reuse and _newer_than(crypto, old['name'], nodes[identity]['version']):
            raise SDKError('package would downgrade current: ' + nodes[identity]['root'])
        if identity not in spec['packages'] or reuse:
            if not reuse:
                raise SDKError(f'missing runtime binary: {identity}')
            reused[identity] = dict(old, node=nodes[identity], reused=True)
            continue
        path = Path(spec['packages'][identity]).absolute()
        before = regular_file(path)
        if checksums and str(path) in checksums:
            handle, before = open_regular(path)
            with handle:
                digest = hashlib.file_digest(handle, 'sha256').hexdigest()
            verify_stable(path, before)
            if digest != checksums[str(path)]:
                raise SDKError('archive differs from successful Ports result: ' + str(path))
        paths.append((identity, path, before, (checksums or {}).get(str(path))))
    # Batch metadata queries, bounded below the OS argv limit.
    records = []
    for offset in range(0, len(paths), 64):
        records.extend(parse_summary(crypto.run_package('pkg_info',
            ['-X', *(path for _, path, _, _ in paths[offset:offset + 64])])))
    if len(records) != len(paths):
        raise SDKError('pkg_info did not return one record per archive')
    entries = dict(reused)
    ids = {key: (previous[node['root']]['artifact'] if node['root'] in previous else
                 spec['id'] + '-' + hashlib.sha256(key.encode()).hexdigest()[:24])
           for key, node in nodes.items()}
    providers = {}
    if abi and paths:
        graph = _signed_runtime(previous)
        for (key, *_), record in zip(paths, records):
            graph[ids[key]] = (record, [ids[child] for child in nodes[key]['dependencies']])
        providers = _runtime_files(graph)
    keyed = unsigned = signed_inputs = 0
    missing = []
    bases = {item['name'].rsplit('-', 1)[0] for item in reused.values()}
    for (identity, path, before, digest), record in zip(paths, records):
        node = nodes[identity]
        name, pkgpath = scalar(record, 'PKGNAME'), scalar(record, 'PKGPATH')
        if additions and path.name != name + '.tgz':
            raise SDKError('package publisher requires the producer filename PKGNAME.tgz: ' + str(path))
        if (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._+\-]*-[0-9][A-Za-z0-9._+]*', name) or
                name.rsplit('-', 1)[-1] != node['version'] or
                pkgpath != node['root'].removesuffix('@native')):
            raise SDKError(f'archive name/path/version differs from graph: {identity}')
        base = name.rsplit('-', 1)[0]
        if base in bases:
            raise SDKError(f'multiple versions or providers of {base}')
        bases.add(base)
        platform = spec['host'] or spec['target']
        opsys = spec['host']['os'] if role == 'host' else 'NetBSD'
        if scalar(record, 'OPSYS') != opsys or _arch(scalar(record, 'MACHINE_ARCH')) != _arch(platform['arch']):
            raise SDKError(f'archive platform differs from repository: {identity}')
        size_text = scalar(record, 'SIZE_PKG')
        if not re.fullmatch('[0-9]+', size_text):
            raise SDKError('invalid package unpacked size')
        size = int(size_text)
        with path.open('rb') as stream:
            signed = stream.read(8) == b'!<arch>\n'
        if signed:
            crypto.verify_package(path, trust)
        hooks = []
        try:
            payload_size = inspect_package(path, spec['target'], require_native_relocation=role == 'host',
                                           forbidden_prefixes=forbidden_prefixes, exact_prefix=exact,
                                           host=spec['host'], hooks=hooks, package=(pkgpath, name), abi=abi,
                                           providers=providers.get(ids[identity], ()))
        except SDKError as exc:
            root = node['root'].removesuffix('@native')
            raise SDKError(f'{root} {name}: {exc}') from exc
        if hooks:
            # The signature makes the publisher accountable for these commands.
            # They run as the installing user, often root, when pkg_add adds the package.
            print(f'warning: {name} runs installation hooks: ' + '; '.join(hooks), file=sys.stderr)
        if payload_size > size:
            raise SDKError('package payload exceeds its declared unpacked size')
        verify_stable(path, before)
        old = previous.get(node['root'])
        key = None
        if role == 'target':
            if signed:
                signed_inputs += 1
            else:
                unsigned += 1
                key = _source_reuse_key(path, name, digest)
                if key:
                    keyed += 1
                elif len(missing) < 3:
                    missing.append(name)
        entries[identity] = dict(node=node, path=path, before=before, record=record, name=name, size=size, signed=signed,
                                 reuse_key=key,
                                 license=_package_license(record),
                                 artifact=ids[identity])
    if unsigned or signed_inputs:
        message = (f"{spec['id']}: Ports reuse keys for {keyed}/{unsigned} new unsigned packages, "
                   f"{signed_inputs} signed inputs")
        if missing:
            message += '. Check reuse-by-name and reuse-keys for ' + ', '.join(missing)
        if additions and missing:
            raise SDKError(message + '. Use cross-bulk.sh build and keep both indexes next to All')
        print(message, file=sys.stderr)
    # Reused archives keep their authenticated runtime edges. A current source
    # profile cannot redefine the dependencies of an unchanged binary. compose
    # checks new archives and affected consumers against the merged inventory.
    return spec, sets, entries


def _signed_runtime(entries):
    return {item['artifact']: (item['record'], item['release_artifact']['depends'])
            for item in entries.values()}


def _runtime_files(graph):
    """Resolve only the files reachable through each package's runtime edges."""
    provided = {key: set(record.get('PROVIDES', ())) for key, (record, _) in graph.items()}
    while True:
        changed = False
        for key, (_, children) in graph.items():
            before = len(provided[key])
            for child in children:
                provided[key].update(provided[child])
            changed |= len(provided[key]) != before
        if not changed:
            return provided


def _missing_prefix_file(record, prefix, providers, abi):
    for path in record.get('REQUIRES', ()):
        if path.startswith(prefix + '/') and path not in providers:
            if not abi or not abi.system_link(path):
                return path
    return None


def _check_runtime(crypto, entries, role, changed_archives, affected, *, abi=None):
    errors = runtime_issues(crypto, entries, role, changed_archives, affected, abi=abi)
    if errors:
        raise SDKError(next(iter(errors.values())))


def runtime_issues(crypto, entries, role, changed_archives, affected, *, abi=None):
    """Check affected consumers against fixed producer edges, using pkg_tools versions."""
    if not changed_archives and not affected:
        return {}
    match_cache = {}
    errors = {}
    for identity, item in entries.items():
        # Package patterns only see the names on this consumer's direct edges.
        dependencies = item['node']['dependencies']
        if identity not in changed_archives and changed_archives.isdisjoint(dependencies):
            continue
        providers = [entries[child]['name'] for child in dependencies]
        for pattern in item['record'].get('DEPENDS', []):
            count = 0
            for provider in providers:
                key = (pattern, provider)
                if key not in match_cache:
                    match_cache[key] = _matches(crypto, pattern, provider)
                count += match_cache[key]
            if count != 1:
                errors.setdefault(identity, f'archive dependency absent or ambiguous in resolved runtime graph: {identity}: {pattern}')
    if role == 'target' or any(EXACT_PREFIX_FIELD in item['record'] for item in entries.values()):
        provided = _runtime_files({key: (item['record'], item['node']['dependencies'])
                                   for key, item in entries.items()})
        for key, item in entries.items():
            if key not in affected:
                continue
            prefix = item['record'].get(EXACT_PREFIX_FIELD, ['/usr/pkg'])[0]
            missing = _missing_prefix_file(item['record'], prefix, provided[key],
                                           abi if role == 'host' else None)
            if missing:
                errors.setdefault(key, f'package runtime file absent from dependency closure: {key}: {missing}')
    return errors


def _snapshot(crypto, directory, trust):
    """Read authenticated metadata only; old package payloads are never opened."""
    directory = Path(directory)
    release, catalogs = load_catalogs(crypto, directory / 'release.p7m', directory, trust, ())
    artifacts = {item['id']: item for item in release['artifacts']}
    indexes = {}
    for item in release['artifacts']:
        if item['kind'] != 'package-index':
            continue
        data = read_bytes(local_artifact(directory, item['path']))
        if len(data) != item['size'] or hashlib.sha256(data).hexdigest() != item['sha256']:
            raise SDKError('current index differs from signed inventory: ' + item['path'])
        indexes[item['path']] = data
    repositories = {}
    for catalog in catalogs:
        summary = artifacts[catalog['summary']]
        with gzip.GzipFile(fileobj=io.BytesIO(indexes[summary['path']])) as stream:
            records = parse_summary(stream.read(16 * 1024 * 1024 + 1))
        by_name = {scalar(record, 'PKGNAME'): record for record in records}
        if len(by_name) != len(records) or set(by_name) != {p['pkgname'] for p in catalog['packages']}:
            raise SDKError('current summary and catalog packages differ')
        entries = {}
        for package in catalog['packages']:
            record, item = by_name[package['pkgname']], artifacts[package['artifact']]
            if (scalar(record, 'PKGPATH') != package['root'].removesuffix('@native') or
                    scalar(record, 'FILE_NAME') != Path(item['path']).name or
                    scalar(record, 'FILE_SIZE') != str(item['size'])):
                raise SDKError('current package summary differs from inventory: ' + package['pkgname'])
            entries[package['root']] = dict(name=package['pkgname'], record=record,
                artifact=item['id'], release_artifact=item, size=item['unpacked_size'],
                license=_package_license(record))
        repositories[catalog['repository']] = dict(catalog=catalog, entries=entries,
                                                   host=summary['host'], target=summary['target'])
    return release, repositories, indexes


def _summary_bytes(records):
    return ''.join(''.join(key + '=' + value + '\n' for key, values in record.items()
                           for value in values) + '\n' for record in records).encode('utf-8')


def _withdrawn_artifacts(indexes):
    """Read signed withdrawal records carried in a repository package index."""
    withdrawn = {}
    for path, data in indexes.items():
        if not path.endswith('/withdrawals.json'):
            continue
        for identity, digest in parse_withdrawals(data):
            withdrawn.setdefault(identity, set()).add(digest)
    return withdrawn


def _reject_withdrawn_bytes(path, identity, withdrawn):
    denied = withdrawn.get(identity)
    if denied and file_reference(path)['sha256'] in denied:
        raise SDKError(f'withdrawn package bytes cannot be republished: {identity}')


def _sysroot_input(repo):
    if repo.get('host') is not None or not repo.get('target'):
        raise SDKError('only a target repository can replace a sysroot')
    value = repo['sysroot']
    _object(value, ('directory', 'manifest_sha256'), 'sysroot transfer')
    _pattern(value['manifest_sha256'], _SHA256, 'sysroot manifest SHA256')
    if not isinstance(value['directory'], str) or not Path(value['directory']).is_absolute():
        raise SDKError('sysroot transfer requires an absolute directory')
    return value['directory']


def _stage_sysroot(repo, artifacts, scratch, signed_paths, sources, entries):
    """Check the final transfer and the signed runtime with the client overlay rules."""
    # Package installation also uses the archive reader in this module.
    from . import package_runtime, sysroot_package, sysroot_transfer
    from .targets import TARGETS

    directory = _sysroot_input(repo)
    pin = repo['sysroot']['manifest_sha256']
    platform = repo['target']
    matches = [item for item in artifacts.values()
               if item['kind'] == 'sysroot' and item['target'] == platform]
    if len(matches) != 1 or matches[0]['depends']:
        raise SDKError('expected one self-contained current sysroot for ' + repo['id'])
    old = matches[0]
    target = next((name for name, definition in TARGETS.items()
                   if all(platform[key] == definition[key] for key in ('arch', 'triplet'))), None)
    if target is None or platform['runtime'] != 'libc++':
        raise SDKError('expected a supported libc++ sysroot target')
    required = {'lang/' + component + suffix for component in ('libcxx', 'libcxxabi', 'libunwind')
                for suffix in ('', '-devel')}
    archives = dict(signed_paths)
    # A package can keep its signed bytes when only the OS changes. Require
    # the exact current archive for the comparison, without signing it again.
    reused = {item['node']['root']: (repo['packages'][key], item['release_artifact'])
              for key, item in entries.items() if item.get('reused') and key in repo['packages']
              and item['node']['root'] in required | {'lang/compiler-rt'}}
    missing = required - archives.keys() - reused.keys()
    if missing:
        raise SDKError('missing matching sysroot runtime packages: ' + ', '.join(sorted(missing)))
    relative = f'sysroots/{target}/emberbsd-sysroot-{target}-{pin}.tar'
    path = scratch / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    packed = sysroot_package.package(directory, path, target=target, manifest_sha256=pin)
    size = packed['unpacked_size']
    with sysroot_package.open_bundle(path, target=target, max_bytes=size) as (bundle, digest, manifest):
        if digest != pin or manifest['version'] != 2 or manifest['unpacked_bytes'] != size:
            raise SDKError('packed sysroot differs from the selected LLVM transfer')
        if any(manifest['provenance']['sources'][k] != sources[k] for k in ('os', 'ports')):
            raise SDKError('sysroot OS or Ports revision differs from release sources')
        version = manifest['runtime']['manifest']['llvm_version']
        with tempfile.TemporaryDirectory(dir=scratch) as work:
            for root, (source, artifact) in reused.items():
                copy = Path(work) / Path(artifact['path']).name
                regular_file(source)
                shutil.copyfile(source, copy)
                if file_reference(copy) != {k: artifact[k] for k in ('size', 'sha256')}:
                    raise SDKError('runtime package differs from signed current: ' + root)
                archives[root] = copy
            tree = Path(work) / 'tree'
            sysroot_transfer.import_sysroot(bundle, tree, target=target, manifest_sha256=pin, max_bytes=size)
            config = dict(target=platform, sysroot=str(tree), prefix='/usr/pkg', pkgdb='/usr/pkg/pkgdb')
            overlay = package_runtime.selected(config, staged=(tree, manifest))
            for root in sorted(required | (archives.keys() & {'lang/compiler-rt'})):
                name = Path(archives[root]).stem
                expected = root.split('/')[1] + '-' + version
                if not re.fullmatch(re.escape(expected) + r'(?:nb[0-9]+)?', name):
                    raise SDKError('expected matching sysroot package ' + expected)
                overlay.recheck(dict(pkgname=name, action='install'), archives[root])
                if root in required and not overlay.written[name]:
                    raise SDKError(name + ': package supplies no sysroot runtime files')
    artifacts[old['id']] = _artifact(repo, old['id'], relative, 'sysroot', size=size, licenses=old['licenses'])


def _record_withdrawals(crypto, previous, repositories, indexes, prepared, withdrawals):
    """Record exact withdrawals without changing other catalog selections."""
    artifacts = {a['id']: a for a in previous['artifacts']} if previous else {}
    selected = {item['artifact']: item for repo in repositories.values() for item in repo['entries'].values()}
    changes = {item['artifact']: item for _, _, entries in prepared
               for item in entries.values() if not item.get('reused')}
    grouped = {}
    denied = _withdrawn_artifacts(indexes)
    for key, digest in withdrawals.items():
        old = artifacts.get(key)
        if (not old or old['kind'] not in ('host-package', 'target-package') or
                old['sha256'] != digest or digest in denied.get(key, ())):
            raise SDKError('expected an exact current package for withdrawal: ' + key)
        repository = old['path'].split('/')[0]
        repo = repositories.get(repository)
        if not repo or (repo['host'], repo['target']) != (old['host'], old['target']):
            raise SDKError('unknown package repository for withdrawal: ' + key)
        if key in selected or key in changes:
            item = changes.get(key)
            current = repo['entries'].get(item['node']['root']) if item else None
            if (not current or current['artifact'] != key or
                    not newer_package(crypto, current['name'], item['name'])):
                raise SDKError('expected a newer replacement for the current package: ' + key)
        grouped.setdefault(repository, set()).add((key, digest))
    for repository, pairs in grouped.items():
        path = repository + '/withdrawals.json'
        data = extend_withdrawals(indexes.get(path), pairs)
        indexes[path] = data
        record = next((item for item in previous['artifacts'] if item['path'] == path), None)
        if record is None:
            record = _artifact(repositories[repository], repository + '-withdrawals', path, 'package-index')
            previous['artifacts'].append(record)
        record['unpacked_size'] = len(data)


def compose(crypto, spec, ports_root, output, identity, trust, *, current=None,
            additions=False, statistics=None, checksums=None, forbidden_prefixes=(), restore_key=None,
            withdrawals=None):
    """Sign selected packages, generate pkg_summary, then seal their release."""
    _object(spec, ('schema', 'release_id', 'created_at', 'sources', 'repositories'), 'package build')
    if spec['schema'] != 'emberbsd.package-build.v1' or not isinstance(spec['repositories'], list):
        raise SDKError('invalid package build schema')
    output = Path(output).absolute()
    if output.exists() or output.is_symlink():
        raise SDKError('release output already exists')
    previous, repositories, indexes = _snapshot(crypto, current, trust) if current else (None, {}, {})
    forbidden_prefixes = _publication_prefixes(
        forbidden_prefixes, roots=[ports_root, output], host_prefix=_crypto_host_prefix(crypto))
    prepared = []
    for repo in spec['repositories']:
        old = repositories.get(repo['id'])
        if old and (repo['host'], repo['target']) != (old['host'], old['target']):
            raise SDKError('current repository platform cannot change: ' + repo['id'])
        if old and old['catalog'].get('exact_prefix') != repo.get('exact_prefix'):
            raise SDKError('repository exact prefix cannot change: ' + repo['id'])
        prepared.append(_prepare_repository(crypto, repo, ports_root, spec['sources'], trust,
                                           old['entries'] if old else None, additions=additions,
                                           checksums=checksums, forbidden_prefixes=forbidden_prefixes))
    names = [repo['id'] for repo, _, _ in prepared]
    if len(names) != len(set(names)):
        raise SDKError('duplicate repository identity')
    if withdrawals:
        _record_withdrawals(crypto, previous, repositories, indexes, prepared, withdrawals)
    restored = 0
    if additions and restore_key:
        for repo, _, entries in prepared:
            if repo['host']:
                continue
            for node_id, item in entries.items():
                if not item.get('reused') or node_id not in repo['packages']:
                    continue
                path = Path(repo['packages'][node_id]).absolute()
                key = restore_key(item, path, (checksums or {}).get(str(path)))
                if key:
                    item['reuse_key'] = key
                    restored += 1
    if restored:
        print(f'Restored Ports reuse keys for {restored} current packages', file=sys.stderr)
    if additions and previous and not withdrawals and not restored and all(
            'sysroot' not in repo and all(item.get('reused') for item in entries.values()) and
            all(repositories[repo['id']]['catalog']['sets'].get(name) == roots for name, roots in sets.items())
            for repo, sets, entries in prepared):
        if statistics is not None:
            statistics.update(_statistics(previous, previous))
        return previous
    nonempty = [item for item in prepared if item[2]]
    return write_catalogs(crypto, spec, output, identity, trust, nonempty,
                          (previous, repositories, indexes), current=current, statistics=statistics)


def write_catalogs(crypto, spec, output, identity, trust, prepared, snapshot, *, current, statistics=None):
    """Write and seal repository indexes with the current signed inventory."""
    previous, repositories, indexes = snapshot
    withdrawn = _withdrawn_artifacts(indexes)
    if previous and spec['release_id'] == previous['release_id']:
        raise SDKError('changed packages or sets require a new release_id')
    release = {key: spec[key] for key in ('release_id', 'created_at', 'sources')}
    artifacts = {item['id']: deepcopy(item) for item in previous['artifacts']} if previous else {}
    release.update(schema='emberbsd.release.v1', artifacts=[])
    scratch = Path(tempfile.mkdtemp(prefix='.binary-release-', dir=output.parent))
    try:
        for path, data in indexes.items():
            destination = scratch / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            write_new(destination, data)
        for repo, sets, entries in prepared:
            directory = scratch / repo['id']
            directory.mkdir(exist_ok=True)
            old = repositories.get(repo['id'])
            packages = {p['root']: dict(p) for p in old['catalog']['packages']} if old else {}
            records = {root: item['record'] for root, item in old['entries'].items()} if old else {}
            groups = dict(old['catalog']['sets']) if old else {}
            groups.update(sets)
            changed = set()
            signed_paths = []
            reuse_keys = {}
            exact = repo.get('exact_prefix')
            for item in entries.values():
                if item.get('reused'):
                    if item.get('reuse_key'):
                        root = item['node']['root']
                        records[root] = {**records[root], REUSE_FIELD: [item['reuse_key']]}
                    continue
                name = item['name'] + '.tgz'
                destination = directory / name
                verify_stable(item['path'], item['before'])
                if item['signed']:
                    shutil.copyfile(item['path'], destination)
                else:
                    crypto.sign_package(item['path'], destination, identity, trust)
                verify_stable(item['path'], item['before'])
                _reject_withdrawn_bytes(destination, item['artifact'], withdrawn)
                signed_paths.append((item['node']['root'], destination))
                if item.get('reuse_key'):
                    reuse_keys[item['node']['root']] = item['reuse_key']
                artifacts[item['artifact']] = _artifact(repo, item['artifact'], repo['id'] + '/' + name,
                    ('host' if repo['host'] else 'target') + '-package', size=item['size'],
                    depends=[entries[dep]['artifact'] for dep in item['node']['dependencies']],
                    licenses=[item['license']])
                packages[item['node']['root']] = dict(root=item['node']['root'], pkgname=item['name'], artifact=item['artifact'])
                changed.add(item['artifact'])
            for offset in range(0, len(signed_paths), 64):
                batch = signed_paths[offset:offset + 64]
                signed_records = parse_summary(crypto.run_package('pkg_info', ['-X', *(path for _, path in batch)]))
                if len(signed_records) != len(batch):
                    raise SDKError('signed packages require one summary record per archive')
                for (root, _), record in zip(batch, signed_records):
                    # Never accept a key supplied by an archive's own metadata.
                    record.pop(REUSE_FIELD, None)
                    record.pop(EXACT_PREFIX_FIELD, None)
                    if exact is not None:
                        record[EXACT_PREFIX_FIELD] = [exact]
                    if root in reuse_keys:
                        record[REUSE_FIELD] = [reuse_keys[root]]
                    records[root] = record
            # Include unchanged reverse consumers when a dependency changes.
            checks = {p['artifact']: dict(name=p['pkgname'], record=records[root],
                       node=dict(dependencies=artifacts[p['artifact']]['depends'])) for root, p in packages.items()}
            affected = set(changed)
            while True:
                extra = {key for key, item in checks.items() if set(item['node']['dependencies']) & affected}
                if extra <= affected:
                    break
                affected.update(extra)
            _check_runtime(crypto, checks, 'host' if repo['host'] else 'target', changed, affected,
                           abi=_repository_abi(repo))
            if 'sysroot' in repo:
                _stage_sysroot(repo, artifacts, scratch, signed_paths, spec['sources'], entries)
            summary = _summary_bytes(records[root] for root in sorted(records))
            (directory / 'pkg_summary.gz').write_bytes(gzip.compress(summary, mtime=0))
            summary_id = repo['id'] + '-summary'
            artifacts[summary_id] = _artifact(repo, summary_id, repo['id'] + '/pkg_summary.gz',
                                             'package-index', size=len(summary))
            catalog = dict(schema=CATALOG_SCHEMA, repository=repo['id'], summary=summary_id,
                           packages=[packages[root] for root in sorted(packages)], sets=groups)
            if exact is not None:
                catalog['exact_prefix'] = exact
            data = json_bytes(catalog)
            artifact = _artifact(repo, repo['id'] + '-catalog', repo['id'] + '/catalog.json',
                                 'package-index', size=len(data))
            artifacts[artifact['id']] = artifact
            release['artifacts'] = list(artifacts.values())
            parse_catalog(data, release, artifact)
            (directory / 'catalog.json').write_bytes(data)
        release['artifacts'] = list(artifacts.values())
        release = seal_release(crypto, json_bytes(release), scratch, identity, trust, scratch / 'release.p7m',
                               reuse_current=Path(current) / 'release.p7m' if current else None)
        publish_directory_noreplace(scratch, output)
        if statistics is not None:
            statistics.update(_statistics(previous, release))
        return release
    finally:
        if scratch.exists():
            shutil.rmtree(scratch)


def _statistics(previous, release):
    old = {item['id']: item for item in previous['artifacts']} if previous else {}
    packages = [item for item in release['artifacts'] if item['kind'] in ('host-package', 'target-package')]
    added = [item for item in packages if item['id'] not in old]
    replaced = [item for item in packages if item['id'] in old and item != old[item['id']]]
    return dict(added=len(added), replaced=len(replaced), reused=len(packages) - len(added) - len(replaced),
                uploaded_packages=len(added) + len(replaced), upload_bytes=sum(p['size'] for p in added + replaced),
                built=0)


def load_catalogs(crypto, envelope, directory, trust, repositories, *, reuse_index=None):
    """Authenticate the release and load its selected catalog metadata."""
    release = parse_release(crypto.verify_cms(read_bytes(envelope), trust))
    return release, load_release_catalogs(release, directory, repositories, reuse_index=reuse_index)
