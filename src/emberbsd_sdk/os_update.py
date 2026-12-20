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


def _same_os_target(prior, current):
    """Permit one ABI label migration from the authenticated ARMv7 selection."""
    if prior['target'] == current['target']:
        return True
    # Generation 4 used the kernel revision as the ABI name. The new OS
    # profile uses the ABI major. Retire this transition after publication.
    target = dict(arch='earmv7hf', triplet='armv7--netbsdelf-eabihf',
                  runtime='libc++', abi='netbsd-11')
    return (prior['id'] == current['id'] == 'os-update-earmv7hf' and
            prior['target'] == dict(target, abi='netbsd-11.99.11') and
            current['target'] == target and
            descriptor_generation(prior) == 4 and descriptor_generation(current) == 5 and
            prior['sha256'] == 'b1252fe6ed4352bd7b075ca007d88d1fe06dd91b729c00d9d7e9f15f40f87b2f')


def retired_members(previous, candidate):
    """Find superseded OS leaves in two inventories indexed by artifact ID."""
    retired = set()
    for name, prior in previous.items():
        if not name.startswith(PREFIX) or name not in candidate:
            continue
        current = candidate[name]
        if (not _same_os_target(prior, current) or
                descriptor_generation(current) <= descriptor_generation(prior)):
            continue
        for member in prior['depends']:
            if _is_member(previous.get(member), prior):
                retired.add(member)
    # Other profiles and non-OS artifacts can share these leaves.
    for record in candidate.values():
        retired.difference_update(record['depends'])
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
            if generation < floor or not _same_os_target(prior, record):
                raise SDKError('OS update generation regressed or the profile target changed')
            if generation == floor and (record != prior or any(
                    artifacts[member] != old[member] for member in prior['depends'])):
                raise SDKError('changed OS update selection requires a new generation')
        if name not in inherited:
            data = read_bytes(local_artifact(directory, record['path']), MAX_DESCRIPTOR)
            read_descriptor(data, record, artifacts)
    retired = retired_members(old, artifacts)
    retained = retired.intersection(artifacts)
    if retained:
        raise SDKError(f'remove superseded OS sets from the draft: {sorted(retained)}')
    return retired
