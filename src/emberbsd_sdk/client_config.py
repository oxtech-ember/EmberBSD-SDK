# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Read local client selections without loading the binary release tools."""

from pathlib import Path
import platform
import re

from .errors import SDKError
from .host_identity import native_cpu
from .jsonio import read_json

_ARCH = {'arm64': 'aarch64', 'amd64': 'x86_64'}


def _arch(value):
    return _ARCH.get(value, value)


_PKGPATH = re.compile(r"[A-Za-z0-9_+.-]+(?:/[A-Za-z0-9_+.-]+)+\Z")


def _parse_root(value, source):
    native = value.endswith("@native")
    pkgpath = value[:-7] if native else value
    if (not _PKGPATH.fullmatch(pkgpath) or
            any(part in (".", "..") for part in pkgpath.split("/"))):
        raise ValueError(f"{source}: unsafe versionless PKGPATH {value!r}")
    return pkgpath + ("@native" if native else "")


def install_mode(config):
    """Execution policy is distinct from the package's catalog identity."""
    mode = config.get('install_mode', 'sysroot' if config.get('target') else 'native')
    if (mode not in ('native', 'sysroot', 'native-stage') or
            (mode == 'sysroot' and not config.get('target')) or
            (mode == 'native-stage' and (not config.get('host') or config.get('target'))) or
            ('stage_root' in config and mode != 'native-stage') or
            (mode == 'native-stage' and 'sysroot' in config)):
        raise SDKError('invalid package install_mode')
    return mode


def target_sysroot(config):
    return install_mode(config) == 'sysroot'


def installation_root(config):
    """Return an explicit non-executing root, or None for a live prefix."""
    mode = install_mode(config)
    if mode == 'native':
        return None
    key = 'sysroot' if mode == 'sysroot' else 'stage_root'
    value = config.get(key)
    if not isinstance(value, str):
        raise SDKError(f'package installation requires absolute {key}')
    root = Path(value)
    if (not root.is_absolute() or '..' in root.parts or root.resolve() == Path('/')):
        raise SDKError(f'{key} must be an explicit non-root absolute directory')
    return root


def install_paths(config):
    prefix, database = Path(config['prefix']), Path(config['pkgdb'])
    if (not prefix.is_absolute() or not database.is_absolute() or
            '..' in prefix.parts or '..' in database.parts):
        raise SDKError('package prefix and database must be absolute normalized paths')
    root = installation_root(config)
    if root is not None:
        physical = (root / str(prefix).lstrip('/'), root / str(database).lstrip('/'))
        if any(not path.resolve().is_relative_to(root.resolve()) for path in physical):
            raise SDKError('package prefix or database escapes installation root')
        if install_mode(config) == 'native-stage':
            if prefix == Path('/'):
                raise SDKError('native SDK prefix must not be /')
            live = (prefix.resolve(), database.resolve())
            if any(path.resolve().is_relative_to(active) or active.is_relative_to(path.resolve())
                   for path in physical for active in live):
                raise SDKError('native stage must not overlap its live prefix or database')
        return physical
    if config.get('target'):
        from .package_install import _native_target
        _native_target(config)
    if prefix == Path('/'):
        raise SDKError('native SDK prefix must not be /')
    return prefix, database


def require_exact_repository(catalog, cfg):
    """Check a catalog with an exact prefix against its client configuration.

    The configuration states the prefix to install into. The catalog states the
    one prefix its packages are built for. On NetBSD the host label must also be
    the label of the running OS, as for a native target. Other catalogs are
    not checked here.
    """
    exact = catalog.get('exact_prefix')
    if exact is None:
        return
    if cfg.get('prefix') != exact:
        raise SDKError(f"repository {catalog['repository']} is built for the prefix {exact}, not {cfg.get('prefix')}")
    if platform.system() == 'NetBSD':
        from .package_install import native_abi
        if (cfg.get('host') or {}).get('abi') != native_abi(platform.release()):
            raise SDKError('exact-prefix host repository ABI differs from this running OS')


def load_config(path):
    return validate_config(read_json(path))


def validate_config(value):
    if value.get('schema') != 'emberbsd.sdk-client.v1':
        raise SDKError('unsupported SDK client configuration')
    for key in ('host_prefix', 'cache_dir', 'state_dir'):
        if not isinstance(value.get(key), str) or not Path(value[key]).is_absolute():
            raise SDKError(f'configuration requires absolute {key}')
    repositories = value.get('repositories')
    if not isinstance(repositories, dict) or not repositories:
        raise SDKError('configuration requires explicit platform repositories')
    targets = 0
    for name, cfg in repositories.items():
        if bool(cfg.get('host')) == bool(cfg.get('target')):
            raise SDKError(f'{name}: select exactly one host or target platform')
        install_paths(cfg)
        if cfg.get('host'):
            host = cfg['host']
            if host['os'] != platform.system() or _arch(host['arch']) != _arch(native_cpu()):
                raise SDKError('native repository differs from this host platform')
        else:
            targets += 1
            if not isinstance(cfg.get('os_version'), str):
                raise SDKError('target installation requires pkg_tools os_version')
    if value.get('source') and targets > 1:
        raise SDKError('one Ports build configuration selects one target; use a configuration per target')
    return value
