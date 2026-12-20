# SPDX-License-Identifier: BSD-2-Clause
from contextlib import contextmanager, redirect_stdout, redirect_stderr
import gzip
import io
import os
from pathlib import Path
import shutil
import time
import unittest
from unittest.mock import patch

import test_package_install as install_fixture
import test_release_s3 as http_fixture
from emberbsd_sdk.jsonio import json_bytes, read_json
from emberbsd_sdk.errors import SDKError
from emberbsd_sdk.host_prefix import load_host_prefix
from emberbsd_sdk.release_cli import seal_release
from emberbsd_sdk.release_delivery import publish_release
from emberbsd_sdk.client_entry import main


@unittest.skipUnless(os.environ.get('EMBERBSD_TEST_HOST_PREFIX'), 'select native Ports pkg_tools')
class ClientInstallTests(install_fixture.InstallTests):
    def setUp(self):
        super().setUp()
        http_fixture.HTTPTests.setUp(self)
        self.repository = self.work / 'release'
        (self.repository / 'native').mkdir(parents=True)
        shutil.copyfile(self.package(), self.repository / 'native/fixture-1.0.tgz')
        (self.repository / 'native/pkg_summary.gz').write_bytes(gzip.compress(b'PKGNAME=fixture-1.0\n\n'))
        (self.repository / 'native/catalog.json').write_bytes(json_bytes(dict(
            schema='emberbsd.packages.v1', repository='native', summary='summary',
            sets={'fixture': ['devel/fixture@native']},
            packages=[dict(root='devel/fixture@native', pkgname='fixture-1.0', artifact='fixture')])))
        artifacts = [dict(id=name, path='native/' + filename, kind=kind, host=self.cfg['host'],
                          target=None, unpacked_size=1024, depends=[], licenses=['2-clause-bsd'])
                     for name, filename, kind in [('fixture', 'fixture-1.0.tgz', 'host-package'),
                        ('catalog', 'catalog.json', 'package-index'), ('summary', 'pkg_summary.gz', 'package-index')]]
        draft = dict(schema='emberbsd.release.v1', release_id='fixture', created_at=int(time.time()),
                     sources={name: 'a' * 40 for name in ('os', 'ports', 'sdk')}, artifacts=artifacts)
        self.draft = draft
        envelope = self.repository / 'release.p7m'
        seal_release(self.crypto, json_bytes(draft), self.repository, self.signer, self.ca.certificate, envelope)
        publish_release(self.crypto, self.store, self.public, envelope, self.signer, self.ca.certificate)
        self.config = self.work / 'client.json'
        self.config.write_bytes(json_bytes(dict(schema='emberbsd.sdk-client.v1',
            host_prefix=os.environ['EMBERBSD_TEST_HOST_PREFIX'], cache_dir=str(self.work / 'cache'),
            state_dir=str(self.work / 'state'), trust_root=str(self.ca.certificate),
            url=self.url + '/bucket', repositories={'native': self.cfg})))

    def run_client(self, command='install', *selection):
        output = io.TextIOWrapper(io.BytesIO(), encoding='utf-8')
        errors = io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            if not selection and command == 'install':
                selection = ['--set', 'fixture']
            result = main(['--config', str(self.config), command, *selection])
        output.flush()
        return result, output.buffer.getvalue().decode() + errors.getvalue()

    def test_cache_preview_selects_only_managed_files_and_does_not_write(self):
        root = self.work / 'cache'
        metadata = root / 'metadata'
        metadata.mkdir(parents=True, exist_ok=True)
        (root / ('a' * 64 + '.tgz')).write_bytes(b'123')
        (root / ('b' * 64 + '.part')).write_bytes(b'4567')
        (metadata / ('c' * 64)).write_bytes(b'12')
        (root / 'unrelated').write_text('keep')
        (root / ('d' * 64 + '.tgz')).symlink_to('unrelated')
        before = sorted(root.rglob('*'))
        with patch('emberbsd_sdk.sdk_client.HTTPStore', side_effect=SDKError('network requested')):
            status, output = self.run_client('cache-clean', '--dry-run')
        self.assertEqual(status, 0, output)
        self.assertIn('7 archive and partial bytes, 2 metadata bytes', output)
        self.assertEqual(sorted(root.rglob('*')), before)
        status, output = self.run_client('cache-clean')
        self.assertEqual(status, 0, output)
        self.assertFalse((metadata / ('c' * 64)).exists())
        self.assertEqual([path.name for path in root.glob('*.tgz')], ['d' * 64 + '.tgz'])
        self.assertEqual((root / 'unrelated').read_text(), 'keep')
        self.assertNotEqual(self.run_client('install', '--dry-run')[0], 0)

    def test_list_reads_signed_private_snapshot_without_publication(self):
        with patch('emberbsd_sdk.release_delivery.publish_directory_noreplace',
                   side_effect=RuntimeError('public publication unavailable')) as publish:
            status, output = self.run_client('list')
        self.assertEqual(status, 0, output)
        self.assertIn('fixture', output)
        publish.assert_not_called()
        self.assertEqual(list((self.work / 'state').glob('.release-metadata-*')), [])

    def test_online_install_and_repeat_without_download(self):
        status, output = self.run_client()
        self.assertEqual(status, 0, output)
        self.assertEqual((self.destination / 'payload').read_text(), 'installed data')
        for key in list(self.server.objects):
            if key.endswith('.tgz'):
                del self.server.objects[key]
        status, output = self.run_client()
        self.assertEqual(status, 0, output)
        self.assertIn('download 0 bytes', output)

    def test_if_missing_uses_local_paths_only_for_a_complete_selection(self):
        request = ('install', '--if-missing', '--package', 'devel/fixture@native')
        status, output = self.run_client(*request)
        self.assertEqual(status, 0, output)
        selected = self.work / 'state/selection.json'
        before = selected.stat().st_mtime_ns
        with patch('emberbsd_sdk.sdk_client.HTTPStore', side_effect=SDKError('network requested')), \
                patch('emberbsd_sdk.sdk_client.run_source', side_effect=AssertionError):
            with patch('emberbsd_sdk.sdk_client.load_host_prefix', wraps=load_host_prefix) as select:
                status, output = self.run_client(*request)
            select.assert_called_once_with(os.environ['EMBERBSD_TEST_HOST_PREFIX'], required_roles=('pkg_info',))
            self.assertEqual(status, 0, output)
            self.assertEqual(selected.stat().st_mtime_ns, before)
            for missing in ('devel/other@native', 'devel/fixture'):
                status, output = self.run_client(*request, '--package', missing)
                self.assertEqual(status, 1)
                self.assertIn('network requested', output)
            with patch('emberbsd_sdk.sdk_client.PackageInstaller.has_pending_hooks', return_value=True):
                self.assertIn('network requested', self.run_client(*request)[1])
            self.assertIn('network requested', self.run_client('install')[1])
            for extra in (('plan', '--package', 'devel/fixture@native'),
                          ('install', '--target', 'aarch64'), ('update',), ('install',)):
                status, output = self.run_client(*extra, '--if-missing')
                self.assertEqual(status, 1)
                self.assertIn('--if-missing requires', output)

    def test_if_missing_set_and_mixed_selection_use_accepted_local_receipt(self):
        request = ('install', '--if-missing', '--set', 'fixture', '--package', 'devel/fixture@native')
        status, output = self.run_client(*request)
        self.assertEqual(status, 0, output)
        for key in list(self.server.objects):
            if key.endswith('.tgz') or key.endswith('/catalog.json') or key.endswith('/pkg_summary.gz'):
                del self.server.objects[key]
        with patch('emberbsd_sdk.sdk_client.HTTPStore', side_effect=SDKError('network requested')):
            status, output = self.run_client(*request)
        self.assertEqual(status, 0, output)
        self.assertIn('Skipped release and Ports checks', output)

    def test_if_missing_set_without_accepted_receipt_does_not_skip(self):
        with patch('emberbsd_sdk.sdk_client.HTTPStore', side_effect=SDKError('network requested')):
            status, output = self.run_client('install', '--if-missing', '--set', 'fixture')
        self.assertEqual(status, 1)
        self.assertIn('network requested', output)

    def test_if_missing_rejects_malformed_receipts(self):
        from emberbsd_sdk.sdk_client import _if_missing_cache_path
        request = ('install', '--if-missing', '--set', 'fixture')
        status, output = self.run_client(*request)
        self.assertEqual(status, 0, output)
        path, _ = _if_missing_cache_path(self.work / 'state',
            {'repositories': {'native': self.cfg}, 'state_dir': str(self.work / 'state'),
             'host_prefix': os.environ['EMBERBSD_TEST_HOST_PREFIX'],
             'url': self.url + '/bucket'}, [], ['fixture'])
        valid = read_json(path)
        malformed = [None, [], {**valid, 'closure': []},
                     {**valid, 'release_sha256': 'stale'},
                     {**valid, 'release_sha256': '1' * 64},
                     {**valid, 'closure': ['../invalid']},
                     {**valid, 'closure': ['devel/fixture@native', 'devel/absent@native']},
                     {**valid, 'request': {**valid['request'], 'url': 'https://other.invalid'}},
                     {**valid, 'closure': ['devel/fixture@native', 'devel/fixture@native']}]
        for receipt in malformed:
            path.write_bytes(json_bytes(receipt))
            with patch('emberbsd_sdk.sdk_client.HTTPStore', side_effect=SDKError('network requested')):
                status, output = self.run_client(*request)
            self.assertEqual(status, 1)
            self.assertIn('network requested', output)

    def test_unpublished_root_checks_the_live_recipe_before_reusing_the_install(self):
        status, output = self.run_client()
        self.assertEqual(status, 0, output)
        config = read_json(self.config)
        config['repositories'] = {'unpublished': self.cfg}
        source = config['source'] = {key: str(self.work / ('source-' + key))
                                     for key in ('ports_root', 'pkgsrc', 'makeconf', 'state')}
        state = Path(source['state'])
        state.mkdir()
        (state / 'packages').write_text('devel/fixture@native fixture-1.0\n')
        self.config.write_bytes(json_bytes(config))
        request = ('install', '--package', 'devel/fixture@native')
        with patch('emberbsd_sdk.sdk_client._source_environment', return_value=(None, {})), \
                patch('emberbsd_sdk.sdk_client._source_query') as query, \
                patch('emberbsd_sdk.sdk_client.run_source', side_effect=SDKError('full plan requested')) as plan:
            query.return_value = ['devel/fixture', 'fixture-1.0', '', '']
            status, output = self.run_client(*request)
            self.assertEqual(status, 0, output)
            self.assertEqual(query.call_args.args[2:5], ('host', [self.cfg], 'devel/fixture'))
            plan.assert_not_called()
            for fields in (['devel/fixture', 'fixture-1.1', '', ''],
                           ['devel/other', 'fixture-1.0', '', ''],
                           ['devel/fixture', 'fixture-1.0', 'skip', '']):
                query.return_value = fields
                self.assertIn('full plan requested', self.run_client(*request)[1])
            query.return_value = ['devel/fixture', 'fixture-1.0', '', '']
            self.assertIn('full plan requested', self.run_client('plan', *request[1:])[1])
            (state / 'failed').write_text('devel/fixture@native fixture-1.0\n')
            self.assertIn('full plan requested', self.run_client(*request)[1])

    def test_changed_archive_fails_without_install(self):
        for key in list(self.server.objects):
            if key.endswith('.tgz'):
                self.server.objects[key] = b'corrupt package'
        status, output = self.run_client()
        self.assertEqual(status, 1, output)
        self.assertFalse(self.destination.exists())

    def publish_package(self, name, payload):
        shutil.rmtree(self.work / 'stage')
        replacement = self.package(package_name=name, payload=payload)
        shutil.copyfile(replacement, self.repository / f'native/{name}.tgz')
        catalog_path = self.repository / 'native/catalog.json'
        catalog = read_json(catalog_path)
        catalog['packages'][0]['pkgname'] = name
        catalog_path.write_bytes(json_bytes(catalog))
        (self.repository / 'native/pkg_summary.gz').write_bytes(gzip.compress(f'PKGNAME={name}\n\n'.encode()))
        self.draft['release_id'] = name
        self.draft['artifacts'][0]['path'] = f'native/{name}.tgz'
        envelope = self.repository / f'{name}.p7m'
        seal_release(self.crypto, json_bytes(self.draft), self.repository,
                     self.signer, self.ca.certificate, envelope)
        publish_release(self.crypto, self.store, self.public, envelope, self.signer, self.ca.certificate)

    @contextmanager
    def archive_responses(self, statuses, *, replacement=None):
        """Switch the served snapshot when the first archive request arrives."""
        requests = []
        serve = http_fixture.ObjectHandler.get

        def get(handler, head=False):
            if not head and handler.path.endswith('.tgz'):
                requests.append(handler.path)
                if len(requests) == 1 and replacement is not None:
                    handler.server.objects = replacement
                if len(requests) <= len(statuses):
                    handler.send_error(statuses[len(requests) - 1])
                    return
            return serve(handler, head)

        with patch.object(http_fixture.ObjectHandler, 'get', get):
            yield requests

    def prepare_rotation(self, name):
        previous = self.server.objects.copy()
        self.publish_package(name, 'replacement payload')
        replacement = self.server.objects
        self.server.objects = previous
        return replacement

    def test_install_replans_after_forbidden_displaced_archive(self):
        replacement = self.prepare_rotation('fixture-2.0')
        with self.archive_responses([403], replacement=replacement) as requests:
            status, output = self.run_client()
        self.assertEqual(status, 0, output)
        self.assertEqual(len(requests), 2)
        self.assertNotEqual(requests[0], requests[1])
        self.assertTrue((self.destination / 'pkgdb/fixture-2.0').is_dir())
        self.assertEqual((self.destination / 'payload').read_text(), 'replacement payload')

    def test_update_replans_after_missing_displaced_archive(self):
        status, output = self.run_client()
        self.assertEqual(status, 0, output)
        self.publish_package('fixture-2.0', 'intermediate payload')
        replacement = self.prepare_rotation('fixture-3.0')
        with self.archive_responses([404], replacement=replacement) as requests:
            status, output = self.run_client('update')
        self.assertEqual(status, 0, output)
        self.assertEqual(len(requests), 2)
        self.assertNotEqual(requests[0], requests[1])
        self.assertTrue((self.destination / 'pkgdb/fixture-3.0').is_dir())
        self.assertFalse((self.destination / 'pkgdb/fixture-2.0').exists())

    def test_unchanged_release_preserves_forbidden_error(self):
        earlier = self.server.objects.copy()
        publish_release(self.crypto, self.store, self.public, self.repository / 'release.p7m',
                        self.signer, self.ca.certificate, refresh=True, ttl=8 * 86400)
        renewed = self.server.objects
        self.assertNotEqual(earlier['/bucket/current.p7m'], renewed['/bucket/current.p7m'])
        self.server.objects = earlier
        with self.archive_responses([403], replacement=renewed) as requests:
            status, output = self.run_client()
        self.assertEqual(status, 1, output)
        self.assertIn('HTTP 403', output)
        self.assertEqual(len(requests), 1)
        self.assertFalse(self.destination.exists())

    def test_second_archive_failure_stops_the_install(self):
        replacement = self.prepare_rotation('fixture-2.0')
        with self.archive_responses([403, 403], replacement=replacement) as requests:
            status, output = self.run_client()
        self.assertEqual(status, 1, output)
        self.assertIn('HTTP 403', output)
        self.assertEqual(len(requests), 2)
        self.assertFalse(self.destination.exists())

    def test_replan_rejects_invalid_current_signature(self):
        replacement = self.prepare_rotation('fixture-2.0')
        replacement['/bucket/current.p7m'] = b'invalid CMS'
        with self.archive_responses([403], replacement=replacement) as requests:
            status, output = self.run_client()
        self.assertEqual(status, 1, output)
        self.assertIn('CMS signature/certificate verification failed', output)
        self.assertEqual(len(requests), 1)
        self.assertFalse(self.destination.exists())

    def test_online_update_uses_pkgdb_and_reuses_updated_package(self):
        status, output = self.run_client()
        self.assertEqual(status, 0, output)
        self.publish_package('fixture-2.0', 'updated data')
        # Saved selections do not determine which packages are updated.
        (self.work / 'state/selection.json').unlink()
        status, output = self.run_client('update')
        self.assertEqual(status, 0, output)
        self.assertIn('replace candidates 1', output)
        self.assertEqual((self.destination / 'payload').read_text(), 'updated data')
        self.assertTrue((self.destination / 'pkgdb/fixture-2.0').is_dir())
        self.assertFalse((self.destination / 'pkgdb/fixture-1.0').exists())
        for key in list(self.server.objects):
            if key.endswith('.tgz'):
                del self.server.objects[key]
        status, output = self.run_client('update')
        self.assertEqual(status, 0, output)
        self.assertIn('download 0 bytes', output)
        self.server.objects.clear()
        status, output = self.run_client('installed')
        self.assertEqual(status, 0, output)
        self.assertIn('fixture-2.0', output)


for name in install_fixture.InstallTests.__dict__:
    if name.startswith('test_') and name not in ClientInstallTests.__dict__:
        setattr(ClientInstallTests, name, None)

if __name__ == '__main__':
    unittest.main()
