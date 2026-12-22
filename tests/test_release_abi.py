# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Exercise the NetBSD base contract in the package publisher."""

from io import BytesIO
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from abi_elf_fixture import elf, roots
from test_binary_catalog import BinaryReleaseFixture
from emberbsd_sdk.errors import SDKError
from emberbsd_sdk.release_abi import PackageABI, linkage


def program(**options):
    options.setdefault('needed', ('libc.so.12',))
    return elf(**options)


class BaseTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.roots = roots(Path(work.name))
        self.abi = PackageABI(self.roots, 183)

    def inspect(self, data, **metadata):
        obj = linkage(BytesIO(data), len(data), 'bin/app', 183)
        self.abi.check(metadata, [('bin/app', obj)])

    def test_required_and_weak_symbols(self):
        self.inspect(program(imports=('puts', 'free_sized'), weak=('free_sized',)))
        with self.assertRaisesRegex(SDKError, r'bin/app: NetBSD 11\.1 lacks symbol free_sized'):
            self.inspect(program(imports=('puts', 'free_sized')))

    def test_mixed_packages_still_check_system_imports(self):
        requirements = ['/usr/pkg/lib/libexample.so.5.0']
        needed = ('libexample.so.5', 'libc.so.12')
        self.inspect(program(needed=needed, imports=('external', 'puts')), REQUIRES=requirements)
        with self.assertRaisesRegex(SDKError, 'free_sized'):
            self.inspect(program(needed=needed, imports=('external', 'free_sized')), REQUIRES=requirements)

    def test_plugin_binds_to_the_process_libc_without_a_needed_entry(self):
        self.inspect(program(needed=(), imports=('plugin_host', 'puts')))
        with self.assertRaisesRegex(SDKError, 'free_sized'):
            self.inspect(program(needed=(), imports=('plugin_host', 'free_sized')))


    def test_missing_library_in_either_base(self):
        for release in self.roots:
            with self.subTest(release=release):
                name = 'libother.so.1'
                path = Path(self.roots[release]) / 'lib' / name
                path.write_bytes(elf(soname=name))
                self.abi = PackageABI(self.roots, 183)
                missing = '11.2' if release == '11.1' else '11.1'
                with self.assertRaisesRegex(SDKError, missing + ' lacks library ' + name):
                    self.inspect(program(needed=(name,)))
                path.unlink()

    def test_exact_required_path(self):
        with self.assertRaisesRegex(SDKError, '11.1 lacks required file /lib/libc.so.12.233'):
            self.abi.check({'REQUIRES': ['/lib/libc.so.12.233']}, [])

    def test_transitive_dependencies_use_the_matching_base(self):
        for root in self.roots.values():
            (Path(root) / 'lib/libother.so.1').write_bytes(
                elf(soname='libother.so.1', needed=('libc.so.12',)))
        with self.assertRaisesRegex(SDKError, 'free_sized'):
            self.inspect(program(needed=('libother.so.1',), imports=('free_sized',)))

    def test_wrong_release_or_machine(self):
        self.roots['11.1'] = self.roots['11.2']
        with self.assertRaisesRegex(SDKError, 'expected NetBSD 11.1'):
            self.inspect(program())
        with self.assertRaises(SDKError):
            PackageABI(self.roots, 62).bases()

    def test_reference_symlink_cannot_escape(self):
        first = Path(self.roots['11.1'])
        (first / 'lib/libother.so.1').symlink_to(Path(self.roots['11.2']) / 'lib/libc.so.12')
        with self.assertRaisesRegex(SDKError, '11.1 lacks library libother'):
            self.inspect(program(needed=('libother.so.1',)))

    def test_absolute_links_resolve_within_each_base(self):
        for root in self.roots.values():
            lib = Path(root) / 'lib'
            (lib / 'libc.so.12').rename(lib / 'libc.so.12.225')
            (lib / 'libc.so.12').symlink_to('/lib/libc.so.12.225')
        self.inspect(program(imports=('puts',)), REQUIRES=['/lib/libc.so.12.224'])

    def test_system_link_must_reach_the_same_file_in_both_bases(self):
        name = '/usr/pkg/llvm/lib/libunwind.so.1'
        for root in self.roots.values():
            path = Path(root) / name.lstrip('/')
            path.parent.mkdir(parents=True)
            path.write_bytes(elf(soname=path.name))
            link = Path(root) / 'usr/lib' / path.name
            link.parent.mkdir(exist_ok=True)
            link.symlink_to(name)
        self.assertTrue(self.abi.system_link(name))
        link.unlink()
        link.write_bytes(path.read_bytes())
        self.assertFalse(self.abi.system_link(name))

    def test_truncated_symbol_table(self):
        data = bytearray(program(imports=('puts',)))
        tag = data.index(struct.pack('<qQ', 11, 24))
        struct.pack_into('<Q', data, tag - 8, len(data) - 1)
        with self.assertRaisesRegex(SDKError, 'ELF symbols'):
            self.inspect(data)


class PublishTests(BinaryReleaseFixture):
    def test_module_uses_a_library_from_its_runtime_graph(self):
        repo = self.repository(
            app_options={'payload': program(needed=('libplugin.so.2',), imports=('puts',))},
            lib_options={'extra_build_info': 'PROVIDES=/usr/pkg/lib/libplugin.so.2\n'})
        repo['abi_roots'] = roots(self.work)
        self.compose()

    def test_unrelated_root_cannot_supply_a_module(self):
        repo = self.repository(
            app_options={'payload': program(needed=('libplugin.so.2',))},
            other_options={'extra_build_info': 'PROVIDES=/usr/pkg/lib/libplugin.so.2\n'})
        repo['abi_roots'] = roots(self.work)
        self.refuse('lacks library libplugin.so.2')

    def test_package_provider_does_not_mask_a_base_import(self):
        repo = self.repository(
            app_options={'payload': program(imports=('free_sized',))},
            lib_options={'extra_build_info': 'PROVIDES=/usr/pkg/lib/libc.so.12\n'})
        repo['abi_roots'] = roots(self.work)
        self.refuse('11.1 lacks symbol free_sized')

    def test_valid_release_omits_local_abi_paths(self):
        repo = self.repository(app_options={'payload': program(imports=('puts',))})
        repo['abi_roots'] = roots(self.work)
        self.compose()
        for catalog in (self.work / 'release').rglob('catalog.json'):
            self.assertNotIn(b'abi_roots', catalog.read_bytes())
            self.assertNotIn(bytes(self.work), catalog.read_bytes())

    def refuse(self, reason):
        with patch.object(self.crypto, 'sign_package', side_effect=AssertionError('already signed')):
            with self.assertRaisesRegex(SDKError, reason):
                self.compose()
        self.assertFalse((self.work / 'release').exists())

    def test_missing_library_before_signing(self):
        repo = self.repository(app_options={'payload': program(needed=('libmissing.so.2',))})
        repo['abi_roots'] = roots(self.work)
        self.refuse('11.1 lacks library libmissing.so.2')

    def test_new_symbol_before_signing(self):
        repo = self.repository(app_options={'payload': program(imports=('free_sized',))})
        repo['abi_roots'] = roots(self.work)
        self.refuse('11.1 lacks symbol free_sized')

    def test_netbsd_host_exact_prefix(self):
        path = self.package('devel/generator', arch='x86_64', os_version='11.2',
                            payload=program(machine=62, imports=('free_sized',)),
                            extra_build_info='LOCALBASE=/usr/pkg\n')
        self.spec['repositories'].append(dict(
            id='netbsd-amd64-host', target=None, graph=str(self.graph_path), sets=['kernel'],
            packages={'host:devel/generator': path}, exact_prefix='/usr/pkg',
            host=dict(os='NetBSD', arch='amd64', abi='netbsd-11', runtime='libc++'),
            abi_roots=roots(self.work, 62)))
        self.refuse('11.1 lacks symbol free_sized')
