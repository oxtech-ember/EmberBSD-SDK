# SPDX-License-Identifier: BSD-2-Clause
"""Use the client transfer and archive readers to test a coordinated release."""

import io
from pathlib import Path
import sys
import tarfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from test_core import TemporaryCase
import test_llvm_builder as llvm_tests
from emberbsd_sdk import binary_release, jsonio, sysroot_package, sysroot_transfer
from emberbsd_sdk.errors import SDKError


class SysrootPublicationTests(TemporaryCase):
    def setUp(self):
        super().setUp()
        builder, _ = llvm_tests.LLVMBuilderTests.builder(self)
        builder.run()
        self.source = Path(builder.paths['destination'])
        transfer = self.root / 'transfer'
        result = sysroot_transfer.export_sysroot(self.source, transfer, target='aarch64')
        manifest = jsonio.read_json(transfer / 'manifest.json')
        self.sources = manifest['provenance']['sources']
        runtime = manifest['runtime']['manifest']
        self.version = runtime['llvm_version']
        self.scratch = self.root / 'release'
        self.scratch.mkdir()
        target = dict(arch='aarch64', triplet='aarch64--netbsd', abi='netbsd-11', runtime='libc++')
        self.repo = dict(id='netbsd-aarch64', host=None, target=target, packages={},
                         sysroot=dict(directory=str(transfer), manifest_sha256=result['manifest_sha256']))
        self.old = dict(id='current-base', kind='sysroot', target=target, depends=[],
                        path='previous.tar', licenses=['BSD-2-Clause'])
        self.other = dict(self.old, id='legacy', target=dict(target, abi='legacy'))
        self.artifacts = {a['id']: a for a in (self.old, self.other)}
        self.paths = {}
        self.entries = {}
        for component in ('libunwind', 'libcxx', 'libcxxabi'):
            for kind, suffix in (('static', '-devel'), ('shared', '')):
                member = runtime['artifacts'][component][kind]
                self.package(component + suffix, member, (self.source / member).read_bytes())

    def package(self, name, member, contents):
        path = self.root / (name + '-' + self.version + 'nb1.tgz')
        with tarfile.open(path, 'w:gz') as archive:
            for filename, data in [('+CONTENTS', b'@cwd /usr/pkg\n'), (member.removeprefix('usr/pkg/'), contents)]:
                info = tarfile.TarInfo(filename)
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
        self.paths['lang/' + name] = path

    def stage(self):
        binary_release._stage_sysroot(self.repo, self.artifacts, self.scratch, self.paths.items(),
                                      self.sources, self.entries)

    def reuse(self):
        root = 'lang/libunwind'
        key = 'target:' + root
        path = self.paths.pop(root)
        self.repo['packages'][key] = str(path)
        artifact = dict(path='netbsd-aarch64/' + path.name, **binary_release.file_reference(path))
        self.entries[key] = dict(reused=True, node=dict(root=root), release_artifact=artifact)
        return path

    def test_reuse_current_bytes(self):
        self.reuse()
        self.stage()
        self.assertNotEqual(self.artifacts[self.old['id']]['path'], self.old['path'])

    def test_rejects_unverified_reuse(self):
        self.reuse().write_bytes(b'changed archive')
        with self.assertRaisesRegex(SDKError, 'differs from signed current'):
            self.stage()

    def test_replaces_only_the_selected_abi(self):
        self.stage()
        staged = self.artifacts[self.old['id']]
        self.assertEqual(staged['licenses'], self.old['licenses'])
        self.assertEqual(staged['id'], self.old['id'])
        self.assertEqual(self.artifacts['legacy'], self.other)
        with sysroot_package.open_bundle(self.scratch / staged['path'], target='aarch64',
                                         max_bytes=staged['unpacked_size']) as (_, pin, _):
            self.assertEqual(pin, self.repo['sysroot']['manifest_sha256'])

    def test_same_version_different_bytes(self):
        self.package('libunwind', 'usr/pkg/llvm/lib/libunwind.so.1', b'different')
        with self.assertRaisesRegex(SDKError, 'differs.*libunwind.so.1'):
            self.stage()
        self.assertEqual(self.artifacts['current-base'], self.old)

    def test_missing_development_package(self):
        del self.paths['lang/libcxxabi-devel']
        with self.assertRaisesRegex(SDKError, 'libcxxabi-devel'):
            self.stage()

    def test_wrong_version(self):
        self.paths['lang/libunwind'] = self.paths['lang/libunwind'].rename(self.root / 'libunwind-1.tgz')
        with self.assertRaisesRegex(SDKError, 'expected matching sysroot package libunwind'):
            self.stage()

    def test_wrong_source(self):
        self.sources['os'] = '4' * 40
        with self.assertRaisesRegex(SDKError, 'differs from release sources'):
            self.stage()
