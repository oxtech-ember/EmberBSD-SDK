# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Device run, SSH delivery, remote debugging and local symbolization contracts."""

import hashlib
from pathlib import Path
import shlex
import subprocess
from unittest.mock import patch

from test_core import TemporaryCase
from emberbsd_sdk import app_device


class AppDeviceTests(TemporaryCase):
    def setUp(self):
        super().setUp()
        self.executable = self.write('application', b'ELF application bytes', 0o755)
        self.prefix = self.root / 'prefix'
        self.prefix.mkdir()
        self.write('prefix/bin/ssh', b'#!/bin/sh\n', 0o755)
        self.sysroot = self.root / 'sysroot'
        self.sysroot.mkdir()
        self.remote = {}
        self.commands = []

    def transport(self, command, **kwargs):
        command = list(map(str, command))
        self.commands.append((command, kwargs))
        if command[0].endswith('/ssh'):
            remote_command = command[-1]
            if remote_command.startswith('sh -c '):
                expected = hashlib.sha256(self.executable.read_bytes()).hexdigest()
                remote_path = f'.ember-apps/{expected}'
                if 'stdin' in kwargs:
                    self.remote[remote_path] = kwargs['stdin'].read()
                    self.assertIn('sha256 -q', remote_command)
                elif self.remote.get(remote_path) != self.executable.read_bytes():
                    return subprocess.CompletedProcess(command, 42, b'', b'')
                return subprocess.CompletedProcess(command, 0, b'', b'')
            return subprocess.CompletedProcess(command, 7, b'', b'')
        return subprocess.CompletedProcess(command, 0, b'', b'')

    def test_run_delivers_once_per_content_and_returns_remote_status(self):
        with patch.object(app_device.subprocess, 'run', side_effect=self.transport):
            first = app_device.run_device(self.executable, 'dev@board', ['a b', "x'; touch /tmp/no"],
                                          debug=False, sysroot=self.sysroot, host_prefix=self.prefix)
            second = app_device.run_device(self.executable, 'dev@board', [], debug=False,
                                           sysroot=self.sysroot, host_prefix=self.prefix)
        self.assertEqual((first, second), (7, 7))
        self.assertEqual(len(self.remote), 1)
        self.assertEqual(next(iter(self.remote.values())), self.executable.read_bytes())
        ssh_calls = [call for call in self.commands if call[0][0].endswith('/ssh')]
        self.assertEqual(len(ssh_calls), 5)
        for command, _ in ssh_calls:
            self.assertIn('StrictHostKeyChecking=yes', command)
            self.assertIn('BatchMode=yes', command)
            self.assertIn('PasswordAuthentication=no', command)
        self.assertEqual(sum('stdin' in opts for _, opts in ssh_calls), 1)
        run_command = ssh_calls[2][0][-1]
        self.assertIn(shlex.quote("x'; touch /tmp/no"), run_command)

    def test_debug_uses_stdio_gdbserver_and_local_symbols(self):
        gdb = self.write('prefix/bin/gdb', b'#!/bin/sh\n', 0o755)
        with patch.object(app_device.subprocess, 'run', side_effect=self.transport):
            result = app_device.run_device(self.executable, 'board', ['hello world'], debug=True,
                                           sysroot=self.sysroot, host_prefix=self.prefix)
        self.assertEqual(result, 0)
        command = next(command for command, _ in self.commands if command[0] == str(gdb))
        joined = ' '.join(command)
        self.assertIn(str(self.executable), joined)
        self.assertIn(str(self.sysroot), joined)
        self.assertIn('target remote |', joined)
        self.assertIn('gdbserver', joined)
        self.assertIn("gdbserver -", joined)
        self.assertIn('StrictHostKeyChecking=yes', joined)
        self.assertIn(shlex.quote('hello world'), joined)

    def test_debug_requires_gdb_before_any_device_transport(self):
        with patch.object(app_device.subprocess, 'run', side_effect=self.transport) as run:
            with self.assertRaisesRegex(RuntimeError, 'gdb is not installed'):
                app_device.run_device(self.executable, 'board', [], debug=True,
                                      sysroot=self.sysroot, host_prefix=self.prefix)
        run.assert_not_called()

    def test_rejects_unsafe_or_incomplete_inputs_before_transport(self):
        with patch.object(app_device.subprocess, 'run', side_effect=self.transport) as run:
            for device in ('', '-oProxyCommand=x', 'host name', 'host\nname'):
                with self.subTest(device=device), self.assertRaises(ValueError):
                    app_device.run_device(self.executable, device, [], debug=False,
                                          sysroot=self.sysroot, host_prefix=self.prefix)
            with self.assertRaises(ValueError):
                app_device.run_device(self.executable, 'board', ['bad\0arg'], debug=False,
                                      sysroot=self.sysroot, host_prefix=self.prefix)
        run.assert_not_called()

    def test_delivery_failure_is_explicit(self):
        with patch.object(app_device, '_capture', return_value=subprocess.CompletedProcess(
                ['ssh'], 255, b'', b'Host key verification failed')):
            with self.assertRaisesRegex(RuntimeError, 'Host key verification failed'):
                app_device._deliver('ssh', 'board', self.executable,
                                    '/tmp/emberbsd-apps/' + 'a' * 64 + '/app', 'a' * 64)

    def test_symbolize_uses_prefix_llvm_addr2line(self):
        tool = self.write('prefix/bin/llvm-addr2line', b'#!/bin/sh\n', 0o755)
        with patch.object(app_device.subprocess, 'run', side_effect=self.transport):
            result = app_device.symbolize(self.executable, ['0x1234', 'ff'], host_prefix=self.prefix)
        self.assertEqual(result, 0)
        command = self.commands[-1][0]
        self.assertEqual(command[:2], [str(tool), '-f'])
        self.assertEqual(command[-2:], ['0x1234', 'ff'])

    def test_symbolize_rejects_non_hex_addresses(self):
        with patch.object(app_device.subprocess, 'run', side_effect=self.transport) as run:
            with self.assertRaises(ValueError):
                app_device.symbolize(self.executable, ['0x1; rm -rf /'], host_prefix=self.prefix)
        run.assert_not_called()


if __name__ == '__main__':
    import unittest
    unittest.main()
