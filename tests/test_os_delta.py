# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Delta records of OS sets: the archive store, the build step and the draft."""

import contextlib
import hashlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from emberbsd_sdk.errors import SDKError
from emberbsd_sdk.jsonio import json_bytes
from emberbsd_sdk import os_delta, os_update

# A stand-in for ember-set-delta.py: the pack lists the content of the inputs.
TOOL = '''import hashlib, json, sys
from pathlib import Path
new, rest = sys.argv[1], sys.argv[2:]
options = list(zip(rest[::2], rest[1::2]))
olds = [value for key, value in options if key == '--old']
outputs = dict(options)
pack = b'+'.join(Path(path).read_bytes() for path in [new, *olds])
index = b'index of ' + Path(new).read_bytes()
for key, data in (('--index', index), ('--pack', pack)):
    Path(outputs[key]).write_bytes(data)
def describe(data):
    return {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest(), 'unpacked_size': 7}
print(json.dumps({'index': describe(index), 'pack': describe(pack)}))
'''
TARGET = dict(arch='x86_64', triplet='x86_64--netbsd', abi='netbsd-11', runtime='libc++')


def record(ident, data, path, depends=()):
    return dict(id=ident, path=path, kind='os-set', host=None, target=TARGET, depends=list(depends),
                size=len(data), sha256=hashlib.sha256(data).hexdigest(), unpacked_size=len(data),
                licenses=['BSD'])


class OSDeltaTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        (self.work / 'tool.py').write_text(TOOL)
        self.server = {}
        self.count = 0

    def release(self, generation, **sets):
        """A current release of one profile; SETS maps a role to its content."""
        artifacts, members = [], {}
        for role, data in sets.items():
            members[role] = f'{role}-g{generation}'
            artifacts.append(record(members[role], data, f'{role}-g{generation}.tar.xz'))
            self.server[members[role]] = data
        descriptor = dict(schema=os_update.SCHEMA, profile='p', generation=generation, target=TARGET,
                          os_commit='e' * 40, sets=members)
        data = json_bytes(descriptor)
        name = os_update.PREFIX + 'p'
        self.server[name] = data
        artifacts.append(record(name, data, f'{name}-g{generation}.json', members.values()))
        return dict(artifacts=artifacts)

    def build(self, release, **sets):
        self.count += 1
        new = []
        for role, data in sets.items():
            path = self.work / f'new{self.count}-{role}.tar.xz'
            path.write_bytes(data)
            new.append(('p', role, path))
        output = self.work / f'deltas{self.count}'
        with contextlib.redirect_stderr(io.StringIO()):
            table = os_delta.build(release, lambda item: self.server[item['id']],
                                   lambda item, path: path.write_bytes(self.server[item['id']]),
                                   os_delta.Store(self.work / 'store'), new, output, self.work / 'tool.py')
        return table, output

    def test_two_older_archives_survive_retirement(self):
        first = self.release(1, boot=b'boot1', base=b'base1', etc=b'etc1')
        self.build(first, base=b'base2', boot=b'boot2')
        second = self.release(2, boot=b'boot2', base=b'base2', etc=b'etc2')
        self.server.pop('base-g1')  # the server removed the retired archive
        table, output = self.build(second, base=b'base3')
        entry = table[hashlib.sha256(b'base3').hexdigest()]
        self.assertEqual(entry['old'], [hashlib.sha256(data).hexdigest() for data in (b'base2', b'base1')])
        pack = output / (hashlib.sha256(b'base3').hexdigest() + '.delta-pack')
        self.assertEqual(pack.read_bytes(), b'base3+base2+base1')

    def test_every_name_of_an_archive_gets_records(self):
        _, output = self.build(self.release(1, boot=b'boot1', base=b'base1', etc=b'etc1'), base=b'base2')
        draft = [record('one', b'base2', 'os/one.tar.xz'), record('two', b'base2', 'os/two.tar.xz')]
        names = os_delta.add_records(draft, self.work / 'payload', output)
        self.assertEqual(names, ['one-delta-index', 'one-delta-pack', 'two-delta-index', 'two-delta-pack'])
        os_update.check_deltas({item['id']: item for item in draft})

    def test_a_kept_record_of_another_archive_is_an_error(self):
        _, output = self.build(self.release(1, boot=b'boot1', base=b'base1', etc=b'etc1'), base=b'base2')
        draft = [record('os-base', b'base2', 'os/base-2.tar.xz'),
                 record('os-base-delta-index', b'old', 'os/base-1.delta-index')]
        with self.assertRaisesRegex(SDKError, 'another archive'):
            os_delta.add_records(draft, self.work / 'payload', output)

    def test_shared_archive_keeps_the_newest_source_of_each_profile(self):
        store = os_delta.Store(self.work / 'store')
        for key, data in (('a:base', b'a1'), ('a:base', b'a2'), ('b:base', b'b1')):
            item = record(data.decode(), data, data.decode() + '.tar.xz')
            store.keep(key, item, lambda _, path, data=data: path.write_bytes(data))
        new = self.work / 'new.tar.xz'
        new.write_bytes(b'new')
        with contextlib.redirect_stderr(io.StringIO()):
            table = os_delta.build(dict(artifacts=[]), None, None, os_delta.Store(self.work / 'store'),
                                   [('a', 'base', new), ('b', 'base', new)], self.work / 'out',
                                   self.work / 'tool.py')
        self.assertEqual(table[hashlib.sha256(b'new').hexdigest()]['old'],
                         [hashlib.sha256(data).hexdigest() for data in (b'a2', b'b1')])

    def test_published_archive_is_not_its_own_source(self):
        release = self.release(1, boot=b'boot1', base=b'base1', etc=b'etc1')
        table, _ = self.build(release, base=b'base1')
        self.assertEqual(table, {})

    def test_damaged_store_is_an_error(self):
        self.build(self.release(1, boot=b'boot1', base=b'base1', etc=b'etc1'), base=b'base2')
        second = self.release(2, boot=b'boot2', base=b'base2', etc=b'etc2')
        (self.work / 'store' / (hashlib.sha256(b'base1').hexdigest() + '.tar.xz')).write_bytes(b'bad')
        with self.assertRaisesRegex(SDKError, 'absent or damaged'):
            self.build(second, base=b'base3')

    def test_records_follow_the_archive_of_the_draft(self):
        release = self.release(1, boot=b'boot1', base=b'base1', etc=b'etc1')
        _, output = self.build(release, base=b'base2')
        draft = [record('os-base-new', b'base2', 'os/base-new.tar.xz')]
        names = os_delta.add_records(draft, self.work / 'payload', output)
        self.assertEqual(names, ['os-base-new-delta-index', 'os-base-new-delta-pack'])
        self.assertEqual([item['path'] for item in draft[1:]],
                         ['os/base-new.delta-index', 'os/base-new.delta-pack'])
        self.assertEqual([item['unpacked_size'] for item in draft[1:]], [7, 0])
        self.assertEqual((self.work / 'payload/os/base-new.delta-pack').read_bytes(), b'base2+base1')
        os_update.check_deltas({item['id']: item for item in draft})
        # A set that another profile published keeps its records.
        records = list(draft)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(os_delta.add_records(draft, self.work / 'payload', output), [])
        self.assertEqual(draft, records)
        with self.assertRaisesRegex(SDKError, 'no set for'):
            os_delta.add_records([record('other', b'other', 'os/other.tar.xz')],
                                 self.work / 'other', output)


if __name__ == '__main__':
    unittest.main()
