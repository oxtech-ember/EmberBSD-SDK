# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Host API contracts. ELF fixtures deliberately separate header and dynamic scope."""

import hashlib
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
SDK_SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SDK_SOURCE / 'src'))
from emberbsd_sdk import API_VERSION
from emberbsd_sdk.errors import SDKError
from emberbsd_sdk import elf, inventory, jsonio, paths, process, provenance


def header(machine=183, kind=3):
    data = bytearray(64)
    data[:7] = b'\x7fELF\x02\x01\x01'
    struct.pack_into('<HHI', data, 16, kind, machine, 1)
    struct.pack_into('<H', data, 52, 64)
    return bytes(data)


def elf32_header(machine=40, kind=1):
    data = bytearray(b'\x7fELF\x01\x01\x01' + b'\0' * 9)
    data.extend(struct.pack('<HHIIIIIHHHHHH', kind, machine, 1, 0, 0, 0, 0, 52, 32, 0, 40, 0, 0))
    return bytes(data)


def archive(data, name='fixture.o/'):
    record = f'{name:<16}{0:<12}{0:<6}{0:<6}{"100644":<8}{len(data):<10}`\n'.encode()
    return b'!<arch>\n' + record + data + (b'\n' if len(data) % 2 else b'')


def dynamic_elf():
    data = bytearray(header())
    struct.pack_into('<Q', data, 32, 64)
    struct.pack_into('<HH', data, 54, 56, 3)
    strings = b'\0libfixture.so.1\0libc.so.12\0/unsafe\0$ORIGIN\0'
    dynamic = b''.join(struct.pack('<qQ', tag, value) for tag, value in ((5, 0x1000 + 400), (10, len(strings)), (14, 1), (1, 17), (15, 28), (29, 36), (0, 0)))
    data.extend(struct.pack('<IIQQQQQQ', 1, 4, 0, 0x1000, 0, 512, 512, 4096))
    data.extend(struct.pack('<IIQQQQQQ', 2, 4, 256, 0x1100, 0, len(dynamic), len(dynamic), 8))
    data.extend(struct.pack('<IIQQQQQQ', 0x6474e552, 4, 256, 0x1100, 0, len(dynamic), len(dynamic), 8))
    data.extend(b'\0' * (512 - len(data)))
    data[256:256 + len(dynamic)] = dynamic
    data[400:400 + len(strings)] = strings
    return bytes(data)


GIT_FIXTURE_IDENTITY = dict(GIT_AUTHOR_NAME='SDK fixture', GIT_AUTHOR_EMAIL='fixture@example.invalid',
                            GIT_COMMITTER_NAME='SDK fixture', GIT_COMMITTER_EMAIL='fixture@example.invalid')


def git_environment(environment=None):
    """Return the SDK's hermetic Git environment for test Git commands.

    It keeps the caller's other variables and adds a fixed branch and identity.
    """
    source = os.environ if environment is None else environment
    result = process.git_environment(source, config=(('init.defaultBranch', 'main'),))
    result.update(GIT_FIXTURE_IDENTITY)
    return result


def hostile_git_environment(root):
    """Machine Git config that hides and export-ignores every Makefile."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    (root / 'ignore').write_text('Makefile\n')
    (root / 'attributes').write_text('Makefile export-ignore\n')
    (root / 'gitconfig').write_text(f'[core]\n\texcludesFile = {root / "ignore"}\n'
                                    f'\tattributesFile = {root / "attributes"}\n')
    (root / 'xdg/git').mkdir(parents=True, exist_ok=True)
    (root / 'xdg/git/ignore').write_text('Makefile\n')
    (root / 'xdg/git/attributes').write_text('Makefile export-ignore\n')
    return dict(GIT_CONFIG_GLOBAL=str(root / 'gitconfig'), GIT_CONFIG_SYSTEM=str(root / 'gitconfig'),
                XDG_CONFIG_HOME=str(root / 'xdg'))


class TemporaryCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='sdk-python-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()

    def write(self, name, data, mode=0o644):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data.encode() if isinstance(data, str) else data)
        path.chmod(mode)
        return path


class CoreTests(TemporaryCase):
    def test_api_and_isolated_import_are_stdlib_only_and_read_only(self):
        before = sorted(str(p) for p in SDK_SOURCE.rglob('__pycache__'))
        code = 'import sys; sys.dont_write_bytecode=True; sys.path.insert(0,sys.argv[1]); from emberbsd_sdk import API_VERSION, paths, jsonio, inventory, process, provenance, elf; print(API_VERSION)'
        result = subprocess.run([sys.executable, '-B', '-I', '-S', '-c', code, str(SDK_SOURCE / 'src')], cwd=self.root, capture_output=True)
        self.assertEqual((result.returncode, result.stdout), (0, b'1\n'), result.stderr)
        self.assertEqual(sorted(str(p) for p in SDK_SOURCE.rglob('__pycache__')), before)
        self.assertEqual(API_VERSION, 1)

    def test_paths_support_unicode_and_spaces_from_unrelated_cwd(self):
        place = self.root / 'space пример'; place.mkdir()
        self.assertEqual(paths.canonical_existing(place), str(place))
        self.assertEqual(paths.canonical_new(place / 'new' / 'name'), str(place / 'new' / 'name'))
        with self.assertRaisesRegex(SDKError, 'unsupported character'):
            paths.build_path(place)

    def test_overlap_resolves_aliases_and_inode(self):
        parent = self.root / 'parent'; parent.mkdir()
        (self.root / 'alias').symlink_to(parent)
        with self.assertRaisesRegex(SDKError, 'overlapping'):
            paths.reject_overlap(self.root / 'alias' / 'new', parent)
        file = self.write('file', 'x')
        os.link(file, self.root / 'hardlink')
        with self.assertRaisesRegex(SDKError, 'overlapping'):
            paths.reject_overlap(file, self.root / 'hardlink')
        paths.reject_overlap(parent, self.root / 'sibling')

    def test_real_directory_refuses_symlink(self):
        (self.root / 'dir').mkdir(); (self.root / 'link').symlink_to('dir')
        with self.assertRaisesRegex(SDKError, 'real directory'):
            paths.real_directory(self.root / 'link')

    def test_streaming_hash_algorithms_and_stable_identity(self):
        payload = b'abc' * 1_000_000
        file = self.write('data', payload)
        for algorithm in ('sha256', 'sha512', 'sha1'):
            self.assertEqual(inventory.hash_file(file, algorithm), hashlib.new(algorithm, payload).hexdigest())
        self.assertEqual(inventory.sha256_file(file), hashlib.sha256(payload).hexdigest())
        with self.assertRaises(SDKError):
            inventory.hash_file(file, 'md5')
        (self.root / 'link').symlink_to(file)
        with self.assertRaises(SDKError):
            inventory.sha256_file(self.root / 'link')
        original = inventory.verify_stable
        def mutate(path, before):
            file.write_bytes(b'changed')
            original(path, before)
        with patch.object(inventory, 'verify_stable', mutate), self.assertRaisesRegex(SDKError, 'changed'):
            inventory.sha256_file(file)

    def test_json_depth_ignores_escaped_quotes_and_brackets(self):
        text = '[[[{"\\' * 60
        self.assertEqual(jsonio.loads_json(json.dumps([text]), max_depth=1), [text])
        with patch.object(jsonio.json, 'loads', side_effect=AssertionError('decoded too soon')):
            with self.assertRaisesRegex(SDKError, 'nesting limit'):
                jsonio.loads_json(json.dumps([text, [{}]]), max_depth=2)

    def test_json_duplicate_nonfinite_utf8_depth_size(self):
        bad = (b'{"x":1,"x":2}', b'NaN', b'Infinity', b'1e9999', b'"\xff"', b'"\\ud800"', b'{"\\uDEAD":1}', b'[' * 34 + b'0' + b']' * 34)
        for data in bad:
            with self.subTest(data=data[:30]), self.assertRaises(SDKError):
                jsonio.loads_json(data)
        with self.assertRaisesRegex(SDKError, 'size limit'):
            jsonio.loads_json(b'"long"', max_bytes=2)
        file = self.write('json', '{"a":[1,true,"пример"]}')
        self.assertEqual(jsonio.read_json(file), {'a': [1, True, 'пример']})
        with self.assertRaises(SDKError):
            jsonio.read_json(file, max_bytes=2)

    def test_json_exclusive_durable_and_symlink_refusal(self):
        file = self.root / 'json'; jsonio.write_json(file, {'x': 1})
        before = file.read_bytes()
        with self.assertRaises(FileExistsError):
            jsonio.write_json(file, {})
        self.assertEqual(file.read_bytes(), before)
        (self.root / 'alias').symlink_to(file)
        with self.assertRaises((OSError, SDKError)):
            jsonio.write_json(self.root / 'alias', {}, exclusive=False)
        self.assertEqual(file.read_bytes(), before)
        jsonio.write_json(file, {'y': 2}, exclusive=False)
        self.assertEqual(jsonio.read_json(file), {'y': 2})

    def test_inventory_modes_bytes_and_sorted_paths(self):
        file = self.write('payload/z', b'\x00\xff', 0o640)
        self.write('payload/a', b'')
        (file.parent / 'link').symlink_to('z')
        rows = inventory.snapshot_tree(file.parent)
        self.assertEqual(list(rows), ['a', 'link', 'z'])
        self.assertEqual(rows['z'], dict(kind='file', mode=0o640, size=2, sha256=hashlib.sha256(b'\0\xff').hexdigest()))
        self.assertEqual(rows['link']['target'], 'z')

    def test_inventory_refuses_special_control_and_escaped_links(self):
        root = self.root / 'payload'; root.mkdir()
        for target in ('/outside', '../outside', 'missing'):
            self.write('outside', 'x')
            link = root / 'link'; link.symlink_to(target)
            with self.assertRaises(SDKError):
                inventory.snapshot_tree(root)
            link.unlink()
        self.write('payload/bad\nname', 'x')
        with self.assertRaisesRegex(SDKError, 'control character'):
            inventory.snapshot_tree(root)
        (root / 'bad\nname').unlink()
        if hasattr(os, 'mkfifo'):
            os.mkfifo(root / 'fifo')
            with self.assertRaisesRegex(SDKError, 'special file'):
                inventory.snapshot_tree(root)

    def test_checked_argv_bytes_and_environment(self):
        result = process.capture([sys.executable, '-c', 'import os,sys;sys.stdout.buffer.write(bytes([255]));sys.stderr.write(os.environ["EXPLICIT"])'], cwd=self.root, env={'EXPLICIT': 'yes'})
        self.assertEqual((result.stdout, result.stderr), (b'\xff', b'yes'))
        with self.assertRaisesRegex(SDKError, 'command failed'):
            process.capture([sys.executable, '-c', 'raise SystemExit(7)'])
        with self.assertRaises(SDKError):
            process.capture('echo shell')
        self.assertNotIn('CC', process.sanitized_environment({'CC': 'clang'}))

    def test_elf_header_scope_and_refusals(self):
        file = self.write('elf', header(kind=1))
        self.assertEqual(elf.read_elf_header(file, 183, 1)['machine'], 183)
        self.assertEqual(elf.parse_elf_header(elf32_header(), machine=40, required_type=1),
                         {'class': 32, 'endian': 'little', 'machine': 40, 'type': 1})
        self.assertIsNone(elf.parse_elf_header(b'text'))
        for data, machine, kind in ((b'\x7fELF', 183, 1), (header(62), 183, None),
                                    (header(kind=3), 183, 1), (elf32_header()[:40], 40, 1)):
            with self.subTest(data=data[:8]), self.assertRaises(SDKError):
                elf.parse_elf_header(data, machine=machine, required_type=kind)
        self.assertEqual(elf.read_elf_dynamic(file)['needed'], [])
        arm_file = self.write('arm-elf', elf32_header(kind=1))
        arm_dyn = elf.read_elf_dynamic(arm_file, machine=40)
        self.assertEqual((arm_dyn['class'], arm_dyn['machine'], arm_dyn['needed']), (32, 40, []))
        with self.assertRaisesRegex(SDKError, 'ELF32 little-endian'):
            elf.parse_elf_header(header(machine=40, kind=1), machine=40)
        with self.assertRaisesRegex(SDKError, 'ELF64 little-endian'):
            elf.parse_elf_header(elf32_header(machine=183, kind=1), machine=183)
        with self.assertRaisesRegex(SDKError, 'ELF64 little-endian'):
            elf.is_elf64_executable(arm_file, machine=40)

    def test_elf32_dynamic_fields(self):
        strings = b'\0libedit.so.3\0libc.so.12\0'
        strtab_off, dyn_off = 256, 320
        dyn = b''.join(struct.pack('<iI', tag, val) for tag, val in (
            (5, strtab_off), (10, len(strings)), (14, 1), (1, 14), (0, 0)
        ))
        data = bytearray(512)
        data[:52] = elf32_header(machine=40, kind=3)
        struct.pack_into('<I', data, 28, 52)
        struct.pack_into('<HH', data, 42, 32, 3)
        struct.pack_into('<IIIIIIII', data, 52, 1, 0, 0, 0, 512, 512, 5, 4096)
        struct.pack_into('<IIIIIIII', data, 84, 2, dyn_off, dyn_off, dyn_off, len(dyn), len(dyn), 6, 4)
        struct.pack_into('<IIIIIIII', data, 116, 0x6474e552, dyn_off, dyn_off, dyn_off, len(dyn), len(dyn), 4, 4)
        data[strtab_off:strtab_off + len(strings)] = strings
        data[dyn_off:dyn_off + len(dyn)] = dyn
        arm_so = self.write('libedit.so.3', bytes(data))
        result = elf.read_elf_dynamic(arm_so, machine=40)
        self.assertEqual((result['class'], result['machine'], result['soname'], result['needed'], result['relro']),
                         (32, 40, 'libedit.so.3', ['libc.so.12'], True))

    def test_dynamic_fields_and_bounds(self):
        file = self.write('elf', dynamic_elf())
        result = elf.read_elf_dynamic(file, machine=183)
        self.assertEqual((result['soname'], result['needed'], result['rpath'], result['runpath'], result['relro']), ('libfixture.so.1', ['libc.so.12'], '/unsafe', '$ORIGIN', True))
        for offset, packing, value in ((32, '<Q', 999999), (54, '<H', 55), (256 + 8, '<Q', 0x900000), (256 + 16 + 8, '<Q', 1 << 30), (256 + 32 + 8, '<Q', 99999)):
            bad = bytearray(dynamic_elf()); struct.pack_into(packing, bad, offset, value); file.write_bytes(bad)
            with self.subTest(offset=offset), self.assertRaises(SDKError):
                elf.read_elf_dynamic(file)
        file.write_bytes(dynamic_elf()[:300])
        with self.assertRaises(SDKError):
            elf.read_elf_dynamic(file)

    def test_archive_gnu_bsd_and_malformed(self):
        file = self.write('file.a', archive(header(kind=1)))
        self.assertEqual(elf.read_archive(file, 183), {'elf_members': 1, 'machine': 183})
        file.write_bytes(archive(elf32_header(kind=1), 'arm.o/'))
        self.assertEqual(elf.read_archive(file, 40), {'elf_members': 1, 'machine': 40})
        file.write_bytes(archive(b'index', '/') + archive(b'long-name.o/\n', '//')[8:] + archive(header(kind=1), '/0')[8:])
        self.assertEqual(elf.read_archive(file, 183)['elf_members'], 1)
        name = b'long-object-name.o\0'; index = b'__.SYMDEF SORTED\0'
        file.write_bytes(archive(index + b'index', '#1/' + str(len(index))) + archive(name + header(kind=1), '#1/' + str(len(name)))[8:])
        self.assertEqual(elf.read_archive(file, 183)['elf_members'], 1)
        for data in (b'!<thin>\n', archive(b'text'), archive(header(62, 1)), archive(header(kind=1))[:-1], archive(header(kind=1), '/999')):
            file.write_bytes(data)
            with self.subTest(data=data[:24]), self.assertRaises(SDKError):
                elf.read_archive(file, 183)

    def test_posix_unavailable_operations_reject_early(self):
        with patch.object(process.os, 'name', 'nt'):
            with self.assertRaisesRegex(SDKError, 'POSIX'):
                process.OwnedProcessGroup(['unused'], cwd=self.root, env={}, stdout=None, stderr=None)
            with self.assertRaisesRegex(SDKError, 'POSIX'):
                process.ContextLocks([], self.root)

class AdditionalCoreTests(TemporaryCase):
    def test_relro_requires_positive_contained_memory_range(self):
        file = self.write('elf', dynamic_elf())
        self.assertTrue(elf.read_elf_dynamic(file)['relro'])
        for offset, value in ((64 + 112 + 40, 0), (64 + 112 + 16, 0x900000), (64 + 112 + 40, 1000)):
            data = bytearray(dynamic_elf()); struct.pack_into('<Q', data, offset, value); file.write_bytes(data)
            with self.subTest(offset=offset, value=value), self.assertRaises(SDKError):
                elf.read_elf_dynamic(file)
        data = bytearray(dynamic_elf()); struct.pack_into('<I', data, 64 + 56, 0x6474e552); file.write_bytes(data)
        with self.assertRaises(SDKError): elf.read_elf_dynamic(file)

    def test_atomic_replacement_preserves_old_hardlinked_receipt(self):
        receipt = self.write('receipt.json', '{"accepted":true}\n')
        output = self.root / 'output.json'; os.link(receipt, output)
        original = receipt.read_bytes(); original_inode = receipt.stat().st_ino
        jsonio.write_json(output, {'new': 1}, exclusive=False)
        self.assertEqual(receipt.read_bytes(), original)
        self.assertEqual(receipt.stat().st_ino, original_inode)
        self.assertNotEqual(output.stat().st_ino, original_inode)
        self.assertEqual(jsonio.read_json(output), {'new': 1})

    def test_capture_explicit_bytes_input(self):
        result = process.capture([sys.executable, '-c', 'import sys;sys.stdout.buffer.write(sys.stdin.buffer.read())'], input=b'\x00\xff')
        self.assertEqual(result.stdout, b'\x00\xff')
        with self.assertRaises(SDKError): process.capture(['unused'], input='text')

class CanonicalTraversalTests(TemporaryCase):
    def test_symlink_parent_traversal_uses_filesystem_semantics(self):
        (self.root / 'real/sub').mkdir(parents=True)
        target = self.write('real/payload', 'preserve')
        (self.root / 'alias').symlink_to('real/sub')
        traversed = str(self.root / 'alias') + '/../payload'
        self.assertEqual(paths.canonical_existing(traversed), str(target))
        self.assertEqual(paths.canonical_new(traversed), str(target))
        with self.assertRaisesRegex(SDKError, 'overlapping'):
            paths.reject_overlap(traversed, target)
        self.assertEqual(paths.canonical_new(str(self.root / 'alias') + '/../new/path'), str(self.root / 'real/new/path'))


class CaseIdentityTests(TemporaryCase):
    def test_case_alias_existing_ancestor_blocks_new_child_overlap(self):
        source = self.root / 'Source'; source.mkdir()
        alias = self.root / 'source'
        if not alias.exists() or not os.path.samefile(source, alias):
            self.skipTest('filesystem does not expose case aliases')
        # Distinct directories must remain usable on the same filesystem.
        other = self.root / 'Distinct'; other.mkdir()
        paths.reject_overlap(source, other / 'new')
        with self.assertRaisesRegex(SDKError, 'overlapping'):
            paths.reject_overlap(source, alias / 'new-output')
        self.assertTrue(paths.inside(alias / 'new-output', source))
        self.assertFalse(paths.inside(alias, source))


class TestModuleImportTests(TemporaryCase):
    def test_each_test_module_imports_without_prior_modules(self):
        # Discovery imports modules in sorted order in one interpreter. Import
        # each module in a fresh module and path state, as if it sorted first.
        code = '''
import importlib, os, sys, traceback
tests = sys.argv[1]
base = [entry for entry in sys.path if entry != tests]
local = ('emberbsd_sdk', 'test_')
names = sorted(name[:-3] for name in os.listdir(tests)
               if name.startswith('test_') and name.endswith('.py'))
failures = []
for name in names:
    sys.path[:] = [tests] + base
    for module in [m for m in sys.modules if m.startswith(local) or m.endswith('_fixture')]:
        del sys.modules[module]
    try:
        importlib.import_module(name)
    except BaseException:
        failures.append(name + ': ' + traceback.format_exc(limit=-1))
sys.stdout.write(''.join(failures))
raise SystemExit(1 if failures else 0)
'''
        result = subprocess.run([sys.executable, '-B', '-I', '-S', '-c', code, str(SDK_SOURCE / 'tests')],
                                cwd=self.root, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class GitEnvironmentTests(TemporaryCase):
    def check_fixture_keeps_makefile(self, hostile):
        repository = self.root / 'repository'
        self.write('repository/sub/Makefile', 'all:\n')
        self.write('repository/README', 'fixture\n')
        with patch.dict(os.environ, hostile):
            # The machine config really hides the Makefile from plain Git.
            subprocess.run(['git', 'init', '-q', str(repository)], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            ignored = subprocess.run(['git', '-C', str(repository), 'check-ignore', 'sub/Makefile'],
                                     capture_output=True)
            self.assertEqual(ignored.returncode, 0, ignored.stderr)
            for args in (['add', '.'], ['commit', '-qm', 'Fixture']):
                subprocess.run(['git', '-C', str(repository), *args], check=True, env=git_environment())
            listed = subprocess.run(['git', '-C', str(repository), 'ls-files'], check=True,
                                    capture_output=True, text=True, env=git_environment()).stdout
            packed = subprocess.run(['git', '-C', str(repository), 'archive', '--format=tar', 'HEAD'],
                                    check=True, capture_output=True, env=git_environment()).stdout
        self.assertEqual(listed.split(), ['README', 'sub/Makefile'])
        with tarfile.open(fileobj=io.BytesIO(packed)) as members:
            self.assertIn('sub/Makefile', members.getnames())

    def test_global_and_system_config_do_not_change_fixture_files(self):
        hostile = hostile_git_environment(self.root / 'machine')
        self.check_fixture_keeps_makefile(hostile)

    def test_xdg_ignore_and_attributes_do_not_change_fixture_files(self):
        hostile = hostile_git_environment(self.root / 'machine')
        hostile.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
        self.check_fixture_keeps_makefile(hostile)

    def test_inherited_git_variables_are_dropped(self):
        environment = git_environment({'PATH': '/bin', 'GIT_DIR': '/elsewhere', 'GIT_INDEX_FILE': '/x'})
        self.assertNotIn('GIT_DIR', environment)
        self.assertNotIn('GIT_INDEX_FILE', environment)
        self.assertEqual(environment['PATH'], '/bin')
        self.assertEqual(environment['GIT_CONFIG_GLOBAL'], os.devnull)



class GitSourceMaterializationTests(TemporaryCase):
    """Git status rejects missing and symlink-shadowed tracked paths."""

    def repository(self, files, *, ignore=None):
        repository = self.root / 'repository'
        for name, contents in files.items():
            self.write('repository/' + name, contents)
        if ignore is not None:
            self.write('repository/.gitignore', ignore)
        for args in (['init', '-q'], ['add', '.'], ['commit', '-qm', 'Fixture']):
            subprocess.run(['git', '-C', str(repository), *args], check=True, env=git_environment())
        return repository

    def test_git_status_covers_tracked_deletion_and_file_type_change(self):
        repository = self.repository({'deleted': 'gone\n', 'regular': 'same\n', 'target': 'same\n'})
        (repository / 'deleted').unlink()
        with self.assertRaisesRegex(SDKError, 'clean Git root'):
            provenance.git_source(str(repository))

        (repository / 'deleted').write_text('gone\n')
        (repository / 'regular').unlink()
        (repository / 'regular').symlink_to('target')
        with self.assertRaisesRegex(SDKError, 'clean Git root'):
            provenance.git_source(str(repository))

    def test_git_status_covers_ignored_directory_alias_over_tracked_parent(self):
        repository = self.repository({'a/b/file': 'same\n'}, ignore='/alias/\n')
        alias = repository / 'alias/b'
        alias.mkdir(parents=True)
        (alias / 'file').write_text('same\n')
        tracked = repository / 'a/b/file'
        tracked.unlink()
        tracked.parent.rmdir()
        tracked.parent.parent.rmdir()
        (repository / 'a').symlink_to('alias')
        with self.assertRaisesRegex(SDKError, 'clean Git root'):
            provenance.git_source(str(repository))

    def test_index_filter_preserves_exceptional_records(self):
        repository = self.repository({'a': 'first', 'b': 'middle', 'café': 'last'})
        root = str(repository)
        self.assertEqual(provenance.git_source(root)['external_gitlinks'], [])
        for flag in ('assume-unchanged', 'skip-worktree'):
            def update(prefix):
                subprocess.run(['git', '-C', root, 'update-index', '--' + prefix + flag, 'b'],
                               check=True, env=git_environment())
            update('')
            with self.assertRaisesRegex(SDKError, 'must not hide tracked paths'):
                provenance.git_source(root)
            update('no-')

    def test_git_source_does_not_lstat_every_tracked_path_after_clean_status(self):
        names = [f'a/b/c/file{index}' for index in range(4)] + ['a/b/other', 'a/top', 'd/e/file', 'root-file']
        repository = self.repository({name: name + '\n' for name in names})
        tracked_paths = {str(repository / name) for name in names}
        tracked_paths.update(str(parent) for name in names
                             for parent in (repository / name).parents
                             if parent != repository and parent.is_relative_to(repository))
        calls = []
        real_lstat = os.lstat
        def counted(path, *args, **kwargs):
            calls.append(os.fspath(path))
            return real_lstat(path, *args, **kwargs)
        with patch('os.lstat', side_effect=counted):
            provenance.git_source(str(repository))
        self.assertFalse(tracked_paths.intersection(calls))


class GitSourceMachineConfigTests(TemporaryCase):
    """git_source must not let machine Git config hide source changes."""

    def repository(self):
        repository = self.root / 'repository'
        self.write('repository/README', 'fixture\n')
        for args in (['init', '-q'], ['add', '.'], ['commit', '-qm', 'Fixture']):
            subprocess.run(['git', '-C', str(repository), *args], check=True, env=git_environment())
        self.write('repository/untracked.c', 'int x;\n')
        return repository

    def home(self):
        home = self.root / 'home'
        self.write('home/ignore', 'untracked.c\n')
        self.write('home/.gitconfig', f'[core]\n\texcludesFile = {home / "ignore"}\n')
        self.write('home/.config/git/ignore', 'untracked.c\n')
        return home

    def check_dirty(self, environment):
        repository = self.repository()
        with patch.dict(os.environ, environment):
            # Only the fixture selects machine config; CI runners set XDG_CONFIG_HOME.
            for key in [k for k in os.environ if k == 'XDG_CONFIG_HOME' or k.startswith('GIT_')]:
                if key not in environment:
                    del os.environ[key]
            # The machine config really hides the untracked file from plain Git.
            hidden = subprocess.run(['git', '-C', str(repository), 'status', '--porcelain'],
                                    check=True, capture_output=True).stdout
            self.assertEqual(hidden, b'')
            with self.assertRaisesRegex(SDKError, 'clean Git root'):
                provenance.git_source(str(repository))
            with self.assertRaisesRegex(SDKError, 'clean Git root'):
                provenance.git_source(str(repository), env=dict(PATH=os.environ['PATH'], **environment))

    def test_home_gitconfig_excludes_file_does_not_hide_untracked_file(self):
        self.check_dirty(dict(HOME=str(self.home())))

    def test_default_home_ignore_file_does_not_hide_untracked_file(self):
        home = self.home()
        (home / '.gitconfig').unlink()
        self.check_dirty(dict(HOME=str(home)))

    def test_xdg_ignore_file_does_not_hide_untracked_file(self):
        xdg = self.root / 'xdg'
        self.write('xdg/git/ignore', 'untracked.c\n')
        self.check_dirty(dict(HOME=str(self.root / 'empty-home'), XDG_CONFIG_HOME=str(xdg)))

    def test_production_environment_reads_only_repository_config(self):
        environment = process.git_environment({'PATH': '/bin', 'HOME': '/home/user', 'XDG_CONFIG_HOME': '/x',
                                               'GIT_DIR': '/elsewhere'})
        self.assertNotIn('GIT_DIR', environment)
        self.assertNotIn('XDG_CONFIG_HOME', environment)
        self.assertEqual((environment['GIT_CONFIG_GLOBAL'], environment['GIT_CONFIG_SYSTEM'],
                          environment['GIT_CONFIG_NOSYSTEM']), (os.devnull, os.devnull, '1'))
        configured = {environment[f'GIT_CONFIG_KEY_{index}']: environment[f'GIT_CONFIG_VALUE_{index}']
                      for index in range(int(environment['GIT_CONFIG_COUNT']))}
        self.assertEqual(configured, {'core.excludesFile': os.devnull, 'core.attributesFile': os.devnull})

if __name__ == '__main__':
    unittest.main()
