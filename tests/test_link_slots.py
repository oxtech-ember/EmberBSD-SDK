# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Host link slots: memory sizing, exclusion, nesting and lld threads."""

import fcntl
import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from test_core import TemporaryCase, SDK_SOURCE
from emberbsd_sdk import compiler_bindings, link_slots
from emberbsd_sdk.errors import SDKError


class LinkSlotTests(TemporaryCase):
    def setUp(self):
        super().setUp()
        self.slots = self.root / 'slots'
        self.slots.mkdir(mode=0o700)
        for name, value in (('directory', lambda: str(self.slots)), ('slot_count', lambda: 2)):
            patcher = patch.object(link_slots, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(os.environ.pop, link_slots.HELD, None)

    def test_slot_count_follows_physical_memory(self):
        patch.stopall()
        with patch.object(link_slots.os, 'sysconf', side_effect=lambda name: {
                'SC_PHYS_PAGES': (17 << 30) // 4096, 'SC_PAGE_SIZE': 4096}[name]):
            self.assertEqual(link_slots.slot_count(), 4)
        with patch.object(link_slots.os, 'sysconf', side_effect=lambda name: {
                'SC_PHYS_PAGES': 1, 'SC_PAGE_SIZE': 4096}[name]):
            self.assertEqual(link_slots.slot_count(), 1)

    def test_threads_divide_cpus_over_slots(self):
        with patch.object(link_slots, 'available_cpu_count', return_value=8):
            self.assertEqual(link_slots.threads(), 4)
        with patch.object(link_slots, 'available_cpu_count', return_value=1):
            self.assertEqual(link_slots.threads(), 1)

    def test_slots_exclude_and_nested_links_use_the_outer_slot(self):
        first = link_slots.acquire()
        self.assertIsNotNone(first)
        # A nested link in the same environment does not take a second slot.
        self.assertIsNone(link_slots.acquire())
        os.environ.pop(link_slots.HELD)
        second = link_slots.acquire()
        os.environ.pop(link_slots.HELD)
        waits = []

        def busy():
            waits.append(1)
            if len(waits) == 3:
                link_slots.release(first)
        third = link_slots.acquire(busy)
        self.assertEqual(len(waits), 3)
        for descriptor in (second, third):
            link_slots.release(descriptor)
        for name in ('slot-0', 'slot-1'):
            with (self.slots / name).open('a') as slot:
                fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_shared_directory_must_be_private(self):
        patch.stopall()
        with patch.object(link_slots.os, 'getuid', return_value=os.getuid() + 1):
            with self.assertRaises(SDKError):
                link_slots.directory()


class BindingLinkTests(TemporaryCase):
    """Every link through a binding holds a slot; lld links get --threads."""

    def setUp(self):
        super().setUp()
        self.slots = self.root / 'slots'
        self.slots.mkdir(mode=0o700)
        compiler = self.root / 'clang'
        # The fake driver reports its argv and whether slot-0 is held.
        compiler.write_text('#!' + sys.executable + '\nimport fcntl,json,os,sys\n'
            f'f=open({str(self.slots / "slot-0")!r},"a")\n'
            'try:\n fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB);held=False\n'
            'except BlockingIOError:\n held=True\n'
            'print(json.dumps([sys.argv[1:],held,os.environ.get("EMBERBSD_LINK_SLOT")]))\n')
        compiler.chmod(0o755)
        lld = self.root / 'ld.lld'
        lld.symlink_to(compiler)
        self.tools = compiler_bindings.bind_compilers(self.root / 'binding',
            commands={'cc': [str(compiler)], 'cxx': [str(compiler)], 'cpp': [str(compiler), '-E'], 'ld': [str(lld)]},
            flags={name: [] for name in ('cppflags', 'cflags', 'cxxflags', 'ldflags')},
            python=sys.executable, link_flags={role: ['--ld-path=' + str(lld)] for role in ('cc', 'cxx')})
        snapshot = self.root / 'binding/sdk/emberbsd_sdk/link_slots.py'
        text = snapshot.read_text().replace("    root = f'/tmp/emberbsd-link-slots-{os.getuid()}'",
                                            f"    root = {str(self.slots)!r}")
        snapshot.chmod(0o644)
        snapshot.write_text(text.replace('return max(1, memory // LINK_MEMORY)', 'return 1'))

    def run_tool(self, role, *arguments, env=None):
        result = subprocess.run([self.tools[role], *arguments], cwd=self.root, capture_output=True,
                                text=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_link_holds_a_slot_and_limits_lld_threads(self):
        threads = f'--threads={os.cpu_count()}'
        argv, held, marker = self.run_tool('cc', 'a.o', '-o', 'a')
        self.assertEqual(argv[:1], ['-Wl,' + threads])
        self.assertTrue(held)
        self.assertEqual(marker, str(self.slots))
        argv, held, _ = self.run_tool('ld', 'a.o', '-o', 'a')
        self.assertEqual((argv[:1], held), ([threads], True))

    def test_compile_and_query_take_no_slot(self):
        for role, arguments in (('cc', ('-c', 'a.c')), ('ld', ('--version',))):
            argv, held, marker = self.run_tool(role, *arguments)
            self.assertFalse(any(word.endswith('--threads=' + str(os.cpu_count())) for word in argv))
            self.assertEqual((held, marker), (False, None))

    def test_link_inside_a_held_slot_takes_no_second_slot(self):
        env = dict(os.environ, EMBERBSD_LINK_SLOT=str(self.slots))
        argv, held, _ = self.run_tool('cc', 'a.o', '-o', 'a', env=env)
        self.assertFalse(held)
        self.assertNotIn('-Wl,--threads=' + str(os.cpu_count()), argv)


if __name__ == '__main__':
    unittest.main()
