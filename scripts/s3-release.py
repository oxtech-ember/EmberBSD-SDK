#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Publish signed releases to S3; read pinned release metadata through HTTPS."""

import argparse
from contextlib import ExitStack
from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from emberbsd_sdk.errors import SDKError
from emberbsd_sdk.jsonio import json_bytes
from emberbsd_sdk.package_publish import check_package_names
from emberbsd_sdk.release_delivery import _reuse_index, fetch_artifact, fetch_release, fetch_reused_package, publish_release
from emberbsd_sdk.release_s3 import HTTPStore, S3Store
from emberbsd_sdk.release_signing import ReleaseCrypto, SigningIdentity


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host-prefix', required=True)
    parser.add_argument('--tls-ca-file', type=Path, help='HTTPS trust bundle; separate from the release root')
    parser.add_argument('--https-proxy', help='explicit HTTP CONNECT proxy URL for HTTPS')
    parser.add_argument('--timeout', type=int, default=60, help='HTTPS socket timeout in seconds')
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('publish', 'fetch', 'fetch-artifact', 'fetch-reuse', 'check-package-names'):
        command = commands.add_parser(name)
        command.add_argument('--url', required=True, help='public HTTPS base URL, without S3 credentials')
        command.add_argument('--prefix', default='', help='optional repository key prefix, shared by S3 and HTTPS')
        command.add_argument('--channel', default='current', help='signed channel name (default: current)')
        command.add_argument('--trust-root', required=True, type=Path)
        if name in ('publish', 'check-package-names'):
            command.add_argument('--endpoint', help='defaults to EMBERBSD_S3_ENDPOINT')
            command.add_argument('--region', help='defaults to EMBERBSD_S3_REGION')
            command.add_argument('--bucket', help='defaults to EMBERBSD_S3_BUCKET')
        if name == 'publish':
            command.add_argument('release', type=Path, help='local release.p7m beside its payloads')
            command.add_argument('--signer-directory', required=True, type=Path)
            command.add_argument('--ttl', type=int, default=7 * 86400, help='channel lifetime in seconds')
            command.add_argument('--refresh', action='store_true', help='refresh expiry even for the same release')
            command.add_argument('--expected-current',
                                 help='refuse a changed current before uploading; SHA256 of current.p7m, or absent for an empty repository')
            command.add_argument('--reuse-current', action='store_true',
                                 help='reuse exact missing records from authenticated current (requires --expected-current)')
            command.add_argument('--retire-os-set', action='append', default=[], metavar='PROFILE:ID=SHA256',
                                 help='remove an exact detached legacy OS archive in a separate publication')
            command.add_argument('--withdraw-artifact', action='append', default=[], metavar='ID=SHA256',
                                 help='withdraw an exact current package or bootstrap and remove its object')
            command.add_argument('--previous-channel-time', type=int,
                                 help='publisher recovery only: authenticate the old channel at this past Unix time')
        elif name == 'check-package-names':
            command.add_argument('--repository', required=True, help='signed package repository ID')
            command.add_argument('--state', required=True, type=Path, help='prepared Ports order directory')
            command.add_argument('--history', action='append', default=[], type=Path, metavar='RELEASE.P7M',
                                 help='signed release used to identify previously withdrawn names')
        elif name == 'fetch':
            command.add_argument('--list-reuse-keys', action='store_true',
                                 help='write only the available target reuse keys, one per line')
            command.add_argument('--output', required=True, type=Path, help='new local metadata snapshot directory')
            command.add_argument('--repository', action='append', default=[])
        elif name == 'fetch-reuse':
            command.add_argument('--snapshot', required=True, type=Path, help='metadata snapshot from fetch')
            command.add_argument('--reuse-key', required=True, help='Ports reuse key of a target archive')
            command.add_argument('--output', required=True, type=Path, help='local archive file to create or replace')
        else:
            command.add_argument('--output', required=True, type=Path, help='local artifact file to create or replace')
            command.add_argument('--artifact', required=True, help='exact signed artifact ID')
    args = parser.parse_args(argv)
    if args.timeout <= 0:
        parser.error('--timeout must be positive')
    if args.command == 'fetch' and args.list_reuse_keys and args.repository:
        parser.error('--list-reuse-keys needs a complete snapshot')
    try:
        with ExitStack() as transports:
            crypto = ReleaseCrypto.from_prefix(args.host_prefix, packages=args.command == 'publish')
            public = transports.enter_context(HTTPStore(args.url, ca_file=args.tls_ca_file, proxy_url=args.https_proxy,
                                                          timeout=args.timeout))
            if args.command in ('publish', 'check-package-names'):
                store = transports.enter_context(S3Store.from_environment(
                    endpoint=args.endpoint, region=args.region, bucket=args.bucket, ca_file=args.tls_ca_file, proxy_url=args.https_proxy))
            if args.command == 'publish':
                identity = SigningIdentity(args.signer_directory / 'certificate.pem',
                                           args.signer_directory / 'private-key.pem')
                withdrawals = {}
                for value in args.withdraw_artifact:
                    artifact_id, separator, digest = value.partition('=')
                    if not separator or not artifact_id or not digest or artifact_id in withdrawals:
                        parser.error('--withdraw-artifact requires unique ID=SHA256 values')
                    withdrawals[artifact_id] = digest
                retirements = {}
                for value in args.retire_os_set:
                    profile, _, spec = value.partition(':')
                    artifact_id, _, digest = spec.partition('=')
                    if not profile or not artifact_id or not digest or artifact_id in retirements:
                        parser.error('--retire-os-set requires unique PROFILE:ID=SHA256 values')
                    retirements[artifact_id] = (profile, digest)
                value = publish_release(crypto, store, public, args.release, identity, args.trust_root,
                                        prefix=args.prefix, ttl=args.ttl, refresh=args.refresh,
                                        previous_channel_time=args.previous_channel_time,
                                        expected_current=args.expected_current,
                                        reuse_current=args.reuse_current, withdrawals=withdrawals,
                                        retire_os_sets=retirements, channel=args.channel)
            elif args.command == 'check-package-names':
                value = check_package_names(crypto, store, public, args.repository, args.state,
                                            args.trust_root, prefix=args.prefix, history=args.history,
                                            channel=args.channel)
            elif args.command == 'fetch':
                value = fetch_release(crypto, public, args.trust_root, args.output,
                                      prefix=args.prefix, repositories=args.repository, channel=args.channel)
                if args.list_reuse_keys:
                    for key in sorted(_reuse_index(value, args.output)):
                        print(key)
                    return 0
            elif args.command == 'fetch-reuse':
                value = fetch_reused_package(crypto, public, args.trust_root, args.snapshot,
                                             args.reuse_key, args.output, prefix=args.prefix,
                                             channel=args.channel)
                if value is None:
                    return 4  # No available package of the snapshot has this key.
            else:
                value = fetch_artifact(crypto, public, args.trust_root, args.output,
                                       args.artifact, prefix=args.prefix, channel=args.channel)
        sys.stdout.buffer.write(json_bytes(value))
        return 3 if args.command == 'check-package-names' and value['conflicts'] else 0
    except (SDKError, OSError, ValueError) as exc:
        print(f's3-release: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
