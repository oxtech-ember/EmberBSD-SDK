# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""The LLVM stage key follows the OS files the stage build read."""

import json
import os
from pathlib import Path
from unittest.mock import Mock, patch

from test_core import TemporaryCase
from test_builder import write, git, commit
from emberbsd_sdk import llvm_stage_inputs as inputs, prepared_sources
from emberbsd_sdk.errors import SDKError
from emberbsd_sdk.llvm_sysroot import LLVMCoordinator
from emberbsd_sdk.sysroot_builder import SysrootBuilder
from emberbsd_sdk.verification_receipts import RunReceipts

M4 = b'#!/bin/sh\n# fixture m4 program\n'
CONFIG = b'#!/bin/sh\n# fixture config program\n'


class StageInputTests(TemporaryCase):
    def setUp(self):
        super().setUp()
        self.os = self.root / 'os'
        files = {
            'build.sh': '#!/bin/sh\n', 'Makefile': 'all:\n', 'share/mk/bsd.own.mk': 'MK=1\n',
            'tools/m4/Makefile': 'HOSTPROG=m4\n', 'tools/config/Makefile': 'HOSTPROG=config\n',
            'tools/make/Makefile': 'HOSTPROG=bmake\n',
            'usr.bin/m4/main.c': 'int m4;\n', 'usr.bin/config/main.c': 'int config;\n',
            'usr.bin/config/Makefile': 'PROG=config\n',
            'lib/libc/Makefile': 'LIB=c\n', 'lib/libc/gen/a.c': 'int a;\n',
            'lib/libc/gen/gen.awk': '{ print }\n', 'common/lib/libc/rule.awk': '{ print }\n',
            'include/stdio.h': '/* stdio */\n', 'sys/sys/types.h': '/* types */\n',
            'sys/arch/evbarm/conf/GENERIC': 'options X\n',
        }
        for name, text in files.items():
            write(self.os / name, text)
        git(self.os, 'init', '-q')
        commit(self.os)
        self.objects = self.root / 'obj'
        self.tools = self.root / 'tooldir'
        root = str(self.os)
        write(self.objects / 'lib/libc/gen/a.o', 'object')
        write(self.objects / 'lib/libc/gen/a.d',
              f'a.o: {root}/lib/libc/gen/a.c \\\n {root}/include/stdio.h\n')
        write(self.objects / 'tools/m4/m4', M4, 0o755)
        write(self.objects / 'tools/m4/main.d', f'main.o: {root}/tools/m4/../../usr.bin/m4/main.c\n')
        write(self.objects / 'tools/config/config', CONFIG, 0o755)
        write(self.objects / 'tools/config/main.d', f'main.o: {root}/usr.bin/config/main.c\n')
        write(self.objects / 'tools/make/bmake', 'bmake', 0o755)
        write(self.tools / 'bin/nbm4', M4, 0o755)
        write(self.tools / 'bin/nbconfig', CONFIG, 0o755)
        write(self.tools / 'bin/nbmake-evbarm', '#!/bin/sh\nexec bmake "$@"\n', 0o755)
        bin_ = f'{self.tools}/bin'
        self.log_lines = [
            f'===> Updated makewrapper: {bin_}/nbmake-evbarm',
            # The stage builds every host tool, config(1) included, but runs only m4.
            f'cc -c {root}/usr.bin/config/main.c',
            f'--- {bin_}/nbconfig ---',
            f'#   install  {bin_}/nbconfig',
            f'{bin_}/nbm4 -D X {root}/common/lib/libc/rule.awk > out',
        ]
        self.destination = self.root / 'stage'
        self.write_log()

    def write_log(self):
        for phase in inputs.PHASES:
            write(self.destination / phase / '.prebuild-sdk-build.log', '\n'.join(self.log_lines) + '\n')

    def receipts(self):
        commit_id = git(self.os, 'rev-parse', 'HEAD')
        result = {}
        for phase in inputs.PHASES:
            result[phase] = dict(
                format='emberbsd-llvm-os-stage', phase=phase, qualification='built-and-inspected',
                paths=dict(os=str(self.os), objects=str(self.objects), tools=str(self.tools),
                           destination=str(self.destination / phase)),
                sources=dict(os=dict(commit=commit_id)),
                signature=dict(llvm_source=dict(tree='1' * 64), compiler=dict(version='23.1.4')))
        return result

    def record(self):
        return inputs.make_record(self.receipts(), git, 'aarch64')

    def digest(self, record):
        rows = inputs.tree_rows(git, str(self.os), git(self.os, 'rev-parse', 'HEAD'))
        return inputs.inputs_digest(rows, record['directories'])

    def change(self, name, text='/* changed */\n'):
        write(self.os / name, text)
        commit(self.os)

    def test_record_lists_used_directories_and_only_run_tools(self):
        record = self.record()
        directories = set(record['directories'])
        self.assertIn('lib/libc/gen', directories)
        self.assertIn('include', directories)
        self.assertIn('usr.bin/m4', directories)
        self.assertIn('tools/m4', directories)
        self.assertIn('common/lib/libc', directories)
        self.assertNotIn('usr.bin/config', directories)
        self.assertNotIn('tools/config', directories)
        self.assertEqual(record['phases']['base']['invoked'], ['nbm4'])
        self.assertEqual(record['phases']['base']['unmatched'], [])
        self.assertEqual(record['phases']['base']['tools'], ['tools/m4', 'tools/make'])
        self.assertEqual(inputs.read_record(self.write_record(record)), record)

    def write_record(self, record):
        path = self.root / 'inputs.json'
        inputs.write_record(str(path), record)
        return str(path)

    def test_clang_includes_follow_real_targets_and_reject_partial_traces(self):
        root = self.root / 'headers'
        trace = self.root / 'includes'
        original = root / 'usr/include/arm/register.h'
        alias = root / 'usr/include/machine'
        write(original, '/* header */')
        alias.symlink_to('arm')
        self.assertEqual(inputs.traced_headers(trace, root), [])
        write(trace, f'{alias}/register.h\n{original}\n{self.root}/llvm/project.h\n')
        self.assertEqual(inputs.traced_headers(trace, root),
                         ['usr/include/arm/register.h', 'usr/include/machine/register.h'])
        write(trace, f'{original}\n{alias}/register.h')
        self.assertEqual(inputs.traced_headers(trace, root), [])
        write(trace, f'{original}\n{alias}/missing.h\n')
        self.assertEqual(inputs.traced_headers(trace, root), [])

    def test_link_header_delta_needs_two_traces_and_os_dependencies(self):
        for name in ('first', 'second', 'direct', 'unused'):
            write(self.os / f'sys/sys/{name}.h', '/* base */')
        for name in ('first', 'unused', 'private', 'alias', 'partial'):
            write(self.os / f'sys/netinet6/{name}.h', '/* base */')
        commit(self.os)
        write(self.objects / 'lib/libc/gen/test.d', f'obj.o: {self.os}/sys/sys/direct.h\n')
        receipts = self.receipts()
        for phase, goal in (('headers', 'bootstrap-llvm-headers'), ('base', 'bootstrap-llvm')):
            receipts[phase].update(plan=[[goal]], outputs={})
        for receipt in receipts.values():
            for name in ('first', 'unused', 'alias'):
                receipt['outputs']['usr/include/netinet6/' + name + '.h'] = dict(
                    kind='symlink' if name == 'alias' else 'file', sha256='1' * 64)
        receipts['headers']['outputs']['usr/include/netinet6/partial.h'] = dict(kind='file')
        def record():
            return inputs.make_record(receipts, git, 'aarch64', link_base=True, runtime_root=self.root)
        write(self.root / 'bootstrap-work/clang-headers.json', '["usr/include/sys/first.h"]')
        self.assertEqual(record()['unread_files'], [])
        write(self.root / 'full-work/clang-headers.json', '["usr/include/sys/second.h"]')
        evidence = record()
        self.assertEqual(inputs.read_record(self.write_record(evidence)), evidence)
        self.assertIn('sys/netinet6/unused.h', evidence['unread_files'])
        for name in ('first', 'private', 'partial', 'alias'):
            self.assertNotIn(f'sys/netinet6/{name}.h', evidence['unread_files'])
        self.assertIn('sys/sys/unused.h', evidence['unread_files'])
        for name in ('first', 'second', 'direct'):
            self.assertNotIn(f'sys/sys/{name}.h', evidence['unread_files'])
        def changed():
            return inputs.selected_inputs_changed(git, str(self.os), evidence['os_commit'],
                git(self.os, 'rev-parse', 'HEAD'), evidence['directories'], link_base=True,
                unread_files=evidence['unread_files'])
        self.change('sys/netinet6/unused.h')
        self.assertFalse(changed())
        self.change('sys/sys/unused.h')
        self.assertFalse(changed())
        (self.os / 'sys/sys/unused.h').unlink()
        commit(self.os)
        self.assertTrue(changed())
        self.change('sys/sys/unused.h', '/* base */')
        self.change('sys/sys/second.h')
        self.assertTrue(changed())

    def test_installed_headers_only_select_borrowed_kernel_sources(self):
        for directory in ('net', 'built', 'unknown'):
            write(self.os / f'sys/{directory}/api.h', '/* header */')
            write(self.os / f'sys/{directory}/unused.c', 'int unused;')
        write(self.os / 'sys/net/shared.c', 'int shared;')
        write(self.os / 'sys/net/logged.c', 'int logged;')
        commit(self.os)
        write(self.objects / 'sys/built/local.o', 'object')
        write(self.objects / 'lib/libc/gen/net.d',
              f'net.o: {self.os}/sys/net/api.h {self.os}/sys/net/shared.c\n')
        self.log_lines.append(f'cc -c {self.os}/sys/net/logged.c')
        self.write_log()
        receipts = self.receipts()
        for phase, goal in (('headers', 'bootstrap-llvm-headers'), ('base', 'bootstrap-llvm')):
            receipts[phase].update(plan=[[goal]], outputs={
                'usr/include/net/api.h': dict(kind='file', sha256='1' * 64),
                'usr/include/built/api.h': dict(kind='file', sha256='2' * 64)})
        for phase in ('bootstrap', 'full'):
            write(self.root / (phase + '-work/clang-headers.json'), '["usr/include/net/api.h"]')
        record = inputs.make_record(receipts, git, 'aarch64', link_base=True, runtime_root=self.root)
        self.assertEqual(inputs.read_record(self.write_record(record)), record)
        self.assertIn('sys/net/unused.c', record['unread_files'])
        for name in ('net/shared.c', 'net/logged.c', 'net/api.h', 'built/unused.c', 'unknown/unused.c'):
            self.assertNotIn('sys/' + name, record['unread_files'])

    def test_profile_phases_grow_after_a_competing_build_finishes(self):
        from emberbsd_sdk import jobserver
        coordinator = LLVMCoordinator(dict(sdk=str(self.root), target='aarch64',
            **{'runtime-work': str(self.root / 'runtime')}), SysrootBuilder)
        coordinator.link_base = True
        options = {'jobs': 10}
        with jobserver.serve(self.root / 'parent', 10) as flags, patch.dict(os.environ, MAKEFLAGS=flags):
            with jobserver.slots(flags, 9):
                with coordinator.phase_jobs(options):
                    self.assertEqual(options['jobs'], 2)
            with coordinator.phase_jobs(options):
                self.assertEqual(options['jobs'], 10)
            with jobserver.slots(flags, 10) as available:
                self.assertEqual(available, 10)

    def test_stage_hint_avoids_directory_walk_and_is_only_a_hint(self):
        coordinator = LLVMCoordinator({'sdk': str(self.root), 'target': 'aarch64',
            'runtime-work': str(self.root / 'runtime')}, SysrootBuilder)
        stage = self.root / 'stages' / ('os-' + 'f' * 20)
        stage.mkdir(parents=True)
        coordinator.stage_root = str(stage)
        coordinator.remember_stage()
        coordinator.stage_root = str(stage.parent)
        with patch('os.listdir', side_effect=AssertionError('unexpected directory scan')):
            self.assertEqual(next(coordinator.stage_candidates()), stage.name)
        (stage.parent / '.last-stage').write_text('"../other"')
        self.assertNotIn('../other', coordinator.stage_candidates())
        self.assertIn(stage.name, coordinator.stage_candidates())

    def test_matching_stage_reuses_only_proven_unread_sys_sys_headers(self):
        for name in ('used', 'unused'):
            write(self.os / f'sys/sys/{name}.h', '/* base */\n')
        commit(self.os)
        write(self.os / 'sys/kern/borrowed.c', 'int used;')
        write(self.os / 'sys/kern/other.c', 'int unused;')
        commit(self.os)
        base = git(self.os, 'rev-parse', 'HEAD')
        write(self.objects / 'lib/libc/gen/borrowed.d', f'borrowed.o: {self.os}/sys/kern/borrowed.c\n')
        write(self.objects / 'lib/libc/gen/sys.d',
              f'obj.o: {self.os}/sys/sys/used.h\n')
        receipts = self.receipts()
        for phase, goal in (('headers', 'bootstrap-llvm-headers'), ('base', 'bootstrap-llvm')):
            receipts[phase].update(plan=[[goal]], outputs={})
        write(self.root / 'bootstrap-work/clang-headers.json',
              '["usr/include/sys/types.h"]')
        write(self.root / 'full-work/clang-headers.json',
              '["usr/include/sys/types.h"]')
        record = inputs.make_record(receipts, git, 'aarch64', link_base=True,
                                    runtime_root=str(self.root))
        self.assertIn('sys/sys/unused.h', record['unread_files'])
        self.assertNotIn('sys/sys/used.h', record['unread_files'])

        stages = self.root / 'matching-stages'
        write(stages / 'os-recorded' / inputs.RECORD, json.dumps(record))
        write(stages / 'os-recorded' / 'headers' / SysrootBuilder.RECEIPT, json.dumps(receipts['headers']))

        class LinkBaseBuilder(SysrootBuilder):
            LLVM_LINK_BASE = True

        coordinator = LLVMCoordinator({'sdk': str(self.root),
                                       'runtime-work': str(self.root / 'runtime'),
                                       'target': 'aarch64'}, LinkBaseBuilder)
        coordinator.stage_root = str(stages)
        selected = type('Selected', (), {
            'sources': {'os': {'path': str(self.os), 'commit': base}},
            'llvm_source_record': receipts['base']['signature']['llvm_source'],
            'compiler_record': receipts['base']['signature']['compiler'],
            'libedit_record': None, 'paths': {'libedit-source': None},
        })()
        selected.git = git
        selected.RECEIPT = SysrootBuilder.RECEIPT
        selected.compatible_stage = Mock(return_value=False)
        self.assertIsNone(coordinator.matching_stage(selected))
        selected.compatible_stage.assert_called_once_with(
            saved=receipts['headers'], inputs=record,
            traversals=prepared_sources.TOOLS_TRAVERSALS + prepared_sources.LLVM_LINK_TRAVERSALS)
        selected.compatible_stage.return_value = True
        self.assertEqual(coordinator.matching_stage(selected), 'os-recorded')

        self.change('sys/kern/other.c', 'int changed;')
        selected.sources['os']['commit'] = git(self.os, 'rev-parse', 'HEAD')
        self.assertEqual(coordinator.matching_stage(selected), 'os-recorded')
        self.change('sys/kern/borrowed.c', 'int changed;')
        selected.sources['os']['commit'] = git(self.os, 'rev-parse', 'HEAD')
        self.assertIsNone(coordinator.matching_stage(selected))
        git(self.os, 'checkout', '-q', base, '-b', 'unused-header-edit')
        self.change('sys/sys/unused.h')
        selected.sources['os']['commit'] = git(self.os, 'rev-parse', 'HEAD')
        self.assertEqual(coordinator.matching_stage(selected), 'os-recorded')

        git(self.os, 'checkout', '-q', base, '-b', 'used-header-edit')
        self.change('sys/sys/used.h')
        selected.sources['os']['commit'] = git(self.os, 'rev-parse', 'HEAD')
        self.assertIsNone(coordinator.matching_stage(selected))

        git(self.os, 'checkout', '-q', base, '-b', 'unused-header-mode')
        (self.os / 'sys/sys/unused.h').chmod(0o755)
        commit(self.os)
        selected.sources['os']['commit'] = git(self.os, 'rev-parse', 'HEAD')
        self.assertIsNone(coordinator.matching_stage(selected))

        # A modified exclusion list cannot authorize a match.
        record['unread_files'].append('sys/sys/used.h')
        write(stages / 'os-recorded' / inputs.RECORD, json.dumps(record))
        selected.sources['os']['commit'] = base
        self.assertIsNone(coordinator.matching_stage(selected))

        missing = self.root / 'matching-missing'
        (missing / 'empty-stage').mkdir(parents=True)
        coordinator.stage_root = str(missing)
        self.assertIsNone(coordinator.matching_stage(selected))
        broken = self.root / 'matching-broken'
        write(broken / 'broken-stage' / inputs.RECORD, '{}')
        coordinator.stage_root = str(broken)
        with self.assertRaisesRegex(SDKError, 'invalid LLVM stage input record'):
            coordinator.matching_stage(selected)

    def test_link_phases_share_the_git_delta_but_apply_their_own_inputs(self):
        from unittest.mock import Mock
        query = Mock(return_value=':100644 100644 aaa bbb M\0sys/sys/unread.h\0')
        receipts = RunReceipts()
        for unread in (['sys/sys/unread.h'], [], []):
            changed = inputs.selected_inputs_changed(query, '/os', 'first', 'second', [],
                unread_files=unread, link_base=True, receipts=receipts)
            self.assertEqual(changed, not unread)
        self.assertEqual(query.call_count, 1)
        inputs.selected_inputs_changed(query, '/os', 'first', 'third', [], receipts=receipts)
        self.assertEqual(query.call_count, 2)

    def test_link_base_excludes_only_unread_driver_and_module_inputs(self):
        self.change('sys/arch/other/pci/local.h')
        self.change('sys/arch/other/pci/api.h')
        self.change('sys/arch/other/include/md.h')
        receipts = self.receipts()
        receipts['headers'].update(plan=[['bootstrap-llvm-headers']], outputs={'usr/include/machine/api.h': {}})
        # mtree creates the empty directory skeleton before installing headers.
        receipts['base'].update(plan=[['bootstrap-llvm']],
                                outputs={'usr/include/dev/pci': {'kind': 'directory'}})
        record = inputs.make_record(receipts, git, 'aarch64', link_base=True)
        dirs = record['directories']
        self.assertTrue(record['link_base'])
        self.assertEqual(record['private_headers'], ['sys/arch/other/pci/local.h'])
        self.assertEqual(inputs.read_record(self.write_record(record)), record)
        self.change('sys/arch/other/pci/local.h', '/* update */')
        for path in ('sys/dev/pci/pcidevs.h', 'sys/modules/new/Makefile'):
            self.change(path)
        head = git(self.os, 'rev-parse', 'HEAD')
        args = git, str(self.os), record['os_commit'], head, dirs, record['private_headers']
        self.assertFalse(inputs.selected_inputs_changed(*args, link_base=True))
        self.assertTrue(inputs.selected_inputs_changed(*args))
        rows = inputs.tree_rows(git, str(self.os), head)
        self.assertEqual(inputs.inputs_digest(rows, dirs, record['private_headers'], link_base=True), record['inputs'])
        selected = inputs.selected_directories(dirs + ['sys/dev/pci'], link_base=True)
        for path in ('sys/dev/pci/pcidevs.h', 'sys/dev/new.mk', 'sys/Makefile',
                     'sys/sys/types.h', 'lib/libc/Makefile'):
            self.assertTrue(inputs.selected_path(path, selected), path)
        receipts['base']['outputs']['usr/include/dev/pci/pcidevs.h'] = {'kind': 'file'}
        with self.assertRaisesRegex(SDKError, 'unexpected header'):
            inputs.make_record(receipts, git, 'aarch64', link_base=True)

    def test_unrelated_os_change_keeps_the_key(self):
        record = self.record()
        for name in ('usr.bin/config/main.c', 'usr.bin/config/Makefile', 'sys/arch/evbarm/conf/GENERIC',
                     'usr.bin/config/new.c', 'README.md', 'tools/README.md', 'lib/libc/gen/notes.md'):
            with self.subTest(name=name):
                self.change(name)
                self.assertEqual(self.digest(record), record['inputs'])

    def test_relevant_os_change_changes_the_key(self):
        record = self.record()
        for name in ('lib/libc/gen/a.c', 'lib/libc/gen/new.c', 'include/stdio.h', 'share/mk/bsd.own.mk',
                     'build.sh', 'usr.bin/m4/main.c', 'tools/config/Makefile', 'sys/sys/new.h',
                     'common/lib/libc/rule.awk', 'usr.bin/config/config.mk'):
            with self.subTest(name=name):
                before = self.digest(record)
                self.change(name)
                self.assertNotEqual(self.digest(record), before)

    def test_parent_rules_and_observed_scripts_without_sibling_programs(self):
        self.log_lines.extend([f'cc -B{self.os}/ember/tools/driver/',
                               f'python {self.os}/build/check.py'])
        write(self.os / 'ember/tools/driver/as', 'wrapper')
        commit(self.os)
        self.write_log()
        record = self.record()
        self.change('ember/tools/test.py')
        self.assertEqual(self.digest(record), record['inputs'])
        for path in ('ember/tools/Makefile', 'ember/tools/driver/as', 'build/check.py'):
            before = self.digest(record)
            self.change(path)
            self.assertNotEqual(self.digest(record), before)

    def test_driver_selection_uses_both_installs_and_compiler_dependencies(self):
        import hashlib
        for name in ('public/Makefile', 'public/other.h', 'bus/io.h', 'renamed/io.h',
                     'hidden/private.h', 'read/kernel.h'):
            write(self.os / 'sys/dev' / name, name)
        commit(self.os)
        write(self.objects / 'lib/libc/gen/header.d', f'a.o: {self.os}/sys/dev/read/kernel.h\\n')
        receipts = self.receipts()
        for phase in inputs.PHASES:
            receipts[phase]['outputs'] = {'usr/include/dev/other/io.h': dict(
                kind='file', sha256=hashlib.sha256(b'bus/io.h').hexdigest())}
        record = inputs.make_record(receipts, git, 'aarch64')
        self.assertEqual(inputs.read_record(self.write_record(record)), record)
        private = record['private_headers']
        directories = record['directories']
        self.assertIn('sys/dev/hidden/private.h', private)
        self.assertNotIn('sys/dev/renamed/io.h', private)
        self.assertNotIn('sys/dev/bus/io.h', private)
        self.change('sys/dev/hidden/private.h')
        changed = git(self.os, 'rev-parse', 'HEAD')
        self.assertFalse(inputs.selected_inputs_changed(
            git, str(self.os), record['os_commit'], changed, directories, private))
        self.assertTrue(inputs.selected_inputs_changed(
            git, str(self.os), record['os_commit'], changed, directories))
        rows = inputs.tree_rows(git, str(self.os), changed)
        self.assertEqual(inputs.inputs_digest(rows, directories, private), record['inputs'])
        for path in ('read/kernel.h', 'public/other.h', 'bus/io.h', 'hidden/new.h', 'hidden/Makefile'):
            before = git(self.os, 'rev-parse', 'HEAD')
            self.change('sys/dev/' + path)
            self.assertTrue(inputs.selected_inputs_changed(
                git, str(self.os), before, git(self.os, 'rev-parse', 'HEAD'), directories, private))
        write(self.os / 'sys/dev/bus/io.h', 'bus/io.h')
        write(self.os / 'sys/dev/renamed/io.h', 'bus/io.h')
        self.assertFalse(inputs.private_driver_headers(rows, receipts, str(self.os)))
        write(self.os / 'sys/dev/renamed/io.h', 'renamed/io.h')
        self.assertTrue(inputs.private_driver_headers(rows, receipts, str(self.os)))
        receipts['base']['outputs']['usr/include/dev/other/io.h']['sha256'] = '0' * 64
        self.assertFalse(inputs.private_driver_headers(rows, receipts, str(self.os)))
        receipts['base'].pop('outputs')
        self.assertFalse(inputs.private_driver_headers(rows, receipts, str(self.os)))

    def test_selected_inputs_changed_skips_git_for_same_commit(self):
        commit_id = git(self.os, 'rev-parse', 'HEAD')
        with patch.object(inputs, 'selected_path', side_effect=AssertionError('unexpected filter')):
            self.assertFalse(inputs.selected_inputs_changed(
                lambda *args: self.fail('same commit must not invoke git'), str(self.os),
                commit_id, commit_id, ['lib/libc/gen']))

    def test_selected_inputs_changed_filters_added_deleted_and_unrelated_paths(self):
        built = git(self.os, 'rev-parse', 'HEAD')
        self.change('README.md', 'Changed documentation')
        self.change('sys/arch/evbarm/conf/NEW', 'options Y\n')
        unrelated = git(self.os, 'rev-parse', 'HEAD')
        self.assertFalse(inputs.selected_inputs_changed(git, str(self.os), built, unrelated,
                                                        ['lib/libc/gen', 'include']))
        self.change('lib/libc/gen/new.c', 'int new;\n')
        added = git(self.os, 'rev-parse', 'HEAD')
        self.assertTrue(inputs.selected_inputs_changed(git, str(self.os), unrelated, added,
                                                       ['lib/libc/gen']))
        (self.os / 'lib/libc/gen/new.c').unlink()
        commit(self.os)
        deleted = git(self.os, 'rev-parse', 'HEAD')
        self.assertTrue(inputs.selected_inputs_changed(git, str(self.os), added, deleted,
                                                       ['lib/libc/gen']))

    def test_selected_inputs_changed_covers_mode_rename_and_shared_roots(self):
        built = git(self.os, 'rev-parse', 'HEAD')
        path = self.os / 'lib/libc/gen/a.c'
        path.chmod(0o755)
        commit(self.os)
        mode_changed = git(self.os, 'rev-parse', 'HEAD')
        self.assertTrue(inputs.selected_inputs_changed(git, str(self.os), built, mode_changed,
                                                       ['lib/libc/gen']))

        write(self.os / 'usr.bin/config/config.mk', 'X=1\n')
        commit(self.os)
        makefile = git(self.os, 'rev-parse', 'HEAD')
        self.assertTrue(inputs.selected_inputs_changed(git, str(self.os), mode_changed, makefile,
                                                       ['lib/libc/gen']))
        write(self.os / 'include/new.h', '/* new */\n')
        commit(self.os)
        header = git(self.os, 'rev-parse', 'HEAD')
        self.assertTrue(inputs.selected_inputs_changed(git, str(self.os), makefile, header,
                                                       ['lib/libc/gen']))
        write(self.os / 'lib/libc/ancestor.mk', 'X=1\n')
        commit(self.os)
        ancestor_file = git(self.os, 'rev-parse', 'HEAD')
        self.assertTrue(inputs.selected_inputs_changed(git, str(self.os), header, ancestor_file,
                                                       ['lib/libc/gen']))

    def test_selected_inputs_changed_handles_nonancestor_endpoints_and_renames(self):
        base = git(self.os, 'rev-parse', 'HEAD')
        self.change('lib/libc/gen/branch.c', 'int branch;\n')
        relevant = git(self.os, 'rev-parse', 'HEAD')
        git(self.os, 'checkout', '-q', base, '-b', 'other')
        self.change('sys/arch/evbarm/conf/OTHER', 'options Z\n')
        unrelated = git(self.os, 'rev-parse', 'HEAD')
        self.assertTrue(inputs.selected_inputs_changed(git, str(self.os), relevant, unrelated,
                                                       ['lib/libc/gen']))

        git(self.os, 'checkout', '-q', relevant, '-b', 'rename-test')
        git(self.os, 'mv', 'lib/libc/gen/branch.c', 'usr.bin/moved.c')
        commit(self.os)
        renamed_out = git(self.os, 'rev-parse', 'HEAD')
        self.assertTrue(inputs.selected_inputs_changed(git, str(self.os), relevant, renamed_out,
                                                       ['lib/libc/gen']))
        git(self.os, 'checkout', '-q', unrelated, '-b', 'rename-in')
        git(self.os, 'mv', 'sys/arch/evbarm/conf/OTHER', 'lib/libc/gen/arrived.c')
        commit(self.os)
        renamed_in = git(self.os, 'rev-parse', 'HEAD')
        self.assertTrue(inputs.selected_inputs_changed(git, str(self.os), unrelated, renamed_in,
                                                       ['lib/libc/gen']))

    def test_key_covers_llvm_source_and_compiler(self):
        record = self.record()
        key = inputs.stage_key('aarch64', dict(tree='1' * 64), dict(version='23.1.4'), record['inputs'])
        self.assertEqual(key, record['key'])
        self.assertNotEqual(inputs.stage_key('aarch64', dict(tree='2' * 64), dict(version='23.1.4'),
                                             record['inputs']), key)
        self.assertNotEqual(inputs.stage_key('aarch64', dict(tree='1' * 64), dict(version='23.1.5'),
                                             record['inputs']), key)

    def test_unmatched_program_keeps_every_tool(self):
        write(self.tools / 'bin/nbmystery', b'#!/bin/sh\n# no object directory\n', 0o755)
        self.log_lines.append(f'{self.tools}/bin/nbmystery input')
        self.write_log()
        record = self.record()
        self.assertEqual(record['phases']['base']['unmatched'], ['nbmystery'])
        self.assertIn('usr.bin/config', record['directories'])
        self.assertIn('tools/config', record['directories'])

    def test_record_is_published_once(self):
        record = self.record()
        path = self.write_record(record)
        inputs.write_record(path, record)
        with self.assertRaisesRegex(SDKError, 'record differs'):
            inputs.write_record(path, record | {'inputs': '0' * 64})
        self.assertEqual(sorted(p.name for p in self.root.iterdir() if p.name.startswith('inputs')),
                         ['inputs.json'])

    def test_incomplete_or_mixed_receipts_are_refused(self):
        receipts = self.receipts()
        receipts['base']['qualification'] = 'planned'
        with self.assertRaisesRegex(SDKError, 'completed stage receipts'):
            inputs.make_record(receipts, git, 'aarch64')
        receipts = self.receipts()
        receipts['base']['sources']['os']['commit'] = '0' * 40
        with self.assertRaisesRegex(SDKError, 'different OS commits'):
            inputs.make_record(receipts, git, 'aarch64')

    def test_invalid_record_is_refused(self):
        record = self.record()
        path = self.root / 'bad.json'
        for bad in (record | {'directories': ['../outside']}, record | {'key': 'short'},
                    record | {'inputs': 'not-a-digest'}, record | {'version': 2}):
            path.write_text(json.dumps(bad))
            with self.assertRaisesRegex(SDKError, 'invalid LLVM stage input record'):
                inputs.read_record(str(path))
