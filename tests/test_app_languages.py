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
                        'ccache': False, 'backend': 'python'}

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

    def test_python_zipapp_is_executable_incremental_and_excludes_caches(self):
        app_languages.init(self.source, 'hello-world', 'python')
        self.rootfs.rmdir()  # A Python zipapp needs no target sysroot.
        self.write('source/.git/config', 'secret')
        self.write('source/.env', 'secret')
        self.write('source/.local/private.py', 'secret')
        self.write('source/__pycache__/ignored.pyc', b'ignored')
        result = self.build('python')
        self.assertEqual(result.read_bytes().splitlines()[0], b'#!/usr/pkg/bin/python3.15')
        self.assertTrue(os.access(result, os.X_OK))
        with zipfile.ZipFile(result) as archive:
            self.assertIn('__main__.py', archive.namelist())
            self.assertEqual(archive.namelist(), ['__main__.py'])
            self.assertNotIn('__pycache__/ignored.pyc', archive.namelist())
        stamp = result.stat().st_mtime_ns
        self.build('python', explain=True)
        self.assertEqual(result.stat().st_mtime_ns, stamp)
        (self.source / '__main__.py').write_text('print("changed")\n')
        self.build('python')
        self.assertNotEqual(result.stat().st_mtime_ns, stamp)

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
            result = self.build('cargo')
        self.assertEqual(result, out)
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
