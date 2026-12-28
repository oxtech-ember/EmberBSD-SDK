# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Binary-first component installation, with source builds owned by Ports."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack, redirect_stdout
import hashlib
from importlib import resources
from itertools import islice
import os
from pathlib import Path
import platform
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.parse import urlsplit, urlunsplit

from . import client_entry, paths, package_automatic, prefix_lock
from .binary_catalog import load_release_catalogs, select_packages
from .desktop_apps import bind_installed_desktops
from .binary_release import _arch, _matches
from .client_config import load_config, require_exact_repository, validate_config
from .errors import SDKError
from .host_prefix import load_host_prefix
from .host_identity import native_cpu
from .jsonio import json_bytes, read_json, write_json
from .package_cache import PackageCache, check_space, directory_lock
from .package_install import PackageInstaller, install_mode, install_paths, target_sysroot
from .package_inventory import installed_roots
from .package_updates import reuse_compatible_dependencies
from .package_selection import _package_sets, _parse_root, _read_roots
from .release_delivery import MetadataCache, artifact_key, fetch_artifact, fetch_os_update, release_snapshot, _key
from .release_signing import ReleaseCrypto
from .release_s3 import HTTPStore, HTTPStatusError

DEFAULT_URL = 'https://emberbsd-pkg.oxteam.me'


LIBRARY_CATEGORIES = frozenset({
    'archivers', 'converters', 'databases', 'devel', 'fonts', 'lang',
    'print', 'security', 'textproc',
})


def package_role(root, pkgname):
    """Classify a signed package that has no verified desktop file.

    This is not a GUI-application test. ``library`` is a library category or a
    ``lib``/``py-`` name. Everything else stays ``package``, including curl.
    ``desktop`` is assigned only by an installed desktop file.
    """
    category = root.split('@', 1)[0].split('/', 1)[0]
    base = pkgname.rsplit('-', 1)[0]
    if category in LIBRARY_CATEGORIES or base.startswith(('lib', 'py-', 'py3')):
        return 'library'
    return 'package'


def catalog_index(release, catalogs, config, installer):
    """Read-only index of one verified release for the configured repositories."""
    artifacts = {item['id']: item for item in release['artifacts']}
    installed_by_repo = {}
    rows = []
    for catalog in catalogs:
        repository = catalog['repository']
        if repository not in config['repositories']:
            continue
        cfg = config['repositories'][repository]
        require_exact_repository(catalog, cfg)
        if repository not in installed_by_repo:
            installed_by_repo[repository] = installer.installed(cfg, recover=False)
        present = installed_by_repo[repository]
        for package in catalog['packages']:
            name = package['pkgname']
            base, version = name.rsplit('-', 1)
            artifact = artifacts[package['artifact']]
            siblings = sorted(item for item in present if '-' in item and item.rsplit('-', 1)[0] == base)
            if name in present:
                action = 'installed'
                installed_pkgname = name
            elif not siblings:
                action = 'available'
                installed_pkgname = None
            elif _replacement_is_upgrade(installer, name, present):
                action = 'upgrade'
                installed_pkgname = siblings[0]
            elif _installed_is_current(installer, name, present):
                action = 'installed-newer'
                installed_pkgname = siblings[0]
            else:
                action = 'version-uncompared'
                installed_pkgname = siblings[0]
            role = package_role(package['root'], name)
            rows.append(dict(
                repository=repository, root=package['root'], pkgname=name, base=base,
                version=version, role=role, catalog_role=role, action=action,
                installed_pkgname=installed_pkgname, size=artifact['size'],
                prefix=cfg.get('prefix')))
    rows.sort(key=lambda row: (row['repository'], row['root'], row['pkgname']))
    binding = bind_installed_desktops(rows, config['repositories'])
    counts = dict(total=len(rows), package=0, library=0, desktop=0, installed=0, upgrade=0,
                  available=0, installed_newer=0, version_uncompared=0)
    for row in rows:
        counts[row['role']] += 1
        key = row['action'].replace('-', '_')
        counts[key] = counts.get(key, 0) + 1
    counts['desktop'] = sum(len(row['desktops']) for row in rows)
    return dict(schema='emberbsd.catalog-index.v1', release_id=release['release_id'],
                desktop_metadata=False, desktop_binding=binding, counts=counts, packages=rows)


def _read_only_directories(config, state_dir, cache_dir, command):
    """Keep a read-only caller off the configuration's state and cache."""
    if state_dir is None and cache_dir is None:
        return config
    if command in ('install', 'update', 'auto-update', 'cache-clean'):
        raise SDKError('directory overrides are only for read-only commands')
    config = dict(config)
    for key, path in (('state_dir', state_dir), ('cache_dir', cache_dir)):
        if path is None:
            continue
        if not Path(path).is_absolute():
            raise SDKError(f'{key} override must be absolute')
        config[key] = str(Path(path))
    return config


def available_sets(catalogs, config):
    sets = {}
    for catalog in catalogs:
        if catalog['repository'] in config['repositories']:
            for name, roots in catalog['sets'].items():
                sets.setdefault(name, []).extend(roots)
    source = config.get('source')
    if source:
        for name, path in _package_sets(Path(source['ports_root'])).items():
            sets[name] = _read_roots(path)
    return {name: list(dict.fromkeys(roots)) for name, roots in sorted(sets.items())}


def installation_plan(release, catalogs, config, installer, cache, *, sets=(), roots=(), installed=None):
    catalogs = [c for c in catalogs if c['repository'] in config['repositories']]
    all_sets = available_sets(catalogs, config) if sets else {}
    requested = list(roots)
    for name in sets:
        if name not in all_sets:
            raise SDKError(f'unknown package set: {name}; configure Ports to select an unpublished set')
        if not all_sets[name]:
            # A withdrawal removes unavailable roots from published sets.
            raise SDKError(f'package set {name} has no published packages; configure Ports to build it')
        requested.extend(all_sets[name])
    requested = list(dict.fromkeys(_parse_root(r, 'selection') for r in requested))
    records, platforms = {}, {}
    # A mixed plan reuses this inventory across the binary and Ports selections.
    installed = {} if installed is None else installed
    artifacts = {a['id']: a for a in release['artifacts']}
    for catalog in catalogs:
        repository = catalog['repository']
        cfg = config['repositories'][repository]
        require_exact_repository(catalog, cfg)
        if repository not in installed:
            installed[repository] = installer.installed(cfg, recover=False)
        for package in catalog['packages']:
            artifact = artifacts[package['artifact']]
            if (artifact['host'] != cfg.get('host') or artifact['target'] != cfg.get('target')):
                raise SDKError(f'binary repository platform differs from configuration: {repository}')
            records[artifact['id']] = dict(package, repository=repository,
                                           conflicts=catalog.get('conflicts', {}).get(package['pkgname'], []))
            platforms.setdefault(package['root'], []).append(artifact['id'])
    missing = [root for root in requested if root not in platforms]
    for root in requested:
        role = 'host' if root.endswith('@native') else 'target'
        if not any(cfg.get(role) for cfg in config['repositories'].values()):
            raise SDKError(f'no {role} destination configured for {root}')
    selected = [r for r in requested if r in platforms]
    while True:
        packages, downloads, unpacked = _order_packages(release, catalogs, records, installed, cache, selected)
        # A split or renamed package conflicts with an installed one that pkg_add
        # cannot replace by itself. Its current successor joins the same selection.
        additions = _conflict_replacements(packages, records, installed, installer)
        if not additions:
            break
        selected = selected + additions
    return dict(release_id=release['release_id'], roots=requested, packages=packages,
                build_roots=missing, download_size=sum(downloads.values()), unpacked_size=unpacked)


def _order_packages(release, catalogs, records, installed, cache, roots):
    selection = select_packages(release, catalogs, roots=roots)
    by_id = {p['id']: p for p in selection['packages']}
    ordered, visited = [], set()
    def visit(identity):
        if identity in visited:
            return
        visited.add(identity)
        for dependency in by_id[identity]['depends']:
            visit(dependency)
        ordered.append(identity)
    for identity in sorted(by_id):
        visit(identity)
    packages, downloads, unpacked = [], {}, 0
    for identity in ordered:
        item, record = by_id[identity], records[identity]
        base = record['pkgname'].rsplit('-', 1)[0]
        replaces = sorted(name for name in installed[record['repository']]
                          if name.rsplit('-', 1)[0] == base and name != record['pkgname'])
        if record['pkgname'] in installed[record['repository']]:
            action = 'installed'
        else:
            action = 'cache' if cache.path(item).exists() else 'download'
            unpacked += item['unpacked_size']
            if action == 'download':
                downloads[item['sha256']] = item['size']
        packages.append(dict(record, artifact=item, action=action, replaces=replaces, removes=[]))
    return packages, downloads, unpacked


def _conflict_replacements(packages, records, installed, installer):
    """Resolve explicit CONFLICTS of planned packages against installed ones.

    pkg_add forgives a conflict only with the version it replaces. Any other
    installed match must leave before that pkg_add. It may leave only when
    this current carries a newer package of its PKGBASE; that successor is
    returned as an additional root and the planned package records the removal.
    Without pkg_tools (test installers) conflicts are left to pkg_add.
    """
    crypto = getattr(installer, 'crypto', None)
    if crypto is None:
        return []
    planned = {package['root'] for package in packages}
    additions = []
    for package in packages:
        if package['action'] == 'installed':
            continue
        names = installed[package['repository']]
        for pattern in package['conflicts']:
            for name in sorted(names):
                if name in package['replaces'] or not _matches(crypto, pattern, name):
                    continue
                base = name.rsplit('-', 1)[0]
                successors = [r for r in records.values() if r['repository'] == package['repository']
                              and r['pkgname'].rsplit('-', 1)[0] == base]
                if (len(successors) != 1 or successors[0]['pkgname'] == name or
                        not _replacement_is_upgrade(installer, successors[0]['pkgname'], {name})):
                    raise SDKError(f"{package['pkgname']} conflicts with installed {name}; "
                                   f'current has no newer {base} to replace it')
                root = successors[0]['root']
                if root not in planned and root not in additions:
                    additions.append(root)
                if name not in package['removes']:
                    package['removes'].append(name)
    return additions


def _source_config(config, roots):
    if not roots:
        return
    if any(install_mode(c) == 'native-stage' for c in config['repositories'].values()):
        raise SDKError('native stage installs signed binaries only; build and sign missing packages '
                       'with the explicit Ports stage configuration before installing them')
    if any(c.get('target') and not target_sysroot(c) for c in config['repositories'].values()):
        raise SDKError('live target package installation requires published binaries; build with Ports on the developer host')
    source = config.get('source')
    if not source:
        raise SDKError('binary package absent; configure Ports source (ports_root, pkgsrc, makeconf, state) '
                       'to build: ' + ', '.join(roots))
    for key in ('ports_root', 'pkgsrc', 'makeconf', 'state'):
        if not isinstance(source.get(key), str) or not Path(source[key]).is_absolute():
            raise SDKError(f'Ports source requires an absolute {key}')


def plan_source_selection(config, *, sets=(), roots=()):
    """Plan local Ports inputs without loading a signed release or installing.

    This deliberately does not use run_source: installation destinations and
    signed-binary-only modes are not conditions on a local dependency query.
    Ports still owns evaluation, state locking and dependency validation.
    """
    if not sets and not roots:
        print('Nothing selected; no download, install or build requested.')
        return 0
    from . import package_selection
    source = config.get('source')
    if not isinstance(source, dict):
        raise SDKError('source-plan requires a configured local Ports source')
    for key in ('ports_root', 'pkgsrc', 'makeconf', 'state'):
        if not isinstance(source.get(key), str) or not Path(source[key]).is_absolute():
            raise SDKError(f'Ports source requires an absolute {key}')
    native = load_host_prefix(config['host_prefix'], required_roles={'make', 'sh'})
    values = dict(BMAKE=native.tool('make'), MAKECONF=source['makeconf'],
                  PKGSRCDIR=source['pkgsrc'])
    arguments = ['--ports-root', source['ports_root'], 'plan',
                 '--host-prefix', config['host_prefix'], '--state', source['state']]
    for name in sets:
        arguments.extend(('--set', name))
    for root in roots:
        arguments.extend(('--package', root))
    # Never inherit a binary-install selection into this source-only plan.
    previous = {key: os.environ.get(key) for key in (*values, 'CROSS_BULK_BINARY_INSTALLED')}
    try:
        os.environ.update(values)
        os.environ.pop('CROSS_BULK_BINARY_INSTALLED', None)
        return package_selection.main(arguments)
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _source_environment(config):
    source = config['source']
    native = load_host_prefix(config['host_prefix'], required_roles={'make', 'sh'})
    base_url = urlsplit(config.get('url', DEFAULT_URL))
    if (base_url.scheme != 'https' or not base_url.hostname or base_url.username is not None or
            base_url.password is not None or base_url.query or base_url.fragment):
        raise SDKError('repository base must be an HTTPS URL without credentials, query or fragment')
    base_prefix = base_url.path.strip('/')
    url_prefix = config.get('url_prefix', '')
    if base_prefix:
        _key(base_prefix, 'current.p7m')
    if url_prefix:
        _key(url_prefix, 'current.p7m')
    release_prefix = '/'.join(part for part in (base_prefix, url_prefix) if part)
    if release_prefix:
        _key(release_prefix, 'current.p7m')
    release_url = urlunsplit((base_url.scheme, base_url.netloc,
                              '/' + release_prefix if release_prefix else '', '', ''))
    values = dict(BMAKE=native.tool('make'), MAKECONF=source['makeconf'], PKGSRCDIR=source['pkgsrc'],
                  CROSS_BULK_RELEASE_URL=release_url)
    return native, values


def _source_query(native, values, role, configs, recipe='pkgtools/pkg_install', extra=(), descriptors=()):
    args = [native.tool('make'), '-C', str(Path(values['PKGSRCDIR']) / recipe)]
    if role == 'host':
        args += ['USE_CROSS_COMPILE=no']
    variables = ('PREFIX', 'PKG_DBDIR', 'CROSS_DESTDIR', 'OPSYS', 'MACHINE_ARCH')
    result = subprocess.run(args + ['show-vars', 'VARNAMES=' + ' '.join(variables + extra)],
        env=dict(os.environ, **values, PATH=native.path, SHELL=native.tool('sh')),
        capture_output=True, text=True, timeout=120, pass_fds=descriptors)
    if result.returncode:
        raise SDKError('cannot query Ports installation destinations: ' + result.stderr[-2048:])
    fields = result.stdout.splitlines()
    if len(fields) != len(variables) + len(extra):
        raise SDKError('Ports returned invalid installation destinations')
    prefix, database, sysroot, opsys, arch = fields[:len(variables)]
    for cfg in configs:
        expected_os = cfg['host']['os'] if role == 'host' else 'NetBSD'
        if (prefix != cfg['prefix'] or database != cfg['pkgdb'] or opsys != expected_os or
                _arch(arch) != _arch(cfg[role]['arch']) or
                (role == 'target' and Path(sysroot).resolve() != Path(cfg['sysroot']).resolve())):
            raise SDKError('Ports platform/prefix/database differs from binary installation configuration')
    return fields[len(variables):]


def _record_selection(state, roots):
    selected = state / 'selection.json'
    old = read_json(selected)['roots'] if selected.exists() else []
    if not set(roots).issubset(old):
        write_json(selected, {'roots': sorted(set(old) | set(roots))}, exclusive=False)


def _if_missing_cache_path(state, config, roots, sets):
    """Return a scoped receipt path for an accepted if-missing selection."""
    scope = {'repositories': {name: {key: repo.get(key) for key in
        ('host', 'target', 'prefix', 'pkgdb', 'sysroot')} for name, repo in sorted(config['repositories'].items())}}
    request = {'roots': sorted(set(roots)), 'sets': sorted(set(sets)), 'scope': scope,
               'host_prefix': str(Path(config['host_prefix']).resolve()),
               'url': config.get('url', DEFAULT_URL), 'url_prefix': config.get('url_prefix', '')}
    key = hashlib.sha256(json_bytes(request)).hexdigest()
    return Path(state) / 'if-missing' / (key + '.json'), request


def _if_missing_receipt(state, config, roots, sets):
    path, request = _if_missing_cache_path(state, config, roots, sets)
    if not path.is_file() or path.is_symlink():
        return None
    try:
        receipt = read_json(path)
    except (SDKError, OSError, ValueError):
        return None
    if (not isinstance(receipt, dict) or receipt.get('request') != request or
            not isinstance(receipt.get('release_sha256'), str) or
            re.fullmatch(r'[0-9a-f]{64}', receipt['release_sha256']) is None):
        return None
    # MetadataCache keeps the accepted envelope until a different release
    # displaces it. A removed envelope requires a fresh signed selection.
    envelope = Path(config['cache_dir'], 'metadata', receipt['release_sha256'])
    if not envelope.is_file() or envelope.is_symlink():
        return None
    closure = receipt.get('closure')
    if (not isinstance(closure, list) or not closure or
            not all(isinstance(root, str) for root in closure) or len(set(closure)) != len(closure)):
        return None
    try:
        if not set(roots).issubset(closure) or any(_parse_root(root, 'receipt') != root for root in closure):
            return None
    except (SDKError, ValueError):
        return None
    return closure


def _save_if_missing_receipt(state, config, roots, sets, closure, release_sha256):
    path, request = _if_missing_cache_path(state, config, roots, sets)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, {'request': request, 'closure': sorted(set(closure)),
                      'release_sha256': release_sha256}, exclusive=False)


def _already_installed(config, native, roots, *, check_recipe=False):
    """Check explicit package paths under their database locks. Never trust a previous plan."""
    roles = {'host' if root.endswith('@native') else 'target' for root in roots}
    repos = [repo for repo in config['repositories'].values() if any(repo.get(role) for role in roles)]
    if len(repos) != len(roles) or any(not any(repo.get(role) for repo in repos) for role in roles):
        return False
    with ExitStack() as locks:
        if check_recipe:
            from .workspace import lock_source_query
            _source_config(config, roots)
            source = config['source']
            state = Path(source['state'])
            if not (state / 'packages').is_file() or (state / 'build.lock').exists():
                return False
            locks.enter_context(directory_lock(state / 'build.lock'))
            # Let the controller reconcile outstanding build receipts.
            for entry in ('failed', 'blocked', 'skipped'):
                path = state / entry
                if path.is_symlink() or (path.exists() and path.stat().st_size):
                    return False
        databases = sorted(install_paths(repo)[1] for repo in repos)
        if not all(database.is_dir() for database in databases):
            return False
        descriptors = locks.enter_context(prefix_lock.reading(databases))
        if any(package_automatic.needs_recovery(repo) or PackageInstaller.has_pending_hooks(repo) for repo in repos):
            return False
        found = installed_roots(native, repos, roots, names=check_recipe)
        if set(roots) != found.keys():
            return False
        if not check_recipe:
            return True
        # Only one unpublished root is eligible. A changed version, a split
        # package or a skipped recipe needs the ordinary Ports selection.
        root, = roots
        recipe = root.removesuffix('@native')
        native, values = _source_environment(config)
        descriptors += lock_source_query(source['pkgsrc'], source['ports_root'], locks)
        path, name, skip, fail = _source_query(native, values, next(iter(roles)), repos, recipe,
            ('PKGPATH', 'PKGNAME', 'PKG_SKIP_REASON', 'PKG_FAIL_REASON'), descriptors)
        return path == recipe and name == found[root] and not skip and not fail


def run_source(config, roots, command, *, binaries=(), saved_order=False, controller_ready=None):
    """Invoke the existing selector; Ports owns dependency solving and reuse."""
    if not roots:
        return
    _source_config(config, roots)
    from . import package_selection
    source = config['source']
    native, values = _source_environment(config)
    # Validate the producer's effective destinations before it can change them.
    for role in ('host', 'target'):
        configs = [c for c in config['repositories'].values() if c.get(role)]
        if not configs:
            continue
        _source_query(native, values, role, configs)
    previous = {key: os.environ.get(key) for key in values}
    try:
        os.environ.update(values)
        arguments = ['--ports-root', source['ports_root'], command, '--host-prefix', config['host_prefix'],
                     '--state', source['state']]
        for root in roots:
            arguments += ['--package', root]
        with tempfile.TemporaryDirectory(prefix='ember-binary-selection-') as directory:
            selected = Path(directory) / 'packages'
            selected.write_text(''.join(root + ' ' + name + '\n' for root, name in binaries))
            binary_variable = 'CROSS_BULK_BINARY_INSTALLED'
            old_binary = os.environ.get(binary_variable)
            os.environ[binary_variable] = str(selected)
            try:
                with redirect_stdout(sys.stderr):
                    if controller_ready is None:
                        from .source_wave import current_controller_ready
                        controller_ready = current_controller_ready()
                    status = package_selection.main(arguments, controller_stdout=sys.stderr,
                                                    saved_order=saved_order,
                                                    controller_ready=controller_ready)
            finally:
                if old_binary is None:
                    os.environ.pop(binary_variable, None)
                else:
                    os.environ[binary_variable] = old_binary
        if status:
            raise SDKError(f'Ports {command} failed ({status}); compatible objects and logs were retained')
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def build_missing(config, roots, binaries=()):
    if roots:
        run_source(config, roots, 'build', binaries=binaries)


def _required_source_inputs(roots, dependencies, supplied):
    """Follow Ports build edges only through nodes whose build is still required."""
    needed = set()
    todo = list(roots)
    while todo:
        root = todo.pop()
        if root in needed:
            continue
        needed.add(root)
        if root not in supplied:
            todo.extend(dependencies.get(root, ()))
    return needed


def _catalog_inputs(release, catalogs, config, names):
    """Check each signed runtime edge once, including shared and cyclic closures."""
    artifacts = {a['id']: a for a in release['artifacts']}
    records = {p['artifact']: p for c in catalogs if c['repository'] in config['repositories']
               for p in c['packages']}
    consumers = {}
    mismatched, outside = set(), set()
    pending = [key for key, item in records.items() if item['root'] in names]
    visited = set()
    while pending:
        identity = pending.pop()
        if identity in visited:
            continue
        visited.add(identity)
        root = records[identity]['root']
        if root not in names:
            outside.add(identity)
        elif names[root] != records[identity]['pkgname']:
            mismatched.add(identity)
        for dependency in artifacts[identity]['depends']:
            if dependency not in records:
                raise SDKError(f'authenticated catalog omits closure package {dependency}')
            consumers.setdefault(dependency, []).append(identity)
            pending.append(dependency)

    def exclude(blocked):
        pending = list(blocked)
        while pending:
            for consumer in consumers.get(pending.pop(), ()):
                if consumer not in blocked:
                    blocked.add(consumer)
                    pending.append(consumer)
        return {records[key]['root'] for key in blocked}

    conflicts = exclude(mismatched)
    # Explicit binary roots may have extra signed runtime packages. A package
    # substituted for a build dependency needs the full match in the Ports graph.
    available = {records[key]['root'] for key in visited} - conflicts - exclude(outside)
    return available, conflicts


def include_source_dependencies(plan, release, catalogs, config, installer, cache, *, installed=None):
    """Select published dependencies before handing the remaining graph to Ports."""
    if not plan['build_roots'] or not config.get('source'):
        return plan
    _source_config(config, plan['build_roots'])
    state = Path(config['source']['state'])
    run_source(config, sorted(plan['roots']), 'plan')
    names = _read_source_names(state / 'packages')
    graph = _read_source_graph(state)
    if graph is None or set(graph[0]) != names.keys() or not set(plan['roots']) <= names.keys():
        raise SDKError('update Ports: source graph does not prove every selected package identity')
    available, conflicts = _catalog_inputs(release, catalogs, config, names)
    build_roots = set(plan['build_roots']) | (conflicts & set(plan['roots']))
    binary_roots = [root for root in plan['roots'] if root not in build_roots]

    # Stop at an installed or published package. Its build tools are unnecessary
    # unless another source node needs them. Track host and target separately.
    inventories = {} if installed is None else installed
    by_base = {}
    for role in ('host', 'target'):
        for name in _installed_names(config, installer, role, inventories):
            by_base.setdefault((role, name.rsplit('-', 1)[0]), set()).add(name)
    current = set()
    for root, name in names.items():
        role = 'host' if root.endswith('@native') else 'target'
        siblings = by_base.get((role, name.rsplit('-', 1)[0]))
        if siblings and _installed_is_current(installer, name, siblings):
            current.add(root)
    needed = _required_source_inputs(build_roots, graph[1], current | available)
    candidates = (needed & available) - current - build_roots - set(binary_roots)
    if candidates or build_roots != set(plan['build_roots']):
        result = installation_plan(release, catalogs, config, installer, cache,
                                   roots=binary_roots + sorted(candidates), installed=inventories)
    else:
        result = plan
    result['roots'] = plan['roots']
    result['build_roots'] = sorted(build_roots)
    result['source_packages'] = names
    return result


class ArchiveUnavailable(SDKError):
    """An archive GET returned HTTP 403 or 404 for this verified release."""

    def __init__(self, release_digest, error):
        super().__init__(str(error))
        self.release_digest = release_digest


def _fetch_archives(items, cache, store, prefix):
    """One writer per SHA256 under the client's shared cache lock."""
    unique = {}
    for item in items:
        digest = item['sha256']
        if unique.setdefault(digest, item)['size'] != item['size']:
            raise SDKError(f'conflicting signed sizes for archive {digest}')

    def fetch(item):
        path = cache.fetch(store, _key(prefix, artifact_key(item, '')), item)
        return item['sha256'], path

    remaining = iter(unique.values())
    limit = 4
    active = set()
    paths = {}
    pool = ThreadPoolExecutor(max_workers=limit)
    try:
        while True:
            for item in islice(remaining, limit - len(active)):
                active.add(pool.submit(fetch, item))
            if not active:
                return paths
            done, active = wait(active, return_when=FIRST_COMPLETED)
            paths.update(future.result() for future in done)
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


def apply_plan(plan, config, installer, cache, store, *, source_locked=False, release_digest=None):
    if plan.get('sysroot', {}).get('action') == 'replace':
        from . import sysroot_update
        return sysroot_update.apply(plan, config, installer, cache, store, release_digest)
    _source_config(config, plan['build_roots'])
    pending = [p for p in plan['packages'] if p['action'] != 'installed']
    selected_repositories = {p['repository'] for p in plan['packages']}
    sysroot = plan.get('sysroot')
    new_sysroot = sysroot and sysroot['action'] != 'installed'
    keep = {p['artifact']['sha256'] for p in pending}
    if new_sysroot:
        keep.add(sysroot['artifact']['sha256'])
    cache.trim(config.get('cache_limit', 512 * 1024 * 1024), keep=keep)
    # Conservatively include download + unpacked space, without copying a prefix.
    check_space(cache.root, plan['download_size'] + plan['unpacked_size'])
    for repository in {p['repository'] for p in pending}:
        size = sum(p['artifact']['unpacked_size'] for p in pending if p['repository'] == repository)
        prefix, _ = install_paths(config['repositories'][repository])
        check_space(prefix, size)
    items = [package['artifact'] for package in pending]
    if new_sysroot:
        check_space(Path(sysroot['destination']).parent, sysroot['artifact']['unpacked_size'])
        items.append(sysroot['artifact'])
    try:
        paths = _fetch_archives(items, cache, store, config.get('url_prefix', ''))
    except HTTPStatusError as exc:
        if exc.status not in (403, 404):
            raise
        raise ArchiveUnavailable(release_digest, exc) from exc
    next_root = Path(sysroot['destination']).resolve() if new_sysroot else None
    archives = {}

    changing = {p['repository'] for p in pending}
    read_only = set()

    def lock_repositories(locks, repositories):
        for repository in repositories:
            cfg = config['repositories'][repository]
            _, database = install_paths(cfg)
            if isinstance(installer, PackageInstaller) and repository not in changing:
                # Inspect recovery state under a reader so a concurrent writer
                # cannot add deferred work after this check.
                locks.enter_context(prefix_lock.reading([database]))
                if not (package_automatic.needs_recovery(cfg) or installer.has_pending_hooks(cfg)):
                    read_only.add(repository)
                    continue
            locks.enter_context(prefix_lock.writing(database))

    def retain_installed(repositories):
        for repository in repositories:
            if repository in read_only:
                continue
            cfg = config['repositories'][repository]
            packages = [p for p in plan['packages'] if p['repository'] == repository]
            plan['compatible_reuse'].extend(reuse_compatible_dependencies(installer.crypto, cfg,
                packages, archives, installer.installed(cfg, recover=False), plan['roots']))

    with ExitStack() as locks:
        # Same whole-build lock as cross-bulk. A source-wave supervisor already
        # holds it across adoption, so this install must not take it again.
        if config.get('source') and (new_sysroot or selected_repositories) and not source_locked:
            locks.enter_context(directory_lock(Path(config['source']['state']) / 'build.lock'))
        # A pkgdb lock creates its parent. Only the new base has to be
        # published before its package database can be locked.
        fresh = sorted(repo for repo in selected_repositories
                       if next_root is not None and target_sysroot(config['repositories'][repo])
                       and Path(config['repositories'][repo]['sysroot']).resolve() == next_root)
        existing = sorted(selected_repositories.difference(fresh))
        lock_repositories(locks, existing)
        staged = None
        if new_sysroot:
            from . import sysroot_package
            archive = paths[sysroot['artifact']['sha256']]
            staged = locks.enter_context(sysroot_package.staged_install(archive, sysroot))
        overlays = {}
        for package in pending:
            repository = package['repository']
            cfg = config['repositories'][repository]
            if repository not in overlays and isinstance(installer, PackageInstaller):
                from . import package_runtime
                overlays[repository] = package_runtime.selected(cfg, staged if repository in fresh else None)
            item = package['artifact']
            path = paths[item['sha256']]
            if overlay := overlays.get(repository):
                installer.check(path, cfg, visit=overlay.visitor(package['pkgname']))
            else:
                installer.check(path, cfg)
            archives[item['id']] = path
        if isinstance(installer, PackageInstaller):
            plan['compatible_reuse'] = []
            retain_installed(existing)
            for repository, overlay in overlays.items():
                if overlay:
                    overlay.check([p for p in plan['packages'] if p['repository'] == repository])
        if new_sysroot:
            sysroot_package.publish_install(staged[0], sysroot)
        lock_repositories(locks, fresh)
        if isinstance(installer, PackageInstaller):
            retain_installed(fresh)
            pending = [p for p in plan['packages'] if p['action'] != 'installed']
            for repository in sorted(selected_repositories - read_only):
                cfg = config['repositories'][repository]
                package_automatic.recover(installer.crypto, cfg, installer.installed(cfg, recover=False))
        automatic_states = {}
        # Check every replacement before changing any package. pkg_add remains
        # the dependency and file owner; this path preserves installed consumers.
        for repository in sorted(selected_repositories):
            cfg = config['repositories'][repository]
            selected = [p for p in plan['packages'] if p['repository'] == repository]
            installer.check_updates(selected, archives, cfg)
            if isinstance(installer, PackageInstaller) and repository not in read_only:
                automatic_states[repository] = package_automatic.plan(cfg,
                    [p for p in selected if p['action'] != 'installed'], plan['roots'])
        removed = set()
        coordinated = {}  # coordinated package -> its dependents still to install
        try:
            for package in pending:
                cfg = config['repositories'][package['repository']]
                # Recheck paths after earlier packages have populated the prefix.
                from .package_install import inspect_install_paths
                if isinstance(installer, PackageInstaller):
                    archive = archives[package['artifact']['id']]
                    if overlay := overlays.get(package['repository']):
                        overlay.recheck(package, archive)
                    else:
                        inspect_install_paths(archive, cfg)
                    for name in package.get('removes', []):
                        _remove_conflicting(installer, cfg, package['repository'], name, pending,
                                            automatic_states[package['repository']], removed)
                    automatic = automatic_states[package['repository']][package['pkgname']]
                    package_automatic.prepare(cfg, package['pkgname'], automatic)
                    follow = {'dependents_follow': True} if package.get('coordinated') else {}
                    installer.install(archives[package['artifact']['id']], cfg, checked=True,
                                      configure=False, automatic=automatic == 'yes', **follow)
                    for waiting in coordinated.values():
                        waiting.discard(package['pkgname'])
                    if package.get('coordinated'):
                        coordinated[package['pkgname']] = set(package['coordinated'])
                    package_automatic.finish(installer.crypto, cfg, package['pkgname'])
                else:
                    installer.install(archives[package['artifact']['id']], cfg, checked=True, configure=False)
        except (SDKError, OSError) as exc:
            incomplete = sorted(name for name, waiting in coordinated.items() if waiting)
            if incomplete:
                raise SDKError(f"{exc}; coordinated update of {', '.join(incomplete)} is incomplete: "
                               'its dependents still have the old version; run the same install again') from exc
            raise
        finally:
            # Dependents of a removed package keep their files; the dependency
            # tree is rebuilt even when a later package of the batch failed.
            for repository in sorted({repository for repository, _ in removed}):
                installer.rebuild_tree(config['repositories'][repository])
        # Configure only after every selected payload has been installed and
        # relocated. Pending hooks are retried even when this selection reused
        # every exact installed package.
        for repository in sorted(selected_repositories - read_only):
            installer.configure(config['repositories'][repository])
    cache.trim(config.get('cache_limit', 512 * 1024 * 1024))


def _remove_conflicting(installer, cfg, repository, name, pending, automatic_states, removed):
    """Delete one installed package that the next pkg_add conflicts with.

    The plan proved a newer successor of its PKGBASE is in this batch. When
    that successor was installed first, pkg_add -U already replaced the old
    package and nothing remains to delete. Otherwise the successor's automatic
    state intent is recorded first: it was read from the old package, which is
    gone after this call.
    """
    if (repository, name) in removed or name not in installer.installed(cfg, recover=False):
        return
    for successor in pending:
        if successor['repository'] == repository and name in successor['replaces']:
            package_automatic.prepare(cfg, successor['pkgname'], automatic_states[successor['pkgname']])
    installer.remove(name, cfg)
    removed.add((repository, name))


def _read_source_graph(state):
    """Return one complete regular-file Ports graph or None when it is absent."""
    order_path, edges_path = state / 'order', state / 'edges'
    for path in (order_path, edges_path):
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode):
            raise SDKError(f'Ports graph is not a regular file: {path.name}')
    order = [line.strip() for line in _source_text(order_path).splitlines() if line.strip()]
    if len(order) != len(set(order)):
        raise SDKError('Ports graph order contains duplicate packages')
    deps = {root: [] for root in order}
    self_edges = set()
    for line in _source_text(edges_path).splitlines():
        parts = line.split()
        if len(parts) != 2 or parts[0] not in deps or parts[1] not in deps:
            raise SDKError('Ports dependency graph has an invalid edge')
        if parts[0] == parts[1]:
            self_edges.add(parts[0])
        else:
            deps[parts[1]].append(parts[0])
    if self_edges != set(order):
        raise SDKError('Ports dependency graph is incomplete')
    return order, deps


def _read_source_names(path):
    """Read package identities without following symlinks or accepting duplicates."""
    try:
        info = path.lstat()
    except FileNotFoundError as exc:
        raise SDKError('update Ports: source plan did not produce package identities') from exc
    if not stat.S_ISREG(info.st_mode):
        raise SDKError('update Ports: source package list is not a regular file')
    text = _source_text(path)
    names = {}
    for line in text.splitlines():
        fields = line.split()
        if len(fields) != 2:
            raise SDKError('update Ports: source plan returned invalid package identities')
        root = _parse_root(fields[0], 'Ports graph')
        if root in names:
            raise SDKError(f'update Ports: source graph repeats package identity for {root}')
        names[root] = fields[1]
    return names


def _source_text(path):
    stream, before = paths.open_regular(path)
    try:
        data = stream.read()
    finally:
        stream.close()
    paths.verify_stable(path, before)
    return data.decode('utf-8', 'strict')


def _installed_names(config, installer, role, inventories=None):
    names = set()
    if inventories is None:
        inventories = {}
    for repository, cfg in config['repositories'].items():
        cfg_role = 'host' if cfg.get('host') else 'target'
        if cfg_role != role:
            continue
        if repository not in inventories:
            inventories[repository] = installer.installed(cfg, recover=False)
        names.update(inventories[repository])
    return names


def _version_pattern(graph_name):
    base, version = graph_name.rsplit('-', 1)
    return base, base + '>=' + version


def _installed_is_current(installer, graph_name, installed):
    """True when this role's database already has the graph package or a newer one."""
    if graph_name in installed:
        return True
    crypto = getattr(installer, 'crypto', None)
    if crypto is None or '-' not in graph_name:
        return False
    base, pattern = _version_pattern(graph_name)
    return any(name.rsplit('-', 1)[0] == base and _matches(crypto, pattern, name) for name in installed)


def _unproven_target_replacement(installer, graph_name, installed):
    """True when a different installed target of this PKGBASE might not be older."""
    if '-' not in graph_name or graph_name in installed:
        return False
    base = graph_name.rsplit('-', 1)[0]
    siblings = [name for name in installed if name != graph_name and '-' in name and name.rsplit('-', 1)[0] == base]
    return bool(siblings) and not _replacement_is_upgrade(installer, graph_name, installed)


def _replacement_is_upgrade(installer, graph_name, installed):
    """True only when pkg_tools shows every installed sibling is older than the catalog package."""
    crypto = getattr(installer, 'crypto', None)
    if crypto is None or '-' not in graph_name:
        return False
    base, pattern = _version_pattern(graph_name)
    siblings = [name for name in installed if name.rsplit('-', 1)[0] == base and name != graph_name]
    return bool(siblings) and all(not _matches(crypto, pattern, name) for name in siblings)


def _receipt_roots(rows):
    return [row[0] for row in rows if row]


def _retain_current(config, installer, names, pending):
    """Drop a package the role's database already accepts at the graph version or newer.

    Ports replaces any installed target of the same PKGBASE, including a newer
    one. That replacement is a downgrade, so a current target never enters the
    schedule. A current native package is the same ``BASE>=version`` result
    Ports already treats as done.
    """
    inventories = {}
    for root in list(pending):
        name = names.get(root)
        if not name:
            continue
        role = 'host' if root.endswith('@native') else 'target'
        installed = _installed_names(config, installer, role, inventories)
        if _installed_is_current(installer, name, installed):
            pending.discard(root)
            continue
        # Ports replaces any target of the same PKGBASE. Scheduling that is a
        # downgrade unless pkg_tools has shown the installed package is older.
        if role == 'target' and _unproven_target_replacement(installer, name, installed):
            installed_names = ', '.join(sorted(
                sibling for sibling in installed if sibling.rsplit('-', 1)[0] == name.rsplit('-', 1)[0]))
            raise SDKError(
                f'{root} is installed as {installed_names}; refusing to replace it with {name} '
                'without proof it is older')


def _accept_built_wave(config, installer, names, ready, pending, receipts, *, install_roots=()):
    """Honor this wave's done, skipped and failed receipts.

    A done row is ``PKGPATH PKGNAME ...``. The PKGNAME has to be the graph
    package; a newer or older name in that row is not success. A native
    package Ports reused through ``pkg_info -e BASE>=version`` has no done
    row and is accepted from the host database. A matching done row can
    describe an archive alone. For a requested target, confirm the exact
    installed name in the target database as well.
    """
    skipped = set(_receipt_roots(receipts['skipped']))
    failed = set(_receipt_roots(receipts['failed'])) | set(_receipt_roots(receipts['blocked']))
    blocked = [root for root in ready if root in skipped or root in failed]
    if blocked:
        raise SDKError('Ports did not build ' + ', '.join(blocked))
    done = {}
    mismatched = []
    for row in receipts['done']:
        if not row or row[0] not in ready:
            continue
        pkgname = row[1] if len(row) > 1 else None
        expected = names.get(row[0])
        if pkgname != expected:
            mismatched.append(f'{row[0]} receipt {pkgname or "without a PKGNAME"} is not {expected or "the graph package"}')
        else:
            done[row[0]] = pkgname
    if mismatched:
        raise SDKError('Ports receipt does not match the graph: ' + '; '.join(mismatched))
    missing = []
    inventories = {}
    for root in ready:
        if root in done and (root.endswith('@native') or root not in install_roots):
            pending.discard(root)
            continue
        role = 'host' if root.endswith('@native') else 'target'
        installed = _installed_names(config, installer, role, inventories)
        name = names.get(root)
        if role == 'host' and name and _installed_is_current(installer, name, installed):
            pending.discard(root)
            continue
        if role == 'target' and name and name in installed:
            pending.discard(root)
            continue
        missing.append(f'{root} ({name or "unknown"})')
    if missing:
        raise SDKError('Ports build finished without installing ' + ', '.join(missing))


def _install_source_graph(plan, config, installer, binaries):
    """Hand the full remaining graph to Ports once and verify its receipts."""
    source = config.get('source')
    names = plan.get('source_packages')
    if not names or not source:
        return None
    state = Path(source['state'])
    from .source_wave import SourceWaveLock, drop_resolved_receipts
    # Keep the graph snapshot stable while the private controller builds it.
    session = SourceWaveLock(state)
    try:
        graph = _read_source_graph(state)
        if graph is None:
            return None
        order, deps = graph
        current_names = _read_source_names(state / 'packages')
        if (current_names != names or set(order) != names.keys() or
                any(root not in order for root in plan['build_roots'])):
            return None
        handled = {package['root'] for package in plan['packages']}
        nodes = set(order)
        pending = (nodes - handled) & _required_source_inputs(plan['build_roots'], deps, handled)
        scheduled = set(pending)
        _retain_current(config, installer, names, pending)
        retained = scheduled - pending
        resolved = [(root, name) for root, name in binaries if names.get(root) == name]
        resolved.extend((root, names[root]) for root in retained)
        if resolved:
            drop_resolved_receipts(state, resolved, planned=names)
        if retained:
            pending.intersection_update(_required_source_inputs(plan['build_roots'], deps, nodes - pending))
        if not pending:
            print('Source selection: all requested packages are installed. No build needed.', file=sys.stderr)
            return []
        roots = [root for root in order if root in pending]
        receipts = session.build(config, roots, binaries, planned=names)
        _accept_built_wave(config, installer, names, roots, pending, receipts,
                           install_roots=set(plan['build_roots']))
        return []
    finally:
        session.close()


def install_selection(plan, config, installer, cache, store, *, accepted_release=None):
    sysroot = plan.get('sysroot')
    bind_compiler = sysroot and sysroot['action'] != 'replace'
    if bind_compiler:
        from . import sysroot_package
        # Check alias ownership and access before installing the base or any package.
        with sysroot_package.compiler_binding_change(config, sysroot):
            pass
    with directory_lock(cache.root / '.lock'):
        apply_plan(plan, config, installer, cache, store, release_digest=accepted_release)
    # Compilation may be long; it must not monopolize another target's downloads.
    binaries = [(package['root'], package['pkgname']) for package in plan['packages'] if package.get('pkgname')]
    reused = list(plan.get('compatible_reuse') or [])
    extra = _install_source_graph(plan, config, installer, binaries) if plan['build_roots'] else None
    if extra is None:
        build_missing(config, plan['build_roots'], binaries)
    else:
        reused.extend(extra)
    if bind_compiler:
        sysroot_package.bind_compiler(config, sysroot)
    return reused


def _install_config(config, target):
    """Select the host tools and only the package destinations for this sysroot."""
    if target is None:
        return config
    from .targets import target_definition
    triplet = target_definition(target)['triplet']
    return dict(config, repositories={
        name: repo for name, repo in config['repositories'].items()
        if repo.get('host') or repo['target']['triplet'] == triplet})


def include_sysroot(plan, release, config, cache, target):
    if target is None:
        return plan
    from . import sysroot_package
    selected = sysroot_package.selection(release, config, cache, target)
    plan = dict(plan, sysroot=selected)
    if selected['action'] != 'installed':
        plan['unpacked_size'] += selected['artifact']['unpacked_size']
        if selected['action'] == 'download':
            plan['download_size'] += selected['artifact']['size']
    return plan


BUILD_REQUIRED = {'os_source', 'host_bfd_config'}
BUILD_OPTIONAL = {'work', 'sets_work', 'distfiles', 'sources', 'kernel_configs', 'pkgsrc_export_root', 'host_sysroot'}


def build_options(config, target=None):
    """Return the checked build section of CONFIG with the Ports and SDK checkouts."""
    build, source = config.get('build'), config.get('source')
    if not isinstance(build, dict) or not BUILD_REQUIRED <= set(build) <= BUILD_REQUIRED | BUILD_OPTIONAL:
        raise SDKError('the build section needs os_source and host_bfd_config, '
                       'and accepts work, sets_work, distfiles, sources, kernel_configs, host_sysroot and pkgsrc_export_root')
    if not isinstance(source, dict) or not isinstance(source.get('ports_root'), str):
        raise SDKError('builds need the Ports checkout in source.ports_root')
    sources = build.get('sources', {})
    if not isinstance(sources, dict):
        raise SDKError('build.sources maps EMBER_*_SOURCE to prepared trees')
    kernel_configs = build.get('kernel_configs', [])
    if not isinstance(kernel_configs, list):
        raise SDKError('build.kernel_configs lists directories of kernel configurations')
    # Share the export and distfiles. Keep profile objects separate by target.
    # source.pkgsrc selects an existing stage from the package workflow.
    source_pkgsrc = source.get('pkgsrc')
    if source_pkgsrc is not None and (not isinstance(source_pkgsrc, str) or not Path(source_pkgsrc).is_absolute()):
        raise SDKError('source.pkgsrc must be an absolute shared export path')
    from . import workspace
    export_root = workspace.pkgsrc_export_root(config['host_prefix'],
        configured=build.get('pkgsrc_export_root'), source_pkgsrc=source_pkgsrc)
    work = build.get('work')
    distfiles = build.get('distfiles')
    cache_root = Path(workspace.cache_root(config['host_prefix'], fallback=Path.home() / '.cache/emberbsd'))
    sets_work = str(cache_root / 'profile-work' / (target or 'unselected') / 'profile-build')
    if work is None:
        work = sets_work
    # Keep existing objects at their original paths when a developer
    # designates a pre-existing workspace for shared sets builds.
    sets_work = build.get('sets_work', sets_work)
    if distfiles is None:
        distfiles = str(cache_root / 'distfiles')
    paths = [(key, value) for key, value in build.items() if key not in ('sources', 'kernel_configs')]
    paths.extend((('work', work), ('distfiles', distfiles), ('pkgsrc_export_root', export_root)))
    paths += [('ports_root', source['ports_root'])] + [(f'sources.{key}', value) for key, value in sources.items()]
    paths += [('kernel_configs entry', value) for value in kernel_configs]
    for key, value in paths:
        if not isinstance(value, str) or not Path(value).is_absolute():
            raise SDKError(f'build needs an absolute {key}')
    if 'host_sysroot' in build:
        from .build_profile import host_sysroot_flags
        root = os.path.realpath(build['host_sysroot'])
        host_sysroot_flags(root)
        build = dict(build, host_sysroot=root)
    return dict(build, work=work, sets_work=sets_work, distfiles=distfiles, pkgsrc_export_root=export_root,
                ports_root=source['ports_root'], source_pkgsrc=source_pkgsrc, selected_sources=dict(sources),
                sdk_root=str(Path(__file__).resolve().parents[2]), host_prefix=config['host_prefix'])


def make_profile_plan(config, profile_path):
    from . import build_profile
    profile = build_profile.load_profile(profile_path)
    options = build_options(config, profile['platform']['target'])
    return options, _profile_plan(config, profile, options)


def _profile_plan(config, profile, options):
    from . import build_profile
    return build_profile.make_plan(
        profile, os_root=options['os_source'],
        ports_root=options['ports_root'], sdk_root=options['sdk_root'], host_prefix=options['host_prefix'],
        host_bfd_config=options['host_bfd_config'], host_sysroot=options.get('host_sysroot'),
        state=options['work'], sets_state=options['sets_work'],
        cache=os.path.join(config['cache_dir'], 'plan'), selected_sources=options['selected_sources'],
        kernel_configs=options.get('kernel_configs', ()))


def plan_profile(config, profile_path):
    """Print the build plan of a profile. Build, download and install nothing."""
    from . import build_profile
    _, plan = make_profile_plan(config, profile_path)
    sys.stdout.buffer.write(json_bytes(plan))
    print('Plan: ' + build_profile.summary(plan), file=sys.stderr)
    return 0


def build_profile_command(config, config_path, profile_path, *, explain=False):
    """Plan the profile, then let Ninja run the nodes that are not ready."""
    from . import build_profile
    from .cpu_capacity import resolve_jobs
    if config_path is None:
        raise SDKError('profile-build needs an explicit --config for its Ninja edges')
    profile = build_profile.load_profile(profile_path)
    options = build_options(config, profile['platform']['target'])
    # Keep the selected sets and their kernel inputs stable through Ninja.
    # Plan after taking the lock so a concurrent result is immediately usable.
    with ExitStack() as stack:
        if profile['os']['sets']:
            from . import process
            directory = Path(options['sets_work'])
            directory.mkdir(parents=True, exist_ok=True)
            started = time.monotonic()
            stack.enter_context(process.ContextLocks([str(directory.resolve())], str(directory), wait=True))
            elapsed = time.monotonic() - started
            if elapsed >= 0.1:
                print(f'Waited {elapsed:.2f}s for the sets workspace.', file=sys.stderr)
        return _build_profile(config, config_path, profile, options, resolve_jobs(), explain)


def _build_profile(config, config_path, profile, options, jobs, explain):
    from . import build_profile, profile_build
    start = time.monotonic()
    plan = _profile_plan(config, profile, options)
    print(f'Plan: {build_profile.summary(plan)} ({time.monotonic() - start:.2f}s)', file=sys.stderr)
    command = [sys.executable, '-B', str(Path(__file__).resolve().parents[2] / 'scripts/packages.py'),
               '--config', str(Path(config_path).resolve()), 'profile-node', '--target',
               plan['profile']['platform']['target']]
    # The OS stages run the tools of the host prefix: keep it unchanged meanwhile.
    with prefix_lock.reading([os.path.join(config['host_prefix'], 'pkgdb')]) as readers:
        return profile_build.build(plan, work=options['work'], command=command,
                                   ninja=os.path.join(config['host_prefix'], 'bin/ninja'),
                                   jobs=jobs, explain=explain, pass_fds=readers,
                                   sets_work=options['sets_work'] if profile['os']['sets'] else None)


def run_profile_node(config, node, key, target):
    from . import profile_build
    from .cpu_capacity import resolve_jobs
    from .targets import BUILD_TARGETS, target_definition
    target_definition(target, BUILD_TARGETS)
    options = build_options(config, target)
    work = Path(options['work']).resolve()
    if work != Path.cwd():
        raise SDKError('profile-node must run in the configured Ninja build directory')
    start = time.monotonic()
    try:
        return profile_build.run_node(str(work), node, key, dict(options, jobs=resolve_jobs()))
    finally:
        print(f'{node}: {time.monotonic() - start:.2f}s', file=sys.stderr)


def execute(args, *, default_config=None):
    """Execute a parsed component, profile or download command."""
    try:
        if args.dry_run and args.command != 'cache-clean':
            raise SDKError('--dry-run requires cache-clean')
        if args.if_missing and (args.command != 'install' or not (args.roots or args.sets) or args.target is not None):
            raise SDKError('--if-missing requires install with --package and/or --set selections, without --target')
        os_fetch = args.command == 'fetch-os-update'
        fetching = os_fetch or args.command == 'fetch-artifact'
        if fetching:
            if args.sets or args.roots or args.target is not None or args.state_dir or args.cache_dir:
                raise SDKError(f'{args.command} takes only its artifact selection and --output')
            if args.output is None:
                raise SDKError(f'{args.command} requires --output')
            if os_fetch and (args.os_profile is None or args.after is None or args.artifact is not None):
                raise SDKError('fetch-os-update requires --os-profile and --after')
            if not os_fetch and not args.artifact:
                raise SDKError('fetch-artifact requires --artifact and --output')
        elif args.artifact is not None or args.output is not None:
            raise SDKError('--artifact and --output require an artifact download command')
        if not os_fetch and (args.os_profile is not None or args.after is not None):
            raise SDKError('--os-profile and --after require fetch-os-update')
        if args.installed and args.command != 'plan':
            raise SDKError('--installed requires plan')
        updating = args.command in ('update', 'auto-update') or args.installed
        if updating and args.sets:
            raise SDKError('package updates accept only installed --package roots; use install to add sets')
        if args.command == 'auto-update' and args.target:
            raise SDKError('use update --target for an explicit target sysroot update')
        if args.command == 'installed' and (args.sets or args.roots or args.target):
            raise SDKError('installed lists all configured package databases without a selection')
        if args.interval is not None and args.command != 'auto-update':
            raise SDKError('--interval requires auto-update')
        if args.command == 'auto-update':
            from .package_auto_update import watch_updates
            arguments = ['update']
            if args.config is not None:
                arguments = ['--config', str(args.config), *arguments]
            for root in args.roots:
                arguments.extend(('--package', root))
            return watch_updates(lambda: client_entry.main(arguments, default_config=default_config),
                                 3600 if args.interval is None else args.interval)
        profiled = args.command in ('profile-plan', 'profile-build')
        if (args.profile is not None) != profiled:
            raise SDKError(f'{args.command} does not accept --profile' if not profiled
                           else f'{args.command} requires --profile')
        if (args.explain and args.command != 'profile-build') or \
                ((args.node is not None or args.key is not None) != (args.command == 'profile-node')) or \
                (args.command == 'profile-node' and not (args.node and args.key and args.target)):
            raise SDKError('--explain belongs to profile-build; --node and --key to profile-node')
        config = load_config(args.config) if args.config else validate_config(default_config)
        if profiled or args.command == 'profile-node':
            if args.sets or args.roots or (profiled and args.target) or args.installed or args.state_dir or args.cache_dir:
                raise SDKError(f'{args.command} takes its selection from --profile')
            if args.command == 'profile-plan':
                return plan_profile(config, args.profile)
            if args.command == 'profile-build':
                return build_profile_command(config, args.config, args.profile, explain=args.explain)
            return run_profile_node(config, args.node, args.key, args.target)
        if args.command == 'source-plan':
            if args.target or args.state_dir or args.cache_dir:
                raise SDKError('source-plan uses configured source.state and target; no binary state/cache/sysroot options')
            return plan_source_selection(config, sets=args.sets, roots=args.roots)
        config = _read_only_directories(config, args.state_dir, args.cache_dir, args.command)
        if args.dry_run:
            root = Path(config['cache_dir'])
            archives = sum(row[2] for row in PackageCache.entries(root))
            metadata = sum(path.stat().st_size for path in MetadataCache(root / 'metadata').obsolete(())
                           if path.is_file())
            print(f'Cache {root}: {archives} archive and partial bytes, {metadata} metadata bytes. '
                  'Installed files and build objects stay in place.')
            return 0
        with ExitStack() as temporary:
            if not fetching:
                state = Path(config['state_dir'])
                state.mkdir(parents=True, exist_ok=True)
                cache = PackageCache(config['cache_dir'])
                temporary.enter_context(directory_lock(state / 'client.lock'))
            if args.command == 'cache-clean':
                with directory_lock(cache.root / '.lock'):
                    MetadataCache(cache.root / 'metadata').keep(())
                    print(f'Removed {cache.trim(0)} cached bytes; installed packages are unchanged.')
                return 0
            if args.command in ('plan', 'install') and not updating and not args.sets and not args.roots and not args.target:
                print('Nothing selected; no download, install or build requested.')
                return 0
            if args.if_missing:
                roots = [_parse_root(root, 'selection') for root in args.roots]
                closure = _if_missing_receipt(state, config, roots, args.sets) if args.sets else roots
                if closure:
                    native = load_host_prefix(config['host_prefix'], required_roles=('pkg_info',))
                    if _already_installed(config, native, closure):
                        _record_selection(state, roots)
                        print('All selected packages are installed. Skipped release and Ports checks.')
                        return 0
            roles = ('pkg_info',) if args.command == 'installed' else ('openssl', 'pkg_info', 'pkg_admin', 'pkg_add', 'pkg_delete')
            if fetching:
                roles = ('openssl',)
            crypto = ReleaseCrypto(load_host_prefix(config['host_prefix'], required_roles=roles))
            trust = Path(config.get('trust_root', Path(__file__).resolve().parents[2] / 'trust/emberbsd-release-root.pem'))
            if args.command == 'installed':
                from .package_state import installed_state
                installer = PackageInstaller(crypto, trust)
                sys.stdout.buffer.write(json_bytes(installed_state(config, installer)))
                return 0
            if 'trust_root' not in config and not trust.is_file():
                trust = temporary.enter_context(resources.as_file(
                    resources.files('emberbsd_sdk').joinpath('emberbsd-release-root.pem')))
            installer = PackageInstaller(crypto, trust)
            store = temporary.enter_context(HTTPStore(config.get('url', DEFAULT_URL),
                                                      ca_file=config.get('https_ca'), proxy_url=config.get('https_proxy')))
            if os_fetch:
                targets = [repo['target'] for repo in config['repositories'].values()
                           if repo.get('target') and install_mode(repo) == 'native']
                if len(targets) != 1:
                    raise SDKError('fetch-os-update requires exactly one native target repository')
                descriptor, staged = fetch_os_update(crypto, store, trust, args.output, args.os_profile,
                                                     args.after, targets[0], prefix=config.get('url_prefix', ''))
                sys.stdout.buffer.write(json_bytes(descriptor))
                return 0 if staged else 3
            if fetching:
                artifact = fetch_artifact(crypto, store, trust, args.output, args.artifact,
                                          prefix=config.get('url_prefix', ''))
                sys.stdout.buffer.write(json_bytes(artifact))
                return 0
            archive_error = None
            # Signed release and index bytes are immutable per digest; only the
            # channel pointer is read from the network when nothing changed.
            metadata = MetadataCache(cache.root / 'metadata')
            # A configured platform can have source recipes before its first publication.
            if args.command in ('plan', 'install') and not updating:
                config = _install_config(config, args.target)
            select_repositories = tuple(config['repositories'])
            if args.config is None and args.target and not any(
                    repo.get('target') for repo in config['repositories'].values()):
                from .sysroot_package import bootstrap_repositories
                bootstrap = config

                def select_repositories(release):
                    nonlocal config
                    selected = bootstrap_repositories(release, bootstrap, args.target)
                    config = dict(bootstrap, repositories=selected)
                    return selected

            for attempt in range(2):
                with release_snapshot(crypto, store, trust, state, prefix=config.get('url_prefix', ''),
                                      cache=metadata, repositories=select_repositories,
                                      require_all=False) as (release, snapshot):
                    repositories = tuple(config['repositories'])
                    identity = hashlib.sha256((snapshot / 'release.p7m').read_bytes()).hexdigest()
                    if archive_error is not None and archive_error.release_digest == identity:
                        raise archive_error
                    catalogs = load_release_catalogs(release, snapshot, repositories, require_all=False)
                    if args.command == 'catalog':
                        sys.stdout.buffer.write(json_bytes(catalog_index(
                            release, catalogs, config, installer)))
                        return 0
                    if args.command in ('list', 'show'):
                        sets = available_sets(catalogs, config)
                        if args.command == 'show':
                            if set(args.sets) - sets.keys():
                                raise SDKError('unknown package set')
                            sets = {k: v for k, v in sets.items() if not args.sets or k in args.sets}
                        sys.stdout.buffer.write(json_bytes(sets))
                        return 0
                    if updating:
                        from .package_state import update_plan
                        if args.target:
                            from . import sysroot_update
                            plan = sysroot_update.plan_update(release, catalogs, config, installer, cache,
                                                             args.target, args.roots)
                        else:
                            plan = update_plan(release, catalogs, config, installer, cache, roots=args.roots)
                    else:
                        inventories = {}
                        plan = installation_plan(release, catalogs, config, installer, cache,
                                                 sets=args.sets, roots=args.roots, installed=inventories)
                        if (args.command == 'install' and not args.if_missing and not args.sets and args.target is None and
                                len(plan['roots']) == 1 and plan['build_roots'] == plan['roots'] and
                                config.get('source') and
                                _already_installed(config, crypto.prefix, plan['roots'], check_recipe=True)):
                            _record_selection(state, plan['roots'])
                            print('The installed package matches the Ports recipe. No build needed.')
                            return 0
                        plan = include_source_dependencies(plan, release, catalogs, config, installer, cache,
                                                           installed=inventories)
                        plan = include_sysroot(plan, release, config, cache, args.target)
                    if args.command == 'plan':
                        sys.stdout.buffer.write(json_bytes(plan))
                        return 0
                    print(f"Install: reuse {sum(p['action'] == 'installed' for p in plan['packages'])}; "
                          f"add {sum(p['action'] != 'installed' and not p['replaces'] for p in plan['packages'])}; "
                          f"replace candidates {sum(bool(p['replaces']) for p in plan['packages'])}; "
                          f"cached {sum(p['action'] == 'cache' for p in plan['packages'])}; "
                          f"{int(bool(plan.get('sysroot')) and plan['sysroot']['action'] != 'installed')} sysroots; "
                          f"download {plan['download_size']} bytes; unpack {plan['unpacked_size']} bytes; "
                          f"check {len(plan['build_roots'])} source roots", file=sys.stderr)
                    for package in plan.get('retained', []):
                        print(f"Retain {package['repository']}/{package['pkgname']}: {package['reason']}", file=sys.stderr)
                    try:
                        compatible_reuse = install_selection(
                            plan, config, installer, cache, store, accepted_release=identity)
                    except ArchiveUnavailable as exc:
                        if attempt:
                            raise
                        archive_error = exc
                        continue
                    for package in compatible_reuse:
                        print(f"Reuse compatible installed {package['pkgname']} for "
                              f"{package['root']} (catalog candidate {package['catalog_candidate']})",
                              file=sys.stderr)
                    if not updating:
                        _record_selection(state, plan['roots'])
                        if args.sets and not plan['build_roots']:
                            closure = [package['root'] for package in plan['packages']]
                            if closure:
                                _save_if_missing_receipt(state, config, args.roots, args.sets, closure, identity)
                    print('Selected components installed; package databases own installed versions.')
                    return 0
    except (SDKError, OSError, ValueError, KeyError, tarfile.TarError, subprocess.TimeoutExpired) as exc:
        print(f'sdk-client: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(client_entry.main())
