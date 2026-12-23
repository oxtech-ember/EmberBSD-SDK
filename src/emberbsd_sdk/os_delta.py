# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Make the delta records of the OS sets of a release.

The build host runs build() after it makes the sets.  The function keeps the
archives of earlier releases in a store.  The store learns them only from the
authenticated current release.  The publisher removes a retired archive from
the server, so the store is the only source of an archive that is two releases
old.  The composer of the release then calls add_records().
"""

import fcntl
import io
import itertools
import os
import shutil
import subprocess
import sys
from pathlib import Path

from .errors import SDKError
from .jsonio import json_bytes, loads_json, read_json
from . import os_update
from .release_catalog import file_reference
from .release_delivery import _download_artifact, _key, artifact_key, release_snapshot

# The client always downloads etc in full.
ROLES = ('base', 'comp', 'boot')
# A set gets patches from this many earlier archives.
OLDER = 2
# The store keeps this many names for each profile and role.
HISTORY = 4
TABLE = 'deltas.json'
HISTORY_FILE = 'history.json'


def _digest(path):
    return file_reference(path)['sha256']


def _name(suffix):
    """The file name suffix of a delta record."""
    return suffix.replace('-delta-', '.delta-')


class Store:
    """Archives of published sets, each named by its SHA256."""

    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.history = self._read()

    def _read(self):
        history = self.root / HISTORY_FILE
        return read_json(history) if history.exists() else {}

    def path(self, sha256):
        return self.root / (sha256 + '.tar.xz')

    def verified(self, sha256):
        path = self.path(sha256)
        if not path.is_file() or _digest(path) != sha256:
            raise SDKError(f'the stored archive is absent or damaged: {path}')
        return path

    def keep(self, key, record, fetch):
        """Store the published archive of a set and remember it as the newest."""
        sha256 = record['sha256']
        path = self.path(sha256)
        if not path.is_file() or _digest(path) != sha256:
            fetch(record, path)
        self.verified(sha256)
        # Another build of the same host can use this store.
        with open(self.root / (HISTORY_FILE + '.lock'), 'ab') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.history = self._read()
            older = [name for name in self.history.get(key, []) if name != sha256]
            self.history[key] = [sha256, *older][:HISTORY]
            temporary = self.root / (HISTORY_FILE + '.new')
            temporary.write_bytes(json_bytes(self.history))
            os.replace(temporary, self.root / HISTORY_FILE)


def published_sets(release, profiles, read):
    """The archives that the current release selects, by (profile, role)."""
    artifacts = {item['id']: item for item in release['artifacts']}
    found = {}
    for profile in profiles:
        record = artifacts.get(os_update.PREFIX + profile)
        if record is None:
            continue
        descriptor = os_update.read_descriptor(read(record), record, artifacts)
        for role in ROLES:
            if role in descriptor['sets']:
                found[profile, role] = artifacts[descriptor['sets'][role]]
    return found


def build(release, read, fetch, store, sets, output, tool):
    """Write the delta files of SETS to OUTPUT and return their table.

    SETS holds (profile, role, archive) triples of the new release.  RELEASE is
    the current release, READ returns the bytes of one of its records and FETCH
    downloads a record to a path.
    """
    published = published_sets(release, sorted({profile for profile, _, _ in sets}), read)
    new = {}
    for profile, role, archive in sets:
        if role not in ROLES:
            raise SDKError(f'a delta needs one of these roles: {", ".join(ROLES)}')
        sha256 = _digest(archive)
        # Two profiles can share one archive.
        entry = new.setdefault(sha256, dict(archive=Path(archive).resolve(), sets=[], histories=[]))
        entry['sets'].append(f'{profile}:{role}')
        key = f'{profile}:{role}'
        if (profile, role) in published:
            store.keep(key, published[profile, role], fetch)
        entry['histories'].append([name for name in store.history.get(key, []) if name != sha256])
    output = Path(output)
    output.mkdir(parents=True)
    table = {}
    for sha256, entry in new.items():
        # The newest of each profile first: none loses all of its history.
        olds = list(dict.fromkeys(name for row in itertools.zip_longest(*entry['histories'])
                                  for name in row if name))[:OLDER]
        label = ', '.join(entry['sets'])
        if not olds:
            print(f'{label}: no earlier archive, no delta', file=sys.stderr)
            continue
        command = [sys.executable, '-I', str(Path(tool).resolve(strict=True)), str(entry['archive']),
                   '--index', str(output / (sha256 + _name(os_update.DELTA[0]))),
                   '--pack', str(output / (sha256 + _name(os_update.DELTA[1])))]
        for old in olds:
            command += ['--old', str(store.verified(old))]
        result = subprocess.run(command, capture_output=True, check=False)
        if result.returncode:
            raise SDKError(f'delta tool failed for {label}: {result.stderr.decode(errors="replace").strip()}')
        description = loads_json(result.stdout)
        table[sha256] = dict(sets=entry['sets'], old=olds,
                             index=description['index'], pack=description['pack'])
    (output / TABLE).write_bytes(json_bytes(dict(sets=table)))
    return table


def build_from_current(crypto, public, trust, store, sets, output, tool, *, prefix=''):
    """Run build() against the authenticated current release of a server."""
    with release_snapshot(crypto, public, trust, None, prefix=prefix,
                          repositories=None) as (release, _):
        def read(record):
            data = io.BytesIO()
            public.verify(_key(prefix, artifact_key(record, '')), record['size'], record['sha256'], sink=data)
            return data.getvalue()

        def fetch(record, path):
            _download_artifact(public, record, _key(prefix, artifact_key(record, '')), path)

        return build(release, read, fetch, store, sets, output, tool)


def _add_pair(artifacts, directory, deltas, sha256, entry, member):
    """Add the index and pack records of one set of the draft."""
    records = os_update.delta_names(member['id'])
    paths = [member['path'][:-len('.tar.xz')] + _name(suffix) for suffix in os_update.DELTA]
    present = {item['id']: item['path'] for item in artifacts if item['id'] in records}
    if present:
        if any(present.get(name, path) != path for name, path in zip(records, paths)):
            raise SDKError(f'the draft keeps a delta record of another archive: {member["id"]}')
        # Another profile published this archive with its delta records.
        print(f'{member["id"]}: the draft already has delta records, kept', file=sys.stderr)
        return []
    for name, path, suffix, part in zip(records, paths, os_update.DELTA, ('index', 'pack')):
        target = directory / path
        if target.exists():
            raise SDKError(f'delta output already exists: {target}')
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(deltas / (sha256 + _name(suffix)), target)
        reference = file_reference(target)
        if any(reference[field] != entry[part][field] for field in ('size', 'sha256')):
            raise SDKError(f'damaged delta file of {member["id"]}: {suffix}')
        artifacts.append(dict(
            id=name, path=path, kind='os-set', host=None, target=member['target'], depends=[],
            unpacked_size=entry[part]['unpacked_size'] if part == 'index' else 0,
            licenses=member['licenses'], **reference))
    return list(records)


def add_records(artifacts, directory, deltas):
    """Add the delta records of build() to the artifacts of a release draft.

    A delta belongs to the set with the same SHA256, so the composer can name
    the sets as it wants.  DIRECTORY is the payload root of the draft.
    """
    deltas, directory = Path(deltas), Path(directory)
    names = []
    for sha256, entry in read_json(deltas / TABLE)['sets'].items():
        members = [item for item in artifacts if item['sha256'] == sha256 and item['kind'] == 'os-set'
                   and not item['depends'] and item['path'].endswith('.tar.xz')]
        if not members:
            raise SDKError(f'the draft has no set for the delta of {", ".join(entry["sets"])}; '
                           'make the deltas from the archives of this draft')
        # Two IDs can name the same bytes; each of them gets its records.
        for member in members:
            names += _add_pair(artifacts, directory, deltas, sha256, entry, member)
    return names
