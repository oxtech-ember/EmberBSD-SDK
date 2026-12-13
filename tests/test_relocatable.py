# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Exercise the installed client, including a second move and a partial retry."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import py_compile
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'src'))

from emberbsd_sdk.bootstrap_bundle import MANIFEST, check_copy, initialize, refresh_bytecode
from emberbsd_sdk.errors import SDKError
from emberbsd_sdk.relocatable import (
    _TOKEN, _convert, _copy, _gdb_scripts, _metadata, _prefix_pattern, prepare_copy,
)


class MovableSDKTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve()
        self.root = self.work / 'sdk'
        self.package = 'example-1.0'
        counter = 'pkgdb.refcount/files/' + _TOKEN.decode() + '/etc/example/example-1.0'
        for name, data in {
                'lib/example.la': _TOKEN + b'/lib\n' + bytes(str(self.root) + '-backup', 'utf-8'),
                'pkgdb/example-1.0/+CONTENTS': b'@cwd ' + _TOKEN +
                    b'\nlib/example.la\n@comment MD5:old\n',
                counter: _TOKEN + b'/etc/example\n',
                MANIFEST: json.dumps(dict(schema='emberbsd.bootstrap.v1',
                    prefix=_TOKEN.decode(), initialized=True, packages=[self.package],
                    text_files=['lib/example.la', 'pkgdb/example-1.0/+CONTENTS', counter])).encode(),
        }.items():
            path = self.root / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(data)
        self.register = patch('emberbsd_sdk.bootstrap_bundle.register_packages').start()
        self.addCleanup(patch.stopall)

    def check_location(self, path):
        data = (path / 'lib/example.la').read_bytes()
        self.assertEqual(data.decode(), f'{path}/lib\n{self.root}-backup')
        digest = hashlib.md5(data).hexdigest()
        self.assertEqual((path / 'pkgdb/example-1.0/+CONTENTS').read_text(),
                         f'@cwd {path}\nlib/example.la\n@comment MD5:{digest}\n')
        counter = path / 'pkgdb.refcount/files' / path.relative_to('/') / 'etc/example/example-1.0'
        self.assertEqual(counter.read_text(), f'{path}/etc/example\n')

    def test_one_rebind_per_location_and_no_replay(self):
        initialize(self.root)
        self.check_location(self.root)
        with patch('emberbsd_sdk.bootstrap_bundle._packages', side_effect=AssertionError):
            initialize(self.root)
        self.register.assert_called_once_with(self.root)
        moved = self.root.rename(self.work / 'sdk-next')
        initialize(moved)
        self.check_location(moved)
        self.assertEqual(self.register.call_count, 2)
        self.assertFalse((moved / 'pkgdb.refcount/files' / self.root.relative_to('/')).exists())

    def test_install_after_bootstrap_then_move(self):
        initialize(self.root)
        old = self.root
        database = old / 'pkgdb'
        generated = database / self.package / '+INFO_FILES'
        generated.write_text(f'#!{old}/bin/mksh\n')
        item = database / 'extra-1'
        item.mkdir()
        (item / '+CONTENTS').write_text(
            f'@cwd {old}\n@comment emberbsd-prefix-relocation-v1\n'
            f'@comment emberbsd-relocation-prefix={old}\n'
            '@comment emberbsd-relocation-text=bin/extra\nbin/extra\n@comment MD5:old\n')
        (old / 'bin').mkdir()
        (old / 'bin/extra').write_text(f'#!{old}/bin/mksh\n')
        ref = old / 'pkgdb.refcount/dirs' / old.relative_to('/') / 'etc/extra/extra-1'
        ref.parent.mkdir(parents=True)
        ref.write_text(str(item) + '\n')
        moved = old.rename(self.work / 'moved')
        with patch('emberbsd_sdk.bootstrap_bundle.run_install_hooks') as hooks:
            initialize(moved)
            initialize(moved)
            hooks.assert_not_called()
        self.assertEqual((moved / 'bin/extra').read_text(), f'#!{moved}/bin/mksh\n')
        self.assertEqual((moved / generated.relative_to(old)).read_text(), f'#!{moved}/bin/mksh\n')
        self.assertEqual((moved / 'pkgdb.refcount/dirs' / moved.relative_to('/') /
                          'etc/extra/extra-1').read_text(), f'{moved}/pkgdb/extra-1\n')
        check_copy(moved, [old])

    def test_removed_package_does_not_bind_a_replacement_file(self):
        initialize(self.root)
        old = self.root
        stale = old / 'lib/removed.la'
        stale.write_text(f'user content at {old}\n')
        metadata = json.loads((old / MANIFEST).read_text())
        metadata['packages'].append('removed-1.0')
        metadata['text_files'].extend(['pkgdb/removed-1.0/+CONTENTS', 'lib/removed.la'])
        (old / MANIFEST).write_text(json.dumps(metadata))
        moved = old.rename(self.work / 'new-prefix')
        updated = initialize(moved)
        self.check_location(moved)
        self.assertEqual(updated['packages'], [self.package])
        self.assertEqual((moved / 'lib/removed.la').read_text(), f'user content at {old}\n')
        self.assertNotIn('lib/removed.la', updated['text_files'])

    def test_qualification_reports_all_stale_files(self):
        old = self.work / 'gone'
        for name in ('one', 'two'):
            (self.root / name).write_bytes(b'\0' + os.fsencode(old) + b'/bin\0')
        with self.assertRaisesRegex(SDKError, r'2 files:\none\ntwo'):
            check_copy(self.root, [old])

    def test_resume_after_register_failure(self):
        self.register.side_effect = [SDKError('interrupted'), None]
        with self.assertRaisesRegex(SDKError, 'interrupted'):
            initialize(self.root)
        self.assertEqual(json.loads((self.root / MANIFEST).read_text())['prefix'], _TOKEN.decode())
        initialize(self.root)
        self.check_location(self.root)

    def test_empty_selection_fails_before_writes(self):
        (self.root / 'pkgdb/example-1.0/+CONTENTS').unlink()
        with self.assertRaisesRegex(SDKError, 'package selection'):
            initialize(self.root)
        self.assertIn(_TOKEN, (self.root / 'lib/example.la').read_bytes())
        self.register.assert_not_called()

    def test_preparation_and_qualification_destinations(self):
        for destination in (self.root / 'nested', self.work / 'bad path', self.root):
            with self.subTest(path=destination), self.assertRaises(SDKError):
                prepare_copy(self.root, destination)
        qualify = runpy.run_path(str(REPO / 'scripts/qualify-sdk-copy.py'))['qualify']
        sysroot = self.work / 'target'
        sysroot.mkdir()
        for parent in (self.root, sysroot):
            with self.assertRaisesRegex(SDKError, 'outside the SDK'):
                qualify(self.root, sysroot, parent / 'build', [self.work / 'gone'], None, None)
            self.assertFalse((parent / 'build').exists())
        old = self.work / 'gone'
        with self.assertRaisesRegex(SDKError, 'outside the SDK'):
            qualify(self.root, sysroot, old, [old], None, None)
        self.assertFalse(old.exists())

    def test_keep_owned_build_metadata_and_skip_workspace(self):
        directory = self.root / 'build/native'
        directory.mkdir(parents=True)
        (directory / 'example.targets').write_text('payload')
        (directory / 'unrelated.o').touch()
        with (self.root / 'pkgdb/example-1.0/+CONTENTS').open('a') as stream:
            stream.write('build/native/example.targets\n')
        stage = self.work / 'stage'
        stage.mkdir()
        with ThreadPoolExecutor(2) as pool:
            _copy(self.root, stage, pool)
        self.assertEqual((stage / 'build/native/example.targets').read_text(), 'payload')
        self.assertFalse((stage / 'build/native/unrelated.o').exists())

    def test_gdb_uses_local_provider_and_rewrites_package_ownership(self):
        old = 'share/gdb/auto-load/producer/native/lib/libexample.so.1.2.3-gdb.py'
        source = self.root / old
        source.parent.mkdir(parents=True)
        source.write_text('import gdb\n')
        provider = 'lib/libexample.1.dylib'
        (self.root / provider).touch()
        record = self.root / 'pkgdb/example-1.0/+CONTENTS'
        record.write_text(f'@comment emberbsd-relocation-text={old}\n{provider}\n{old}\n')
        target = provider + '-gdb.py'
        self.assertEqual(_gdb_scripts(self.root, [self.package], 'Darwin'), {target})
        self.assertFalse((self.root / 'share/gdb/auto-load/producer').exists())
        self.assertEqual((self.root / target).read_text(), 'import gdb\n')
        self.assertEqual(record.read_text().count(target), 2)
        self.assertNotIn('producer', record.read_text())

    def test_metadata_uses_its_own_location(self):
        pattern = _prefix_pattern('/native')
        self.assertEqual(_metadata('lib/pkgconfig/test.pc',
                                    b'prefix=/native\nmodules=${libdir}/../../../native/lib', pattern),
                         b'prefix=${pcfiledir}/../..\nmodules=${pcfiledir}/../../lib')
        self.assertEqual(_metadata('lib/cmake/demo/target.cmake', b'/native/include', pattern),
                         b'${CMAKE_CURRENT_LIST_DIR}/../../../include')
        name = 'lib/python3.15/_sysconfigdata_test.py'
        code = _metadata(name, b"build_time_vars = {'BINDIR':'/native/bin','int':42}\n", pattern)
        namespace = {'__file__': str(self.root / name)}
        exec(code, namespace)
        self.assertEqual(namespace['build_time_vars'], {'BINDIR': str(self.root / 'bin'), 'int': 42})

    def test_bytecode_from_an_earlier_producer_gets_a_relative_filename(self):
        source = self.root / 'lib/demo.py'
        source.write_text('value = 42\n')
        cache = Path(importlib.util.cache_from_source(str(source)))
        py_compile.compile(str(source), dfile='/first/builder/lib/demo.py', doraise=True)
        self.assertIn(b'/first/builder', cache.read_bytes())
        name = cache.relative_to(self.root).as_posix()
        def convert():
            return _convert(self.root, Path('/installed'), cache, _prefix_pattern('/installed'))
        self.assertEqual(convert(), (name, False))
        refresh_bytecode(self.root, [], {source}, only_changed=True, bytecode_root='.',
                         indexed_paths=[source, cache])
        self.assertNotIn(b'/first/builder', cache.read_bytes())
        self.assertIsNone(convert())

    def test_executable_python_module_remains_importable_source(self):
        name = 'lib/python3.15/encodings/sample.py'
        path = self.root / name
        path.parent.mkdir(parents=True)
        path.write_text('#!/native/bin/python3.15\nvalue = 42\n')
        path.chmod(0o755)
        self.assertEqual(_convert(self.root, Path('/native'), path, _prefix_pattern('/native')), (name, name))
        namespace = {}
        exec(path.read_bytes(), namespace)
        self.assertEqual(namespace['value'], 42)

    def test_command_uses_own_interpreter_and_preserves_options(self):
        tools = self.root / 'bin'
        tools.mkdir()
        (tools / 'python3.15').touch()
        path = tools / 'generate'
        path.write_bytes(b'#!/native/bin/python3.15 -I\nprint("/native/share")\n')
        path.chmod(0o755)
        name, binding = _convert(self.root, Path('/native'), path, _prefix_pattern('/native'))
        self.assertEqual((name, binding), ('bin/generate', 'bin/generate'))
        metadata = json.loads((self.root / MANIFEST).read_text())
        metadata['text_files'].append(binding)
        (self.root / MANIFEST).write_text(json.dumps(metadata))
        initialize(self.root)
        self.assertEqual(path.read_text(), f'#!{self.root}/bin/python3.15 -I\nprint("{self.root}/share")\n')
        self.assertTrue(os.access(path, os.X_OK))


if __name__ == '__main__':
    unittest.main()
