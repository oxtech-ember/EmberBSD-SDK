# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""ELF prefix relocation contracts and an opt-in native Linux probe."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from emberbsd_sdk.elf import read_elf_dynamic
from emberbsd_sdk.errors import SDKError
from emberbsd_sdk.relocate_elf import make_elf_relative


class MakeELFRelativeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / 'SDK prefix'
        (self.root / 'bin').mkdir(parents=True)
        (self.root / 'lib').mkdir()
        self.image = self.root / 'lib' / 'libconsumer.so'
        self.image.write_bytes(b'ELF fixture')
        (self.root / 'lib' / 'libprovider.so').write_bytes(b'provider fixture')
        self.patchelf = Path(self.temporary.name) / 'host' / 'bin' / 'patchelf'
        self.patchelf.parent.mkdir(parents=True)
        self.patchelf.write_bytes(b'tool fixture')

    def dynamic(self, *, soname=None, needed=(), rpath=None, runpath=None):
        return dict(machine=62, soname=soname, needed=list(needed),
                    rpath=rpath, runpath=runpath)

    def test_rewrites_rpath_needed_and_soname_in_one_patchelf_call(self):
        before = self.dynamic(
            soname=str(self.root / 'lib' / 'libconsumer.so'),
            needed=[str(self.root / 'lib' / 'libprovider.so')],
            runpath=str(self.root / 'lib') + ':/lib',
        )
        after = self.dynamic(soname='libconsumer.so', needed=['libprovider.so'],
                             runpath='$ORIGIN:/lib')
        with patch('emberbsd_sdk.relocate_elf.read_elf_dynamic',
                   side_effect=[before, after]) as read_dynamic, \
                patch('emberbsd_sdk.relocate_elf.subprocess.run') as run:
            changed = make_elf_relative(self.root, str(self.root), self.image,
                                        62, self.patchelf)

        self.assertTrue(changed)
        self.assertEqual(read_dynamic.call_args_list,
                         [call(self.image, machine=62), call(self.image, machine=62)])
        self.assertEqual(run.call_count, 1)
        argv = run.call_args.args[0]
        self.assertEqual(argv[0], str(self.patchelf))
        self.assertEqual(argv[1:], [
            '--replace-needed', str(self.root / 'lib' / 'libprovider.so'),
            'libprovider.so',
            '--set-soname', 'libconsumer.so',
            '--set-rpath', '$ORIGIN:/lib',
            str(self.image),
        ])
        self.assertTrue(run.call_args.kwargs.get('check'))

    def test_sdk_needed_library_uses_origin_and_system_path_is_allowed(self):
        before = self.dynamic(needed=['/lib/libc.so.6'], rpath='/lib64')
        with patch('emberbsd_sdk.relocate_elf.read_elf_dynamic',
                   side_effect=[before, before]) as read_dynamic, \
                patch('emberbsd_sdk.relocate_elf.subprocess.run') as run:
            changed = make_elf_relative(self.root, str(self.root), self.image,
                                        62, self.patchelf)
        self.assertFalse(changed)
        run.assert_not_called()
        self.assertEqual(read_dynamic.call_count, 1)

    def test_escapes_missing_sdk_libraries_and_empty_rpath_are_rejected(self):
        invalid = (
            self.dynamic(rpath='/outside/lib'),
            self.dynamic(needed=['/outside/libmissing.so']),
            self.dynamic(needed=[str(self.root / 'lib' / 'missing.so')]),
            self.dynamic(rpath=''),
            self.dynamic(runpath=''),
        )
        for metadata in invalid:
            with self.subTest(metadata=metadata), \
                    patch('emberbsd_sdk.relocate_elf.read_elf_dynamic',
                          return_value=metadata), \
                    patch('emberbsd_sdk.relocate_elf.subprocess.run') as run:
                with self.assertRaises(SDKError):
                    make_elf_relative(self.root, str(self.root), self.image,
                                      62, self.patchelf)
                run.assert_not_called()


@unittest.skipUnless(sys.platform == 'linux' and os.environ.get('EMBERBSD_TEST_HOST_PREFIX'),
                     'select a native Linux SDK host prefix')
class NativeLinuxELFRelocationTests(unittest.TestCase):
    def test_moved_stage_consumer_loads_its_sdk_library(self):
        prefix = Path(os.environ['EMBERBSD_TEST_HOST_PREFIX']).resolve()
        cc = prefix / 'bin' / 'clang'
        linker = '--ld-path=' + str(prefix / 'bin/ld.lld')
        patchelf = prefix / 'bin' / 'patchelf'
        if not cc.is_file() or not os.access(cc, os.X_OK):
            self.fail(f'native SDK C compiler is unavailable: {cc}')
        if not patchelf.is_file() or not os.access(patchelf, os.X_OK):
            self.fail(f'native SDK patchelf is unavailable: {patchelf}')

        with tempfile.TemporaryDirectory(prefix='emberbsd-elf-relocation-') as temporary:
            work = Path(temporary)
            source = work / 'fixture.c'
            source.write_text(
                'int fixture_value(void);\n'
                'int main(void) { return fixture_value() == 42 ? 0 : 1; }\n',
                encoding='utf-8')
            stage = work / 'stage A'
            (stage / 'bin').mkdir(parents=True)
            (stage / 'lib').mkdir()
            library_source = work / 'library.c'
            library_source.write_text(
                'int fixture_value(void) { return 42; }\n', encoding='utf-8')
            subprocess.run([
                str(cc), linker, '-fPIC', '-shared', str(library_source),
                '-Wl,-soname,libfixture.so', '-o', str(stage / 'lib/libfixture.so'),
            ], check=True, capture_output=True, text=True)
            subprocess.run([
                str(cc), linker, str(source), '-L' + str(stage / 'lib'), '-lfixture',
                '-Wl,-rpath,' + str(stage / 'lib'), '-o', str(stage / 'bin/consumer'),
            ], check=True, capture_output=True, text=True)

            machine = read_elf_dynamic(stage / 'bin/consumer')['machine']
            expected_machine = {'x86_64': 62, 'amd64': 62,
                                'aarch64': 183, 'arm64': 183}.get(os.uname().machine)
            self.assertIsNotNone(expected_machine, os.uname().machine)
            self.assertEqual(machine, expected_machine)
            self.assertTrue(make_elf_relative(stage, str(stage), stage / 'bin/consumer',
                                              machine, patchelf))
            moved = work / 'relocated SDK prefix'
            shutil.move(stage, moved)
            environment = dict(os.environ)
            environment.pop('LD_LIBRARY_PATH', None)
            result = subprocess.run([str(moved / 'bin/consumer')], cwd=work,
                                    env=environment, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)


@unittest.skipUnless(os.environ.get('EMBERBSD_TEST_HOST_PREFIX') and
                     os.environ.get('EMBERBSD_TEST_PATCHELF'),
                     'select an SDK host prefix and an explicit patchelf executable')
class CrossELFRelocationTests(unittest.TestCase):
    def test_rewrites_and_moves_x86_64_and_aarch64_linux_elf(self):
        prefix = Path(os.environ['EMBERBSD_TEST_HOST_PREFIX']).resolve()
        cc = prefix / 'bin' / 'clang'
        linker = prefix / 'bin' / 'ld.lld'
        patchelf = Path(os.environ['EMBERBSD_TEST_PATCHELF']).resolve()
        for tool in (cc, linker, patchelf):
            self.assertTrue(tool.is_file() and os.access(tool, os.X_OK),
                            f'selected executable is unavailable: {tool}')

        targets = (('x86_64-unknown-linux-gnu', 62),
                   ('aarch64-unknown-linux-gnu', 183))
        with tempfile.TemporaryDirectory(prefix='emberbsd-cross-elf-') as temporary:
            work = Path(temporary)
            library_source = work / 'library.c'
            library_source.write_text('int fixture_value(void) { return 42; }\n',
                                      encoding='utf-8')
            consumer_source = work / 'consumer.c'
            consumer_source.write_text(
                'int fixture_value(void);\n'
                'int main(void) { return fixture_value() == 42 ? 0 : 1; }\n',
                encoding='utf-8')

            for target, machine in targets:
                with self.subTest(target=target):
                    stage = work / (target + ' stage A')
                    (stage / 'bin').mkdir(parents=True)
                    (stage / 'lib').mkdir()
                    library = stage / 'lib/libfixture.so'
                    consumer = stage / 'bin/consumer'
                    subprocess.run([
                        str(cc), '--target=' + target, '-nostdlib', '-fPIC',
                        '--ld-path=' + str(linker), '-shared',
                        '-Wl,-soname,' + str(library), str(library_source),
                        '-o', str(library),
                    ], check=True, capture_output=True, text=True)
                    subprocess.run([
                        str(cc), '--target=' + target, '-nostdlib', '-fPIC',
                        '--ld-path=' + str(linker), str(consumer_source),
                        '-Wl,-e,main', '-Wl,-rpath,' + str(stage / 'lib'),
                        str(library), '-o', str(consumer),
                    ], check=True, capture_output=True, text=True)

                    library_before = read_elf_dynamic(library)
                    consumer_before = read_elf_dynamic(consumer)
                    self.assertEqual(library_before['machine'], machine)
                    self.assertEqual(consumer_before['machine'], machine)
                    self.assertEqual(library_before['soname'], str(library))
                    self.assertEqual(consumer_before['needed'], [str(library)])
                    self.assertEqual(consumer_before['runpath'], str(stage / 'lib'))

                    self.assertTrue(make_elf_relative(
                        stage, str(stage), library, machine, patchelf))
                    self.assertFalse(make_elf_relative(
                        stage, str(stage), library, machine, None))
                    self.assertTrue(make_elf_relative(
                        stage, str(stage), consumer, machine, patchelf))
                    self.assertFalse(make_elf_relative(
                        stage, str(stage), consumer, machine, None))

                    moved = work / (target + ' relocated B')
                    shutil.move(stage, moved)
                    moved_library = moved / 'lib/libfixture.so'
                    moved_consumer = moved / 'bin/consumer'
                    library_after = read_elf_dynamic(moved_library, machine=machine)
                    consumer_after = read_elf_dynamic(moved_consumer, machine=machine)
                    self.assertEqual(library_after['soname'], 'libfixture.so')
                    self.assertEqual(consumer_after['needed'], ['libfixture.so'])
                    self.assertEqual(consumer_after['runpath'], '$ORIGIN/../lib')
                    self.assertIsNone(consumer_after['rpath'])
                    self.assertNotIn(str(stage), repr(library_after))
                    self.assertNotIn(str(stage), repr(consumer_after))


if __name__ == '__main__':
    unittest.main()
