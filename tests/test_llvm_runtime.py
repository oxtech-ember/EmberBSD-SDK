# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Portable LLVM runtime stage contracts; synthetic ELF is not ABI acceptance."""

import copy
import struct
from unittest.mock import patch

from test_core import TemporaryCase, header, archive
from emberbsd_sdk import inventory, jsonio, llvm_runtime
from emberbsd_sdk.errors import SDKError
from emberbsd_sdk.verification_receipts import RunReceipts


def shared_elf(soname, *, needed=('libc.so.12',), runpath=None):
    """Real-shaped ELF dynamic metadata, without compiled machine code."""
    strings = bytearray(b'\0')
    def string(value):
        offset = len(strings); strings.extend(value.encode() + b'\0'); return offset
    tags = [(14, string(soname)), *[(1, string(name)) for name in needed]]
    if runpath is not None:
        tags.append((29, string(runpath)))
    dynamic = b''.join(struct.pack('<qQ', tag, value) for tag, value in
                       [(5, 0x1000 + 400), (10, len(strings)), *tags, (0, 0)])
    data = bytearray(header(183, 3))
    struct.pack_into('<Q', data, 32, 64)
    struct.pack_into('<HH', data, 54, 56, 2)
    size = max(512, 400 + len(strings))
    data.extend(struct.pack('<IIQQQQQQ', 1, 4, 0, 0x1000, 0, size, size, 4096))
    data.extend(struct.pack('<IIQQQQQQ', 2, 4, 256, 0x1100, 0, len(dynamic), len(dynamic), 8))
    data.extend(b'\0' * (size - len(data)))
    data[256:256 + len(dynamic)] = dynamic
    data[400:400 + len(strings)] = strings
    return bytes(data)


class LLVMRuntimeFixture(TemporaryCase):
    def setUp(self):
        super().setUp()
        self.stage = self.root / 'stage'
        self.prefix = self.stage / 'usr/pkg/llvm'
        self.builtins = 'usr/pkg/llvm/lib/clang/23/lib/netbsd/libclang_rt.builtins-aarch64.a'
        self.write('stage/' + self.builtins, archive(header(183, 1)))
        self.record = dict(format='emberbsd-llvm-runtime', version=1,
            compiler_family='clang', llvm_version='23.1.4', components=['builtins'],
            target='aarch64', triplet='aarch64--netbsd', machine_arch='aarch64', elf_machine=183,
            prefix='usr/pkg/llvm', source=dict(archive='llvm-project-23.1.4.src.tar.xz', sha512='a' * 128),
            recipe=dict(ports_revision='b' * 40, files={'pkgsrc/lang/llvm-runtimes/Makefile': 'c' * 64}),
            base=dict(os_revision='d' * 40, files={'usr/include/stdint.h': 'e' * 64}, symlinks={}),
            artifacts=dict(builtins=self.builtins), files={}, symlinks={})
        self.save()

    def save(self):
        rows = inventory.snapshot_tree(self.stage, exclude=('runtime.json',))
        self.record['files'] = {name: row['sha256'] for name, row in rows.items() if row['kind'] == 'file'}
        self.record['symlinks'] = {name: row['target'] for name, row in rows.items() if row['kind'] == 'link'}
        jsonio.write_json(self.stage / 'runtime.json', self.record, exclusive=False)

    def static_unwind(self):
        path = 'usr/pkg/llvm/lib/libunwind.a'
        self.write('stage/' + path, archive(header(183, 1)))
        self.record['components'].append('libunwind-static')
        self.record['artifacts']['libunwind'] = dict(static=path)
        self.save()

    def full(self):
        self.record['components'] = ['builtins', 'libunwind', 'libcxxabi', 'libcxx']
        self.record['artifacts']['cxx_headers'] = 'usr/pkg/llvm/include/c++/v1'
        self.write('stage/usr/pkg/llvm/include/c++/v1/vector', '// fixture\n')
        for component, name in (('libunwind', 'libunwind'), ('libcxxabi', 'libc++abi'), ('libcxx', 'libc++')):
            static, shared = 'usr/pkg/llvm/lib/' + name + '.a', 'usr/pkg/llvm/lib/' + name + '.so.1'
            self.write('stage/' + static, archive(header(183, 1)))
            self.write('stage/' + shared, shared_elf(name + '.so.1'))
            self.record['artifacts'][component] = dict(static=static, shared=shared)
            (self.prefix / ('lib/' + name + '.so')).symlink_to(name + '.so.1')
        self.save()


class LLVMRuntimeTests(LLVMRuntimeFixture):
    def test_arm_eabi5_bootstrap_checks_each_archive_member(self):
        self.record.update(target='earmv7hf', triplet='armv7--netbsdelf-eabihf',
                           machine_arch='earmv7hf', elf_machine=40)

        def object_with(attrs, flags=0x5000000):
            header = bytearray(52)
            header[:7] = b'\x7fELF\x01\x01\x01'
            struct.pack_into('<HHI', header, 16, 1, 40, 1)
            struct.pack_into('<II', header, 32, 52, flags)
            struct.pack_into('<6H', header, 40, 52, 0, 0, 40, 2, 0)
            sections = bytes(40) + struct.pack('<10I', 0, 0x70000003, 0, 0, 132, len(attrs), 0, 0, 1, 0)
            return bytes(header) + sections + attrs

        def attributes(tags):
            scope = b'\x01' + struct.pack('<I', 5 + len(tags)) + tags
            return b'A' + struct.pack('<I', 10 + len(scope)) + b'aeabi\0' + scope

        good = object_with(attributes(b'\x05cortex-a7\0\x06\x0a\x1c\x01'))
        path = self.stage / self.builtins
        for supported in (b'', b'\x1c\x01', b'\x1c\x03'):
            path.write_bytes(archive(good) + archive(object_with(attributes(supported)), 'second.o/')[8:])
            self.save()
            llvm_runtime.validate_stage(self.stage, target='earmv7hf')
        for invalid in (object_with(attributes(b'\x1c\x00')), object_with(attributes(b'\x1c\x02')),
                        object_with(attributes(b'\x1c')), object_with(attributes(b'\x1c\x01')[:-1]),
                        object_with(attributes(b''), 0x5000200), object_with(attributes(b''), 0x4000000)):
            path.write_bytes(archive(good) + archive(invalid, 'second.o/')[8:])
            self.save()
            for verify_content in (True, False):
                with self.assertRaises(SDKError):
                    llvm_runtime.validate_stage(self.stage, target='earmv7hf', content=verify_content)

    def test_riscv32_bootstrap_rejects_wrong_class_and_float_abi(self):
        self.record.update(target='riscv32', triplet='riscv32--netbsd',
                           machine_arch='riscv32', elf_machine=243)
        def rv32(flags):
            data = bytearray(52)
            data[:7] = b'\x7fELF\x01\x01\x01'
            struct.pack_into('<HHI', data, 16, 1, 243, 1)
            struct.pack_into('<I', data, 36, flags)
            struct.pack_into('<H', data, 40, 52)
            return bytes(data)
        path = self.stage / self.builtins
        path.write_bytes(archive(rv32(1)))
        self.save()
        llvm_runtime.validate_stage(self.stage, target='riscv32')
        for member in (rv32(5), rv32(3), rv32(9), header(243, 1)):
            path.write_bytes(archive(member))
            self.save()
            with self.assertRaises(SDKError):
                llvm_runtime.validate_stage(self.stage, target='riscv32')

    def test_full_runtime_pins_bootstrap_stage_and_rejects_tampering(self):
        self.static_unwind()
        bootstrap = copy.deepcopy(self.record)
        full = copy.deepcopy(bootstrap)
        names = [bootstrap['artifacts']['builtins'], bootstrap['artifacts']['libunwind']['static']]
        full['bootstrap'] = dict(manifest_sha256=inventory.sha256_file(self.stage / 'runtime.json'),
                                 files={name: bootstrap['files'][name] for name in names})
        self.assertEqual(llvm_runtime.validate_bootstrap_pair(self.stage, full, target='aarch64'), bootstrap)
        bad = copy.deepcopy(full)
        bad.pop('bootstrap')
        with self.assertRaises(SDKError):
            llvm_runtime.validate_bootstrap_pair(self.stage, bad, target='aarch64')
        bad = copy.deepcopy(full)
        bad['source']['sha512'] = '0' * 128
        with self.assertRaises(SDKError):
            llvm_runtime.validate_bootstrap_pair(self.stage, bad, target='aarch64')
        bad = copy.deepcopy(full)
        bad['bootstrap']['manifest_sha256'] = '0' * 64
        with self.assertRaises(SDKError):
            llvm_runtime.validate_bootstrap_pair(self.stage, bad, target='aarch64')
        (self.stage / names[1]).write_bytes(b'tampered')
        with self.assertRaises(SDKError):
            llvm_runtime.validate_bootstrap_pair(self.stage, full, target='aarch64')

    def test_reused_stage_is_identified_by_its_manifest_without_hashing(self):
        self.full()
        payload = {str(self.stage / name) for name in self.record['files']}
        original = inventory.sha256_file
        def refuse(path):
            if str(path) in payload:
                raise AssertionError('reused stage file hashed again: ' + str(path))
            return original(path)
        bootstrap = copy.deepcopy(self.record)
        full = copy.deepcopy(self.record)
        full['bootstrap'] = dict(manifest_sha256=inventory.sha256_file(self.stage / 'runtime.json'),
                                 files={name: self.record['files'][name] for name in (
                                     self.builtins, self.record['artifacts']['libunwind']['static'])})
        with patch.object(inventory, 'sha256_file', side_effect=refuse):
            rows = {}
            with patch.object(inventory, 'snapshot_tree', wraps=inventory.snapshot_tree) as snapshot:
                self.assertEqual(llvm_runtime.validate_stage(
                    self.stage, content=False, prefix_rows=rows), self.record)
                self.assertEqual(snapshot.call_count, 1)
            self.assertEqual(llvm_runtime.validate_bootstrap_pair(
                self.stage, full, target='aarch64', content=False)['files'], bootstrap['files'])
            known = inventory.snapshot_tree(self.prefix, machine=183, digests={
                name[len('usr/pkg/llvm/'):]: digest for name, digest in self.record['files'].items()})
        self.assertEqual(known, inventory.snapshot_tree(self.prefix, machine=183))
        self.assertEqual(rows, known)
        with self.assertRaises(AssertionError), patch.object(inventory, 'sha256_file', side_effect=refuse):
            llvm_runtime.validate_stage(self.stage)
        # Structure is still checked: a missing or extra file or a changed
        # link fails a reused stage; a full check still finds changed bytes.
        vector = self.prefix / 'include/c++/v1/vector'
        vector.write_text('// changed\n')
        llvm_runtime.validate_stage(self.stage, content=False)
        with self.assertRaisesRegex(SDKError, 'inventory changed'):
            llvm_runtime.validate_stage(self.stage)
        (self.prefix / 'extra').write_text('x')
        with self.assertRaisesRegex(SDKError, 'inventory changed'):
            llvm_runtime.validate_stage(self.stage, content=False)
        (self.prefix / 'extra').unlink()
        (self.prefix / 'lib/libc++.so').unlink()
        (self.prefix / 'lib/libc++.so').symlink_to('libc++abi.so.1')
        with self.assertRaisesRegex(SDKError, 'inventory changed'):
            llvm_runtime.validate_stage(self.stage, content=False)

    def test_shared_object_needs_its_recorded_soname_path(self):
        self.full()
        library = self.prefix / 'lib/libc++.so.1'
        library.rename(library.with_name('libc++.so.1.0'))
        self.record['artifacts']['libcxx']['shared'] = 'usr/pkg/llvm/lib/libc++.so.1.0'
        (self.prefix / 'lib/libc++.so').unlink()
        (self.prefix / 'lib/libc++.so').symlink_to('libc++.so.1.0')
        self.save()
        with self.assertRaisesRegex(SDKError, 'SONAME.*payload'):
            llvm_runtime.validate_install(self.stage, self.record)

    def test_shared_object_soname_cannot_resolve_to_another_role(self):
        self.full()
        library = self.prefix / 'lib/libc++.so.1'
        library.rename(library.with_name('libc++.so.1.0'))
        self.record['artifacts']['libcxx']['shared'] = 'usr/pkg/llvm/lib/libc++.so.1.0'
        library.symlink_to('libunwind.so.1')
        self.save()
        with self.assertRaisesRegex(SDKError, 'SONAME.*payload'):
            llvm_runtime.validate_install(self.stage, self.record)

    def test_builtins_does_not_require_a_final_sdk_or_cpp_runtime(self):
        self.assertEqual(llvm_runtime.validate_stage(self.stage, required_components=('builtins',)), self.record)
        with self.assertRaisesRegex(SDKError, 'required runtime components'):
            llvm_runtime.validate_stage(self.stage, required_components=('libcxx',))

    def test_static_unwind_bootstrap_precedes_shared_runtime(self):
        self.static_unwind()
        llvm_runtime.validate_stage(self.stage, required_components=('builtins', 'libunwind-static'))
        with self.assertRaisesRegex(SDKError, 'required runtime components'):
            llvm_runtime.validate_stage(self.stage, required_components=('libunwind',))

    def test_full_stage_and_relocation(self):
        self.full()
        llvm_runtime.validate_stage(self.stage, target='aarch64', required_components=('builtins', 'libcxx', 'libcxxabi', 'libunwind'))
        relocated = self.root / 'relocated'
        self.stage.rename(relocated)
        self.assertEqual(llvm_runtime.validate_stage(relocated, required_components=('libunwind-static',)), self.record)

    def test_artifact_mutation_is_not_accepted(self):
        (self.stage / self.builtins).write_bytes(archive(header(62, 1)))
        with self.assertRaises(SDKError):
            llvm_runtime.validate_stage(self.stage)

    def test_matching_inventory_cannot_hide_the_wrong_machine(self):
        (self.stage / self.builtins).write_bytes(archive(header(62, 1)))
        self.save()
        with self.assertRaises(SDKError):
            llvm_runtime.validate_stage(self.stage)

    def test_unlisted_payload_and_external_link_are_rejected(self):
        extra = self.write('stage/usr/pkg/llvm/lib/unrecorded', 'unexpected')
        with self.assertRaisesRegex(SDKError, 'inventory'):
            llvm_runtime.validate_stage(self.stage)
        extra.unlink()
        (self.prefix / 'outside').symlink_to(self.root)
        with self.assertRaises(SDKError):
            llvm_runtime.validate_stage(self.stage)

    def test_installed_runtime_allows_only_extra_regular_resource_headers(self):
        self.full()
        include = self.prefix / 'lib/clang/23/include'
        include.mkdir(parents=True)
        header = include / 'stddef.h'
        header.write_text('compiler resource header\n')
        self.assertEqual(llvm_runtime.validate_install(self.stage, self.record), self.record)
        with self.assertRaisesRegex(SDKError, 'inventory'):
            llvm_runtime.validate_stage(self.stage)
        extra = self.write('stage/usr/pkg/llvm/lib/other', 'unexpected')
        with self.assertRaisesRegex(SDKError, 'inventory'):
            llvm_runtime.validate_install(self.stage, self.record)
        extra.unlink()
        sibling = self.write('stage/usr/pkg/llvm/lib/clang/23/include-other/extra.h', 'unexpected')
        with self.assertRaisesRegex(SDKError, 'inventory'):
            llvm_runtime.validate_install(self.stage, self.record)
        sibling.unlink()
        link = include / 'alias.h'
        link.symlink_to('stddef.h')
        with self.assertRaisesRegex(SDKError, 'inventory'):
            llvm_runtime.validate_install(self.stage, self.record)
        link.unlink()
        link.symlink_to(self.root)
        with self.assertRaises(SDKError):
            llvm_runtime.validate_install(self.stage, self.record)

    def test_installed_runtime_recorded_files_and_links_remain_immutable(self):
        self.full()
        declared = self.prefix / 'include/c++/v1/vector'
        original = declared.read_bytes()
        declared.write_bytes(original + b'changed')
        with self.assertRaisesRegex(SDKError, 'inventory'):
            llvm_runtime.validate_install(self.stage, self.record)
        declared.unlink()
        with self.assertRaisesRegex(SDKError, 'inventory'):
            llvm_runtime.validate_install(self.stage, self.record)
        declared.write_bytes(original)
        link = self.prefix / 'lib/libc++.so'
        link.unlink()
        with self.assertRaisesRegex(SDKError, 'inventory'):
            llvm_runtime.validate_install(self.stage, self.record)
        link.symlink_to('libunwind.so.1')
        with self.assertRaisesRegex(SDKError, 'inventory'):
            llvm_runtime.validate_install(self.stage, self.record)

    def test_portable_identity_rejects_mixed_or_unsafe_inputs(self):
        for field, value in (('compiler_family', 'gcc'), ('triplet', 'x86_64--netbsd'),
                             ('elf_machine', 62), ('prefix', '../outside'),
                             ('components', ['builtins', 'libcxx'])):
            bad = copy.deepcopy(self.record); bad[field] = value
            with self.subTest(field=field), self.assertRaises(SDKError):
                llvm_runtime.validate_identity(bad)
        bad = copy.deepcopy(self.record); bad['source']['archive'] = '/private/input.tar.xz'
        with self.assertRaises(SDKError):
            llvm_runtime.validate_identity(bad)

    def test_optional_base_check_uses_actual_inputs_without_sdk_manifest(self):
        base = self.root / 'base'
        file = self.write('base/usr/include/stdint.h', '// actual header\n')
        self.record['base']['files'] = {'usr/include/stdint.h': inventory.sha256_file(file)}
        self.save()
        llvm_runtime.validate_stage(self.stage, base=base)
        self.write('base/usr/lib/libc.so.12', shared_elf('libc.so.12', needed=()))
        llvm_runtime.validate_stage(self.stage, base=base)
        file.write_text('// changed\n')
        with self.assertRaisesRegex(SDKError, 'base inputs'):
            llvm_runtime.validate_stage(self.stage, base=base)

    def test_base_input_cannot_escape_to_a_sibling_with_a_common_prefix(self):
        header = self.write('base-other/usr/include/stdint.h', 'same')
        base = self.root / 'base'
        base.mkdir()
        (base / 'usr').symlink_to(header.parents[1])
        self.record['base']['files'] = {'usr/include/stdint.h': inventory.sha256_file(header)}
        self.save()
        with self.assertRaisesRegex(SDKError, 'base inputs'):
            llvm_runtime.validate_stage(self.stage, base=base)

    def test_runtime_input_hash_is_shared_only_for_the_same_file(self):
        path = self.write('base/usr/include/stdint.h', 'first')
        self.record['base']['files'] = {'usr/include/stdint.h': inventory.sha256_file(path)}
        self.save()
        receipts = RunReceipts()
        def check():
            llvm_runtime.validate_stage(self.stage, base=self.root / 'base', content=False,
                                        receipts=receipts)
        with patch.object(inventory, 'sha256_file', wraps=inventory.sha256_file) as digest:
            check()
            check()
            digest.assert_called_once_with(str(path))
            path.write_text('other')
            with self.assertRaisesRegex(SDKError, 'base inputs'):
                check()
            self.assertEqual(digest.call_count, 2)

    def test_portable_inventory_cannot_have_a_file_as_ancestor(self):
        self.record['files']['usr/pkg/llvm/lib'] = 'f' * 64
        with self.assertRaisesRegex(SDKError, 'non-directory ancestor'):
            llvm_runtime.validate_identity(self.record)

    def test_empty_archive_is_not_a_builtins_provider(self):
        (self.stage / self.builtins).write_bytes(b'!<arch>\n')
        self.save()
        with self.assertRaisesRegex(SDKError, 'empty LLVM runtime archive'):
            llvm_runtime.validate_stage(self.stage)

    def test_shared_runtime_roles_reject_gcc_and_foreign_search_paths(self):
        self.full()
        path = self.stage / self.record['artifacts']['libcxx']['shared']
        for data in (shared_elf('libstdc++.so.7'),
                     shared_elf('libc++.so.1', needed=('libgcc_s.so.1',)),
                     shared_elf('libc++.so.1', runpath='/unrelated/runtime/lib')):
            path.write_bytes(data); self.save()
            with self.assertRaises(SDKError):
                llvm_runtime.validate_stage(self.stage)

    def test_recipe_checks_use_explicit_revision_without_git_discovery(self):
        source = self.write('ports/pkgsrc/lang/llvm-runtimes/Makefile', '# recipe\n')
        self.record['recipe']['files'] = {'pkgsrc/lang/llvm-runtimes/Makefile': inventory.sha256_file(source)}
        self.save()
        with patch('emberbsd_sdk.process.capture', side_effect=AssertionError('unexpected tool discovery')):
            llvm_runtime.validate_stage(self.stage, ports=self.root / 'ports', ports_revision='b' * 40)
        with self.assertRaisesRegex(SDKError, 'explicit Ports revision'):
            llvm_runtime.validate_stage(self.stage, ports=self.root / 'ports')
        with self.assertRaisesRegex(SDKError, 'Ports revision changed'):
            llvm_runtime.validate_stage(self.stage, ports_revision='f' * 40)

    def test_consumed_bootstrap_identity_has_no_local_path(self):
        self.full()
        self.record['bootstrap'] = dict(manifest_sha256='f' * 64,
            files={self.builtins: self.record['files'][self.builtins]})
        self.save()
        llvm_runtime.validate_stage(self.stage)
        for value in ({'manifest_sha256': 'not-a-digest', 'files': self.record['bootstrap']['files']},
                      {'manifest_sha256': 'f' * 64, 'files': {'/private/stage/builtins.a': 'a' * 64}}):
            self.record['bootstrap'] = value
            with self.assertRaises(SDKError):
                llvm_runtime.validate_identity(self.record)
