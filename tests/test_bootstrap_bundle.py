# SPDX-License-Identifier: BSD-2-Clause
import io
import hashlib
import importlib.util
import marshal
import os
from pathlib import Path
import py_compile
import struct
import sys
import subprocess
from types import SimpleNamespace
import tempfile
import tarfile
import unittest
import zipfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from emberbsd_sdk.bootstrap_bundle import (MANIFEST, _producer_tokens, bundle_paths, initialize, make_relative, prepare, unpack_package,
                                           relocate_text, text_references, write_archive)
from emberbsd_sdk.bootstrap_bundle import configure_package_trust
from emberbsd_sdk.errors import SDKError
from emberbsd_sdk.jsonio import read_json, write_json


def fat_archive(payload=b'!<arch>\n', *, cpu=0x100000c, subtype=0, offset=32):
    table = struct.pack('>5I', cpu, subtype, offset, len(payload), 3)
    header = struct.pack('>II', 0xcafebabe, 1) + table
    return header.ljust(offset, b'\0') + payload


def fake_client(path, **kwargs):
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('__main__.py', 'raise SystemExit(0)\n')


class BootstrapTests(unittest.TestCase):
    def test_producer_rejects_a_url_as_the_catalog_id(self):
        stage = self.work / 'bundle'
        with self.assertRaisesRegex(SDKError, 'repository id'):
            prepare(stage, [], None, trust=None, host={'os': 'Darwin', 'arch': 'arm64'},
                    repository='https://packages.example.org', install_name_tool=None,
                    codesign=None, https_ca='etc/ca.pem')
        self.assertFalse(stage.exists())

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='ember-bootstrap-')
        self.addCleanup(self.temporary.cleanup)
        self.work = Path(self.temporary.name).resolve()
        self.root = self.work / 'sdk'
        self.root.mkdir()

    def package(self, *, path='bin/example', link=None, install=False, bootstrap_tools=False):
        archive = self.work / 'example.tgz'
        tools = ['bin/python3.15', 'bin/openssl', 'sbin/pkg_add', 'sbin/pkg_admin', 'sbin/pkg_info'] \
            if bootstrap_tools else []
        contents = ('@cwd /producer/sdk\n@name example-1\n'
                    '@comment emberbsd-prefix-independent-v1\n' + path + '\n' +
                    ''.join(name + '\n' for name in tools) +
                    ('@comment Symlink:' + link if link else '@comment MD5:old') + '\n')
        with tarfile.open(archive, 'w:gz') as stream:
            entries = [('+CONTENTS', contents.encode()), ('+COMMENT', b'example'),
                       ('+BUILD_INFO', b'PKGPATH=devel/example\nLOCALBASE=/producer/sdk\n'),
                       (path, b'#!/producer/sdk/bin/sh\n')]
            entries.extend((name, b'tool') for name in tools)
            if install:
                entries.append(('+INSTALL', b'#!/bin/sh\n'))
            for name, data in entries:
                member = tarfile.TarInfo(name)
                member.mode = 0o755
                if name == path and link:
                    member.type = tarfile.SYMTYPE
                    member.linkname = link
                    stream.addfile(member)
                else:
                    member.size = len(data)
                    stream.addfile(member, io.BytesIO(data))
        return archive

    def test_prepare_mixed_portable_prefixes_and_refusals(self):
        def archive(name, prefix, paths, declaration, *, hooks=False):
            result = self.work / (name + '.tgz')
            contents = '@name ' + name + '\n@cwd ' + prefix + '\n' + declaration + '\n'
            contents += ''.join(path + '\n' for path in paths)
            entries = {'+CONTENTS': contents.encode(),
                       '+BUILD_INFO': ('LOCALBASE=' + prefix + '\nBUILD_HOST=Darwin private-builder\n'
                                       'PKGPATH=devel/' + name + '\nLICENSE=mit\n'
                                       'CFLAGS=-I/private/producer/work/include\n'
                                       'CONFIGURE_ARGS=--build=/private/producer/work\n').encode(),
                       '+BUILD_VERSION': b'historical=build-7\n', **paths}
            if hooks:
                entries['+INSTALL'] = ('#!/bin/sh\n# ' + prefix + '\n').encode()
            with tarfile.open(result, 'w:gz') as stream:
                for path, data in entries.items():
                    item = tarfile.TarInfo(path); item.mode = 0o755; item.size = len(data)
                    stream.addfile(item, io.BytesIO(data))
            return result
        tools = {name: b'tool' for name in ('bin/python3.15', 'bin/openssl', 'sbin/pkg_add',
                                            'sbin/pkg_admin', 'sbin/pkg_info')}
        a = archive('a-1', '/first/sdk', tools, '@comment emberbsd-prefix-independent-v1')
        decl = ('@comment emberbsd-prefix-relocation-v1\n'
                '@comment emberbsd-relocation-prefix=/second/sdk\n'
                '@comment emberbsd-relocation-text=share/value\n'
                '@comment emberbsd-deferred-hooks-v1')
        b = archive('b-1', '/second/sdk', {'share/value': b'/second/sdk/value'}, decl, hooks=True)
        stage = self.work / 'assembled'
        crypto = SimpleNamespace(verify_package=lambda archive, trust: None)
        with patch('emberbsd_sdk.bootstrap_bundle.make_relative'), \
             patch('emberbsd_sdk.client_bundle.package_client', side_effect=fake_client):
            metadata = prepare(stage, [a, b], crypto, trust='test', host={'os':'Darwin','arch':'arm64'},
                               repository='test', install_name_tool='/usr/bin/true',
                               codesign='/usr/bin/true', https_ca='ca')
        self.assertEqual(metadata['prefix'], '/usr/pkg')
        self.assertEqual((stage/'share/value').read_bytes(), b'/usr/pkg/value')
        db = stage/'pkgdb/b-1'
        self.assertIn('@cwd /usr/pkg', (db/'+CONTENTS').read_text())
        self.assertIn('@comment emberbsd-relocation-prefix=/usr/pkg', (db/'+CONTENTS').read_text())
        self.assertIn('/usr/pkg', (db/'+INSTALL').read_text())
        self.assertEqual((db/'+BUILD_VERSION').read_bytes(), b'historical=build-7\n')
        for name in ('a-1', 'b-1'):
            info = (stage/'pkgdb'/name/'+BUILD_INFO').read_text()
            self.assertIn('LOCALBASE=/usr/pkg\n', info)
            self.assertIn('BUILD_HOST=Darwin arm64\n', info)
            self.assertIn('PKGPATH=devel/' + name + '\n', info)
            self.assertIn('LICENSE=mit\n', info)
            self.assertNotIn('private-builder', info)
            self.assertNotIn('CFLAGS', info)
            self.assertNotIn('CONFIGURE_ARGS', info)
        output = self.work / 'clean-bootstrap.tar.gz'
        write_archive(stage, output, metadata['packages'],
                      forbidden_tokens=metadata['_producer_tokens'])
        with tarfile.open(output) as packed:
            members = packed.getmembers()
            self.assertTrue(all((member.uid, member.gid, member.uname, member.gname) == (0, 0, '', '')
                                for member in members))
            payloads = [packed.extractfile(member).read()
                        for member in members if member.isfile()]
        self.assertFalse(any(b'private-builder' in item or b'/private/producer/work' in item
                             or b'/first/sdk' in item or b'/second/sdk' in item for item in payloads))
        bad = archive('bad-1', '/third/sdk', {'share/bad': b'bad'}, '')
        with self.assertRaisesRegex(SDKError, 'portable declaration'):
            prepare(self.work/'bad-stage', [bad], crypto, trust='test', host={'os':'Darwin','arch':'arm64'},
                    repository='test', install_name_tool='/usr/bin/true', codesign='/usr/bin/true', https_ca='ca')
        cases = [
            ('unowned', '@comment emberbsd-prefix-relocation-v1\n'
             '@comment emberbsd-relocation-prefix=/third/sdk\n'
             '@comment emberbsd-relocation-text=share/not-owned'),
            ('external', '@comment emberbsd-prefix-relocation-v1\n'
             '@comment emberbsd-relocation-prefix=/foreign/sdk\n'
             '@comment emberbsd-relocation-text=share/bad'),
            ('command', '@comment emberbsd-prefix-independent-v1\n@exec touch /tmp/unsafe')]
        for name, declaration in cases:
            candidate = archive(name + '-1', '/third/sdk', {'share/bad': b'bad'}, declaration)
            with self.subTest(name=name), self.assertRaises(SDKError):
                prepare(self.work/(name+'-stage'), [candidate], crypto, trust='test',
                        host={'os':'Darwin','arch':'arm64'}, repository='test',
                        install_name_tool='/usr/bin/true', codesign='/usr/bin/true', https_ca='ca')
        # B may not claim a path actually supplied by A merely by listing it.
        claim = archive('claim-1', '/third/sdk', {},
                        '@comment emberbsd-prefix-relocation-v1\n'
                        '@comment emberbsd-relocation-prefix=/third/sdk\n'
                        '@comment emberbsd-relocation-text=share/value\nshare/value')
        with self.assertRaisesRegex(SDKError, 'owned by package'):
            prepare(self.work/'claim-stage', [a, b, claim], crypto, trust='test',
                    host={'os':'Darwin','arch':'arm64'}, repository='test',
                    install_name_tool='/usr/bin/true', codesign='/usr/bin/true', https_ca='ca')
        # Replacing an external input after verification cannot alter the
        # private bytes subsequently inspected and unpacked.
        replacement = archive('swap-1', '/first/sdk', tools,
                              '@comment emberbsd-prefix-independent-v1')
        swapping = SimpleNamespace(verify_package=lambda copy, trust: replacement.write_bytes(b'changed'))
        with patch('emberbsd_sdk.bootstrap_bundle.make_relative'), \
             patch('emberbsd_sdk.client_bundle.package_client', side_effect=fake_client):
            result = prepare(self.work/'new-parent'/'nested'/'swap-stage', [replacement], swapping, trust='test',
                             host={'os':'Darwin','arch':'arm64'}, repository='test',
                             install_name_tool='/usr/bin/true', codesign='/usr/bin/true', https_ca='ca')
        self.assertEqual(result['packages'], ['swap-1'])

    def test_explicit_client_pyz_is_copied_only_after_sha256_check(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w') as archive:
            archive.writestr('__main__.py', 'raise SystemExit(0)\n')
        client = self.work / 'ember-sdk-0.27.pyz'
        client.write_bytes(data.getvalue())
        package = self.package(bootstrap_tools=True)
        crypto = SimpleNamespace(verify_package=lambda archive, trust: None)
        stage = self.work / 'client-pyz-stage'
        with patch('emberbsd_sdk.bootstrap_bundle.make_relative'), \
             patch('emberbsd_sdk.client_bundle.package_client') as build_client:
            result = prepare(stage, [package], crypto, trust='test',
                             host={'os':'Darwin','arch':'arm64'}, repository='test',
                             install_name_tool='/usr/bin/true', codesign='/usr/bin/true', https_ca='ca',
                             client_pyz=client, client_sha256=hashlib.sha256(client.read_bytes()).hexdigest())
        build_client.assert_not_called()
        self.assertEqual((stage/'share/emberbsd/ember-sdk.pyz').read_bytes(), client.read_bytes())
        self.assertEqual(result['client_sha256'], hashlib.sha256(client.read_bytes()).hexdigest())
        with patch('emberbsd_sdk.bootstrap_bundle.make_relative'), \
             patch('emberbsd_sdk.client_bundle.package_client') as default_client:
            with self.assertRaisesRegex(SDKError, 'SHA256 mismatch'):
                prepare(self.work/'bad-client-stage', [package], crypto, trust='test',
                        host={'os':'Darwin','arch':'arm64'}, repository='test',
                        install_name_tool='/usr/bin/true', codesign='/usr/bin/true', https_ca='ca',
                        client_pyz=client, client_sha256='0' * 64)
        default_client.assert_not_called()

    def test_archive_scan_checks_client_zipapp_members(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w') as archive:
            archive.writestr('__main__.py', 'raise SystemExit(0)\n')
            archive.writestr('emberbsd_sdk/runtime.py', 'producer = "/producer/sdk"\n')
        client = self.work / 'private-client.pyz'
        client.write_bytes(data.getvalue())
        package = self.package(bootstrap_tools=True)
        crypto = SimpleNamespace(verify_package=lambda archive, trust: None)
        stage = self.work/'nested-client-stage'
        with patch('emberbsd_sdk.bootstrap_bundle.make_relative'), \
             patch('emberbsd_sdk.client_bundle.package_client'):
            metadata = prepare(stage, [package], crypto, trust='test',
                               host={'os':'Darwin','arch':'arm64'}, repository='test',
                               install_name_tool='/usr/bin/true', codesign='/usr/bin/true', https_ca='ca',
                               client_pyz=client, client_sha256=hashlib.sha256(client.read_bytes()).hexdigest())
        with self.assertRaisesRegex(SDKError, 'producer material'):
            write_archive(stage, self.work/'nested-client.tar.gz', metadata['packages'],
                          forbidden_tokens=metadata['_producer_tokens'])

    def test_archive_uses_numeric_owners_for_pax_members(self):
        stage = self.work/'pax-stage'
        package = 'pax-1'
        relative = 'share/' + ('nested-' * 20) + 'artifact'
        target = stage/relative
        target.parent.mkdir(parents=True)
        target.write_bytes(b'payload')
        database = stage/'pkgdb'/package
        database.mkdir(parents=True)
        (database/'+CONTENTS').write_text('@name pax-1\n@cwd /usr/pkg\n' + relative + '\n')
        output = self.work/'pax-bootstrap.tar.gz'
        write_archive(stage, output, [package])
        with tarfile.open(output) as packed:
            members = packed.getmembers()
            self.assertTrue(any(member.pax_headers for member in members))
            self.assertTrue(all((member.uid, member.gid, member.uname, member.gname) == (0, 0, '', '')
                                for member in members))

    def test_rejects_producer_path_and_name_in_bootstrap_files(self):
        package = self.work / 'private.tgz'
        contents = ('@name private-1\n@cwd /private/producer/root\n'
                    '@comment emberbsd-prefix-independent-v1\n'
                    'bin/python3.15\nbin/openssl\nsbin/pkg_add\nsbin/pkg_admin\n'
                    'sbin/pkg_info\nshare/private-builder-data\n')
        with tarfile.open(package, 'w:gz') as archive:
            for name, data in (('+CONTENTS', contents.encode()),
                               ('+BUILD_INFO', b'BUILD_HOST=Darwin private-builder\n'),
                               ('+BUILD_VERSION', b'version=1\n'),
                               ('bin/python3.15', b'private runtime'),
                               ('bin/openssl', b'openssl'),
                               ('sbin/pkg_add', b'pkg_add'),
                               ('sbin/pkg_admin', b'pkg_admin'),
                               ('sbin/pkg_info', b'pkg_info'),
                               ('share/private-builder-data', b'/private/producer/root')):
                member = tarfile.TarInfo(name)
                member.mode = 0o755
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
        crypto = SimpleNamespace(verify_package=lambda archive, trust: None)
        with patch('emberbsd_sdk.bootstrap_bundle.make_relative'), \
             patch('emberbsd_sdk.client_bundle.package_client', side_effect=fake_client):
            stage = self.work/'private-stage'
            metadata = prepare(stage, [package], crypto, trust='test',
                               host={'os':'Darwin','arch':'arm64'}, repository='test',
                               install_name_tool='/usr/bin/true', codesign='/usr/bin/true', https_ca='ca')
        with self.assertRaisesRegex(SDKError, 'producer material'):
            write_archive(stage, self.work/'private-bootstrap.tar.gz', metadata['packages'],
                          forbidden_tokens=metadata['_producer_tokens'])

    def test_build_host_tokens_follow_pkgsrc_uname_formats(self):
        self.assertEqual(_producer_tokens(b'@cwd /usr/pkg\n', b'BUILD_HOST=Darwin arm64\n'), set())
        legacy = b'BUILD_HOST=Darwin private-node 25.2.0 Darwin Kernel Version 25.2.0 arm64\n'
        self.assertEqual(_producer_tokens(b'@cwd /producer/sdk\n', legacy),
                         {b'/producer/sdk', b'private-node'})

    def test_path_tokens_follow_build_fields_and_allow_system_sdk(self):
        info = (b'HOMEPAGE=https://www.example.org/docs\n'
                b'CFLAGS=-isysroot /Library/Developer/CommandLineTools/SDKs/MacOSX.sdk\n'
                b'CPPFLAGS=-I"/Users/builder/Downloads/work/include"\n')
        self.assertEqual(_producer_tokens(b'@cwd /usr/pkg\n', info),
                         {b'/Users/builder/Downloads/work'})

    def test_native_rpath_bare_anchors_and_escapes(self):
        image = self.root / 'bin' / 'example'
        image.parent.mkdir()
        image.write_bytes(b'\xcf\xfa\xed\xfe' + b'\0' * 28)
        cases = [('@loader_path', 6, True), ('@executable_path', 2, True),
                 ('@executable_path', 6, False), ('@loader_path_evil', 2, False),
                 ('@executable_path_evil', 2, False), ('@loader_path/../../outside', 2, False),
                 ('@executable_path/../../outside', 2, False),
                 ('/producer/sdk/../outside', 2, False),
                 ('@loader_path/../lib', 6, True),
                 ('@executable_path/../lib', 2, True)]
        for rpath, filetype, allowed in cases:
            with self.subTest(rpath=rpath, filetype=filetype), \
                 patch('emberbsd_sdk.bootstrap_bundle.read_macho_runtime', return_value=dict(
                     loads=[], install_name=None, rpaths=[rpath], filetype=filetype)), \
                 patch('emberbsd_sdk.bootstrap_bundle.subprocess.run'):
                if allowed:
                    make_relative(self.root, '/producer/sdk', {'os':'Darwin', 'cpu':'arm64'},
                                  '/usr/bin/install_name_tool', '/usr/bin/codesign')
                else:
                    with self.assertRaises(SDKError):
                        make_relative(self.root, '/producer/sdk', {'os':'Darwin', 'cpu':'arm64'},
                                      '/usr/bin/install_name_tool', '/usr/bin/codesign')

    def test_native_rpath_records_only_the_declared_resolved_path(self):
        image = self.root / 'program'
        image.write_bytes(bytes.fromhex('cffaedfe') + bytes(28))
        dependencies = self.work / 'dependencies'
        name = '@rpath/libsample.dylib'
        for directory in ('lib', 'foreign'):
            folder = dependencies / directory
            folder.mkdir(parents=True)
            (folder / 'libsample.dylib').write_text(directory)
        prefix = '/producer/sdk'
        for directories, error in [(('lib',), None), (('foreign',), 'declared package dependency'),
                                   (('lib', 'foreign'), 'ambiguous or missing')]:
            with self.subTest(directories=directories):
                image_info = dict(loads=[dict(name=name)], install_name=None, filetype=2,
                                  rpaths=[prefix + '/' + directory for directory in directories])
                final = dict(image_info, loads=[dict(name='@loader_path/lib/libsample.dylib')])
                verified = {}
                with patch('emberbsd_sdk.bootstrap_bundle.read_macho_runtime',
                           side_effect=[image_info, final]), patch('emberbsd_sdk.bootstrap_bundle.subprocess.run'):
                    args = (self.root, prefix, {'os': 'Darwin', 'cpu': 'arm64'},
                            '/usr/bin/install_name_tool', '/usr/bin/codesign')
                    options = dict(dependency_root=dependencies, dependency_files={'lib/libsample.dylib'},
                                   verified_rpaths=verified)
                    if error:
                        with self.assertRaisesRegex(SDKError, error):
                            make_relative(*args, **options)
                        self.assertEqual(verified, {})
                    else:
                        make_relative(*args, **options)
                        self.assertEqual(verified, {name: {'lib/libsample.dylib'}})

    def test_equivalent_rpaths_retain_search_order_and_one_declared_provider(self):
        image = self.root / 'bin' / 'amdgpu-arch'
        image.parent.mkdir()
        image.write_bytes(bytes.fromhex('cffaedfe') + bytes(28))
        (self.root / 'lib').mkdir()
        (self.root / 'lib/libLLVM.dylib').write_text('fixture')
        name = '@rpath/libLLVM.dylib'
        absolute = '/producer/sdk/lib'
        loader = '@loader_path/../lib'
        other = '@loader_path/other'
        info = dict(loads=[dict(name=name)], install_name=None, filetype=2,
                    rpaths=[absolute, other, loader])
        final = dict(info, loads=[dict(name='@loader_path/../lib/libLLVM.dylib')],
                     rpaths=[loader, other])
        verified = {}
        with patch('emberbsd_sdk.bootstrap_bundle.read_macho_runtime', side_effect=[info, final]), \
             patch('emberbsd_sdk.bootstrap_bundle.subprocess.run') as run:
            make_relative(self.root, '/producer/sdk', {'os': 'Darwin', 'cpu': 'arm64'},
                          'install_name_tool', 'codesign', verified_rpaths=verified)
        self.assertEqual(verified, {name: {'lib/libLLVM.dylib'}})
        self.assertEqual(run.call_args_list[0].args[0],
                         ['install_name_tool', '-delete_rpath', absolute, '-delete_rpath', other,
                          '-delete_rpath', loader, str(image)])
        self.assertEqual(run.call_args_list[1].args[0],
                         ['install_name_tool', '-change', name, '@loader_path/../lib/libLLVM.dylib',
                          '-add_rpath', loader, '-add_rpath', other, str(image)])

    def test_rpath_parent_after_a_symlink_keeps_its_provider_identity(self):
        image = self.root / 'bin/example'
        image.parent.mkdir()
        image.write_bytes(bytes.fromhex('cffaedfe') + bytes(28))
        (self.root / 'other/nested').mkdir(parents=True)
        (self.root / 'other/lib').mkdir()
        (self.root / 'lib').mkdir()
        (self.root / 'lib/sample.dylib').write_text('expected')
        (self.root / 'other/lib/sample.dylib').write_text('different')
        (image.parent / 'via').symlink_to('../other/nested')
        info = dict(loads=[dict(name='@rpath/sample.dylib')], install_name=None, filetype=2,
                    rpaths=['/producer/sdk/lib', '@loader_path/via/../lib'])
        with patch('emberbsd_sdk.bootstrap_bundle.read_macho_runtime', return_value=info), \
             patch('emberbsd_sdk.bootstrap_bundle.subprocess.run') as run:
            with self.assertRaisesRegex(SDKError, 'traverses a directory link'):
                make_relative(self.root, '/producer/sdk', {'os': 'Darwin', 'cpu': 'arm64'},
                              'install_name_tool', 'codesign')
            run.assert_not_called()

    def test_native_rpath_refuses_escaping_directory_link(self):
        image = self.root / 'bin' / 'example'
        image.parent.mkdir()
        image.write_bytes(b'\xcf\xfa\xed\xfe' + b'\0' * 28)
        (self.root / 'lib').symlink_to(self.work)
        for rpath in ('@loader_path/../lib', '/producer/sdk/lib'):
            with self.subTest(rpath=rpath), \
                 patch('emberbsd_sdk.bootstrap_bundle.read_macho_runtime', return_value=dict(
                     loads=[], install_name=None, rpaths=[rpath], filetype=2)), \
                 patch('emberbsd_sdk.bootstrap_bundle.subprocess.run') as run:
                with self.assertRaisesRegex(SDKError, 'escaping native RPATH'):
                    make_relative(self.root, '/producer/sdk', {'os':'Darwin', 'cpu':'arm64'},
                                  '/usr/bin/install_name_tool', '/usr/bin/codesign')
                run.assert_not_called()

    def test_native_single_slice_fat_static_archive_is_not_rewritten_or_signed(self):
        archive = self.root / 'libclang_rt.a'
        archive.write_bytes(fat_archive())
        with patch('emberbsd_sdk.bootstrap_bundle.subprocess.run') as run:
            changed = make_relative(self.root, '/producer/sdk', {'os': 'Darwin', 'cpu': 'arm64'},
                                    '/usr/bin/install_name_tool', '/usr/bin/codesign')
        self.assertEqual(changed, [])
        run.assert_not_called()

    def test_fat_static_archive_wrong_architecture_and_bad_bounds_are_refused(self):
        archive = self.root / 'libclang_rt.a'
        malformed = bytearray(fat_archive())
        struct.pack_into('>I', malformed, 16, 4096)
        for contents, message in ((fat_archive(cpu=0x1000007, subtype=3), 'does not match'),
                                  (bytes(malformed), 'slice bounds')):
            with self.subTest(message=message):
                archive.write_bytes(contents)
                with self.assertRaisesRegex(SDKError, message):
                    make_relative(self.root, '/producer/sdk', {'os': 'Darwin', 'cpu': 'arm64'},
                                  '/usr/bin/install_name_tool', '/usr/bin/codesign')

    def test_make_relative_preserves_owned_stable_install_id(self):
        lib = self.root/'lib'; lib.mkdir()
        real = lib/'libexample.1.2.dylib'
        real.write_bytes(b'\xcf\xfa\xed\xfe' + b'\0'*28)
        (lib/'libexample.1.dylib').symlink_to(real.name)
        export = lib/'targets-release.cmake'
        export.write_bytes(b'  IMPORTED_SONAME_RELEASE "/producer/sdk/lib/libexample.1.dylib"\r\n'
                           b'  IMPORTED_SONAME "${_IMPORT_PREFIX}/lib/libexample.1.dylib"\r\n'
                           b'  IMPORTED_LOCATION_RELEASE "/producer/sdk/lib/libexample.1.2.dylib"\r\n'
                           b'  IMPORTED_SONAME_DEBUG "/elsewhere/libexample.1.dylib"\r\n')
        before = dict(loads=[], install_name='/producer/sdk/lib/libexample.1.dylib', rpaths=[])
        after = dict(loads=[], install_name='@rpath/libexample.1.dylib', rpaths=[])
        with patch('emberbsd_sdk.bootstrap_bundle.read_macho_runtime', side_effect=[before, after]), \
             patch('emberbsd_sdk.bootstrap_bundle.subprocess.run') as run:
            make_relative(self.root, '/producer/sdk', {'os':'Darwin', 'cpu':'arm64'},
                          '/usr/bin/install_name_tool', '/usr/bin/codesign')
        self.assertIn('@rpath/libexample.1.dylib', run.call_args_list[0].args[0])
        self.assertEqual(export.read_bytes(),
                         b'  IMPORTED_SONAME_RELEASE "@rpath/libexample.1.dylib"\r\n'
                         b'  IMPORTED_SONAME "@rpath/libexample.1.dylib"\r\n'
                         b'  IMPORTED_LOCATION_RELEASE "/producer/sdk/lib/libexample.1.2.dylib"\r\n'
                         b'  IMPORTED_SONAME_DEBUG "/elsewhere/libexample.1.dylib"\r\n')

    def test_make_relative_refuses_foreign_or_dangling_install_id(self):
        lib = self.root/'lib'; lib.mkdir()
        real = lib/'libexample.1.2.dylib'
        real.write_bytes(b'\xcf\xfa\xed\xfe' + b'\0'*28)
        for identity in ('/foreign/libexample.1.dylib', '/producer/sdk/lib/missing.dylib',
                         '@rpath/../other.dylib'):
            with self.subTest(identity=identity), \
                 patch('emberbsd_sdk.bootstrap_bundle.read_macho_runtime', return_value=dict(
                     loads=[], install_name=identity, rpaths=[])), \
                 patch('emberbsd_sdk.bootstrap_bundle.subprocess.run') as run:
                with self.assertRaises(SDKError):
                    make_relative(self.root, '/producer/sdk', {'os':'Darwin', 'cpu':'arm64'},
                                  '/usr/bin/install_name_tool', '/usr/bin/codesign')
                run.assert_not_called()

    def test_fat_macho_image_still_requires_thin_native_runtime(self):
        image = self.root / 'libexample.dylib'
        image.write_bytes(fat_archive(b'\xcf\xfa\xed\xfe' * 2))
        with self.assertRaisesRegex(SDKError, 'thin native Mach-O'):
            make_relative(self.root, '/producer/sdk', {'os': 'Darwin', 'cpu': 'arm64'},
                          '/usr/bin/install_name_tool', '/usr/bin/codesign')

    def test_relocation_updates_files_and_real_package_ownership_once(self):
        name, prefix = unpack_package(self.package(), self.root)
        info = self.root / 'pkgdb/example-1/+BUILD_INFO'
        info.write_text('LOCALBASE=/producer/sdk\nREQUIRES=/producer/sdk/lib/example.dylib\nCFLAGS=-I/producer/sdk/include\n')
        (self.root / MANIFEST).parent.mkdir(parents=True)
        write_json(self.root / MANIFEST, dict(schema='emberbsd.bootstrap.v1', prefix=prefix,
            packages=[name], text_files=['bin/example', 'pkgdb/example-1/+CONTENTS']))
        with patch('emberbsd_sdk.bootstrap_bundle.subprocess.run') as run:
            run.return_value.returncode = 0
            initialize(self.root)
            self.assertEqual([call.args[0][-1] for call in run.call_args_list], ['rebuild', 'rebuild-tree'])
            content = (self.root / 'pkgdb/example-1/+CONTENTS').read_text()
            self.assertIn('@cwd ' + str(self.root), content)
            self.assertIn('LOCALBASE=' + str(self.root) + '\n', info.read_text())
            self.assertIn('REQUIRES=' + str(self.root) + '/lib/example.dylib', info.read_text())
            self.assertIn('CFLAGS=-I/producer/sdk/include', info.read_text())
            self.assertNotIn('MD5:old', content)
            self.assertEqual((self.root / 'bin/example').read_text(), '#!' + str(self.root) + '/bin/sh\n')
            stamp = (self.root / 'bin/example').stat().st_mtime_ns
            initialize(self.root)
            self.assertEqual(run.call_count, 2)
            self.assertEqual((self.root / 'bin/example').stat().st_mtime_ns, stamp)

    def test_interrupted_initialization_can_resume(self):
        name, prefix = unpack_package(self.package(), self.root)
        (self.root / MANIFEST).parent.mkdir(parents=True)
        write_json(self.root / MANIFEST, dict(schema='emberbsd.bootstrap.v1', prefix=prefix,
            packages=[name], text_files=['bin/example', 'pkgdb/example-1/+CONTENTS']))
        with patch('emberbsd_sdk.bootstrap_bundle.subprocess.run') as run:
            run.return_value.returncode = 1
            run.return_value.stderr = b'failure'
            with self.assertRaises(SDKError):
                initialize(self.root)
            self.assertEqual(read_json(self.root / MANIFEST)['prefix'], prefix)
            run.return_value.returncode = 0
            initialize(self.root)
            self.assertEqual(read_json(self.root / MANIFEST)['prefix'], str(self.root))

    def test_deferred_portable_hooks_complete_after_success_and_retry(self):
        from emberbsd_sdk import package_relocation as relocation
        from emberbsd_sdk.package_install import PackageInstaller

        name, prefix = unpack_package(self.package(install=True), self.root)
        database = self.root / 'pkgdb'
        package = database / name
        contents = package / '+CONTENTS'
        contents.write_text(contents.read_text() + relocation.MARKER + '\n' +
                            relocation.SOURCE + prefix + '\n' + relocation.HOOKS + '\n')
        hook = package / '+INSTALL'
        hook.write_text('#!/bin/sh\nprintf "%s\\n" "$2" >> "$PKG_PREFIX/hook-log"\n'
                        'test -f "$PKG_PREFIX/allow-hooks"\n')
        hook.chmod(0o755)
        (self.root / MANIFEST).parent.mkdir(parents=True)
        write_json(self.root / MANIFEST, dict(schema='emberbsd.bootstrap.v1', prefix=prefix,
            initialized=False, packages=[name], text_files=['bin/example', 'pkgdb/example-1/+CONTENTS']))
        actual_run = subprocess.run

        def run(command, **kwargs):
            if command[0].endswith('/sbin/pkg_admin'):
                return SimpleNamespace(returncode=0, stderr=b'')
            if command[0].endswith('/pkg_info'):
                return SimpleNamespace(returncode=0, stdout=(name + '\n').encode(), stderr=b'')
            return actual_run(command, **kwargs)

        with patch('emberbsd_sdk.bootstrap_bundle.subprocess.run', side_effect=run):
            with self.assertRaisesRegex(SDKError, 'package configuration failed'):
                initialize(self.root)
            self.assertFalse(read_json(self.root / MANIFEST)['initialized'])
            self.assertIn(relocation.HOOKS, contents.read_text())
            self.assertEqual(list(relocation.pending(self.root, database)), [name])
            (self.root / 'allow-hooks').touch()
            initialize(self.root)
            self.assertTrue(read_json(self.root / MANIFEST)['initialized'])
            self.assertNotIn(relocation.HOOKS, contents.read_text())
            self.assertIn(relocation.SOURCE + str(self.root), contents.read_text())
            self.assertEqual(list(relocation.pending(self.root, database)), [])
            self.assertFalse((package / relocation.READY).exists())
            self.assertEqual((self.root / 'hook-log').read_text().splitlines(),
                             ['PRE-INSTALL', 'PRE-INSTALL', 'POST-INSTALL'])
            crypto = SimpleNamespace(prefix=SimpleNamespace(tool=lambda _: '/fake/pkg_info', path='/fake'))
            installer = PackageInstaller(crypto, self.root / 'trust')
            self.assertEqual(installer.installed({'prefix': str(self.root), 'pkgdb': str(database)}), {name})
            initialize(self.root)
            self.assertEqual((self.root / 'hook-log').read_text().splitlines(),
                             ['PRE-INSTALL', 'PRE-INSTALL', 'POST-INSTALL'])

    def test_bootstrap_rejects_unrelocated_deferred_declaration(self):
        from emberbsd_sdk import package_relocation as relocation

        name, prefix = unpack_package(self.package(), self.root)
        contents = self.root / 'pkgdb' / name / '+CONTENTS'
        contents.write_text(contents.read_text() + relocation.MARKER + '\n' +
                            relocation.SOURCE + prefix + '\n' + relocation.HOOKS + '\n')
        (self.root / MANIFEST).parent.mkdir(parents=True)
        write_json(self.root / MANIFEST, dict(schema='emberbsd.bootstrap.v1', prefix=prefix,
            initialized=False, packages=[name], text_files=['bin/example']))
        with self.assertRaisesRegex(SDKError, 'relocation prefix differs'):
            initialize(self.root)
        self.assertIn(relocation.HOOKS, contents.read_text())
        self.assertFalse(read_json(self.root / MANIFEST)['initialized'])

    def test_external_links_and_traversal_are_rejected(self):
        for fields in ({'link': '/outside/file'}, {'link': '../../outside'}, {'path': '../outside'}):
            with self.subTest(fields=fields), self.assertRaises(SDKError):
                unpack_package(self.package(**fields), self.root)
        self.assertFalse((self.work / 'outside').exists())

    def test_internal_absolute_links_are_relative(self):
        unpack_package(self.package(link='/producer/sdk/bin/real'), self.root)
        self.assertEqual((self.root / 'bin/example').readlink(), Path('real'))

    def test_unpack_preserves_package_file_mtime(self):
        archive = self.work / 'mtime.tgz'
        with tarfile.open(archive, 'w:gz') as tar:
            for name, data, timestamp in [('+CONTENTS', b'@cwd /producer/sdk\n@name p-1\nmod.py\n', 1),
                                          ('mod.py', b'x = 1\n', 1234567890)]:
                item = tarfile.TarInfo(name)
                item.size, item.mtime = len(data), timestamp
                tar.addfile(item, io.BytesIO(data))
        unpack_package(archive, self.root)
        self.assertEqual(int((self.root / 'mod.py').stat().st_mtime), 1234567890)

    def test_initialize_refreshes_invalid_bytecode_and_preserves_valid(self):
        directory = self.root / 'lib'
        directory.mkdir()
        db = self.root / 'pkgdb/python-1'
        db.mkdir(parents=True)
        sources = {}
        caches = {}
        for name, mode, optimizations in (
            ('stale', py_compile.PycInvalidationMode.TIMESTAMP, (0, 1)),
            ('checked', py_compile.PycInvalidationMode.CHECKED_HASH, (0,)),
            ('unchecked', py_compile.PycInvalidationMode.UNCHECKED_HASH, (1,)),
            ('valid', py_compile.PycInvalidationMode.TIMESTAMP, (0,)),
        ):
            source = directory / (name + '.py')
            source.write_text('value = "old"\n')
            sources[name] = source
            for opt in optimizations:
                cache = Path(importlib.util.cache_from_source(str(source), optimization=str(opt) if opt else ''))
                py_compile.compile(str(source), cfile=str(cache), doraise=True,
                                   optimize=opt, invalidation_mode=mode)
                caches[(name, opt)] = cache
            if name != 'valid':
                source.write_text('value = "new"\n')
                if name == 'stale':
                    os.utime(source, (source.stat().st_mtime + 5, source.stat().st_mtime + 5))
        valid_before = caches[('valid', 0)].stat().st_mtime_ns
        unrelated = directory / '__pycache__/outside.cpython-315.pyc'
        ignored = directory / '__pycache__/ignored.cpython-315.pyc'
        unrelated.write_bytes(b'not a cache')
        ignored.write_bytes(b'ignored cache')
        owned = [p.relative_to(self.root).as_posix() for p in [*sources.values(), *caches.values()]]
        (db / '+CONTENTS').write_text('@cwd /producer/sdk\n@name python-1\n' + '\n'.join(owned) +
                                      '\n@ignore\nlib/__pycache__/ignored.cpython-315.pyc\n')
        (self.root / MANIFEST).parent.mkdir(parents=True)
        write_json(self.root / MANIFEST, dict(schema='emberbsd.bootstrap.v1', prefix='/producer/sdk',
            packages=['python-1'], text_files=[]))
        with patch('emberbsd_sdk.bootstrap_bundle.subprocess.run') as run:
            run.return_value.returncode = 0
            initialize(self.root)
            after = {key: (path.read_bytes(), path.stat().st_mtime_ns) for key, path in caches.items()}
            initialize(self.root)
        self.assertEqual(valid_before, caches[('valid', 0)].stat().st_mtime_ns)
        self.assertEqual(unrelated.read_bytes(), b'not a cache')
        self.assertEqual(ignored.read_bytes(), b'ignored cache')
        for (name, opt), path in caches.items():
            data = path.read_bytes()
            self.assertEqual((data, path.stat().st_mtime_ns), after[(name, opt)])
            self.assertIn('old' if name == 'valid' else 'new', marshal.loads(data[16:]).co_consts)
            flags = struct.unpack('<I', data[4:8])[0]
            self.assertEqual(flags, {'checked': 3, 'unchecked': 1}.get(name, 0))
            if flags:
                self.assertEqual(data[8:16], importlib.util.source_hash(sources[name].read_bytes()))
            else:
                self.assertEqual(data[8:16], struct.pack('<II', int(sources[name].stat().st_mtime),
                                                         sources[name].stat().st_size))

    def test_same_size_same_second_relocation_refreshes_cache(self):
        from emberbsd_sdk.bootstrap_bundle import _replace_file
        old = '/' + 'a' * (len(str(self.root)) - 1)
        source = self.root / 'module.py'
        source.write_text('value = "' + old + '/lib"\n')
        original_mtime = int(source.stat().st_mtime)
        os.utime(source, (original_mtime, original_mtime))
        cache = Path(importlib.util.cache_from_source(str(source)))
        py_compile.compile(str(source), cfile=str(cache), doraise=True)
        before_header = cache.read_bytes()[:16]
        db = self.root / 'pkgdb/python-1'
        db.mkdir(parents=True)
        (db / '+CONTENTS').write_text('@cwd ' + old + '\n@name python-1\nmodule.py\n' +
            cache.relative_to(self.root).as_posix() + '\n')
        (self.root / MANIFEST).parent.mkdir(parents=True)
        write_json(self.root / MANIFEST, dict(schema='emberbsd.bootstrap.v1', prefix=old,
            packages=['python-1'], text_files=['module.py']))
        def same_second(path, content, **options):
            _replace_file(path, content, **options)
            if path == source:
                os.utime(path, (original_mtime, original_mtime))
        with patch('emberbsd_sdk.bootstrap_bundle._replace_file', side_effect=same_second), \
             patch('emberbsd_sdk.bootstrap_bundle.subprocess.run') as run:
            run.return_value.returncode = 0
            initialize(self.root)
        data = cache.read_bytes()
        self.assertEqual(data[:16], before_header)
        self.assertIn(str(self.root) + '/lib', marshal.loads(data[16:]).co_consts)

    def test_archive_case_aliases_and_relocated_text(self):
        data = self.root / 'share'
        data.mkdir()
        (data / 'Name').write_text('/producer/sdk/lib\n')
        if not (data / 'name').exists():
            (data / 'name').write_text('/producer/sdk/lib\n')
        (data / 'Link').symlink_to('Name')
        if not (data / 'link').is_symlink():
            (data / 'link').symlink_to('Name')
        os.link(data / 'Name', data / 'hard')
        db = self.root / 'pkgdb/example-1'
        db.mkdir(parents=True)
        (db / '+CONTENTS').write_text('@cwd /producer/sdk\n@name example-1\n'
            'share/Name\nshare/name\nshare/Link\nshare/link\nshare/hard\n'
            '@ignore\nshare/not-present\n')
        refs = text_references(self.root, '/producer/sdk', ['example-1'])
        self.assertIn('share/Name', refs)
        self.assertIn('share/name', refs)
        self.assertNotIn('share/Link', refs)
        self.assertNotIn('share/not-present', [p.relative_to(self.root).as_posix()
                                                for p in bundle_paths(self.root, ['example-1'])])
        (self.root / MANIFEST).parent.mkdir(parents=True)
        write_json(self.root / MANIFEST, dict(schema='emberbsd.bootstrap.v1',
            prefix='/producer/sdk', packages=['example-1'], text_files=refs))
        output = self.work / 'bundle.tar.gz'
        write_archive(self.root, output, ['example-1'])
        with tarfile.open(output) as archive:
            members = {m.name: m for m in archive.getmembers()}
            for name in ('Name', 'name', 'hard'):
                member = members['ember-sdk/share/' + name]
                self.assertTrue(member.isfile(), name)
                self.assertEqual(archive.extractfile(member).read(), b'/producer/sdk/lib\n')
            for name in ('Link', 'link'):
                member = members['ember-sdk/share/' + name]
                self.assertTrue(member.issym(), name)
                self.assertEqual(member.linkname, 'Name')
            # Separate files are independently extracted and relocated on a
            # case-sensitive consumer. Case-insensitive hosts still verify the
            # exact archive entries above.
            probe = self.work / 'case-probe'
            probe.write_text('probe')
            if not (self.work / 'CASE-PROBE').exists():
                destination = self.work / 'extract'
                destination.mkdir()
                archive.extractall(destination, filter='data')
                installed = destination / 'ember-sdk'
                self.assertNotEqual((installed / 'share/Name').stat().st_ino,
                                    (installed / 'share/hard').stat().st_ino)
                with patch('emberbsd_sdk.bootstrap_bundle.subprocess.run') as run:
                    run.return_value.returncode = 0
                    initialize(installed)
                for name in ('Name', 'name', 'hard'):
                    self.assertEqual((installed / 'share' / name).read_text(),
                                     str(installed) + '/lib\n')

    def test_missing_owned_member_fails_but_ignored_member_does_not(self):
        db = self.root / 'pkgdb/example-1'
        db.mkdir(parents=True)
        contents = db / '+CONTENTS'
        contents.write_text('@cwd /producer/sdk\n@name example-1\n@ignore\nmissing\n')
        bundle_paths(self.root, ['example-1'])
        contents.write_text(contents.read_text() + 'other-missing\n')
        with self.assertRaisesRegex(SDKError, 'other-missing'):
            bundle_paths(self.root, ['example-1'])

    def test_overlapping_packages_cannot_replace_files(self):
        archive = self.package()
        unpack_package(archive, self.root)
        with self.assertRaisesRegex(SDKError, 'overlap'):
            unpack_package(archive, self.root)

    def test_nested_relocation_is_idempotent_and_respects_path_boundaries(self):
        original = b'/old/bin/python /old-other/bin/python /old\n'
        changed = relocate_text(original, b'/old', b'/new')
        self.assertEqual(changed, b'/new/bin/python /old-other/bin/python /new\n')
        self.assertEqual(relocate_text(changed, b'/old', b'/new'), changed)
        with self.assertRaises(SDKError):
            relocate_text(b'/old/lib/pkgconfig', b'/old', b'/old/lib')

    def test_package_install_scripts_keep_their_mode_and_run(self):
        archive = self.package(install=True)
        unpack_package(archive, self.root)
        database = self.root / 'pkgdb/example-1'
        script = database / '+INSTALL'
        self.assertEqual(script.stat().st_mode & 0o777, 0o755)
        (self.root / MANIFEST).parent.mkdir(parents=True)
        write_json(self.root / MANIFEST, dict(schema='emberbsd.bootstrap.v1', prefix='/producer/sdk',
            packages=['example-1'], text_files=['bin/example', 'pkgdb/example-1/+CONTENTS']))
        with patch('emberbsd_sdk.bootstrap_bundle.subprocess.run') as run:
            run.return_value.returncode = 0
            initialize(self.root)
            self.assertEqual([call.args[0][-1] for call in run.call_args_list],
                             ['PRE-INSTALL', 'POST-INSTALL', 'rebuild', 'rebuild-tree'])

    def assert_package_trust(self, prefix):
        pem = prefix / 'etc/emberbsd-release-root.pem'
        expected = Path(__file__).resolve().parents[1] / 'trust' / pem.name
        self.assertEqual(pem.read_bytes(), expected.read_bytes())
        self.assertIn(f'CERTIFICATE_ANCHOR_PKGS={pem}',
                      (prefix / 'etc/pkg_install.conf').read_text().splitlines())

    def test_add_package_trust_to_existing_sdk_once(self):
        unpack_package(self.package(), self.root)
        (self.root / MANIFEST).parent.mkdir(parents=True)
        write_json(self.root / MANIFEST, dict(schema='emberbsd.bootstrap.v1', prefix=str(self.root),
            initialized=True, packages=['example-1'], text_files=[]))
        config = self.root / 'etc/pkg_install.conf'
        config.parent.mkdir()
        config.write_bytes(b'# local setting\nVERIFIED_INSTALLATION=always')
        config.chmod(0o600)
        with patch('emberbsd_sdk.bootstrap_bundle._bind') as bind:
            initialize(self.root)
            bind.assert_not_called()
        self.assert_package_trust(self.root)
        self.assertEqual(read_json(self.root / MANIFEST)['package_trust'], 'sdk')
        self.assertTrue(config.read_bytes().startswith(b'# local setting\nVERIFIED_INSTALLATION=always\n'))
        self.assertEqual(config.stat().st_mode & 0o777, 0o600)
        with patch('emberbsd_sdk.bootstrap_bundle.configure_package_trust') as configure:
            initialize(self.root)
            configure.assert_not_called()

    def test_read_only_bound_prefix_defers_trust_setup(self):
        (self.root / MANIFEST).parent.mkdir(parents=True)
        metadata = dict(schema='emberbsd.bootstrap.v1', prefix=str(self.root), initialized=True)
        write_json(self.root / MANIFEST, metadata)
        with patch('emberbsd_sdk.client_entry.os.access', return_value=False):
            self.assertEqual(initialize(self.root), metadata)
        self.assertFalse((self.root / 'var').exists())
        self.assertFalse((self.root / 'etc').exists())

    def test_package_trust_preserves_explicit_policy(self):
        config = self.root / 'etc/pkg_install.conf'
        config.parent.mkdir()
        policy = b'CERTIFICATE_ANCHOR_PKGS=/custom/packages.pem\n'
        config.write_bytes(policy)
        self.assertEqual(configure_package_trust(self.root), 'owner')
        self.assertEqual(config.read_bytes(), policy)
        self.assertFalse((config.parent / 'emberbsd-release-root.pem').exists())

    def test_package_trust_refuses_links_and_unexpected_certificate(self):
        external = self.work / 'other'
        external.write_bytes(b'keep')
        (self.root / 'etc').mkdir()
        for name in ('pkg_install.conf', 'emberbsd-release-root.pem'):
            link = self.root / 'etc' / name
            link.symlink_to(external)
            with self.assertRaisesRegex(SDKError, 'unsafe SDK package trust'):
                configure_package_trust(self.root)
            link.unlink()
            os.mkfifo(link)
            with self.assertRaisesRegex(SDKError, 'unsafe SDK package trust'):
                configure_package_trust(self.root)
            link.unlink()
        self.assertEqual(external.read_bytes(), b'keep')
        (self.root / 'etc/emberbsd-release-root.pem').write_bytes(b'wrong')
        with self.assertRaisesRegex(SDKError, 'trust root differs'):
            configure_package_trust(self.root)
        self.assertFalse((self.root / 'etc/pkg_install.conf').exists())

    def test_same_prefix_fresh_bundle_and_second_move_use_one_manifest(self):
        unpack_package(self.package(), self.root)
        (self.root / MANIFEST).parent.mkdir(parents=True)
        write_json(self.root / MANIFEST, dict(schema='emberbsd.bootstrap.v1', prefix=str(self.root),
            initialized=False, packages=['example-1'], text_files=[]))
        with patch('emberbsd_sdk.bootstrap_bundle.subprocess.run') as run:
            run.return_value.returncode = 0
            initialize(self.root)
            self.assertEqual(run.call_count, 2)
        self.assert_package_trust(self.root)
        moved = self.work / 'moved'
        self.root.rename(moved)
        with patch('emberbsd_sdk.bootstrap_bundle.register_packages') as register, \
                patch('emberbsd_sdk.bootstrap_bundle.run_install_hooks') as hooks:
            initialize(moved)
            initialize(moved)
            register.assert_called_once_with(moved)
            hooks.assert_not_called()
        self.assertEqual(read_json(moved / MANIFEST)['prefix'], str(moved))
        self.assert_package_trust(moved)


if __name__ == '__main__':
    unittest.main()
