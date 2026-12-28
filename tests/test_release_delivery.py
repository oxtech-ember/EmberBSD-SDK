# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Publish real signed metadata through the local conditional object server."""

import hashlib
import importlib.util
import io
import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import test_release_s3 as http_fixture
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from emberbsd_sdk.errors import SDKError, TransportError
from emberbsd_sdk.jsonio import json_bytes
from emberbsd_sdk.release_cli import seal_release
from emberbsd_sdk.release_catalog import parse_release
import emberbsd_sdk.release_delivery as release_delivery
from emberbsd_sdk import client_entry
from emberbsd_sdk.release_signing import ReleaseCrypto
from emberbsd_sdk.release_s3 import HTTPStatusError
from emberbsd_sdk.release_delivery import publish_release, fetch_release, fetch_artifact, release_snapshot


class ImmutableReadRetryTests(unittest.TestCase):
    def test_public_read_retry_does_not_repeat_the_upload(self):
        store = SimpleNamespace(head=None, put=None)
        public = SimpleNamespace(verify=None)
        body = io.BytesIO(b'new')
        with patch.object(store, 'head', side_effect=HTTPStatusError(404, 'HEAD', '/key')), \
                patch.object(store, 'put') as put, \
                patch.object(public, 'verify', side_effect=[TransportError('timeout'), None]) as verify:
            release_delivery._immutable(store, public, 'key', body, 3, 'hash', 'type')
        put.assert_called_once_with('key', body, 3, 'hash', cache_control=release_delivery.IMMUTABLE_CACHE,
                                    content_type='type')
        self.assertEqual(verify.call_count, 2)

    def test_retries_only_the_public_read_after_a_transport_error(self):
        store = SimpleNamespace(head=lambda key: {'content-length': '12'})
        public = SimpleNamespace(verify=None)
        for failure in (None, TransportError('offline'), SDKError('wrong bytes')):
            with self.subTest(failure=failure):
                with patch.object(public, 'verify', side_effect=[TransportError('timeout'), failure]) as verify:
                    if failure is None:
                        release_delivery._immutable(store, public, 'key', None, 12, 'hash', 'type')
                    else:
                        with self.assertRaisesRegex(type(failure), str(failure)):
                            release_delivery._immutable(store, public, 'key', None, 12, 'hash', 'type')
                    self.assertEqual(verify.call_count, 2)
                    self.assertTrue(all(c.args == ('key', 12, 'hash') for c in verify.call_args_list))

    def test_rejects_invalid_data_without_retry(self):
        store = SimpleNamespace(head=lambda key: {'content-length': '12'})
        public = SimpleNamespace(verify=None)
        with patch.object(public, 'verify', side_effect=SDKError('wrong bytes')) as verify:
            with self.assertRaisesRegex(SDKError, 'wrong bytes'):
                release_delivery._immutable(store, public, 'key', None, 12, 'hash', 'type')
            verify.assert_called_once_with('key', 12, 'hash')


class ReusedSizeRetryTests(unittest.TestCase):
    def test_reuse_checks_scale_with_the_host_and_bound_connections(self):
        for cpus, workers in ((None, 4), (2, 2), (8, 8), (128, 16)):
            with self.subTest(cpus=cpus), patch.object(release_delivery, 'available_cpu_count', return_value=cpus), \
                    patch.object(release_delivery, 'ThreadPoolExecutor', wraps=release_delivery.ThreadPoolExecutor) as pool:
                public = SimpleNamespace(head=lambda key: {'content-length': '12'})
                release_delivery._check_reused_sizes(public, [])
                pool.assert_not_called()
                release_delivery._check_reused_sizes(public, [('first', 12), ('second', 12)])
                pool.assert_called_once_with(max_workers=workers)

    def test_retries_transport_failures_sequentially_after_parallel_pass(self):
        parallel = set()
        retried = set()
        caller = threading.get_ident()

        def head(key):
            if threading.get_ident() == caller:
                self.assertEqual(parallel, {'a', 'b', 'good'})
                self.assertNotIn(key, retried)
                retried.add(key)
            else:
                parallel.add(key)
                if key != 'good':
                    raise TransportError(key)
            return {'content-length': '12'}

        release_delivery._check_reused_sizes(SimpleNamespace(head=head),
                                             [('a', 12), ('b', 12), ('good', 12)])
        self.assertEqual(retried, {'a', 'b'})

    def test_stops_after_one_sequential_retry(self):
        for retry_error in (TransportError('still unavailable'), None):
            with self.subTest(retry_error=retry_error):
                outcome = retry_error if retry_error else {'content-length': '11'}
                with patch.object(SimpleNamespace(head=None), 'head',
                                  side_effect=[TransportError('first'), outcome]) as head:
                    expected = retry_error or SDKError('reused current object size differs')
                    with self.assertRaisesRegex(type(expected), str(expected)):
                        release_delivery._check_reused_sizes(SimpleNamespace(head=head), [('a', 12)])
                    self.assertEqual(head.call_count, 2)

    def test_permanent_errors_abort_without_retrying_transport_failures(self):
        for failure in (HTTPStatusError(503, 'HEAD', '/bad'),
                        SDKError('HTTPS certificate verification failed'),
                        SDKError('package signature failed'), None):
            with self.subTest(failure=failure):
                outcome = failure if failure is not None else {'content-length': '11'}
                public = SimpleNamespace(head=None)
                outcomes = {'transient': TransportError('unavailable'), 'bad': outcome}

                def head(key):
                    value = outcomes[key]
                    if isinstance(value, Exception):
                        raise value
                    return value

                with patch.object(public, 'head', side_effect=head) as mock_head:
                    expected = failure or SDKError('reused current object size differs')
                    with self.assertRaisesRegex(type(expected), str(expected)):
                        release_delivery._check_reused_sizes(public, [('transient', 12), ('bad', 12)])
                    self.assertEqual(sum(call.args == ('bad',) for call in mock_head.call_args_list), 1)
                    self.assertLessEqual(sum(call.args == ('transient',) for call in mock_head.call_args_list), 1)


class S3CLIProxyTests(unittest.TestCase):
    def test_explicit_proxy_reaches_public_and_publisher_transports(self):
        script = Path(__file__).resolve().parents[1] / 'scripts/s3-release.py'
        spec = importlib.util.spec_from_file_location('s3_release_cli_test', script)
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        proxy = 'http://127.0.0.1:4444'
        public = unittest.mock.MagicMock()
        store = unittest.mock.MagicMock()
        with patch.object(cli, 'HTTPStore', return_value=public) as public_factory, \
             patch.object(cli.S3Store, 'from_environment', return_value=store) as store_factory, \
             patch.object(cli.ReleaseCrypto, 'from_prefix'), \
             patch.object(cli, 'publish_release', return_value={}), \
             patch.object(cli.sys, 'stdout', SimpleNamespace(buffer=io.BytesIO())):
            result = cli.main(['--host-prefix', '/prefix', '--https-proxy', proxy, 'publish',
                               '--url', 'https://example.org', '--trust-root', '/root.pem',
                               '--signer-directory', '/signer', '/release.p7m'])
        self.assertEqual(result, 0)
        self.assertEqual(public_factory.call_args.kwargs['proxy_url'], proxy)
        self.assertEqual(store_factory.call_args.kwargs['proxy_url'], proxy)


class WithdrawalTests(unittest.TestCase):
    def setUp(self):
        self.identity = 'netbsd-aarch64-0123456789abcdef01234567'
        self.digest = 'a' * 64
        self.package = dict(id=self.identity, kind='target-package', sha256=self.digest)
        self.release = dict(artifacts=[self.package])
        self.catalogs = [dict(packages=[])]

    def test_exact_unselectable_current_package_is_authorized(self):
        result = release_delivery._authorize_withdrawals(
            None, self.release, self.release, self.catalogs, {self.identity: self.digest})
        self.assertEqual(result, {self.identity})

    def test_wrong_digest_is_rejected(self):
        with self.assertRaisesRegex(SDKError, 'exact current package record'):
            release_delivery._authorize_withdrawals(
                None, self.release, self.release, self.catalogs, {self.identity: 'b' * 64})

    def test_changed_candidate_record_is_rejected(self):
        candidate = dict(artifacts=[dict(self.package, sha256='b' * 64)])
        with self.assertRaisesRegex(SDKError, 'exact current package record'):
            release_delivery._authorize_withdrawals(
                None, candidate, self.release, self.catalogs, {self.identity: self.digest})

    def test_withdraw_and_replace_one_package_revision(self):
        old = dict(self.package, target={'arch': 'x86_64'}, host=None, path='repo/demo-1.0.tgz')
        new = dict(old, path='repo/demo-1.0nb1.tgz', sha256='b' * 64)
        catalogs = [dict(packages=[dict(artifact=self.identity, pkgname='demo-1.0nb1')])]

        def authorize(record, selected=catalogs):
            return release_delivery._authorize_withdrawals(
                None, dict(artifacts=[record]), dict(artifacts=[old]), selected,
                {self.identity: self.digest})

        self.assertEqual(authorize(new), {self.identity})
        for change in (dict(path=old['path']), dict(path='repo/other-1.0nb1.tgz'),
                       dict(path='repo/demo-1.0nb0.tgz'), dict(sha256=self.digest),
                       dict(target={'arch': 'aarch64'}), dict(kind='host-package')):
            with self.subTest(change=change), self.assertRaises(SDKError):
                authorize(dict(new, **change))
        with self.assertRaises(SDKError):
            authorize(new, self.catalogs)
        old['path'] = 'repo/demo-1.0nb2.tgz'
        with self.assertRaises(SDKError):
            authorize(new)

    def test_withdraw_and_upgrade_checks_the_same_package_with_pkg_admin(self):
        old = dict(self.package, path='repo/lib-test-1.2nb3.tgz', host=None, target={'arch': 'x86_64'})
        new = dict(old, path='repo/lib-test-1.3.tgz', sha256='b' * 64)
        catalog = dict(packages=[dict(artifact=self.identity, pkgname='lib-test-1.3')])
        crypto = object()
        args = (crypto, dict(artifacts=[new]), dict(artifacts=[old]), [catalog],
                {self.identity: self.digest})
        with patch('emberbsd_sdk.package_withdrawals.matches', return_value=True) as match:
            self.assertEqual(release_delivery._authorize_withdrawals(*args), {self.identity})
            match.assert_called_once_with(crypto, 'lib-test>1.2nb3', 'lib-test-1.3')
        with patch('emberbsd_sdk.package_withdrawals.matches', return_value=False):
            with self.assertRaises(SDKError):
                release_delivery._authorize_withdrawals(*args)

    def test_package_index_cannot_be_withdrawn(self):
        index = dict(artifacts=[dict(self.package, kind='package-index')])
        with self.assertRaisesRegex(SDKError, 'exact current package record'):
            release_delivery._authorize_withdrawals(
                None, index, index, self.catalogs, {self.identity: self.digest})

    def test_still_selectable_package_cannot_be_withdrawn(self):
        catalogs = [dict(packages=[dict(artifact=self.identity)])]
        with self.assertRaisesRegex(SDKError, 'remains selectable'):
            release_delivery._authorize_withdrawals(
                None, self.release, self.release, catalogs, {self.identity: self.digest})

    def test_bootstrap_withdrawal_requires_the_current_digest_and_no_selector(self):
        bootstrap = dict(artifacts=[dict(self.package, kind='bootstrap')])
        with self.assertRaisesRegex(SDKError, 'exact current bootstrap digest'):
            release_delivery._authorize_withdrawals(
                None, dict(artifacts=[]), bootstrap, [], {self.identity: 'b' * 64})
        with self.assertRaisesRegex(SDKError, 'remove the withdrawn bootstrap record'):
            release_delivery._authorize_withdrawals(
                None, bootstrap, bootstrap, [], {self.identity: self.digest})


@unittest.skipUnless(os.environ.get('EMBERBSD_TEST_HOST_PREFIX'), 'select native Ports OpenSSL')
class DeliveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix='release-delivery-')
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.root = Path(cls.temporary.name)
        cls.crypto = ReleaseCrypto.from_prefix(os.environ['EMBERBSD_TEST_HOST_PREFIX'])
        cls.ca = cls.crypto.create_root(cls.root / 'ca')
        cls.signer = cls.crypto.issue_signer(cls.ca, cls.root / 'signer')

    def setUp(self):
        http_fixture.HTTPTests.setUp(self)
        self.work = self.root / self._testMethodName
        self.work.mkdir(mode=0o700)

    def release(self, name='one', payload=b'payload' * 1000, index=b'index fixture', *, target=None,
                extra_indexes=()):
        directory = self.work / name
        directory.mkdir()
        (directory / 'payload').write_bytes(payload)
        (directory / 'host').mkdir()
        (directory / 'host/pkg_summary.gz').write_bytes(index)
        host = dict(os='Darwin', arch='arm64', abi='macos-27', runtime='libSystem')
        artifacts = [dict(id=identity, path=path, kind=kind, host=host, target=None,
                          unpacked_size=size, depends=[], licenses=['2-clause-bsd'])
                     for identity, path, kind, size in (
                         ('bootstrap', 'payload', 'bootstrap', len(payload)),
                         ('index', 'host/pkg_summary.gz', 'package-index', len(index)))]
        for repository, contents in extra_indexes:
            (directory / repository).mkdir()
            path = f'{repository}/pkg_summary.gz'
            (directory / path).write_bytes(contents)
            artifacts.append(dict(id=f'{repository}-index', path=path, kind='package-index',
                                  host=host, target=None, unpacked_size=len(contents),
                                  depends=[], licenses=['2-clause-bsd']))
        if target is not None:
            artifacts[0].update(id='os-boot', kind='os-set', host=None, target=target)
        draft = dict(schema='emberbsd.release.v1', release_id=name, created_at=int(time.time()),
                     sources={key: 'a' * 40 for key in ('os', 'ports', 'sdk')}, artifacts=artifacts)
        seal_release(self.crypto, json_bytes(draft), directory, self.signer, self.ca.certificate,
                     directory / 'release.p7m')
        return directory / 'release.p7m'

    def publish(self, release):
        return publish_release(self.crypto, self.store, self.public, release, self.signer,
                               self.ca.certificate)

    def test_withdraw_and_restore_bootstrap(self):
        initial = self.release()
        self.publish(initial)
        release = parse_release(self.crypto.verify_cms(initial.read_bytes(), self.ca.certificate))
        bootstrap = next(a for a in release['artifacts'] if a['kind'] == 'bootstrap')
        index = next(a for a in release['artifacts'] if a['kind'] == 'package-index')
        denied = {bootstrap['id']: bootstrap['sha256']}

        def candidate(name, payload=None):
            root = self.work / name
            (root / 'host').mkdir(parents=True)
            (root / index['path']).write_bytes((initial.parent / index['path']).read_bytes())
            data = json_bytes(dict(schema='emberbsd.withdrawals.v1',
                                   artifacts=[dict(id=bootstrap['id'], sha256=bootstrap['sha256'])]))
            (root / 'host/withdrawals.json').write_bytes(data)
            artifacts = [index, dict(index, id='withdrawals', path='host/withdrawals.json',
                                     unpacked_size=len(data))]
            if payload is not None:
                (root / bootstrap['path']).write_bytes(payload)
                artifacts.append(dict(bootstrap, unpacked_size=len(payload)))
            path = root / 'release.p7m'
            seal_release(self.crypto, json_bytes(dict(release, release_id=name, artifacts=artifacts)),
                         root, self.signer, self.ca.certificate, path)
            return path

        def publish(path, withdrawals=None):
            publish_release(self.crypto, self.store, self.public, path, self.signer, self.ca.certificate,
                            expected_current=self.current_digest(),
                            reuse_current=True, withdrawals=withdrawals)

        removed = candidate('removed')
        with self.assertRaises(SDKError):
            publish(removed)
        publish(removed, denied)
        key = release_delivery.artifact_key(bootstrap, '')
        with self.assertRaises(release_delivery.HTTPStatusError):
            self.public.head(key)
        with self.assertRaisesRegex(SDKError, 'bootstrap'):
            publish(candidate('replay', (initial.parent / bootstrap['path']).read_bytes()))
        publish(candidate('restored', b'clean bootstrap'))
        self.assertEqual(self.public.read(key, 100)[0], b'clean bootstrap')

    def sparse_release(self, name, snapshot, *, extra=None):
        previous = parse_release(self.crypto.verify_cms(snapshot.read_bytes(), self.ca.certificate))
        directory = self.work / (name + '-sparse')
        directory.mkdir()
        (directory / 'host').mkdir()
        (directory / 'host/pkg_summary.gz').write_bytes(
            (snapshot.parent / 'host/pkg_summary.gz').read_bytes())
        artifacts = [dict(item) for item in previous['artifacts']]
        if extra is not None:
            path, data = extra
            (directory / path).write_bytes(data)
            artifacts.append(dict(id='new-package', path=path, kind='host-package',
                                  host=artifacts[0]['host'], target=None,
                                  unpacked_size=len(data), depends=[], licenses=['2-clause-bsd']))
        draft = dict(schema='emberbsd.release.v1', release_id=name, created_at=int(time.time()),
                     sources=previous['sources'], artifacts=artifacts)
        output = directory / 'release.p7m'
        seal_release(self.crypto, json_bytes(draft), directory, self.signer, self.ca.certificate,
                     output, reuse_current=snapshot)
        return output

    @patch.object(ReleaseCrypto, 'verify_package')
    def test_withdrawal_survives_normal_publications_and_repeated_replacements(self, _verify_package):
        original = self.release('seed')
        self.publish(original)
        package = self.sparse_release('demo', original, extra=('demo-1.tgz', b'first'))
        def publish(path, **kwargs):
            return publish_release(self.crypto, self.store, self.public, path, self.signer,
                                   self.ca.certificate, expected_current=self.current_digest(),
                                   reuse_current=True, **kwargs)
        publish(package)
        first = hashlib.sha256(b'first').hexdigest()
        second = hashlib.sha256(b'second').hexdigest()
        package_key = '/bucket/current/host/darwin-arm64/demo-{}.tgz'

        def generation(name, previous, digests, *, replacement=None, unrelated=False):
            draft = parse_release(self.crypto.verify_cms(previous.read_bytes(), self.ca.certificate))
            draft['release_id'] = name
            root = self.work / name
            (root / 'host').mkdir(parents=True)
            (root / 'host/pkg_summary.gz').write_bytes(b'index fixture')
            artifacts = {item['id']: item for item in draft['artifacts']}
            template = artifacts['new-package']
            if replacement is not None:
                filename, payload = replacement
                (root / filename).write_bytes(payload)
                template.update(path=filename, unpacked_size=len(payload))
            if unrelated:
                (root / 'other-1.tgz').write_bytes(b'other')
                artifacts['other'] = dict(template, id='other', path='other-1.tgz', unpacked_size=5)
            data = json_bytes(dict(schema='emberbsd.withdrawals.v1',
                                   artifacts=[dict(id='new-package', sha256=h) for h in digests]))
            (root / 'host/withdrawals.json').write_bytes(data)
            artifacts['withdrawals'] = dict(template, id='withdrawals', kind='package-index',
                                            path='host/withdrawals.json', unpacked_size=len(data))
            draft['artifacts'] = list(artifacts.values())
            out = root / 'release.p7m'
            seal_release(self.crypto, json_bytes(draft), root, self.signer, self.ca.certificate,
                         out, reuse_current=previous)
            return out

        withdrawn = generation('withdraw-one', package, [first])
        publish(withdrawn, withdrawals={'new-package': first})
        self.assertNotIn(package_key.format(1), self.server.objects)
        normal = generation('add-other', withdrawn, [first], unrelated=True)
        publish(normal)
        self.assertIn('/bucket/current/host/darwin-arm64/other-1.tgz', self.server.objects)
        restored = generation('clean', normal, [first], replacement=('demo-2.tgz', b'second'))
        publish(restored)
        self.assertEqual(self.server.objects[package_key.format(2)], b'second')
        again = generation('withdraw-two', restored, [first, second])
        publish(again, withdrawals={'new-package': second})
        self.assertNotIn(package_key.format(2), self.server.objects)
        forgotten = generation('forget-old', again, [second])
        before = self.current_digest()
        with self.assertRaisesRegex(SDKError, 'withdrawal'):
            publish(forgotten)
        self.assertEqual(before, self.current_digest())
        # A complete, older-policy release must also respect the channel's withdrawal history.
        with self.assertRaisesRegex(SDKError, 'withdrawal'):
            publish_release(self.crypto, self.store, self.public, original, self.signer,
                            self.ca.certificate, expected_current=before)
        self.assertEqual(before, self.current_digest())

    def current_digest(self):
        return hashlib.sha256(self.server.objects['/bucket/current.p7m']).hexdigest()

    def fetch(self, directory='snapshot'):
        return fetch_release(self.crypto, self.public, self.ca.certificate,
                             self.work / directory)

    def test_publish_fetch_and_same_release_retry(self):
        release = self.release()
        def publish():
            return publish_release(self.crypto, self.store, self.public, release, self.signer,
                                   self.ca.certificate, expected_current='absent')
        first = publish()
        pointer = self.server.objects['/bucket/current.p7m']
        self.assertEqual(publish(), first)
        self.assertEqual(self.server.objects['/bucket/current.p7m'], pointer)
        fetched = self.fetch()
        self.assertEqual(fetched['release_id'], 'one')
        self.assertTrue((self.work / 'snapshot/host/pkg_summary.gz').is_file())
        self.assertFalse((self.work / 'snapshot/payload').exists())
        self.assertFalse((self.work / 'state.json').exists())
        self.assertIn('immutable', self.server.headers['/bucket/current/host/darwin-arm64/payload']['cache-control'])
        self.assertIn('no-cache', self.server.headers['/bucket/current.p7m']['cache-control'])

    def test_private_snapshot_works_without_publication_and_cleans_up(self):
        self.publish(self.release())
        with patch.object(release_delivery, 'publish_directory_noreplace', side_effect=SDKError('unsupported')) as publish:
            with release_snapshot(self.crypto, self.public, self.ca.certificate, self.work) as (release, snapshot):
                self.assertEqual(release['release_id'], 'one')
                self.assertEqual(snapshot.stat().st_mode & 0o777, 0o700)
                self.assertTrue((snapshot / 'host/pkg_summary.gz').is_file())
            self.assertFalse(snapshot.exists())
            with self.assertRaisesRegex(RuntimeError, 'consumer'):
                with release_snapshot(self.crypto, self.public, self.ca.certificate, self.work) as (_, snapshot):
                    raise RuntimeError('consumer')
            self.assertFalse(snapshot.exists())
            output = self.work / 'client.pyz'
            output.write_bytes(b'old')
            fetch_artifact(self.crypto, self.public, self.ca.certificate, output, 'bootstrap')
            self.assertEqual(output.read_bytes(), b'payload' * 1000)
            publish.assert_not_called()
            with self.assertRaisesRegex(SDKError, 'unsupported'):
                self.fetch('public-output')
            self.assertFalse((self.work / 'public-output').exists())
        self.assertEqual(list(self.work.glob('.release-metadata-*')), [])

    def test_metadata_cache_reads_only_the_channel_pointer_when_current_is_unchanged(self):
        pointer = self.publish(self.release())
        cache = release_delivery.MetadataCache(self.work / 'cache' / 'metadata')
        requested = []
        original = http_fixture.ObjectHandler.get

        def counting_get(handler, head=False):
            requested.append(handler.path.removeprefix('/bucket/'))
            return original(handler, head)

        with patch.object(http_fixture.ObjectHandler, 'get', counting_get):
            with release_snapshot(self.crypto, self.public, self.ca.certificate, self.work,
                                  cache=cache) as (release, snapshot):
                self.assertEqual(release['release_id'], 'one')
                first = (snapshot / 'host/pkg_summary.gz').read_bytes()
            self.assertEqual(len(requested), 3)
            self.assertEqual(sorted(path.name for path in cache.root.iterdir()),
                             sorted([pointer['release']['sha256'], hashlib.sha256(first).hexdigest()]))
            requested.clear()
            with release_snapshot(self.crypto, self.public, self.ca.certificate, self.work,
                                  cache=cache) as (release, snapshot):
                self.assertEqual((snapshot / 'host/pkg_summary.gz').read_bytes(), first)
            self.assertEqual(requested, ['current.p7m'])

            # A changed cache entry is never trusted; it is replaced by a verified download.
            cached_index = cache.root / hashlib.sha256(first).hexdigest()
            cached_release = cache.root / pointer['release']['sha256']
            cached_index.write_bytes(b'tampered')
            cached_release.write_bytes(cached_release.read_bytes() + b'x')  # longer than size
            stale = cache.root / ('f' * 64)
            stale.write_bytes(b'old release')
            old_temp = cache.root / '.release-abandoned'
            old_temp.write_bytes(b'partial')
            os.utime(old_temp, (time.time() - 200000, time.time() - 200000))
            foreign = cache.root / ('e' * 64)
            foreign.mkdir()  # unlink fails; the cache must stay an accelerator only
            requested.clear()
            with release_snapshot(self.crypto, self.public, self.ca.certificate, self.work,
                                  cache=cache) as (release, snapshot):
                self.assertEqual((snapshot / 'host/pkg_summary.gz').read_bytes(), first)
            self.assertEqual(len(requested), 3)
            self.assertEqual(cached_index.read_bytes(), first)
            self.assertFalse(stale.exists())
            self.assertFalse(old_temp.exists())
            self.assertTrue(foreign.is_dir())
            foreign.rmdir()
            requested.clear()
            with release_snapshot(self.crypto, self.public, self.ca.certificate, self.work, cache=cache):
                pass
            self.assertEqual(requested, ['current.p7m'])

            # A corrupt server index is still refused with a clean cache entry present.
            base = pointer['release']['path'].removesuffix('/release.p7m')
            self.server.objects['/bucket/' + base + '/host/pkg_summary.gz'] = b'corrupt'
            cached_index.unlink()
            with self.assertRaises(SDKError):
                with release_snapshot(self.crypto, self.public, self.ca.certificate, self.work, cache=cache):
                    self.fail('corrupt index was yielded')
            self.assertFalse(cached_index.exists())
        self.assertEqual(list(self.work.glob('.release-metadata-*')), [])

    def test_configured_repositories_fetch_only_published_selected_indexes(self):
        self.publish(self.release(extra_indexes=(('target', b'target index'),)))
        cache = release_delivery.MetadataCache(self.work / 'cache' / 'metadata')
        requested = []
        original = http_fixture.ObjectHandler.get

        def counting_get(handler, head=False):
            requested.append(handler.path.removeprefix('/bucket/'))
            return original(handler, head)

        with patch.object(http_fixture.ObjectHandler, 'get', counting_get):
            with release_snapshot(self.crypto, self.public, self.ca.certificate, self.work,
                                  cache=cache, repositories={'host', 'not-published'}, require_all=False) as (_, snapshot):
                self.assertTrue((snapshot / 'host/pkg_summary.gz').is_file())
                self.assertFalse((snapshot / 'target/pkg_summary.gz').exists())
        self.assertTrue(any(path.endswith('/host/pkg_summary.gz') for path in requested))
        self.assertFalse(any(path.endswith('/target/pkg_summary.gz') for path in requested))
        self.assertEqual(len(requested), 3)  # current pointer, release envelope, selected index

    def test_repository_selector_reads_only_the_selected_signed_index(self):
        self.publish(self.release(extra_indexes=(('target', b'target index'),)))

        def select(release):
            self.assertTrue(any(a['path'] == 'target/pkg_summary.gz' for a in release['artifacts']))
            return ('target',)

        with release_snapshot(self.crypto, self.public, self.ca.certificate, self.work,
                              repositories=select) as (_, snapshot):
            self.assertEqual((snapshot / 'target/pkg_summary.gz').read_bytes(), b'target index')
            self.assertFalse((snapshot / 'host/pkg_summary.gz').exists())

    def test_partial_snapshot_keeps_neighbor_index_cache_and_strict_selection(self):
        self.publish(self.release(extra_indexes=(('target', b'target index'),)))
        cache = release_delivery.MetadataCache(self.work / 'cache' / 'metadata')
        with release_snapshot(self.crypto, self.public, self.ca.certificate, self.work, cache=cache):
            pass
        target_digest = hashlib.sha256(b'target index').hexdigest()
        target_entry = cache.root / target_digest
        self.assertEqual(target_entry.read_bytes(), b'target index')
        stale = cache.root / hashlib.sha256(b'stale').hexdigest()
        stale.write_bytes(b'stale')

        with release_snapshot(self.crypto, self.public, self.ca.certificate, self.work,
                              cache=cache, repositories={'host'}, require_all=False):
            pass
        self.assertTrue(target_entry.is_file())
        self.assertFalse(stale.exists())
        with self.assertRaisesRegex(SDKError, 'requested repository is not present'):
            with release_snapshot(self.crypto, self.public, self.ca.certificate, self.work,
                                  repositories=('not-published',), cache=cache):
                self.fail('strict repository selection accepted a missing repository')

    def test_private_snapshot_rejects_bad_signature_and_index_before_yield(self):
        pointer = self.publish(self.release())
        current = self.server.objects['/bucket/current.p7m']
        base = pointer['release']['path'].removesuffix('/release.p7m')
        index = '/bucket/' + base + '/host/pkg_summary.gz'
        original = self.server.objects[index]
        for key in ('/bucket/current.p7m', index):
            with self.subTest(key=key):
                self.server.objects[key] = b'corrupt'
                with self.assertRaises(SDKError):
                    with release_snapshot(self.crypto, self.public, self.ca.certificate, self.work):
                        self.fail('corrupt metadata was yielded')
                self.assertEqual(list(self.work.glob('.release-metadata-*')), [])
                self.server.objects[key] = current if key.endswith('current.p7m') else original

    def test_private_snapshot_retry_changed_and_unchanged_current_cleans_up(self):
        first = self.publish(self.release())
        old = self.server.objects['/bucket/current.p7m']
        self.publish(self.release('two'))
        read = self.public.read
        for status, changed in ((403, False), (403, True), (404, False), (404, True)):
            with self.subTest(status=status, changed=changed):
                calls = 0
                def switch(key, *args, **kwargs):
                    nonlocal calls
                    if key == 'current.p7m':
                        calls += 1
                        if calls == 1 or not changed:
                            return old, {}
                    if key == first['release']['path'] and status == 403:
                        raise release_delivery.HTTPStatusError(status, 'GET', key)
                    return read(key, *args, **kwargs)
                with patch.object(self.public, 'read', side_effect=switch):
                    if changed:
                        with release_snapshot(self.crypto, self.public, self.ca.certificate, self.work) as (release, snapshot):
                            self.assertEqual(release['release_id'], 'two')
                        self.assertFalse(snapshot.exists())
                    else:
                        with self.assertRaisesRegex(SDKError, f'HTTP {status}'):
                            with release_snapshot(self.crypto, self.public, self.ca.certificate, self.work):
                                self.fail('missing metadata was yielded')
                self.assertEqual(list(self.work.glob('.release-metadata-*')), [])

    def test_fetch_artifact_authenticated_atomic_replacement(self):
        self.publish(self.release())
        output = self.work / 'client.pyz'
        output.write_bytes(b'old-client')
        output.chmod(0o6750)
        old_inode = output.stat().st_ino
        result = fetch_artifact(self.crypto, self.public, self.ca.certificate, output, 'bootstrap')
        self.assertEqual(result['id'], 'bootstrap')
        self.assertEqual(output.read_bytes(), b'payload' * 1000)
        self.assertNotEqual(output.stat().st_ino, old_inode)
        self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o750)
        output.write_bytes(b'preserve-me')
        original = self.server.objects['/bucket/current/host/darwin-arm64/payload']
        for corrupt in (b'bad', b'x' * len(original)):
            self.server.objects['/bucket/current/host/darwin-arm64/payload'] = corrupt
            with self.assertRaises(SDKError):
                fetch_artifact(self.crypto, self.public, self.ca.certificate, output, 'bootstrap')
            self.assertEqual(output.read_bytes(), b'preserve-me')
        self.server.objects['/bucket/current/host/darwin-arm64/payload'] = original
        with self.assertRaises(SDKError):
            fetch_artifact(self.crypto, self.public, self.ca.certificate, output, 'missing')
        self.assertEqual(output.read_bytes(), b'preserve-me')
        current = self.server.objects['/bucket/current.p7m']
        self.server.objects['/bucket/current.p7m'] = b'invalid signed channel'
        with self.assertRaises(SDKError):
            fetch_artifact(self.crypto, self.public, self.ca.certificate, output, 'bootstrap')
        self.assertEqual(output.read_bytes(), b'preserve-me')
        self.server.objects['/bucket/current.p7m'] = current
        link = self.work / 'link.pyz'
        link.symlink_to(output)
        with self.assertRaises(SDKError):
            fetch_artifact(self.crypto, self.public, self.ca.certificate, link, 'bootstrap')
        self.assertEqual(output.read_bytes(), b'preserve-me')
        self.assertTrue(link.is_symlink())

    def os_update_release(self, name, *, generation=1, previous=None, selection=('boot', 'base', 'etc')):
        target = dict(arch='aarch64', triplet='aarch64--netbsd', abi='netbsd-11', runtime='libc++')
        directory = self.work / name
        directory.mkdir()
        records = []
        for role in ('boot', 'base', 'etc', 'comp'):
            data = ('OS ' + role).encode()
            path = role + '-v1.tar.xz'
            if previous is None:
                (directory / path).write_bytes(data)
            records.append(dict(id='set-' + role, kind='os-set', path=path, target=target, host=None,
                                depends=[], unpacked_size=len(data), licenses=['BSD']))
        descriptor = dict(schema='emberbsd.os-update.v1', profile='sample', generation=generation,
                          target=target, os_commit='e' * 40, sets={role: 'set-' + role for role in selection})
        if generation:
            data = json_bytes(descriptor)
            path = f'os-update-sample-g{generation}.json'
            (directory / path).write_bytes(data)
            records.append(dict(id='os-update-sample', kind='os-set', path=path, host=None, target=target,
                                depends=list(descriptor['sets'].values()), unpacked_size=len(data), licenses=['BSD']))
        draft = dict(schema='emberbsd.release.v1', release_id=name, created_at=int(time.time()),
                     sources={k: 'a' * 40 for k in ('os', 'ports', 'sdk')}, artifacts=records)
        output = directory / 'release.p7m'
        seal_release(self.crypto, json_bytes(draft), directory, self.signer, self.ca.certificate,
                     output, reuse_current=previous)
        return output, descriptor

    def test_os_update_sparse_publication_and_native_client(self):
        initial, _ = self.os_update_release('initial', generation=0)
        self.publish(initial)
        snapshot = self.work / 'current'
        fetch_release(self.crypto, self.public, self.ca.certificate, snapshot)
        candidate, descriptor = self.os_update_release('candidate', previous=snapshot / 'release.p7m',
                                                        selection=('boot', 'base', 'etc', 'comp'))
        previous_hash = self.current_digest()
        with patch.object(self.store, 'put', wraps=self.store.put) as uploads:
            publish_release(self.crypto, self.store, self.public, candidate, self.signer, self.ca.certificate,
                            reuse_current=True, expected_current=previous_hash)
            calls = [call.args[0] for call in uploads.call_args_list]
        self.assertFalse(any(key.endswith('.tar.xz') for key in calls))
        self.assertTrue(any(key.endswith('os-update-sample-g1.json') for key in calls))
        config = dict(schema='emberbsd.sdk-client.v1', host_prefix=os.environ['EMBERBSD_TEST_HOST_PREFIX'],
                      url=self.url + '/bucket', trust_root=str(self.ca.certificate),
                      state_dir=str(self.work / 'state'), cache_dir=str(self.work / 'cache'),
                      repositories={'device': dict(target=descriptor['target'], install_mode='native',
                                                   os_version='11.0', prefix='/usr/pkg', pkgdb='/usr/pkg/pkgdb')})
        self.enterContext(patch('emberbsd_sdk.package_install.platform',
                                SimpleNamespace(system=lambda: 'NetBSD', release=lambda: '11.1')))
        self.enterContext(patch('emberbsd_sdk.package_install.native_cpu', return_value='aarch64'))
        output = self.work / 'download'
        options = ['fetch-os-update', '--os-profile', 'sample', '--output', str(output)]
        for floor in ('1', '2', '0'):
            expected = 0 if floor == '0' else 3
            with patch.object(sys, 'stdout', SimpleNamespace(buffer=io.BytesIO())) as stdout:
                self.assertEqual(client_entry.main([*options, '--after', floor], default_config=config), expected)
                self.assertEqual(json.loads(stdout.buffer.getvalue()), descriptor)
            self.assertEqual(output.exists(), expected == 0)
        self.assertEqual(output.stat().st_mode & 0o777, 0o700)
        self.assertEqual(json.loads((output / 'update.json').read_bytes()), descriptor)
        self.assertEqual((output / 'release.p7m').read_bytes(), candidate.read_bytes())
        self.assertEqual((output / 'current.p7m').read_bytes(), self.server.objects['/bucket/current.p7m'])
        for role in descriptor['sets']:
            self.assertEqual((output / (role + '.tar.xz')).read_bytes(), ('OS ' + role).encode())
        with patch.object(sys, 'stderr', io.StringIO()):
            self.assertEqual(client_entry.main([*options, '--after', '0'], default_config=config), 1)
            config['repositories']['device']['target'] = dict(descriptor['target'], abi='other')
            self.assertEqual(client_entry.main([*options, '--after', '2'], default_config=config), 1)
        self.assertFalse((self.work / 'state').exists())
        self.assertFalse((self.work / 'cache').exists())

    def test_os_update_uses_one_snapshot_and_fails_before_publication(self):
        envelope, descriptor = self.os_update_release('first')
        self.publish(envelope)
        output = self.work / 'download'
        args = self.crypto, self.public, self.ca.certificate, output, 'sample', 0, descriptor['target']
        pointer = self.server.objects['/bucket/current.p7m']
        fetch = self.public.verify
        def rotate_after_descriptor(key, *args, **kwargs):
            fetch(key, *args, **kwargs)
            if key.endswith('.json'):
                self.server.objects['/bucket/current.p7m'] = b'changed while reading'
        with patch.object(self.public, 'verify', side_effect=rotate_after_descriptor):
            self.assertEqual(release_delivery.fetch_os_update(*args), (descriptor, True))
        self.assertFalse((output / 'comp.tar.xz').exists())
        self.assertEqual((output / 'current.p7m').read_bytes(), pointer)
        self.server.objects['/bucket/current.p7m'] = pointer
        args = (*args[:3], self.work / 'rejected', *args[4:])
        for filename in ('os-update-sample-g1.json', 'etc-v1.tar.xz'):
            key = '/bucket/current/target/aarch64/' + filename
            with self.subTest(file=filename), patch.dict(self.server.objects, {key: b'invalid'}):
                with self.assertRaises(SDKError):
                    release_delivery.fetch_os_update(*args)
                self.assertFalse(args[3].exists())
                self.assertFalse(list(self.work.glob('.os-update-*')))

    def test_os_update_generation_cannot_replace_a_published_selection(self):
        current, _ = self.os_update_release('first', generation=2)
        self.publish(current)
        saved = self.current_digest()
        for generation in (1, 2):
            next_release, _ = self.os_update_release('change-' + str(generation), generation=generation,
                                                     selection=('boot', 'base', 'etc', 'comp'))
            with self.assertRaisesRegex(SDKError, 'generation'):
                self.publish(next_release)
            self.assertEqual(self.current_digest(), saved)

    def next_os_generation(self, source, directory, current, *, deltas=('index', 'pack')):
        """Add generation 2 of the changed sets to the artifacts of SOURCE."""
        source['artifacts'] = [a for a in source['artifacts'] if a['id'] != 'os-update-sample']
        record = json.loads((current.parent / 'os-update-sample-g1.json').read_bytes())
        data = json_bytes(dict(record, generation=2))
        path = 'os-update-sample-g2.json'
        (directory / path).write_bytes(data)
        source['artifacts'].append(dict(id='os-update-sample', target=record['target'], host=None,
                                        path=path, kind='os-set', depends=list(record['sets'].values()),
                                        unpacked_size=len(data), licenses=['BSD']))
        for part in deltas:
            path = 'base-v2.delta-' + part
            (directory / path).write_bytes(b'delta ' + part.encode())
            source['artifacts'].append(dict(id='set-base-delta-' + part, target=record['target'], host=None,
                                            path=path, kind='os-set', depends=[], unpacked_size=1,
                                            licenses=['BSD']))

    def test_sparse_os_update_keeps_member_identity_until_generation_advances(self):
        current, _ = self.os_update_release('current')
        self.publish(current)
        source = parse_release(self.crypto.verify_cms(current.read_bytes(), self.ca.certificate))
        sparse = self.work / 'sparse'
        sparse.mkdir()
        source['release_id'] = 'changed'
        member = next(a for a in source['artifacts'] if a['id'] == 'set-base')
        member['path'] = 'base-v2.tar.xz'
        (sparse / member['path']).write_bytes(b'changed base')
        with self.assertRaisesRegex(SDKError, 'new generation'):
            seal_release(self.crypto, json_bytes(source), sparse, self.signer, self.ca.certificate,
                         sparse / 'release.p7m', reuse_current=current)
        self.assertFalse((sparse / 'release.p7m').exists())
        self.next_os_generation(source, sparse, current)
        output = sparse / 'release.p7m'
        seal_release(self.crypto, json_bytes(source), sparse, self.signer, self.ca.certificate,
                     output, reuse_current=current)
        publish_release(self.crypto, self.store, self.public, output, self.signer, self.ca.certificate,
                        reuse_current=True, expected_current=self.current_digest())
        result = self.work / 'next'
        value, staged = release_delivery.fetch_os_update(self.crypto, self.public, self.ca.certificate,
                                                         result, 'sample', 1, member['target'])
        self.assertTrue(staged)
        self.assertEqual(value['generation'], 2)
        self.assertEqual((result / 'base.tar.xz').read_bytes(), b'changed base')

    def test_a_new_os_generation_needs_the_delta_of_each_changed_set(self):
        current, _ = self.os_update_release('current')
        self.publish(current)
        saved = self.current_digest()
        published = parse_release(self.crypto.verify_cms(current.read_bytes(), self.ca.certificate))

        def candidate(name, **options):
            source = json.loads(json.dumps(published))
            source['release_id'] = name
            directory = self.work / name
            directory.mkdir()
            next(a for a in source['artifacts'] if a['id'] == 'set-base')['path'] = 'base-v2.tar.xz'
            (directory / 'base-v2.tar.xz').write_bytes(b'changed base')
            self.next_os_generation(source, directory, current, **options)
            return source, directory

        source, directory = candidate('without', deltas=())
        with self.assertRaisesRegex(SDKError, 'no delta records'):
            seal_release(self.crypto, json_bytes(source), directory, self.signer, self.ca.certificate,
                         directory / 'release.p7m', reuse_current=current)
        self.assertFalse((directory / 'release.p7m').exists())
        # A draft that was sealed without the published release meets the publisher.
        for role in ('boot', 'etc'):
            (directory / f'{role}-v1.tar.xz').write_bytes(('OS ' + role).encode())
        source['artifacts'] = [a for a in source['artifacts'] if a['id'] != 'set-comp']
        seal_release(self.crypto, json_bytes(source), directory, self.signer, self.ca.certificate,
                     directory / 'release.p7m')
        before = dict(self.server.objects)
        with self.assertRaisesRegex(SDKError, 'no delta records'):
            self.publish(directory / 'release.p7m')
        self.assertEqual(self.server.objects, before)

        source, directory = candidate('complete')
        complete = directory / 'release.p7m'
        seal_release(self.crypto, json_bytes(source), directory, self.signer, self.ca.certificate,
                     complete, reuse_current=current)
        pack = '/bucket/current/target/aarch64/base-v2.delta-pack'
        put = self.store.put

        def lose_the_pack(key, *args, **kwargs):
            if not key.endswith('.delta-pack'):
                return put(key, *args, **kwargs)

        with patch.object(self.store, 'put', side_effect=lose_the_pack), self.assertRaises(SDKError):
            publish_release(self.crypto, self.store, self.public, complete, self.signer, self.ca.certificate,
                            reuse_current=True, expected_current=saved)
        self.assertNotIn(pack, self.server.objects)
        self.assertEqual(self.current_digest(), saved)
        publish_release(self.crypto, self.store, self.public, complete, self.signer, self.ca.certificate,
                        reuse_current=True, expected_current=saved)
        self.assertNotEqual(self.current_digest(), saved)
        self.assertIn(pack, self.server.objects)

        # A later release reuses the records.  A pack that left the server stops it.
        saved = self.current_digest()
        later = self.work / 'later'
        later.mkdir()
        source['release_id'] = 'later'
        output = later / 'release.p7m'
        (later / 'os-update-sample-g2.json').write_bytes((directory / 'os-update-sample-g2.json').read_bytes())
        seal_release(self.crypto, json_bytes(source), later, self.signer, self.ca.certificate,
                     output, reuse_current=complete)
        del self.server.objects[pack]
        with self.assertRaises(SDKError):
            publish_release(self.crypto, self.store, self.public, output, self.signer, self.ca.certificate,
                            reuse_current=True, expected_current=saved)
        self.assertEqual(self.current_digest(), saved)

    def test_fetch_artifact_in_an_image_build_directory(self):
        self.publish(self.release())
        # OS ember/image/package-updates.py installs the client in a 0755
        # libexec below a private work directory on the build volume.
        volume = self.work / 'build'
        volume.mkdir()
        volume.chmod(0o775 if os.geteuid() else 0o755)
        work = volume / 'private'
        work.mkdir(mode=0o700)
        libexec = work / 'root/usr/local/libexec'
        libexec.mkdir(parents=True)
        libexec.chmod(0o755)
        output = libexec / 'ember-sdk.pyz'
        fetch_artifact(self.crypto, self.public, self.ca.certificate, output, 'bootstrap')
        self.assertEqual(output.read_bytes(), b'payload' * 1000)
        libexec.chmod(0o777)
        with self.assertRaisesRegex(SDKError, 'artifact.*directory'):
            fetch_artifact(self.crypto, self.public, self.ca.certificate, output, 'bootstrap')
        self.assertFalse((libexec / 'ember-sdk.pyz.sdk-lock').exists())

    def test_fetch_artifact_detects_a_moved_destination_directory(self):
        self.publish(self.release())
        destination = self.work / 'download'
        destination.mkdir()
        previous = self.work / 'previous'
        verify = self.public.verify
        def move_after_download(key, *args, **kwargs):
            value = verify(key, *args, **kwargs)
            if key.endswith('/payload'):
                destination.rename(previous)
                destination.mkdir()
            return value
        with patch.object(self.public, 'verify', side_effect=move_after_download), self.assertRaisesRegex(
                SDKError, 'directory changed'):
            fetch_artifact(self.crypto, self.public, self.ca.certificate, destination / 'out', 'bootstrap')
        self.assertEqual(list(previous.iterdir()), [])
        self.assertEqual(list(destination.iterdir()), [])

    def test_client_fetches_one_os_set_without_package_state(self):
        target = dict(arch='aarch64', triplet='aarch64--netbsd', abi='netbsd-11', runtime='libc++')
        payload = b'boot set'
        publish_release(self.crypto, self.store, self.public, self.release(payload=payload, target=target),
                        self.signer, self.ca.certificate, prefix='device')
        config = dict(schema='emberbsd.sdk-client.v1', host_prefix=os.environ['EMBERBSD_TEST_HOST_PREFIX'],
                      url=self.url + '/bucket', url_prefix='device', trust_root=str(self.ca.certificate),
                      state_dir=str(self.work / 'state'), cache_dir=str(self.work / 'cache'),
                      repositories={'netbsd-aarch64': dict(target=target, os_version='11.0',
                          sysroot=str(self.work / 'sysroot'), prefix='/usr/pkg', pkgdb='/usr/pkg/pkgdb')})
        output = self.work / 'boot.tar.xz'
        args = ['fetch-artifact', '--artifact', 'os-boot', '--output', str(output)]
        stdout = io.BytesIO()
        with patch.object(sys, 'stdout', SimpleNamespace(buffer=stdout)):
            self.assertEqual(client_entry.main(args, default_config=config), 0)
        self.assertEqual(json.loads(stdout.getvalue())['target'], target)
        self.assertEqual(output.read_bytes(), payload)
        self.server.objects['/bucket/device/current/target/aarch64/payload'] = b'corrupt!'
        for extra, error in (([], 'bytes differ'), (['--target', 'amd64'], 'takes only')):
            with self.subTest(extra=extra), patch.object(sys, 'stderr', io.StringIO()) as stderr:
                self.assertEqual(client_entry.main(args + extra, default_config=config), 1)
                self.assertIn(error, stderr.getvalue())
                self.assertEqual(output.read_bytes(), payload)
        for name in ('sysroot', 'state', 'cache'):
            self.assertFalse((self.work / name).exists())

    def test_fetch_artifact_busy_lock_preserves_output(self):
        self.publish(self.release())
        output = self.work / 'client.pyz'
        output.write_bytes(b'old-client')
        from emberbsd_sdk.package_cache import directory_lock
        with directory_lock(self.work / 'client.pyz.sdk-lock'):
            with self.assertRaisesRegex(SDKError, 'writer is busy'):
                fetch_artifact(self.crypto, self.public, self.ca.certificate, output, 'bootstrap')
        self.assertEqual(output.read_bytes(), b'old-client')

    def test_fetch_artifact_directory_sync_failure_reports_commit(self):
        self.publish(self.release())
        output = self.work / 'client.pyz'
        output.write_bytes(b'old-client')
        real_fsync = os.fsync
        def fail_directory(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError('fixture sync failure')
            return real_fsync(fd)
        # Metadata publication syncs directories first; inject only after the
        # selected artifact's verified bytes have been written.
        verify = self.public.verify
        def inject_after_payload(key, *args, **kwargs):
            result = verify(key, *args, **kwargs)
            if key.endswith('/payload'):
                self.sync_patch = patch('emberbsd_sdk.release_delivery.os.fsync', side_effect=fail_directory)
                self.sync_patch.start()
                self.addCleanup(self.sync_patch.stop)
            return result
        with patch.object(self.public, 'verify', side_effect=inject_after_payload):
            with self.assertRaisesRegex(SDKError, 'artifact installed, but output directory sync failed'):
                fetch_artifact(self.crypto, self.public, self.ca.certificate, output, 'bootstrap')
        self.assertEqual(output.read_bytes(), b'payload' * 1000)

    def test_failed_upload_does_not_advance_channel(self):
        self.publish(self.release())
        pointer = self.server.objects['/bucket/current.p7m']
        new = self.release('two')
        original = self.store.put
        def fail(key, *args, **kwargs):
            if key.endswith('/host/pkg_summary.gz'):
                raise SDKError('interrupted upload')
            return original(key, *args, **kwargs)
        with patch.object(self.store, 'put', side_effect=fail), self.assertRaises(SDKError):
            self.publish(new)
        self.assertEqual(self.server.objects['/bucket/current.p7m'], pointer)
        self.assertEqual(self.server.objects['/bucket/current.p7m'], pointer)
        self.assertNotIn('generation', self.publish(new))

    def test_stale_candidate_does_not_replace_a_newer_current(self):
        first = self.release()
        publish_release(self.crypto, self.store, self.public, first, self.signer,
                        self.ca.certificate, expected_current='absent')
        # Reuse the immutable payload key with identical bytes; this test covers
        # snapshot rejection rather than a changed package version.
        new = self.release('two', b'payload' * 1000)
        before = dict(self.server.objects)
        with self.assertRaisesRegex(SDKError, 'current changed'):
            publish_release(self.crypto, self.store, self.public, new, self.signer,
                            self.ca.certificate, expected_current='absent')
        self.assertEqual(self.server.objects, before)
        self.assertNotIn('generation', publish_release(self.crypto, self.store, self.public, new, self.signer,
                                       self.ca.certificate, expected_current=self.current_digest()))

    def test_sparse_publish_checks_remote_size_before_changing_current(self):
        first = self.release()
        self.publish(first)
        sparse = self.sparse_release('bad-reused-size', first)
        expected = self.current_digest()
        self.server.objects['/bucket/current/host/darwin-arm64/payload'] = b'x'
        with self.assertRaisesRegex(SDKError, 'reused current object size differs'):
            publish_release(self.crypto, self.store, self.public, sparse, self.signer,
                            self.ca.certificate, expected_current=expected, reuse_current=True)
        self.assertEqual(self.current_digest(), expected)

    def test_sparse_publish_reuses_exact_current_without_reading_payloads(self):
        first = self.release()
        self.publish(first)
        sparse = self.sparse_release('sparse', first)
        original_verify = self.public.verify
        verified = []
        def track(key, *args, **kwargs):
            verified.append(key)
            return original_verify(key, *args, **kwargs)
        with patch.object(self.public, 'verify', side_effect=track):
            result = publish_release(self.crypto, self.store, self.public, sparse, self.signer,
                                     self.ca.certificate, expected_current=self.current_digest(), reuse_current=True)
        self.assertNotIn('generation', result)
        self.assertNotIn('current/host/darwin-arm64/payload', verified)
        self.assertEqual(publish_release(self.crypto, self.store, self.public, sparse, self.signer,
                                         self.ca.certificate, expected_current=self.current_digest(),
                                         reuse_current=True), result)
        self.assertEqual(self.public.head('current/host/darwin-arm64/payload')['content-length'],
                         str(len(b'payload' * 1000)))

    def _sparse_addition(self, name):
        first = self.release()
        self.publish(first)
        with patch.object(self.crypto, 'verify_package'):
            sparse = self.sparse_release(name, first,
                                         extra=('newpkg-1.0.tgz', b'signed package fixture'))
        return sparse

    def test_sparse_retry_same_snapshot_after_current_verify_failure(self):
        sparse = self._sparse_addition('current-verify-retry')
        expected = self.current_digest()
        self.server.objects['/bucket/current/obsolete.bin'] = b'obsolete'
        original_verify = self.public.verify
        failed = False

        def fail_once(key, *args, **kwargs):
            nonlocal failed
            if key == 'current.p7m' and not failed:
                failed = True
                raise SDKError('injected current verification failure')
            return original_verify(key, *args, **kwargs)

        with patch.object(self.crypto, 'verify_package'), \
                patch.object(self.public, 'verify', side_effect=fail_once):
            with self.assertRaisesRegex(SDKError, 'injected current verification failure'):
                publish_release(self.crypto, self.store, self.public, sparse, self.signer,
                                self.ca.certificate, expected_current=expected, reuse_current=True)
        committed = self.server.objects['/bucket/current.p7m']
        with patch.object(self.crypto, 'verify_package'):
            retried = publish_release(self.crypto, self.store, self.public, sparse, self.signer,
                                      self.ca.certificate, expected_current=expected, reuse_current=True)
        self.assertNotIn('generation', retried)
        self.assertEqual(self.server.objects['/bucket/current.p7m'], committed)
        self.assertNotIn('/bucket/current/obsolete.bin', self.server.objects)

    def test_sparse_retry_same_snapshot_after_cleanup_failure(self):
        sparse = self._sparse_addition('current-cleanup-retry')
        expected = self.current_digest()
        self.server.objects['/bucket/current/obsolete.bin'] = b'obsolete'
        with patch.object(release_delivery, '_clean_current',
                          side_effect=SDKError('injected cleanup failure')), \
                patch.object(self.crypto, 'verify_package'):
            with self.assertRaisesRegex(SDKError, 'injected cleanup failure'):
                publish_release(self.crypto, self.store, self.public, sparse, self.signer,
                                self.ca.certificate, expected_current=expected, reuse_current=True)
        committed = self.server.objects['/bucket/current.p7m']
        with patch.object(self.crypto, 'verify_package'):
            retried = publish_release(self.crypto, self.store, self.public, sparse, self.signer,
                                      self.ca.certificate, expected_current=expected, reuse_current=True)
        self.assertNotIn('generation', retried)
        self.assertEqual(self.server.objects['/bucket/current.p7m'], committed)
        self.assertNotIn('/bucket/current/obsolete.bin', self.server.objects)

    def test_identical_release_refresh_does_not_bypass_snapshot_check(self):
        release = self.release()
        self.publish(release)
        before = dict(self.server.objects)
        with self.assertRaisesRegex(SDKError, 'current changed'):
            publish_release(self.crypto, self.store, self.public, release, self.signer,
                            self.ca.certificate, expected_current='absent', refresh=True)
        self.assertEqual(self.server.objects, before)

    def test_identical_expired_release_does_not_bypass_snapshot_check(self):
        release = self.release()
        with patch.object(release_delivery.time, 'time', return_value=100000):
            publish_release(self.crypto, self.store, self.public, release, self.signer,
                            self.ca.certificate, ttl=1, expected_current='absent')
        before = dict(self.server.objects)
        with self.assertRaisesRegex(SDKError, 'current changed'):
            publish_release(self.crypto, self.store, self.public, release, self.signer,
                            self.ca.certificate, expected_current='absent')
        self.assertEqual(self.server.objects, before)

    def test_identical_retry_expiring_during_publish_does_not_advance_pointer(self):
        release = self.release()
        base = int(time.time())
        with patch.object(release_delivery, 'time', SimpleNamespace(time=lambda: base)):
            first = publish_release(self.crypto, self.store, self.public, release, self.signer,
                                    self.ca.certificate, ttl=60)
        pointer = self.server.objects['/bucket/current.p7m']
        self.assertNotIn('generation', first)

        reads = 0
        def advancing_clock():
            nonlocal reads
            reads += 1
            return base + 30 if reads <= 2 else base + 61

        current_puts = []
        original_put = self.store.put
        def count_current_put(key, *args, **kwargs):
            if key == 'current.p7m':
                current_puts.append(key)
            return original_put(key, *args, **kwargs)

        with patch.object(release_delivery, 'time', SimpleNamespace(time=advancing_clock)), \
                patch.object(self.store, 'put', side_effect=count_current_put):
            with self.assertRaisesRegex(SDKError, 'current changed'):
                publish_release(self.crypto, self.store, self.public, release, self.signer,
                                self.ca.certificate, expected_current='absent')

        self.assertGreaterEqual(reads, 3)
        self.assertEqual(current_puts, [])
        self.assertEqual(self.server.objects['/bucket/current.p7m'], pointer)

    def test_sparse_publish_rejects_unknown_or_changed_missing_record(self):
        first = self.release()
        self.publish(first)
        sparse = self.sparse_release('sparse-mismatch', first)
        content = self.crypto.verify_cms(sparse.read_bytes(), self.ca.certificate)
        candidate = parse_release(content)
        candidate['artifacts'][0]['unpacked_size'] += 1
        sparse.write_bytes(self.crypto.sign_cms(json_bytes(candidate), self.signer,
                                                self.ca.certificate))
        with self.assertRaisesRegex(SDKError, 'not an exact current match'):
            publish_release(self.crypto, self.store, self.public, sparse, self.signer,
                            self.ca.certificate, expected_current=self.current_digest(), reuse_current=True)

    def test_sparse_publish_requires_snapshot_and_existing_object(self):
        first = self.release()
        self.publish(first)
        sparse = self.sparse_release('sparse', first)
        with self.assertRaisesRegex(SDKError, 'requires --expected-current'):
            publish_release(self.crypto, self.store, self.public, sparse, self.signer,
                            self.ca.certificate, reuse_current=True)
        self.server.objects.pop('/bucket/current/host/darwin-arm64/payload')
        with self.assertRaisesRegex(SDKError, 'HTTP 404'):
            publish_release(self.crypto, self.store, self.public, sparse, self.signer,
                            self.ca.certificate, expected_current=self.current_digest(), reuse_current=True)

    def test_sparse_publish_refuses_stale_snapshot_before_reuse(self):
        first = self.release()
        publish_release(self.crypto, self.store, self.public, first, self.signer,
                        self.ca.certificate, expected_current='absent')
        sparse = self.sparse_release('sparse-stale', first)
        expected = self.current_digest()
        publish_release(self.crypto, self.store, self.public, self.release('intervening'),
                        self.signer, self.ca.certificate, expected_current=self.current_digest())
        before = dict(self.server.objects)
        with self.assertRaisesRegex(SDKError, 'current changed'):
            publish_release(self.crypto, self.store, self.public, sparse, self.signer,
                            self.ca.certificate, expected_current=expected, reuse_current=True)
        self.assertEqual(self.server.objects, before)

    def test_sparse_publish_verifies_new_local_package(self):
        first = self.release()
        self.publish(first)
        with patch.object(self.crypto, 'verify_package') as verifier:
            sparse = self.sparse_release('sparse-package', first,
                                         extra=('newpkg-1.0.tgz', b'signed package fixture'))
            publish_release(self.crypto, self.store, self.public, sparse, self.signer,
                            self.ca.certificate, expected_current=self.current_digest(), reuse_current=True)
        verifier.assert_called()

    def test_sparse_publish_refuses_new_payload_disappearing_after_preflight(self):
        first = self.release()
        self.publish(first)
        payload = b'signed package fixture'
        with patch.object(self.crypto, 'verify_package'):
            sparse = self.sparse_release('sparse-race', first,
                                         extra=('newpkg-1.0.tgz', payload))
        key = '/bucket/current/host/darwin-arm64/newpkg-1.0.tgz'
        self.server.objects[key] = payload
        pointer = self.server.objects['/bucket/current.p7m']
        original = release_delivery._verify_sparse_local
        def remove_new_payload(*args):
            reusable = original(*args)
            (sparse.parent / 'newpkg-1.0.tgz').unlink()
            return reusable
        with patch.object(release_delivery, '_verify_sparse_local', side_effect=remove_new_payload), \
                patch.object(self.crypto, 'verify_package'):
            with self.assertRaisesRegex(SDKError, 'disappeared before upload: new-package'):
                publish_release(self.crypto, self.store, self.public, sparse, self.signer,
                                self.ca.certificate, expected_current=self.current_digest(), reuse_current=True)
        self.assertEqual(self.server.objects['/bucket/current.p7m'], pointer)

    def test_release_identity_cannot_change(self):
        release = self.release()
        pointer = self.publish(release)
        other = self.release('other', b'different')
        # Change the signed ID but keep a complete, valid new manifest.
        from emberbsd_sdk.release_catalog import parse_release
        value = parse_release(self.crypto.verify_cms(other.read_bytes(), self.ca.certificate))
        value['release_id'] = 'one'
        other.write_bytes(self.crypto.sign_cms(json_bytes(value), self.signer, self.ca.certificate))
        with self.assertRaises(SDKError):
            self.publish(other)
        self.assertEqual(self.server.objects['/bucket/' + pointer['release']['path']], release.read_bytes())

    def test_competing_channel_writer_is_not_overwritten(self):
        self.publish(self.release())
        second = self.release('two')
        original = self.store.put
        winner = b'another writer changed the object'
        def race(key, *args, **kwargs):
            if key == 'current.p7m':
                self.server.objects['/bucket/' + key] = winner
            return original(key, *args, **kwargs)
        with patch.object(self.store, 'put', side_effect=race), self.assertRaises(SDKError):
            self.publish(second)
        self.assertEqual(self.server.objects['/bucket/current.p7m'], winner)

    def test_modified_index_fails_before_client_state(self):
        pointer = self.publish(self.release())
        base = pointer['release']['path'].removesuffix('/release.p7m')
        self.server.objects['/bucket/' + base + '/host/pkg_summary.gz'] = b'changed index'
        with self.assertRaises(SDKError):
            self.fetch()
        self.assertFalse((self.work / 'state.json').exists())
        self.assertFalse((self.work / 'snapshot').exists())

    def test_fetch_has_no_persistent_floor_but_rejects_corrupt_manifest(self):
        pointer = self.publish(self.release())
        original = dict(self.server.objects)
        self.fetch()
        publish_release(self.crypto, self.store, self.public, self.release('two'),
                        self.signer, self.ca.certificate, expected_current=self.current_digest())
        self.fetch('second-snapshot')
        # Authentic, unexpired old data is allowed; freshness comes from the
        # selected HTTPS repository, not a local global sequence counter.
        self.server.objects.clear()
        self.server.objects.update(original)
        self.fetch('older-snapshot')
        self.assertFalse((self.work / 'state.json').exists())
        self.server.objects['/bucket/' + pointer['release']['path']] = b'invalid envelope'
        with self.assertRaises(SDKError):
            self.fetch('corrupted')
        self.assertFalse((self.work / 'corrupted').exists())

    def test_indexes_are_streamed_without_cms_envelope_size_limit(self):
        size = 17 * 1024 * 1024
        self.publish(self.release(index=b'i' * size))
        self.fetch()
        self.assertEqual((self.work / 'snapshot/host/pkg_summary.gz').stat().st_size, size)

    def test_channel_expiring_during_verification_is_refreshed(self):
        release = self.release()
        first = publish_release(self.crypto, self.store, self.public, release, self.signer,
                                self.ca.certificate, ttl=60)
        clock = [first['issued_at']]
        verify = self.public.verify
        def advance(*args, **kwargs):
            clock[0] = first['issued_at'] + 120
            return verify(*args, **kwargs)
        with patch('emberbsd_sdk.release_delivery.time.time', side_effect=lambda: clock[0]), \
                patch.object(self.public, 'verify', side_effect=advance):
            second = self.publish(release)
        self.assertNotIn('generation', second)
        self.assertEqual(second['issued_at'], clock[0])

    def test_expired_previous_signer_has_explicit_publisher_recovery(self):
        old = self.crypto.issue_signer(self.ca, self.work / 'short-signer', days=1)
        first = publish_release(self.crypto, self.store, self.public, self.release(), old,
                                self.ca.certificate)
        release = self.release('two')
        future = int(time.time()) + 2 * 86400
        verify = self.crypto.verify_cms
        def at_future(data, root, *, now=None):
            return verify(data, root, now=future if now is None else now)
        with patch.object(self.crypto, 'verify_cms', side_effect=at_future), \
                patch('emberbsd_sdk.release_delivery.time.time', return_value=future):
            with self.assertRaises(SDKError):
                self.publish(release)
            second = publish_release(self.crypto, self.store, self.public, release, self.signer,
                self.ca.certificate, previous_channel_time=first['issued_at'])
        self.assertNotIn('generation', second)


class PublicationRetryTests(unittest.TestCase):
    """Exercise recovery in ordinary CI; CMS is an explicit test double.

    The conditional HTTP store, inventory hashes, publication lock and channel
    state machine are real. DeliveryTests separately covers native CMS/tools.
    """
    release = DeliveryTests.release
    sparse_release = DeliveryTests.sparse_release

    def setUp(self):
        http_fixture.HTTPTests.setUp(self)
        self.temporary = tempfile.TemporaryDirectory(prefix='publication-retry-')
        self.addCleanup(self.temporary.cleanup)
        self.root = self.work = Path(self.temporary.name)
        from types import SimpleNamespace
        from unittest.mock import Mock
        marker = b'fixture-cms\0'
        def verify(envelope, trust, **kwargs):
            if not envelope.startswith(marker):
                raise SDKError('unauthenticated fixture envelope')
            return envelope[len(marker):]
        self.crypto = Mock()
        self.crypto.sign_cms.side_effect = lambda data, *_: marker + data
        self.crypto.verify_cms.side_effect = verify
        self.signer = object()
        self.ca = SimpleNamespace(certificate=object())

    current_digest = DeliveryTests.current_digest

    def publish(self, release, expected_current='absent', **kwargs):
        return publish_release(self.crypto, self.store, self.public, release, self.signer,
                               self.ca.certificate, expected_current=expected_current, **kwargs)

    fetch = DeliveryTests.fetch
    test_fetch_has_no_persistent_floor_but_rejects_corrupt_manifest = (
        DeliveryTests.test_fetch_has_no_persistent_floor_but_rejects_corrupt_manifest)

    def test_stale_digest_rejects_a_different_candidate_before_upload(self):
        first = self.release()
        self.publish(first)
        expected = self.current_digest()
        self.publish(self.release('intervening'), expected)
        candidate = self.release('stale-candidate')
        before = dict(self.server.objects)
        with patch.object(release_delivery, '_immutable') as upload:
            with self.assertRaisesRegex(SDKError, 'current changed'):
                self.publish(candidate, expected)
        upload.assert_not_called()
        self.assertEqual(self.server.objects, before)

    def test_invalid_expected_current_rejected_before_io(self):
        release = self.release()
        for invalid in (0, True, '', 'A' * 64, 'a' * 63, 'unknown'):
            with self.subTest(expected=invalid), patch.object(self.store, 'put') as put:
                with self.assertRaisesRegex(SDKError, 'expected current SHA256'):
                    self.publish(release, invalid)
                put.assert_not_called()

    def test_exact_retry_keeps_pointer_and_does_not_sign(self):
        release = self.release()
        first = self.publish(release)
        before = dict(self.server.objects)
        self.crypto.sign_cms.reset_mock()
        self.assertEqual(self.publish(release), first)
        self.assertEqual(self.server.objects, before)
        self.crypto.sign_cms.assert_not_called()

    def test_retry_after_lost_switch_acknowledgement(self):
        release = self.release()
        put = self.store.put
        def lose_ack(key, *args, **kwargs):
            put(key, *args, **kwargs)
            if key == 'current.p7m':
                raise SDKError('lost switch acknowledgement')
        with patch.object(self.store, 'put', side_effect=lose_ack):
            with self.assertRaisesRegex(SDKError, 'lost switch acknowledgement'):
                self.publish(release)
        before = dict(self.server.objects)
        self.assertNotIn('generation', self.publish(release))
        self.assertEqual(self.server.objects, before)

    def test_retry_after_upload_failure_keeps_original_snapshot_expectation(self):
        release = self.release()
        put = self.store.put
        def fail_index(key, *args, **kwargs):
            if key.endswith('/host/pkg_summary.gz'):
                raise SDKError('index upload interrupted')
            return put(key, *args, **kwargs)
        with patch.object(self.store, 'put', side_effect=fail_index):
            with self.assertRaisesRegex(SDKError, 'index upload interrupted'):
                self.publish(release)
        self.assertNotIn('/bucket/current.p7m', self.server.objects)
        self.assertNotIn('generation', self.publish(release))

    def test_retry_after_public_channel_verification_failure(self):
        release = self.release()
        verify = self.public.verify
        def fail(key, *args, **kwargs):
            if key == 'current.p7m':
                raise SDKError('public verification interrupted')
            return verify(key, *args, **kwargs)
        with patch.object(self.public, 'verify', side_effect=fail):
            with self.assertRaisesRegex(SDKError, 'verification interrupted'):
                self.publish(release)
        pointer = self.server.objects['/bucket/current.p7m']
        self.assertNotIn('generation', self.publish(release))
        self.assertEqual(self.server.objects['/bucket/current.p7m'], pointer)

    def test_sparse_retry_finishes_interrupted_cleanup(self):
        first = self.release()
        self.publish(first)
        sparse = self.sparse_release('addition', first)
        expected = self.current_digest()
        obsolete = ('/bucket/current/abandoned-a', '/bucket/current/abandoned-b')
        for key in obsolete:
            self.server.objects[key] = b'abandoned upload'
        delete = self.store.delete
        def interrupt_cleanup(key):
            if key == 'current/abandoned-b':
                raise SDKError('cleanup interrupted')
            return delete(key)
        with patch.object(self.store, 'delete', side_effect=interrupt_cleanup):
            with self.assertRaisesRegex(SDKError, 'cleanup interrupted'):
                self.publish(sparse, expected, reuse_current=True)
        self.assertNotIn(obsolete[0], self.server.objects)
        self.assertIn(obsolete[1], self.server.objects)
        pointer = self.server.objects['/bucket/current.p7m']
        self.crypto.sign_cms.reset_mock()
        self.assertNotIn('generation', self.publish(sparse, expected, reuse_current=True))
        self.assertEqual(self.server.objects['/bucket/current.p7m'], pointer)
        for key in obsolete:
            self.assertNotIn(key, self.server.objects)
        self.crypto.sign_cms.assert_not_called()

    def profile_release(self, name, generation, *, retain_old=False, include_unrelated=True):
        directory = self.work / name
        directory.mkdir()
        target = dict(arch='amd64', triplet='x86_64--netbsd', abi='netbsd-11', runtime='libc++')
        artifacts = {}

        def write_artifact(identity, filename, data, depends=()):
            (directory / filename).write_bytes(data)
            artifacts[identity] = dict(id=identity, kind='os-set', path=filename, target=target,
                                       host=None, depends=list(depends), unpacked_size=len(data), licenses=['BSD'])

        def write_member(identity):
            write_artifact(identity, identity + '.tar.xz', identity.encode())

        def write_profile(profile, version, sets):
            identity = 'os-update-' + profile
            descriptor = dict(schema='emberbsd.os-update.v1', profile=profile, generation=version,
                              target=target, os_commit=str(version) * 40, sets=sets)
            write_artifact(identity, f'{identity}-g{version}.json', json_bytes(descriptor), sets.values())

        for role in ('boot', 'base', 'etc'):
            write_member(f'primary-{role}-g{generation}')
        if generation == 2:
            write_member('primary-etc-g1')
            write_member('primary-comp-g2')
            for part in ('index', 'pack'):
                for role in ('boot', 'base'):
                    identity = f'primary-{role}-g2-delta-{part}'
                    write_artifact(identity, f'primary-{role}-g2.delta-{part}', identity.encode())
            if retain_old:
                write_member('primary-boot-g1')
                write_member('primary-base-g1')
        write_member('secondary-base-g1')
        write_member('secondary-etc-g1')
        if include_unrelated:
            write_member('unrelated')
        roles = ('boot', 'base', 'etc') if generation == 1 else ('boot', 'base', 'etc', 'comp')
        write_profile('primary', generation, {role: f'primary-{role}-g{generation}' for role in roles})
        write_profile('secondary', 1, dict(boot='primary-etc-g1', base='secondary-base-g1',
                                           etc='secondary-etc-g1'))
        draft = dict(schema='emberbsd.release.v1', release_id=name, created_at=int(time.time()),
                     sources={key: 'a' * 40 for key in ('os', 'ports', 'sdk')},
                     artifacts=list(artifacts.values()))
        output = directory / 'release.p7m'
        seal_release(self.crypto, json_bytes(draft), directory, self.signer, self.ca.certificate, output)
        return output

    def test_profile_update_retires_only_unreferenced_members_after_switch(self):
        self.publish(self.profile_release('first', 1))
        expected = self.current_digest()
        old_boot = 'current/target/amd64/primary-boot-g1.tar.xz'
        old_base = 'current/target/amd64/primary-base-g1.tar.xz'
        retained = ('primary-etc-g1', 'secondary-base-g1', 'secondary-etc-g1', 'unrelated')
        before = dict(self.server.objects)

        bad = self.profile_release('missing-unrelated', 2, include_unrelated=False)
        with self.assertRaisesRegex(SDKError, 'drops current artifacts'):
            self.publish(bad, expected, reuse_current=True)
        self.assertEqual(self.server.objects, before)

        retained_old = self.profile_release('retained-old', 2, retain_old=True)
        with self.assertRaises(SDKError):
            self.publish(retained_old, expected, reuse_current=True)
        self.assertEqual(self.server.objects, before)

        candidate = self.profile_release('second', 2)
        put = self.store.put

        def block_switch(key, *args, **kwargs):
            if key == 'current.p7m':
                raise SDKError('switch interrupted')
            return put(key, *args, **kwargs)

        with patch.object(self.store, 'put', side_effect=block_switch):
            with self.assertRaisesRegex(SDKError, 'switch interrupted'):
                self.publish(candidate, expected, reuse_current=True)
        self.assertEqual(self.current_digest(), expected)
        self.assertIn('/bucket/' + old_boot, self.server.objects)
        self.assertIn('/bucket/' + old_base, self.server.objects)

        delete = self.store.delete

        def interrupt_cleanup(key):
            if key == old_boot:
                self.assertNotEqual(self.current_digest(), expected)
                raise SDKError('cleanup interrupted')
            return delete(key)

        with patch.object(self.store, 'delete', side_effect=interrupt_cleanup):
            with self.assertRaisesRegex(SDKError, 'cleanup interrupted'):
                self.publish(candidate, expected, reuse_current=True)
        self.assertIn('/bucket/' + old_boot, self.server.objects)
        current = self.current_digest()
        self.assertNotEqual(current, expected)
        self.crypto.sign_cms.reset_mock()
        self.publish(candidate, expected, reuse_current=True)
        self.crypto.sign_cms.assert_not_called()
        self.assertEqual(self.current_digest(), current)
        self.assertNotIn('/bucket/' + old_boot, self.server.objects)
        self.assertNotIn('/bucket/' + old_base, self.server.objects)
        new_members = tuple(f'primary-{role}-g2' for role in ('boot', 'base', 'etc', 'comp'))
        for identity in retained + new_members:
            self.assertEqual(self.server.objects[f'/bucket/current/target/amd64/{identity}.tar.xz'],
                             identity.encode())

    def test_explicit_os_set_retirement_migrates_only_the_listed_records(self):
        legacy = self.profile_release('legacy', 2, retain_old=True)
        self.publish(legacy)
        expected = self.current_digest()
        before = dict(self.server.objects)
        manifest = parse_release(self.crypto.verify_cms(legacy.read_bytes(), self.ca.certificate))
        records = {item['id']: item for item in manifest['artifacts']}
        boot, base, shared = ('primary-' + role + '-g1' for role in ('boot', 'base', 'etc'))
        retire = {identity: ('primary', records[identity]['sha256']) for identity in (boot, base)}
        cleaned = self.profile_release('cleaned', 2)
        missing_unrelated = self.profile_release('unrelated-removed', 2, include_unrelated=False)
        for label, candidate, retirement in (
                ('no retirement', cleaned, {}),
                ('wrong hash', cleaned, dict(retire, **{boot: ('primary', '0' * 64)})),
                ('unknown profile', cleaned, dict(retire, **{boot: ('unknown', records[boot]['sha256'])})),
                ('shared member', cleaned, dict(retire, **{shared: ('primary', records[shared]['sha256'])})),
                ('unlisted member', cleaned, {boot: retire[boot]}),
                ('unrelated omission', missing_unrelated, retire)):
            with self.subTest(label=label), self.assertRaises(SDKError):
                self.publish(candidate, expected, reuse_current=True, retire_os_sets=retirement)
            self.assertEqual(self.server.objects, before)

        draft = parse_release(self.crypto.verify_cms(cleaned.read_bytes(), self.ca.certificate))
        changed_records = [dict(item, licenses=['MIT']) if item['id'] == 'unrelated' else item
                           for item in draft['artifacts']]
        for label, changed in (
                ('changed sources', dict(draft, sources=dict(draft['sources'], ports='b' * 40))),
                ('changed unrelated record', dict(draft, artifacts=changed_records)),
                ('changed order', dict(draft, artifacts=list(reversed(draft['artifacts']))))):
            candidate = cleaned.with_name(label.replace(' ', '-') + '.p7m')
            candidate.write_bytes(self.crypto.sign_cms(json_bytes(changed), self.signer, self.ca.certificate))
            with self.subTest(label=label), self.assertRaises(SDKError):
                self.publish(candidate, expected, reuse_current=True, retire_os_sets=retire)
            self.assertEqual(self.server.objects, before)

        delete = self.store.delete
        prefix = 'current/target/amd64/'
        def interrupt_cleanup(key):
            if key == prefix + boot + '.tar.xz':
                raise SDKError('cleanup interrupted')
            return delete(key)

        with patch.object(self.store, 'delete', side_effect=interrupt_cleanup):
            with self.assertRaisesRegex(SDKError, 'cleanup interrupted'):
                self.publish(cleaned, expected, reuse_current=True, retire_os_sets=retire)
        current = self.current_digest()
        self.assertNotEqual(current, expected)
        self.assertIn('/bucket/' + prefix + boot + '.tar.xz', self.server.objects)
        self.crypto.sign_cms.reset_mock()
        self.publish(cleaned, expected, reuse_current=True, retire_os_sets=retire)
        self.crypto.sign_cms.assert_not_called()
        self.assertEqual(self.current_digest(), current)
        for identity in (boot, base):
            self.assertNotIn('/bucket/' + prefix + identity + '.tar.xz', self.server.objects)
        for identity in (shared, 'unrelated', 'primary-comp-g2', 'os-update-primary-g2'):
            suffix = '.json' if identity.startswith('os-update-') else '.tar.xz'
            key = '/bucket/' + prefix + identity + suffix
            self.assertEqual(self.server.objects[key], before[key])

    def test_foreign_stale_release_stops_before_upload_or_cleanup(self):
        self.publish(self.release())
        other = self.release('other')
        before = dict(self.server.objects)
        with self.assertRaisesRegex(SDKError, 'current changed'):
            self.publish(other)
        self.assertEqual(self.server.objects, before)

    def test_equal_content_with_different_envelope_is_not_a_retry(self):
        release = self.release()
        self.publish(release)
        release.write_bytes(release.read_bytes() + b'\n')
        before = dict(self.server.objects)
        with self.assertRaisesRegex(SDKError, 'different metadata'):
            self.publish(release)
        self.assertEqual(self.server.objects, before)

    def test_stale_retry_requires_the_complete_authenticated_reference(self):
        release = self.release()
        self.publish(release)
        key = '/bucket/current.p7m'
        envelope = self.server.objects[key]
        from emberbsd_sdk.jsonio import loads_json
        pointer = loads_json(self.crypto.verify_cms(envelope, self.ca.certificate))
        for field, value in (('path', 'current/metadata/other/release.p7m'),
                             ('size', pointer['release']['size'] + 1)):
            with self.subTest(field=field):
                changed = dict(pointer, release=dict(pointer['release'], **{field: value}))
                self.server.objects[key] = self.crypto.sign_cms(json_bytes(changed), self.signer,
                                                                 self.ca.certificate)
                before = dict(self.server.objects)
                with patch.object(release_delivery, '_immutable') as upload:
                    with self.assertRaisesRegex(SDKError, 'current changed'):
                        self.publish(release)
                upload.assert_not_called()
                self.assertEqual(self.server.objects, before)

    def test_refresh_requires_current_hash(self):
        release = self.release()
        self.publish(release)
        before = dict(self.server.objects)
        expected = self.current_digest()
        for wrong in ('f' * 64, 'absent'):
            with self.subTest(expected=wrong):
                with self.assertRaisesRegex(SDKError, 'current changed'):
                    self.publish(release, wrong, refresh=True)
                self.assertEqual(self.server.objects, before)
        self.assertNotIn('generation', self.publish(release, expected, refresh=True))

    def test_default_lifetime_does_not_shorten_the_channel(self):
        day = 86400
        first = self.publish(self.release(), ttl=14 * day)
        self.assertEqual(first['expires_at'], first['issued_at'] + 14 * day)
        second = self.publish(self.release('routine'), self.current_digest())
        self.assertEqual(second['expires_at'], first['expires_at'])
        shorter = self.publish(self.release('explicit'), self.current_digest(), ttl=day)
        self.assertEqual(shorter['expires_at'], shorter['issued_at'] + day)
        routine = self.publish(self.release('after-short'), self.current_digest())
        self.assertEqual(routine['expires_at'], routine['issued_at'] + 7 * day)

    def test_expired_pointer_requires_a_new_snapshot_check(self):
        release = self.release()
        first = self.publish(release, ttl=10)
        with patch.object(release_delivery.time, 'time', return_value=first['expires_at']):
            with self.assertRaisesRegex(SDKError, 'current changed'):
                self.publish(release)
            self.assertNotIn('generation', self.publish(release, self.current_digest()))

    def test_pointer_expiring_during_retry_does_not_advance_snapshot(self):
        release = self.release()
        first = self.publish(release, ttl=10)
        now = [first['issued_at']]
        verify = self.public.verify
        def expire(*args, **kwargs):
            now[0] = first['expires_at']
            return verify(*args, **kwargs)
        before = dict(self.server.objects)
        with patch.object(release_delivery.time, 'time', side_effect=lambda: now[0]), \
                patch.object(self.public, 'verify', side_effect=expire):
            with self.assertRaisesRegex(SDKError, 'current changed: .*current expired during retry'):
                self.publish(release)
        self.assertEqual(self.server.objects, before)

    def test_retry_still_authenticates_candidate_and_checks_payload(self):
        release = self.release()
        self.publish(release)
        before = dict(self.server.objects)
        envelope = release.read_bytes()
        release.write_bytes(envelope.removeprefix(b'fixture-cms\0'))
        with self.assertRaisesRegex(SDKError, 'unauthenticated'):
            self.publish(release)
        release.write_bytes(envelope)
        (release.parent / 'payload').write_bytes(b'corrupt payload')
        with self.assertRaisesRegex(SDKError, 'size or SHA256 mismatch'):
            self.publish(release)
        self.assertEqual(self.server.objects, before)

    def test_retry_checks_public_bytes_before_cleanup(self):
        release = self.release()
        self.publish(release)
        key = '/bucket/current/host/darwin-arm64/payload'
        self.server.objects[key] = b'corrupt public payload'
        self.server.objects['/bucket/current/abandoned'] = b'keep until verified'
        before = dict(self.server.objects)
        with self.assertRaises(SDKError):
            self.publish(release)
        self.assertEqual(self.server.objects, before)

    def test_interrupted_publisher_requires_exact_lock_recovery(self):
        release = self.release()
        key = '/bucket/.publisher-lock'
        started = int(time.time()) - 86400
        # Interrupt the producer after lock creation and before any upload.
        with patch.object(release_delivery, '_publish_current', side_effect=InterruptedError), \
                patch.object(self.store, 'delete', side_effect=InterruptedError), \
                patch.object(release_delivery.time, 'time', return_value=started):
            with self.assertRaises(InterruptedError):
                self.publish(release)
        lock = self.server.objects[key]
        record = json.loads(lock)
        self.assertEqual(record['release_sha256'], hashlib.sha256(release.read_bytes()).hexdigest())
        self.assertEqual(record['started_at'], started)
        self.assertNotIn('/bucket/current.p7m', self.server.objects)
        # Age and a matching release alone do not establish lock ownership.
        for candidate in (release, self.release('other')):
            with self.assertRaisesRegex(SDKError, 'publisher is busy'):
                self.publish(candidate)
            self.assertEqual(self.server.objects[key], lock)
        # The test owns this stopped publisher and the isolated storage service.
        self.assertEqual(self.server.objects.pop(key), lock)
        self.publish(release)
        self.assertIn('/bucket/current.p7m', self.server.objects)
        self.assertNotIn(key, self.server.objects)

    def test_retry_respects_publisher_lock(self):
        release = self.release()
        self.publish(release)
        self.server.objects['/bucket/.publisher-lock'] = b'another publisher'
        before = dict(self.server.objects)
        with self.assertRaisesRegex(SDKError, 'publisher is busy'):
            self.publish(release)
        self.assertEqual(self.server.objects, before)


if __name__ == '__main__':
    unittest.main()
