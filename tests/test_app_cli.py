# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Exercise the local application path without an installed compiler or network."""

import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

from test_core import TemporaryCase, header
from emberbsd_sdk import app_cli, app_cmake, client_bundle, jsonio
from emberbsd_sdk.errors import SDKError


class Applications(TemporaryCase):
    def setUp(self):
        super().setUp()
        self.source = self.root / 'project with spaces'
        self.source.mkdir()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.source)
        self.host = self.root / 'sdk'
        self.target = self.host / 'sysroots/aarch64'
        self.target.mkdir(parents=True)
        self.command = self.root / 'state/toolchains/aarch64'
        self.config = dict(host_prefix=str(self.host), state_dir=str(self.root / 'state'),
                           cache_dir=str(self.root / 'cache/packages'), repositories={
                               'host': dict(host={'os': 'test'}, prefix=str(self.host),
                                            pkgdb=str(self.host / 'pkgdb'))})
        self.record = dict(format='emberbsd-compiler-binding', version=1,
            commands={r: [str(self.host / 'bin' / driver), '--target=aarch64--netbsd',
                          '--sysroot=' + str(self.target)] for r, driver in [('cc', 'clang'), ('cxx', 'clang++')]},
            flags=dict(cflags=[], cppflags=[], cxxflags=[], ldflags=[]),
            link_flags=dict(cc=['-llinkonly'], cxx=['-llinkonly']))
        self.write('state/toolchains/aarch64/commands.json', json.dumps(self.record))
        for name in ('cmake', 'ninja', 'clang', 'clang++', 'ld.lld', 'llvm-ar', 'llvm-ranlib', 'ccache'):
            self.write('sdk/bin/' + name, b'', 0o755)
        self.commands = []

    def invoke(self, *args):
        return app_cli.main(self.config, list(args))

    def command_stub(self, argv, env, descriptors):
        self.assertNotIn('/usr/bin', env['PATH'].split(':'))
        self.assertTrue(descriptors)
        self.commands.append(list(map(str, argv)))
        if argv[0].name == 'cmake':
            build = argv[argv.index('-B') + 1]
            (build / 'build.ninja').touch()
            (build / 'CMakeCache.txt').touch()
        if argv[0].name == 'ninja':
            (argv[2] / 'demo').write_bytes(header())

    def test_project_validation_and_no_overwrite(self):
        self.invoke('init', '--target', 'aarch64', '--name', 'demo')
        original = Path('main.c').read_bytes()
        with self.assertRaises(FileExistsError):
            self.invoke('init', '--target', 'amd64')
        self.assertEqual(Path('main.c').read_bytes(), original)
        for item in (dict(name='../outside'), dict(packages=['bad/../name']), dict(ccache='no'),
                     dict(target='board'), dict(unknown=True)):
            value = {'target': 'aarch64', 'name': 'demo', **item}
            with self.assertRaises((SDKError, ValueError)):
                app_cli._project(value)

    def test_local_build_and_separate_checks(self):
        self.invoke('init', '--target', 'aarch64', '--name', 'demo')
        with patch.object(app_cli, '_run', side_effect=self.command_stub), \
                patch('emberbsd_sdk.sdk_client.install_selection', side_effect=AssertionError):
            self.invoke('build', '--jobs', '1')
            self.invoke('build', '--explain')
            self.invoke('test')
            self.invoke('release')
        self.assertEqual([Path(c[0]).name for c in self.commands],
                         ['cmake', 'ninja', 'ninja', 'ninja', 'ctest', 'cmake', 'ninja', 'ctest'])
        self.assertIn('/release', self.commands[-1][2])
        self.assertIn('/debug', self.commands[1][2])
        text = (Path(self.commands[1][2]) / 'toolchain.cmake').read_text()
        self.assertIn('bin/clang++ --target=aarch64--netbsd', text)
        self.assertIn('toolchains/aarch64/cxx', text)
        self.assertNotIn('-llinkonly', text)

    def test_missing_packages_fail_before_configure(self):
        self.invoke('init', '--target', 'aarch64', '--package', 'archivers/bzip2')
        with patch('emberbsd_sdk.host_prefix.load_host_prefix'), patch.object(app_cli, '_run') as run:
            with self.assertRaisesRegex(SDKError, 'app deps'):
                self.invoke('build')
            run.assert_not_called()
        with self.assertRaisesRegex(SDKError, 'target package repository'):
            self.invoke('deps')

    def test_only_explicit_deps_installs_selected_packages(self):
        self.invoke('init', '--target', 'aarch64', '--package', 'devel/tool@native')
        with patch.object(app_cli, '_installed_roots', return_value={}), \
                patch('emberbsd_sdk.sdk_client.main', return_value=0) as installer:
            self.assertEqual(self.invoke('deps'), 0)
        args = installer.call_args.args[0]
        self.assertEqual(args.count('devel/tool@native'), 1)
        self.assertNotIn('--target', args)
        self.assertEqual(args[0], 'install')

    def test_installed_deps_skip_the_installer(self):
        self.invoke('init', '--target', 'aarch64')
        self.write('sdk/bin/pkg-config', b'', 0o755)
        with patch('emberbsd_sdk.sdk_client.main', side_effect=AssertionError):
            self.assertEqual(self.invoke('deps'), 0)

    def test_change_in_selection_invalidates_configuration(self):
        self.invoke('init', '--target', 'aarch64', '--name', 'demo')
        with patch.object(app_cli, '_run', side_effect=self.command_stub):
            self.invoke('build')
            value = jsonio.read_json('ember-app.json')
            jsonio.write_json('ember-app.json', dict(value, ccache=True), exclusive=False)
            self.invoke('build')
        self.assertIn('--fresh', self.commands[2])
        self.assertIn('bin/ccache', (Path(self.commands[3][2]) / 'toolchain.cmake').read_text())
        with self.assertRaisesRegex(SDKError, 'compiler commands differ'):
            app_cmake.toolchain(self.host, self.target, self.command, dict(arch='x86_64', triplet='x86_64--netbsd'), False)

    def test_device_is_explicit_and_arguments_survive(self):
        self.invoke('init', '--target', 'aarch64', '--name', 'demo')
        with patch.object(app_cli, '_run', side_effect=self.command_stub), \
                patch('emberbsd_sdk.app_device.run_device', return_value=9) as run:
            with patch.dict(os.environ, {'EMBERBSD_DEVICE': ''}):
                with self.assertRaisesRegex(SDKError, '--device'):
                    self.invoke('run')
            self.assertEqual(self.invoke('run', '--device', 'board', '--', '--one', 'two words'), 9)
            self.assertEqual(run.call_args.args[1:], ('board', ['--one', 'two words']))

    def test_source_and_zip_help(self):
        path = self.root / 'client.pyz'
        client_bundle.package_client(path)
        for entry in (path, Path(__file__).resolve().parents[1] / 'scripts/packages.py'):
            result = subprocess.run([sys.executable, '-IBS', entry, '--config', 'missing', 'app', '--help'],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('symbolize', result.stdout)
