# SPDX-License-Identifier: BSD-2-Clause
"""Read exact package identities and hashes from a signed release index."""

import re
import subprocess

from .errors import SDKError
from .jsonio import json_bytes, loads_json
from .release_catalog import _pattern, _SHA256, _SLUG


def package_revision(name):
    """Split a pkgsrc package name at its optional numeric revision."""
    match = re.fullmatch(r'(.+?)nb([0-9]+)', name)
    return (match[1], int(match[2])) if match else (name, 0)


def matches(crypto, pattern, name):
    # Version syntax belongs to pkg_tools; do not implement it in Python.
    result = subprocess.run([crypto.prefix.tool('pkg_admin'), 'pmatch', pattern, name],
                            env={'PATH': crypto.prefix.path, 'LC_ALL': 'C'},
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    if result.returncode not in (0, 1):
        raise SDKError('pkg_admin pmatch failed')
    return result.returncode == 0


def newer_package(crypto, old, new):
    """Require a newer version or revision of the same pkgsrc package."""
    old_base, separator, old_version = old.rpartition('-')
    new_base, _, new_version = new.rpartition('-')
    if not separator or not old_base or old_base != new_base or not old_version or not new_version:
        return False
    before, old_revision = package_revision(old)
    after, new_revision = package_revision(new)
    if before == after:
        return new_revision > old_revision
    return matches(crypto, old_base + '>' + old_version, new)


def withdrawal_arguments(values):
    result = {}
    for value in values:
        identity, _, digest = value.partition('=')
        if not identity or not digest or identity in result:
            raise SDKError('--withdraw-artifact requires unique ID=SHA256 values')
        _pattern(identity, _SLUG, 'withdrawn artifact id')
        _pattern(digest, _SHA256, 'withdrawn artifact sha256')
        result[identity] = digest
    return result


def extend_withdrawals(previous, pairs):
    records = parse_withdrawals(previous) if previous is not None else set()
    records.update(pairs)
    return json_bytes(dict(schema='emberbsd.withdrawals.v1',
                           artifacts=[dict(id=k, sha256=v) for k, v in sorted(records)]))


def parse_withdrawals(data):
    value = loads_json(data)
    if (not isinstance(value, dict) or set(value) != {'schema', 'artifacts'} or
            value['schema'] != 'emberbsd.withdrawals.v1' or
            not isinstance(value['artifacts'], list)):
        raise SDKError('invalid signed withdrawal index')
    pairs = set()
    for item in value['artifacts']:
        if not isinstance(item, dict) or set(item) != {'id', 'sha256'}:
            raise SDKError('invalid signed withdrawal record')
        _pattern(item['id'], _SLUG, 'withdrawn artifact id')
        _pattern(item['sha256'], _SHA256, 'withdrawn artifact sha256')
        pairs.add((item['id'], item['sha256']))
    return pairs
