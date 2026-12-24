# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Draft the next OS update generation of one device profile."""

import copy
import shutil
import tarfile
from pathlib import Path

from .errors import SDKError
from .jsonio import json_bytes, read_json
from .release_catalog import _COMMIT, _integer, _pattern, file_reference
from . import os_delta, os_update


SETS = ('base', 'comp', 'etc')
BUILDID = 'BUILDID'
BOOT_ARCHIVE = 'boot.tar.xz'
BOOT_RECEIPT = 'receipt.json'
NOTE = ('NetBSD and third-party notices of EmberBSD. '
        'https://github.com/oxtech-ember/EmberBSD/tree/')


def _unpacked_size(path):
    with tarfile.open(path) as archive:
        return sum(member.size for member in archive if member.isfile())


def _boot_set(directory):
    receipt = read_json(directory / BOOT_RECEIPT)
    if file_reference(directory / BOOT_ARCHIVE) != receipt['archive']:
        raise SDKError('boot archive differs from its build receipt')
    return receipt


def compose(previous, sets_directory, boot_directory, output, *, date, min_generation=None,
            release_id=None, deltas=None):
    """Write the new payloads below OUTPUT and return the release draft and a summary.

    PREVIOUS is the authenticated release that the draft continues.  SETS_DIRECTORY
    holds base, comp and etc of one OS build with its BUILDID.  BOOT_DIRECTORY is the
    boot set of the same OS commit.  MIN_GENERATION is the first generation that the
    installed devices accept: an image can carry a generation that no release has.
    """
    sets_directory, boot_directory, output = Path(sets_directory), Path(boot_directory), Path(output)
    commit = (sets_directory / BUILDID).read_text().strip()
    _pattern(commit, _COMMIT, 'OS set source commit')
    receipt = _boot_set(boot_directory)
    if receipt['os_commit'] != commit:
        raise SDKError('the boot set and the OS sets come from different commits')
    profile, target = receipt['profile'], receipt['target']

    old = {item['id']: item for item in previous['artifacts']}
    paths = {item['path'] for item in previous['artifacts']}
    name = os_update.PREFIX + profile
    prior = old.get(name)
    generation = os_update.descriptor_generation(prior) + 1 if prior else 1
    if min_generation is not None:
        _integer(min_generation, 'first generation', maximum=os_update.MAX_GENERATION)
        generation = max(generation, min_generation)

    added = []

    def record(ident, relative, depends=()):
        if relative in paths:
            raise SDKError(f'the release already holds this path: {relative}')
        item = dict(id=ident, path=relative, kind='os-set', host=None, target=copy.deepcopy(target),
                    depends=sorted(depends), licenses=[NOTE + commit])
        added.append(item)
        return item

    def archive(ident, relative, source, unpacked):
        reference = file_reference(source)
        if ident in old:  # Another profile of this commit published the same archive.
            if old[ident]['target'] != target or any(old[ident][key] != reference[key] for key in reference):
                raise SDKError(f'the published archive of this commit differs: {ident}')
            return
        item = record(ident, relative)
        destination = output / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        item.update(reference, unpacked_size=unpacked)

    arch, revision = target['arch'], commit[:16]
    sets = {}
    for role in SETS:
        source = sets_directory / (role + '.tar.xz')
        sets[role] = f'os-{role}-{arch}-sysroot-{revision}'
        archive(sets[role], f'os/{arch}/{sets[role][3:]}.tar.xz', source, _unpacked_size(source))
    sets['boot'] = f'os-boot-{profile}-{revision}'
    archive(sets['boot'], f'os/{arch}/{sets["boot"]}.tar.xz', boot_directory / BOOT_ARCHIVE,
            receipt['unpacked_size'])

    descriptor = json_bytes(dict(schema=os_update.SCHEMA, profile=profile, generation=generation,
                                 os_commit=commit, target=target, sets=sets))
    item = record(name, f'os/updates/{name}-g{generation}.json', sets.values())
    destination = output / item['path']
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(descriptor)
    item.update(file_reference(destination), unpacked_size=len(descriptor))

    artifacts = [copy.deepcopy(a) for a in previous['artifacts'] if a['id'] != name] + added
    if prior:
        retired = os_update.retired_members(old, {a['id']: a for a in artifacts})
        artifacts = [a for a in artifacts if a['id'] not in retired]
    if deltas is not None:
        os_delta.add_records(artifacts, output, Path(deltas))

    release_id = release_id or f'netbsd-{arch}-{date}-os-update-{profile}-{commit[:12]}'
    kept = {a['id'] for a in artifacts}
    summary = dict(release_id=release_id, previous_release_id=previous['release_id'],
                   profile=profile, generation=generation, os_commit=commit,
                   added=sorted(kept - set(old)), removed=sorted(set(old) - kept))
    return dict(previous, release_id=release_id, artifacts=artifacts), summary
