# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Exercise the language application producers with selected-tool stubs."""

import os
from pathlib import Path
import subprocess
import zipfile
from unittest.mock import patch

from test_core import TemporaryCase, header
from emberbsd_sdk import app_languages
from emberbsd_sdk.errors import SDKError


class LanguageApplications(TemporaryCase):
    def setUp(self):
        super().setUp()
        self.source = self.root / 'source'
        self.source.mkdir()
        self.work = self.root / 'work'
        self.host = self.root / 'host'
        self.host.mkdir()
        self.rootfs = self.root / 'root'
        self.rootfs.mkdir()
        self.commands = self.root / 'commands'
        self.commands.mkdir()
        self.linker = self.write('commands/cc', '#!/bin/sh\nexit 0\n', 0o755)
        self.env = {'PATH': str(self.host / 'bin'), 'MAKEFLAGS': '--jobserver-auth=3,4'}
        self.project = {'name': 'hello-world', 'target': 'aarch64', 'packages': [],
                        'backend': 'python'}

    def build(self, backend, action='build', **kwargs):
        project = dict(self.project, backend=backend)
        return app_languages.build(backend, project, self.source, self.work, self.host,
                                   self.rootfs, kwargs.pop('commands', self.commands),
                                   kwargs.pop('env', self.env), kwargs.pop('jobs', 2),
                                   action, kwargs.pop('explain', False),
                                   kwargs.pop('descriptors', ()))

    def test_init_uses_backend_templates_and_preserves_existing_projects(self):
        for backend, expected in (('python', ['__main__.py', 'tests/test_app.py']),
                                  ('cargo', ['Cargo.toml', 'Cargo.lock', 'src/main.rs']),
                                  ('go', ['go.mod', 'main.go', 'main_test.go'])):
            source = self.root / backend
            source.mkdir()
            app_languages.init(source, 'hello-world', backend)
            self.assertEqual(sorted(str(p.relative_to(source)) for p in source.rglob('*') if p.is_file()),
                             sorted(expected))
            before = {p: p.read_bytes() for p in source.rglob('*') if p.is_file()}
            with self.assertRaises(FileExistsError):
                app_languages.init(source, 'changed', backend)
            self.assertEqual(before, {p: p.read_bytes() for p in before})

    def test_init_allows_an_existing_git_directory_only(self):
        source = self.root / 'git-project'
        source.mkdir()
        (source / '.git').mkdir()
        sentinel = source / '.git/config'
        sentinel.write_text('keep')
        app_languages.init(source, 'git-project', 'python')
        self.assertEqual(sentinel.read_text(), 'keep')
        blocked = self.root / 'nonempty-project'
        blocked.mkdir()
        (blocked / 'keep.txt').write_text('keep')
        with self.assertRaises(FileExistsError):
            app_languages.init(blocked, 'blocked', 'go')
        self.assertEqual([p.name for p in blocked.iterdir()], ['keep.txt'])

    def test_python_zipapp_is_reproducible_and_includes_project_resources(self):
        app_languages.init(self.source, 'hello-world', 'python')
        self.rootfs.rmdir()  # A Python zipapp needs no target sysroot.
        self.write('source/.git/config', 'secret')
        self.write('source/subproject/.git', 'gitdir: /private/worktree')
        (self.source / 'hidden').symlink_to('.git/config')
        self.write('source/.env', 'secret')
        self.write('source/.local/private.py', 'secret')
        self.write('source/__pycache__/ignored.pyc', b'ignored')
        self.write('source/assets/nested/settings.json', '{"ok":true}')
        self.write('source/assets/template.html', '<b>hello</b>')
        self.write('source/assets/model.bin', b'\x00\xffdata')
        (self.source / 'assets/in-tree.json').symlink_to('nested/settings.json')
        outside = self.root / 'outside-secret.bin'
        outside.write_bytes(b'secret')
        (self.source / 'assets/outside.bin').symlink_to(outside)
        self.write('source/.gitignore', '.env\n')
        result = self.build('python')
        self.assertEqual(result.read_bytes().splitlines()[0], b'#!/usr/pkg/bin/python3.15')
        self.assertTrue(os.access(result, os.X_OK))
        with zipfile.ZipFile(result) as archive:
            self.assertIn('__main__.py', archive.namelist())
            self.assertEqual(archive.namelist(), ['.gitignore', '__main__.py', 'assets/in-tree.json',
                                                   'assets/model.bin', 'assets/nested/settings.json', 'assets/template.html',
                                                   'tests/test_app.py'])
            self.assertEqual(archive.read('assets/model.bin'), b'\x00\xffdata')
            self.assertEqual(archive.read('assets/in-tree.json'), b'{"ok":true}')
            self.assertNotIn('__pycache__/ignored.pyc', archive.namelist())
        stamp = result.stat().st_mtime_ns
        first = result.read_bytes()
        self.build('python', explain=True)
        self.assertEqual(result.stat().st_mtime_ns, stamp)
        self.assertEqual(result.read_bytes(), first)
        (self.source / 'assets/template.html').write_text('changed')
        self.build('python')
        with zipfile.ZipFile(result) as archive:
            self.assertEqual(archive.read('assets/template.html'), b'changed')
        self.assertNotEqual(result.read_bytes(), first)

    def test_python_archive_excludes_a_source_copy_of_itself(self):
        app_languages.init(self.source, 'hello-world', 'python')
        (self.source / 'old.pyz').write_bytes(b'prior archive')
        result = self.build('python')
        with zipfile.ZipFile(result) as archive:
            self.assertNotIn('old.pyz', archive.namelist())

    def test_python_tests_run_with_sdk_python(self):
        app_languages.init(self.source, 'hello-world', 'python')
        self.write('source/tests/test_app.py', 'def test_ok():\n    assert True\n')
        with patch.object(app_languages, '_host_tool', return_value=self.host / 'bin/python3.15') as tool, \
                patch.object(app_languages, '_run') as run:
            self.build('python', action='test')
        tool.assert_called_once_with(self.host, 'python')
        self.assertEqual(Path(run.call_args.args[0][0]), self.host / 'bin/python3.15')
        self.assertEqual(run.call_args.args[0][1:4], ['-m', 'unittest', 'discover'])

    def test_cargo_uses_selected_linker_locked_offline_target_std_and_no_local_jobs(self):
        self.write('source/Cargo.toml', '[package]\nname="hello-world"\n')
        self.write('source/Cargo.lock', 'version = 4\n')
        self.write('host/lib/rustlib/aarch64-unknown-netbsd/lib/libstd-test.rlib', b'')
        self.write('host/bin/cargo', b'', 0o755)
        self.write('host/bin/rustc', b'', 0o755)
        (self.source / 'vendor').mkdir()
        out = self.work / 'cargo/aarch64-unknown-netbsd/debug/hello-world'

        calls = []

        def run(argv, **kwargs):
            calls.append(list(map(str, argv)))
            if argv[0].endswith('/rustc'):
                return subprocess.CompletedProcess(argv, 0, str(self.host / 'lib/rustlib/aarch64-unknown-netbsd/lib') + '\n', '')
            if argv[1] == 'build':
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(header())
            return subprocess.CompletedProcess(argv, 0, '', '')

        with patch.object(app_languages, '_host_tool', side_effect=lambda _host, role: self.host / 'bin' / role), \
                patch.object(app_languages, '_run', side_effect=lambda argv, **kw: run([str(v) for v in argv], **kw)), \
                patch('emberbsd_sdk.app_languages.subprocess.run', side_effect=run):
            result = self.build('cargo', action='test')
        self.assertEqual(result, out)
        actions = [argv for argv in calls if argv[0].endswith('/cargo')]
        self.assertEqual([argv[1] for argv in actions], ['build', 'test'])
        for argv in actions:
            self.assertIn('source.crates-io.replace-with="vendored-sources"', argv)
            self.assertIn(f'source.vendored-sources.directory="{self.source}/vendor"', argv)
        cargo_call = next(argv for argv in calls if argv[0].endswith('/cargo'))
        self.assertIn('--offline', cargo_call)
        self.assertIn('--locked', cargo_call)
        self.assertIn('--target', cargo_call)
        self.assertNotIn('--jobs', cargo_call)
        self.assertEqual(self.env['MAKEFLAGS'], '--jobserver-auth=3,4')

    def test_cargo_refuses_missing_target_std_and_missing_linker(self):
        self.write('source/Cargo.toml', '[package]\nname="hello-world"\n')
        self.write('source/Cargo.lock', 'version = 4\n')
        with patch.object(app_languages, '_host_tool', side_effect=lambda _host, role: self.host / 'bin' / role), \
                patch('emberbsd_sdk.app_languages.subprocess.run', return_value=
                      subprocess.CompletedProcess([], 0, str(self.host / 'lib/rustlib/aarch64-unknown-netbsd/lib') + '\n', '')):
            with self.assertRaisesRegex(SDKError, 'standard library'):
                self.build('cargo')
            with self.assertRaisesRegex(SDKError, 'commands/cc'):
                self.build('cargo', commands=self.root / 'missing-commands')

    def test_cargo_test_cross_compiles_without_executing_target_tests(self):
        self.write('source/Cargo.toml', '[package]\nname="hello-world"\n')
        self.write('source/Cargo.lock', 'version = 4\n')
        self.write('host/lib/rustlib/aarch64-unknown-netbsd/lib/libstd-test.rlib', b'')
        self.write('host/bin/cargo', b'', 0o755)
        self.write('host/bin/rustc', b'', 0o755)
        out = self.work / 'cargo/aarch64-unknown-netbsd/debug/hello-world'
        calls = []

        def run(argv, **kwargs):
            calls.append([str(value) for value in argv])
            if str(argv[0]).endswith('/rustc'):
                return subprocess.CompletedProcess(argv, 0, str(self.host / 'lib/rustlib/aarch64-unknown-netbsd/lib') + '\n', '')
            if argv[1] == 'build':
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(header())
            return subprocess.CompletedProcess(argv, 0, '', '')

        with patch.object(app_languages, '_host_tool', side_effect=lambda _host, role: self.host / 'bin' / role), \
                patch.object(app_languages, '_run', side_effect=lambda argv, **kw: run(argv, **kw)), \
                patch('emberbsd_sdk.app_languages.subprocess.run', side_effect=run):
            self.build('cargo', action='test')
        test = next(argv for argv in calls if len(argv) > 1 and argv[1] == 'test')
        self.assertIn('--no-run', test)

    def test_go_build_is_offline_selected_target_and_cross_compiles_tests(self):
        self.write('source/go.mod', 'module example.invalid/hello\ngo 1.23.0\n')
        self.write('source/main.go', 'package main\nfunc main() {}\n')
        self.write('source/main_test.go', 'package main\nimport "testing"\nfunc TestOK(t *testing.T) {}\n')
        self.write('host/bin/go', b'', 0o755)
        out = self.work / 'go/hello-world'
        test_out = self.work / 'go/hello-world.test'
        calls = []

        def run(argv, *, source, env, descriptors):
            calls.append((list(map(str, argv)), env))
            selected = Path(argv[argv.index('-o') + 1])
            selected.parent.mkdir(parents=True, exist_ok=True)
            selected.write_bytes(header())

        with patch.object(app_languages, '_host_tool', return_value=self.host / 'bin/go'), \
                patch.object(app_languages, '_run', side_effect=run):
            result = self.build('go', action='test', jobs=3)
        self.assertEqual(result, out)
        self.assertTrue(test_out.is_file())
        for argv, env in calls:
            self.assertEqual(env['GOOS'], 'netbsd')
            self.assertEqual(env['GOARCH'], 'arm64')
            self.assertEqual(env['CGO_ENABLED'], '0')
            self.assertEqual(env['GOPROXY'], 'off')
            self.assertEqual(env['GOSUMDB'], 'off')
            self.assertEqual(env['GOTOOLCHAIN'], 'local')
            self.assertIn('-p', argv)
            self.assertIn('3', argv)
        self.assertIn('-c', calls[1][0])

    def test_vendor_refresh_preserves_the_previous_tree(self):
        self.write('source/Cargo.toml', '[package]\nname="hello-world"\n')
        self.write('source/Cargo.lock', 'version = 4\n')
        self.write('host/bin/cargo', b'', 0o755)
        calls = []

        def run(argv, *, source, env, descriptors):
            calls.append([str(v) for v in argv])
            out = Path(argv[-1])
            (out / 'serde').mkdir(parents=True)
            (out / 'serde/lib.rs').write_text('// vendored')

        with patch.object(app_languages, '_host_tool', return_value=self.host / 'bin/cargo'), \
                patch.object(app_languages, '_run', side_effect=run):
            result = app_languages.vendor('cargo', self.project, self.source, self.host,
                                          self.env, ())
        self.assertEqual(result, self.source / 'vendor')
        self.assertTrue((result / 'serde/lib.rs').is_file())
        self.assertIn('--locked', calls[0])
        sentinel = result / 'keep.txt'
        sentinel.write_text('user data')
        with patch.object(app_languages, '_host_tool', return_value=self.host / 'bin/cargo'), \
                patch.object(app_languages, '_run', side_effect=run):
            previous = self.source / '.ember-build/vendor.previous'
            app_languages.vendor('cargo', self.project, self.source, self.host, self.env, ())
            self.assertEqual((previous / 'keep.txt').read_text(), 'user data')
            self.assertFalse(sentinel.exists())
            self.assertTrue((result / 'serde/lib.rs').is_file())
            sentinel.write_text('next')
            app_languages.vendor('cargo', self.project, self.source, self.host, self.env, ())
            self.assertEqual((previous / 'keep.txt').read_text(), 'next')

    def test_vendor_clears_the_last_dependency_after_a_successful_fetch(self):
        self.write('source/Cargo.toml', '[package]\nname="hello-world"\n')
        self.write('source/Cargo.lock', 'version = 4\n')
        self.write('source/vendor/stale/lib.rs', '// old')
        with patch.object(app_languages, '_host_tool', return_value=self.host / 'bin/cargo'), \
                patch.object(app_languages, '_run'):
            result = app_languages.vendor('cargo', self.project, self.source, self.host,
                                          self.env, ())
        self.assertEqual(list(result.iterdir()), [])
        self.assertTrue((self.source / '.ember-build/vendor.previous/stale/lib.rs').is_file())

    def test_vendor_rejects_a_directory_link_before_fetch(self):
        self.write('source/Cargo.toml', '[package]\n')
        self.write('source/Cargo.lock', 'version = 4\n')
        (self.source / 'vendor').symlink_to(self.root)
        with patch.object(app_languages, '_host_tool', side_effect=AssertionError):
            with self.assertRaisesRegex(SDKError, 'real project directory'):
                app_languages.vendor('cargo', self.project, self.source, self.host, self.env, ())

    def test_vendor_discards_partial_fetch(self):
        self.write('source/Cargo.toml', '[package]\nname="hello-world"\n')
        self.write('source/Cargo.lock', 'version = 4\n')
        self.write('host/bin/cargo', b'', 0o755)
        with patch.object(app_languages, '_host_tool', return_value=self.host / 'bin/cargo'), \
                patch.object(app_languages, '_run', side_effect=RuntimeError('fetch failed')):
            with self.assertRaisesRegex(RuntimeError, 'fetch failed'):
                app_languages.vendor('cargo', self.project, self.source, self.host, self.env, ())
        self.assertFalse((self.source / 'vendor').exists())
        self.assertFalse(list((self.source / '.ember-build').glob('.ember-vendor-*')))

    def test_go_refresh_keeps_previous_vendor_and_original_checksums_on_error(self):
        self.write('source/go.mod', 'module example.org/hello\n')
        original = self.write('source/go.sum', 'locked\n')
        existing = self.write('source/vendor/keep', 'working')

        def change_sum(argv, **kwargs):
            Path(argv[argv.index('-modfile') + 1]).with_suffix('.sum').write_text('new\n')

        with patch.object(app_languages, '_host_tool', return_value=self.host / 'bin/go'), \
                patch.object(app_languages, '_run', side_effect=change_sum):
            with self.assertRaisesRegex(SDKError, 'Go changed go.sum'):
                app_languages.vendor('go', self.project, self.source, self.host, self.env, ())
        self.assertEqual(original.read_text(), 'locked\n')
        self.assertEqual(existing.read_text(), 'working')
        self.assertFalse(list((self.source / '.ember-build').glob('.ember-vendor-*')))

    def test_vendor_rolls_back_if_it_cannot_publish_the_previous_tree(self):
        self.write('source/go.mod', 'module example.org/hello\n')
        existing = self.write('source/vendor/keep', 'working')
        with patch.object(app_languages, '_host_tool', return_value=self.host / 'bin/go'), \
                patch.object(app_languages, '_run'), \
                patch.object(app_languages, 'publish_directory_noreplace', side_effect=OSError):
            with self.assertRaises(OSError):
                app_languages.vendor('go', self.project, self.source, self.host, self.env, ())
        self.assertEqual(existing.read_text(), 'working')
        self.assertFalse(list((self.source / '.ember-build').glob('.ember-vendor-*')))

    def test_go_vendor_uses_sdk_tool_and_keeps_lock_files_unchanged(self):
        mod = self.write('source/go.mod', 'module example.invalid/hello\ngo 1.23.0\n')
        sums = self.write('source/go.sum', 'example.invalid/lib v1.0.0 h1:locked\n')
        self.write('host/bin/go', b'', 0o755)
        calls = []

        def run(argv, *, source, env, descriptors):
            calls.append((list(map(str, argv)), env))
            self.assertEqual(source, self.source)
            staged = Path(argv[argv.index('-modfile') + 1])
            self.assertNotEqual(staged, mod)
            self.assertEqual(staged.read_bytes(), mod.read_bytes())
            self.assertEqual(staged.with_suffix('.sum').read_bytes(), sums.read_bytes())
            out = Path(argv[argv.index('-o') + 1])
            self.assertNotEqual(out, self.source / 'vendor')
            (out / 'example.invalid/lib').mkdir(parents=True)
            (out / 'example.invalid/lib/lib.go').write_text('package lib')

        with patch.object(app_languages, '_host_tool', return_value=self.host / 'bin/go'), \
                patch.object(app_languages, '_run', side_effect=run):
            result = app_languages.vendor('go', self.project, self.source, self.host, self.env, ())
        self.assertTrue((result / 'example.invalid/lib/lib.go').is_file())
        self.assertEqual(calls[0][0][1:3], ['mod', 'vendor'])
        self.assertIn('GOMODCACHE', calls[0][1])
        self.assertEqual(mod.read_bytes(), b'module example.invalid/hello\ngo 1.23.0\n')
        self.assertEqual(sums.read_bytes(), b'example.invalid/lib v1.0.0 h1:locked\n')

    def test_unsupported_languages_and_missing_project_inputs_fail_closed(self):
        with self.assertRaisesRegex(SDKError, 'backend'):
            app_languages.init(self.source, 'demo', 'cmake')
        with self.assertRaisesRegex(SDKError, 'Cargo has no selected NetBSD target'):
            app_languages._cargo_target('riscv32')
        self.project['target'] = 'riscv32'
        self.write('source/go.mod', 'module example.invalid/demo\n')
        with patch.object(app_languages, '_host_tool', return_value=self.host / 'bin/go'):
            with self.assertRaisesRegex(SDKError, 'Go has no selected NetBSD target'):
                self.build('go')
