# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Keep one signed current repository, replacing obsolete packages after publication."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack, contextmanager
import hashlib
import io
import os
import re
import stat
from pathlib import Path
import secrets
import signal
import tempfile
import threading
import time

from . import os_update
from .binary_catalog import load_release_catalogs
from .cpu_capacity import available_cpu_count
from .errors import SDKError, TransportError
from .jsonio import json_bytes, loads_json
from .paths import open_regular, stable_identity, verify_stable
from .package_cache import directory_lock
from .package_withdrawals import newer_package, parse_withdrawals
from .publication import publish_directory_noreplace
from .release_catalog import (MAX_ENVELOPE, _relative, _pattern, _SLUG, _SHA256, CHANNEL_SCHEMA,
                              file_reference, local_artifact, parse_channel, parse_release)
from .release_cli import verify_release_with_catalogs
from .release_signing import read_bytes, write_new
from .release_s3 import HTTPStatusError

IMMUTABLE_CACHE = 'public, max-age=31536000, immutable'
CHANNEL_CACHE = 'no-cache, max-age=0, must-revalidate'
CHANNEL = 'current'


def _key(prefix, path):
    if prefix:
        _relative(prefix)
    _relative(path)
    return '/'.join(item for item in (prefix, path) if item)


def _digest(data):
    return dict(size=len(data), sha256=hashlib.sha256(data).hexdigest())


def _check(data, reference):
    if _digest(data) != {key: reference[key] for key in ('size', 'sha256')}:
        raise SDKError('downloaded metadata size or SHA256 differs from signed inventory')


def _optional_read(store, key):
    try:
        return store.read(key, MAX_ENVELOPE, headers={'cache-control': 'no-cache'})
    except HTTPStatusError as exc:
        if exc.status != 404:
            raise
        return None, {}


def _immutable(store, public, key, body, size, sha256, content_type):
    try:
        headers = store.head(key)
        if int(headers['content-length']) != size:
            raise SDKError(f'immutable object already has different bytes: {key}')
    except HTTPStatusError as exc:
        if exc.status != 404:
            raise
        try:
            store.put(key, body, size, sha256, cache_control=IMMUTABLE_CACHE, content_type=content_type)
        except HTTPStatusError as conflict:
            if conflict.status != 412:
                raise
            # A concurrent identical upload is harmless; compare the public bytes.
    # Repeat only the public read. A failed response cannot confirm the
    # immutable bytes. Never repeat a write or accept a digest mismatch.
    try:
        public.verify(key, size, sha256)
    except TransportError:
        public.verify(key, size, sha256)


def package_object_directory(artifact):
    """Return the immutable object directory for the signed platform."""
    if artifact['host']:
        host = artifact['host']
        platform = host['os'].lower() + '-' + host['arch']
        role = 'host'
    else:
        platform, role = artifact['target']['arch'], 'target'
    _pattern(platform, _SLUG, 'repository platform')
    return 'current/' + role + '/' + platform


def artifact_key(artifact, metadata_base):
    """Ordinary versioned package names; only metadata needs a temporary snapshot."""
    if artifact['kind'] == 'package-index':
        return metadata_base + '/' + artifact['path']
    return package_object_directory(artifact) + '/' + artifact['path'].split('/')[-1]


@contextmanager
def _finish_publication_before_stop():
    # The CLI publishes on the main thread. Library callers on other threads
    # keep their application's signal policy.
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    pending = None

    def remember(number, _frame):
        nonlocal pending
        if pending is None:
            pending = number

    try:
        with ExitStack() as handlers:
            for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
                previous = signal.getsignal(number)
                if previous is not None and previous != signal.SIG_IGN:
                    signal.signal(number, remember)
                    handlers.callback(signal.signal, number, previous)
            yield
    finally:
        if pending is not None:
            signal.raise_signal(pending)


@contextmanager
def _publisher_lock(store, prefix, release_sha256, interval=None):
    # Covers both switching and deletion: CAS on current alone cannot prevent
    # an earlier publisher's cleanup from deleting a later publisher's inputs.
    key = _key(prefix, '.publisher-lock')
    while True:
        token = json_bytes({'token': secrets.token_hex(16), 'started_at': int(time.time()),
                            'release_sha256': release_sha256})
        # A stop can arrive after the store creates the lock but before PUT
        # returns. Keep it pending through acquisition, publication and DELETE.
        with _finish_publication_before_stop():
            try:
                store.put(key, token, **_digest(token))
            except HTTPStatusError as exc:
                if exc.status not in (409, 412):
                    raise
                if interval is None:
                    raise SDKError(f'publisher is busy; if it crashed, inspect and remove {key}') from exc
            else:
                try:
                    yield
                finally:
                    store.delete(key)
                return
        time.sleep(interval)


def _clean_current(store, prefix, keep):
    # Collect before deleting, so pagination stays stable even for stores using
    # positional continuation tokens. Never inspect or delete outside current/.
    obsolete = set(store.list_keys(_key(prefix, 'current') + '/')) - keep
    for key in sorted(obsolete):
        store.delete(key)


DEFAULT_CHANNEL_TTL = 7 * 86400


def publish_release(crypto, store, public, envelope_path, identity, trust,
                    *, prefix='', ttl=None, refresh=False, previous_channel_time=None,
                    expected_current=None, reuse_current=False, withdrawals=None, publisher_lock_interval=None,
                    retire_os_sets=None):
    if ttl is not None and (type(ttl) is not int or ttl <= 0):
        raise SDKError('channel lifetime must be a positive number of seconds')
    if expected_current is not None and expected_current != 'absent':
        _pattern(expected_current, _SHA256, 'expected current SHA256')
    if reuse_current and expected_current is None:
        raise SDKError('--reuse-current requires --expected-current')
    withdrawals = {} if withdrawals is None else dict(withdrawals)
    if withdrawals and (not reuse_current or expected_current in (None, 'absent')):
        raise SDKError('withdrawals require --reuse-current and an existing --expected-current')
    if retire_os_sets and (not reuse_current or expected_current in (None, 'absent') or withdrawals or refresh):
        raise SDKError('retire OS sets separately with --reuse-current and an existing --expected-current')
    envelope_path = Path(envelope_path)
    envelope = read_bytes(envelope_path)
    if reuse_current:
        release = parse_release(crypto.verify_cms(envelope, trust))
        catalogs = load_release_catalogs(release, envelope_path.parent)
    else:
        release, catalogs = verify_release_with_catalogs(crypto, envelope, envelope_path.parent, trust)
    release_sha256 = hashlib.sha256(envelope).hexdigest()
    base = 'current/metadata/' + release_sha256
    keys = [artifact_key(item, base) for item in release['artifacts']]
    if len({key.casefold() for key in keys}) != len(keys):
        raise SDKError('multiple artifacts have the same current path')
    packages = set()
    for artifact, key in zip(release['artifacts'], keys):
        if artifact['kind'] in ('host-package', 'target-package'):
            directory, name = key.rsplit('/', 1)
            if not name.endswith('.tgz') or '-' not in name:
                raise SDKError('current requires standard name-version[nbN].tgz package names')
            package = (directory.casefold(), name.rsplit('-', 1)[0].casefold())
            if package in packages:
                raise SDKError('current permits only one version of each package per platform')
            packages.add(package)
    with _publisher_lock(store, prefix, release_sha256, publisher_lock_interval):
        return _publish_current(crypto, store, public, envelope_path, envelope, release,
                                base, identity, trust, prefix, ttl, refresh, previous_channel_time,
                                expected_current, reuse_current, withdrawals, catalogs, retire_os_sets)


def _publish_current(crypto, store, public, envelope_path, envelope, release, base,
                     identity, trust, prefix, ttl, refresh, previous_channel_time, expected_current,
                     reuse_current, withdrawals, catalogs, retire_os_sets):
    release_key = _key(prefix, base + '/release.p7m')
    reference = dict(id=release['release_id'], path=base + '/release.p7m', **_digest(envelope))
    channel_key = _key(prefix, 'current.p7m')
    old_envelope, old_headers = _optional_read(store, channel_key)
    now, previous = int(time.time()), None
    if previous_channel_time is not None and (type(previous_channel_time) is not int or
                                              not 0 < previous_channel_time <= now):
        raise SDKError('previous channel verification time must be an explicit past Unix timestamp')
    if old_envelope is not None:
        content = crypto.verify_cms(old_envelope, trust, now=previous_channel_time)
        # A publisher can refresh an expired pointer; clients still check current time.
        raw = loads_json(content)
        previous = parse_channel(content, CHANNEL, now=raw.get('issued_at') if isinstance(raw, dict) else None)
        if previous['issued_at'] > now:
            raise SDKError('existing channel is from the future; check the publisher clock')
        if previous_channel_time is not None and previous_channel_time < previous['issued_at']:
            raise SDKError('historical verification time precedes the existing channel issuance')
        if 'etag' not in old_headers:
            raise SDKError('S3 channel response is missing its concurrency ETag')
        if (previous['release']['id'] == release['release_id'] and
                previous['release']['sha256'] != hashlib.sha256(envelope).hexdigest()):
            raise SDKError('current release ID already has different metadata; choose a new ID')
    current_digest = hashlib.sha256(old_envelope).hexdigest() if old_envelope is not None else 'absent'
    stale_current = expected_current is not None and current_digest != expected_current
    # The previous attempt may have switched current before losing its response
    # or failing verification/cleanup. Only the exact authenticated envelope can
    # reconcile that attempt; a refresh is a new conditional channel write.
    current_retry = (previous is not None and previous['release'] == reference and
                     previous['expires_at'] > now and not refresh)
    if stale_current and not current_retry:
        raise SDKError(f'current changed: expected {expected_current}, found {current_digest}; '
                       'merge the latest current before publishing')
    previous_release = None
    has_os_updates = any(a['id'].startswith(os_update.PREFIX) for a in release['artifacts'])
    if reuse_current and previous is None:
        raise SDKError('--reuse-current requires an existing authenticated current release')
    inherited = set()
    index_cache = {}
    if previous:
        old = previous['release']
        previous_release_envelope, _ = public.read(_key(prefix, old['path']), MAX_ENVELOPE)
        _check(previous_release_envelope, old)
        previous_release = parse_release(crypto.verify_cms(previous_release_envelope, trust))
        if previous_release['release_id'] != old['id']:
            raise SDKError('current channel and authenticated release identities differ')
        old_base = old['path'].rsplit('/', 1)[0]
        def read_previous_index(artifact):
            key = _key(prefix, artifact_key(artifact, old_base))
            return public.read(key, MAX_ENVELOPE)[0]
        inherited = _withdrawal_history(previous_release, read_previous_index, index_cache)
    def read_local_index(artifact):
        return read_bytes(local_artifact(envelope_path.parent, artifact['path']))
    declared = _withdrawal_history(release, read_local_index, index_cache)
    if previous and declared != inherited | set(withdrawals.items()):
        raise SDKError('signed withdrawal history must retain all previous records and match new requests')
    if withdrawals:
        fresh = {i: h for i, h in withdrawals.items() if (i, h) not in inherited}
        _authorize_withdrawals(crypto, release, previous_release, catalogs, fresh)
    withdrawn_ids = {a['id'] for a in release['artifacts'] if (a['id'], a['sha256']) in declared}
    if any(a['kind'] == 'bootstrap' and a['id'] in withdrawn_ids for a in release['artifacts']):
        raise SDKError('withdrawn bootstrap remains selectable in the release')
    for catalog in catalogs:
        if any(p['artifact'] in withdrawn_ids for p in catalog['packages']):
            raise SDKError('withdrawn package remains selectable in a current catalog')
    if reuse_current:
        reusable_ids = _verify_sparse_local(crypto, release, previous_release, envelope_path.parent, trust,
                                            withdrawn_ids)
    else:
        reusable_ids = set()
    retired = set()
    if has_os_updates:
        retired = os_update.check_publication(release, envelope_path.parent, previous_release,
                                              inherited=reusable_ids)
    if retire_os_sets:
        os_update.check_detached_sets(previous_release, release, retire_os_sets, retry=current_retry)
        retired.update(retire_os_sets)
    if reuse_current:
        _require_current_coverage(release, previous_release, declared, retired)
    keep = {release_key}
    reused = []
    uploads = []
    # Packages precede indexes. The release envelope is always uploaded last.
    for artifact in sorted(release['artifacts'], key=lambda item: item['kind'] == 'package-index'):
        if artifact['id'] in withdrawn_ids:
            continue
        key = _key(prefix, artifact_key(artifact, base))
        keep.add(key)
        path = _local_if_present(envelope_path.parent, artifact['path'])
        if path is None:
            if artifact['id'] not in reusable_ids:
                raise SDKError(f'local artifact disappeared before upload: {artifact["id"]}')
            reused.append((key, artifact['size']))
        else:
            uploads.append((artifact, key, path))
    _check_reused_sizes(public, reused)
    for artifact, key, path in uploads:
        handle, before = open_regular(path)
        with handle:
            content_type = 'application/json' if path.suffix == '.json' else 'application/octet-stream'
            _immutable(store, public, key, handle,
                       artifact['size'], artifact['sha256'], content_type)
        local_artifact(envelope_path.parent, artifact['path'])
        verify_stable(path, before)
    _immutable(store, public, release_key, io.BytesIO(envelope), **_digest(envelope),
               content_type='application/pkcs7-mime')
    # Upload/verification time must not consume the new channel's validity window.
    now = int(time.time())
    if previous and previous['issued_at'] > now:
        raise SDKError('publisher clock moved behind the existing channel')
    if previous and previous['release'] == reference and previous['expires_at'] > now and not refresh:
        public.verify(channel_key, **_digest(old_envelope))
        _clean_current(store, prefix, keep)
        return previous
    if stale_current:
        # Payload verification can outlive the pointer. A retry with an old
        # snapshot must never turn into an unguarded expiry refresh.
        raise SDKError(f'current changed: expected {expected_current}, found {current_digest}; '
                       'current expired during retry; read current before refreshing')
    if ttl is None:
        # A routine publication must not undo a longer lifetime that an earlier
        # publisher chose. Only an explicit lifetime can shorten it.
        expires = max(now + DEFAULT_CHANNEL_TTL, previous['expires_at'] if previous else 0)
    else:
        expires = now + ttl
    pointer = dict(schema=CHANNEL_SCHEMA, channel=CHANNEL,
                   issued_at=now, expires_at=expires, release=reference)
    data = json_bytes(pointer)
    parse_channel(data, CHANNEL)
    signed = crypto.sign_cms(data, identity, trust)
    try:
        store.put(channel_key, signed, **_digest(signed), etag=old_headers.get('etag'),
                  cache_control=CHANNEL_CACHE, content_type='application/pkcs7-mime')
    except HTTPStatusError as exc:
        if exc.status in (409, 412):
            raise SDKError('channel changed during publication; inspect it and retry explicitly') from exc
        raise
    public.verify(channel_key, **_digest(signed))
    _clean_current(store, prefix, keep)
    return pointer


def _check_reused_sizes(public, objects):
    def check(key, size):
        headers = public.head(key)
        if int(headers['content-length']) != size:
            raise SDKError(f'reused current object size differs: {key}')

    retry = []
    # Use the SDK process capacity. Limit simultaneous TLS handshakes on
    # large hosts even when the delivery endpoint has thousands of objects.
    if not objects:
        return
    pool = ThreadPoolExecutor(max_workers=min(16, available_cpu_count() or 4))
    try:
        pending = {pool.submit(check, *item): item for item in objects}
        for request in as_completed(pending):
            try:
                request.result()
            except TransportError:
                retry.append(pending[request])
    finally:
        pool.shutdown(wait=True, cancel_futures=True)

    for key, size in retry:
        check(key, size)


def _local_if_present(root, relative):
    """Return a safely located artifact, or None only when its leaf is absent."""
    candidate = Path(root)
    parts = relative.split('/')
    for part in parts[:-1]:
        candidate /= part
        if candidate.is_symlink():
            return local_artifact(root, relative)
        if not candidate.exists():
            return None
        if not candidate.is_dir():
            return local_artifact(root, relative)
    candidate /= parts[-1]
    if not candidate.exists() and not candidate.is_symlink():
        return None
    return local_artifact(root, relative)


def _slot(artifact):
    if artifact['host']:
        platform = artifact['host']['os'].lower() + '-' + artifact['host']['arch']
        role = 'host'
    else:
        platform, role = artifact['target']['arch'], 'target'
    return artifact['id'], role, platform.casefold()


def _require_current_coverage(candidate, current, withdrawals, retired):
    slots = {_slot(item) for item in candidate['artifacts']}
    for item in current['artifacts']:
        if item['id'] in retired:
            continue
        if item['kind'] == 'bootstrap' and (item['id'], item['sha256']) in withdrawals:
            continue
        if _slot(item) not in slots:
            raise SDKError('candidate release drops current artifacts; preserve each artifact ID and platform')


def _withdrawal_history(release, read_index, cache):
    records = set()
    for artifact in release['artifacts']:
        if artifact['kind'] != 'package-index' or not artifact['path'].endswith('/withdrawals.json'):
            continue
        key = (artifact['sha256'], artifact['size'])
        if key not in cache:
            data = read_index(artifact)
            _check(data, artifact)
            cache[key] = parse_withdrawals(data)
        records.update(cache[key])
    return records


def _replacement_revision(crypto, previous, replacement, selected):
    """Accept only a selected rebuild of the same package for the same platform."""
    if (not selected or previous['sha256'] == replacement['sha256'] or
            any(previous[key] != replacement[key] for key in ('kind', 'host', 'target'))):
        return False
    old, new = Path(previous['path']), Path(replacement['path'])
    if old.parent != new.parent or new.name != selected + '.tgz':
        return False
    return newer_package(crypto, old.stem, selected)


def _authorize_withdrawals(crypto, candidate, current, catalogs, withdrawals):
    """Retire exact signed bytes, optionally with a new package revision."""
    if not withdrawals:
        return set()
    old = {item['id']: item for item in current['artifacts']}
    new = {item['id']: item for item in candidate['artifacts']}
    selectable = {p['artifact']: p.get('pkgname') for catalog in catalogs for p in catalog['packages']}
    for identity, digest in withdrawals.items():
        _pattern(identity, _SLUG, 'withdrawn artifact id')
        _pattern(digest, _SHA256, 'withdrawn artifact sha256')
        previous, replacement = old.get(identity), new.get(identity)
        if previous and previous['kind'] == 'bootstrap':
            # The bootstrap record itself is the client's host selector.
            if previous['sha256'] != digest:
                raise SDKError(f'withdrawal must match the exact current bootstrap digest: {identity}')
            if replacement is not None:
                raise SDKError('remove the withdrawn bootstrap record from the release')
            continue
        if (previous is None or replacement is None or
                previous['kind'] not in ('host-package', 'target-package') or
                previous['sha256'] != digest):
            raise SDKError(f'withdrawal must match an exact current package record: {identity}')
        if replacement != previous:
            if not _replacement_revision(crypto, previous, replacement, selectable.get(identity)):
                raise SDKError(f'withdrawal requires the exact current package record or a newer package: {identity}')
            continue
        if identity in selectable:
            raise SDKError(f'withdrawn package remains selectable in a current catalog: {identity}')
    return set(withdrawals)


def _verify_sparse_local(crypto, candidate, current, directory, trust, withdrawn_ids=()):
    old_by_slot = {_slot(item): item for item in current['artifacts']}
    reusable_ids = set()
    for artifact in candidate['artifacts']:
        if artifact['id'] in withdrawn_ids:
            continue
        path = _local_if_present(directory, artifact['path'])
        if path is None:
            if artifact['kind'] == 'package-index':
                raise SDKError(f'package indexes must be present locally: {artifact["id"]}')
            if old_by_slot.get(_slot(artifact)) != artifact:
                raise SDKError(f'missing artifact is not an exact current match: {artifact["id"]}')
            reusable_ids.add(artifact['id'])
            continue
        if file_reference(path) != {key: artifact[key] for key in ('size', 'sha256')}:
            raise SDKError(f'artifact size or SHA256 mismatch: {artifact["id"]}')
        if artifact['kind'] in ('host-package', 'target-package'):
            crypto.verify_package(path, trust)
    return reusable_ids


class MetadataCache:
    """Hash-addressed copies of immutable release metadata.

    Every entry is used only after its size and SHA256 match the signed
    reference, exactly like a fresh download. The channel pointer itself is
    never cached.
    """

    def __init__(self, root):
        self.root = Path(root)

    def _path(self, reference):
        _pattern(reference['sha256'], _SHA256, 'metadata digest')
        return self.root / reference['sha256']

    def read(self, reference, fetch):
        path = self._path(reference)
        try:
            data = read_bytes(path, reference['size'])
        except (OSError, SDKError):
            data = None
        if data is not None and _digest(data) == {key: reference[key] for key in ('size', 'sha256')}:
            _ignore_os_error(os.utime, path, None)
            return data
        # Anything else at this path is wrong: a changed, oversized or non-regular entry.
        _ignore_os_error(path.unlink, missing_ok=True)
        data = fetch()
        _check(data, reference)
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            write_new(path, data, 0o600)
        except OSError:
            pass  # A cache miss is not an error; another reader may have stored it.
        return data

    def obsolete(self, references):
        """Select unreferenced metadata and stale temporary files."""
        wanted = {reference['sha256'] for reference in references}
        try:
            entries = list(self.root.iterdir())
        except OSError:
            return
        for path in entries:
            if path.name in wanted or path.is_symlink():
                continue
            if re.fullmatch('[0-9a-f]{64}', path.name) or (
                    path.name.startswith('.release-') and _older_than(path, 86400)):
                yield path

    def keep(self, references):
        for path in self.obsolete(references):
            _ignore_os_error(path.unlink, missing_ok=True)


def _ignore_os_error(call, *args, **kwargs):
    try:
        call(*args, **kwargs)
    except OSError:
        pass  # The cache is an accelerator; a failed entry only costs a download.


def _older_than(path, seconds):
    try:
        return path.lstat().st_mtime < time.time() - seconds
    except OSError:
        return False


@contextmanager
def release_snapshot(crypto, public, trust, directory, *, prefix='', repositories=(), cache=None,
                     require_all=True):
    """Hold authenticated metadata in an owned private directory until exit."""
    channel_bytes, _ = public.read(_key(prefix, 'current.p7m'), MAX_ENVELOPE,
                                  headers={'cache-control': 'no-cache'})
    for attempt in range(2):
        with tempfile.TemporaryDirectory(prefix='.release-metadata-', dir=directory) as work:
            snapshot = Path(work) / 'snapshot'
            snapshot.mkdir(mode=0o700)
            try:
                release = _fetch_snapshot(crypto, public, trust, snapshot, prefix,
                                          repositories, channel_bytes, cache,
                                          require_all=require_all)
            except HTTPStatusError as exc:
                # Public S3 readers without ListBucket receive 403 for removed keys.
                if exc.status not in (403, 404) or attempt:
                    raise
                newer, _ = public.read(_key(prefix, 'current.p7m'), MAX_ENVELOPE,
                                      headers={'cache-control': 'no-cache'})
                if newer == channel_bytes:
                    raise
                channel_bytes = newer
                continue
            yield release, snapshot
            return


def fetch_release(crypto, public, trust, output, *, prefix='', repositories=(), cache=None):
    """Export one authenticated snapshot without replacing a destination entry."""
    output = Path(output).absolute()
    if output.exists() or output.is_symlink():
        raise SDKError('metadata destination already exists; select a new snapshot directory')
    with release_snapshot(crypto, public, trust, output.parent, prefix=prefix,
                          repositories=repositories, cache=cache) as (release, snapshot):
        publish_directory_noreplace(snapshot, output)
        return release


def _fetch_snapshot(crypto, public, trust, snapshot, prefix, repositories, channel_bytes, cache=None,
                    *, require_all=True):
    content = crypto.verify_cms(channel_bytes, trust)
    pointer = parse_channel(content, CHANNEL)
    reference = pointer['release']

    def fetch_envelope():
        envelope, _ = public.read(_key(prefix, reference['path']), MAX_ENVELOPE)
        return envelope

    envelope = fetch_envelope() if cache is None else cache.read(reference, fetch_envelope)
    _check(envelope, reference)
    release = parse_release(crypto.verify_cms(envelope, trust))
    if release['release_id'] != reference['id']:
        raise SDKError('channel and release identities differ')
    base = reference['path'].removesuffix('/release.p7m')
    write_new(snapshot / 'current.p7m', channel_bytes)
    write_new(snapshot / 'release.p7m', envelope)
    if repositories is None:
        return release  # A named OS update needs no package indexes.
    # A bootstrap can select target indexes only after it knows the signed platforms.
    if callable(repositories):
        repositories = repositories(release)
    requested, found = set(repositories), set()
    cached = [reference]
    for artifact in release['artifacts']:
        if artifact['kind'] != 'package-index':
            continue
        repository = artifact['path'].split('/')[0]
        # Retain every index referenced by this release. A partial snapshot must
        # not evict a neighboring repository's verified cache entry.
        cached.append(artifact)
        if requested and repository not in requested:
            continue
        found.add(repository)
        destination = snapshot / artifact['path']
        destination.parent.mkdir(parents=True, exist_ok=True)
        key = _key(prefix, base + '/' + artifact['path'])
        if cache is None:
            with destination.open('xb') as stream:
                public.verify(key, artifact['size'], artifact['sha256'], sink=stream)
            continue

        def fetch_index(key=key, artifact=artifact):
            stream = io.BytesIO()
            public.verify(key, artifact['size'], artifact['sha256'], sink=stream)
            return stream.getvalue()

        write_new(destination, cache.read(artifact, fetch_index))
    if require_all and requested - found:
        raise SDKError('requested repository is not present in this release')
    if cache is not None:
        cache.keep(cached)
    return release


def _artifact_directory(path, links=0):
    """Resolve an absolute path through entries controlled by root or this user."""
    directory = Path(path.anchor)
    for part in path.parts[1:]:
        entry = directory / part
        info = entry.lstat()
        if info.st_uid not in (0, os.geteuid()):
            raise SDKError(f'untrusted artifact directory owner: {entry}')
        if stat.S_ISLNK(info.st_mode):
            if links >= 40:
                raise SDKError('too many artifact directory links')
            directory = _artifact_directory(directory / os.readlink(entry), links + 1)
        elif not stat.S_ISDIR(info.st_mode) or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX):
            raise SDKError(f'untrusted artifact directory: {entry}')
        else:
            directory = directory.parent if part == '..' else entry
    return directory


@contextmanager
def _artifact_destination(output):
    output = Path(output).absolute()
    if output.name in ('', '..'):
        raise SDKError('select a named artifact output')
    # A privileged caller must select a path controlled by trusted owners.
    parent = _artifact_directory(output.parent) if os.geteuid() == 0 else output.parent
    with ExitStack() as opened:
        directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        opened.callback(os.close, directory)
        info = os.fstat(directory)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise SDKError('artifact output directory must be owned by the caller and writable only by its owner')
        yield output, parent, directory, info


def fetch_artifact(crypto, public, trust, output, artifact_id, *, prefix=''):
    """Download one artifact from authenticated current and atomically replace output."""
    _pattern(artifact_id, _SLUG, 'artifact id')
    # Metadata uses a private temporary directory.
    with release_snapshot(crypto, public, trust, None, prefix=prefix) as (release, snapshot):
        selected = [item for item in release['artifacts'] if item['id'] == artifact_id]
        if len(selected) != 1:
            raise SDKError('artifact id is absent or ambiguous in current')
        artifact = selected[0]
        current = parse_channel(crypto.verify_cms((snapshot / 'current.p7m').read_bytes(), trust), CHANNEL)
        base = current['release']['path'].removesuffix('/release.p7m')
        return _download_artifact(public, artifact, _key(prefix, artifact_key(artifact, base)), output)


def _reuse_index(release, snapshot):
    index = {}
    load_release_catalogs(release, snapshot, reuse_index=index)
    return index


def fetch_reused_package(crypto, public, trust, snapshot, reuse_key, output, *, prefix=''):
    """Download the available target archive that a signed catalog records for
    a Ports reuse key; None when no catalog of the snapshot records the key.

    SNAPSHOT is a `fetch` result; its signed release is verified again here."""
    _pattern(reuse_key, _SHA256, 'reuse key')
    snapshot = Path(snapshot)
    pointer = parse_channel(crypto.verify_cms(read_bytes(snapshot / 'current.p7m'), trust), CHANNEL)
    envelope = read_bytes(snapshot / 'release.p7m')
    _check(envelope, pointer['release'])
    release = parse_release(crypto.verify_cms(envelope, trust))
    if release['release_id'] != pointer['release']['id']:
        raise SDKError('channel and release identities differ')
    found = _reuse_index(release, snapshot).get(reuse_key)
    if found is None:
        return None
    artifact = next(item for item in release['artifacts'] if item['id'] == found['artifact'])
    _download_artifact(public, artifact, _key(prefix, artifact_key(artifact, None)), output)
    return dict(pkgname=found['pkgname'], sha256=artifact['sha256'])


def _download_artifact(public, artifact, key, output):
    """Verify one signed artifact record's bytes into output, atomically."""
    with _artifact_destination(output) as (output, parent, directory, info), ExitStack() as opened:
        # All destination access stays relative to the opened directory, including cleanup.
        opened.enter_context(directory_lock(output.name + '.sdk-lock', parent_fd=directory))
        try:
            before = os.stat(output.name, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISREG(before.st_mode):
                raise SDKError('artifact output must be a regular file or absent')
        except FileNotFoundError:
            before = None
        temporary = '.artifact-' + secrets.token_hex(16)
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, 'wb') as stream:
                public.verify(key, artifact['size'], artifact['sha256'], sink=stream)
                os.fchmod(stream.fileno(), before.st_mode & 0o777 if before else 0o644)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                after = os.stat(output.name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                after = None
            if ((before is None) != (after is None) or
                    (before is not None and stable_identity(before) != stable_identity(after))):
                raise SDKError('artifact output changed during download')
            if not os.path.samestat(info, parent.stat()):
                raise SDKError('artifact output directory changed during download')
            os.replace(temporary, output.name, src_dir_fd=directory, dst_dir_fd=directory)
            try:
                os.fsync(directory)
            except OSError as exc:
                raise SDKError(f'artifact installed, but output directory sync failed: {exc}') from exc
        finally:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass
        return artifact


def fetch_os_update(crypto, public, trust, output, profile, after, target, *, prefix=''):
    """Stage all OS set roles from one authenticated generation without activation."""
    _pattern(profile, _SLUG, 'OS update profile')
    if type(after) is not int or not 0 <= after <= os_update.MAX_GENERATION:
        raise SDKError('OS update --after must be a nonnegative 63-bit integer')
    name = os_update.PREFIX + profile
    with release_snapshot(crypto, public, trust, None, prefix=prefix,
                          repositories=None) as (release, snapshot):
        artifacts = {a['id']: a for a in release['artifacts']}
        record = artifacts.get(name)
        if record is None or record['target'] != target:
            raise SDKError('OS update profile is absent or differs from the configured target')
        os_update.descriptor_generation(record)
        # OS sets have versioned payload paths independent of the metadata directory.
        data = io.BytesIO()
        public.verify(_key(prefix, artifact_key(record, '')), record['size'], record['sha256'], sink=data)
        raw = data.getvalue()
        descriptor = os_update.read_descriptor(raw, record, artifacts)
        if descriptor['generation'] <= after:
            return descriptor, False
        with _artifact_destination(output) as (output, parent, directory, info):
            if os.path.lexists(output):
                raise SDKError('OS update output already exists; select a new directory')
            with tempfile.TemporaryDirectory(prefix='.os-update-', dir=parent) as temporary:
                staged = Path(temporary)
                for role, member in descriptor['sets'].items():
                    item = artifacts[member]
                    with (staged / (role + '.tar.xz')).open('xb') as stream:
                        public.verify(_key(prefix, artifact_key(item, '')), item['size'], item['sha256'], sink=stream)
                        stream.flush()
                        os.fsync(stream.fileno())
                write_new(staged / 'update.json', raw)
                for filename in ('current.p7m', 'release.p7m'):
                    write_new(staged / filename, (snapshot / filename).read_bytes())
                if not os.path.samestat(info, parent.stat()):
                    raise SDKError('OS update output directory changed during download')
                publish_directory_noreplace(staged, parent / output.name)
                os.fsync(directory)
    return descriptor, True
