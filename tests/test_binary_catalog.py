# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Binary selection follows producer-resolved runtime edges, never build edges."""

from copy import deepcopy
from contextlib import redirect_stderr
import gzip
from io import StringIO
import os
from pathlib import Path
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from emberbsd_sdk.errors import SDKError
from emberbsd_sdk import binary_catalog as catalog
from emberbsd_sdk.jsonio import json_bytes


class WithdrawalIndexTests(unittest.TestCase):
    def test_host_prefix_is_optional_for_minimal_crypto_doubles(self):
        from emberbsd_sdk.binary_release import _crypto_host_prefix
        self.assertIsNone(_crypto_host_prefix(object()))

    def test_signed_withdrawal_index_loads_exact_hashes(self):
        from emberbsd_sdk.binary_release import _withdrawn_artifacts
        identity = 'netbsd-aarch64-0123456789abcdef01234567'
        digest = 'a' * 64
        data = json_bytes(dict(schema='emberbsd.withdrawals.v1',
                               artifacts=[dict(id=identity, sha256=digest)]))
        self.assertEqual(_withdrawn_artifacts({'netbsd-aarch64/withdrawals.json': data}),
                         {identity: {digest}})

    def test_remembers_multiple_withdrawn_hashes_for_one_package(self):
        from emberbsd_sdk.binary_release import _withdrawn_artifacts
        identity = 'netbsd-aarch64-0123456789abcdef01234567'
        one = json_bytes(dict(schema='emberbsd.withdrawals.v1',
                              artifacts=[dict(id=identity, sha256='a' * 64)]))
        two = json_bytes(dict(schema='emberbsd.withdrawals.v1',
                              artifacts=[dict(id=identity, sha256='b' * 64)]))
        self.assertEqual(_withdrawn_artifacts({'a/withdrawals.json': one, 'b/withdrawals.json': two}),
                         {identity: {'a' * 64, 'b' * 64}})

    def test_exact_withdrawn_archive_bytes_cannot_be_republished(self):
        from emberbsd_sdk.binary_release import _reject_withdrawn_bytes
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'archive.tgz'
            path.write_bytes(b'old exact package')
            import hashlib
            identity = 'netbsd-aarch64-0123456789abcdef01234567'
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            with self.assertRaisesRegex(SDKError, 'cannot be republished'):
                _reject_withdrawn_bytes(path, identity, {identity: {digest}})


def graph():
    def node(name, dependencies=()):
        return dict(id=name, version='1.0', input_sha256='a' * 64,
                    dependencies=[dict(id=child, kind=kind) for child, kind in dependencies])
    return dict(schema='ports-graph-v1',
                context=dict(target='aarch64', triplet='aarch64--netbsd',
                             toolchain_sha256='a' * 64, base_sha256='b' * 64, shared_inputs={}),
                provenance=dict(source='Ports', revision='a' * 40), nodes=[
                    node('target:net/app', [('target:devel/lib', 'runtime'),
                                          ('target:devel/lib-devel', 'build'),
                                          ('host:devel/generator', 'tool')]),
                    node('target:net/other', [('target:devel/lib', 'runtime')]),
                    node('target:devel/lib'),
                    node('target:devel/lib-devel', [('target:devel/lib', 'runtime')]),
                    node('host:devel/generator')])


class ProjectionTests(unittest.TestCase):
    def test_empty_selection_is_empty(self):
        self.assertEqual(catalog.runtime_projection(graph(), [], 'target'), {})

    def test_only_runtime_dependencies_are_delivered(self):
        nodes = catalog.runtime_projection(graph(), ['target:net/app', 'target:net/other'], 'target')
        self.assertEqual(set(nodes), {'target:net/app', 'target:net/other', 'target:devel/lib'})
        self.assertEqual(nodes['target:net/app']['dependencies'], ['target:devel/lib'])

    def test_development_payload_is_explicit(self):
        nodes = catalog.runtime_projection(graph(), ['target:devel/lib-devel'], 'target')
        self.assertEqual(set(nodes), {'target:devel/lib-devel', 'target:devel/lib'})

    def test_kernel_tools_need_no_target_sysroot(self):
        self.assertEqual(set(catalog.runtime_projection(graph(), ['host:devel/generator'], 'host')),
                         {'host:devel/generator'})

    def test_wrong_role_and_missing_root_are_rejected(self):
        for root in ('host:devel/generator', 'target:missing/path'):
            with self.subTest(root=root), self.assertRaises(SDKError):
                catalog.runtime_projection(graph(), [root], 'target')

    def test_runtime_edge_may_not_cross_platform_roles(self):
        value = graph()
        value['nodes'][0]['dependencies'][2]['kind'] = 'runtime'
        with self.assertRaises(SDKError):
            catalog.runtime_projection(value, ['target:net/app'], 'target')

    def test_ambiguous_host_variants_are_rejected(self):
        value = graph()
        other = deepcopy(value['nodes'][-1])
        other['id'] += '@0123456789abcdef'
        value['nodes'].append(other)
        with self.assertRaises(SDKError):
            catalog.runtime_projection(value, [value['nodes'][-2]['id'], other['id']], 'host')

    def test_pkg_summary_repeated_fields_preserved(self):
        value = b'PKGNAME=app-1.0\nDEPENDS=lib>=1\nDEPENDS=tls>=2\nDESCRIPTION=\n\n'
        self.assertEqual(catalog.parse_summary(value)[0]['DEPENDS'], ['lib>=1', 'tls>=2'])

    def test_pkg_summary_rejects_duplicate_license(self):
        with self.assertRaises(SDKError):
            catalog.parse_summary(b'LICENSE=mit\nLICENSE=isc\n\n')

    def test_pkg_summary_rejects_duplicate_identity(self):
        with self.assertRaises(SDKError):
            catalog.parse_summary(b'PKGNAME=a-1\nPKGNAME=b-1\n\n')

    def test_summary_conflicts_follow_the_catalog_packages(self):
        summary = gzip.compress(b'PKGNAME=zint-lib-2\nCONFLICTS=zint<2\nCONFLICTS=libzint<1\n\n'
                                b'PKGNAME=zint-2\n\n')
        self.assertEqual(catalog.summary_conflicts(summary, {'zint-lib-2', 'zint-2'}),
                         {'zint-lib-2': ['zint<2', 'libzint<1'], 'zint-2': []})
        with self.assertRaisesRegex(SDKError, 'summary and catalog packages differ'):
            catalog.summary_conflicts(summary, {'zint-lib-2'})
        with self.assertRaisesRegex(SDKError, 'duplicate pkg_summary package'):
            catalog.summary_conflicts(gzip.compress(b'PKGNAME=a-1\n\nPKGNAME=a-1\n\n'), {'a-1'})
        with self.assertRaisesRegex(SDKError, 'not valid gzip'):
            catalog.summary_conflicts(b'PKGNAME=a-1\n\n', {'a-1'})


@unittest.skipUnless(os.environ.get('EMBERBSD_TEST_HOST_PREFIX'), 'select native Ports pkg_tools')
class BinaryReleaseFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from emberbsd_sdk.host_prefix import load_host_prefix
        from emberbsd_sdk.release_signing import ReleaseCrypto
        cls.temporary = tempfile.TemporaryDirectory(prefix='binary-release-')
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.root = Path(cls.temporary.name)
        cls.crypto = ReleaseCrypto(load_host_prefix(os.environ['EMBERBSD_TEST_HOST_PREFIX'],
            required_roles=('openssl', 'pkg_admin', 'pkg_info', 'pkg_create')))
        cls.ca = cls.crypto.create_root(cls.root / 'root')
        cls.leaf = cls.crypto.issue_signer(cls.ca, cls.root / 'leaf')

    def setUp(self):
        self.work = self.root / self._testMethodName
        self.work.mkdir()
        self.ports = self.work / 'ports'
        self.sets = self.ports / 'profiles/package-sets'
        self.sets.mkdir(parents=True)
        (self.sets / 'app.txt').write_text('net/app\n')
        (self.sets / 'other.txt').write_text('net/other\n')
        (self.sets / 'devel.txt').write_text('devel/lib-devel\n')
        (self.sets / 'kernel.txt').write_text('devel/generator@native\n')
        self.graph_path = self.work / 'graph.json'
        self.graph_path.write_bytes(json_bytes(graph()))
        self.spec = dict(schema='emberbsd.package-build.v1', release_id='test', created_at=1,
            sources={name: 'a' * 40 for name in ('os', 'ports', 'sdk')}, repositories=[])

    def package(self, root, *, version='1.0', pkgbase=None, opsys='NetBSD', arch='aarch64', depends=(), payload=b'fixture data\n', marker='', license_value='2-clause-bsd', restriction='', extra_build_info='', prefix='/usr/pkg'):
        name = (pkgbase or root.rsplit('/', 1)[-1]) + '-' + version
        work = self.work / (name + '-' + opsys + '-' + arch)
        while work.exists():
            work = work.with_name(work.name + '-again')
        work.mkdir()
        (work / 'payload').write_bytes(payload)
        (work / 'PLIST').write_text(f'@name {name}\n{marker}payload\n')
        (work / 'BUILD_INFO').write_text(f'PKGPATH={root}\nOPSYS={opsys}\nMACHINE_ARCH={arch}\n'
                                       'OS_VERSION=11.0\n' + ('' if license_value is None else f'LICENSE={license_value}\n') + restriction + extra_build_info)
        (work / 'SIZE').write_text(str(len(payload)))
        output = work / (name + '.tgz')
        args = ['-c', '-fixture', '-d', '-fixture', '-f', work / 'PLIST', '-p', work, '-I', prefix,
                '-B', work / 'BUILD_INFO', '-s', work / 'SIZE']
        if depends:
            args += ['-P', ' '.join(depends)]
        self.crypto.run_package('pkg_create', [*args, output])
        return str(output)

    def repository(self, name='arm64', *, arch='aarch64', app_options=None, lib_options=None, other_options=None):
        repo = dict(id=name, host=None, target=dict(arch=arch, triplet=arch + '--netbsd',
                    abi='netbsd-11', runtime='libc++'), graph=str(self.graph_path),
                    sets=['app', 'other', 'devel'], packages={})
        for root in ('net/app', 'net/other', 'devel/lib', 'devel/lib-devel'):
            options = dict({'net/app': app_options or {}, 'devel/lib': lib_options or {},
                            'net/other': other_options or {}}.get(root, {}))
            options.setdefault('depends', ('lib>=1',) if root != 'devel/lib' else ())
            repo['packages']['target:' + root] = self.package(root, arch=arch, **options)
        self.spec['repositories'].append(repo)
        return repo

    def compose(self, *, current=None, output=None):
        from emberbsd_sdk.binary_release import compose
        return compose(self.crypto, self.spec, self.ports, output or self.work / 'release',
                       self.leaf, self.ca.certificate, current=current)


class BinaryReleaseTests(BinaryReleaseFixture):
    def test_rejects_producer_environment_before_signing(self):
        self.repository(app_options={'extra_build_info': 'CONFIGURE_ENV=CC=/build/agent/bin/cc\n'})
        with patch.object(self.crypto, 'sign_package', wraps=self.crypto.sign_package) as sign:
            with self.assertRaisesRegex(SDKError, 'CONFIGURE_ENV'):
                self.compose()
            sign.assert_not_called()

    def test_build_host_contains_only_the_host_platform(self):
        from emberbsd_sdk.binary_release import inspect_package
        for root, host in [('devel/short', 'Darwin arm64'), ('devel/empty', ''),
                           ('devel/full', 'Darwin host.example.invalid 27.0 arm64')]:
            path = self.package(root, extra_build_info='BUILD_HOST=' + host + '\n')
            if root == 'devel/short':
                inspect_package(path, None)
            else:
                with self.assertRaisesRegex(SDKError, 'BUILD_HOST'):
                    inspect_package(path, None)

    def test_rejects_producer_configure_arguments(self):
        from emberbsd_sdk.binary_release import inspect_package
        for key in ('CONFIGURE_ARGS', 'CMAKE_CONFIGURE_ARGS'):
            with self.subTest(key=key):
                path = self.package('devel/' + key.lower(),
                                    extra_build_info=f'{key}=--sysroot=/build/private\n')
                with self.assertRaisesRegex(SDKError, key):
                    inspect_package(path, None)

    def test_checks_package_payload_for_explicit_build_paths(self):
        from emberbsd_sdk.binary_release import inspect_package
        root = '/build/private'
        # Split the offending path across two reads of a regular member.
        payload = b'x' * (1024 * 1024 - 5) + b'/build/private/work/library.c'
        bad = self.package('devel/library', payload=payload)
        with self.assertRaisesRegex(SDKError, 'producer path'):
            inspect_package(bad, None, forbidden_prefixes=[root])
        good = self.package('devel/other', payload=b'/build/private-other/library.c')
        inspect_package(good, None, forbidden_prefixes=[root])
        boundary_sibling = self.package(
            'devel/boundary-sibling', payload=b'x' * (1024 * 1024 - len(root)) + root.encode() + b'-old/file')
        inspect_package(boundary_sibling, None, forbidden_prefixes=[root])
        with self.assertRaisesRegex(SDKError, 'absolute'):
            inspect_package(good, None, forbidden_prefixes=['relative'])

    def test_target_usr_pkg_is_not_a_private_producer_prefix(self):
        from emberbsd_sdk.binary_release import inspect_package
        target = dict(arch='aarch64', triplet='aarch64--netbsd', abi='netbsd-11', runtime='libc++')
        package = self.package('net/usr-pkg', payload=b'/usr/pkg/bin/application /usr/pkg/private-build/tool')
        inspect_package(package, target)
        with self.assertRaisesRegex(SDKError, 'producer path'):
            inspect_package(package, target, forbidden_prefixes=['/usr/pkg'])
        with self.assertRaisesRegex(SDKError, 'producer path'):
            inspect_package(package, target, forbidden_prefixes=['/usr/pkg/private-build'])

    def test_publication_prefixes_include_actual_roots_and_host_prefix(self):
        from emberbsd_sdk.binary_release import _publication_prefixes
        with patch('pathlib.Path.home', return_value=Path('/home/producer')):
            prefixes = _publication_prefixes(
                ['/explicit/private'], roots=['/srv/ports', '/usr/pkg'],
                files=['/var/tmp/package.tgz'], host_prefix='/opt/emberbsd')
        self.assertEqual(set(prefixes), {
            '/explicit/private', '/srv/ports', '/opt/emberbsd',
        })

    def test_publication_prefixes_preserve_explicit_usr_pkg(self):
        from emberbsd_sdk.binary_release import _publication_prefixes
        prefixes = _publication_prefixes(['/usr/pkg'], roots=['/usr/pkg'], host_prefix='/opt/emberbsd')
        self.assertIn('/usr/pkg', prefixes)

    def test_archive_link_and_member_names_use_the_shared_prefix_scanner(self):
        from emberbsd_sdk.binary_release import inspect_package
        for kind, label in ((tarfile.SYMTYPE, 'symlink'), (tarfile.LNKTYPE, 'hardlink'),
                            (tarfile.DIRTYPE, 'directory')):
            with self.subTest(kind=label):
                path = self.work / (label + '.tgz')
                with tarfile.open(path, 'w') as archive:
                    member = tarfile.TarInfo('entry')
                    member.type = kind
                    member.linkname = '/producer/work/source'
                    archive.addfile(member)
                with self.assertRaisesRegex(SDKError, 'package header contains'):
                    inspect_package(path, None, forbidden_prefixes=['/producer/work'])

    def test_local_producer_home_is_checked_without_command_line_prefixes(self):
        from emberbsd_sdk.binary_release import inspect_package
        home = self.work.resolve()
        bad = self.package('devel/leak', payload=os.fsencode(home / 'build/tools/date'))
        clean = self.package('devel/portable', payload=os.fsencode(str(home) + '-other/bin/date'))
        with patch.object(Path, 'home', return_value=home):
            with self.assertRaisesRegex(SDKError, 'producer path'):
                inspect_package(bad, None)
            inspect_package(clean, None)

    def test_composition_rejects_build_path_before_signing(self):
        from emberbsd_sdk.binary_release import compose
        self.repository(app_options={'payload': b'panic at /producer/work/vendor/src/lib.rs'})
        with patch.object(self.crypto, 'sign_package', wraps=self.crypto.sign_package) as sign:
            with self.assertRaisesRegex(SDKError, 'producer path'):
                compose(self.crypto, self.spec, self.ports, self.work / 'release',
                        self.leaf, self.ca.certificate, forbidden_prefixes=['/producer/work'])
            sign.assert_not_called()

    def test_composition_reports_root_and_pkgname_for_build_path(self):
        from emberbsd_sdk.binary_release import compose
        self.repository(app_options={'payload': b'panic at /producer/work/vendor/src/lib.rs'})
        with patch.object(self.crypto, 'sign_package', wraps=self.crypto.sign_package) as sign:
            with self.assertRaisesRegex(
                    SDKError,
                    r'net/app app-1\.0: package member contains a producer path: payload'):
                compose(self.crypto, self.spec, self.ports, self.work / 'release',
                        self.leaf, self.ca.certificate, forbidden_prefixes=['/producer/work'])
            sign.assert_not_called()
        self.assertFalse((self.work / 'release' / 'release.p7m').exists())

    def test_sign_package_command_checks_public_metadata(self):
        from emberbsd_sdk import release_cli
        archive = self.package('devel/cli', extra_build_info='CONFIGURE_ENV=CC=cc\n')
        output = self.work / 'signed.tgz'
        errors = StringIO()
        with redirect_stderr(errors), patch.object(release_cli.ReleaseCrypto, 'sign_package') as sign:
            result = release_cli.main(['--host-prefix', os.environ['EMBERBSD_TEST_HOST_PREFIX'],
                                       'sign-package', '--trust-root', str(self.ca.certificate),
                                       '--signer-directory', str(self.root / 'leaf'),
                                       '--output', str(output), archive])
        self.assertNotEqual(result, 0)
        self.assertIn('CONFIGURE_ENV', errors.getvalue())
        sign.assert_not_called()
        self.assertFalse(output.exists())

    def _assert_app_license(self, license_value, expected):
        repo = self.repository(app_options={'license_value': license_value})
        repo['sets'] = []
        repo['roots'] = ['net/app']
        release = self.compose()
        app_id = next(item for item in release['artifacts']
                      if item['path'].endswith('/app-1.0.tgz'))
        self.assertEqual(app_id['licenses'], [expected])

    def test_missing_license_in_actual_package_is_noassertion(self):
        self._assert_app_license(None, 'NOASSERTION')

    def test_empty_license_in_actual_package_is_noassertion(self):
        self._assert_app_license('', 'NOASSERTION')

    def test_declared_license_in_actual_package_is_preserved(self):
        self._assert_app_license('mit AND modified-bsd', 'mit AND modified-bsd')

    def test_whitespace_only_license_is_rejected(self):
        repo = self.repository(app_options={'license_value': '   '})
        repo['sets'] = []
        repo['roots'] = ['net/app']
        with self.assertRaisesRegex(SDKError, 'malformed LICENSE'):
            self.compose()
        self.assertFalse((self.work / 'release').exists())

    def test_restricted_package_still_cannot_be_composed(self):
        repo = self.repository(app_options={'license_value': '',
                                            'restriction': 'RESTRICTED=no redistribution\n'})
        repo['sets'] = []
        repo['roots'] = ['net/app']
        with self.assertRaisesRegex(SDKError, 'redistribut'):
            self.compose()
        self.assertFalse((self.work / 'release').exists())

    def test_no_bin_on_ftp_package_still_cannot_be_composed(self):
        repo = self.repository(app_options={'license_value': '',
                                            'restriction': 'NO_BIN_ON_FTP=no redistribution\n'})
        repo['sets'] = []
        repo['roots'] = ['net/app']
        with self.assertRaisesRegex(SDKError, 'redistribut'):
            self.compose()
        self.assertFalse((self.work / 'release').exists())

    def test_target_requires_matching_runtime_provider(self):
        repo = self.repository(
            app_options={'extra_build_info': 'REQUIRES=/usr/pkg/lib/libexpat.so.1.13.1\n'},
            lib_options={'extra_build_info': 'PROVIDES=/usr/pkg/lib/libexpat.so.1.13.1\n'})
        repo['sets'] = []
        repo['roots'] = ['net/app']
        self.compose()

    def test_target_self_provided_path_is_accepted(self):
        repo = self.repository(app_options={'extra_build_info':
            'REQUIRES=/usr/pkg/lib/libself.so.1\nPROVIDES=/usr/pkg/lib/libself.so.1\n'})
        repo['sets'] = []
        repo['roots'] = ['net/app']
        self.compose()

    def test_target_requires_transitive_runtime_provider(self):
        value = graph()
        app = next(node for node in value['nodes'] if node['id'] == 'target:net/app')
        app['dependencies'] = [{'id': 'target:devel/lib-devel', 'kind': 'runtime'}]
        self.graph_path.write_bytes(json_bytes(value))
        repo = self.repository(
            app_options={'depends': ('lib-devel>=1',),
                         'extra_build_info': 'REQUIRES=/usr/pkg/lib/libexpat.so.1.13.1\n'},
            lib_options={'extra_build_info': 'PROVIDES=/usr/pkg/lib/libexpat.so.1.13.1\n'})
        repo['sets'] = []
        repo['roots'] = ['net/app']
        self.compose()

    def test_target_requires_old_soname_is_rejected(self):
        # PROVIDES carries no SONAME: libexiv2.so.0.29.0 declares
        # libexiv2.so.29, not the libexiv2.so.28 of 0.28.9.
        repo = self.repository(
            app_options={'extra_build_info': 'REQUIRES=/usr/pkg/lib/libexpat.so.1.13.0\n'},
            lib_options={'extra_build_info': 'PROVIDES=/usr/pkg/lib/libexpat.so.1.13.1\n'})
        repo['sets'] = []
        repo['roots'] = ['net/app']
        with self.assertRaisesRegex(SDKError, 'runtime file absent'):
            self.compose()

    def test_target_requires_older_minor_provider_is_rejected(self):
        repo = self.repository(
            app_options={'extra_build_info': 'REQUIRES=/usr/pkg/lib/libexpat.so.1.13.1\n'},
            lib_options={'extra_build_info': 'PROVIDES=/usr/pkg/lib/libexpat.so.1.13.0\n'})
        repo['sets'] = []
        repo['roots'] = ['net/app']
        with self.assertRaisesRegex(SDKError, 'runtime file absent'):
            self.compose()

    def test_target_requires_other_major_provider_is_rejected(self):
        repo = self.repository(
            app_options={'extra_build_info': 'REQUIRES=/usr/pkg/lib/libexpat.so.1.13.1\n'},
            lib_options={'extra_build_info': 'PROVIDES=/usr/pkg/lib/libexpat.so.2.0.0\n'})
        repo['sets'] = []
        repo['roots'] = ['net/app']
        with self.assertRaisesRegex(SDKError, 'runtime file absent'):
            self.compose()

    def test_unrelated_selected_provider_does_not_satisfy_consumer(self):
        repo = self.repository(
            app_options={'extra_build_info': 'REQUIRES=/usr/pkg/lib/libexpat.so.1.13.1\n'},
            other_options={'extra_build_info': 'PROVIDES=/usr/pkg/lib/libexpat.so.1.13.1\n'})
        repo['sets'] = []
        repo['roots'] = ['net/app', 'net/other']
        with self.assertRaisesRegex(SDKError, 'runtime file absent'):
            self.compose()

    def test_base_requires_is_deferred(self):
        repo = self.repository(app_options={'extra_build_info': 'REQUIRES=/lib/libc.so.12.224\n'})
        repo['sets'] = []
        repo['roots'] = ['net/app']
        self.compose()

    def test_repeated_dependency_matches_are_cached_per_composition(self):
        from emberbsd_sdk import binary_release
        repo = self.repository()
        repo['sets'] = ['app', 'other', 'devel']
        with patch.object(binary_release, '_matches', wraps=binary_release._matches) as matches:
            self.compose()
        repeated = [call for call in matches.call_args_list
                    if call.args[1:] == ('lib>=1', 'lib-1.0')]
        self.assertEqual(len(repeated), 1)

    def test_explicit_root_includes_runtime_closure_only(self):
        from emberbsd_sdk.binary_release import load_catalogs
        repo = self.repository()
        repo['sets'] = []
        repo['roots'] = ['net/app']
        # An unselected archive must not even be opened.
        repo['packages']['target:net/other'] = str(self.work / 'missing-extra.tgz')
        release = self.compose()
        _, catalogs = load_catalogs(
            self.crypto, self.work / 'release/release.p7m', self.work / 'release', self.ca.certificate, ['arm64'])
        self.assertEqual(catalogs[0]['sets'], {})
        self.assertEqual({p['root'] for p in catalogs[0]['packages']}, {'net/app', 'devel/lib'})
        self.assertEqual(len(catalog.select_packages(release, catalogs, roots=['net/app'])['packages']), 2)
        self.assertFalse((self.work / 'release/arm64/other-1.0.tgz').exists())

    def test_explicit_root_unions_with_sets_and_deduplicates(self):
        from emberbsd_sdk.binary_release import load_catalogs
        repo = self.repository()
        repo['sets'] = ['app']
        repo['roots'] = ['net/app', 'net/other', 'net/other']
        self.compose()
        _, catalogs = load_catalogs(self.crypto, self.work / 'release/release.p7m',
                                    self.work / 'release', self.ca.certificate, ['arm64'])
        self.assertEqual(catalogs[0]['sets'], {'app': ['net/app']})
        self.assertEqual({p['root'] for p in catalogs[0]['packages']}, {'net/app', 'net/other', 'devel/lib'})
        self.assertEqual(len(catalogs[0]['packages']), 3)

    def test_explicit_roots_reject_invalid_role_type_and_empty(self):
        repo = self.repository()
        repo['sets'] = []
        for roots in ([], ['../escape'], ['net/app>=1'], ['net/app@native'], [None], 'net/app'):
            repo['roots'] = roots
            with self.subTest(roots=roots), self.assertRaises(SDKError):
                self.compose()
            self.assertFalse((self.work / 'release').exists())

    def test_unchanged_signed_packages_keep_exact_bytes_in_next_catalog(self):
        from emberbsd_sdk.binary_release import compose
        repo = self.repository()
        self.compose()
        for root in repo['packages']:
            repo['packages'][root] = str(self.work / 'release/arm64' /
                                        (root.rsplit('/', 1)[-1] + '-1.0.tgz'))
        expected = {Path(path).name: Path(path).read_bytes() for path in repo['packages'].values()}
        self.spec['release_id'] = 'next'
        compose(self.crypto, self.spec, self.ports, self.work / 'next', self.leaf, self.ca.certificate)
        for name, data in expected.items():
            self.assertEqual((self.work / 'next/arm64' / name).read_bytes(), data)

    def test_native_compose_requires_qualified_relocation(self):
        from emberbsd_sdk.binary_release import compose, inspect_package
        from emberbsd_sdk.package_relocation import INDEPENDENT, MARKER, SOURCE, TEXT
        repo = dict(id='host', host=dict(os='Darwin', arch='arm64', abi='macos-27',
                    runtime='libSystem'), target=None, graph=str(self.graph_path),
                    sets=['kernel'], packages={})
        self.spec['repositories'].append(repo)
        raw = self.package('devel/generator', opsys='Darwin')
        repo['packages']['host:devel/generator'] = raw
        with patch.object(self.crypto, 'sign_package', wraps=self.crypto.sign_package) as sign:
            with self.assertRaisesRegex(SDKError, 'qualified relocation'):
                self.compose()
            sign.assert_not_called()
        self.assertFalse((self.work / 'release').exists())
        # Inspection of target and raw producer remains available.
        inspect_package(raw, None)
        with self.assertRaisesRegex(SDKError, 'qualified relocation'):
            inspect_package(raw, None, require_native_relocation=True)
        signed = self.work / 'signed-raw.tgz'
        self.crypto.sign_package(raw, signed, self.leaf, self.ca.certificate)
        with self.assertRaisesRegex(SDKError, 'qualified relocation'):
            inspect_package(signed, None, require_native_relocation=True)
        for index, declaration in enumerate((INDEPENDENT, MARKER + '\n' + SOURCE + '/usr/pkg' + '\n' + TEXT + 'payload')):
            path = self.package('devel/generator-' + str(index), opsys='Darwin', marker=declaration + '\n')
            inspect_package(path, None, require_native_relocation=True)
            signed_path = self.work / ('qualified-' + str(index) + '.tgz')
            self.crypto.sign_package(path, signed_path, self.leaf, self.ca.certificate)
            inspect_package(signed_path, None, require_native_relocation=True)
        for index, declaration in enumerate((INDEPENDENT + '\n' + INDEPENDENT,
                                               INDEPENDENT + '\n' + MARKER,
                                               MARKER + '\n' + SOURCE + 'relative')):
            path = self.package('devel/invalid-' + str(index), opsys='Darwin', marker=declaration + '\n')
            with self.subTest(declaration=declaration), self.assertRaises(SDKError):
                inspect_package(path, None, require_native_relocation=True)

    def test_text_relocation_host_compose(self):
        from emberbsd_sdk.package_relocation import MARKER, SOURCE, TEXT
        marker = '\n'.join((MARKER, SOURCE + '/usr/pkg', TEXT + 'payload')) + '\n'
        package = self.package('devel/generator', opsys='Darwin', marker=marker)
        self.spec['repositories'].append(dict(id='host',
            host=dict(os='Darwin', arch='arm64', abi='macos-27', runtime='libSystem'),
            target=None, graph=str(self.graph_path), sets=['kernel'],
            packages={'host:devel/generator': package}))
        self.compose()
        self.assertTrue((self.work / 'release/host/generator-1.0.tgz').exists())

    def test_signed_foreign_binary_does_not_bypass_target_inspection(self):
        repo = self.repository()
        unsigned = self.package('net/foreign', payload=b'\xcf\xfa\xed\xfe' + b'x' * 60)
        signed = self.work / 'foreign-1.0.tgz'
        self.crypto.sign_package(unsigned, signed, self.leaf, self.ca.certificate)
        from emberbsd_sdk.binary_release import inspect_package
        with self.assertRaisesRegex(SDKError, 'foreign host binary'):
            inspect_package(signed, repo['target'])

    def test_signed_package_scan_includes_installed_host_prefix(self):
        from emberbsd_sdk.binary_release import _publication_prefixes, inspect_package
        raw = self.package('devel/path-leak', payload=b'producer=' +
                           os.fsencode(self.crypto.prefix.bundle_root) + b'/bin/clang')
        signed = self.work / 'path-leak-signed.tgz'
        self.crypto.sign_package(raw, signed, self.leaf, self.ca.certificate)
        forbidden = _publication_prefixes([], host_prefix=self.crypto.prefix.bundle_root)
        with self.assertRaisesRegex(SDKError, 'producer path'):
            inspect_package(signed, None, forbidden_prefixes=forbidden)

    def test_signed_extended_ar_filename_is_inspected_without_extraction(self):
        source = self.package('net/package-with-a-long-name', payload=b'odd payload')
        signed = self.work / 'package-with-a-long-name-1.0.tgz'
        self.crypto.sign_package(source, signed, self.leaf, self.ca.certificate)
        from emberbsd_sdk.binary_release import inspect_package
        self.assertEqual(inspect_package(signed, None), len(b'odd payload'))

    def test_signed_catalog_and_standard_summary_select_without_payloads(self):
        from emberbsd_sdk.binary_release import load_catalogs
        self.repository()
        release = self.compose()
        directory = self.work / 'release'
        summary = catalog.parse_summary(gzip.decompress((directory / 'arm64/pkg_summary.gz').read_bytes()))
        self.assertTrue(summary)
        for record in summary:
            package = directory / 'arm64' / catalog.scalar(record, 'FILE_NAME')
            self.assertEqual(package.stat().st_size, int(catalog.scalar(record, 'FILE_SIZE')))
            package.unlink()  # Catalog selection cannot depend on cached archives.
        verified, catalogs = load_catalogs(self.crypto, directory / 'release.p7m', directory,
                                           self.ca.certificate, ['arm64'])
        self.assertEqual(release, verified)
        plan = catalog.select_packages(verified, catalogs, sets=['app', 'other'])
        self.assertFalse(any('devel-1' in item['path'] for item in plan['packages']))
        self.assertEqual(plan['unpacked_size'], 3 * len(b'fixture data\n'))
        self.assertEqual(catalog.select_packages(verified, catalogs)['download_size'], 0)
        devel = catalog.select_packages(verified, catalogs, sets=['devel'])['packages']
        self.assertTrue(any('devel-1' in item['path'] for item in devel))
        with self.assertRaises(SDKError):
            catalog.select_packages(verified, catalogs, sets=['missing'])
        path = directory / 'arm64/catalog.json'
        path.write_bytes(path.read_bytes() + b' ')
        with self.assertRaises(SDKError):
            load_catalogs(self.crypto, directory / 'release.p7m', directory, self.ca.certificate, ['arm64'])

    def test_wrong_architecture_rejected_before_publication(self):
        self.repository(arch='amd64')
        with self.assertRaises(SDKError):
            self.compose()
        self.assertFalse((self.work / 'release/release.p7m').exists())

    def test_foreign_host_package_rejected(self):
        repo = self.repository()
        repo['packages']['target:net/app'] = self.package('net/app', opsys='Darwin')
        with self.assertRaises(SDKError):
            self.compose()

    def test_foreign_host_library_in_target_payload_rejected(self):
        repo = self.repository()
        # Correct declared target metadata cannot hide a Mach-O payload.
        path = Path(repo['packages']['target:devel/lib'])
        path.unlink()
        import shutil
        shutil.rmtree(path.parent)
        repo['packages']['target:devel/lib'] = self.package('devel/lib', payload=b'\xcf\xfa\xed\xfe' + bytes(64))
        with self.assertRaises(SDKError):
            self.compose()

    def test_missing_runtime_binary_rejected(self):
        repo = self.repository()
        del repo['packages']['target:devel/lib']
        with self.assertRaises(SDKError):
            self.compose()

    def test_archive_dependency_missing_from_graph_rejected(self):
        self.repository()
        value = graph()
        value['nodes'][0]['dependencies'] = []
        self.graph_path.write_bytes(json_bytes(value))
        with self.assertRaises(SDKError):
            self.compose()

    def test_no_overwrite_of_existing_release(self):
        self.repository()
        (self.work / 'release').mkdir()
        (self.work / 'release/keep').write_text('existing')
        with self.assertRaises((OSError, SDKError)):
            self.compose()
        self.assertEqual((self.work / 'release/keep').read_text(), 'existing')

    def test_second_target_reuses_one_host_repository(self):
        from emberbsd_sdk.binary_release import load_catalogs
        self.repository()
        other = self.repository('amd64', arch='amd64')
        other_graph = graph()
        other_graph['context'].update(target='amd64', triplet='amd64--netbsd')
        other_path = self.work / 'amd64-graph.json'
        other_path.write_bytes(json_bytes(other_graph))
        other['graph'] = str(other_path)
        self.spec['repositories'].append(dict(id='host',
            host=dict(os='Darwin', arch='arm64', abi='macos-27', runtime='libSystem'), target=None,
            graph=str(self.graph_path), sets=['kernel'],
            packages={'host:devel/generator': self.package('devel/generator', opsys='Darwin', marker='@comment emberbsd-prefix-independent-v1\n')}))
        self.compose()
        directory = self.work / 'release'
        release, catalogs = load_catalogs(self.crypto, directory / 'release.p7m', directory,
                                          self.ca.certificate, ['host', 'arm64', 'amd64'])
        plan = catalog.select_packages(release, catalogs, sets=['kernel', 'app'])
        self.assertEqual(sum(item['kind'] == 'host-package' for item in plan['packages']), 1)
        kernel = catalog.select_packages(release, catalogs, sets=['kernel'])
        self.assertEqual(len(kernel['packages']), 1)
        self.assertIsNone(kernel['packages'][0]['target'])

    def test_standard_pkg_tools_version_constraints_are_checked(self):
        repo = self.repository()
        original = Path(repo['packages']['target:net/app'])
        import shutil
        shutil.rmtree(original.parent)
        repo['packages']['target:net/app'] = self.package('net/app', depends=('lib>=2',))
        with self.assertRaises(SDKError):
            self.compose()

    def test_cli_show_rejects_unknown_set_and_unsupported_package(self):
        self.repository()
        self.compose()
        directory = self.work / 'release'
        command = [sys.executable, str(Path(__file__).resolve().parents[1] / 'scripts/binary-catalog.py'),
            '--host-prefix', os.environ['EMBERBSD_TEST_HOST_PREFIX'], 'show',
            '--release', str(directory / 'release.p7m'), '--directory', str(directory),
            '--trust-root', str(self.ca.certificate)]
        for arguments in (['--set', 'typo'], ['--package', 'net/app']):
            with self.subTest(arguments=arguments):
                result = subprocess.run(command + arguments, capture_output=True)
                self.assertNotEqual(result.returncode, 0, result.stdout)
        result = subprocess.run(command + ['--set', 'app'], capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(__import__('json').loads(result.stdout), {'arm64': {'app': ['net/app']}})


class ExactPrefixTests(BinaryReleaseFixture):
    """A NetBSD ELF host package is built for one prefix and says so."""

    HOST = dict(os='NetBSD', arch='amd64', abi='netbsd-11.99.11', runtime='libc++')

    def exact(self, *, prefix='/usr/pkg', localbase='/usr/pkg', marker='', payload=b'fixture data\n',
              name='devel/generator', declared='/usr/pkg'):
        info = '' if localbase is None else 'LOCALBASE=' + localbase + '\n'
        path = self.package(name, opsys='NetBSD', arch='x86_64', marker=marker, payload=payload,
                            prefix=prefix, extra_build_info=info)
        repo = dict(id='netbsd-amd64-host', host=dict(self.HOST), target=None, graph=str(self.graph_path),
                    sets=['kernel'], packages={'host:' + name: path}, exact_prefix=declared)
        self.spec['repositories'].append(repo)
        return repo

    def test_publishes_without_relocation_marker_and_records_the_prefix(self):
        from emberbsd_sdk.binary_release import load_catalogs
        self.exact()
        self.compose()
        directory = self.work / 'release'
        self.assertTrue((directory / 'netbsd-amd64-host/generator-1.0.tgz').exists())
        release, (host,) = load_catalogs(self.crypto, directory / 'release.p7m', directory,
                                         self.ca.certificate, ['netbsd-amd64-host'])
        summary = next(item for item in release['artifacts'] if item['id'] == host['summary'])
        with gzip.open(directory / summary['path']) as stream:
            records = catalog.parse_summary(stream.read())
        self.assertEqual(records[0][catalog.EXACT_PREFIX_FIELD], ['/usr/pkg'])
        self.assertEqual(summary['host'], self.HOST)

    def test_requires_a_package_built_for_the_prefix(self):
        for label, kwargs, message in (
                ('other cwd', dict(prefix='/opt/pkg'), 'exact prefix'),
                ('other LOCALBASE', dict(localbase='/opt/pkg'), 'LOCALBASE'),
                ('no LOCALBASE', dict(localbase=None), 'LOCALBASE')):
            with self.subTest(label), patch.object(self.crypto, 'sign_package') as sign:
                self.spec['repositories'].clear()
                self.exact(**kwargs)
                with self.assertRaisesRegex(SDKError, message):
                    self.compose()
                sign.assert_not_called()
            if (self.work / 'release').exists():
                self.fail('rejected publication left an output')

    def test_refuses_relocation_declarations(self):
        from emberbsd_sdk.package_relocation import INDEPENDENT, MARKER, SOURCE, TEXT
        for declaration in (INDEPENDENT, MARKER + '\n' + SOURCE + '/usr/pkg\n' + TEXT + 'payload'):
            with self.subTest(declaration=declaration):
                self.spec['repositories'].clear()
                self.exact(marker=declaration + '\n')
                with self.assertRaisesRegex(SDKError, 'must not declare relocation'):
                    self.compose()

    def test_checks_executable_formats_against_the_host_cpu(self):
        def elf(machine):
            header = bytearray(64)
            header[:7] = b'\x7fELF\x02\x01\x01'
            struct.pack_into('<HHIQQQIHH', header, 16, 3, machine, 1, 0, 0, 0, 0, 64, 0)
            return bytes(header)

        self.exact(payload=elf(62))
        self.compose()
        for label, payload in (('mach-o', b'\xcf\xfa\xed\xfe' + bytes(60)),
                               ('arm64 ELF', elf(183))):
            with self.subTest(label):
                self.spec['repositories'].clear()
                self.exact(payload=payload)
                with self.assertRaises(SDKError):
                    self.compose(output=self.work / ('release-' + label))

    def test_scans_for_build_directories_as_before(self):
        from emberbsd_sdk.binary_release import compose
        self.exact(payload=b'RUNPATH=/build/private/work/lib\n')
        with self.assertRaisesRegex(SDKError, 'producer path'):
            compose(self.crypto, self.spec, self.ports, self.work / 'release', self.leaf,
                    self.ca.certificate, forbidden_prefixes=['/build/private'])

    def test_a_forbidden_prefix_cannot_contain_the_package_prefix(self):
        from emberbsd_sdk.binary_release import compose
        self.exact()
        with self.assertRaisesRegex(SDKError, 'contains the exact package prefix'):
            compose(self.crypto, self.spec, self.ports, self.work / 'release', self.leaf,
                    self.ca.certificate, forbidden_prefixes=['/usr'])

    def test_rejects_unsuitable_repositories_and_values(self):
        repo = self.exact()
        for label, change in (('darwin', lambda: repo['host'].update(os='Darwin')),
                              ('relative', lambda: repo.update(exact_prefix='usr/pkg')),
                              ('parent', lambda: repo.update(exact_prefix='/usr/../pkg')),
                              ('root', lambda: repo.update(exact_prefix='/')),
                              ('space', lambda: repo.update(exact_prefix='/usr/my pkg'))):
            with self.subTest(label):
                saved = deepcopy(repo)
                change()
                with self.assertRaises(SDKError):
                    self.compose(output=self.work / ('release-' + label))
                repo.clear()
                repo.update(saved)
        target = self.repository()
        target['exact_prefix'] = '/usr/pkg'
        self.spec['repositories'].remove(repo)
        with self.assertRaisesRegex(SDKError, 'NetBSD host repository'):
            self.compose(output=self.work / 'release-target')

    def test_the_prefix_of_a_published_repository_cannot_change(self):
        self.exact()
        self.compose()
        current = self.work / 'release'
        self.graph_path.write_bytes(json_bytes(self._graph_with_lib()))
        self.spec['release_id'] = 'next'
        for label, options in (('other prefix', dict(prefix='/opt/pkg', localbase='/opt/pkg', declared='/opt/pkg')),
                               ('no prefix', dict())):
            with self.subTest(label):
                self.spec['repositories'].clear()
                repo = self.exact(name='devel/lib', **options)
                if label == 'no prefix':
                    del repo['exact_prefix']
                with patch.object(self.crypto, 'sign_package') as sign:
                    with self.assertRaisesRegex(SDKError, 'exact prefix cannot change'):
                        self.compose(current=current, output=self.work / ('next-' + label.replace(' ', '-')))
                    sign.assert_not_called()
        self.spec['repositories'].clear()
        self.exact(name='devel/lib')
        self.compose(current=current, output=self.work / 'next-same')

    @staticmethod
    def _graph_with_lib():
        value = graph()
        value['nodes'].append(dict(id='host:devel/lib', version='1.0', input_sha256='a' * 64, dependencies=[]))
        return value


if __name__ == '__main__':
    unittest.main()
