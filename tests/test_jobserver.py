# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""The FIFO jobserver of profile-build."""

import os
import time
import signal
import select
import subprocess
import sys
from pathlib import Path
import unittest
import unittest.mock

from test_core import TemporaryCase
from emberbsd_sdk import jobserver
from emberbsd_sdk.errors import SDKError


class JobserverTests(TemporaryCase):
    def test_independent_clients_share_one_pool_and_recover_after_exit(self):
        with unittest.mock.patch('emberbsd_sdk.link_slots.directory', return_value=str(self.root)), \
                unittest.mock.patch('emberbsd_sdk.cpu_capacity.resolve_jobs', return_value=4):
            with jobserver.host_budget(self.root / 'first', 4, '') as first:
                with jobserver.host_budget(self.root / 'second', 4, '') as second:
                    self.assertEqual(jobserver.fifo(first), jobserver.fifo(second))
                    with jobserver.slots(first, 4) as available:
                        self.assertEqual(available, 3)  # one slot belongs to the second root
                with jobserver.slots(first, 4) as available:
                    self.assertEqual(available, 4)
            with jobserver.host_pool(4) as (_, descriptor):
                self.assertEqual(os.read(descriptor, 4), b'++++')
            with jobserver.host_budget(self.root / 'third', 2, '') as limited:
                with jobserver.slots(limited, 4) as available:
                    self.assertEqual(available, 2)

    def test_ports_workers_reserve_only_free_parent_slots(self):
        with jobserver.serve(self.root / 'parent', 4) as parent:
            with jobserver.slots(parent, 2):
                with jobserver.worker_pool(self.root / 'ports', 8, parent) as child:
                    with jobserver.slots(parent, 8) as left:
                        self.assertEqual(left, 1)
                    fd = os.open(child, os.O_RDWR | os.O_NONBLOCK)
                    try:
                        self.assertEqual(os.read(fd, 8), b'+++')
                    finally:
                        os.close(fd)
            with jobserver.slots(parent, 5) as recovered:
                self.assertEqual(recovered, 4)

    def test_serial_worker_pool_serves_one_implicit_token(self):
        with jobserver.worker_pool(self.root / 'serial', 8, '-j1') as child:
            descriptor = os.open(child, os.O_RDWR | os.O_NONBLOCK)
            self.addCleanup(os.close, descriptor)
            self.assertEqual(os.read(descriptor, 8), b'+')

    def test_limited_workers_borrow_released_host_slots_during_a_build(self):
        with unittest.mock.patch('emberbsd_sdk.link_slots.directory', return_value=str(self.root)), \
                unittest.mock.patch('emberbsd_sdk.cpu_capacity.resolve_jobs', return_value=6):
            with jobserver.worker_pool(self.root / 'a', 6, '') as host:
                fd = os.open(host, os.O_RDWR | os.O_NONBLOCK)
                self.addCleanup(os.close, fd)
                held = os.read(fd, 5)
                with jobserver.worker_pool(self.root / 'b', 3, '') as limited:
                    other = os.open(limited, os.O_RDWR | os.O_NONBLOCK)
                    self.addCleanup(os.close, other)
                    self.assertEqual(os.read(other, 8), b'+')
                    with self.assertRaises(BlockingIOError):
                        os.read(fd, 1)
                    os.write(fd, held)
                    self.assertTrue(select.select([other], [], [], 3)[0])
                    self.assertEqual(os.read(other, 8), b'++')
                    self.assertEqual(os.read(fd, 8), b'+++')
                    os.write(fd, b'+++')
                    # Even a child that exits without returning its tokens
                    # cannot leak them from the shared host pool.
                self.assertEqual(os.read(fd, 8), b'++++++')

    def test_idle_limited_ninja_has_slots_for_synchronous_phases(self):
        with jobserver.serve(self.root / 'p', 6) as parent:
            with jobserver.budget(self.root / 'c', 3, parent) as child:
                for _ in range(5):
                    time.sleep(.06)
                    with jobserver.slots(child, 3) as slots:
                        self.assertEqual(slots, 3)
                # When another client drains the parent, the idle client yields.
                with jobserver.slots(parent, 4) as taken:
                    self.assertEqual(taken, 4)
                    fd = os.open(self.root / 'p', os.O_RDWR | os.O_NONBLOCK)
                    self.addCleanup(os.close, fd)
                    self.assertTrue(select.select([fd], [], [], 3)[0])
                    self.assertEqual(os.read(fd, 2), b'++')
                    os.write(fd, b'++')

    def test_limited_worker_returns_idle_tokens_before_exit(self):
        with jobserver.serve(self.root / 'p', 4) as parent:
            fd = os.open(self.root / 'p', os.O_RDWR | os.O_NONBLOCK)
            self.addCleanup(os.close, fd)
            with jobserver.worker_pool(self.root / 'w', 4, parent) as local:
                client = os.open(local, os.O_RDWR | os.O_NONBLOCK)
                self.addCleanup(os.close, client)
                self.assertEqual(os.read(client, 4), b'++++')
                os.write(client, b'++')
                self.assertTrue(select.select([fd], [], [], 3)[0])
                self.assertEqual(os.read(fd, 4), b'++')
                os.write(fd, b'++')
            self.assertEqual(os.read(fd, 4), b'+++')

    def test_a_job_takes_the_free_tokens_and_gives_them_back(self):
        path = self.root / 'jobserver'
        with jobserver.serve(path, 4) as makeflags:
            self.assertEqual(makeflags, f'-j4 --jobserver-auth=fifo:{path}')
            with jobserver.slots(makeflags, 8) as first:
                # One implicit slot and the three tokens.
                self.assertEqual(first, 4)
                with jobserver.slots(makeflags, 8) as second:
                    self.assertEqual(second, 1)
            with jobserver.slots(makeflags, 2) as third:
                self.assertEqual(third, 2)
            with jobserver.slots(makeflags, 8) as fourth:
                self.assertEqual(fourth, 4)
        self.assertFalse(path.exists())

    def test_unsupported_parent_pipe_and_explicit_serial_budget(self):
        for flags in ('-j --jobserver-auth=3,4', ' -j1', '--jobs=1', '-j1 --jobserver-auth=fifo:/unused'):
            with self.subTest(flags=flags), jobserver.budget(self.root / 'fifo', 8, flags) as child:
                with jobserver.slots(child, 8) as jobs:
                    self.assertEqual(jobs, 1)

    def test_smaller_local_budget_reserves_parent_slots_and_returns_their_bytes(self):
        parent = self.root / 'parent'
        with jobserver.serve(parent, 5) as outer:
            descriptor = os.open(parent, os.O_RDWR | os.O_NONBLOCK)
            try:
                self.assertEqual(os.read(descriptor, 4), b'++++')
                os.write(descriptor, b'ABCD')
                with jobserver.budget(self.root / 'child', 3, outer) as child:
                    self.assertNotEqual(jobserver.fifo(child), str(parent))
                    with jobserver.slots(child, 9) as jobs:
                        self.assertEqual(jobs, 3)
                    self.assertEqual(os.read(descriptor, 2), b'CD')
                self.assertEqual(os.read(descriptor, 2), b'AB')
            finally:
                os.close(descriptor)

    def test_a_workspace_with_spaces_gets_a_usable_fifo(self):
        with jobserver.budget(self.root / 'name with space', 3, '') as flags:
            with jobserver.slots(flags, 8) as jobs:
                self.assertEqual(jobs, 3)

    def test_without_a_jobserver_a_job_uses_its_budget(self):
        with jobserver.slots('', 6) as jobs:
            self.assertEqual(jobs, 6)
        with jobserver.slots('-k', 1) as jobs:
            self.assertEqual(jobs, 1)

    def test_serial_or_unavailable_parent_jobserver_keeps_only_implicit_slot(self):
        for flags in ('-j1', '--jobs=1', '-j1 --jobserver-auth=fifo:/stale/missing',
                      '-j8', '-j8 --jobserver-auth=3,4',
                      '-j --jobserver-auth=3,4'):
            with self.subTest(flags=flags), jobserver.slots(flags, 8) as jobs:
                self.assertEqual(jobs, 1)

    def test_a_named_jobserver_must_be_a_fifo(self):
        regular = self.write('regular', '')
        with self.assertRaisesRegex(SDKError, 'is not a FIFO'):
            with jobserver.slots(f'--jobserver-auth=fifo:{regular}', 2):
                pass
        with self.assertRaisesRegex(SDKError, 'positive'):
            with jobserver.serve(self.root / 'x', 0):
                pass

    def test_a_leftover_path_is_replaced_and_a_directory_is_refused(self):
        path = self.write('jobserver', 'old')
        with jobserver.serve(path, 2) as makeflags:
            with jobserver.slots(makeflags, 4) as jobs:
                self.assertEqual(jobs, 2)
        (self.root / 'directory').mkdir()
        with self.assertRaisesRegex(SDKError, 'is a directory'):
            with jobserver.serve(self.root / 'directory', 2):
                pass
        with self.assertRaisesRegex(SDKError, 'cannot open the jobserver'):
            with jobserver.slots(f'--jobserver-auth=fifo:{self.root / "missing"}', 2):
                pass

    def test_interrupted_job_returns_its_tokens(self):
        holder = '\n'.join([
            'import sys, time', f'sys.path.insert(0, {str(Path(jobserver.__file__).parents[1])!r})',
            'from emberbsd_sdk import jobserver',
            'with jobserver.slots(sys.argv[1], 8) as jobs:',
            '    print(jobs, flush=True)', '    time.sleep(60)', ''])
        for sig in (signal.SIGTERM, signal.SIGHUP):
            with jobserver.serve(self.root / 'jobserver', 3) as makeflags:
                child = subprocess.Popen([sys.executable, '-c', holder, makeflags], stdout=subprocess.PIPE, text=True)
                self.assertEqual(child.stdout.readline().strip(), '3')
                with jobserver.slots(makeflags, 8) as jobs:
                    self.assertEqual(jobs, 1)
                child.send_signal(sig)
                child.communicate(timeout=30)
                with jobserver.slots(makeflags, 8) as jobs:
                    self.assertEqual(jobs, 3)


if __name__ == '__main__':
    unittest.main()
