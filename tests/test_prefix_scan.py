# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Full-tree producer-prefix scans."""

from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from emberbsd_sdk.binary_release import scan_prefix_paths
from emberbsd_sdk.errors import SDKError


class PrefixScanTests(unittest.TestCase):
    def test_returns_sorted_all_file_and_symlink_violations(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'copy'
            root.mkdir()
            (root / 'z-file').write_bytes(b'prefix=/opt/emberbsd/lib')
            nested = root / 'a-dir'
            nested.mkdir()
            (nested / 'a-file').write_bytes(b'x' * (1024 * 1024 - 3) + b'/opt/emberbsd/bin/tool')
            (nested / 'link').symlink_to('/opt/emberbsd/bin/tool')
            (root / 'end').write_bytes(b'/opt/emberbsd')
            (root / 'expression').write_bytes(b'set(prefix /opt/emberbsd)')
            (root / 'sibling').write_bytes(b'/opt/emberbsd-old/lib')

            self.assertEqual(scan_prefix_paths(root, ['/opt/emberbsd'], jobs=2),
                             ['a-dir/a-file', 'a-dir/link', 'end', 'expression', 'z-file'])

    def test_checks_relative_symlink_text_without_following_outside_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'copy'
            root.mkdir()
            outside = Path(directory) / 'outside'
            (root / 'link').symlink_to(outside)

            self.assertEqual(scan_prefix_paths(root, ['/opt/emberbsd']), [])

    def test_validates_root_and_prefixes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'copy'
            root.mkdir()
            with self.assertRaisesRegex(SDKError, 'absolute'):
                scan_prefix_paths(root, ['relative'])
            with self.assertRaisesRegex(SDKError, 'directory'):
                scan_prefix_paths(root / 'missing', ['/opt/emberbsd'])

    def test_rejects_invalid_job_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(SDKError, 'jobs'):
                scan_prefix_paths(directory, ['/opt/emberbsd'], jobs=0)


if __name__ == '__main__':
    unittest.main()
