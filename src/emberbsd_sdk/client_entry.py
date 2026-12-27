# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Route local application commands before importing network and release modules."""

import os
from pathlib import Path
import re
import subprocess
import sys

from .errors import SDKError
from .jsonio import read_json
from .client_config import load_config, validate_config

MANIFEST = 'share/emberbsd/bootstrap.json'


def check_prefix(root):
    if not re.fullmatch(r'[A-Za-z0-9_./-]+', str(root)):
        raise SDKError('SDK path must contain only letters, digits, _, ., / and - (Ports path contract)')


def _ready(root, metadata):
    if not metadata.get('initialized') or metadata.get('prefix') != str(root):
        return False
    # A writable installation can migrate once. Keep read-only clients usable.
    return metadata.get('package_trust') in ('sdk', 'owner') or not os.access(root, os.W_OK)


def initialize(root):
    root = root.resolve()
    check_prefix(root)
    state = root / 'var/sdk'
    if (root / 'var').is_symlink() or state.is_symlink():
        raise SDKError('unsafe SDK state directory')
    # The manifest is replaced atomically after binding. An initialized
    # installation also works when the SDK volume is mounted read-only.
    metadata = read_json(root / MANIFEST)
    if metadata.get('schema') == 'emberbsd.bootstrap.v1' and _ready(root, metadata):
        return metadata
    from .package_cache import directory_lock
    state.mkdir(parents=True, exist_ok=True)
    with directory_lock(state / 'bootstrap.lock'):
        metadata = read_json(root / MANIFEST)
        if metadata['schema'] != 'emberbsd.bootstrap.v1':
            raise SDKError('unsupported SDK bootstrap')
        if _ready(root, metadata):
            return metadata
        if (root / 'pkgdb').is_symlink() or not (root / 'pkgdb').is_dir():
            raise SDKError('unsafe SDK package database')
        from .bootstrap_bundle import _bind, configure_package_trust
        from .prefix_lock import writing
        with writing(root / 'pkgdb', allow_own_readers=False):
            if metadata.get('initialized') and metadata['prefix'] == str(root):
                from .jsonio import write_json
                metadata['package_trust'] = configure_package_trust(root)
                write_json(root / MANIFEST, metadata, exclusive=False)
                return metadata
            return _bind(root, metadata)


def client_main(argv=None):
    """The runtime Python selects its own prefix; no checkout or hidden config."""
    try:
        root = Path(sys.executable).resolve().parents[1]
        metadata = initialize(root)
        config = {'schema': 'emberbsd.sdk-client.v1', 'host_prefix': str(root),
                  'state_dir': str(root / 'var/sdk'), 'cache_dir': str(root / 'var/cache/packages'),
                  'https_ca': str(root / metadata['https_ca']),
                  'repositories': {metadata['repository']: {'host': metadata['host'],
                      'prefix': str(root), 'pkgdb': str(root / 'pkgdb')}}}
        return main(argv, default_config=config)
    except (SDKError, OSError, ValueError) as exc:
        print('ember-sdk: ' + str(exc), file=sys.stderr)
        return 1


def app_command(argv=None, *, default_config=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    offset = 2 if argv[:1] == ['--config'] else int(bool(argv and argv[0].startswith('--config=')))
    if argv[offset:offset+1] == ['app']:
        from . import app_cli
        if argv[offset+1:] in ([], ['--help'], ['-h']):
            app_cli._parser().print_help()
            return 0
        if len(argv) == offset + 3 and argv[-1] in ('--help', '-h'):
            app_cli._parser().parse_args(argv[offset+1:])
        # The dispatcher already located the sole global option. Leave
        # missing or malformed values to the CLI parser for diagnostics.
        if offset == 2 and argv[1] and not argv[1].startswith('-'):
            cfg = Path(argv[1])
        elif offset == 1:
            cfg = Path(argv[0].partition('=')[2])
        elif offset == 0 and default_config is not None:
            cfg = None
        else:
            import argparse
            select = argparse.ArgumentParser(prog='ember-sdk')
            select.add_argument('--config', type=Path, required=default_config is None)
            cfg = select.parse_args(argv[:offset]).config
        try:
            return app_cli.main(load_config(cfg) if cfg else validate_config(default_config), argv[offset+1:])
        except subprocess.CalledProcessError as exc:
            return exc.returncode
        except (SDKError, RuntimeError, OSError, ValueError) as exc:
            print(f'ember-sdk app: {exc}', file=sys.stderr)
            return 1


def _client_parser(*, require_config):
    import argparse
    groups = {
        'Packages': ('catalog', 'list', 'show', 'plan', 'install', 'installed', 'update',
                     'auto-update', 'cache-clean'),
        'Builds': ('source-plan', 'profile-plan', 'profile-build'),
        'Downloads': ('fetch-artifact', 'fetch-os-update'),
    }
    guide = ['Applications   ember-sdk app --help']
    guide.extend(f'{group:<14} {", ".join(commands)}' for group, commands in groups.items())
    parser = argparse.ArgumentParser(
        prog='ember-sdk', formatter_class=argparse.RawDescriptionHelpFormatter,
        description='Build applications and install SDK components.\n\n' + '\n'.join(guide))
    parser.add_argument('--config', type=Path, required=require_config)
    commands = [cmd for group in groups.values() for cmd in group]
    parser.add_argument('command', metavar='COMMAND', choices=[*commands, 'profile-node'])
    parser.add_argument('--artifact', help='select the exact signed artifact ID in current')
    parser.add_argument('--output', type=Path, help='local artifact file, or a new OS update directory')
    parser.add_argument('--os-profile', help='fetch-os-update: installed OS profile name')
    parser.add_argument('--after', type=int, help='fetch-os-update: stage a generation above this floor')
    parser.add_argument('--profile', type=Path, help='build profile for profile-plan and profile-build')
    parser.add_argument('--explain', action='store_true', help='profile-build: let Ninja explain each rebuild')
    parser.add_argument('--node', help=argparse.SUPPRESS)
    parser.add_argument('--key', help=argparse.SUPPRESS)
    parser.add_argument('--set', action='append', default=[], dest='sets')
    parser.add_argument('--package', action='append', default=[], dest='roots')
    parser.add_argument('--if-missing', action='store_true',
                        help='install packages or accepted sets only if something is absent locally')
    parser.add_argument('--dry-run', action='store_true',
                        help='cache-clean: estimate removable package and metadata bytes without changes')
    parser.add_argument('--target', help='also acquire the application sysroot for this target')
    parser.add_argument('--installed', action='store_true', help='plan updates for installed packages')
    parser.add_argument('--interval', type=float, help='seconds between auto-update attempts (default: 3600)')
    parser.add_argument('--state-dir', type=Path, help='read-only command state directory; does not change the configuration')
    parser.add_argument('--cache-dir', type=Path, help='read-only command cache directory; does not change the configuration')
    return parser


def main(argv=None, *, default_config=None):
    result = app_command(argv, default_config=default_config)
    if result is not None:
        return result
    args = _client_parser(require_config=default_config is None).parse_args(argv)
    from . import sdk_client
    return sdk_client.execute(args, default_config=default_config)
