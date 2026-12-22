# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Explicit maintainer publication using existing Ports and release mechanisms."""

from copy import deepcopy
from functools import cache, partial
from graphlib import TopologicalSorter
import hashlib
from pathlib import Path
import re
import shutil
import tempfile
import time

from .binary_catalog import node_root, parse_catalog, runtime_projection
from .binary_release import (compose, inspect_package, load_catalogs, _crypto_host_prefix,
                             _publication_prefixes, _repository_abi, _runtime_files, _signed_runtime,
                             _snapshot, _sysroot_input,
                             _matches, _newer_than, _source_reuse_key, _statistics)
from .errors import SDKError
from .jsonio import json_bytes, read_json, write_json
from .package_cache import directory_lock
from .package_reuse import restore_key
from .package_selection import _parse_root
from .package_withdrawals import parse_withdrawals
from .paths import entry, open_regular, real_directory, stable_identity
from .release_abi import reference_roots
from .release_catalog import MAX_ENVELOPE, parse_channel, parse_release
from .release_delivery import (MetadataCache, _key, fetch_release, package_object_directory,
                               publish_release, release_snapshot)
from .release_signing import read_bytes
from .source_wave import live_receipt_directory


def _receipt_files(receipt):
    if receipt == 'done':
        return ('packages', 'done', 'failed', 'blocked', 'skipped')
    if receipt == 'packaged':
        return ('packages', 'packaged', 'package-failed')
    raise SDKError('unknown Ports archive receipt: ' + str(receipt))


def _state_packages(state, name, role, selected=()):
    result = {}
    path = state / name
    if name == 'packaged' and not path.exists() and (state / 'package-failed').is_file():
        return {}
    for line in path.read_text(encoding='utf-8').splitlines():
        fields = line.split()
        if not fields:
            continue
        root = fields[0]
        # Cross-bulk STATE can contain successful results for both roles.
        # Ignore the other role before interpreting its row payload.
        if root.endswith('@native') != (role == 'host') or (selected and root not in selected):
            continue
        if ((name == 'packages' and len(fields) != 2) or
                (name == 'done' and len(fields) not in (2, 3)) or
                (name == 'packaged' and len(fields) != 3)):
            raise SDKError('invalid Ports state row: ' + name)
        root, pkgname = fields[:2]
        _parse_root(root, 'Ports state')
        if (name == 'packages' and root in result) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._+\-]*-[0-9][A-Za-z0-9._+]*', pkgname):
            raise SDKError('invalid or duplicate package in Ports state: ' + root)
        local_install = name == 'done' and role == 'host' and fields[2:] == ['native']
        if len(fields) == 3 and not local_install:
            if not re.fullmatch('[0-9a-f]{64}', fields[2]):
                raise SDKError('invalid successful package SHA256: ' + root)
        if name == 'done' and len(fields) == 2:
            # A successful install row without an archive checksum is not
            # publishable and supersedes any older archived result.
            result[root] = [pkgname, None]
        else:
            # The latest result can also be an installed-only native tool.
            result[root] = fields[1:]
    return result


def _archive_conflicts(planned, published, occupied, withdrawn):
    def version(name):
        match = re.fullmatch(r'(.+?)nb([0-9]+)', name)
        return (match[1], int(match[2])) if match else (name, 0)

    owners = {name: root for root, name in published.items()}
    reserved = occupied | withdrawn | owners.keys()
    latest = {}
    for name in reserved | set(planned.values()):
        base, revision = version(name)
        latest[base] = max(revision, latest.get(base, 0))
    conflicts = []
    for root, name in sorted(planned.items()):
        if published.get(root) == name or name not in reserved:
            continue
        base, _ = version(name)
        latest[base] += 1
        conflict = dict(root=root, pkgname=name, occupied=name in occupied,
                        withdrawn=name in withdrawn, next_revision=latest[base])
        if name in owners:
            conflict['published_root'] = owners[name]
        conflicts.append(conflict)
    return conflicts


def check_package_names(crypto, store, public, repository, state, trust, *, prefix='', history=()):
    """Check one Ports order against signed metadata and immutable object names."""
    with release_snapshot(crypto, public, trust, tempfile.gettempdir(), prefix=prefix,
                          repositories=[repository]) as (release, snapshot):
        artifacts = {item['path']: item for item in release['artifacts']}
        index = artifacts.get(repository + '/catalog.json')
        if not index or index['kind'] != 'package-index':
            raise SDKError('release has no package catalog for ' + repository)
        catalog = parse_catalog(read_bytes(snapshot / index['path']), release, index)
        if catalog['repository'] != repository:
            raise SDKError('catalog repository differs from its signed path')
        role = 'host' if index['host'] else 'target'
        planned = {root: name for root, (name,) in _state_packages(Path(state), 'packages', role).items()}
        if len(set(planned.values())) != len(planned):
            raise SDKError('multiple planned roots have the same package name')
        published = {row['root']: row['pkgname'] for row in catalog['packages']}
        withdrawal = artifacts.get(repository + '/withdrawals.json')
        pairs = parse_withdrawals(read_bytes(snapshot / withdrawal['path'])) if withdrawal else set()
        if pairs:
            selected = {row['artifact'] for row in catalog['packages']}
            if any(item['id'] in selected and (item['id'], item['sha256']) in pairs
                   for item in release['artifacts']):
                raise SDKError('signed catalog selects a withdrawn package')
        reusable = sum(published.get(root) == name for root, name in planned.items())
        result = dict(release_id=release['release_id'], repository=repository, planned=len(planned),
                      reusable=reusable, conflicts=[])
        if reusable == len(planned):
            return result
        platform_directory = package_object_directory(index)
        directory = _key(prefix, platform_directory) + '/'
        occupied = {key[len(directory):-4] for key in store.list_keys(directory)
                    if key.endswith('.tgz') and '/' not in key[len(directory):]}
        withdrawn = set()

        def record_names(entries):
            for item in entries:
                if (item['kind'] == role + '-package' and item['path'].startswith(repository + '/')
                        and (item['id'], item['sha256']) in pairs
                        and package_object_directory(item) == platform_directory):
                    withdrawn.add(Path(item['path']).name.removesuffix('.tgz'))

        if pairs:
            record_names(release['artifacts'])
            for path in history:
                previous = parse_release(crypto.verify_cms(read_bytes(path), trust))
                record_names(previous['artifacts'])
        result['conflicts'] = _archive_conflicts(planned, published, occupied, withdrawn)
        return result


def packages_from_state(spec, state, packages, *, selected_roots=(), allow_empty=False, graph=None, receipt='done'):
    """Map successful Ports results to an existing producer graph, without solving."""
    spec = deepcopy(spec)
    if len(spec['repositories']) != 1:
        raise SDKError('--state requires exactly one selected repository in the package-build input')
    repo = spec['repositories'][0]
    role = 'host' if repo['host'] is not None else 'target'
    selected = {_parse_root(root, '--state-root') for root in selected_roots}
    if any(root.endswith('@native') != (role == 'host') for root in selected):
        raise SDKError('selected state root has a different repository role')
    if graph is None:
        graph = read_json(repo['graph'])
    by_root = {}
    for node in graph['nodes']:
        if node['id'].startswith(role + ':'):
            by_root.setdefault(node_root(node['id']), []).append(node)
    state, packages = Path(state), Path(packages).absolute()
    plan_file, archive_file, *failure_files = _receipt_files(receipt)
    planned = _state_packages(state, plan_file, role, selected)
    completed = _state_packages(state, archive_file, role, selected)
    excluded = set()
    for name in failure_files:
        path = state / name
        if path.exists():
            excluded.update(line.split()[0] for line in path.read_text(encoding='utf-8').splitlines() if line.split())
    paths, checksums, roots = {}, {}, []
    for root, (pkgname,) in sorted(planned.items()):
        # The shared STATE also contains successful packages from other tasks.
        # This publication is bounded by its existing producer graph.
        if root in excluded or root not in by_root:
            continue
        done = completed.get(root)
        if not done or done[0] != pkgname or done[1] is None or done[1] == 'native':
            continue
        nodes = by_root[root]
        if len(nodes) != 1 or nodes[0]['version'] != pkgname.rsplit('-', 1)[-1]:
            raise SDKError('successful Ports result is missing or differs from graph: ' + root)
        path = str(packages / (pkgname + '.tgz'))
        paths[nodes[0]['id']] = path
        checksums[path] = done[1]
        roots.append(root)
    missing = selected.difference(roots)
    if missing:
        raise SDKError('no successful archive receipt for selected state roots: ' + ', '.join(sorted(missing)))
    if not roots and not allow_empty:
        raise SDKError('no successful packages of the selected role in Ports state')
    repo['packages'] = paths
    if selected:
        repo['sets'] = []
        repo['roots'] = sorted(selected)
    else:
        repo['roots'] = sorted(set(repo.get('roots', [])) | set(roots))
    return spec, checksums


def publication_candidates(crypto, spec, state, packages, current, trust, *, ready=False, held=(), receipt='done',
                           live=False):
    """Compare completed receipts with an authenticated catalog without opening archives."""
    graph = read_json(spec['repositories'][0]['graph']) if ready and len(spec['repositories']) == 1 else None
    spec, checksums = packages_from_state(spec, state, packages, allow_empty=True, graph=graph, receipt=receipt)
    repo = spec['repositories'][0]
    index = {}
    release, (catalog,) = load_catalogs(crypto, current / 'release.p7m', current, trust, [repo['id']],
                                       reuse_index=index if ready else None)
    summary = next(item for item in release['artifacts'] if item['id'] == catalog['summary'])
    if (repo['host'], repo['target']) != (summary['host'], summary['target']):
        raise SDKError('current repository platform differs from producer: ' + repo['id'])
    published = {entry['root']: entry['pkgname'] for entry in catalog['packages']}
    keyed = {package['root'] for package in index.values()}
    missing, changed, repairs, pending = [], [], [], []
    for identity, path in sorted(repo['packages'].items()):
        root = node_root(identity)
        name = Path(path).name.removesuffix('.tgz')
        if root not in published:
            missing.append(root)
        elif published[root] != name:
            changed.append(dict(root=root, current=published[root], built=name))
        # A packaged row can precede the producer records while pkg_add waits.
        # Use only the receipt here. Composition verifies the actual bytes.
        current_name = published.get(root) == name
        if not ready or not repo['target'] or (current_name and root in keyed):
            continue
        if current_name or live:
            key = _source_reuse_key(Path(path), name, checksums[path])
            if key and current_name:
                repairs.append(root)
            elif live and not key:
                pending.append(root)
    result = dict(release_id=release['release_id'], missing=missing, changed=changed)
    if ready:
        excluded = {_parse_root(root, 'held publication root') for root in held}
        if pending:
            excluded.update(pending)
            result['pending_keys'] = pending
        updates = (item['root'] for item in changed
                   if not _newer_than(crypto, item['current'], item['built'].rsplit('-', 1)[1]))
        changed_roots = set(missing).union(updates, repairs) - excluded
        names = {identity: Path(path).name.removesuffix('.tgz') for identity, path in repo['packages'].items()
                 if node_root(identity) in changed_roots}
        role = 'host' if repo['host'] is not None else 'target'
        batch, waiting = _ready_roots(crypto, graph, names, published, excluded, role)
        result.update(ready=batch, waiting=waiting)
    return result


def _ready_roots(crypto, graph, names, published, held, role):
    if not names:
        return [], {}
    projection = runtime_projection(graph, names, role)
    by_id = {node['id']: node for node in graph['nodes']}
    edges = {row['root']: {node_root(edge['id']): edge.get('patterns', ())
                           for edge in by_id[identity]['dependencies'] if edge['kind'] == 'runtime'}
             for identity, row in projection.items()}
    candidates = {node_root(identity): name for identity, name in names.items()}
    available = dict(published)
    excluded = set(held)
    batch, waiting = [], {}

    @cache
    def matches(pattern, name):
        return _matches(crypto, pattern, name)

    for root in TopologicalSorter(edges).static_order():
        requirements = edges[root]
        if root in excluded or excluded.intersection(requirements):
            excluded.add(root)
            available.pop(root, None)
        if root not in candidates:
            continue
        absent = sorted(provider for provider, patterns in requirements.items()
                        if provider not in available or
                        not all(matches(pattern, available[provider]) for pattern in patterns))
        if absent:
            waiting[root] = absent
            available.pop(root, None)
        else:
            batch.append(root)
            available[root] = candidates[root]
    return batch, waiting


def update_packages(crypto, store, public, spec, ports_root, workdir, identity, trust,
                    *, prefix='', ttl=7 * 86400, checksums=None, forbidden_prefixes=(), expected_parent=None,
                    publisher_lock_interval=None, metadata_cache=None):
    """Fetch, merge, seal and publish; resume a prepared release without signing again.

    A prepared operation is frozen until success. Use a new release_id for a
    new batch. Ordinary installers never invoke this function.
    """
    workdir = Path(workdir).absolute()
    workdir.mkdir(parents=True, exist_ok=True, mode=0o700)
    real_directory(workdir)
    with directory_lock(workdir / 'update.lock'):
        snapshot, output = workdir / 'snapshot', workdir / 'release'
        # Check before any cleanup, including aliases through symlink parents.
        inputs = [ports_root]
        for repo in spec['repositories']:
            paths = [repo['graph'], *repo['packages'].values()]
            paths.extend(reference_roots(repo).values())
            if 'sysroot' in repo:
                paths.append(_sysroot_input(repo))
            for value in paths:
                if any(Path(value).resolve().is_relative_to(path.resolve()) for path in (snapshot, output)):
                    raise SDKError('publication inputs must not be inside operation outputs')
                inputs.append(value)
        effective_prefixes = _publication_prefixes(
            forbidden_prefixes, roots=[ports_root, workdir], files=inputs[1:],
            host_prefix=_crypto_host_prefix(crypto))
        request = dict(schema='emberbsd.package-publication.v1', build=spec,
                       ports_root=str(Path(ports_root).absolute()), prefix=prefix,
                       checksums=checksums or {})
        if expected_parent is not None:
            request['expected_parent'] = expected_parent
        if forbidden_prefixes:
            request['forbidden_prefixes'] = sorted(set(map(str, forbidden_prefixes)))
        request_path, result_path = workdir / 'request.json', workdir / 'result.json'
        previous_request = read_json(request_path) if request_path.exists() else None
        if previous_request is not None:
            if not isinstance(previous_request, dict) or previous_request.get('schema') != request['schema']:
                raise SDKError('workdir does not belong to the package publisher')
        elif any(path.exists() or path.is_symlink() for path in (snapshot, output, result_path)):
            raise SDKError('choose an empty publication workdir; existing outputs are not owned by this command')
        if result_path.exists():
            # Successful output is disposable; interrupted output stays for retry.
            for path in (snapshot, output):
                if path.exists():
                    real_directory(path)
                    shutil.rmtree(path)
            request_path.unlink(missing_ok=True)
            result_path.unlink()
        elif previous_request is not None and previous_request != request:
            if (output / 'release.p7m').exists():
                raise SDKError('unfinished publication has different inputs; resume the original batch first')
            request_path.unlink()
        if not request_path.exists():
            write_json(request_path, request)
        resume = (output / 'release.p7m').is_file()
        if not resume:
            if snapshot.exists():
                real_directory(snapshot)
                shutil.rmtree(snapshot)
            previous = fetch_release(crypto, public, trust, snapshot, prefix=prefix, cache=metadata_cache)
        pointer = read_bytes(snapshot / 'current.p7m')
        expected_current = hashlib.sha256(pointer).hexdigest()
        if expected_parent is not None and expected_current != expected_parent:
            raise SDKError('current changed since the completed batch was selected')
        if not resume:
            channel = parse_channel(crypto.verify_cms(pointer, trust), 'current')
            statistics = {}
            release = compose(crypto, spec, ports_root, output, identity, trust, current=snapshot,
                              additions=True, statistics=statistics, checksums=checksums,
                              restore_key=partial(restore_key, public, prefix),
                              forbidden_prefixes=effective_prefixes)
            if not (output / 'release.p7m').is_file():
                result = dict(channel=channel, statistics=statistics)
                write_json(result_path, result, exclusive=False)
                return result
        else:
            previous = parse_release(crypto.verify_cms(read_bytes(snapshot / 'release.p7m'), trust))
            release, signed, _ = _snapshot(crypto, output, trust)
            # A sealed batch may predate the current publisher checks.
            # Inspect only its additions and keep the signed bytes intact.
            existing = {(item['path'], item['sha256']) for item in previous['artifacts']}
            packages = {package['artifact']: (package['root'], package['pkgname'])
                        for repository in signed.values()
                        for package in repository['catalog']['packages']}
            repos = {repo['id']: repo for repo in spec['repositories']}
            checks = {key: _repository_abi(repo) for key, repo in repos.items()}
            providers = {}
            for item in release['artifacts']:
                if (item['kind'] not in ('host-package', 'target-package')
                        or (item['path'], item['sha256']) in existing):
                    continue
                key = item['path'].split('/')[0]
                if key not in repos:
                    raise SDKError('missing producer repository for resumed package: ' + key)
                repo = repos[key]
                if checks[key] and key not in providers:
                    providers[key] = _runtime_files(_signed_runtime(signed[key]['entries']))
                inspect_package(output / item['path'], item['target'], host=item['host'],
                                exact_prefix=repo.get('exact_prefix'), abi=checks[key],
                                providers=providers.get(key, {}).get(item['id'], ()),
                                forbidden_prefixes=(*effective_prefixes, *reference_roots(repo).values()),
                                package=packages.get(item['id']))
            statistics = _statistics(previous, release)
        channel = publish_release(crypto, store, public, output / 'release.p7m', identity, trust,
                                  prefix=prefix, ttl=ttl, expected_current=expected_current,
                                  reuse_current=True, publisher_lock_interval=publisher_lock_interval)
        result = dict(channel=channel, statistics=statistics)
        write_json(result_path, result, exclusive=False)
        return result


def _completed_batch(crypto, store, public, spec, ports_root, workdir, identity, trust,
                     state, packages, held, prefix, ttl, forbidden_prefixes, interval, metadata_cache, live, receipt):
    """Select against signed current and retry a displaced selection from a new parent."""
    key = _key(prefix, 'current.p7m')
    for attempt in range(3):
        with release_snapshot(crypto, public, trust, workdir, prefix=prefix,
                              repositories=[spec['repositories'][0]['id']], cache=metadata_cache) as (_, snapshot):
            parent = hashlib.sha256(read_bytes(snapshot / 'current.p7m')).hexdigest()
            selection = publication_candidates(crypto, spec, state, packages, snapshot, trust,
                                               ready=True, held=held, receipt=receipt, live=live)
        roots = selection['ready']
        event = dict(parent=parent, roots=roots, waiting=selection['waiting'])
        if selection.get('pending_keys'):
            event['pending_keys'] = selection['pending_keys']
        if not roots:
            return event
        batch, checksums = packages_from_state(spec, state, packages, selected_roots=roots, receipt=receipt)
        fingerprint = hashlib.sha256(json_bytes([parent, spec, checksums])).hexdigest()
        batch['release_id'] = spec['release_id'] + '-' + fingerprint[:20]
        try:
            result = update_packages(crypto, store, public, batch, ports_root, workdir / fingerprint,
                identity, trust, prefix=prefix, ttl=ttl, checksums=checksums,
                forbidden_prefixes=forbidden_prefixes, expected_parent=parent,
                publisher_lock_interval=interval, metadata_cache=metadata_cache)
        except SDKError:
            current, _ = public.read(key, MAX_ENVELOPE, headers={'cache-control': 'no-cache'})
            if attempt == 2 or hashlib.sha256(current).hexdigest() == parent:
                raise
            continue
        return dict(event, release_id=batch['release_id'], statistics=result['statistics'])


def _receipt_marks(directory, files):
    return tuple(stable_identity(st) if (st := entry(directory / name)) else None
                 for name in files)


def _copy_receipts(directory, files, marks, snapshot):
    for name, mark in zip(files, marks):
        if mark is None:
            continue
        handle, _ = open_regular(directory / name)
        with handle, (snapshot / name).open('wb') as output:
            shutil.copyfileobj(handle, output)


def follow_completions(crypto, store, public, spec, ports_root, workdir, identity, trust,
                       state, packages, *, held=(), prefix='', ttl=7 * 86400, forbidden_prefixes=(),
                       interval=30, receipt=None):
    """Yield release results while this Ports build owns its build.lock."""
    if interval < 1 or len(spec['repositories']) != 1:
        raise SDKError('follow requires a positive interval and one producer repository')
    if 'sysroot' in spec['repositories'][0]:
        raise SDKError('publish the sysroot and its runtime packages in one completed batch')
    if receipt is None:
        receipt = 'packaged' if spec['repositories'][0]['host'] is None else 'done'
    workdir, state = Path(workdir).absolute(), Path(state)
    workdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    real_directory(workdir)
    graph = Path(spec['repositories'][0]['graph'])
    source = graph.stat()
    lock = state / 'build.lock'

    def owner():
        try:
            entry = lock.stat()
        except FileNotFoundError:
            return None
        return entry.st_dev, entry.st_ino

    files = _receipt_files(receipt)

    def receipt_directory(active):
        if active is not None:
            return live_receipt_directory(state)
        return state

    producer = owner()
    previous = event = prior_keys = None
    with directory_lock(workdir / 'follow.lock'), tempfile.TemporaryDirectory(dir=workdir) as cache_dir:
        metadata_cache = MetadataCache(cache_dir)
        while True:
            active = owner()
            if active is not None and active != producer:
                raise SDKError('Ports started another build in this state; select its producer graph')
            current_graph = graph.stat()
            if ((current_graph.st_dev, current_graph.st_ino, current_graph.st_mtime_ns, current_graph.st_size) !=
                    (source.st_dev, source.st_ino, source.st_mtime_ns, source.st_size)):
                raise SDKError('producer graph changed; select the new graph before publishing')
            receipts = receipt_directory(active)
            marks = _receipt_marks(receipts, files)
            if active is not None and None in marks[:2]:
                time.sleep(interval)
                continue
            changed = (receipts, marks) != previous
            # Ports installs the reverse record last, with an atomic rename.
            # A final pass also diagnoses missing records after the builder exits.
            keys = _receipt_marks(Path(packages).parent, ('reuse-by-name',)) if active is not None else None
            if event and event.get('pending_keys') and keys != prior_keys:
                changed = True
            if not changed and event['waiting']:
                current, _ = public.read(_key(prefix, 'current.p7m'), MAX_ENVELOPE,
                                         headers={'cache-control': 'no-cache'})
                changed = hashlib.sha256(current).hexdigest() != event['parent']
            if changed:
                # The SDK merges and removes a private schedule as soon as its
                # controller ends. Keep these small receipts through signing.
                with tempfile.TemporaryDirectory(dir=workdir) as temporary:
                    snapshot = Path(temporary)
                    try:
                        _copy_receipts(receipts, files, marks, snapshot)
                    except (FileNotFoundError, SDKError):
                        if marks != _receipt_marks(receipts, files):
                            continue
                        raise
                    if marks != _receipt_marks(receipts, files) or owner() != active:
                        continue
                    if active is not None and receipts != receipt_directory(active):
                        continue
                    if active is None and producer is not None and marks[0] and marks[1] is None:
                        (snapshot / receipt).touch()
                    event = _completed_batch(crypto, store, public, spec, ports_root, workdir,
                        identity, trust, snapshot, packages, held, prefix, ttl, forbidden_prefixes,
                        interval, metadata_cache, active is not None, receipt)
                yield event
                previous = receipts, marks
                prior_keys = keys
                if active is not None and event['roots']:
                    # The builder can finish more archives while S3 is publishing.
                    next_owner = owner()
                    if next_owner != active or _receipt_marks(receipt_directory(next_owner), files) != marks:
                        continue
            if active is None:
                break
            time.sleep(interval)
