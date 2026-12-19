#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.

"""End-to-end tests for preparing a sparse Darwin SDK client update."""

import copy
import hashlib
import importlib.util
import io
import json
import sys
import tarfile
import tempfile
import time
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from emberbsd_sdk.bootstrap_bundle import MANIFEST
from emberbsd_sdk.errors import SDKError
from emberbsd_sdk.jsonio import json_bytes

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/prepare-client-update.py'
spec = importlib.util.spec_from_file_location('prepare_client_update', SCRIPT)
update = importlib.util.module_from_spec(spec)
spec.loader.exec_module(update)

REVISION = 'a' * 40
HOST = {'os': 'Darwin', 'arch': 'arm64', 'abi': 'macos-27.0', 'runtime': 'libSystem'}


def zip_client(contents=b'new SDK client'):
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('__main__.py', 'raise SystemExit(0)\n')
        archive.writestr('emberbsd_sdk/client.py', contents)
    return output.getvalue()


def add_tar_file(archive, name, payload):
    member = tarfile.TarInfo(name)
    member.size = len(payload)
    member.mode = 0o644
    member.uid = member.gid = 0
    member.uname = member.gname = ''
    archive.addfile(member, io.BytesIO(payload))


class ClientUpdateTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.snapshot = self.root / 'snapshot'
        self.snapshot.mkdir()
        self.host_prefix = self.root / 'host-prefix'
        self.trust_root = self.root / 'trust.pem'
        self.trust_root.write_text('fixture trust root')
        self.output = self.root / 'published-update'
        self.client_bytes = zip_client()
        self.archive = self.snapshot / 'bootstrap/darwin-arm64/runtime.tar.gz'
        self.archive.parent.mkdir(parents=True)
        self.archive.write_bytes(self.make_bootstrap(self.client_bytes))
        self.index_bytes = b'fixture signed package index\n'
        (self.snapshot / 'indices').mkdir()
        (self.snapshot / 'indices/packages.tgz').write_bytes(self.index_bytes)
        self.channel_bytes = b'current CMS envelope fixture'
        self.release_envelope = b'release CMS envelope fixture'
        self.release = self.make_release(self.archive.read_bytes(), self.index_bytes)
        reference = self.release_reference(self.release_envelope)
        self.pointer = {
            'schema': 'emberbsd.channel.v2', 'channel': 'current',
            'issued_at': int(time.time()) - 30, 'expires_at': int(time.time()) + 3600,
            'release': dict(id=self.release['release_id'],
                            path='current/metadata/fixture/release.p7m', **reference),
        }
        (self.snapshot / 'current.p7m').write_bytes(self.channel_bytes)
        (self.snapshot / 'release.p7m').write_bytes(self.release_envelope)

    def make_bootstrap(self, client, *, manifest_client_sha256=None):
        output = io.BytesIO()
        manifest = {
            'schema': 'emberbsd.bootstrap.v1', 'prefix': '@EMBERBSD_SDK_ROOT@',
            'initialized': False, 'packages': [], 'text_files': [],
            'host': HOST, 'repository': 'darwin-arm64',
            'client_sha256': manifest_client_sha256 or hashlib.sha256(client).hexdigest(),
        }
        with tarfile.open(fileobj=output, mode='w:gz') as archive:
            add_tar_file(archive, 'ember-sdk/' + update.CLIENT, client)
            add_tar_file(archive, 'ember-sdk/' + MANIFEST, json_bytes(manifest))
            add_tar_file(archive, 'ember-sdk/usr/pkg/bin/tool', b'qualified tool\n')
        return output.getvalue()

    @staticmethod
    def artifact(identifier, path, kind, host=None, target=None, payload=b'payload'):
        return {
            'id': identifier, 'path': path, 'kind': kind, 'host': host, 'target': target,
            'size': len(payload), 'unpacked_size': len(payload),
            'sha256': hashlib.sha256(payload).hexdigest(), 'depends': [], 'licenses': ['BSD-2-Clause'],
        }

    def make_release(self, runtime_payload, index_payload):
        return {
            'schema': 'emberbsd.release.v1', 'release_id': 'current-release',
            'created_at': int(time.time()),
            'sources': {'os': 'b' * 40, 'ports': 'c' * 40, 'sdk': 'd' * 40},
            'artifacts': [
                self.artifact('darwin-bootstrap', 'bootstrap/darwin-arm64/runtime.tar.gz',
                              'bootstrap', host=HOST, payload=runtime_payload),
                self.artifact('package-index-darwin', 'indices/packages.tgz', 'package-index',
                              host=HOST, payload=index_payload),
                self.artifact('unrelated-tool', 'host/darwin-arm64/tool-1.tgz', 'host-package',
                              host=HOST, payload=b'unrelated package'),
                self.artifact(update.CLIENT_ID, 'bootstrap/darwin-arm64/ember-sdk-darwin-arm64-0.27.pyz',
                              'bootstrap', host=dict(HOST, runtime='python3.15'),
                              payload=b'old standalone client'),
            ],
        }

    @staticmethod
    def release_reference(envelope):
        return {'size': len(envelope), 'sha256': hashlib.sha256(envelope).hexdigest()}

    def verify_cms(self, envelope, trust_root):
        self.assertEqual(trust_root, self.trust_root)
        if envelope == self.channel_bytes:
            return json_bytes(self.pointer)
        if envelope == self.release_envelope:
            return json_bytes(self.release)
        raise AssertionError('unexpected CMS input')

    def args(self, **changes):
        values = dict(host_prefix=str(self.host_prefix), trust_root=self.trust_root,
                      snapshot=self.snapshot, archive=self.archive, version='0.29',
                      output=self.output, forbid_prefix=['/private/build'], channel='current')
        values.update(changes)
        return SimpleNamespace(**values)

    def run_prepare(self, args=None):
        with patch.object(update, 'load_host_prefix', return_value=object()), \
             patch.object(update, 'sdk_revision', return_value=REVISION), \
             patch.object(update.ReleaseCrypto, 'verify_cms', self.verify_cms), \
             redirect_stdout(io.StringIO()):
            update.prepare(args or self.args())

    def test_prepare_writes_sparse_draft_and_preserves_other_records(self):
        self.run_prepare()
        draft = json.loads((self.output / 'draft.json').read_text())
        self.assertEqual(draft['release_id'], 'ember-sdk-darwin-arm64-0.29-' + REVISION[:12])
        self.assertEqual(draft['sources']['sdk'], REVISION)
        records = {item['id']: item for item in draft['artifacts']}
        self.assertEqual(set(records), {'darwin-bootstrap', 'package-index-darwin',
                                        'unrelated-tool', update.CLIENT_ID})
        self.assertEqual(records['unrelated-tool']['path'], 'host/darwin-arm64/tool-1.tgz')
        self.assertEqual(records['unrelated-tool']['unpacked_size'], len(b'unrelated package'))
        self.assertNotIn('size', records['unrelated-tool'])
        self.assertNotIn('sha256', records['unrelated-tool'])
        for identifier in ('package-index-darwin', 'unrelated-tool'):
            expected = copy.deepcopy(next(item for item in self.release['artifacts']
                                           if item['id'] == identifier))
            expected.pop('size')
            expected.pop('sha256')
            self.assertEqual(records[identifier], expected)
        self.assertEqual((self.output / 'indices/packages.tgz').read_bytes(), self.index_bytes)
        standalone = records[update.CLIENT_ID]
        self.assertEqual(standalone['path'], 'bootstrap/darwin-arm64/ember-sdk-darwin-arm64-0.29.pyz')
        self.assertEqual(standalone['host'], dict(HOST, runtime='python3.15'))
        self.assertEqual(standalone['unpacked_size'], (self.output / standalone['path']).stat().st_size)
        self.assertNotIn('size', standalone)
        self.assertNotIn('sha256', standalone)

        runtime = records['darwin-bootstrap']
        self.assertEqual(runtime['path'], 'bootstrap/darwin-arm64/ember-sdk-darwin-arm64-0.29.tar.gz')
        with tarfile.open(self.output / runtime['path'], 'r:gz') as archive:
            members = archive.getmembers()
            names = {member.name for member in members}
            self.assertEqual(names, {'ember-sdk/' + update.CLIENT,
                                     'ember-sdk/' + MANIFEST,
                                     'ember-sdk/usr/pkg/bin/tool'})
            self.assertEqual(runtime['unpacked_size'], sum(member.size for member in members if member.isfile()))
            updated_manifest = json.load(archive.extractfile('ember-sdk/' + MANIFEST))
            client_payload = archive.extractfile('ember-sdk/' + update.CLIENT).read()
        self.assertEqual(updated_manifest['client_sha256'], hashlib.sha256(client_payload).hexdigest())
        self.assertEqual(client_payload, (self.output / standalone['path']).read_bytes())

    def test_refresh_after_verification_cannot_change_inputs(self):
        reference = update.file_reference
        check = update._check

        def refresh_archive(path):
            result = reference(path)
            if path.name == 'runtime.tar.gz':
                self.archive.write_bytes(b'replaced after verification')
            return result

        def refresh_index(data, item):
            check(data, item)
            if data == self.index_bytes:
                (self.snapshot / 'indices/packages.tgz').write_bytes(b'changed')

        with patch.object(update, 'file_reference', side_effect=refresh_archive), \
                patch.object(update, '_check', side_effect=refresh_index):
            self.run_prepare()
        self.assertEqual(self.archive.read_bytes(), b'replaced after verification')
        self.assertEqual((self.output / 'indices/packages.tgz').read_bytes(), self.index_bytes)

    def test_signed_archive_digest_mismatch_is_clean_and_removes_partial_stage(self):
        self.archive.write_bytes(b'changed after the signed snapshot')
        with self.assertRaisesRegex(SDKError, 'bootstrap archive differs'):
            self.run_prepare()
        self.assertFalse(self.output.exists())
        self.assertFalse(any(path.name.startswith('.client-update-') for path in self.root.iterdir()))

    def test_bad_bootstrap_manifest_client_digest_removes_partial_stage(self):
        self.archive.write_bytes(self.make_bootstrap(self.client_bytes, manifest_client_sha256='0' * 64))
        self.release = self.make_release(self.archive.read_bytes(), self.index_bytes)
        self.pointer['release'].update(self.release_reference(self.release_envelope))
        with self.assertRaisesRegex(SDKError, 'inconsistent original bootstrap client'):
            self.run_prepare()
        self.assertFalse(self.output.exists())
        self.assertFalse(any(path.name.startswith('.client-update-') for path in self.root.iterdir()))

    def test_no_replace_preserves_existing_destination(self):
        self.output.mkdir()
        sentinel = self.output / 'keep.txt'
        sentinel.write_text('existing release candidate')
        with self.assertRaises(OSError):
            self.run_prepare()
        self.assertEqual(sentinel.read_text(), 'existing release candidate')
        self.assertEqual(list(self.output.iterdir()), [sentinel])
        self.assertFalse(any(path.name.startswith('.client-update-') for path in self.root.iterdir()))


if __name__ == '__main__':
    unittest.main()
