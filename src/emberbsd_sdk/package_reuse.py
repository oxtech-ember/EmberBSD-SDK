# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Check a Ports rebuild before adding a missing key to a signed archive."""

import hashlib
import re
import tarfile
import tempfile

from .binary_catalog import MAX_PACKING_LIST, REUSE_FIELD
from .binary_release import _package_payload, _source_reuse_key
from .errors import SDKError
from .paths import open_regular, verify_stable
from .release_delivery import _key, artifact_key


def _manifest(stream):
    """Compare the installed files, packing list, hooks and build metadata."""
    files, sources, bytecode = {}, {}, {}
    contents = None
    with tarfile.open(fileobj=_package_payload(stream), mode='r|*') as archive:
        for member in archive:
            name = member.name
            if name in files:
                raise SDKError('duplicate package member: ' + name)
            files[name] = (member.type, member.mode, member.uid, member.gid, member.uname,
                           member.gname, member.linkname, member.devmajor, member.devminor)
            if not member.isfile():
                continue
            data = archive.extractfile(member)
            if name in ('+BUILD_INFO', '+CONTENTS'):
                limit = MAX_PACKING_LIST if name == '+CONTENTS' else 16 * 1024 * 1024
                if member.size > limit:
                    raise SDKError('package metadata too large for reuse comparison')
                if name == '+CONTENTS':
                    contents = data.read().splitlines(keepends=True)
                else:
                    files[name] += (re.sub(rb'(?m)^BUILD_DATE=[^\n]*$', b'BUILD_DATE=', data.read()),)
                continue
            if name.endswith('.py'):
                sources[name] = (member.mtime, member.size)
            cache = re.fullmatch(r'(.*?/)?__pycache__/(.+)\.cpython-[0-9]+(?:\.opt-[0-9]+)?\.pyc', name)
            if not cache:
                files[name] += (hashlib.file_digest(data, 'sha256').digest(),)
                continue
            # A timestamp-based CPython cache embeds the source mtime. Check
            # both the source header and the original packing-list checksum.
            header = data.read(16)
            if len(header) == 16 and header[2:8] == b'\r\n\0\0\0\0':
                source = (cache[1] or '') + cache[2] + '.py'
                stamp = (int.from_bytes(header[8:12], 'little'), int.from_bytes(header[12:], 'little'))
                checksum = hashlib.md5(header, usedforsecurity=False)
                digest = hashlib.sha256(header[:8] + header[12:])
                for chunk in iter(lambda: data.read(65536), b''):
                    checksum.update(chunk)
                    digest.update(chunk)
                bytecode[name.encode()] = (source, stamp, checksum.hexdigest().encode())
            else:
                digest = hashlib.sha256(header)
                for chunk in iter(lambda: data.read(65536), b''):
                    digest.update(chunk)
            files[name] += (digest.digest(),)
    if contents is None:
        raise SDKError('missing package packing list')
    for i in range(1, len(contents)):
        key = contents[i - 1].rstrip(b'\n')
        if key in bytecode:
            source, stamp, checksum = bytecode.pop(key)
            if sources.get(source) != stamp or contents[i] != b'@comment MD5:' + checksum + b'\n':
                raise SDKError('inconsistent Python cache in package: ' + source)
            contents[i] = b'@comment MD5:\n'
    if bytecode:
        raise SDKError('unlisted Python cache in package')
    files['+CONTENTS'] += (b''.join(contents),)
    return files


def restore_key(public, prefix, old, path, expected):
    """Only fetch a keyless current target with an explicit producer receipt."""
    name = old['name']
    if REUSE_FIELD in old['record'] or not (path.parent.parent / 'reuse-by-name' / name).is_file():
        return None
    handle, before = open_regular(path)
    with handle:
        if handle.read(8) == b'!<arch>\n':
            return None
        handle.seek(0)
        digest = hashlib.file_digest(handle, 'sha256').hexdigest()
        if expected is not None and expected != digest:
            raise SDKError('archive differs from successful Ports result: ' + str(path))
        key = _source_reuse_key(path, name, digest)
        if not key:
            raise SDKError('invalid Ports reuse receipt for ' + name)
        artifact = old['release_artifact']
        with tempfile.TemporaryFile() as current:
            public.verify(_key(prefix, artifact_key(artifact, None)), artifact['size'],
                          artifact['sha256'], sink=current)
            current.seek(0)
            handle.seek(0)
            try:
                if _manifest(current) != _manifest(handle):
                    raise SDKError('rebuilt package differs from current: ' + name + '. Increase PKGREVISION')
            except tarfile.TarError as exc:
                raise SDKError('invalid package for reuse comparison: ' + name) from exc
        verify_stable(path, before)
    return key
