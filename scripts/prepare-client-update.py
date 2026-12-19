#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Prepare one Darwin client and a matching bootstrap from a signed SDK snapshot."""

import argparse
import hashlib
import io
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from emberbsd_sdk.bootstrap_bundle import MANIFEST, _check_archive_tokens
from emberbsd_sdk.client_bundle import package_client
from emberbsd_sdk.errors import SDKError
from emberbsd_sdk.host_prefix import load_host_prefix
from emberbsd_sdk.jsonio import json_bytes, loads_json, write_json
from emberbsd_sdk.publication import publish_directory_noreplace
from emberbsd_sdk.release_catalog import file_reference, local_artifact, parse_channel, parse_release
from emberbsd_sdk.release_delivery import CHANNEL, _check
from emberbsd_sdk.release_signing import ReleaseCrypto

CLIENT = 'share/emberbsd/ember-sdk.pyz'
CLIENT_ID = 'bootstrap-darwin-arm64-client'


def replace_client(archive, output, host, client, forbidden):
    """Copy the qualified runtime without extracting it or running its hooks."""
    seen = set()
    expected = actual = None
    total = 0
    with tarfile.open(archive, 'r:gz') as source, tarfile.open(output, 'x:gz', compresslevel=6) as dest:
        for member in source:
            path = member.name.removeprefix('ember-sdk/')
            stream = source.extractfile(member) if member.isfile() else None
            if path in (CLIENT, MANIFEST):
                if path in seen or stream is None or member.name != 'ember-sdk/' + path:
                    raise SDKError('invalid or duplicate client member in bootstrap')
                seen.add(path)
                if path == MANIFEST:
                    meta = loads_json(stream.read())
                    if (meta['schema'] != 'emberbsd.bootstrap.v1' or meta['initialized'] or
                            meta['host'] != host or meta['repository'] != 'darwin-arm64'):
                        raise SDKError('expected an uninitialized Darwin bootstrap')
                    expected = meta['client_sha256']
                    meta['client_sha256'] = hashlib.sha256(client).hexdigest()
                    payload = json_bytes(meta)
                else:
                    actual = hashlib.file_digest(stream, 'sha256').hexdigest()
                    payload = client
                stream = io.BytesIO(payload)
                member.size = len(payload)
                member.pax_headers.pop('size', None)
            dest.addfile(member, stream)
            if member.isfile():
                total += member.size
    if actual is None or actual != expected:
        raise SDKError('missing or inconsistent original bootstrap client')
    _check_archive_tokens(output, forbidden)
    return total


def sdk_revision():
    root = Path(__file__).resolve().parents[1]
    git = ['git', '-C', str(root)]
    if subprocess.check_output(git + ['status', '--porcelain', '--untracked-files=all']):
        raise SDKError('use a clean SDK checkout for a client release')
    return subprocess.check_output(git + ['rev-parse', 'HEAD'], text=True).strip()


def prepare(args):
    with tempfile.TemporaryDirectory(dir=args.output.parent, prefix='.client-update-') as staging:
        output = Path(staging) / 'release'
        expected = prepare_directory(args, output)
        publish_directory_noreplace(output, args.output)
    print('Expected current SHA256', expected)


def prepare_directory(args, output):
    if not re.fullmatch(r'[0-9]+(?:\.[0-9]+)+', args.version):
        raise SDKError('use a numeric client version with dots')
    crypto = ReleaseCrypto(load_host_prefix(args.host_prefix, required_roles=('openssl',)))
    channel = (args.snapshot / 'current.p7m').read_bytes()
    pointer = parse_channel(crypto.verify_cms(channel, args.trust_root), args.channel)
    envelope = (args.snapshot / 'release.p7m').read_bytes()
    _check(envelope, pointer['release'])
    draft = parse_release(crypto.verify_cms(envelope, args.trust_root))
    if draft['release_id'] != pointer['release']['id']:
        raise SDKError('channel and release identities differ')
    records = draft['artifacts']
    matches = [item for item in records if item['kind'] == 'bootstrap' and
               item['host']['os'] == 'Darwin' and item['host']['arch'] == 'arm64' and
               item['host']['runtime'] == 'libSystem' and item['path'].endswith('.tar.gz')]
    if len(matches) != 1:
        raise SDKError('select a release with one Darwin arm64 runtime')
    runtime = matches[0]
    # The caller can refresh the download while this update is in progress.
    # Verify and consume the same private copy.
    original = output.parent / 'runtime.tar.gz'
    shutil.copyfile(args.archive, original)
    if file_reference(original) != {k: runtime[k] for k in ('size', 'sha256')}:
        raise SDKError('bootstrap archive differs from the signed snapshot')
    base = 'ember-sdk-darwin-arm64-' + args.version
    filename = base + '.tar.gz'
    if any(Path(item['path']).name in (filename, base + '.pyz') for item in records):
        raise SDKError('select a new client version')
    revision = sdk_revision()
    draft['created_at'] = int(time.time())
    draft['release_id'] = base + '-' + revision[:12]
    draft['sources']['sdk'] = revision
    output.mkdir(mode=0o700)
    for item in records:
        if item['kind'] == 'package-index':
            source = local_artifact(args.snapshot, item['path'])
            contents = source.read_bytes()
            _check(contents, item)
            target = output / item['path']
            target.parent.mkdir(exist_ok=True, parents=True)
            target.write_bytes(contents)
    directory = output / 'bootstrap/darwin-arm64'
    directory.mkdir(parents=True)
    pyz = directory / (base + '.pyz')
    package_client(pyz, bootstrap=True)
    archive = directory / filename
    size = replace_client(original, archive, runtime['host'], pyz.read_bytes(), args.forbid_prefix)
    runtime.update(path=archive.relative_to(output).as_posix(), unpacked_size=size, **file_reference(archive))
    records[:] = [a for a in records if a['id'] != CLIENT_ID]
    records.append(dict(id=CLIENT_ID, kind='bootstrap', path=pyz.relative_to(output).as_posix(),
                        host=dict(runtime['host'], runtime='python3.15'), target=None,
                        unpacked_size=pyz.stat().st_size, depends=[], licenses=['2-clause-bsd'],
                        **file_reference(pyz)))
    parse_release(json_bytes(draft))
    for item in records:
        del item['size'], item['sha256']
    write_json(output / 'draft.json', draft)
    return hashlib.sha256(channel).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host-prefix', required=True)
    parser.add_argument('--trust-root', required=True, type=Path)
    parser.add_argument('--snapshot', type=Path, required=True, help='full signed s3-release.py fetch directory')
    parser.add_argument('--archive', type=Path, required=True, help='matching unmodified Darwin bootstrap archive')
    parser.add_argument('--version', required=True)
    parser.add_argument('--channel', default=CHANNEL, help='signed channel of the snapshot (default: current)')
    parser.add_argument('--output', type=Path, required=True, help='new sparse release directory')
    parser.add_argument('--forbid-prefix', action='append', default=[], required=True)
    try:
        prepare(parser.parse_args())
    except (SDKError, OSError, ValueError, KeyError, tarfile.TarError, subprocess.CalledProcessError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()
