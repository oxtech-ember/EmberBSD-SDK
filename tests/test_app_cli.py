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
        for name in ('cmake', 'meson', 'ninja', 'clang', 'clang++', 'ld.lld', 'llvm-ar', 'llvm-ranlib', 'ccache'):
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
        for item in (dict(name='../outside'), dict(packages=['bad/../name']), dict(ccache=True),
                     dict(target='board'), dict(unknown=True)):
            value = {'target': 'aarch64', 'name': 'demo', **item}
            with self.assertRaises((SDKError, ValueError)):
                app_cli._project(value)

    def test_plain_build_keeps_parser_defaults_and_input_checks(self):
        from emberbsd_sdk import client_entry
        self.invoke('init', '--target', 'aarch64', '--name', 'demo')
        defaults = vars(app_cli._parser().parse_args(['build']))
        with (patch.object(app_cli, '_parser', side_effect=AssertionError),
              patch.object(client_entry, 'load_config', return_value=self.config) as load,
              patch.object(app_cli, '_build', wraps=app_cli._build) as build,
              patch.object(app_cli, '_run', side_effect=self.command_stub)):
            for flags in (['--config', 'local.json'], ['--config=local.json']):
                self.assertEqual(client_entry.main([*flags, 'app', 'build']), 0)
                load.assert_called_with(Path('local.json'))
                self.assertEqual(vars(build.call_args.args[4]), defaults)
            (self.host / 'bin/clang').unlink()
            with self.assertRaisesRegex(SDKError, 'missing SDK tool clang'):
                self.invoke('build')
        self.assertEqual([Path(c[0]).name for c in self.commands], ['cmake', 'ninja', 'ninja'])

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
        self.assertEqual(self.commands[1][3:], ['demo'])
        self.assertEqual(self.commands[3][3:], [])
        self.assertEqual(self.commands[6][3:], [])
        self.assertIn('/release', self.commands[-1][2])
        self.assertIn('/debug', self.commands[1][2])
        text = (Path(self.commands[1][2]) / 'toolchain.cmake').read_text()
        self.assertIn('bin/clang++ --target=aarch64--netbsd', text)
        self.assertIn('toolchains/aarch64/cxx', text)
        self.assertNotIn('-llinkonly', text)

    def test_checks_build_separate_targets_with_real_ninja(self):
        prefix = os.environ.get('EMBERBSD_TEST_HOST_PREFIX')
        if not prefix:
            self.skipTest('select an SDK with Ninja')
        ninja = Path(prefix) / 'bin/ninja'
        self.invoke('init', '--target', 'aarch64', '--name', 'demo')
        (self.host / 'bin/ninja').unlink()
        (self.host / 'bin/ninja').symlink_to(ninja.resolve(strict=True))
        real_run = app_cli._run

        def run(argv, env, descriptors):
            if argv[0].name == 'cmake':
                self.command_stub(argv, env, descriptors)
                work = argv[argv.index('-B') + 1]
                (work / 'sample').write_bytes(header())
                (work / 'build.ninja').write_text(
                    f'rule program\n  command = "{prefix}/bin/cmake" -E copy sample $out\n'
                    'build demo: program sample\nbuild check: program sample\n'
                    'default demo check\n')
            elif argv[0].name == 'ctest':
                self.assertTrue((Path(argv[2]) / 'check').is_file())
            else:
                real_run(argv, env, descriptors)

        with patch.object(app_cli, '_run', side_effect=run):
            self.invoke('build')
            self.assertFalse((Path(self.commands[0][self.commands[0].index('-B') + 1]) / 'check').exists())
            self.invoke('test')
            self.invoke('release')

    def test_detect_meson_and_validate_the_machine_file(self):
        Path('meson.build').write_text("project('demo', 'c')\n")
        self.invoke('init', '--target', 'aarch64', '--name', 'demo')
        self.assertEqual(jsonio.read_json('ember-app.json')['backend'], 'meson')
        cross = app_cmake.meson_file(self.host, self.target, self.command,
                                     {'arch': 'aarch64', 'triplet': 'aarch64--netbsd'})
        self.assertIn("system = 'netbsd'", cross.splitlines())
        self.assertIn(f"c = ['{self.host}/bin/ccache', '{self.command}/cc']", cross.splitlines())

    def test_read_only_app_cache_and_policy(self):
        from emberbsd_sdk import workspace
        with patch.dict(os.environ, {}, clear=True), patch.object(workspace, 'writable_directory', return_value=False):
            self.assertEqual(workspace.cache_root(self.host, fallback=self.source), str(self.source))
        env = workspace.ccache_environment(self.source, 'app')
        self.assertEqual((env['CCACHE_MAXSIZE'], env['CCACHE_BASEDIR'], env['CCACHE_NAMESPACE']),
                         ('20G', str(self.source), 'app'))

    def test_existing_local_binding_needs_no_writable_state(self):
        from emberbsd_sdk.app_inputs import INCOMPLETE
        (self.command / 'commands.json').unlink()
        args = self.config, 'aarch64', {'triplet': 'aarch64--netbsd'}, self.target
        with patch('emberbsd_sdk.application_toolchain.load_clang_runtime'), \
                patch('emberbsd_sdk.sysroot_package.prepare_compiler_binding'):
            destination = app_cmake.binding(*args)
        destination.mkdir(exist_ok=True)
        (destination / 'commands.json').write_text(json.dumps(self.record))
        with patch.object(Path, 'mkdir', side_effect=AssertionError), \
                patch('emberbsd_sdk.workspace.writable_directory', side_effect=AssertionError):
            self.assertEqual(app_cmake.binding(*args, local_state=self.source), destination)
        with patch.object(app_cmake, 'LOCAL_DRIVER_REVISION', app_cmake.LOCAL_DRIVER_REVISION + 1), \
                patch('emberbsd_sdk.application_toolchain.load_clang_runtime'), \
                patch('emberbsd_sdk.sysroot_package.prepare_compiler_binding'):
            self.assertNotEqual(app_cmake.binding(*args), destination)
        (self.target / INCOMPLETE).touch()
        with self.assertRaisesRegex(SDKError, 'incomplete'):
            app_cmake.binding(*args, local_state=self.source)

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
                patch('emberbsd_sdk.client_entry.main', return_value=0) as installer:
            self.assertEqual(self.invoke('deps'), 0)
        args = installer.call_args.args[0]
        self.assertEqual(args.count('devel/tool@native'), 1)
        self.assertNotIn('--target', args)
        self.assertEqual(args[0], 'install')

    def test_installed_deps_skip_the_installer(self):
        self.invoke('init', '--target', 'aarch64')
        self.write('sdk/bin/pkg-config', b'', 0o755)
        with patch('emberbsd_sdk.client_entry.main', side_effect=AssertionError):
            self.assertEqual(self.invoke('deps'), 0)

    def test_cargo_deps_checks_native_packages_and_std_together(self):
        self.invoke('init', '--target', 'aarch64', '--backend', 'cargo',
                    '--package', 'devel/tool@native')
        for tool in ('cargo', 'rustc'):
            self.write('sdk/bin/' + tool, b'', 0o755)
        roots = ['devel/tool@native', 'lang/rust-std-aarch64-netbsd@native']
        with patch.object(app_cli, '_installed_roots', return_value=dict.fromkeys(roots)) as query, \
                patch('emberbsd_sdk.client_entry.main', side_effect=AssertionError):
            self.assertEqual(self.invoke('deps'), 0)
        self.assertEqual(query.call_count, 1)
        self.assertEqual(query.call_args.args[2], roots)

    def test_app_deps_always_selects_ccache_for_cmake(self):
        self.invoke('init', '--target', 'aarch64')
        (self.host / 'bin/ccache').unlink()
        with patch.object(app_cli, '_installed_roots', return_value={}), \
                patch('emberbsd_sdk.client_entry.main', return_value=0) as installer:
            self.invoke('deps')
        self.assertIn('devel/ccache@native', installer.call_args.args[0])

    def test_ccache_is_always_enabled_for_cmake(self):
        self.invoke('init', '--target', 'aarch64', '--name', 'demo')
        with patch.object(app_cli, '_run', side_effect=self.command_stub):
            self.invoke('build')
        self.assertNotIn('ccache', jsonio.read_json('ember-app.json'))
        work = Path(self.commands[0][self.commands[0].index('-B') + 1])
        self.assertIn('bin/ccache', (work / 'toolchain.cmake').read_text())
        self.assertIn('ccache', jsonio.read_json(work / 'inputs.json')['tools'])
        self.assertIn('set(FETCHCONTENT_FULLY_DISCONNECTED ON', (work / 'toolchain.cmake').read_text())
        with self.assertRaisesRegex(SDKError, 'compiler commands differ'):
            app_cmake.toolchain(self.host, self.target, self.command, dict(arch='x86_64', triplet='x86_64--netbsd'))

    def test_meson_build_always_uses_ccache(self):
        Path('meson.build').write_text("project('demo', 'c')\n")
        self.invoke('init', '--target', 'aarch64', '--name', 'demo')
        with patch.object(app_cli, '_run', side_effect=self.command_stub):
            self.invoke('build')
        work = Path('.ember-build/aarch64/meson-debug')
        cross = (work / 'cross.ini').read_text()
        self.assertIn('bin/ccache', cross)
        self.assertIn('ccache', jsonio.read_json(work / 'inputs.json')['tools'])

    def test_vendor_command_is_available(self):
        self.invoke('init', '--target', 'aarch64', '--backend', 'go')
        with patch('emberbsd_sdk.app_languages.vendor', return_value=Path('vendor')) as vendor:
            self.assertEqual(self.invoke('vendor'), 0)
        self.assertEqual(vendor.call_args.args[0], 'go')

    def test_device_is_explicit_and_arguments_survive(self):
        self.invoke('init', '--target', 'aarch64', '--name', 'demo')
        with patch.object(app_cli, '_run', side_effect=self.command_stub), \
                patch('emberbsd_sdk.app_device.run_device', return_value=9) as run:
            with patch.dict(os.environ, {'EMBERBSD_DEVICE': ''}):
                with self.assertRaisesRegex(SDKError, '--device'):
                    self.invoke('run')
            self.assertEqual(self.invoke('run', '--device', 'board', '--', '--one', 'two words'), 9)
            self.assertEqual(run.call_args.args[1:], ('board', ['--one', 'two words']))

    def test_python_reserves_one_worker_for_the_archive(self):
        from emberbsd_sdk import jobserver
        self.invoke('init', '--target', 'aarch64', '--backend', 'python')
        with patch.object(app_cli, 'resolve_jobs', return_value=4), \
                patch.object(jobserver, 'host_budget') as budget, \
                patch.object(jobserver, 'slots', wraps=jobserver.slots) as slots:
            budget.return_value.__enter__.return_value = ''
            self.invoke('build')
            slots.assert_called_once_with('', 1)

    def test_python_reuses_selected_roots_until_the_database_changes(self):
        self.invoke('init', '--target', 'aarch64', '--backend', 'python',
                    '--package', 'devel/tool@native')
        database = self.host / 'pkgdb'
        database.mkdir(exist_ok=True)
        with patch.object(app_cli, '_installed_roots', return_value={'devel/tool@native': 'tool-1'}) as query:
            self.invoke('build')
            self.invoke('build')
            self.assertEqual(query.call_count, 1)
            (database / 'tool-2').mkdir()
            query.return_value = {}
            with self.assertRaisesRegex(SDKError, 'app deps'):
                self.invoke('build')
            self.assertEqual(query.call_count, 2)

    def test_source_and_zip_help(self):
        path = self.root / 'client.pyz'
        client_bundle.package_client(path)
        for entry in (path, Path(__file__).resolve().parents[1] / 'scripts/packages.py'):
            result = subprocess.run([sys.executable, '-IBS', entry, '--config', 'missing', 'app', '--help'],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('symbolize', result.stdout)
            self.assertIn('build the selected executable', result.stdout)
            self.assertNotIn('debug', result.stdout)
            result = subprocess.run([sys.executable, '-IBS', entry, '--config', 'missing', 'app', 'vendor', '--help'],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('.ember-build/vendor.previous', result.stdout)
