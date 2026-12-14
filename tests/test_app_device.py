# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Device run, content cache, SSH multiplexing and local symbolization contracts."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import patch

from test_core import TemporaryCase
from emberbsd_sdk import app_device


class AppDeviceTests(TemporaryCase):
    def setUp(self):
        super().setUp()
        self.prefix = self.root / 'prefix'
        self.prefix.mkdir()
        self.ssh_log = self.root / 'ssh-calls'
        # The fake SSH server runs on the CI host. Model the EmberBSD commands
        # with real file metadata and contents, independent of the host utilities.
        self.write('device-bin/stat', (
            f'#!{sys.executable} -IS\n'
            'import os, stat, sys\n'
            '_, flag, fmt, path = sys.argv\n'
            'if flag != "-f": raise SystemExit(2)\n'
            's = os.lstat(path)\n'
            'print({"%u": s.st_uid, "%Lp": format(stat.S_IMODE(s.st_mode), "o"),\n'
            '       "%l": s.st_nlink, "%m": int(s.st_mtime), "%z": s.st_size}[fmt])\n'
        ), 0o755)
        self.write('device-bin/sha256', (
            f'#!{sys.executable} -IS\n'
            'import hashlib, os, sys, time\n'
            '_, flag, path = sys.argv\n'
            'if flag != "-q": raise SystemExit(2)\n'
            'ready = os.environ.get("EMBER_TEST_SHA_READY")\n'
            'release = os.environ.get("EMBER_TEST_SHA_RELEASE")\n'
            'if ready and not os.path.exists(ready):\n'
            '    open(ready, "w").close()\n'
            '    while release and not os.path.exists(release): time.sleep(0.01)\n'
            'with open(path, "rb") as stream:\n'
            '    print(hashlib.file_digest(stream, "sha256").hexdigest())\n'
        ), 0o755)
        flock_helper = self.root / 'device-bin/flock-helper.py'
        self.write('device-bin/flock-helper.py', (
            'import fcntl, os, sys, time\n'
            'fcntl.flock(9, fcntl.LOCK_EX)\n'
            'ready = os.environ.get("EMBER_TEST_FLOCK_READY")\n'
            'release = os.environ.get("EMBER_TEST_FLOCK_RELEASE")\n'
            'if ready and not os.path.exists(ready):\n'
            '    open(ready, "w").close()\n'
            '    while release and not os.path.exists(release): time.sleep(0.01)\n'
        ))
        self.write('device-bin/flock', (
            '#!/bin/sh\n'
            f'exec "{sys.executable}" -IS "{flock_helper}" "$@" 9<&0 </dev/null\n'
        ), 0o755)
        self.write('prefix/bin/ssh', (
            '#!/bin/sh\n'
            'printf "call\\n" >> "$EMBER_TEST_SSH_CALLS"\n'
            'remote=\n'
            'for argument do remote=$argument; done\n'
            'case $remote in\n'
            '  *\'head -c "$size" > "$tmp"\'*)\n'
            '    input=$(mktemp)\n'
            '    cat > "$input"\n'
            '    printf "%s\\n" "$(wc -c < "$input" | tr -d "[:space:]")" >> "$EMBER_TEST_UPLOAD_BYTES"\n'
            '    /bin/sh -c "$remote" < "$input"\n'
            '    status=$?\n'
            '    rm -f "$input"\n'
            '    exit "$status"\n'
            '    ;;\n'
            'esac\n'
            'exec /bin/sh -c "$remote"\n'
        ), 0o755)

    def sdk_invocation(self, operations, *, home=None):
        home = home or (self.root / 'remote-home')
        home.mkdir(parents=True, exist_ok=True)
        control = self.root / 'control-sockets'
        code = (
            'import hashlib, json, pathlib, sys; '
            'import emberbsd_sdk.app_device as app; '
            'app._control_directory = lambda: pathlib.Path(sys.argv[1]); '
            'app._control_path = lambda device: "/tmp/c" + hashlib.sha256(device.encode()).hexdigest()[:32]; '
            'items = json.loads(sys.argv[2]); '
            '[(print("RESULT:" + str(app.run_device(pathlib.Path(x["executable"]), '
            'x["device"], x["arguments"], host_prefix=pathlib.Path(sys.argv[3]))), file=sys.stderr)) '
            'for x in items]'
        )
        environment = os.environ.copy()
        environment.pop('EMBERBSD_DEVICE_CACHE_PARENT', None)
        environment.update(HOME=str(home), EMBER_TEST_SSH_CALLS=str(self.ssh_log),
                           EMBER_TEST_UPLOAD_BYTES=str(self.root / 'upload-bytes'),
                           PATH=str(self.root / 'device-bin') + os.pathsep + os.defpath,
                           PYTHONPATH=str(Path(__file__).resolve().parents[1] / 'src'))
        control.mkdir(mode=0o700, exist_ok=True)
        command = [sys.executable, '-B', '-c', code, str(control),
                   json.dumps(operations), str(self.prefix)]
        return command, environment

    def sdk_process(self, operations, *, home=None, input_data=b''):
        command, environment = self.sdk_invocation(operations, home=home)
        return subprocess.run(command, input=input_data, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, cwd=self.root, env=environment,
                              check=False)

    def test_one_miss_then_hit_reuses_content_and_safe_arguments(self):
        executable = self.write('app',
            '#!/bin/sh\nprintf "arg:<%s>\\n" "$@"\nIFS= read -r line || line=\nprintf "stdin:%s\\n" "$line"\nexit 17\n', 0o755)
        operations = [
            dict(executable=str(executable), device='dev@board',
                 arguments=['two words', "x'; touch $HOME/pwn"]),
            dict(executable=str(executable), device='dev@board', arguments=['second']),
        ]
        result = self.sdk_process(operations, input_data=b'first\nsecond\n')
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(result.stdout.decode(),
                         'arg:<two words>\narg:<x\'; touch $HOME/pwn>\nstdin:first\n'
                         'arg:<second>\nstdin:second\n')
        self.assertEqual(result.stderr.decode().splitlines(), ['RESULT:17', 'RESULT:17'])
        self.assertEqual(self.ssh_log.read_text().splitlines(), ['call'] * 5)
        self.assertFalse((self.root / 'remote-home/pwn').exists())
        cache = self.root / 'remote-home/.ember-apps'
        digest = hashlib.sha256(executable.read_bytes()).hexdigest()
        self.assertEqual((cache / digest).read_bytes(), executable.read_bytes())
        self.assertEqual((cache / digest).stat().st_mode & 0o777, 0o700)
        self.assertTrue((cache / '.lock').is_dir())
        self.assertEqual(list((cache / '.lock').iterdir()), [])

    def test_delta_upload_sends_changed_block_and_falls_back_when_base_was_evicted(self):
        block = app_device._BLOCK
        prefix = b'#!/bin/sh\n#'
        suffix = b'\nexit 0\n'
        size = block * 4

        def image(changes):
            contents = bytearray(prefix + b'a' * (size - len(prefix) - len(suffix)) + suffix)
            for offset, value in changes:
                contents[offset] = value
            return bytes(contents)

        first = image([])
        second = image([(block * 2 + 127, ord('b'))])
        third = image([(block * 2 + 127, ord('b')), (block + 511, ord('c'))])
        executable = self.write('large-app', first, 0o755)
        home = self.root / 'remote-home'
        cache = home / '.ember-apps'
        operation = [dict(executable=str(executable), device='dev@board', arguments=[])]
        upload_log = self.root / 'upload-bytes'

        result = self.sdk_process(operation, home=home)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(upload_log.read_text().splitlines(), [str(size)])
        first_digest = hashlib.sha256(first).hexdigest()
        self.assertEqual((cache / first_digest).read_bytes(), first)

        executable.write_bytes(second)
        result = self.sdk_process(operation, home=home)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(upload_log.read_text().splitlines(), [str(size), str(block)])
        second_digest = hashlib.sha256(second).hexdigest()
        self.assertEqual((cache / second_digest).read_bytes(), second)

        # A repeated run hits the exact digest and sends no upload bytes.
        result = self.sdk_process(operation, home=home)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(upload_log.read_text().splitlines(), [str(size), str(block)])

        # The local receipt still names version two. Removing that cache entry
        # simulates eviction between the probe and the delta upload.
        (cache / second_digest).unlink()
        executable.write_bytes(third)
        result = self.sdk_process(operation, home=home)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(upload_log.read_text().splitlines(),
                         [str(size), str(block), str(block), str(size)])
        third_digest = hashlib.sha256(third).hexdigest()
        self.assertEqual((cache / third_digest).read_bytes(), third)

        result = self.sdk_process(operation, home=home)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(upload_log.read_text().splitlines(),
                         [str(size), str(block), str(block), str(size)])

    def test_flock_releases_after_killed_owner_and_retains_lock_directory(self):
        home = self.root / 'remote-home'
        cache = home / '.ember-apps'
        cache.mkdir(parents=True, mode=0o700)
        lock = cache / '.lock'
        lock.mkdir(mode=0o700)
        owner_ready = self.root / 'owner-ready'
        release_owner = self.root / 'release-owner'
        shell = (
            'exec 9< "$1"; flock -x -w 30 0 <&9; '
            'printf "%s|%s\\n" "$$" "$(date +%s)" > "$2"; '
            'while [ ! -e "$3" ]; do sleep 0.01; done'
        )
        _, environment = self.sdk_invocation([], home=home)
        holder = subprocess.Popen(['/bin/sh', '-c', shell, 'lock-holder', str(lock),
                                   str(owner_ready), str(release_owner)],
                                  cwd=self.root, env=environment)
        try:
            deadline = time.monotonic() + 5
            while not owner_ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(owner_ready.exists(), 'the process must acquire the directory lock')
            (lock / 'owner').write_text(owner_ready.read_text())
            holder.kill()  # SIGKILL releases the kernel lock without shell cleanup.
            holder.wait(timeout=5)
        finally:
            release_owner.touch()
            if holder.poll() is None:
                holder.kill()
                holder.wait(timeout=5)

        executable = self.write('app', '#!/bin/sh\nexit 0\n', 0o755)
        result = self.sdk_process(
            [dict(executable=str(executable), device='board', arguments=[])], home=home)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertTrue(lock.is_dir(), 'the lock directory remains the flock target')
        self.assertEqual(list(lock.iterdir()), [], 'the next owner replaces then clears diagnostics')

    def test_flock_serializes_cache_work_and_is_released_before_application_run(self):
        home = self.root / 'remote-home'
        cache = home / '.ember-apps'
        cache.mkdir(parents=True, mode=0o700)
        lock = cache / '.lock'
        lock.mkdir(mode=0o700)
        owner_ready = self.root / 'owner-ready'
        release_owner = self.root / 'release-owner'
        sdk_sha_ready = self.root / 'sdk-sha-ready'
        release_sdk_sha = self.root / 'release-sdk-sha'
        release_app = home / 'release-app'
        running = None
        shell = (
            'exec 9< "$1"; flock -x -w 30 0 <&9; '
            'printf "%s|%s\\n" "$$" "$(date +%s)" > "$2"; '
            'while [ ! -e "$3" ]; do sleep 0.01; done'
        )
        _, environment = self.sdk_invocation([], home=home)
        holder = subprocess.Popen(['/bin/sh', '-c', shell, 'lock-holder', str(lock),
                                   str(owner_ready), str(release_owner)],
                                  cwd=self.root, env=environment)
        try:
            deadline = time.monotonic() + 5
            while not owner_ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(owner_ready.exists())
            (lock / 'owner').write_text(owner_ready.read_text())
            executable = self.write('app', (
                '#!/bin/sh\n'
                'if [ "$1" = hold ]; then\n'
                '  : > "$HOME/app-running"\n'
                '  while [ ! -e "$HOME/release-app" ]; do sleep 0.01; done\n'
                'fi\n'
                'exit 0\n'
            ), 0o755)
            operation = dict(executable=str(executable), device='board', arguments=[])
            command, env = self.sdk_invocation([operation], home=home)
            blocked = subprocess.Popen(command, cwd=self.root, env=env,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            time.sleep(0.1)
            self.assertIsNone(blocked.poll(), 'a live flock owner must serialize cache access')
            release_owner.touch()
            holder.wait(timeout=5)
            stdout, stderr = blocked.communicate(timeout=10)
            self.assertEqual(blocked.returncode, 0, stderr.decode())

            # The device process runs after the cache lock closes.
            (home / 'app-running').unlink(missing_ok=True)
            release_app.unlink(missing_ok=True)
            operation['arguments'] = ['hold']
            command, env = self.sdk_invocation([operation], home=home)
            env['EMBER_TEST_SHA_READY'] = str(sdk_sha_ready)
            env['EMBER_TEST_SHA_RELEASE'] = str(release_sdk_sha)
            running = subprocess.Popen(command, cwd=self.root, env=env,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            deadline = time.monotonic() + 5
            while not sdk_sha_ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(sdk_sha_ready.exists(), 'SDK acquired flock before cache verification')
            owner_record = (lock / 'owner').read_text().strip()
            self.assertRegex(owner_record, r'^[0-9]+\|[0-9]+$')
            release_sdk_sha.touch()
            deadline = time.monotonic() + 5
            while not (home / 'app-running').exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue((home / 'app-running').exists(), 'application reached its long run phase')
            quick_executable = self.write('quick-app', '#!/bin/sh\nexit 0\n', 0o755)
            quick = self.sdk_process([dict(executable=str(quick_executable),
                                           device='board', arguments=[])], home=home)
            self.assertEqual(quick.returncode, 0, quick.stderr.decode())
            (home / 'release-app').touch()
            _, stderr = running.communicate(timeout=10)
            self.assertEqual(running.returncode, 0, stderr.decode())
        finally:
            release_owner.touch()
            release_sdk_sha.touch()
            release_app.touch()
            if holder.poll() is None:
                holder.kill()
                holder.wait(timeout=5)
            if running is not None and running.poll() is None:
                running.wait(timeout=5)

    def test_control_socket_is_private_short_and_separate_by_destination(self):
        with patch.object(app_device, '_control_directory', return_value=Path('/tmp')):
            one = app_device._control_path('alice@board.example')
            same = app_device._control_path('alice@board.example')
            other_user = app_device._control_path('bob@board.example')
            other_host = app_device._control_path('alice@other.example')
        self.assertEqual(one, same)
        self.assertNotEqual(one, other_user)
        self.assertNotEqual(one, other_host)
        self.assertLess(len(os.fsencode(one)), 96)
        command = app_device._ssh_command('ssh', 'alice@board.example', ['true'], one)
        self.assertIn('ControlMaster=auto', command)
        self.assertIn('ControlPersist=60', command)
        self.assertIn('StrictHostKeyChecking=yes', command)
        self.assertIn(f'ControlPath={one}', command)
        self.assertNotIn('StrictHostKeyChecking=no', command)
        self.assertNotIn('UserKnownHostsFile=/dev/null', command)

    def test_retention_preserves_active_hardlinks_and_foreign_entries(self):
        home = self.root / 'remote-home'
        operations = []
        executables = []
        for index in range(5):
            executable = self.write(f'app-{index}', f'#!/bin/sh\n# version {index}\nexit 0\n', 0o755)
            executables.append(executable)
            operations.append(dict(executable=str(executable), device='board', arguments=[]))
        first = hashlib.sha256(executables[0].read_bytes()).hexdigest()
        result = self.sdk_process(operations, home=home)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        cache = home / '.ember-apps'
        self.assertTrue((cache / first).is_file())
        (cache / 'foreign-note').write_text('leave this alone')
        corrupt = cache / ('f' * 64)
        corrupt.write_text('not a matching executable')
        corrupt.chmod(0o700)
        link_target = cache / ('e' * 64)
        link_target.symlink_to(cache / 'foreign-note')
        active = cache / ('.use.' + first + '.external-reader')
        os.link(cache / first, active)
        for index in range(5, 7):
            executable = self.write(f'app-{index}', f'#!/bin/sh\n# version {index}\nexit 0\n', 0o755)
            result = self.sdk_process([dict(executable=str(executable), device='board', arguments=[])], home=home)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertTrue((cache / first).is_file(), 'an active hard-link reader must protect its cache entry')
        active.unlink()
        executable = self.write('app-7', '#!/bin/sh\n# version 7\nexit 0\n', 0o755)
        result = self.sdk_process([dict(executable=str(executable), device='board', arguments=[])], home=home)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        versions = [p for p in cache.iterdir() if len(p.name) == 64 and not p.is_symlink()
                    and all(c in '0123456789abcdef' for c in p.name)
                    and hashlib.sha256(p.read_bytes()).hexdigest() == p.name]
        self.assertLessEqual(len(versions), 5)
        self.assertFalse((cache / first).exists())
        self.assertEqual((cache / 'foreign-note').read_text(), 'leave this alone')
        self.assertEqual(corrupt.read_text(), 'not a matching executable')
        self.assertTrue(link_target.is_symlink())

    def test_symlink_cache_root_and_corrupt_matching_entry_are_not_replaced(self):
        executable = self.write('app', '#!/bin/sh\nexit 0\n', 0o755)
        home = self.root / 'remote-home'
        home.mkdir()
        outside = self.root / 'outside'
        outside.mkdir()
        (home / '.ember-apps').symlink_to(outside, target_is_directory=True)
        operation = [dict(executable=str(executable), device='board', arguments=[])]
        result = self.sdk_process(operation, home=home)
        self.assertIn(b'unsafe application cache', result.stderr)
        self.assertTrue((home / '.ember-apps').is_symlink())
        self.assertEqual(list(outside.iterdir()), [])

        (home / '.ember-apps').unlink()
        (home / '.ember-apps').mkdir(mode=0o700)
        digest = hashlib.sha256(executable.read_bytes()).hexdigest()
        target = home / '.ember-apps' / digest
        target.write_text('foreign bytes')
        target.chmod(0o700)
        calls_before = len(self.ssh_log.read_text().splitlines())
        result = self.sdk_process(operation, home=home)
        self.assertIn(b'unsafe or corrupt', result.stderr)
        self.assertEqual(target.read_text(), 'foreign bytes')
        self.assertEqual(len(self.ssh_log.read_text().splitlines()) - calls_before, 1)

    def test_rejects_unsafe_inputs_before_transport(self):
        executable = self.write('app', b'ELF application bytes', 0o755)
        with patch.object(app_device.subprocess, 'run') as run:
            for device in ('', '-oProxyCommand=x', 'host name', 'host\nname'):
                with self.subTest(device=device), self.assertRaises(ValueError):
                    app_device.run_device(executable, device, [], host_prefix=self.prefix)
            with self.assertRaises(ValueError):
                app_device.run_device(executable, 'board', ['bad\0arg'], host_prefix=self.prefix)
        run.assert_not_called()

    def test_symbolize_uses_prefix_llvm_addr2line(self):
        executable = self.write('application', b'ELF application bytes', 0o755)
        tool = self.write('prefix/bin/llvm-addr2line', b'#!/bin/sh\n', 0o755)
        with patch.object(app_device.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run:
            result = app_device.symbolize(executable, ['0x1234', 'ff'], host_prefix=self.prefix)
        self.assertEqual(result, 0)
        self.assertEqual(run.call_args.args[0][:2], [str(tool), '-f'])
        self.assertEqual(run.call_args.args[0][-2:], ['0x1234', 'ff'])

    def test_symbolize_rejects_non_hex_addresses(self):
        executable = self.write('application', b'ELF application bytes', 0o755)
        with patch.object(app_device.subprocess, 'run') as run:
            with self.assertRaises(ValueError):
                app_device.symbolize(executable, ['0x1; rm -rf /'], host_prefix=self.prefix)
        run.assert_not_called()


if __name__ == '__main__':
    import unittest
    unittest.main()
