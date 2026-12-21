# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Test development roots and the input checks shared by LLVM phases."""

import os
import shutil
from types import SimpleNamespace
from unittest.mock import Mock

from test_core import TemporaryCase
from emberbsd_sdk import distribution
from emberbsd_sdk.errors import SDKError
from emberbsd_sdk.jsonio import write_json
from emberbsd_sdk.os_release_builder import OSReleaseBuilder
from emberbsd_sdk.verification_receipts import RunReceipts


class DistributionTest(TemporaryCase):
    def setUp(self):
        super().setUp()
        self.output = self.root / 'stage'
        root = self.output / 'dest'
        (root / 'bin').mkdir(parents=True)
        (root / 'etc/mtree').mkdir(parents=True)
        (root / 'METALOG').write_text('ordinary\n')
        (root / 'lib').mkdir()
        (root / 'lib/libc.so').write_bytes(b'old')
        os.link(root / 'lib/libc.so', root / 'lib/alias')
        (root / 'bin/test').write_bytes(b'program')
        (root / 'bin/test').chmod(0o555)
        os.link(root / 'bin/test', root / 'bin/[')
        (root / 'bin/link').symlink_to('test')
        (root / 'etc/mtree/set.base').write_text('old list')
        (root / 'SETS.flist').write_text('ordinary list')
        self.builder = SimpleNamespace(
            paths={'destination': str(self.output), 'os': '/src'}, RECEIPT='receipt',
            sources={'os': {'commit': 'current'}}, git=Mock(return_value='M\tbin/test/test.c'),
            reuse_signature=OSReleaseBuilder.__new__(OSReleaseBuilder).reuse_signature,
            signature={'flags': ['BUILDINFO=current', 'MKX11=no'], 'target': 'aarch64',
                       'python': {'sha256': 'same', 'modules': {'source_commit': 'b'}}})
        write_json(self.output / 'receipt', dict(
            qualification='built-and-inspected', sources={'os': {'commit': 'previous'}},
            signature={'flags': ['BUILDINFO=previous', 'MKX11=no'], 'target': 'aarch64',
                       'python': {'sha256': 'same', 'modules': {'source_commit': 'a'}}}))
        distribution.remember(self.builder)
        (root / 'METALOG').write_text('runtime')
        (root / 'etc/mtree/set.base').write_text('runtime list')
        (root / 'SETS.flist').write_text('runtime files')
        (root / 'bin/runtime').write_text('runtime')
        self.previous = self.output.with_suffix('.previous')
        self.output.rename(self.previous)
        (root / 'lib').mkdir(parents=True)
        (root / 'lib/libc.so').write_bytes(b'new')
        (root / 'METALOG').write_text('fresh libs\n')

    def test_copy_installation_without_overlay_or_writable_alias(self):
        self.assertTrue(distribution.restore(self.builder))
        root = self.output / 'dest'
        self.assertEqual((root / 'METALOG').read_text(), 'ordinary\nfresh libs\n')
        self.assertEqual((root / 'lib/libc.so').read_bytes(), b'new')
        self.assertTrue((root / 'lib/libc.so').samefile(root / 'lib/alias'))
        self.assertFalse((root / 'bin/runtime').exists())
        self.assertFalse((root / 'etc/mtree/set.base').exists())
        self.assertFalse((root / 'SETS.flist').exists())
        self.assertIn('modules', self.builder.signature['python'])
        self.assertTrue((root / 'bin/test').samefile(root / 'bin/['))
        self.assertFalse((root / 'bin/test').samefile(self.previous / 'dest/bin/test'))
        self.assertEqual((root / 'bin/test').stat().st_mode & 0o777, 0o555)
        self.assertEqual(os.readlink(root / 'bin/link'), 'test')

    def completed(self, shared=False, tools=False):
        # A completed stage has both the original installation receipt and
        # the final overlay. The next kernel starts with an empty destination.
        shutil.rmtree(self.output)
        self.output.mkdir()
        b = self.builder
        if tools:
            self.tools = self.root / 'tools'
            (self.tools / 'bin').mkdir(parents=True)
            (self.tools / 'bin/nbconfig').write_bytes(b'tool')
            b.paths['tools'] = str(self.tools)
            b.CONTEXT = 'context'
            b.contexts = {'tools': {}}
        b.MARKER = 'incomplete'
        b.options = {'target': 'aarch64'}
        b.flags = ['MKKMOD=no', 'MKRUMP=no']
        b.signature['distribution_after_libs'] = True
        b.dispatch = Mock()
        b.runtime_command = ['verify']
        b.release_commands = [['tools', 'kernel=EMBER64'], ['libs'], ['distribution'], ['sets']]
        b.git.return_value = 'M\tsys/dev/bus/device.c'
        obj = self.root / 'obj'
        b.paths.update(objects=str(obj), destination=str(self.previous))
        (obj / 'lib/libc').mkdir(parents=True)
        (obj / 'lib/libc/.depend').write_text(
            'device.o: /src/sys/dev/bus/device.c\n' if shared else 'test.o: /src/lib/test.c\n')
        (obj / 'kernels/EMBER64').mkdir(parents=True)
        (obj / 'kernels/EMBER64/device.d').write_text('device.o: /src/sys/dev/bus/device.c\n')
        (self.previous / 'llvm-sets').mkdir()
        (self.previous / 'build-success').write_text('previous\n')
        self.sets = self.previous / 'release/evbarm-aarch64/binary/sets'
        self.sets.mkdir(parents=True)
        (self.sets / 'BUILDID').write_text('previous\n')
        (self.sets / 'base.tar.xz').write_bytes(b'archive')
        old_link = self.root / 'retired-archive'
        os.link(self.sets / 'base.tar.xz', old_link)
        self.hashes = {'release/evbarm-aarch64/binary/sets/base.tar.xz': 'a' * 64}
        b.receipt = dict(qualification='built-and-inspected', sources={'os': {'commit': 'previous'}},
                         signature=b.signature, outputs=self.hashes)
        distribution.record(b, 'key', self.hashes)
        old_link.unlink()
        write_json(self.previous / b.RECEIPT, b.receipt, exclusive=False)
        b.receipt = {}
        b.paths['destination'] = str(self.output)
        return b

    def test_driver_build_executes_only_kernel_and_updates_identity(self):
        b = self.completed()
        ino = (self.sets / 'base.tar.xz').stat().st_ino
        self.assertTrue(distribution.reuse(b, 'key'))
        b.dispatch.assert_called_once_with(['tools', 'kernel=EMBER64'])
        current = self.output / self.sets.relative_to(self.previous)
        self.assertEqual((current / 'BUILDID').read_text(), 'current\n')
        self.assertEqual((current / 'base.tar.xz').stat().st_ino, ino)
        self.assertEqual(b.receipt['reused_distribution']['source_commit'], 'previous')
        distribution.record(b, 'key', self.hashes)
        with self.assertRaisesRegex(SDKError, 'archives changed'):
            distribution.record(b, 'key', {})
        distribution.rollback(self.previous, self.output)
        self.assertEqual((self.sets / 'BUILDID').read_text(), 'previous\n')
        self.assertEqual((self.sets / 'base.tar.xz').stat().st_ino, ino)
        shutil.rmtree(self.output)
        self.output.mkdir()
        self.assertTrue(distribution.reuse(b, 'key'))

    def test_intact_tools_skip_install_but_keep_the_kernel_command(self):
        b = self.completed(tools=True)
        (self.tools / b.CONTEXT).write_text('current')
        self.assertTrue(distribution.reuse(b, 'key'))
        b.dispatch.assert_called_once_with(['kernel=EMBER64'])
        self.assertEqual(b.receipt['plan'], [['verify'], ['kernel=EMBER64']])
        self.assertEqual(b.receipt['reused_distribution']['tools'], distribution._tools(b))

    def test_tool_link_to_rotated_destination_keeps_its_identity(self):
        b = self.completed(tools=True)
        # os.walk classifies this link as a file while its target is absent.
        (self.tools / 'file').write_text('tool metadata')
        link = self.tools / 'sysroot'
        link.symlink_to(self.output)
        before = distribution._tools(b)
        self.output.rename(self.root / 'rotated')
        self.assertEqual(distribution._tools(b), before)
        link.unlink()
        link.symlink_to(self.root / 'rotated')
        self.assertNotEqual(distribution._tools(b), before)

    def test_changed_tool_rebuilds_tools_without_reinstalling_userland(self):
        b = self.completed(tools=True)
        (self.tools / 'bin/nbconfig').write_bytes(b'edit')
        self.assertTrue(distribution.reuse(b, 'key'))
        b.dispatch.assert_called_once_with(['tools', 'kernel=EMBER64'])
        self.assertNotIn('tools', b.receipt['reused_distribution'])
        distribution.record(b, 'key', self.hashes)
        self.assertEqual(b.receipt['distribution_inputs']['tools'], distribution._tools(b))

    def test_missing_tool_context_requires_tools(self):
        b = self.completed(tools=True)
        b.contexts['tools'] = None
        self.assertTrue(distribution.reuse(b, 'key'))
        b.dispatch.assert_called_once_with(['tools', 'kernel=EMBER64'])

    def test_recover_interrupted_directory_transfer(self):
        self.completed()
        (self.sets / 'BUILDID').rename(self.previous / distribution.HANDOFF)
        (self.previous / 'dest').rename(self.output / 'dest')
        distribution.rollback(self.previous, self.output)
        self.assertTrue((self.previous / 'dest/bin/test').is_file())
        self.assertEqual((self.sets / 'BUILDID').read_text(), 'previous\n')

    def test_shared_driver_source_and_missing_evidence_require_install(self):
        b = self.completed(shared=True)
        self.assertFalse(distribution.reuse(b, 'key'))
        b.git.return_value = 'M\tsys/arch/arm/other/device.c'
        self.assertFalse(distribution.reuse(b, 'key'))
        b.dispatch.assert_not_called()

    def test_changed_inputs_and_damage_require_install(self):
        b = self.completed()
        self.assertFalse(distribution.reuse(b, 'new key'))
        for change in ('M\tbin/test/test.c', 'M\tsys/dev/bus/device.h', 'A\tsys/dev/bus/device.c',
                       'M\tsys/dev/bus/device.c\nM\tetc/Makefile'):
            b.git.return_value = change
            self.assertFalse(distribution.reuse(b, 'key'))
        b.git.return_value = 'M\tsys/dev/bus/device.c'
        b.flags.append('MKRUMP=yes')
        self.assertFalse(distribution.reuse(b, 'key'))
        b.flags.pop()
        (self.previous / 'dest/bin/runtime').write_bytes(b'damaged')
        self.assertFalse(distribution.reuse(b, 'key'))
        b.dispatch.assert_not_called()

    def test_replaced_archive_requires_install(self):
        b = self.completed()
        (self.sets / 'base.tar.xz').write_bytes(b'broken')
        self.assertFalse(distribution.reuse(b, 'key'))
        b.dispatch.assert_not_called()

    def test_driver_update_with_test_sources_and_documentation(self):
        self.builder.git.return_value = '\n'.join((
            'M\tsys/dev/example/driver.c',
            'M\tsys/dev/example/tests/driver.inc',
            'M\tsys/dev/example/tests/driver.py',
            'M\tsys/dev/example/docs/driver.md'))
        self.assertTrue(distribution.restore(self.builder))

    def test_change_that_can_remove_an_output_starts_fresh(self):
        for delta in ('D\tbin/test/test.c', 'M\tbin/test/Makefile', 'A\tusr.bin/new.c',
                      'M\tsys/dev/example/tests/Makefile', 'M\tdistrib/sets/generate.py'):
            self.builder.git.return_value = delta
            self.assertFalse(distribution.restore(self.builder))
        self.assertFalse((self.output / 'dest/bin').exists())

    def test_different_context_or_changed_backup_starts_fresh(self):
        self.builder.signature['target'] = 'earmv7hf'
        self.assertFalse(distribution.restore(self.builder))
        self.builder.signature['target'] = 'aarch64'
        (self.previous / 'dest/bin/test').unlink()
        (self.previous / 'dest/bin/test').symlink_to('/tmp')
        self.assertFalse(distribution.restore(self.builder))
        self.assertFalse((self.output / 'dest/bin').exists())

    def test_new_foundation_link_cannot_redirect_the_copy(self):
        outside = self.output / 'elsewhere'
        outside.mkdir()
        (self.output / 'dest/bin').symlink_to(outside)
        self.assertFalse(distribution.restore(self.builder))
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual((self.output / 'dest/METALOG').read_text(), 'fresh libs\n')

    def test_recipe_verification_depends_on_receipts_and_source_revisions(self):
        path = self.output / 'manifest'
        path.write_text('v1')
        verifier = Mock(return_value=True)

        def query(revision):
            receipts = RunReceipts()
            receipts.profile_cache = self.output / 'cache'
            return receipts.query('current-sources', revision, [str(path)], verifier)

        self.assertTrue(query('one'))
        self.assertTrue(query('one'))
        verifier.assert_called_once()
        self.assertTrue(query('two'))
        path.write_text('v2')
        self.assertTrue(query('two'))
        self.assertEqual(verifier.call_count, 3)
        verifier.side_effect = ValueError
        for _ in range(2):
            with self.assertRaises(ValueError):
                query('failed')
        self.assertEqual(verifier.call_count, 5)

    def test_export_hit_still_checks_the_locked_receipt(self):
        from unittest.mock import patch
        from emberbsd_sdk import workspace
        receipt = {'identity': {'package': 'first'}}
        selector = Mock()
        selector.read_shared_export.return_value = receipt
        selector.export_identity.return_value = dict(receipt['identity'])
        selector.equivalent_export_inputs.side_effect = lambda a, b: a == b
        selector.open_stage_lock.side_effect = lambda *a: os.open(os.devnull, os.O_RDONLY)
        tools = [self.output / name for name in ('git', 'patch')]
        for tool in tools:
            tool.write_text('tool')

        def check():
            receipts = RunReceipts()
            receipts.profile_cache = self.output / 'cache'
            sources = {name: {'commit': 'current'} for name in ('sdk', 'ports')}
            with patch.object(workspace, '_export_identity', return_value=selector):
                fd, tree = workspace.hold_shared_pkgsrc_export(
                    self.output, self.output, self.output, *map(str, tools),
                    verification=receipts, sources=sources)
                os.close(fd)
                return tree

        self.assertEqual(check(), str(self.output / 'pkgsrc'))
        self.assertEqual(check(), str(self.output / 'pkgsrc'))
        receipt['identity']['package'] = 'second'
        from emberbsd_sdk.errors import SDKError
        with self.assertRaisesRegex(SDKError, 'different inputs'):
            check()
        self.assertEqual(selector.read_shared_export.call_count, 3)
        selector.export_identity.assert_called_once()
