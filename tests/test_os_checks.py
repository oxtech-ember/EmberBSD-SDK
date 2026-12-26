# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Contracts for the source-tree OS check runner."""

from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from emberbsd_sdk import os_checks as qa, os_check_vm as vm
from emberbsd_sdk.errors import SDKError


class Checks(unittest.TestCase):
    def test_manifest(self):
        checks = qa.cases()
        self.assertEqual(len(checks), 41)
        self.assertEqual(len(checks), len(qa.SHELL) + sum(
            len(group.split()) for _, _, group in qa.PROGRAMS))
        rc = qa.guest_script(checks)
        for name in checks:
            self.assertEqual(rc.count('OS-RESULT ' + name + ' '), 1)
        self.assertIn('test "$(cat result)" = passed', rc)
        self.assertIn('timeout 30', rc)
        self.assertIn('modunload affinity_tester', rc)

    def test_results_are_complete(self):
        checks = {'a': 'true', 'b': 'true'}
        first = 'OS-RESULT a 0\n'
        second = 'OS-RESULT b 0\n'
        done = 'OS-DONE\n'
        ok = first + 'normal output\n' + second + done
        qa.check_results(ok, checks)
        for bad in (first, first + done, first + second, second + first + done,
                    first + ok, done + first + second, ok + done,
                    ok + 'panic: fault', ok.replace('a 0', 'a 1'),
                    ok.replace('b 0', 'b 124'), ok + 'OS-RESULT extra 0\n'):
            with self.subTest(bad=bad), self.assertRaises(SDKError):
                qa.check_results(bad, checks)

    def test_guest_failure_removes_transient_images(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'usr/mdec').mkdir(parents=True)
            for name in ('boot', 'bootxx_cd9660'):
                (root / 'usr/mdec' / name).touch()
            (root / 'kernel').touch()
            args = SimpleNamespace(target='amd64', work=root, tools=root, host_prefix=root,
                                   kernel=root / 'kernel', root=root, source=root)

            def command(cmd, **kwargs):
                if '-nic' in cmd:
                    self.assertEqual(cmd[cmd.index('-nic') + 1], 'none')
                    self.assertIn('tcg', cmd)
                    raise subprocess.TimeoutExpired(cmd, kwargs['timeout'])

            with patch.object(vm, '_stage'), \
                    patch.object(subprocess, 'check_output', return_value=''), \
                    patch.object(subprocess, 'run', side_effect=command), \
                    self.assertRaises(subprocess.TimeoutExpired):
                vm.run_guest(args, {}, '', None)
            self.assertEqual(list(root.glob('vm-*')), [])

    def test_no_stale_success_on_failed_repeat(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            args = SimpleNamespace(work=root, root=root / 'base', target='amd64', source=root, tools=root,
                                   kernel=root / 'kernel', host_prefix=root, jobs=1)
            (root / 'result.json').write_text('{}')
            with self.assertRaises(SDKError):
                qa.check(args)
            self.assertFalse((root / 'result.json').exists())
            self.assertFalse((root / '.lock').exists())


if __name__ == '__main__':
    unittest.main()
