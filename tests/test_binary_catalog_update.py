# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Sparse composition reuses authenticated current package metadata."""

from copy import deepcopy
import hashlib
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_binary_catalog import BinaryReleaseFixture, graph
from emberbsd_sdk import binary_release
from emberbsd_sdk.errors import SDKError
from emberbsd_sdk.binary_release import load_catalogs
from emberbsd_sdk.jsonio import json_bytes
from emberbsd_sdk.release_cli import seal_release


class BinaryCatalogUpdateTests(BinaryReleaseFixture):
    def baseline(self):
        repo = self.repository()
        release = self.compose()
        return repo, release, self.work / 'release'

    def load(self, directory):
        return load_catalogs(self.crypto, directory / 'release.p7m', directory,
                             self.ca.certificate, ())

    def test_recover_only_signed_indexes_after_a_clean_provider_replacement(self):
        import gzip
        import json
        import shutil
        from emberbsd_sdk.catalog_recovery import recover

        repo, draft, before = self.baseline()
        after = self.work / 'withdrawn'
        shutil.copytree(before, after)
        provider = next(item for item in draft['artifacts'] if item['path'].endswith('/lib-1.0.tgz'))
        catalog_file = after / 'arm64/catalog.json'
        catalog = json.loads(catalog_file.read_bytes())
        catalog.update(packages=[], sets={name: [] for name in catalog['sets']})
        catalog_file.write_bytes(json_bytes(catalog))
        (after / 'arm64/pkg_summary.gz').write_bytes(gzip.compress(b'', mtime=0))
        index = json_bytes(dict(schema='emberbsd.withdrawals.v1', artifacts=[
            dict(id=provider['id'], sha256=provider['sha256'])]))
        (after / 'arm64/withdrawals.json').write_bytes(index)
        catalog_art = next(item for item in draft['artifacts'] if item['id'] == 'arm64-catalog')
        catalog_art['unpacked_size'] = catalog_file.stat().st_size
        draft['artifacts'].append(dict(catalog_art, id='arm64-withdrawals', path='arm64/withdrawals.json',
                                       depends=[], unpacked_size=len(index)))
        draft.update(release_id='withdrawn', created_at=2)
        (after / 'release.p7m').unlink()
        seal_release(self.crypto, json_bytes(draft), after, self.leaf, self.ca.certificate, after / 'release.p7m')
        for directory in (before, after):
            for package in (directory / 'arm64').glob('*.tgz'):
                package.unlink()

        self.spec.update(release_id='replacement', created_at=3)
        value = graph()
        next(node for node in value['nodes'] if node['id'] == 'target:devel/lib')['version'] = '2.0'
        self.graph_path.write_bytes(json_bytes(value))
        repo.update(sets=[], roots=['devel/lib'], packages={'target:devel/lib': self.package('devel/lib', version='2.0')})
        current = self.work / 'replacement'
        self.compose(current=after, output=current)
        output = self.work / 'recovered'
        sysroot = self.work / 'target-root'
        sysroot.mkdir()
        roots = {'arm64': sysroot}
        recover(self.crypto, current, [(before, after)], roots, output, self.leaf, self.ca.certificate, 'recovered')
        release, catalogs = self.load(output)
        self.assertEqual(release['release_id'], 'recovered')
        self.assertEqual(catalogs[0]['sets']['app'], ['net/app'])
        self.assertIn('lib-2.0', [item['pkgname'] for item in catalogs[0]['packages']])
        self.assertEqual(len(catalogs[0]['packages']), 4)
        self.assertFalse(list(output.rglob('*.tgz')))
        self.assertEqual((output / 'arm64/withdrawals.json').read_bytes(), index)
        untouched = self.work / 'unchanged'
        result = recover(self.crypto, output, [(before, after)], roots, untouched,
                         self.leaf, self.ca.certificate, 'no-change')
        self.assertEqual(result['release_id'], 'recovered')
        self.assertFalse(untouched.exists())
        with (before / 'arm64/pkg_summary.gz').open('ab') as stream:
            stream.write(b'changed')
        with self.assertRaises(SDKError):
            recover(self.crypto, output, [(before, after)], roots, untouched,
                    self.leaf, self.ca.certificate, 'tampered')
        self.assertFalse(untouched.exists())

    def test_addition_reuses_old_packages_without_old_payload_bodies(self):
        repo, _, current = self.baseline()
        for package in (current / 'arm64').glob('*.tgz'):
            package.unlink()

        value = graph()
        value['nodes'].append(dict(id='target:net/new', version='1.0',
            input_sha256='c' * 64, dependencies=[dict(id='target:devel/lib', kind='runtime')]))
        self.graph_path.write_bytes(json_bytes(value))
        repo['sets'] = []
        repo['roots'] = ['net/new']
        repo['packages'] = {'target:net/new': self.package('net/new', depends=('lib>=1',))}
        self.spec['repositories'] = [repo]
        self.spec.update(release_id='addition', created_at=2)

        result = self.compose(current=current, output=self.work / 'addition')

        _, catalogs = self.load(self.work / 'addition')
        self.assertEqual({item['root'] for item in catalogs[0]['packages']},
                         {'net/app', 'net/other', 'devel/lib', 'devel/lib-devel', 'net/new'})
        self.assertTrue((self.work / 'addition/arm64/new-1.0.tgz').is_file())
        self.assertFalse((self.work / 'addition/arm64/app-1.0.tgz').exists())
        new = next(item for item in catalogs[0]['packages'] if item['root'] == 'net/new')
        artifact = next(item for item in result['artifacts'] if item['id'] == new['artifact'])
        self.assertEqual(artifact['depends'], [next(item['artifact'] for item in catalogs[0]['packages']
                                                    if item['root'] == 'devel/lib')])

    def test_compose_keeps_withdrawal_indexes_and_admits_only_clean_replacements(self):
        import hashlib
        repo, draft, current = self.baseline()
        app = next(a for a in draft['artifacts'] if a['path'].endswith('/app-1.0.tgz'))
        rejected_dir = self.work / 'withdrawn-input'
        rejected_dir.mkdir()
        rejected = rejected_dir / 'app-2.0.tgz'
        raw = self.package('net/app', version='2.0', depends=('lib>=1',))
        self.crypto.sign_package(raw, rejected, self.leaf, self.ca.certificate)
        digest = hashlib.sha256(rejected.read_bytes()).hexdigest()
        data = json_bytes(dict(schema='emberbsd.withdrawals.v1',
                               artifacts=[dict(id=app['id'], sha256=digest)]))
        paths = []
        for name in ('arm64', 'other-target', 'third-target', 'host'):
            path = name + '/withdrawals.json'
            (current / name).mkdir(exist_ok=True)
            (current / path).write_bytes(data)
            paths.append(path)
            draft['artifacts'].append(dict(app, id=name + '-withdrawals', kind='package-index',
                                           path=path, depends=[], unpacked_size=len(data)))
        sealed = current / 'with-withdrawals.p7m'
        seal_release(self.crypto, json_bytes(draft), current, self.leaf, self.ca.certificate, sealed)
        sealed.replace(current / 'release.p7m')
        self.spec['release_id'] = 'replacement'
        repo.update(sets=[], roots=['net/app'])
        for version, package in [('2.0', rejected), ('3.0', self.package('net/app', version='3.0',
                                                                          depends=('lib>=1',)))]:
            value = graph()
            next(node for node in value['nodes'] if node['id'] == 'target:net/app')['version'] = version
            self.graph_path.write_bytes(json_bytes(value))
            repo['packages'] = {'target:net/app': str(package)}
            if version == '2.0':
                with self.assertRaisesRegex(SDKError, 'withdrawn package bytes'):
                    self.compose(current=current, output=self.work / 'rejected')
            else:
                output = self.work / 'clean-replacement'
                release = self.compose(current=current, output=output)
        hashes = {a['path']: a['sha256'] for a in release['artifacts']}
        for path in paths:
            self.assertEqual((output / path).read_bytes(), data)
            self.assertEqual(hashes[path], hashlib.sha256(data).hexdigest())
        self.assertIn('arm64/app-3.0.tgz', hashes)

    def _add_bootstrap_artifact(self, directory, release):
        from emberbsd_sdk.binary_release import _artifact
        host = dict(os='Darwin', arch='arm64', abi='macos-27', runtime='libSystem')
        repo = dict(host=host, target=None)
        payload = directory / 'bootstrap' / 'tool.tar'
        payload.parent.mkdir()
        payload.write_bytes(b'unchanged bootstrap bytes\n')
        draft = deepcopy(release)
        draft['artifacts'].append(_artifact(repo, 'bootstrap-tool', 'bootstrap/tool.tar',
            'bootstrap', size=payload.stat().st_size))
        new_envelope = directory / 'release-with-bootstrap.p7m'
        seal_release(self.crypto, json_bytes(draft), directory, self.leaf,
                     self.ca.certificate, new_envelope)
        (directory / 'release.p7m').write_bytes(new_envelope.read_bytes())

    def source_graph_changed_addition(self, *, depends=('app>=1',)):
        repo, release, current = self.baseline()
        for package in (current / 'arm64').glob('*.tgz'):
            package.unlink()
        value = graph()
        # The current archive is unchanged. A different source profile no
        # longer records its dependency, which remains in the signed release.
        next(node for node in value['nodes'] if node['id'] == 'target:net/app')['dependencies'] = []
        value['nodes'].append(dict(id='target:net/new', version='1.0',
            input_sha256='c' * 64, dependencies=[dict(id='target:net/app', kind='runtime')]))
        self.graph_path.write_bytes(json_bytes(value))
        repo['sets'] = []
        repo['roots'] = ['net/new']
        repo['packages'] = {'target:net/new': self.package('net/new', depends=depends)}
        self.spec['repositories'] = [repo]
        self.spec.update(release_id='source-graph-changed', created_at=2)
        return release, current

    def source_newer_reused_dependency(self, *, depends=('app>=1',),
                                      required='/usr/pkg/lib/libfixture.so.1', source_only=True):
        repo = self.repository(lib_options={'extra_build_info':
            'PROVIDES=/usr/pkg/lib/libfixture.so.1\n'})
        previous = self.compose()
        current = self.work / 'release'
        for package in (current / 'arm64').glob('*.tgz'):
            package.unlink()
        value = graph()
        app = next(node for node in value['nodes'] if node['id'] == 'target:net/app')
        app['version'] = '2.0'
        # The reused binary still depends on lib, not this newer source edge.
        if source_only:
            app['dependencies'] = [dict(id='target:lang/new-tool', kind='runtime')]
        value['nodes'].append(dict(id='target:lang/new-tool', version='1.0',
            input_sha256='d' * 64, dependencies=[]))
        value['nodes'].append(dict(id='target:net/new', version='1.0',
            input_sha256='c' * 64, dependencies=[dict(id='target:net/app', kind='runtime')]))
        self.graph_path.write_bytes(json_bytes(value))
        repo['sets'] = []
        repo['roots'] = ['net/new']
        repo['packages'] = {'target:net/new': self.package('net/new', depends=depends,
            extra_build_info='REQUIRES=' + required + '\n')}
        self.spec.update(release_id='newer-source-dependency', created_at=2)
        return previous, current, repo

    def test_newer_source_dependency_reuses_signed_compatible_binary_and_edges(self):
        previous, current, _ = self.source_newer_reused_dependency()
        result = self.compose(current=current, output=self.work / 'compatible')
        old_app = next(item for item in previous['artifacts'] if item['path'].endswith('/app-1.0.tgz'))
        new_app = next(item for item in result['artifacts'] if item['id'] == old_app['id'])
        self.assertEqual(new_app, old_app)
        self.assertTrue(old_app['depends'])
        _, catalogs = self.load(self.work / 'compatible')
        self.assertNotIn('lang/new-tool', {item['root'] for item in catalogs[0]['packages']})

    def test_newer_source_dependency_rejects_incompatible_depends(self):
        _, current, _ = self.source_newer_reused_dependency(depends=('app>=2',))
        with self.assertRaisesRegex(SDKError, 'dependency absent or ambiguous'):
            self.compose(current=current, output=self.work / 'incompatible-newer-source')

    def test_newer_source_dependency_rejects_missing_required_file(self):
        _, current, _ = self.source_newer_reused_dependency(required='/usr/pkg/lib/libmissing.so.1')
        with self.assertRaisesRegex(SDKError, 'runtime file absent'):
            self.compose(current=current, output=self.work / 'missing-newer-source')

    def test_newer_source_explicit_root_still_requires_new_binary(self):
        _, current, repo = self.source_newer_reused_dependency(source_only=False)
        repo['roots'].append('net/app')
        with self.assertRaisesRegex(SDKError, 'missing runtime binary: target:net/app'):
            self.compose(current=current, output=self.work / 'explicit-newer-source')

    def test_newer_source_supplied_old_binary_is_rejected(self):
        _, current, repo = self.source_newer_reused_dependency(source_only=False)
        repo['packages']['target:net/app'] = str(self.work / 'app-1.0-NetBSD-aarch64/app-1.0.tgz')
        with self.assertRaisesRegex(SDKError, 'archive name/path/version differs from graph'):
            self.compose(current=current, output=self.work / 'supplied-old-source')

    def test_reused_node_does_not_require_new_source_only_descendant(self):
        previous, current = self.source_graph_changed_addition()
        value = graph()
        value['nodes'].append(dict(id='target:lang/flang', version='1.0',
            input_sha256='d' * 64, dependencies=[]))
        next(node for node in value['nodes'] if node['id'] == 'target:net/app')['dependencies'].append(
            dict(id='target:lang/flang', kind='runtime'))
        value['nodes'].append(dict(id='target:net/new', version='1.0',
            input_sha256='c' * 64, dependencies=[dict(id='target:net/app', kind='runtime')]))
        self.graph_path.write_bytes(json_bytes(value))
        result = self.compose(current=current, output=self.work / 'pruned')
        old = next(item for item in previous['artifacts'] if item['path'].endswith('/app-1.0.tgz'))
        self.assertEqual(next(item for item in result['artifacts'] if item['id'] == old['id']), old)
        _, catalogs = self.load(self.work / 'pruned')
        self.assertNotIn('lang/flang', {item['root'] for item in catalogs[0]['packages']})

    def test_additions_same_name_also_prunes_source_only_descendant(self):
        from emberbsd_sdk.binary_release import compose
        _, current = self.source_graph_changed_addition()
        value = graph()
        value['nodes'].append(dict(id='target:lang/flang', version='1.0', input_sha256='d' * 64, dependencies=[]))
        next(node for node in value['nodes'] if node['id'] == 'target:net/app')['dependencies'].append(
            dict(id='target:lang/flang', kind='runtime'))
        value['nodes'].append(dict(id='target:net/new', version='1.0', input_sha256='c' * 64,
            dependencies=[dict(id='target:net/app', kind='runtime')]))
        self.graph_path.write_bytes(json_bytes(value))
        self.spec['repositories'][0]['packages']['target:net/app'] = str(self.work / 'app-1.0-NetBSD-aarch64/app-1.0.tgz')
        self.record_reuse(self.spec['repositories'][0]['packages']['target:net/new'], '1' * 64)
        compose(self.crypto, self.spec, self.ports, self.work / 'addition-pruned',
                self.leaf, self.ca.certificate, current=current, additions=True)

    def test_reused_boundary_does_not_bypass_downgrade_or_signature(self):
        _, current = self.source_graph_changed_addition()
        value = graph()
        next(node for node in value['nodes'] if node['id'] == 'target:net/app')['version'] = '0.9'
        value['nodes'].append(dict(id='target:net/new', version='1.0', input_sha256='c' * 64,
            dependencies=[dict(id='target:net/app', kind='runtime')]))
        self.graph_path.write_bytes(json_bytes(value))
        self.compose(current=current, output=self.work / 'retained-newer')
        _, catalogs = self.load(self.work / 'retained-newer')
        retained = next(item for item in catalogs[0]['packages'] if item['root'] == 'net/app')
        self.assertEqual(retained['pkgname'], 'app-1.0')
        self.spec['repositories'][0]['roots'].append('net/app')
        with self.assertRaisesRegex(SDKError, 'downgrade'):
            self.compose(current=current, output=self.work / 'downgrade')
        self.spec['repositories'][0]['roots'].remove('net/app')
        envelope = current / 'release.p7m'
        envelope.write_bytes(envelope.read_bytes()[:-20] + b'corrupt-signature')
        with self.assertRaises(SDKError):
            self.compose(current=current, output=self.work / 'bad-signature')

    def test_explicit_descendant_is_not_pruned(self):
        _, current = self.source_graph_changed_addition()
        value = graph()
        value['nodes'].append(dict(id='target:lang/flang', version='1.0', input_sha256='d' * 64, dependencies=[]))
        next(node for node in value['nodes'] if node['id'] == 'target:net/app')['dependencies'].append(
            dict(id='target:lang/flang', kind='runtime'))
        value['nodes'].append(dict(id='target:net/new', version='1.0', input_sha256='c' * 64,
            dependencies=[dict(id='target:net/app', kind='runtime')]))
        self.graph_path.write_bytes(json_bytes(value))
        self.spec['repositories'][0]['roots'].append('lang/flang')
        with self.assertRaisesRegex(SDKError, 'missing runtime binary: target:lang/flang'):
            self.compose(current=current, output=self.work / 'explicit-missing')

    def test_new_node_missing_source_dependency_is_not_pruned(self):
        _, current = self.source_graph_changed_addition()
        value = graph()
        value['nodes'].append(dict(id='target:lang/flang', version='1.0', input_sha256='d' * 64, dependencies=[]))
        value['nodes'].append(dict(id='target:net/new', version='1.0', input_sha256='c' * 64,
            dependencies=[dict(id='target:lang/flang', kind='runtime')]))
        self.graph_path.write_bytes(json_bytes(value))
        with self.assertRaisesRegex(SDKError, 'missing runtime binary: target:lang/flang'):
            self.compose(current=current, output=self.work / 'new-missing')

    def test_reused_archive_retains_signed_edges_when_source_graph_changes(self):
        previous, current = self.source_graph_changed_addition()
        output = self.work / 'addition'
        result = self.compose(current=current, output=output)
        packages = {item['id']: item for item in result['artifacts']}
        for item in previous['artifacts']:
            if item['kind'] == 'target-package':
                self.assertEqual(packages[item['id']], item)
        # The authenticated dependency survives even outside the new source
        # closure; none of the previous package bodies was required.
        _, catalogs = self.load(output)
        self.assertIn('devel/lib', {item['root'] for item in catalogs[0]['packages']})
        self.assertEqual([path.name for path in (output / 'arm64').glob('*.tgz')], ['new-1.0.tgz'])

    def test_new_archive_still_requires_its_own_resolved_dependencies(self):
        _, current = self.source_graph_changed_addition(depends=('app>=2',))
        output = self.work / 'incompatible-addition'
        with self.assertRaisesRegex(SDKError, 'dependency absent or ambiguous'):
            self.compose(current=current, output=output)
        self.assertFalse(output.exists())

    def test_compose_records_an_exact_withdrawal_with_a_new_revision(self):
        from emberbsd_sdk.binary_release import compose
        from emberbsd_sdk.package_withdrawals import parse_withdrawals

        repo, previous, current = self.baseline()
        old = next(a for a in previous['artifacts'] if a['path'].endswith('/app-1.0.tgz'))
        value = graph()
        next(n for n in value['nodes'] if n['id'] == 'target:net/app')['version'] = '1.0nb1'
        self.graph_path.write_bytes(json_bytes(value))
        repo.update(sets=[], roots=['net/app'],
                    packages={'target:net/app': self.package('net/app', version='1.0nb1', depends=('lib>=1',))})
        self.spec.update(release_id='rebuild', created_at=3)
        output = self.work / 'rebuild'

        def rebuild(withdrawals):
            return compose(self.crypto, self.spec, self.ports, output, self.leaf,
                           self.ca.certificate, current=current, withdrawals=withdrawals)

        with self.assertRaisesRegex(SDKError, 'current package'):
            rebuild({old['id']: 'a' * 64})
        with self.assertRaisesRegex(SDKError, 'current package'):
            rebuild({'absent': old['sha256']})
        rebuild({old['id']: old['sha256']})
        result, catalogs = self.load(output)
        updated = next(a for a in result['artifacts'] if a['id'] == old['id'])
        self.assertEqual(updated['path'], 'arm64/app-1.0nb1.tgz')
        self.assertNotEqual(updated['sha256'], old['sha256'])
        self.assertTrue(any(p['artifact'] == old['id'] for p in catalogs[0]['packages']))
        self.assertEqual(parse_withdrawals((output / 'arm64/withdrawals.json').read_bytes()),
                         {(old['id'], old['sha256'])})
        current, output = output, self.work / 'next-rebuild'
        self.spec.update(release_id='next-rebuild', created_at=4)
        next(n for n in value['nodes'] if n['id'] == 'target:net/app')['version'] = '1.0nb2'
        self.graph_path.write_bytes(json_bytes(value))
        repo['packages']['target:net/app'] = self.package('net/app', version='1.0nb2', depends=('lib>=1',))
        rebuild({updated['id']: updated['sha256']})
        self.load(output)
        self.assertEqual(parse_withdrawals((output / 'arm64/withdrawals.json').read_bytes()),
                         {(old['id'], old['sha256']), (updated['id'], updated['sha256'])})

    def test_compose_replaces_selected_and_withdraws_unselected_archive(self):
        import shutil
        from emberbsd_sdk.package_withdrawals import parse_withdrawals

        repo, previous, current = self.baseline()
        old = next(a for a in previous['artifacts'] if a['path'].endswith('/app-1.0.tgz'))
        orphan = dict(old, id='arm64-orphan', path='arm64/orphan-1.0.tgz')
        shutil.copyfile(current / old['path'], current / orphan['path'])
        orphan['size'] = (current / orphan['path']).stat().st_size
        orphan['sha256'] = hashlib.sha256((current / orphan['path']).read_bytes()).hexdigest()
        previous['artifacts'].append(orphan)
        (current / 'release.p7m').unlink()
        seal_release(self.crypto, json_bytes(previous), current, self.leaf,
                     self.ca.certificate, current / 'release.p7m')

        value = graph()
        next(n for n in value['nodes'] if n['id'] == 'target:net/app')['version'] = '1.0nb1'
        self.graph_path.write_bytes(json_bytes(value))
        repo.update(sets=[], roots=['net/app'],
                    packages={'target:net/app': self.package('net/app', version='1.0nb1',
                                                              depends=('lib>=1',))})
        self.record_reuse(repo['packages']['target:net/app'], '1' * 64)
        self.spec.update(release_id='mixed-withdrawal', created_at=3)
        output = self.work / 'mixed-withdrawal'
        compose_args = (self.crypto, self.spec, self.ports, output, self.leaf,
                        self.ca.certificate)

        with self.assertRaises(SDKError):
            binary_release.compose(*compose_args, current=current, additions=True,
                                   withdrawals={old['id']: 'a' * 64,
                                                orphan['id']: orphan['sha256']})
        self.assertFalse(output.exists())

        selected = next(a for a in previous['artifacts'] if a['path'].endswith('/lib-1.0.tgz'))
        with self.assertRaisesRegex(SDKError, 'newer replacement'):
            binary_release.compose(*compose_args, current=current, additions=True,
                                   withdrawals={selected['id']: selected['sha256']})
        binary_release.compose(*compose_args, current=current, additions=True,
                               withdrawals={old['id']: old['sha256'],
                                            orphan['id']: orphan['sha256']})
        release, catalogs = self.load(output)
        updated = next(a for a in release['artifacts'] if a['id'] == old['id'])
        self.assertEqual(updated['path'], 'arm64/app-1.0nb1.tgz')
        self.assertNotEqual(updated['sha256'], old['sha256'])
        self.assertIn(old['id'], {p['artifact'] for p in catalogs[0]['packages']})
        self.assertNotIn(orphan['id'], {p['artifact'] for p in catalogs[0]['packages']})
        self.assertEqual(parse_withdrawals((output / 'arm64/withdrawals.json').read_bytes()),
                         {(old['id'], old['sha256']), (orphan['id'], orphan['sha256'])})

    def test_replacement_keeps_root_artifact_id_and_unrelated_repo_bootstrap(self):
        repo, _, current = self.baseline()
        # The unrelated repository and host bootstrap are deliberately omitted
        # from the sparse package-build spec; their signed records must survive.
        second_graph = deepcopy(graph())
        second_graph['context'].update(target='amd64', triplet='amd64--netbsd')
        second_path = self.work / 'amd64-graph.json'
        second_path.write_bytes(json_bytes(second_graph))
        other = self.repository('amd64', arch='amd64')
        other['graph'] = str(second_path)
        release = self.compose(output=self.work / 'baseline-with-two-repos')
        current = self.work / 'baseline-with-two-repos'
        self._add_bootstrap_artifact(current, release)
        old_release, _ = self.load(current)
        old_other = {item['id']: item for item in old_release['artifacts']
                     if item['id'].startswith('amd64-') or item['id'] == 'bootstrap-tool'}
        old_app = next(item for item in old_release['artifacts']
                       if item['path'].endswith('/app-1.0.tgz'))

        value = graph()
        next(node for node in value['nodes'] if node['id'] == 'target:net/app')['version'] = '2.0'
        self.graph_path.write_bytes(json_bytes(value))
        repo['sets'] = []
        repo['roots'] = ['net/app']
        repo['packages'] = {'target:net/app': self.package('net/app', version='2.0')}
        self.spec['repositories'] = [repo]
        self.spec.update(release_id='replacement', created_at=3)

        result = self.compose(current=current, output=self.work / 'replacement')

        new_app = next(item for item in result['artifacts'] if item['id'] == old_app['id'])
        self.assertEqual(new_app['path'], 'arm64/app-2.0.tgz')
        self.assertTrue((self.work / 'replacement/arm64/app-2.0.tgz').is_file())
        self.assertFalse((self.work / 'replacement/arm64/app-1.0.tgz').exists())
        self.assertFalse((self.work / 'replacement/bootstrap/tool.tar').exists())
        for identity, expected in old_other.items():
            self.assertEqual(next(item for item in result['artifacts'] if item['id'] == identity), expected)

    def test_incompatible_unchanged_reverse_consumer_is_rejected(self):
        repo = self.repository(other_options={'depends': ('lib<2',)})
        current_release = self.compose()
        current = self.work / 'release'
        old_lib = next(item for item in current_release['artifacts']
                       if item['path'].endswith('/lib-1.0.tgz'))
        value = graph()
        next(node for node in value['nodes'] if node['id'] == 'target:devel/lib')['version'] = '2.0'
        self.graph_path.write_bytes(json_bytes(value))
        repo['sets'] = []
        repo['roots'] = ['devel/lib']
        repo['packages'] = {'target:devel/lib': self.package('devel/lib', version='2.0')}
        self.spec.update(release_id='incompatible', created_at=2)

        with self.assertRaisesRegex(SDKError, 'dependency absent or ambiguous'):
            self.compose(current=current, output=self.work / 'incompatible')
        self.assertEqual(old_lib['id'], 'arm64-' + hashlib.sha256(
            b'target:devel/lib').hexdigest()[:24])
        self.assertFalse((self.work / 'incompatible').exists())

    def test_retained_transitive_consumer_rechecks_paths_and_reuses_version_matches(self):
        value = graph()
        app = next(node for node in value['nodes'] if node['id'] == 'target:net/app')
        app['dependencies'] = [dict(id='target:devel/lib-devel', kind='runtime')]
        self.graph_path.write_bytes(json_bytes(value))
        path = '/usr/pkg/lib/libshared.so.1'
        repo = self.repository(
            app_options=dict(depends=('lib-devel>=1',), extra_build_info=f'REQUIRES={path}\n'),
            lib_options=dict(extra_build_info=f'PROVIDES={path}\n'))
        repo['sets'] = []
        repo['roots'] = ['net/app']
        self.compose()
        current = self.work / 'release'

        lib = next(node for node in value['nodes'] if node['id'] == 'target:devel/lib')
        repo['roots'] = ['devel/lib']
        for version, provides in [('2.0', path), ('3.0', '/usr/pkg/lib/libshared.so.2')]:
            lib['version'] = version
            self.graph_path.write_bytes(json_bytes(value))
            repo['packages'] = {'target:devel/lib': self.package(
                'devel/lib', version=version, extra_build_info=f'PROVIDES={provides}\n')}
            self.spec.update(release_id='replacement-' + version, created_at=2)
            output = self.work / version
            with patch.object(binary_release, '_matches', wraps=binary_release._matches) as match:
                if provides == path:
                    self.compose(current=current, output=output)
                else:
                    with self.assertRaisesRegex(SDKError, 'runtime file absent'):
                        self.compose(current=current, output=output)
            checked = [call.args[1:] for call in match.call_args_list]
            self.assertIn(('lib>=1', 'lib-' + version), checked)
            self.assertNotIn(('lib-devel>=1', 'lib-devel-1.0'), checked)

    def test_missing_runtime_closure_and_wrong_platform_are_rejected(self):
        repo = self.repository()
        repo['sets'] = []
        repo['roots'] = ['net/app']
        lib_package = repo['packages']['target:devel/lib']
        repo['packages'] = {'target:net/app': repo['packages']['target:net/app']}
        with self.assertRaisesRegex(SDKError, 'missing runtime binary'):
            self.compose()

        value = graph()
        next(node for node in value['nodes'] if node['id'] == 'target:net/app')['version'] = '1.1'
        self.graph_path.write_bytes(json_bytes(value))
        repo['packages'] = {
            'target:net/app': self.package('net/app', version='1.1', arch='amd64'),
            'target:devel/lib': lib_package,
        }
        with self.assertRaisesRegex(SDKError, 'platform differs'):
            self.compose(output=self.work / 'wrong-platform')
        self.assertFalse((self.work / 'wrong-platform').exists())

    def test_same_signed_archive_is_reused_without_resigning(self):
        repo, _, current = self.baseline()
        signed_app = current / 'arm64/app-1.0.tgz'
        repo['sets'] = []
        repo['roots'] = ['net/app']
        repo['packages'] = {'target:net/app': str(signed_app)}
        self.spec.update(release_id='repeat', created_at=2)
        output = self.work / 'repeat'
        with patch.object(self.crypto, 'sign_package', wraps=self.crypto.sign_package) as sign:
            self.compose(current=current, output=output)
        sign.assert_not_called()
        self.assertEqual((output / 'arm64/app-1.0.tgz').read_bytes(), signed_app.read_bytes())
