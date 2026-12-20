# SPDX-License-Identifier: BSD-2-Clause
"""Refresh planning for nested Automake outputs in a prepared GNU source."""

import json
from pathlib import Path
import re
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from emberbsd_sdk import prepared_refresh
from emberbsd_sdk.errors import SDKError


class AutomakeNestedRefreshTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.os = root / 'os'
        self.objects = root / 'objects'
        self.source = 'external/example/gnu'
        self.build = self.source + '/gnu-build'
        (self.os / self.source).mkdir(parents=True)
        (self.os / self.source / 'Makefile').write_text('')
        (self.objects / self.build).mkdir(parents=True)
        self.contract = {
            'version': 1,
            'sources': {'EMBER_HEIMDAL_SOURCE': {
                'producer_dirs': [],
                'consumer_dirs': [],
                'header_prefixes': ['usr/include/heimdal/'],
                'linked_names': ['libheimdal-example.so'],
            }},
            'header_independent_object_patterns': [],
            'header_independent_archive_patterns': [],
            'nested_object_owners': {self.build: self.source},
        }
        self.write_contract()

    def tearDown(self):
        self.temporary.cleanup()

    def write_contract(self):
        path = self.os / prepared_refresh.CONTRACT
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.contract))

    def add_object(self, relative, data=b'ELF object bytes'):
        path = self.objects / self.build / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def add_depfile(self, relative, text):
        path = self.objects / self.build / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def add_archive(self, relative, member, data):
        return self.add_archive_members(relative, [(member, data)])

    def add_archive_members(self, relative, members):
        path = self.objects / self.build / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        content = bytearray(b'!<arch>\n')
        for member, data in members:
            header = (member + '/').ljust(16) + '0'.ljust(12) + '0'.ljust(6) + '0'.ljust(6)
            header += '100644'.ljust(8) + str(len(data)).ljust(10) + '`\n'
            encoded = header.encode('ascii')
            self.assertEqual(len(encoded), 60)
            content += encoded + data + (b'\n' if len(data) % 2 else b'')
        path.write_bytes(content)
        return path

    def plan(self, *, outputs=None):
        return prepared_refresh.plan(self.os, self.objects, {'heimdal'},
                                     nested_outputs=outputs if outputs is not None else [])

    def test_po_confirms_nested_object_and_heimdal_header(self):
        obj = self.add_object('dir/obj.o')
        self.add_depfile('dir/.deps/obj.Po',
                         '../dir/obj.o: foo.c /d/usr/include/heimdal/krb5.h\n')
        header = re.compile(b'/usr/include/heimdal/')
        self.assertFalse(prepared_refresh._automake_object(obj, self.objects / self.build, header))
        outputs = []
        selected = self.plan(outputs=outputs)
        self.assertIn(self.source, selected)
        self.assertEqual(outputs, [str(self.objects / self.build)])

    def test_plo_confirms_libtool_object_pair_and_relative_target(self):
        self.add_object('dir/.libs/obj.o', b'PIC object bytes')
        plain = b'non-PIC object bytes'
        self.add_object('dir/obj.o', plain)
        self.add_object('dir/obj.lo', b'libtool object descriptor')
        self.add_depfile('dir/.deps/obj.Plo',
                         '../dir/obj.lo: foo.c /d/usr/include/other.h\n')
        self.add_archive('libexample.a', 'obj.o', plain)
        outputs = []
        tree = self.objects / self.build
        self.assertTrue(prepared_refresh._automake_object(tree / 'dir/obj.o', tree, None))
        self.assertTrue(prepared_refresh._automake_object(tree / 'dir/.libs/obj.o', tree, None))
        archive = tree / 'libexample.a'
        self.assertTrue(prepared_refresh._covered_archive(
            archive, {'obj.o': [tree / 'dir/obj.o', tree / 'dir/.libs/obj.o']}))
        self.assertEqual(self.plan(outputs=outputs), [])
        self.assertEqual(outputs, [])

    def test_archive_member_must_match_a_confirmed_po_object_byte_for_byte(self):
        data = b'object payload from obj.o'
        self.add_object('dir/obj.o', data)
        self.add_depfile('dir/.deps/obj.Po', '../dir/obj.o: foo.c /d/usr/include/other.h\n')
        self.add_archive('libexample.a', 'obj.o', data)
        archive = self.objects / self.build / 'libexample.a'
        tree = self.objects / self.build
        self.assertTrue(prepared_refresh._covered_archive(archive, {'obj.o': [tree / 'dir/obj.o']}))
        outputs = []
        self.assertEqual(self.plan(outputs=outputs), [])
        self.assertEqual(outputs, [])

        archive.unlink()
        self.add_archive('libexample.a', 'obj.o', data + b' changed')
        self.assertFalse(prepared_refresh._covered_archive(archive, {'obj.o': [tree / 'dir/obj.o']}))
        outputs = []
        selected = self.plan(outputs=outputs)
        self.assertIn(self.source, selected)
        self.assertEqual(outputs, [str(tree)])

    def test_unrelated_header_does_not_select_nested_output(self):
        obj = self.add_object('dir/obj.o')
        self.add_depfile('dir/.deps/obj.Po', '../dir/obj.o: foo.c /d/usr/include/other.h\n')
        self.assertTrue(prepared_refresh._automake_object(obj, self.objects / self.build, None))
        outputs = []
        self.assertEqual(self.plan(outputs=outputs), [])
        self.assertEqual(outputs, [])

    def test_missing_or_malformed_depfile_does_not_confirm_archive_member(self):
        self.add_object('dir/obj.o')
        self.add_archive('libexample.a', 'obj.o', b'ELF object bytes')
        outputs = []
        selected = self.plan(outputs=outputs)
        self.assertIn(self.source, selected)
        self.assertEqual(outputs, [str(self.objects / self.build)])
        path = self.objects / self.build / 'dir/.deps/obj.Po'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('not a make rule\n')
        self.assertFalse(prepared_refresh._automake_object(
            self.objects / self.build / 'dir/obj.o', self.objects / self.build, None))
        path.write_text('../dir/obj.o: a.c\n')
        self.assertFalse(prepared_refresh._automake_object(
            self.objects / self.build / 'dir/obj.o', self.objects / self.build,
            re.compile(b'/usr/include/heimdal/')))
        outputs = []
        selected = self.plan(outputs=outputs)
        self.assertIn(self.source, selected)
        self.assertEqual(outputs, [str(self.objects / self.build)])

    def test_depfile_for_another_object_does_not_confirm_nested_output(self):
        obj = self.add_object('dir/obj.o')
        self.add_archive('libexample.a', 'obj.o', b'ELF object bytes')
        self.add_depfile('dir/.deps/obj.Po',
                         'different.o: foo.c /d/usr/include/other.h\n')
        self.assertFalse(prepared_refresh._automake_object(obj, self.objects / self.build, None))
        outputs = []
        selected = self.plan(outputs=outputs)
        self.assertIn(self.source, selected)
        self.assertEqual(outputs, [str(self.objects / self.build)])

    def test_symlink_depfile_is_refused(self):
        self.add_object('dir/obj.o')
        outside = Path(self.temporary.name) / 'outside.Po'
        outside.write_text('../dir/obj.o: foo.c /d/usr/include/heimdal/krb5.h\n')
        path = self.objects / self.build / 'dir/.deps/obj.Po'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(outside)
        outputs = []
        with self.assertRaisesRegex(SDKError, 'unverified file alias'):
            self.plan(outputs=outputs)

    def test_nested_owner_requires_explicit_gnu_producer_mapping(self):
        self.add_object('dir/obj.o')
        self.add_depfile('dir/.deps/obj.Po',
                         '../dir/obj.o: foo.c /d/usr/include/heimdal/krb5.h\n')
        self.contract['nested_object_owners'] = {self.build: 'external/example/other'}
        self.write_contract()
        with self.assertRaises(SDKError):
            self.plan()

    def test_automake_exception_does_not_apply_outside_explicit_gnu_build(self):
        self.contract['nested_object_owners'] = {}
        self.write_contract()
        other = self.objects / 'unknown/generated/gnu-build/dir'
        other.mkdir(parents=True)
        (other / 'obj.o').write_bytes(b'ELF object bytes')
        deps = other / '.deps/obj.Po'
        deps.parent.mkdir(parents=True)
        deps.write_text('../dir/obj.o: foo.c /d/usr/include/heimdal/krb5.h\n')
        outputs = []
        with self.assertRaisesRegex(SDKError, 'missing OS makefiles'):
            self.plan(outputs=outputs)
        self.assertEqual(outputs, [])

    def test_only_declared_producer_adds_nested_output_without_stale_objects(self):
        self.contract['sources']['EMBER_HEIMDAL_SOURCE']['producer_dirs'] = [self.source]
        self.write_contract()
        outputs = []
        self.assertIn(self.source, self.plan(outputs=outputs))
        self.assertEqual(outputs, [str(self.objects / self.build)])

    def test_archive_rejects_unmatched_adjacent_member_and_accepts_one_matching_duplicate(self):
        first = self.add_object('dir/obj.o', b'first candidate')
        second = self.add_object('other/obj.o', b'second candidate')
        self.add_depfile('dir/.deps/obj.Po', '../dir/obj.o: foo.c /d/usr/include/other.h\n')
        self.add_depfile('other/.deps/obj.Po', '../other/obj.o: foo.c /d/usr/include/other.h\n')
        tree = self.objects / self.build
        archive = self.add_archive('libexample.a', 'obj.o', b'second candidate')
        self.assertTrue(prepared_refresh._covered_archive(archive, {'obj.o': [first, second]}))
        outputs = []
        self.assertEqual(self.plan(outputs=outputs), [])
        self.assertEqual(outputs, [])

        self.assertEqual(self.plan(), [])
        adjacent = self.add_object('adjacent.o', b'unmatched original')
        self.add_depfile('.deps/adjacent.Po', 'adjacent.o: foo.c /d/usr/include/other.h\n')
        archive = self.add_archive_members('libexample.a', [
            ('obj.o', b'second candidate'), ('adjacent.o', b'unmatched modified')])
        self.assertFalse(prepared_refresh._covered_archive(
            archive, {'obj.o': [first, second], 'adjacent.o': [adjacent]}))
        outputs = []
        self.assertEqual(self.plan(outputs=outputs), [self.source])
        self.assertEqual(outputs, [str(tree)])


if __name__ == '__main__':
    unittest.main()
