# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Check the limited timestamp exceptions for a catalog repair."""

import hashlib
import io
from pathlib import Path
import sys
import tarfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from emberbsd_sdk.errors import SDKError
from emberbsd_sdk.package_reuse import _manifest


def package(stamp, *, source=b'print(1)', code=b'cache', mode=0o644, abi=b'11', delta=0, stale=False):
    name = b'lib/__pycache__/module.cpython-315.pyc'
    pyc = b'R\x0e\r\n' + bytes(4) + (stamp + delta).to_bytes(4, 'little') + len(source).to_bytes(4, 'little') + code
    md5 = hashlib.md5(pyc, usedforsecurity=False).hexdigest().encode()
    files = {
        b'+CONTENTS': name + b'\n@comment MD5:' + (b'0' * 32 if stale else md5) + b'\n',
        b'+BUILD_INFO': b'BUILD_DATE=' + str(stamp).encode() + b'\nABI=' + abi + b'\n',
        b'lib/module.py': source,
        name: pyc,
    }
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w:gz') as archive:
        for path, data in files.items():
            member = tarfile.TarInfo(path.decode())
            member.mtime, member.mode, member.size = stamp, mode, len(data)
            archive.addfile(member, io.BytesIO(data))
    stream.seek(0)
    return _manifest(stream)


class PackageComparisonTests(unittest.TestCase):
    def test_only_consistent_timestamps_can_change(self):
        original = package(100)
        self.assertEqual(original, package(200))
        for change in (dict(code=b'other'), dict(source=b'print(2)'), dict(mode=0o600), dict(abi=b'12')):
            with self.subTest(change=change):
                self.assertNotEqual(original, package(200, **change))

    def test_reject_inconsistent_bytecode_or_packing_list(self):
        for change in (dict(delta=1), dict(stale=True)):
            with self.subTest(change=change), self.assertRaisesRegex(SDKError, 'inconsistent Python cache'):
                package(200, **change)
