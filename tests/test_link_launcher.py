# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Native link-slot exclusion, inherited-session and descendant-drain checks."""

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from test_core import TemporaryCase, SDK_SOURCE
from emberbsd_sdk import link_launcher, link_slots
from emberbsd_sdk.errors import SDKError

# The launcher with one link slot in the test directory instead of the host's.
_LAUNCHER = ('import sys; sys.path.insert(0, sys.argv[1]); from emberbsd_sdk import link_slots, link_launcher;'
             'link_slots.directory = lambda: sys.argv[2]; link_slots.slot_count = lambda: 1;'
             'raise SystemExit(link_launcher.main(sys.argv[3:]))')


@unittest.skipUnless(sys.platform in ('darwin', 'linux', 'netbsd11'), 'native Darwin, Linux and EmberBSD launcher contracts')
class LauncherTests(TemporaryCase):
    def setUp(self):
        super().setUp()
        self.slots = self.root / 'slots'
        self.slots.mkdir(mode=0o700)
        for name, value in (('directory', lambda: str(self.slots)), ('slot_count', lambda: 1)):
            patcher = patch.object(link_slots, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(os.environ.pop, link_slots.HELD, None)

    def argv(self, code, *args):
        return [sys.executable, '-B', '-c', _LAUNCHER, str(SDK_SOURCE / 'src'), str(self.slots),
                '--', sys.executable, '-B', '-c', code, *map(str, args)]

    @contextmanager
    def held(self):
        with (self.slots / 'slot-0').open('a') as slot:
            fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def start(self, code, *args):
        child = subprocess.Popen(self.argv(code, *args), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: child.poll() is None and (child.terminate(), child.communicate(timeout=20)))
        return child

    def ready(self, path):
        end = time.monotonic() + 15
        while time.monotonic() < end:
            if path.exists() and path.stat().st_size:
                return path.read_text()
            time.sleep(.02)
        self.fail('fixture did not become ready')

    def unlocked(self):
        try:
            with self.held():
                pass
        except BlockingIOError as error:
            raise SDKError('the link slot is held') from error

    def test_stdio_argv_environment_cwd_and_session(self):
        code = ('import os,sys; assert os.getsid(0)==int(sys.argv[1]);'
                'assert os.getpgrp()==os.getpid(); assert os.getcwd()==sys.argv[2];'
                'assert os.environ["LAUNCHER_TEST"]=="inherited";'
                'assert sys.argv[3:]==["", "a b", "$(no shell)"];'
                'sys.stdout.buffer.write(sys.stdin.buffer.read());'
                'sys.stderr.buffer.write(b"err\\x00"); raise SystemExit(7)')
        result = subprocess.run(self.argv(code, os.getsid(0), self.root, '', 'a b', '$(no shell)'),
                                cwd=self.root, env=dict(os.environ, LAUNCHER_TEST='inherited'),
                                input=b'in\xff\x00', stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (7, b'in\xff\x00', b'err\x00'))
        self.unlocked()

    def test_waiter_does_not_start_until_release(self):
        ready = self.root / 'ready'
        with self.held():
            child = self.start('from pathlib import Path;import sys;Path(sys.argv[1]).write_text("started")', ready)
            time.sleep(.3)
            self.assertIsNone(child.poll())
            self.assertFalse(ready.exists())
        out, err = child.communicate(timeout=20)
        self.assertEqual(child.returncode, 0, err)
        self.assertEqual(ready.read_text(), 'started')
        self.unlocked()

    def test_interrupt_waiter_starts_no_command(self):
        ready = self.root / 'must-not-exist'
        with self.held():
            child = self.start('from pathlib import Path;import sys;Path(sys.argv[1]).touch()', ready)
            time.sleep(.3)
            child.terminate()
            out, err = child.communicate(timeout=20)
            self.assertEqual(child.returncode, 143, err)
            self.assertFalse(ready.exists())
        self.unlocked()

    def test_two_commands_are_serial(self):
        log = self.root / 'order'
        code = ('from pathlib import Path;import sys,time; p=Path(sys.argv[1]);'
                'f=p.open("a");f.write(sys.argv[2]+" start\\n");f.flush();'
                'time.sleep(.35);f.write(sys.argv[2]+" end\\n");f.close()')
        first = self.start(code, log, 'a')
        self.ready(log)
        second = self.start(code, log, 'b')
        for child in (first, second):
            out, err = child.communicate(timeout=20)
            self.assertEqual(child.returncode, 0, err)
        self.assertEqual(log.read_text().splitlines(), ['a start', 'a end', 'b start', 'b end'])
        self.unlocked()

    def descendant(self, orphan):
        ready = self.root / 'descendant'
        heartbeat = self.root / 'heartbeat'
        code = '''import os,signal,sys,time
from pathlib import Path
if os.fork()==0:
    signal.signal(signal.SIGTERM,signal.SIG_IGN)
    Path(sys.argv[1]).write_text(str(os.getpid()))
    while True:
        with Path(sys.argv[2]).open('ab') as f: f.write(b'x')
        time.sleep(.02)
while not Path(sys.argv[1]).exists():time.sleep(.01)
'''
        code += 'raise SystemExit(0)\n' if orphan else 'time.sleep(60)\n'
        child = self.start(code, ready, heartbeat)
        pid = int(self.ready(ready))
        if not orphan:
            # The direct child and its TERM-ignoring descendant are in the
            # inherited session, which the outer build controller can see.
            self.assertEqual(os.getsid(pid), os.getsid(0))
            with self.assertRaises(SDKError):
                self.unlocked()
            child.terminate()
        out, err = child.communicate(timeout=25)
        self.assertEqual(child.returncode, 125 if orphan else 143, err)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        before = heartbeat.read_bytes()
        time.sleep(.1)
        self.assertEqual(heartbeat.read_bytes(), before)
        self.unlocked()

    def test_termination_drains_term_ignoring_descendant(self):
        self.descendant(False)

    def test_leader_success_with_live_descendant_is_failure_and_drained(self):
        self.descendant(True)

    def test_command_signal_and_spawn_failure(self):
        result = subprocess.run(self.argv('import os,signal;os.kill(os.getpid(),signal.SIGTERM)'),
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 143, result.stderr)
        with self.assertRaises(FileNotFoundError):
            link_launcher.run(['/no/such/executable'])
        self.unlocked()

    def test_signal_after_spawn_before_child_assignment_drains(self):
        original = subprocess.Popen
        spawned = []
        def after_spawn(*args, **kwargs):
            child = original(*args, **kwargs)
            if kwargs.get('process_group') == 0:
                spawned.append(child.pid)
                os.kill(os.getpid(), signal.SIGTERM)
            return child

        with patch.object(link_launcher.subprocess, 'Popen', side_effect=after_spawn):
            code = link_launcher.main(['--', sys.executable, '-c', 'import time;time.sleep(60)'])
        self.assertEqual(code, 143)
        self.assertEqual(len(spawned), 1)
        with self.assertRaises(ProcessLookupError):
            os.kill(spawned[0], 0)
        self.unlocked()

    def test_signal_on_entry_to_cleanup_does_not_release_early(self):
        original = link_launcher.LinkGroup.stop
        def cleanup(group):
            os.kill(os.getpid(), signal.SIGTERM)
            with self.assertRaises(SDKError):
                self.unlocked()
            original(group)

        with patch.object(link_launcher.LinkGroup, 'stop', cleanup):
            code = link_launcher.main(['--', sys.executable, '-c', 'pass'])
        self.assertEqual(code, 143)
        self.unlocked()

    def session_churn(self):
        # Short-lived chains in the inherited session, like a parallel build's
        # compiler drivers: rows vanish between ps and getsid() continuously.
        churn = subprocess.Popen(['/bin/sh', '-c', 'while :; do /bin/sh -c "/bin/sh -c /usr/bin/true & /usr/bin/true"; done'],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        def stop():
            churn.kill()
            churn.wait()
        self.addCleanup(stop)
        time.sleep(.3)
        self.assertEqual(os.getsid(churn.pid), os.getsid(0))

    def test_empty_group_is_proven_under_session_churn(self):
        self.session_churn()
        for _ in range(5):
            group = link_launcher.LinkGroup()
            group.start(['/usr/bin/true'])
            self.assertEqual(group.child.wait(timeout=20), 0)
            self.assertEqual(group.members(), set())
            group.stop()

    def test_live_group_member_is_found_under_session_churn(self):
        self.session_churn()
        ready = self.root / 'member'
        group = link_launcher.LinkGroup()
        group.start([sys.executable, '-B', '-c',
                     'import os,sys,time\nfrom pathlib import Path\n'
                     'if os.fork()==0:\n Path(sys.argv[1]).write_text(str(os.getpid()));time.sleep(60)\n'
                     'while not Path(sys.argv[1]).exists():time.sleep(.01)\n', str(ready)])
        self.assertEqual(group.child.wait(timeout=20), 0)
        pid = int(self.ready(ready))
        self.addCleanup(lambda: subprocess.run(['/bin/kill', '-9', str(pid)], stderr=subprocess.DEVNULL))
        self.assertEqual(group.members(), {pid})
        group.stop()
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)


if __name__ == '__main__':
    unittest.main()
