# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Read the local package databases under the caller's reader locks."""

import subprocess

from .client_config import _parse_root, install_paths
from .errors import SDKError


def _query(native, config, *options):
    _, database = install_paths(config)
    if not database.exists():
        return b''
    result = subprocess.run([native.tool('pkg_info'), '-K', str(database), *options],
        env={'PATH': native.path, 'LC_ALL': 'C'}, capture_output=True, timeout=600)
    if result.returncode and not (result.returncode == 1 and not result.stdout and not result.stderr):
        raise SDKError('cannot read installed package inventory: ' + result.stderr.decode('utf-8', 'replace'))
    return result.stdout


def _root(path, config):
    return _parse_root(path + ('@native' if config.get('host') is not None else ''), 'installed PKGPATH')


def installed_inventory(native, config):
    """Read installed names and paths for version checks and updates."""
    from .binary_catalog import parse_summary, scalar
    packages = []
    for record in parse_summary(_query(native, config, '-X', '-a')):
        root = _root(scalar(record, 'PKGPATH'), config) if 'PKGPATH' in record else None
        packages.append(dict(pkgname=scalar(record, 'PKGNAME'), root=root))
    return sorted(packages, key=lambda package: package['pkgname'])


def _identities(native, repo, names):
    if names:
        for record in installed_inventory(native, repo):
            yield record['root'], record['pkgname']
    else:
        # A presence check needs no descriptions, package names or dependency lists.
        for path in _query(native, repo, '-a', '-Q', 'PKGPATH').decode('utf-8').splitlines():
            yield _root(path, repo), None


def installed_roots(native, repositories, requested, *, names):
    """Match unambiguous paths in their role. Return names only when requested."""
    requested = set(requested)
    found = {}
    ambiguous = set()
    for repo in repositories:
        if not any(root.endswith('@native') == (repo.get('host') is not None) for root in requested):
            continue
        for root, name in _identities(native, repo, names):
            if root in requested:
                if root in found:
                    ambiguous.add(root)
                found[root] = name
    return {root: name for root, name in found.items() if root not in ambiguous}
