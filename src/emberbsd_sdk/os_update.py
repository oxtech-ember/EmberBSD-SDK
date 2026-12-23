# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Describe a generation of OS sets in one authenticated release."""

import re
from pathlib import Path

from .errors import SDKError
from .jsonio import loads_json
from .release_catalog import _COMMIT, _SHA256, _SLUG, _integer, _object, _pattern, local_artifact
from .release_signing import read_bytes


PREFIX = 'os-update-'
SCHEMA = 'emberbsd.os-update.v1'
MAX_DESCRIPTOR = 32 * 1024
MAX_GENERATION = 2**63 - 1
REQUIRED = {'boot', 'base', 'etc'}
# A set can have a delta index and a delta pack.  A client finds them by ID.
DELTA = ('-delta-index', '-delta-pack')


def descriptor_generation(record):
    profile = record['id'][len(PREFIX):]
    _pattern(profile, _SLUG, 'OS update profile')
    name = Path(record['path']).name
    match = re.fullmatch(re.escape(record['id']) + r'-g([1-9][0-9]{0,18})\.json', name)
    if not match or record['kind'] != 'os-set' or not 0 < record['size'] <= MAX_DESCRIPTOR:
        raise SDKError('invalid OS update descriptor kind, name or size')
    generation = int(match[1])
    _integer(generation, 'OS update generation', maximum=MAX_GENERATION)
    return generation


def _is_member(member, descriptor):
    return (member is not None and member['kind'] == 'os-set' and
            member['target'] == descriptor['target'] and not member['depends'] and
            not member['id'].startswith(PREFIX) and member['size'] > 0 and
            member['path'].endswith('.tar.xz'))


def delta_names(member):
    return tuple(member + suffix for suffix in DELTA)


def check_deltas(artifacts):
    """Require a complete pair of delta records next to the set that it describes."""
    for name, record in artifacts.items():
        for suffix in DELTA:
            if not name.endswith(suffix):
                continue
            member = artifacts.get(name[:-len(suffix)])
            if (member is None or member['kind'] != 'os-set' or not member['path'].endswith('.tar.xz') or
                    record['kind'] != 'os-set' or record['target'] != member['target'] or
                    record['depends'] or record['size'] <= 0 or
                    not record['path'].endswith(suffix.replace('-delta-', '.delta-')) or
                    any(other not in artifacts for other in delta_names(member['id']))):
                raise SDKError(f'expected both delta records of one OS set with its target: {name}')


def read_descriptor(data, record, artifacts):
    generation = descriptor_generation(record)
    value = loads_json(data, max_bytes=MAX_DESCRIPTOR)
    _object(value, ('schema', 'profile', 'generation', 'target', 'os_commit', 'sets'), 'OS update')
    _pattern(value['profile'], _SLUG, 'OS update profile')
    _integer(value['generation'], 'OS update generation', maximum=MAX_GENERATION)
    _pattern(value['os_commit'], _COMMIT, 'OS update source commit')
    if (value['schema'] != SCHEMA or record['id'] != PREFIX + value['profile'] or
            value['target'] != record['target'] or value['generation'] != generation):
        raise SDKError('OS update identity, generation or target differs from its release record')
    sets = value['sets']
    if not isinstance(sets, dict) or set(sets) not in (REQUIRED, REQUIRED | {'comp'}):
        raise SDKError('OS update requires boot, base and etc; only comp is optional')
    for role, member_id in sets.items():
        _pattern(member_id, _SLUG, 'OS update member ID')
        member = artifacts.get(member_id)
        if not _is_member(member, record):
            raise SDKError(f'OS update {role} must select a nonempty .tar.xz leaf OS set with the descriptor target')
    if len(set(sets.values())) != len(sets) or set(sets.values()) != set(record['depends']):
        raise SDKError('OS update roles must exactly match the distinct descriptor dependencies')
    return value


def retired_members(previous, candidate):
    """Find superseded OS leaves in two inventories indexed by artifact ID."""
    retired = set()
    for name, prior in previous.items():
        if not name.startswith(PREFIX) or name not in candidate:
            continue
        current = candidate[name]
        if (prior['target'] != current['target'] or
                descriptor_generation(current) <= descriptor_generation(prior)):
            continue
        for member in prior['depends']:
            if _is_member(previous.get(member), prior):
                retired.add(member)
    # Other profiles and non-OS artifacts can share these leaves.
    for record in candidate.values():
        retired.difference_update(record['depends'])
    # The delta records of a set leave the release together with it.
    retired.update(name for member in list(retired) for name in delta_names(member)
                   if name in previous)
    return retired


def check_detached_sets(previous, candidate, requested, *, retry):
    """Allow only an exact, metadata-only removal of detached legacy sets."""
    old = {item['id']: item for item in previous['artifacts']}
    referenced = {name for item in old.values() for name in item['depends']}
    for name, (profile, digest) in requested.items():
        _pattern(name, _SLUG, 'OS set ID')
        _pattern(profile, _SLUG, 'OS profile')
        _pattern(digest, _SHA256, 'OS set SHA256')
        descriptor = old.get(PREFIX + profile)
        if descriptor is None:
            raise SDKError(f'unknown OS profile: {profile}')
        descriptor_generation(descriptor)
        if retry and name not in old:
            # The exact signed candidate is already current. Only cleanup remains.
            continue
        item = old.get(name)
        if (name in referenced or not _is_member(item, descriptor) or
                item['sha256'] != digest):
            raise SDKError(f'expected an unreferenced OS archive with matching target and SHA256: {name}')
    retained = [item for name, item in old.items() if name not in requested]
    if candidate['sources'] != previous['sources'] or candidate['artifacts'] != retained:
        raise SDKError('OS set retirement must preserve all other records and sources')


def _require_deltas(sets, artifacts, old, prior):
    """Require the delta records of each set that a published generation lacks.

    A device on an earlier generation updates with the delta of the current
    set.  The pack holds every file of the set, so one pack serves all earlier
    generations.  etc is always downloaded in full.  A role that the published
    generation lacks has no earlier archive.  The publisher checks each listed
    record on the server before it changes current.
    """
    published = {old[member]['sha256'] for member in prior['depends']}
    for role, member in sets.items():
        # Three sets mean that the published generation has no comp.
        if role == 'etc' or (role == 'comp' and len(prior['depends']) == len(REQUIRED)):
            continue
        if artifacts[member]['sha256'] not in published and delta_names(member)[0] not in artifacts:
            raise SDKError(f'{member} has no delta records for the published generation; '
                           'see scripts/os-delta.py')


def check_publication(release, directory, previous=None, *, inherited=()):
    """Keep unchanged generations bound to the same descriptor and member records."""
    artifacts = {a['id']: a for a in release['artifacts']}
    old = {a['id']: a for a in previous['artifacts']} if previous else {}
    for name, record in artifacts.items():
        if not name.startswith(PREFIX):
            continue
        generation = descriptor_generation(record)
        if name in old:
            prior = old[name]
            floor = descriptor_generation(prior)
            if generation < floor or record['target'] != prior['target']:
                raise SDKError('OS update generation regressed or the profile target changed')
            if generation == floor and (record != prior or any(
                    artifacts[member] != old[member] for member in prior['depends'])):
                raise SDKError('changed OS update selection requires a new generation')
        if name not in inherited:
            data = read_bytes(local_artifact(directory, record['path']), MAX_DESCRIPTOR)
            sets = read_descriptor(data, record, artifacts)['sets']
            if name in old:
                _require_deltas(sets, artifacts, old, old[name])
    retired = retired_members(old, artifacts)
    retained = retired.intersection(artifacts)
    if retained:
        raise SDKError(f'remove superseded OS sets from the draft: {sorted(retained)}')
    check_deltas(artifacts)
    return retired
