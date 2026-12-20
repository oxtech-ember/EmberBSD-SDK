# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Ports reuse keys travel in the signed catalog and select a signed archive."""

import hashlib
import gzip
import io
from contextlib import redirect_stderr
from unittest.mock import patch
import time
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_binary_catalog import BinaryReleaseFixture, graph
from emberbsd_sdk.binary_catalog import REUSE_FIELD, summary_conflicts
from emberbsd_sdk.release_catalog import CHANNEL_SCHEMA
from emberbsd_sdk.release_delivery import _reuse_index
from emberbsd_sdk.errors import SDKError
from emberbsd_sdk.jsonio import json_bytes
from emberbsd_sdk.release_delivery import fetch_reused_package

KEY = 'b' * 64


class LocalPublic:
    """The public HTTPS store of a composed release directory."""
    def __init__(self, directory):
        self.directory = directory

    def verify(self, key, size, sha256, sink):
        data = next(self.directory.rglob(key.rsplit('/', 1)[-1])).read_bytes()
        if len(data) != size or hashlib.sha256(data).hexdigest() != sha256:
            raise SDKError('size or SHA256 differs')
        sink.write(data)


class ReuseKeyTests(BinaryReleaseFixture):
    def record(self, path, key=KEY):
        path = Path(path)
        store = path.parent.parent / 'reuse-keys'
        store.mkdir(exist_ok=True)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        name = path.name.removesuffix('.tgz')
        (store / key).write_text(f'{name} {digest}\n')
        reverse = store.parent / 'reuse-by-name'
        reverse.mkdir(exist_ok=True)
        (reverse / name).write_text(f'{key} {digest}\n')

    def snapshot(self, directory, release):
        envelope = (directory / 'release.p7m').read_bytes()
        digest = hashlib.sha256(envelope).hexdigest()
        now = int(time.time())
        pointer = dict(schema=CHANNEL_SCHEMA, channel='current', issued_at=now, expires_at=now + 3600,
                       release=dict(id=release['release_id'], size=len(envelope), sha256=digest,
                                    path='current/metadata/' + digest + '/release.p7m'))
        (directory / 'current.p7m').write_bytes(
            self.crypto.sign_cms(json_bytes(pointer), self.leaf, self.ca.certificate))

    def test_catalog_records_the_key_and_fetch_selects_the_signed_archive(self):
        repo = self.repository()
        self.record(repo['packages']['target:net/app'])
        release = self.compose()
        current = self.work / 'release'
        self.snapshot(current, release)
        self.assertEqual({k: v['root'] for k, v in _reuse_index(release, current).items()}, {KEY: 'net/app'})
        self.assertNotIn(KEY.encode(), (current / 'arm64/catalog.json').read_bytes())

        output = self.work / 'fetched.tgz'
        result = fetch_reused_package(self.crypto, LocalPublic(current), self.ca.certificate,
                                      current, KEY, output)
        self.assertEqual(result['pkgname'], 'app-1.0')
        self.assertEqual(hashlib.sha256(output.read_bytes()).hexdigest(), result['sha256'])
        self.crypto.verify_package(output, self.ca.certificate)
        self.assertIsNone(fetch_reused_package(self.crypto, LocalPublic(current), self.ca.certificate,
                                               current, 'c' * 64, self.work / 'absent.tgz'))
        self.assertFalse((self.work / 'absent.tgz').exists())

        # An addition keeps the signed key of the reused archive.
        value = graph()
        value['nodes'].append(dict(id='target:net/new', version='1.0', input_sha256='c' * 64,
                                   dependencies=[dict(id='target:devel/lib', kind='runtime')]))
        self.graph_path.write_bytes(json_bytes(value))
        repo.update(sets=[], roots=['net/new'],
                    packages={'target:net/new': self.package('net/new', depends=('lib>=1',))})
        self.spec.update(release_id='addition', created_at=2)
        addition = self.work / 'addition'
        release = self.compose(current=current, output=addition)
        self.assertEqual({k: v['root'] for k, v in _reuse_index(release, addition).items()}, {KEY: 'net/app'})

        # A valid release cannot replace the one bound by the current pointer.
        (addition / 'current.p7m').write_bytes((current / 'current.p7m').read_bytes())
        with self.assertRaises(SDKError):
            fetch_reused_package(self.crypto, LocalPublic(addition), self.ca.certificate,
                                 addition, KEY, self.work / 'wrong.tgz')
        self.assertFalse((self.work / 'wrong.tgz').exists())

    def test_stale_reverse_record_does_not_sign_a_different_archive(self):
        repo = self.repository()
        path = Path(repo['packages']['target:net/app'])
        self.record(path)
        (path.parent.parent / 'reuse-by-name/app-1.0').write_text(KEY + ' ' + '0' * 64)
        warnings = io.StringIO()
        with redirect_stderr(warnings):
            release = self.compose()
        self.assertFalse(_reuse_index(release, self.work / 'release'))
        self.assertIn('app-1.0 has a stale Ports reuse digest', warnings.getvalue())
        self.assertIn('Check reuse-by-name and reuse-keys for', warnings.getvalue())

    def test_missing_forward_record_is_visible_to_the_publisher(self):
        path = Path(self.repository()['packages']['target:net/app'])
        self.record(path)
        (path.parent.parent / 'reuse-keys' / KEY).unlink()
        warnings = io.StringIO()
        with redirect_stderr(warnings):
            release = self.compose()
        self.assertFalse(_reuse_index(release, self.work / 'release'))
        self.assertIn('app-1.0 has no matching forward', warnings.getvalue())

    def test_summary_refuses_a_malformed_key(self):
        with self.assertRaisesRegex(SDKError, 'reuse key'):
            summary_conflicts(gzip.compress(f'PKGNAME=foo\n{REUSE_FIELD}=XYZ\n\n'.encode()), {'foo'})

    def test_ambiguous_key_never_selects_an_archive(self):
        self.repository()
        second = self.repository('amd64', arch='amd64')
        other = graph()
        other['context'].update(target='amd64', triplet='amd64--netbsd')
        path = self.work / 'amd64-graph.json'
        path.write_bytes(json_bytes(other))
        second['graph'] = str(path)
        # Three occurrences of one key, and another collision across targets.
        unique = 'e' * 64
        shared = 'a' * 64

        def key(path, name, digest):
            if name == 'lib-1.0':
                return shared
            if 'aarch64' in str(path.parent.name):
                return unique if name == 'app-1.0' else KEY
            return KEY if name == 'other-1.0' else None

        with patch('emberbsd_sdk.binary_release._source_reuse_key', side_effect=key):
            release = self.compose()
        current = self.work / 'release'
        self.snapshot(current, release)
        warnings = io.StringIO()
        with redirect_stderr(warnings):
            index = _reuse_index(release, current)
        self.assertEqual({k: v['root'] for k, v in index.items()}, {unique: 'net/app'})
        for ambiguous in (KEY, shared):
            self.assertEqual(warnings.getvalue().count(ambiguous), 1)
        output = self.work / 'found.tgz'
        with redirect_stderr(io.StringIO()):
            self.assertIsNone(fetch_reused_package(self.crypto, LocalPublic(current / 'arm64'), self.ca.certificate,
                                                   current, KEY, output))
            self.assertFalse(output.exists())
            item = fetch_reused_package(self.crypto, LocalPublic(current / 'arm64'), self.ca.certificate,
                                        current, unique, output)
        self.assertEqual(item['pkgname'], 'app-1.0')
