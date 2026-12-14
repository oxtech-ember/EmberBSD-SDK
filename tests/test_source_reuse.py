# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Preserve the latest Ports observations across private build schedules."""

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from emberbsd_sdk import source_wave
from emberbsd_sdk.errors import SDKError


class ReuseReports(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.state = Path(temporary.name)
        self.private = self.state / 'private'
        self.private.mkdir()
        (self.private / 'order').write_text('cat/app\ncat/lib\ncat/pending\n')
        (self.state / 'reuse').write_text('cat/app built\ncat/lib done\ncat/other done\n')
        (self.state / 'reuse-misses').write_text('cat/app no-archive disabled\ncat/pending key-miss disabled\n')

    def merge(self):
        source_wave._merge_receipts(self.state, self.private, {})

    def test_recovery_keeps_pending_rows_and_replaces_only_observed_roots(self):
        (self.private / 'reuse').write_text('cat/app signed-current\ncat/lib built\ncat/other built\n')
        miss = 'cat/lib provider-interface key-not-in-catalog tool=one-1->one-2\n'
        (self.private / 'reuse-misses').write_text(miss)
        self.merge()
        with patch.object(source_wave, '_durable_write', side_effect=AssertionError('duplicate write')):
            self.merge()
        self.assertEqual((self.state / 'reuse').read_text(),
                         'cat/other done\ncat/app signed-current\ncat/lib built\n')
        self.assertEqual((self.state / 'reuse-misses').read_text(),
                         'cat/pending key-miss disabled\n' + miss)

    def test_missing_reports_and_failed_build(self):
        before = (self.state / 'reuse').read_bytes()
        self.merge()
        self.assertEqual((self.state / 'reuse').read_bytes(), before)
        (self.private / 'reuse-misses').write_text('cat/app no-archive empty-catalog\n')
        self.merge()
        self.assertNotIn('cat/app ', (self.state / 'reuse').read_text())
        self.assertIn('cat/app no-archive empty-catalog', (self.state / 'reuse-misses').read_text())

    def test_link_is_never_followed(self):
        (self.private / 'reuse').symlink_to(self.state / 'reuse')
        with self.assertRaisesRegex(SDKError, 'not a regular file'):
            self.merge()
