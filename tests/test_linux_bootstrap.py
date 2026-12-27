#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
import io
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from emberbsd_sdk import workspace

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/linux-bootstrap.py'
spec = importlib.util.spec_from_file_location('linux_bootstrap', SCRIPT)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

FINGERPRINT = 'a' * 64
BOOTSTRAP_HELP = '''Usage: bootstrap
  --unprivileged --compiler clang --prefix PREFIX --workdir DIR --pkgdbdir DIR
  --bootstrap-mk-fragment FILE --mk-fragment FILE
'''


class LinuxBootstrapTests(unittest.TestCase):
    def test_help_is_available_without_bootstrap_inputs(self):
        result = subprocess.run([sys.executable, str(SCRIPT), '--help'], text=True,
                                stdout=subprocess.PIPE, check=True)
        self.assertIn('--bootstrap-fragment', result.stdout)
        self.assertIn('--export-stages', result.stdout)

    def test_absolute_file_requires_executable_when_requested(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'tool'
            path.write_text('tool')
            with self.assertRaisesRegex(ValueError, 'must be executable'):
                module.absolute_file(str(path), 'tool', executable=True)

    def test_absolute_file_rejects_paths_with_whitespace(self):
        with tempfile.TemporaryDirectory(prefix='linux bootstrap ') as temporary:
            path = Path(temporary) / 'tool'
            path.write_text('tool')
            with self.assertRaisesRegex(ValueError, 'whitespace'):
                module.absolute_file(str(path), 'tool')

    def test_export_result_must_match_root_and_fingerprint(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / 'stages'
            root.mkdir()
            outside = Path(temporary) / 'other' / FINGERPRINT
            bootstrap = outside / 'pkgsrc/bootstrap/bootstrap'
            bootstrap.parent.mkdir(parents=True)
            self.make_executable(bootstrap)
            with self.assertRaisesRegex(ValueError, 'does not match'):
                module.exported_bootstrap(json.dumps({
                    'directory': str(outside),
                    'fingerprint': FINGERPRINT,
                }), root)

    def test_linux_run_uses_one_export_and_locks_stage_through_bootstrap(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            args = self.arguments(root)
            stages = Path(args[args.index('--export-stages') + 1])
            ports = Path(args[args.index('--ports-source') + 1])
            sdk = Path(args[args.index('--sdk-source') + 1])
            python = Path(args[args.index('--python') + 1])
            bootstrap_fragment = Path(args[args.index('--bootstrap-fragment') + 1])
            mk_fragment = Path(args[args.index('--mk-fragment') + 1])
            seed = Path(args[args.index('--seed-prefix') + 1])
            prefix = Path(args[args.index('--prefix') + 1])
            workdir = Path(args[args.index('--workdir') + 1])
            pkgdb = Path(args[args.index('--pkgdbdir') + 1])
            self.make_executable(python)
            ports.mkdir()
            sdk.mkdir()
            (ports / 'scripts').mkdir()
            (ports / 'scripts/pkgsrc-export-stage.py').write_text('#!/bin/sh\n')
            seed_bin = seed / 'bin'
            seed_bin.mkdir(parents=True)
            clang = self.make_executable(seed_bin / 'clang')
            clangxx = self.make_executable(seed_bin / 'clang++')
            readelf = self.make_executable(seed_bin / 'llvm-readelf')
            git = self.make_executable(root / 'git')
            patch_tool = self.make_executable(root / 'patch')
            bootstrap_fragment.parent.mkdir(parents=True)
            bootstrap_fragment.write_text(f'TOOLS_PATH.readelf={readelf.absolute()}\n')
            mk_fragment.write_text('include /stages/pkgsrc/EMBERBSD-DEFAULTS-MK.CONF\n')

            events = []
            locked = [False]
            commands = []

            def fake_run(command, **kwargs):
                command = [str(word) for word in command]
                commands.append(command)
                if command[1:2] == ['-c']:
                    events.append('python-probe')
                    return subprocess.CompletedProcess(command, 0)
                if any(Path(word).name == 'pkgsrc-export-stage.py' for word in command):
                    events.append('export')
                    stage = stages / FINGERPRINT
                    bootstrap = stage / 'pkgsrc/bootstrap/bootstrap'
                    bootstrap.parent.mkdir(parents=True)
                    self.make_executable(bootstrap)
                    receipt = stage / 'pkgsrc-export.json'
                    receipt.write_text('{}')
                    response = json.dumps({'directory': str(stage),
                                           'fingerprint': FINGERPRINT, 'reused': False})
                    return subprocess.CompletedProcess(command, 0, stdout=response)
                if command[-1:] == ['--help']:
                    events.append('help')
                    self.assertTrue(locked[0])
                    return subprocess.CompletedProcess(command, 0, stdout=BOOTSTRAP_HELP, stderr='')
                events.append('bootstrap')
                self.assertTrue(locked[0])
                self.assertIn('--bootstrap-mk-fragment', command)
                self.assertIn('--mk-fragment', command)
                self.assertIn('--pkgdbdir', command)
                self.assertTrue(prefix.is_dir())
                self.assertEqual(list(prefix.iterdir()), [])
                return subprocess.CompletedProcess(command, 0)

            def acquire_source_lock(tree, ports_root, stack):
                self.assertEqual(tree, (stages / FINGERPRINT / 'pkgsrc').resolve())
                self.assertEqual(ports_root, ports.resolve())
                events.append('lock')
                locked[0] = True
                def release():
                    locked[0] = False
                    events.append('unlock')
                stack.callback(release)

            with patch.object(module.sys, 'platform', 'linux'), \
                 patch.object(module.subprocess, 'run', side_effect=fake_run), \
                 patch.object(workspace, 'lock_source_query', side_effect=acquire_source_lock):
                self.assertEqual(module.main(args), 0)

            export_commands = [command for command in commands
                               if any(Path(word).name == 'pkgsrc-export-stage.py' for word in command)]
            self.assertEqual(len(export_commands), 1)
            self.assertIn('prepare', export_commands[0])
            self.assertNotIn('fingerprint', export_commands[0])
            bootstrap_commands = [command for command in commands
                                  if command and command[0].endswith('/bootstrap')]
            self.assertEqual(len(bootstrap_commands), 2)
            self.assertEqual(events, ['python-probe', 'export', 'lock', 'help', 'bootstrap', 'unlock'])
            self.assertEqual(bootstrap_commands[-1][0],
                             str((stages / FINGERPRINT / 'pkgsrc/bootstrap/bootstrap').resolve()))
            anchor = prefix / 'etc/emberbsd-release-root.pem'
            self.assertEqual(anchor.read_bytes(), (SCRIPT.parents[1] / 'trust' / anchor.name).read_bytes())
            self.assertEqual((prefix / 'etc/pkg_install.conf').read_text(),
                             f'CERTIFICATE_ANCHOR_PKGS={anchor}\n')
            self.assertTrue(workdir.parent.is_dir())
            self.assertTrue(pkgdb.parent.is_dir())

    def test_nonempty_prefix_is_refused_before_export(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            args = self.arguments(root)
            Path(args[args.index('--sdk-source') + 1]).mkdir()
            ports = Path(args[args.index('--ports-source') + 1])
            (ports / 'scripts').mkdir(parents=True)
            (ports / 'scripts/pkgsrc-export-stage.py').write_text('#!/bin/sh\n')
            seed_bin = Path(args[args.index('--seed-prefix') + 1]) / 'bin'
            seed_bin.mkdir(parents=True)
            for name in ('clang', 'clang++', 'llvm-readelf'):
                self.make_executable(seed_bin / name)
            self.make_executable(Path(args[args.index('--python') + 1]))
            self.make_executable(Path(args[args.index('--git') + 1]))
            self.make_executable(Path(args[args.index('--patch') + 1]))
            bootstrap_fragment = Path(args[args.index('--bootstrap-fragment') + 1])
            bootstrap_fragment.parent.mkdir()
            bootstrap_fragment.write_text(f"TOOLS_PATH.readelf={(seed_bin / 'llvm-readelf').absolute()}\n")
            Path(args[args.index('--mk-fragment') + 1]).write_text('include defaults.mk\n')
            prefix = Path(args[args.index('--prefix') + 1])
            prefix.mkdir()
            (prefix / 'existing').write_text('keep')
            with patch.object(module.sys, 'platform', 'linux'), \
                 patch.object(module.subprocess, 'run') as run:
                self.assertEqual(module.main(args), 1)
            run.assert_not_called()
            self.assertEqual((prefix / 'existing').read_text(), 'keep')

    def test_plan_uses_fingerprint_placeholder_without_export(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            args = self.arguments(root)
            Path(args[args.index('--sdk-source') + 1]).mkdir()
            ports = Path(args[args.index('--ports-source') + 1])
            (ports / 'scripts').mkdir(parents=True)
            (ports / 'scripts/pkgsrc-export-stage.py').write_text('#!/bin/sh\n')
            seed_bin = Path(args[args.index('--seed-prefix') + 1]) / 'bin'
            seed_bin.mkdir(parents=True)
            for name in ('clang', 'clang++', 'llvm-readelf'):
                self.make_executable(seed_bin / name)
            self.make_executable(Path(args[args.index('--python') + 1]))
            self.make_executable(Path(args[args.index('--git') + 1]))
            self.make_executable(Path(args[args.index('--patch') + 1]))
            bootstrap_fragment = Path(args[args.index('--bootstrap-fragment') + 1])
            bootstrap_fragment.parent.mkdir()
            bootstrap_fragment.write_text(f"TOOLS_PATH.readelf={(seed_bin / 'llvm-readelf').absolute()}\n")
            Path(args[args.index('--mk-fragment') + 1]).write_text('include defaults.mk\n')
            output = io.StringIO()
            with patch.object(module.sys, 'platform', 'linux'), \
                 patch.object(module.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)), \
                 redirect_stdout(output):
                self.assertEqual(module.main(args + ['--plan']), 0)
            self.assertIn('<fingerprint>', output.getvalue())
            self.assertNotIn('CURRENT', output.getvalue())
            self.assertFalse((root / 'stages').exists())

    @staticmethod
    def make_executable(path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('#!/bin/sh\nexit 0\n')
        path.chmod(0o755)
        return path

    def arguments(self, root):
        return [
            '--sdk-source', str(root / 'sdk'), '--ports-source', str(root / 'ports'),
            '--python', str(root / 'host/bin/python3.15'), '--git', str(root / 'git'),
            '--patch', str(root / 'patch'), '--seed-prefix', str(root / 'seed'),
            '--clang', str(root / 'seed/bin/clang'), '--clangxx', str(root / 'seed/bin/clang++'),
            '--readelf', str(root / 'seed/bin/llvm-readelf'), '--export-stages', str(root / 'stages'),
            '--prefix', str(root / 'prefix'), '--workdir', str(root / 'work/bootstrap'),
            '--pkgdbdir', str(root / 'prefix/pkgdb'),
            '--bootstrap-fragment', str(root / 'config/bootstrap.mk'),
            '--mk-fragment', str(root / 'config/mk.conf'),
        ]


if __name__ == '__main__':
    unittest.main()
