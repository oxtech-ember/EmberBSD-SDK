#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Maintainer-only: add the delta records of OS sets to a release draft.

For each --delta ID=OLD[,OLDER] the script runs the delta tool of EmberBSD
(usr.sbin/ember-update/tools/ember-set-delta.py) on the archive of the set ID
in the draft.  OLD and OLDER are the archives of the same set in the two
previous releases, the newest first.  The script writes the index and the pack
next to the archive and adds them to the draft.  It does not publish.
"""

import argparse
import subprocess
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from emberbsd_sdk.errors import SDKError
from emberbsd_sdk.jsonio import json_bytes, loads_json, read_json
from emberbsd_sdk import os_update
from emberbsd_sdk.release_catalog import file_reference, local_artifact

SUFFIX = '.tar.xz'


def add_delta(draft, directory, tool, name, olds):
    artifacts = {item['id']: item for item in draft['artifacts']}
    member = artifacts.get(name)
    if (member is None or member['kind'] != 'os-set' or member['depends'] or
            not member['path'].endswith(SUFFIX)):
        raise SDKError(f'expected an OS set archive in the draft: {name}')
    if any(other in artifacts for other in os_update.delta_names(name)):
        raise SDKError(f'the draft already has delta records: {name}')
    archive = local_artifact(directory, member['path'])
    paths = [member['path'][:-len(SUFFIX)] + suffix.replace('-delta-', '.delta-')
             for suffix in os_update.DELTA]
    outputs = [archive.parent / Path(path).name for path in paths]
    if any(output.exists() for output in outputs):
        raise SDKError(f'delta output already exists: {name}')
    command = [sys.executable, '-I', str(tool), str(archive), '--index', str(outputs[0]),
               '--pack', str(outputs[1])]
    for old in olds:
        command += ['--old', str(old)]
    result = subprocess.run(command, capture_output=True, check=False)
    if result.returncode:
        raise SDKError(f'delta tool failed for {name}: {result.stderr.decode(errors="replace").strip()}')
    description = loads_json(result.stdout)
    unpacked = (description['index']['unpacked_size'], 0)
    for artifact_id, path, output, size in zip(os_update.delta_names(name), paths, outputs, unpacked):
        draft['artifacts'].append(dict(
            id=artifact_id, path=path, kind='os-set', host=None, target=member['target'],
            unpacked_size=size, depends=[], licenses=member['licenses'],
            **file_reference(output)))
    return description


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('draft', type=Path, help='release draft JSON; the script rewrites it')
    parser.add_argument('--directory', required=True, type=Path, help='payload root of the draft')
    parser.add_argument('--tool', required=True, type=Path, help='ember-set-delta.py')
    parser.add_argument('--delta', required=True, action='append', metavar='ID=OLD[,OLDER]',
                        help='OS set ID and the earlier archives of that set, newest first')
    args = parser.parse_args(argv)
    try:
        draft = read_json(args.draft)
        for item in args.delta:
            name, separator, olds = item.partition('=')
            olds = [Path(old).resolve(strict=True) for old in olds.split(',') if old]
            if not separator or not olds:
                raise SDKError(f'expected ID=OLD[,OLDER]: {item}')
            add_delta(draft, args.directory, args.tool.resolve(strict=True), name, olds)
            print(f'{name}: added delta records')
        args.draft.write_bytes(json_bytes(draft))
    except (OSError, SDKError) as exc:
        print(f'os-delta: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
