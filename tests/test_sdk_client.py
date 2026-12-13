# SPDX-License-Identifier: BSD-2-Clause
from copy import deepcopy
import hashlib
import io
import json
import platform
from contextlib import redirect_stderr
from pathlib import Path
import os
import ssl
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from emberbsd_sdk import package_automatic, prefix_lock, workspace
from emberbsd_sdk.errors import ChannelExpired, SDKError, TransportError
from emberbsd_sdk.package_cache import directory_lock
from emberbsd_sdk.release_catalog import parse_channel
from emberbsd_sdk.release_s3 import HTTPStatusError, HTTPStore
from emberbsd_sdk.sdk_client import (
    ArchiveUnavailable, _adopt_published, _ready_wave, build_options, installation_plan, apply_plan,
    include_source_dependencies, install_selection)
from emberbsd_sdk.source_wave import SourceWaveLock
from emberbsd_sdk.package_cache import PackageCache
from emberbsd_sdk.package_install import PackageInstaller
from test_package_cache import Store


class Installer:
    def __init__(self):
        self.present, self.target_present, self.actions = set(), set(), []
        self.recover_args = []
    def installed(self, config, *, recover=True):
        self.recover_args.append(recover)
        if config.get('target'):
            return self.target_present
        return self.present
    def check(self, path, config):
        self.actions.append(('check', path.name))
    def install(self, path, config, *, checked=False, configure=True, automatic=False):
        self.actions.append(('install', path.name, configure))
        self.present.add(path.stem)
    def check_updates(self, packages, archives, config):
        pass
    def configure(self, config):
        self.actions.append(('configure',))


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.host = dict(os='Darwin', arch='arm64', abi='test', runtime='libSystem')
        self.cfg = dict(repositories={'native': dict(host=self.host,
            prefix=str(self.root / 'prefix'), pkgdb=str(self.root / 'pkgdb'))})
        self.installer = Installer()
        self.cache = PackageCache(self.root / 'cache')
        self.store = Store(b'package bytes')
        def artifact(name, deps):
            return dict(id=name, path=f'native/{name}-1.tgz', kind='host-package', host=self.host,
                target=None, size=13, sha256=hashlib.sha256(self.store.payload).hexdigest(),
                unpacked_size=20, depends=deps)
        self.release = dict(release_id='test', artifacts=[artifact('app', ['lib']), artifact('lib', [])])
        self.catalogs = [dict(repository='native', sets={'task': ['net/app@native']}, packages=[
            dict(root='net/app@native', pkgname='app-1', artifact='app'),
            dict(root='devel/lib@native', pkgname='lib-1', artifact='lib')])]

    def test_profile_node_uses_the_configured_target_directory(self):
        from emberbsd_sdk.sdk_client import run_profile_node
        config = dict(host_prefix=str(self.root / 'sdk'), source=dict(ports_root=str(self.root / 'ports')),
                      build=dict(os_source=str(self.root / 'os'), host_bfd_config=str(self.root / 'bfd.mk')))
        options = build_options(config, 'aarch64')
        with patch('emberbsd_sdk.profile_build.run_node', return_value=0) as run, \
                patch('pathlib.Path.cwd', return_value=Path(options['work']).resolve()):
            self.assertEqual(run_profile_node(config, 'os:sets', 'key', 'aarch64'), 0)
            self.assertEqual(run.call_args.args[0], str(Path(options['work']).resolve()))
            with self.assertRaisesRegex(SDKError, 'configured Ninja'):
                run_profile_node(config, 'os:sets', 'key', 'amd64')

    def test_profile_build_defaults_share_pkgsrc_and_separate_project_work(self):
        host_prefix = self.root / 'prefix'
        export = self.root / 'shared/pkgsrc-export' / ('a' * 64) / 'pkgsrc'
        state = self.root / 'projects/app/aarch64/package-state'
        config = dict(host_prefix=str(host_prefix), state_dir=str(self.root / 'state'),
                      cache_dir=str(self.root / 'cache'), source=dict(ports_root=str(self.root / 'ports'),
                          pkgsrc=str(export), state=str(state)),
                      build=dict(os_source=str(self.root / 'os'), host_bfd_config=str(self.root / 'bfd.mk')))
        options = build_options(config, 'aarch64')
        self.assertEqual(options['pkgsrc_export_root'], str(export.parent.parent))
        self.assertEqual(Path(options['work']).parents[0].name, 'aarch64')
        other_target = build_options(config, 'amd64')['work']
        self.assertNotEqual(options['work'], other_target)
        self.assertEqual(Path(other_target).parents[0].name, 'amd64')
        alternate_source = deepcopy(config)
        alternate_source['build']['os_source'] = str(self.root / 'another-os-checkout')
        self.assertEqual(build_options(alternate_source, 'aarch64')['work'], options['work'])
        self.assertEqual(options['distfiles'], str(Path(workspace.cache_root(config['host_prefix'])) / 'distfiles'))
        config['build']['pkgsrc_export_root'] = str(self.root / 'other-export')
        with self.assertRaisesRegex(SDKError, 'differs from the export selected by source.pkgsrc'):
            build_options(config)
        config['build']['pkgsrc_export_root'] = str(export.parent.parent)
        config['build']['work'] = str(self.root / 'explicit-work')
        config['build']['distfiles'] = str(self.root / 'explicit-distfiles')
        with patch.dict(os.environ, {'HOME': ''}):
            explicit = build_options(config, 'aarch64')
        self.assertEqual(explicit['work'], config['build']['work'])
        self.assertEqual(explicit['distfiles'], config['build']['distfiles'])
        config['source'].pop('pkgsrc')
        config['build'].pop('work')
        config['build'].pop('distfiles')
        config['build'].pop('pkgsrc_export_root')
        self.assertEqual(build_options(config)['pkgsrc_export_root'],
                         str(Path(workspace.cache_root(config['host_prefix'])) / 'pkgsrc-export'))

    def plan(self, **kw):
        return installation_plan(self.release, self.catalogs, self.cfg, self.installer, self.cache, **kw)

    def test_native_stage_configuration_rejects_unsafe_modes_and_roots(self):
        from emberbsd_sdk.sdk_client import validate_config
        from emberbsd_sdk.host_identity import native_cpu
        host = dict(os=platform.system(), arch=native_cpu(), abi='test', runtime='native')
        base = dict(schema='emberbsd.sdk-client.v1', host_prefix=str(self.root / 'host'),
                    cache_dir=str(self.root / 'cache'), state_dir=str(self.root / 'state'),
                    repositories={'native': dict(host=host, prefix=str(self.root / 'prefix'),
                        pkgdb=str(self.root / 'prefix/pkgdb'), install_mode='native-stage',
                        stage_root=str(self.root / 'stage'))})
        validate_config(deepcopy(base))
        bad = [dict(stage_root='/'), dict(stage_root='relative'), dict(stage_root=''),
               dict(install_mode='bogus'), dict(stage_root=str(self.root / 'prefix')),
               dict(stage_root=str(self.root / 'prefix/child')),
               dict(sysroot=str(self.root / 'target'))]
        for changes in bad:
            config = deepcopy(base)
            config['repositories']['native'].update(changes)
            with self.subTest(changes=changes), self.assertRaises((SDKError, ValueError)):
                validate_config(config)
        active = self.root / 'prefix'
        active.mkdir()
        alias = self.root / 'active-alias'
        alias.symlink_to(active, target_is_directory=True)
        config = deepcopy(base)
        config['repositories']['native']['stage_root'] = str(alias / 'child')
        with self.assertRaises((SDKError, ValueError)):
            validate_config(config)
        config = deepcopy(base)
        repo = config['repositories']['native']
        repo.pop('host')
        repo['target'] = dict(arch='aarch64', triplet='aarch64--netbsd', abi='netbsd-11', runtime='libc++')
        repo['os_version'] = '11.0'
        with self.assertRaises((SDKError, ValueError)):
            validate_config(config)

    def test_cli_passes_explicit_https_proxy_and_direct_default(self):
        from emberbsd_sdk.sdk_client import main
        host = dict(os=platform.system(), arch=platform.machine(), abi='test', runtime='native')
        config = dict(schema='emberbsd.sdk-client.v1', host_prefix=str(self.root),
                      cache_dir=str(self.root / 'cache'), state_dir=str(self.root / 'state'),
                      trust_root=str(self.root / 'trust.pem'), url='https://packages.example',
                      https_ca=str(self.root / 'https-ca.pem'),
                      repositories={'native': dict(host=host, prefix=str(self.root / 'prefix'),
                                                   pkgdb=str(self.root / 'pkgdb'))})
        path = self.root / 'client.json'
        proxy = 'http://127.0.0.1:12345'
        for value in (None, proxy):
            with self.subTest(proxy=value):
                if value is None:
                    config.pop('https_proxy', None)
                else:
                    config['https_proxy'] = value
                path.write_text(json.dumps(config))
                with patch('emberbsd_sdk.sdk_client.load_host_prefix'), \
                     patch('emberbsd_sdk.sdk_client.ReleaseCrypto'), \
                     patch('emberbsd_sdk.sdk_client.HTTPStore', side_effect=SDKError('fixture stop')) as store, \
                     redirect_stderr(io.StringIO()):
                    self.assertEqual(main(['--config', str(path), 'plan', '--package', 'net/app@native']), 1)
                store.assert_called_once_with('https://packages.example',
                    ca_file=str(self.root / 'https-ca.pem'), proxy_url=value)

    def test_empty_selection_does_nothing(self):
        self.assertEqual(self.plan()['packages'], [])

    def test_shared_dependency_and_installed_component_subtracted(self):
        self.installer.present.add('lib-1')
        plan = self.plan(sets=['task'], roots=['devel/lib@native'])
        self.assertEqual([p['pkgname'] for p in plan['packages']], ['lib-1', 'app-1'])
        self.assertEqual(plan['download_size'], 13)
        self.assertEqual(plan['unpacked_size'], 20)
        self.assertEqual(plan['packages'][0]['action'], 'installed')

    def test_empty_published_set_is_refused(self):
        self.catalogs[0]['sets']['withdrawn'] = []
        with self.assertRaisesRegex(SDKError, 'withdrawn has no published packages; configure Ports'):
            self.plan(sets=['withdrawn'])
        self.assertEqual(self.installer.actions, [])

    def test_absent_root_is_a_source_build(self):
        plan = self.plan(roots=['devel/missing@native'])
        self.assertEqual(plan['build_roots'], ['devel/missing@native'])
        self.assertEqual(plan['packages'], [])

    def test_wrong_abi_is_not_a_source_fallback(self):
        self.cfg['repositories']['native']['host'] = dict(self.host, abi='different')
        with self.assertRaisesRegex(SDKError, 'platform'):
            self.plan(sets=['task'])

    def test_replacement_is_planned_without_mutation(self):
        self.installer.present.add('lib-0')
        plan = self.plan(sets=['task'])
        self.assertEqual(plan['packages'][0]['replaces'], ['lib-0'])
        self.assertEqual(plan['packages'][0]['action'], 'download')
        self.assertEqual(self.installer.actions, [])

    def _with_conflicting_split(self, installed_old, catalog_old):
        """lib-1 took files from old; the catalog carries old-<catalog_old> and lib conflicts with old<2."""
        self.release['artifacts'].append(dict(id='old', path='native/old-x.tgz', kind='host-package',
            host=self.host, target=None, size=13, sha256=hashlib.sha256(self.store.payload).hexdigest(),
            unpacked_size=20, depends=['lib']))
        self.catalogs[0]['packages'].append(dict(root='devel/old@native', pkgname=f'old-{catalog_old}', artifact='old'))
        self.catalogs[0]['conflicts'] = {'lib-1': ['old<2']}
        self.installer.present.add(f'old-{installed_old}')
        self.installer.crypto = object()

        def matches(_crypto, pattern, name):
            base, operator, version = (pattern.partition('>=') if '>=' in pattern else pattern.partition('<'))
            if name.rsplit('-', 1)[0] != base:
                return False
            installed = int(name.rsplit('-', 1)[1])
            return installed >= int(version) if operator == '>=' else installed < int(version)
        return patch('emberbsd_sdk.sdk_client._matches', side_effect=matches)

    def test_split_package_conflict_schedules_the_installed_successor(self):
        with self._with_conflicting_split(installed_old=1, catalog_old=2):
            plan = self.plan(sets=['task'])
        by_name = {package['pkgname']: package for package in plan['packages']}
        self.assertEqual(plan['roots'], ['net/app@native'])
        self.assertEqual(by_name['lib-1']['removes'], ['old-1'])
        self.assertEqual(by_name['old-2']['replaces'], ['old-1'])
        self.assertEqual(by_name['old-2']['action'], 'download')
        self.assertEqual(by_name['app-1']['removes'], [])
        order = [package['pkgname'] for package in plan['packages']]
        self.assertLess(order.index('lib-1'), order.index('old-2'))
        self.assertEqual(self.installer.actions, [])

    def test_conflict_without_a_newer_successor_is_refused_before_download(self):
        with self._with_conflicting_split(installed_old=1, catalog_old=1):
            with self.assertRaisesRegex(SDKError, 'lib-1 conflicts with installed old-1; current has no newer old'):
                self.plan(sets=['task'])
        self.assertEqual(self.installer.actions, [])

    def test_conflict_with_the_replaced_version_is_left_to_pkg_add(self):
        self.catalogs[0]['conflicts'] = {'lib-1': ['lib<1']}
        self.installer.present.add('lib-0')
        self.installer.crypto = object()
        with patch('emberbsd_sdk.sdk_client._matches', return_value=True) as matches:
            plan = self.plan(sets=['task'])
        self.assertEqual(plan['packages'][0]['replaces'], ['lib-0'])
        self.assertEqual(plan['packages'][0]['removes'], [])
        matches.assert_not_called()

    def test_conflicting_package_is_removed_before_its_successor_and_tree_is_rebuilt(self):
        with self._with_conflicting_split(installed_old=1, catalog_old=2):
            plan = self.plan(sets=['task'])
        events = []

        class RealInstaller(PackageInstaller):
            def __init__(self):
                self.crypto = object()
            def installed(self, _config, *, recover=True):
                return {'old-1'}
            def check(self, _path, _config):
                pass
            def check_updates(self, packages, _archives, _config):
                pass
            def remove(self, name, _config):
                events.append(('remove', name))
            def install(self, path, _config, *, checked=False, configure=True, automatic=False):
                events.append(('install', path.name))
            def rebuild_tree(self, _config):
                events.append(('rebuild-tree',))
            def configure(self, _config):
                events.append(('configure',))

        with patch('emberbsd_sdk.sdk_client.check_space'), \
             patch('emberbsd_sdk.package_install.inspect_install_paths'), \
             patch('emberbsd_sdk.sdk_client.reuse_compatible_dependencies', return_value=[]), \
             patch('emberbsd_sdk.package_automatic.recover'), \
             patch('emberbsd_sdk.package_automatic.plan', return_value={'lib-1': 'yes', 'old-2': 'no', 'app-1': 'no'}), \
             patch('emberbsd_sdk.package_automatic.prepare',
                   side_effect=lambda _cfg, name, _automatic: events.append(('prepare', name))), \
             patch('emberbsd_sdk.package_automatic.finish'):
            apply_plan(plan, self.cfg, RealInstaller(), self.cache, self.store)
        # The successor's automatic intent is durable before its source of truth is removed.
        self.assertEqual(events[:3], [('prepare', 'old-2'), ('remove', 'old-1'), ('prepare', 'lib-1')])
        self.assertEqual(events[-2:], [('rebuild-tree',), ('configure',)])
        self.assertEqual([event[1] for event in events if event[0] == 'prepare'],
                         ['old-2', 'lib-1', 'app-1', 'old-2'])
        self.assertEqual(sum(event[0] == 'install' for event in events), 3)
        self.assertEqual(sum(event[0] == 'remove' for event in events), 1)

    def test_coordinated_package_is_installed_with_its_dependents_following(self):
        with self._with_conflicting_split(installed_old=1, catalog_old=2):
            plan = self.plan(sets=['task'])
        for fail in (None, 2, 3):
            events = []

            class RealInstaller(PackageInstaller):
                def __init__(self):
                    self.crypto = object()
                def installed(self, _config, *, recover=True):
                    return {'old-1'}
                def check(self, _path, _config):
                    pass
                def check_updates(self, packages, _archives, _config):
                    pending = [p for p in packages if p['action'] != 'installed']
                    pending[0]['coordinated'] = [pending[1]['pkgname']]
                def remove(self, name, _config):
                    pass
                def install(self, path, _config, *, checked=False, configure=True, automatic=False,
                            dependents_follow=False):
                    events.append((path.name, dependents_follow))
                    if len(events) == fail:
                        raise SDKError('pkg_add failed: fixture')
                def rebuild_tree(self, _config):
                    pass
                def configure(self, _config):
                    pass

            with self.subTest(fail=fail), patch('emberbsd_sdk.sdk_client.check_space'), \
                 patch('emberbsd_sdk.package_install.inspect_install_paths'), \
                 patch('emberbsd_sdk.sdk_client.reuse_compatible_dependencies', return_value=[]), \
                 patch('emberbsd_sdk.package_automatic.recover'), \
                 patch('emberbsd_sdk.package_automatic.plan', return_value={'lib-1': 'yes', 'old-2': 'no', 'app-1': 'no'}), \
                 patch('emberbsd_sdk.package_automatic.prepare'), \
                 patch('emberbsd_sdk.package_automatic.finish'):
                if fail == 2:
                    # The dependent that follows failed: the coordinated update is incomplete.
                    with self.assertRaisesRegex(SDKError, 'fixture; coordinated update of .* is incomplete'):
                        apply_plan(plan, self.cfg, RealInstaller(), self.cache, self.store)
                elif fail == 3:
                    # The dependent is installed: a later failure has no coordination note.
                    with self.assertRaises(SDKError) as raised:
                        apply_plan(plan, self.cfg, RealInstaller(), self.cache, self.store)
                    self.assertNotIn('coordinated', str(raised.exception))
                else:
                    apply_plan(plan, self.cfg, RealInstaller(), self.cache, self.store)
                    # Only the marked package lets its dependents follow (pkg_add -D).
                    self.assertEqual([follow for _, follow in events], [True, False, False])
                    for package in plan['packages']:
                        package.pop('coordinated', None)

    def test_removal_is_skipped_when_the_successor_already_replaced_the_old_package(self):
        with self._with_conflicting_split(installed_old=1, catalog_old=2):
            plan = self.plan(sets=['task'])
        events = []

        class RealInstaller(PackageInstaller):
            def __init__(self):
                self.crypto = object()
            def installed(self, _config, *, recover=True):
                return {'old-2'}  # pkg_add -U of the successor ran before the conflicting package
            def check(self, _path, _config):
                pass
            def check_updates(self, packages, _archives, _config):
                pass
            def remove(self, name, _config):
                events.append(('remove', name))
            def install(self, path, _config, *, checked=False, configure=True, automatic=False):
                events.append(('install',))
            def rebuild_tree(self, _config):
                events.append(('rebuild-tree',))
            def configure(self, _config):
                pass

        with patch('emberbsd_sdk.sdk_client.check_space'), \
             patch('emberbsd_sdk.package_install.inspect_install_paths'), \
             patch('emberbsd_sdk.sdk_client.reuse_compatible_dependencies', return_value=[]), \
             patch('emberbsd_sdk.package_automatic.recover'), \
             patch('emberbsd_sdk.package_automatic.plan', return_value={'lib-1': 'yes', 'old-2': 'no', 'app-1': 'no'}), \
             patch('emberbsd_sdk.package_automatic.prepare'), \
             patch('emberbsd_sdk.package_automatic.finish'):
            apply_plan(plan, self.cfg, RealInstaller(), self.cache, self.store)
        self.assertEqual(events, [('install',)] * 3)

    def test_selected_batch_is_installed_before_hooks_and_retries_failed_configuration(self):
        plan = self.plan(sets=['task'])
        def configure_once(config):
            self.installer.actions.append(('configure',))
            if configure.call_count == 1:
                raise SDKError('hook interrupted')
        with patch.object(self.installer, 'configure', side_effect=configure_once) as configure:
            with self.assertRaisesRegex(SDKError, 'hook interrupted'):
                apply_plan(plan, self.cfg, self.installer, self.cache, self.store)
            self.assertEqual([action[0] for action in self.installer.actions],
                             ['check', 'check', 'install', 'install', 'configure'])
            self.assertEqual([action[2] for action in self.installer.actions if action[0] == 'install'],
                             [False, False])
            self.installer.present.update(package['pkgname'] for package in plan['packages'])
            retry = self.plan(sets=['task'])
            self.assertTrue(all(package['action'] == 'installed' for package in retry['packages']))
            apply_plan(retry, self.cfg, self.installer, self.cache, self.store)
            self.assertEqual(configure.call_count, 2)
        self.assertTrue(self.installer.recover_args)
        self.assertFalse(any(self.installer.recover_args))

    def test_installed_native_packages_share_a_build_reader_until_recovery_needs_a_write(self):
        names = {'lib-1', 'app-1'}
        self.installer.present.update(names)
        plan = self.plan(sets=['task'])
        cfg = self.cfg['repositories']['native']
        database = Path(cfg['pkgdb'])
        for name in names:
            (database / name).mkdir(parents=True)
        installer = PackageInstaller(None, self.root)
        with prefix_lock.reading([database]), patch.dict(os.environ, {prefix_lock.READERS: ''}), \
                patch.object(installer, 'installed', return_value=names):
            apply_plan(plan, self.cfg, installer, self.cache, self.store)
            package_automatic.prepare(cfg, 'lib-1', 'yes')
            with self.assertRaisesRegex(SDKError, 'another build uses the prefix'):
                apply_plan(plan, self.cfg, installer, self.cache, self.store)
            self.assertTrue((database.parent / 'pkgdb.sdk-automatic/lib-1').is_file())

    def test_incompatible_update_stops_before_any_package_mutation(self):
        self.installer.present.add('lib-0')
        with patch.object(self.installer, 'check_updates', side_effect=SDKError('incompatible update')):
            with self.assertRaisesRegex(SDKError, 'incompatible update'):
                apply_plan(self.plan(sets=['task']), self.cfg, self.installer, self.cache, self.store)
        self.assertEqual([a[0] for a in self.installer.actions], ['check', 'check'])

    def test_apply_reuses_compatible_newer_provider_and_source_selection_uses_installed_name(self):
        root = self.root
        prefix, database = root / 'prefix', root / 'pkgdb'
        prefix.mkdir()
        database.mkdir()
        installed_name = 'libxml2-2.15.4nb5'
        installed_dir = database / installed_name
        installed_dir.mkdir()
        (installed_dir / '+CONTENTS').write_text('@cwd /prefix\n@name ' + installed_name + '\n')
        (installed_dir / '+BUILD_INFO').write_text('PROVIDES=/prefix/lib/libxml2.so.2\n')

        def package_archive(path, name, *, depends=(), providers=()):
            contents = '@cwd /producer/prefix\n@name ' + name + '\n' + ''.join(
                '@pkgdep ' + value + '\n' for value in depends)
            info = ''.join('PROVIDES=/producer/prefix/' + value + '\n' for value in providers)
            with tarfile.open(path, 'w:gz') as archive:
                for filename, data in (('+CONTENTS', contents), ('+BUILD_INFO', info)):
                    content = data.encode()
                    member = tarfile.TarInfo(filename)
                    member.size = len(content)
                    archive.addfile(member, io.BytesIO(content))
            return path

        provider = package_archive(root / 'provider.tgz', 'libxml2-2.15.4nb4',
                                   providers=('lib/libxml2.so.2',))
        consumer = package_archive(root / 'consumer.tgz', 'consumer-1',
                                   depends=('libxml2>=2.14.6nb2',))
        archives = {'provider': provider, 'consumer': consumer}
        artifacts = {}
        for identity, path, deps in (('provider', provider, []), ('consumer', consumer, ['provider'])):
            payload = path.read_bytes()
            artifacts[identity] = dict(id=identity, path=f'native/{identity}.tgz', kind='host-package',
                host=self.host, target=None, size=len(payload), sha256=hashlib.sha256(payload).hexdigest(),
                unpacked_size=1, depends=deps)

        class Cache:
            def __init__(self):
                self.root = root / 'client-cache'
                self.root.mkdir()
            def trim(self, *_args, **_kwargs):
                pass
            def fetch(self, _store, _key, artifact):
                return archives[artifact['id']]

        class RealInstaller(PackageInstaller):
            def __init__(self):
                self.crypto = object()
                self.present = {installed_name}
                self.checked_updates = []
                self.installed_paths = []
                self.automatic_values = []
            def installed(self, _config, *, recover=True):
                return self.present
            def check(self, _path, _config):
                pass
            def check_updates(self, packages, _archives, _config):
                self.checked_updates.extend(packages)
            def install(self, path, _config, *, checked=False, configure=True, automatic=False):
                self.installed_paths.append(path.name)
                self.automatic_values.append(automatic)
            def configure(self, _config):
                pass

        cfg = dict(host=self.host, prefix=str(prefix), pkgdb=str(database))
        installer, cache = RealInstaller(), Cache()
        plan = dict(roots=['cad/consumer@native'], build_roots=[], packages=[
            dict(root='textproc/libxml2@native', repository='native', pkgname='libxml2-2.15.4nb4',
                 action='download', replaces=[installed_name], artifact=artifacts['provider']),
            dict(root='cad/consumer@native', repository='native', pkgname='consumer-1',
                 action='download', replaces=[], artifact=artifacts['consumer']),
        ], download_size=sum(item['size'] for item in artifacts.values()), unpacked_size=2)
        selected = []
        def pmatch(_crypto, pattern, name):
            if pattern.startswith('libxml2>='):
                return name in ('libxml2-2.15.4nb4', installed_name)
            return False
        with patch('emberbsd_sdk.sdk_client.check_space'), \
             patch('emberbsd_sdk.package_install.inspect_install_paths'), \
             patch('emberbsd_sdk.package_updates._matches', side_effect=pmatch), \
             patch('emberbsd_sdk.package_automatic.finish') as finish, \
             patch('emberbsd_sdk.sdk_client.build_missing', side_effect=lambda _cfg, _roots, rows: selected.extend(rows)):
            install_selection(plan, dict(repositories={'native': cfg}), installer, cache, object())
        provider_row = next(item for item in installer.checked_updates if item['root'].startswith('textproc/'))
        self.assertEqual(provider_row['pkgname'], installed_name)
        self.assertIsNone(provider_row['artifact'])
        self.assertEqual(installer.installed_paths, [consumer.name])
        self.assertEqual(installer.automatic_values, [False])
        finish.assert_called_once_with(installer.crypto, cfg, 'consumer-1')
        self.assertIn(('textproc/libxml2@native', installed_name), selected)

    def test_all_archives_checked_before_any_install(self):
        plan = self.plan(sets=['task'])
        apply_plan(plan, self.cfg, self.installer, self.cache, self.store)
        self.assertEqual([a[0] for a in self.installer.actions],
                         ['check', 'check', 'install', 'install', 'configure'])
        self.assertEqual(len(self.store.calls), 1)

    def _distinct_archive_plan(self):
        plan = self.plan(sets=['task'])
        template = plan['packages'][0]
        plan['packages'] = []
        payloads = {}
        for index in range(8):
            package = deepcopy(template)
            name = f'pkg{index}'
            payload = name.encode()
            digest = hashlib.sha256(payload).hexdigest()
            package.update(pkgname=name, root=f'devel/{name}@native')
            package['artifact'].update(id=name, path=f'native/{name}.tgz',
                                       sha256=digest, size=len(payload))
            plan['packages'].append(package)
            payloads[digest] = payload

        return plan, payloads

    def test_fetch_overlaps_four_unique_archives_and_installs_in_plan_order(self):
        plan, payloads = self._distinct_archive_plan()
        # Four independent readers must reach the barrier in each wave.
        gate = threading.Barrier(4, timeout=5)
        lock = threading.Lock()
        active = peak = 0
        requests = []

        def verify(key, size, digest, *, sink):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                requests.append(digest)
            try:
                gate.wait()
                sink.write(payloads[digest])
            finally:
                with lock:
                    active -= 1

        with patch.object(self.store, 'verify', side_effect=verify):
            apply_plan(plan, self.cfg, self.installer, self.cache, self.store)
        self.assertEqual(peak, 4)
        self.assertCountEqual(requests, list(payloads))
        self.assertEqual([action[1] for action in self.installer.actions if action[0] == 'install'],
                         [digest + '.tgz' for digest in payloads])

    def test_failed_first_fetch_wave_stops_before_requesting_queued_archives(self):
        plan, payloads = self._distinct_archive_plan()
        first = set(list(payloads)[:4])
        gate = threading.Barrier(4, timeout=5)
        requests = []

        def denied(key, size, digest, *, sink):
            requests.append(digest)
            if digest in first:
                gate.wait()
            raise HTTPStatusError(401, 'GET', key)

        with patch.object(self.store, 'verify', side_effect=denied):
            with self.assertRaises(HTTPStatusError) as caught:
                apply_plan(plan, self.cfg, self.installer, self.cache, self.store)
        self.assertEqual(caught.exception.status, 401)
        self.assertCountEqual(requests, first)
        self.assertFalse(self.installer.actions)

    def test_shared_digest_requires_matching_size_and_checks_each_role(self):
        plan = self.plan(sets=['task'])
        item = deepcopy(plan['packages'][0]['artifact'])
        plan['sysroot'] = dict(artifact=item, action='download', destination=str(self.root / 'base'))
        item['size'] += 1
        with self.assertRaisesRegex(SDKError, 'size'):
            apply_plan(plan, self.cfg, self.installer, self.cache, self.store)
        self.assertFalse(self.store.calls)
        self.assertFalse(self.installer.actions)
        item['size'] -= 1
        from contextlib import nullcontext
        with patch('emberbsd_sdk.sysroot_package.staged_install',
                   return_value=nullcontext((self.root / 'stage', {}))) as check, \
             patch('emberbsd_sdk.sysroot_package.publish_install', side_effect=SDKError('stop before install')):
            with self.assertRaisesRegex(SDKError, 'stop before install'):
                apply_plan(plan, self.cfg, self.installer, self.cache, self.store)
        check.assert_called_once()
        self.assertEqual(len(self.store.calls), 1)
        self.assertEqual([action[0] for action in self.installer.actions], ['check', 'check'])

    def test_download_failure_does_not_install_or_build(self):
        self.store.fail = True
        with self.assertRaises(OSError):
            apply_plan(self.plan(sets=['task']), self.cfg, self.installer, self.cache, self.store)
        self.assertEqual(self.installer.actions, [])

    def test_no_source_configuration_fails_before_binary_mutation(self):
        plan = self.plan(sets=['task'], roots=['devel/missing@native'])
        with self.assertRaisesRegex(SDKError, 'Ports'):
            apply_plan(plan, self.cfg, self.installer, self.cache, self.store)
        self.assertEqual(self.installer.actions, [])

    def test_native_stage_source_fallback_fails_before_mutation(self):
        self.cfg['repositories']['native'].update(
            install_mode='native-stage', stage_root=str(self.root / 'stage'))
        plan = self.plan(sets=['task'], roots=['devel/missing@native'])
        self.cfg['source'] = {name: str(self.root / name)
                              for name in ('ports_root', 'pkgsrc', 'makeconf', 'state')}
        with patch('emberbsd_sdk.sdk_client.run_source') as source:
            with self.assertRaisesRegex(SDKError, 'native stage installs signed binaries only'):
                apply_plan(plan, self.cfg, self.installer, self.cache, self.store)
        source.assert_not_called()
        self.assertEqual(self.installer.actions, [])
        self.assertFalse(self.store.calls)

    def test_missing_roots_use_existing_ports_after_binary_install(self):
        self.cfg['source'] = {name: str(self.root / name) for name in ('ports_root', 'pkgsrc', 'makeconf', 'state')}
        sets = self.root / 'ports_root/profiles/package-sets'
        sets.mkdir(parents=True)
        (sets / 'mixed.txt').write_text('net/app@native\ndevel/missing@native\n')
        plan = self.plan(sets=['mixed'])
        with patch('emberbsd_sdk.sdk_client.build_missing') as build:
            def check(config, roots, binaries):
                self.assertEqual(roots, ['devel/missing@native'])
                self.assertEqual(binaries, [('devel/lib@native', 'lib-1'), ('net/app@native', 'app-1')])
                self.assertEqual(self.installer.actions[-1][0], 'configure')
                self.assertFalse((self.root / 'state/build.lock').exists())
                self.assertFalse((self.cache.root / '.lock').exists())
            build.side_effect = check
            install_selection(plan, self.cfg, self.installer, self.cache, self.store)
        build.assert_called_once()

    def test_not_enough_space_stops_before_download(self):
        with patch('emberbsd_sdk.package_cache.shutil.disk_usage') as usage:
            usage.return_value.free = 1
            with self.assertRaisesRegex(SDKError, 'space'):
                apply_plan(self.plan(sets=['task']), self.cfg, self.installer, self.cache, self.store)
        self.assertEqual(self.store.calls, [])
        self.assertEqual(self.installer.actions, [])

    def test_missing_root_downloads_available_dependencies_of_source_graph(self):
        self.cfg['source'] = {name: str(self.root / name) for name in ('ports_root', 'pkgsrc', 'makeconf', 'state')}
        (self.root / 'ports_root/profiles/package-sets').mkdir(parents=True)
        (self.root / 'state').mkdir()
        (self.root / 'state/packages').write_text('devel/missing@native missing-1\ndevel/lib@native lib-1\n')
        plan = self.plan(roots=['devel/missing@native'])
        with patch('emberbsd_sdk.sdk_client.run_source') as source:
            result = include_source_dependencies(plan, self.release, self.catalogs, self.cfg,
                                                  self.installer, self.cache)
        source.assert_called_once_with(self.cfg, ['devel/missing@native'], 'plan')
        self.assertEqual([p['pkgname'] for p in result['packages']], ['lib-1'])
        self.assertEqual(result['build_roots'], ['devel/missing@native'])
        self.assertEqual(result['roots'], ['devel/missing@native'])

    def test_source_plan_omits_the_binary_providers_build_tool(self):
        tool, provider, app = 'devel/tool@native', 'devel/lib@native', 'net/app@native'
        order = [tool, provider, app]
        self._source()
        self._graph(order, [(tool, provider), (provider, app)], dict(zip(order, ['tool-1', 'lib-1', 'app-1'])))
        release, catalogs = self._channel([('tool', tool, 'tool-1', []), ('lib', provider, 'lib-1', [])])
        plan = installation_plan(release, catalogs, self.cfg, self.installer, self.cache, roots=[app])
        with patch('emberbsd_sdk.sdk_client.run_source'):
            result = include_source_dependencies(plan, release, catalogs, self.cfg, self.installer, self.cache)
        self.assertEqual([row['root'] for row in result['packages']], [provider])
        self.assertEqual(result['build_roots'], [app])
        explicit = installation_plan(release, catalogs, self.cfg, self.installer, self.cache, roots=[tool, app])
        with patch('emberbsd_sdk.sdk_client.run_source'):
            result = include_source_dependencies(explicit, release, catalogs, self.cfg, self.installer, self.cache)
        self.assertEqual({row['root'] for row in result['packages']}, {provider, tool})
        self.assertEqual(result['roots'], [tool, app])

    def test_source_dependency_version_mismatch_remains_for_ports(self):
        self.cfg['source'] = {name: str(self.root / name) for name in ('ports_root', 'pkgsrc', 'makeconf', 'state')}
        (self.root / 'ports_root/profiles/package-sets').mkdir(parents=True)
        (self.root / 'state').mkdir()
        (self.root / 'state/packages').write_text('devel/missing@native missing-1\ndevel/lib@native lib-2\n')
        plan = self.plan(roots=['devel/missing@native'])
        with patch('emberbsd_sdk.sdk_client.run_source'):
            result = include_source_dependencies(plan, self.release, self.catalogs, self.cfg,
                                                  self.installer, self.cache)
        self.assertEqual(result['packages'], [])

    def test_requested_binary_conflicting_with_source_dependency_moves_to_source(self):
        self.cfg['source'] = {name: str(self.root / name) for name in ('ports_root', 'pkgsrc', 'makeconf', 'state')}
        (self.root / 'ports_root/profiles/package-sets').mkdir(parents=True)
        (self.root / 'state').mkdir()
        path = self.root / 'state/packages'
        def source(config, roots, command):
            path.write_text('devel/missing@native missing-1\ndevel/lib@native lib-2\n' +
                            ('net/app@native app-2\n' if 'net/app@native' in roots else ''))
        plan = self.plan(roots=['net/app@native', 'devel/missing@native'])
        with patch('emberbsd_sdk.sdk_client.run_source', side_effect=source):
            result = include_source_dependencies(plan, self.release, self.catalogs, self.cfg,
                                                  self.installer, self.cache)
        self.assertEqual(result['packages'], [])
        self.assertEqual(set(result['build_roots']), {'net/app@native', 'devel/missing@native'})

    def _source(self):
        self.cfg['source'] = {name: str(self.root / name) for name in ('ports_root', 'pkgsrc', 'makeconf', 'state')}
        (self.root / 'ports_root/profiles/package-sets').mkdir(parents=True, exist_ok=True)

    def _graph(self, order, edges, names):
        state = self.root / 'state'
        state.mkdir(parents=True, exist_ok=True)
        (state / 'order').write_text(''.join(root + '\n' for root in order))
        (state / 'edges').write_text(''.join(dep + ' ' + node + '\n' for dep, node in edges))
        (state / 'packages').write_text(''.join(root + ' ' + name + '\n' for root, name in names.items()))
        for name in ('done', 'failed', 'blocked', 'skipped'):
            path = state / name
            if path.is_symlink():
                path.unlink()
            path.write_text('')
        return state

    def _channel(self, packages):
        artifacts, entries = [], []
        for identity, root, pkgname, depends in packages:
            artifacts.append(dict(id=identity, path=f'native/{pkgname}.tgz', kind='host-package', host=self.host,
                                  target=None, size=13, sha256=hashlib.sha256(self.store.payload).hexdigest(),
                                  unpacked_size=20, depends=list(depends)))
            entries.append(dict(root=root, pkgname=pkgname, artifact=identity))
        release = dict(release_id='current', artifacts=artifacts)
        catalogs = [dict(repository='native', sets={}, packages=entries)]
        return release, catalogs

    def _waves(self, order, edges, names, refresh, *, installed=(), accepted='same', build=None, roots=None):
        self._source()
        state = self._graph(order, edges, names)
        original_order = (state / 'order').read_bytes()
        original_edges = (state / 'edges').read_bytes()
        order_inode = (state / 'order').stat().st_ino
        self.installer.present.update(installed)
        requested = list(order if roots is None else roots)
        plan = dict(roots=requested, build_roots=requested, packages=[], source_packages=dict(names),
                    download_size=0, unpacked_size=0)
        call_log = self.root / 'wave-calls.jsonl'
        call_log.unlink(missing_ok=True)

        def source(config, roots, command, binaries=(), controller_mode=None):
            private = Path(config['source']['state'])
            self.assertTrue((state / 'build.lock').is_dir())
            self.assertEqual((state / 'build.lock' / 'pid').read_text().strip(), str(os.getpid()))
            self.assertEqual((state / 'order').stat().st_ino, order_inode)
            self.assertEqual((state / 'order').read_bytes(), original_order)
            self.assertNotEqual(private.resolve(), state.resolve())
            for name in ('edges', 'done', 'failed', 'blocked', 'skipped', 'packages', 'progress', 'order'):
                self.assertFalse((private / name).is_symlink(), name)
            self.assertEqual((private / 'edges').read_bytes(), original_edges)
            with self.assertRaisesRegex(SDKError, 'writer is busy'):
                with directory_lock(state / 'build.lock'):
                    pass
            record = [list(roots), command, controller_mode,
                      (private / 'order').read_text(), (private / 'edges').read_text()]
            with call_log.open('a') as stream:
                stream.write(json.dumps(record) + '\n')
            if build is not None:
                build(roots, private)
            else:
                with (private / 'done').open('a') as stream:
                    for root in roots:
                        stream.write(root + ' ' + names[root] + ' built\n')

        errors = io.StringIO()
        with patch('emberbsd_sdk.sdk_client.run_source', side_effect=source), redirect_stderr(errors):
            install_selection(plan, self.cfg, self.installer, self.cache, self.store,
                              refresh_current=refresh, accepted_release=accepted)
        calls = [json.loads(line) for line in call_log.read_text().splitlines()] if call_log.exists() else []
        self.assertEqual((state / 'order').read_bytes(), original_order)
        self.assertEqual((state / 'order').stat().st_ino, order_inode)
        self.assertEqual((state / 'edges').read_bytes(), original_edges)
        self.assertFalse((state / 'build.lock').exists())
        return calls, errors.getvalue()

    def test_adopted_archive_error_identifies_the_release_that_supplied_it(self):
        app = 'net/app@native'
        published = self._channel([('app', app, 'app-1', [])])
        with patch.object(self.store, 'verify', side_effect=HTTPStatusError(403, 'GET', 'app-1.tgz')):
            with self.assertRaises(ArchiveUnavailable) as failure:
                self._waves([app], [(app, app)], {app: 'app-1'},
                            lambda: (*published, 'new-release'), accepted='initial-release')
        self.assertEqual(failure.exception.release_digest, 'new-release')
        self.assertFalse(self.installer.actions)

    def test_adoption_shares_candidate_inventory_and_refreshes_the_final_plan(self):
        lib, app = 'devel/lib@native', 'net/app@native'
        self.installer.present.update(('lib-1', 'app-1'))
        _adopt_published(self.cfg, self.installer, self.cache, self.store, self.release,
            self.catalogs, {lib: 'lib-1', app: 'app-1'}, [lib, app], {lib, app}, [],
            roots=[app], dependencies={lib: set(), app: {lib}}, release_digest='release')
        self.assertEqual(self.installer.recover_args, [False, False])
        self.assertEqual(self.installer.actions, [])
        self.assertEqual(self.store.calls, [])

    def test_source_wave_reads_each_used_database_once_per_phase(self):
        from emberbsd_sdk.sdk_client import _accept_built_wave, _retain_current
        self.cfg['repositories']['target'] = {'target': {'arch': 'aarch64'}}
        names = {'devel/lib@native': 'lib-1', 'net/app@native': 'app-1',
                 'devel/lib': 'lib-1', 'net/app': 'app-1'}
        pending = set(names)
        self.installer.present.add('lib-1')
        _retain_current(self.cfg, self.installer, names, pending)
        self.assertEqual(pending, set(names) - {'devel/lib@native'})
        self.assertEqual(self.installer.recover_args, [False, False])
        self.installer.present.add('app-1')
        self.installer.target_present.update(('lib-1', 'app-1'))
        receipts = dict(done=[], skipped=[], failed=[], blocked=[])
        _accept_built_wave(self.cfg, self.installer, names, sorted(pending), pending, receipts)
        self.assertEqual(pending, set())
        self.assertEqual(self.installer.recover_args, [False] * 4)

    def test_adoption_refreshes_a_package_removed_during_selection(self):
        lib, app = 'devel/lib@native', 'net/app@native'
        inventories = [{'lib-1', 'app-1'}, {'lib-1'}]
        with patch.object(self.installer, 'installed', side_effect=inventories):
            _adopt_published(self.cfg, self.installer, self.cache, self.store, self.release,
                self.catalogs, {lib: 'lib-1', app: 'app-1'}, [lib, app], {lib, app}, [],
                roots=[app], dependencies={lib: set(), app: {lib}}, release_digest='release')
        self.assertEqual([action[0] for action in self.installer.actions], ['check', 'install', 'configure'])

    def test_running_install_adopts_new_current_between_source_waves(self):
        lib, app = 'devel/lib@native', 'net/app@native'
        published = self._channel([('app', app, 'app-1', [])])
        snapshots = iter(((*self._channel([]), 'same'), (*published, 'newer')))

        def refresh():
            return next(snapshots)

        calls, errors = self._waves(
            [lib, app], [(lib, lib), (lib, app), (app, app)], {lib: 'lib-1', app: 'app-1'}, refresh)
        self.assertEqual([call[0] for call in calls], [[lib]])
        self.assertEqual({call[2] for call in calls}, {'build'})
        self.assertEqual([call[1] for call in self.store.calls],
                         ['current/host/darwin-arm64/app-1.tgz'])
        self.assertIn('Current changed', errors)
        self.assertIn('installing them instead of building', errors)
        self.assertNotIn('generation', errors)

    def test_unchanged_current_does_not_rebuild_or_download(self):
        lib, app = 'devel/lib@native', 'net/app@native'
        empty = (*self._channel([]), 'same')

        def refresh():
            return empty

        calls, errors = self._waves(
            [lib, app], [(lib, lib), (lib, app), (app, app)], {lib: 'lib-1', app: 'app-1'}, refresh)
        self.assertEqual([call[0] for call in calls], [[lib], [app]])
        self.assertEqual(self.store.calls, [])
        self.assertNotIn('Current changed', errors)
        self.assertNotIn('installing them instead of building', errors)

    def test_binary_provider_omits_its_build_tool_but_preserves_direct_inputs(self):
        tool, provider, app = 'devel/tool@native', 'devel/lib@native', 'net/app@native'
        roots = [tool, provider, app]
        names = dict(zip(roots, ['tool-1', 'lib-1', 'app-1']))
        graph = [(tool, provider), (provider, app)]
        channel = (*self._channel([('lib', provider, 'lib-1', [])]), 'published')
        calls, _ = self._waves(roots, graph, names, lambda: channel, roots=[app])
        self.assertEqual([call[0] for call in calls], [[app]])
        self.assertEqual([call[1] for call in self.store.calls], ['current/host/darwin-arm64/lib-1.tgz'])

    def test_installed_provider_tool_is_built_when_another_source_consumer_needs_it(self):
        tool, provider, first, second = ('devel/tool@native', 'devel/lib@native',
                                         'net/first@native', 'net/second@native')
        order = [tool, provider, first, second]
        edges = [(tool, provider), (provider, first), (tool, second)]
        names = dict(zip(order, ['tool-1', 'lib-1', 'first-1', 'second-1']))
        calls, _ = self._waves(order, edges, names, lambda: (*self._channel([]), 'same'),
                               roots=[first, second], installed=['lib-1'])
        self.assertEqual([call[0] for call in calls], [[tool, first], [second]])

    def test_expired_current_is_not_adopted_and_the_build_continues(self):
        lib, app = 'devel/lib@native', 'net/app@native'
        seen = {'n': 0}

        def refresh():
            seen['n'] += 1
            if seen['n'] > 1:
                body = dict(schema='emberbsd.channel.v2', channel='current', issued_at=100, expires_at=300,
                            release=dict(id='rel', path='rel/release.p7m', size=1, sha256='a' * 64))
                parse_channel(json.dumps(body).encode(), 'current', now=300)
            return (*self._channel([]), 'same')

        calls, errors = self._waves(
            [lib, app], [(lib, lib), (lib, app), (app, app)], {lib: 'lib-1', app: 'app-1'}, refresh)
        self.assertEqual([call[0] for call in calls], [[lib], [app]])
        self.assertEqual(self.store.calls, [])
        self.assertIn('expired', errors)
        self.assertNotIn('generation', errors)

    def test_untrusted_current_stops_without_adoption(self):
        lib, app = 'devel/lib@native', 'net/app@native'
        seen = {'n': 0}

        def refresh():
            seen['n'] += 1
            if seen['n'] > 1:
                raise SDKError('CMS signature/certificate verification failed; check trust')
            return (*self._channel([]), 'same')

        with self.assertRaisesRegex(SDKError, 'CMS signature'):
            self._waves([lib, app], [(lib, lib), (lib, app), (app, app)], {lib: 'lib-1', app: 'app-1'}, refresh,
                        build=lambda roots, private: (private / 'done').open('a').write(roots[0] + ' lib-1 built\n'))
        self.assertEqual(self.store.calls, [])
        self.assertNotIn('app-1', self.installer.present)

    def test_unreachable_current_continues_without_a_new_download(self):
        lib, app = 'devel/lib@native', 'net/app@native'
        seen = {'n': 0}

        def refresh():
            seen['n'] += 1
            if seen['n'] > 1:
                store = HTTPStore('https://packages.example')
                connections = [unittest.mock.Mock() for _ in range(3)]
                for connection in connections:
                    connection.getresponse.side_effect = TimeoutError()
                with patch('emberbsd_sdk.release_s3.http.client.HTTPSConnection', side_effect=connections):
                    store.read('current.p7m', 1024)
            return (*self._channel([]), 'same')

        calls, errors = self._waves(
            [lib, app], [(lib, lib), (lib, app), (app, app)], {lib: 'lib-1', app: 'app-1'}, refresh)
        self.assertEqual([call[0] for call in calls], [[lib], [app]])
        self.assertEqual(self.store.calls, [])
        self.assertIn('could not be reread', errors)

    def test_tls_eof_during_channel_reread_continues_the_build(self):
        lib, app = 'devel/lib@native', 'net/app@native'
        seen = {'n': 0}

        def refresh():
            seen['n'] += 1
            if seen['n'] > 1:
                store = HTTPStore('https://packages.example')
                connection = unittest.mock.Mock()
                connection.getresponse.side_effect = ssl.SSLEOFError('unexpected eof')
                with patch('emberbsd_sdk.release_s3.http.client.HTTPSConnection', return_value=connection):
                    store.read('current.p7m', 1024)
            return (*self._channel([]), 'same')

        calls, errors = self._waves(
            [lib, app], [(lib, lib), (lib, app), (app, app)], {lib: 'lib-1', app: 'app-1'}, refresh)
        self.assertEqual([call[0] for call in calls], [[lib], [app]])
        self.assertIn('could not be reread', errors)
        self.assertNotIn('certificate', errors)

    def test_pkgname_mismatch_stays_on_the_source_wave(self):
        app = 'net/app@native'
        published = (*self._channel([('app', app, 'app-2', [])]), 'newer')
        calls, _errors = self._waves([app], [(app, app)], {app: 'app-1'}, lambda: published,
                                     build=lambda roots, private: (private / 'done').open('a').write(roots[0] + ' app-1 built\n'))
        self.assertEqual([call[0] for call in calls], [[app]])
        self.assertEqual(self.store.calls, [])

    def test_newer_installed_native_is_not_replaced_or_rebuilt(self):
        lib = 'devel/lib@native'
        published = (*self._channel([('lib', lib, 'lib-1', [])]), 'newer')
        self.installer.crypto = object()

        def matches(_crypto, pattern, name):
            self.assertEqual(pattern, 'lib>=1')
            return name == 'lib-2'

        with patch('emberbsd_sdk.sdk_client._matches', side_effect=matches):
            calls, errors = self._waves([lib], [(lib, lib)], {lib: 'lib-1'}, lambda: published,
                                        installed={'lib-2'}, build=lambda _roots, _private: None)
        self.assertEqual(calls, [])
        self.assertEqual(self.store.calls, [])
        self.assertNotIn('lib-1', self.installer.present)
        self.assertNotIn('without installing', errors)
        self.assertNotIn('generation', errors)

    def test_published_consumer_keeps_a_newer_installed_dependency(self):
        provider_root, consumer_root = 'textproc/libxml2@native', 'cad/consumer@native'
        installed_name = 'libxml2-2.15.4nb5'
        prefix, database = self.root / 'prefix', self.root / 'pkgdb'
        prefix.mkdir()
        installed_dir = database / installed_name
        installed_dir.mkdir(parents=True)
        (installed_dir / '+CONTENTS').write_text('@cwd /prefix\n@name ' + installed_name + '\n')
        (installed_dir / '+BUILD_INFO').write_text('PROVIDES=/prefix/lib/libxml2.so.2\n')

        def package_archive(path, name, *, depends=(), providers=()):
            contents = '@cwd /producer/prefix\n@name ' + name + '\n' + ''.join(
                '@pkgdep ' + value + '\n' for value in depends)
            info = ''.join('PROVIDES=/producer/prefix/' + value + '\n' for value in providers)
            with tarfile.open(path, 'w:gz') as archive:
                for filename, data in (('+CONTENTS', contents), ('+BUILD_INFO', info)):
                    content = data.encode()
                    member = tarfile.TarInfo(filename)
                    member.size = len(content)
                    archive.addfile(member, io.BytesIO(content))
            return path

        provider = package_archive(self.root / 'provider.tgz', 'libxml2-2.15.4nb4',
                                   providers=('lib/libxml2.so.2',))
        consumer = package_archive(self.root / 'consumer.tgz', 'consumer-1',
                                   depends=('libxml2>=2.14.6nb2',))
        payloads = {'libxml2-2.15.4nb4': provider.read_bytes(), 'consumer-1': consumer.read_bytes()}

        class CatalogStore(Store):
            def verify(self, key, size, sha256, *, sink):
                self.calls.append(('get', key))
                payload = payloads['libxml2-2.15.4nb4' if key.endswith('libxml2-2.15.4nb4.tgz') else 'consumer-1']
                if len(payload) != size or hashlib.sha256(payload).hexdigest() != sha256:
                    raise SDKError('invalid downloaded bytes')
                sink.write(payload)

        class ReuseInstaller(PackageInstaller):
            def __init__(self):
                self.crypto = object()
                self.present = {installed_name}
                self.checked_updates = []
                self.installed_paths = []
            def installed(self, _config, *, recover=True):
                return self.present
            def check(self, _path, _config):
                pass
            def check_updates(self, packages, _archives, _config):
                self.checked_updates.extend(packages)
            def install(self, path, _config, *, checked=False, configure=True, automatic=False):
                self.installed_paths.append(path.name)
            def configure(self, _config):
                pass

        artifacts = []
        for identity, filename, deps in (('provider', 'libxml2-2.15.4nb4.tgz', []),
                                        ('consumer', 'consumer-1.tgz', ['provider'])):
            payload = payloads['libxml2-2.15.4nb4' if identity == 'provider' else 'consumer-1']
            artifacts.append(dict(id=identity, path='native/' + filename, kind='host-package', host=self.host,
                                  target=None, size=len(payload), sha256=hashlib.sha256(payload).hexdigest(),
                                  unpacked_size=1, depends=deps))
        release = dict(release_id='current', artifacts=artifacts)
        catalogs = [dict(repository='native', sets={}, packages=[
            dict(root=provider_root, pkgname='libxml2-2.15.4nb4', artifact='provider'),
            dict(root=consumer_root, pkgname='consumer-1', artifact='consumer')])]
        self._source()
        cfg = dict(host=self.host, prefix=str(prefix), pkgdb=str(database))
        self.cfg = dict(repositories={'native': cfg}, source=self.cfg['source'])
        self._graph([provider_root, consumer_root],
                    [(provider_root, provider_root), (provider_root, consumer_root), (consumer_root, consumer_root)],
                    {provider_root: 'libxml2-2.15.4nb4', consumer_root: 'consumer-1'})
        plan = dict(roots=[provider_root, consumer_root], build_roots=[provider_root, consumer_root], packages=[],
                    source_packages={provider_root: 'libxml2-2.15.4nb4', consumer_root: 'consumer-1'},
                    download_size=0, unpacked_size=0)
        installer, store = ReuseInstaller(), CatalogStore(b'')
        built = []

        def pmatch(_crypto, pattern, name):
            if pattern.startswith('libxml2>='):
                return name in ('libxml2-2.15.4nb4', installed_name)
            return False

        with patch('emberbsd_sdk.sdk_client.check_space'), \
                patch('emberbsd_sdk.package_install.inspect_install_paths'), \
                patch('emberbsd_sdk.package_updates._matches', side_effect=pmatch), \
                patch('emberbsd_sdk.sdk_client._matches', side_effect=pmatch), \
                patch('emberbsd_sdk.package_automatic.finish'), \
                patch('emberbsd_sdk.sdk_client.run_source', side_effect=lambda *_args, **_kwargs: built.append(_args)):
            install_selection(plan, self.cfg, installer, self.cache, store,
                              refresh_current=lambda: (release, catalogs, 'newer'), accepted_release='same')
        self.assertEqual(built, [])
        self.assertEqual(len(installer.installed_paths), 1)
        provider_row = next(item for item in installer.checked_updates if item['root'] == provider_root)
        self.assertEqual(provider_row['pkgname'], installed_name)
        self.assertIsNone(provider_row['artifact'])
        self.assertNotIn('libxml2-2.15.4nb4', installer.present)

    def test_saved_edges_keep_target_fed_native_context(self):
        tool, app = 'cross/cross-libtool-base@native', 'x11/app'
        edges = [(tool, tool), (tool, app), (app, app)]

        self.installer.crypto = object()

        def matches(_crypto, pattern, name):
            return pattern == 'libtool-base>=1' and name == 'libtool-base-2'

        def build(roots, private):
            with (private / 'done').open('a') as stream:
                for root in roots:
                    stream.write(root + ' ' + {tool: 'libtool-base-1', app: 'app-1'}[root] + ' built\n')

        with patch('emberbsd_sdk.sdk_client._matches', side_effect=matches):
            calls, _errors = self._waves(
                [tool, app], edges, {tool: 'libtool-base-1', app: 'app-1'},
                lambda: (*self._channel([]), 'same'), installed={'libtool-base-2'}, build=build)
        self.assertEqual([call[0] for call in calls], [[app]])
        self.assertTrue(all(call[1] == 'build' and call[2] == 'build' for call in calls))
        self.assertIn(f'{tool} {app}', calls[0][4])
        self.assertEqual(calls[0][3].split(), [app])
        self.assertEqual(self.store.calls, [])
        self.assertNotIn('libtool-base-1', self.installer.present)

    def test_target_wave_requires_the_exact_pkgname(self):
        app = 'x11/app'
        with self.assertRaisesRegex(SDKError, 'without installing'):
            self._waves([app], [(app, app)], {app: 'app-1'}, lambda: (*self._channel([]), 'same'),
                        build=lambda _roots, _private: None)

    def test_independent_source_packages_share_one_build_wave(self):
        lib, tool = 'devel/lib@native', 'devel/tool@native'
        calls, _errors = self._waves(
            [lib, tool], [(lib, lib), (tool, tool)], {lib: 'lib-1', tool: 'tool-1'},
            lambda: (*self._channel([]), 'same'))
        self.assertEqual(len(calls), 1)
        self.assertEqual(set(calls[0][0]), {lib, tool})
        self.assertEqual(calls[0][2], 'build')

    def test_missing_saved_graph_keeps_one_selected_build(self):
        self._source()
        plan = dict(roots=['devel/missing@native'], build_roots=['devel/missing@native'], packages=[],
                    source_packages={'devel/missing@native': 'missing-1'}, download_size=0, unpacked_size=0)
        with patch('emberbsd_sdk.sdk_client.build_missing') as build, \
                patch('emberbsd_sdk.sdk_client.run_source') as source:
            install_selection(plan, self.cfg, self.installer, self.cache, self.store,
                              refresh_current=lambda: (self.release, self.catalogs, 'same'),
                              accepted_release='same')
        build.assert_called_once()
        self.assertEqual(build.call_args.args[1], ['devel/missing@native'])
        source.assert_not_called()

    def test_narrowed_order_is_restored_when_the_wave_fails(self):
        lib, app = 'devel/lib@native', 'net/app@native'
        self._source()
        state = self._graph([lib, app], [(lib, lib), (lib, app), (app, app)], {lib: 'lib-1', app: 'app-1'})
        original = (state / 'order').read_bytes()
        inode = (state / 'order').stat().st_ino
        plan = dict(roots=[lib, app], build_roots=[lib, app], packages=[],
                    source_packages={lib: 'lib-1', app: 'app-1'}, download_size=0, unpacked_size=0)

        def source(config, roots, command, binaries=(), controller_mode=None):
            private = Path(config['source']['state'])
            self.assertEqual(roots, [lib])
            self.assertEqual((private / 'order').read_text().split(), [lib])
            self.assertEqual((state / 'order').stat().st_ino, inode)
            self.assertIn(f'{lib} {app}', (private / 'edges').read_text())
            raise SDKError('Ports build failed (1); compatible objects and logs were retained')

        with patch('emberbsd_sdk.sdk_client.run_source', side_effect=source):
            with self.assertRaisesRegex(SDKError, 'Ports build failed'):
                install_selection(plan, self.cfg, self.installer, self.cache, self.store,
                                  refresh_current=lambda: (*self._channel([]), 'same'),
                                  accepted_release='same')
        self.assertEqual((state / 'order').read_bytes(), original)
        self.assertEqual((state / 'order').stat().st_ino, inode)
        self.assertFalse((state / 'build.lock').exists())

    def test_http_status_during_channel_reread_does_not_restart_the_install(self):
        lib, app = 'devel/lib@native', 'net/app@native'
        for status in (404, 503):
            with self.subTest(status=status):
                seen = {'n': 0}

                def refresh(status=status):
                    seen['n'] += 1
                    if seen['n'] > 1:
                        raise HTTPStatusError(status, 'GET', '/current.p7m')
                    return (*self._channel([]), 'same')

                calls, errors = self._waves(
                    [lib, app], [(lib, lib), (lib, app), (app, app)], {lib: 'lib-1', app: 'app-1'}, refresh)
                self.assertEqual([call[0] for call in calls], [[lib], [app]])
                self.assertIn(f'HTTP {status}', errors)
                self.assertIn('could not be reread', errors)
                self.assertNotIn('displaced', errors)

    def test_certificate_schema_and_not_yet_valid_stop_the_reread(self):
        lib, app = 'devel/lib@native', 'net/app@native'
        graph = ([lib, app], [(lib, lib), (lib, app), (app, app)], {lib: 'lib-1', app: 'app-1'})

        def certificate():
            store = HTTPStore('https://packages.example')
            connection = unittest.mock.Mock()
            connection.request.side_effect = ssl.SSLCertVerificationError('invalid certificate')
            with patch('emberbsd_sdk.release_s3.http.client.HTTPSConnection', return_value=connection):
                store.read('current.p7m', 1024)

        def not_yet_valid():
            body = dict(schema='emberbsd.channel.v2', channel='current', issued_at=100, expires_at=300,
                        release=dict(id='rel', path='rel/release.p7m', size=1, sha256='a' * 64))
            parse_channel(json.dumps(body).encode(), 'current', now=99)

        def schema():
            body = dict(schema='emberbsd.channel.v1', channel='current', issued_at=100, expires_at=300,
                        release=dict(id='rel', path='rel/release.p7m', size=1, sha256='a' * 64))
            parse_channel(json.dumps(body).encode(), 'current', now=200)

        def signature():
            raise SDKError('CMS signature/certificate verification failed; check trust')

        cases = (
            (certificate, 'certificate verification failed', False),
            (not_yet_valid, 'not yet valid', False),
            (schema, 'unsupported channel schema', False),
            (signature, 'CMS signature', False),
        )
        for failure, message, expired in cases:
            with self.subTest(message=message):
                seen = {'n': 0}

                def refresh(failure=failure):
                    seen['n'] += 1
                    if seen['n'] > 1:
                        failure()
                    return (*self._channel([]), 'same')

                with self.assertRaisesRegex(SDKError, message) as caught:
                    self._waves(*graph, refresh)
                self.assertEqual(isinstance(caught.exception, (TransportError, ChannelExpired, HTTPStatusError)), expired)

    def test_broken_catalog_closure_is_not_a_source_build(self):
        app = 'net/app@native'
        published = (*self._channel([('app', app, 'app-1', ['missing'])]), 'newer')
        with self.assertRaisesRegex(SDKError, 'authenticated catalog closure is incomplete'):
            self._waves([app], [(app, app)], {app: 'app-1'}, lambda: published)

    def test_exact_catalog_upgrade_replaces_an_older_install(self):
        lib = 'devel/lib@native'
        published = (*self._channel([('lib', lib, 'lib-2', [])]), 'newer')
        self.installer.crypto = object()

        def matches(_crypto, pattern, name):
            self.assertEqual((pattern, name), ('lib>=2', 'lib-1'))
            return False

        with patch('emberbsd_sdk.sdk_client._matches', side_effect=matches):
            calls, errors = self._waves([lib], [(lib, lib)], {lib: 'lib-2'}, lambda: published, installed={'lib-1'})
        self.assertEqual(calls, [])
        self.assertEqual([call[1] for call in self.store.calls], ['current/host/darwin-arm64/lib-2.tgz'])
        self.assertIn('installing them instead of building', errors)

    def test_skipped_native_blocks_the_dependent(self):
        lib, app = 'devel/lib@native', 'net/app@native'
        def build(roots, private):
            with (private / 'skipped').open('a') as stream:
                stream.write(lib + ' skipped PKG_SKIP_REASON\n')

        with self.assertRaisesRegex(SDKError, 'did not build'):
            self._waves([lib, app], [(lib, lib), (lib, app), (app, app)], {lib: 'lib-1', app: 'app-1'},
                        lambda: (*self._channel([]), 'same'), build=build)
        calls = [json.loads(line) for line in (self.root / 'wave-calls.jsonl').read_text().splitlines()]
        self.assertEqual([call[0] for call in calls], [[lib]])

    def test_target_acceptance_ignores_the_native_package_database(self):
        app = 'x11/app'
        self.cfg['repositories']['target'] = dict(
            target=dict(arch='aarch64', triplet='aarch64--netbsd', abi='emberbsd-11', runtime='llvm'),
            prefix=str(self.root / 'target'), pkgdb=str(self.root / 'target-pkgdb'))
        self.installer.present.add('app-1')
        with self.assertRaisesRegex(SDKError, 'without installing'):
            self._waves([app], [(app, app)], {app: 'app-1'}, lambda: (*self._channel([]), 'same'),
                        build=lambda _roots, _private: None)

    def test_shared_stage_pair_stays_in_one_wave(self):
        llvm, devel = 'lang/llvm', 'lang/llvm-devel'
        calls, _errors = self._waves(
            [llvm, devel], [(llvm, llvm), (llvm, devel), (devel, devel)],
            {llvm: 'llvm-1', devel: 'llvm-devel-1'}, lambda: (*self._channel([]), 'same'))
        self.assertEqual([call[0] for call in calls], [[llvm, devel]])
        self.assertEqual(calls[0][3].split(), [llvm, devel])

    def test_shared_stage_pair_waits_for_another_dependency(self):
        llvm, devel, gate, held = 'lang/llvm', 'lang/llvm-devel', 'devel/gate', 'devel/held'
        calls, _errors = self._waves(
            [llvm, gate, held, devel],
            [(llvm, llvm), (gate, gate), (held, held), (devel, devel),
             (gate, held), (llvm, devel), (held, devel)],
            {llvm: 'llvm-1', devel: 'llvm-devel-1', gate: 'gate-1', held: 'held-1'},
            lambda: (*self._channel([]), 'same'))
        self.assertEqual(calls[0][0], [llvm, gate])
        self.assertNotIn(devel, calls[0][0])

    def test_newer_target_is_not_scheduled_for_replacement(self):
        app = 'x11/app'
        self.cfg['repositories']['target'] = dict(
            target=dict(arch='aarch64', triplet='aarch64--netbsd', abi='emberbsd-11', runtime='llvm'),
            prefix=str(self.root / 'target'), pkgdb=str(self.root / 'target-pkgdb'))
        self.installer.target_present.add('app-9')
        self.installer.crypto = object()

        def matches(_crypto, pattern, name):
            self.assertEqual((pattern, name), ('app>=1', 'app-9'))
            return True

        with patch('emberbsd_sdk.sdk_client._matches', side_effect=matches):
            calls, _errors = self._waves([app], [(app, app)], {app: 'app-1'},
                                         lambda: (*self._channel([]), 'same'))
        self.assertEqual(calls, [])
        self.assertIn('app-9', self.installer.target_present)

    def test_older_target_is_still_scheduled(self):
        app = 'x11/app'
        self.cfg['repositories']['target'] = dict(
            target=dict(arch='aarch64', triplet='aarch64--netbsd', abi='emberbsd-11', runtime='llvm'),
            prefix=str(self.root / 'target'), pkgdb=str(self.root / 'target-pkgdb'))
        self.installer.target_present.add('app-0')
        self.installer.crypto = object()

        def matches(_crypto, pattern, name):
            self.assertEqual((pattern, name), ('app>=1', 'app-0'))
            return False

        with patch('emberbsd_sdk.sdk_client._matches', side_effect=matches):
            calls, _errors = self._waves([app], [(app, app)], {app: 'app-1'},
                                         lambda: (*self._channel([]), 'same'))
        self.assertEqual([call[0] for call in calls], [[app]])

    def test_uncompared_target_is_not_replaced(self):
        app = 'x11/app'
        self.cfg['repositories']['target'] = dict(
            target=dict(arch='aarch64', triplet='aarch64--netbsd', abi='emberbsd-11', runtime='llvm'),
            prefix=str(self.root / 'target'), pkgdb=str(self.root / 'target-pkgdb'))
        self.installer.target_present.add('app-9')
        with self.assertRaisesRegex(SDKError, 'without proof it is older'):
            self._waves([app], [(app, app)], {app: 'app-1'}, lambda: (*self._channel([]), 'same'))

    def test_done_receipt_must_name_the_graph_package(self):
        app = 'x11/app'

        def build(_roots, private):
            with (private / 'done').open('a') as stream:
                stream.write('x11/app app-9 other\n')

        with self.assertRaisesRegex(SDKError, 'does not match the graph'):
            self._waves([app], [(app, app)], {app: 'app-1'}, lambda: (*self._channel([]), 'same'), build=build)

    def test_channel_reread_keeps_the_source_lock(self):
        lib, app = 'devel/lib@native', 'net/app@native'
        seen = {'n': 0}

        def refresh():
            seen['n'] += 1
            if seen['n'] > 1:
                state = self.root / 'state'
                self.assertTrue((state / 'build.lock').is_dir())
                self.assertNotEqual((state / 'build.lock' / 'pid').read_text().strip(), str(os.getpid()))
                with self.assertRaisesRegex(SDKError, 'writer is busy'):
                    with directory_lock(state / 'build.lock'):
                        pass
            return (*self._channel([]), 'same')

        calls, _errors = self._waves(
            [lib, app], [(lib, lib), (lib, app), (app, app)], {lib: 'lib-1', app: 'app-1'}, refresh)
        self.assertEqual([call[0] for call in calls], [[lib], [app]])
        self.assertFalse((self.root / 'state' / 'build.lock').exists())

    def test_shared_stage_grouping_follows_each_role(self):
        llvm, native, devel, native_devel = (
            'lang/llvm', 'lang/llvm@native', 'lang/llvm-devel', 'lang/llvm-devel@native')
        blocker, later = 'devel/blocker', 'devel/later'
        order = [llvm, native, devel, native_devel, blocker, later]
        deps = {
            llvm: [],
            native: [blocker],
            devel: [llvm],
            native_devel: [native],
            blocker: [later],
            later: [blocker],
        }
        code = (
            'import json\n'
            'from emberbsd_sdk.sdk_client import _ready_wave\n'
            f'order = {order!r}\n'
            f'deps = {deps!r}\n'
            'print(json.dumps(_ready_wave(order, deps, set(order))))\n'
        )
        checkout = Path(__file__).resolve().parents[1]
        results = []
        for seed in range(8):
            env = os.environ.copy()
            env['PYTHONHASHSEED'] = str(seed)
            env['PYTHONPATH'] = str(checkout / 'src')
            out = subprocess.check_output([sys.executable, '-c', code], env=env, cwd=checkout)
            results.append(out)
        self.assertEqual(len(set(results)), 1)
        self.assertEqual(json.loads(results[0]), [llvm, devel])

    def test_ports_receipt_rotation_does_not_change_the_shared_order(self):
        self._source()
        lib, app = 'devel/lib@native', 'net/app@native'
        state = self._graph([lib, app], [(lib, lib), (lib, app), (app, app)], {lib: 'lib-1', app: 'app-1'})
        (state / 'failed').write_text('old/failed failed\n')
        (state / 'progress').write_text('start old/pkg\n')
        inode = (state / 'order').stat().st_ino
        marker = self.root / 'private-state'
        script = self.root / 'rotate-receipts.sh'
        script.write_text("""#!/bin/sh
set -eu
state=$1
printf '%s' "$state" > "$2"
grep -F 'devel/lib@native net/app@native' "$state/edges" >/dev/null
grep -qx 'devel/lib@native' "$state/order"
mv "$state/failed" "$state/failed.rotated"
printf '%s\\n' 'devel/lib@native failed' > "$state/failed"
printf '%s\\n' 'net/app@native app-1 built' >> "$state/done"
printf '%s\\n' 'start devel/lib@native' >> "$state/progress"
""")
        script.chmod(0o755)

        def source(config, roots, command, binaries=(), controller_mode=None):
            private = Path(config['source']['state'])
            self.assertEqual((roots, command, controller_mode), ([lib], 'build', 'build'))
            self.assertFalse((private / 'failed').is_symlink())
            self.assertTrue((state / 'build.lock').is_dir())
            self.assertEqual((state / 'order').stat().st_ino, inode)
            subprocess.run([str(script), config['source']['state'], str(marker)], check=True)

        with patch('emberbsd_sdk.sdk_client.run_source', side_effect=source):
            session = SourceWaveLock(state)
            try:
                receipts = session.build(self.cfg, [lib], [])
            finally:
                session.close()
        private = Path(marker.read_text())
        self.assertFalse(private.exists())
        self.assertEqual((state / 'order').stat().st_ino, inode)
        self.assertEqual((state / 'order').read_text().splitlines(), [lib, app])
        self.assertTrue((state / 'edges').is_file())
        self.assertFalse((state / 'edges').is_symlink())
        self.assertEqual(receipts['failed'], [[lib, 'failed']])
        self.assertEqual(receipts['done'], [[app, 'app-1', 'built']])
        self.assertEqual((state / 'failed').read_text().splitlines(), ['old/failed failed', lib + ' failed'])
        self.assertEqual((state / 'progress').read_text().splitlines(), ['start old/pkg', 'start devel/lib@native'])
        self.assertFalse((state / 'build.lock').exists())
        self.assertFalse((state / 'failed.rotated').exists())


class CatalogIndexTests(unittest.TestCase):
    def test_mixed_roots_are_not_one_plan(self):
        from emberbsd_sdk.sdk_client import catalog_index, installation_plan, _read_only_directories
        host = dict(os='NetBSD', arch='amd64', abi='netbsd-11', runtime='libc++')
        del host
        target = dict(arch='x86_64', triplet='x86_64--netbsd', abi='netbsd-11', runtime='libc++')
        empty = tempfile.TemporaryDirectory()
        self.addCleanup(empty.cleanup)
        prefix = Path(empty.name) / 'pkg'
        pkgdb = prefix / 'pkgdb'
        prefix.mkdir()
        pkgdb.mkdir()
        cfg = dict(repositories={
            'netbsd-amd64': dict(target=target, prefix=str(prefix), pkgdb=str(pkgdb),
                                 os_version='11.0', install_mode='native'),
            'other': dict(target=dict(target), prefix='/other', pkgdb='/other/pkgdb',
                          os_version='11.0', install_mode='native'),
        })
        def artifact(name, deps):
            return dict(id=name, path=f'netbsd-amd64/{name}.tgz', kind='target-package',
                        host=None, target=target, size=100 + len(name), sha256='ab' * 32,
                        unpacked_size=200, depends=deps)
        release = dict(release_id='current-test', artifacts=[
            artifact('browser', []), artifact('lib', []), artifact('game', []), artifact('tool', [])])
        catalogs = [dict(repository='netbsd-amd64', sets={'desktop': ['www/blanc', 'games/game']}, packages=[
            dict(root='www/blanc', pkgname='ember-browser-1.46.0nb1', artifact='browser'),
            dict(root='devel/libxml2', pkgname='libxml2-2.15.4nb5', artifact='lib'),
            dict(root='games/game', pkgname='game-2.0', artifact='game'),
            dict(root='textproc/tool', pkgname='py-tool-1', artifact='tool'),
        ]), dict(repository='ignored', sets={}, packages=[
            dict(root='www/other', pkgname='other-1', artifact='browser')])]
        installer = Installer()
        installer.target_present = {'ember-browser-1.46.0nb1', 'libxml2-2.15.4nb4', 'game-3.0'}
        index = catalog_index(release, catalogs, cfg, installer)
        self.assertFalse(index['desktop_metadata'])
        self.assertEqual(index['desktop_binding'], 'installed-pkgdb')
        self.assertEqual(index['counts']['desktop'], 0)
        self.assertEqual(index['release_id'], 'current-test')
        self.assertEqual(index['counts']['total'], 4)
        self.assertEqual(index['counts']['package'], 2)
        self.assertEqual(index['counts']['library'], 2)
        by_root = {row['root']: row for row in index['packages']}
        self.assertEqual(by_root['www/blanc']['action'], 'installed')
        self.assertEqual(by_root['www/blanc']['role'], 'package')
        self.assertEqual(by_root['devel/libxml2']['role'], 'library')
        self.assertEqual(by_root['textproc/tool']['role'], 'library')
        self.assertEqual(by_root['games/game']['role'], 'package')
        self.assertEqual(by_root['devel/libxml2']['action'], 'version-uncompared')
        self.assertNotIn('other-1', [row['pkgname'] for row in index['packages']])
        cache = tempfile.TemporaryDirectory()
        self.addCleanup(cache.cleanup)
        one = installation_plan(release, catalogs, cfg, installer, PackageCache(Path(cache.name)),
                                roots=['www/blanc'])
        self.assertEqual([row['root'] for row in one['packages']], ['www/blanc'])
        self.assertGreater(index['counts']['total'], len(one['packages']))

        def matches(_crypto, _pattern, name):
            return name == 'game-3.0'

        installer.crypto = object()
        with patch('emberbsd_sdk.sdk_client._matches', side_effect=matches):
            upgraded = catalog_index(release, catalogs, cfg, installer)
        actions = {row['root']: row['action'] for row in upgraded['packages']}
        self.assertEqual(actions['devel/libxml2'], 'upgrade')
        self.assertEqual(actions['games/game'], 'installed-newer')
        overridden = _read_only_directories(
            dict(state_dir='/root/state', cache_dir='/root/cache'), Path('/home/maks/.local/state'),
            Path('/home/maks/.cache'), 'catalog')
        self.assertEqual(overridden['state_dir'], '/home/maks/.local/state')
        self.assertEqual(overridden['cache_dir'], '/home/maks/.cache')
        with self.assertRaises(SDKError):
            _read_only_directories(dict(state_dir='/root/state'), Path('/tmp/state'), None, 'install')
        with self.assertRaises(SDKError):
            _read_only_directories(dict(state_dir='/root/state'), Path('relative'), None, 'catalog')


if __name__ == '__main__':
    unittest.main()
