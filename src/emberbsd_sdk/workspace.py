# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Target layout v2 and read-only legacy inspection. No ABI qualification."""

import os
import stat
import importlib.util
import re
import fcntl
from pathlib import Path
from .errors import SDKError
from .jsonio import read_json, write_json
from .paths import canonical_existing, entry, path_string, real_directory
from .targets import BUILD_TARGETS, target_definition

REQUIRED = ('obj', 'sysroot', 'packages')
DIRECTORIES = (*REQUIRED, 'receipts')
MANIFEST_NAME = '.prebuild-sdk.json'
INCOMPLETE_NAME = '.prebuild-sdk.incomplete'
MAX_MANIFEST = 4096
MANIFEST = dict(format='emberbsd-prebuild-sdk-layout', version=1, scope='workspace-layout', directories=list(DIRECTORIES))


def writable_directory(path):
    """Check the nearest existing ancestor without creating the requested tree."""
    path = Path(path).absolute()
    while not path.exists():
        path = path.parent
    return path.is_dir() and os.access(path, os.W_OK | os.X_OK)


CCACHE_MAXSIZE = '20G'


def ccache_directory(prefix, fallback):
    """Give manual maintenance the SDK limit without changing a user's file."""
    cache = Path(cache_root(prefix, fallback=fallback)) / 'ccache'
    config = cache / 'ccache.conf'
    if not config.exists():
        try:
            cache.mkdir(parents=True, exist_ok=True)
            with config.open('x', encoding='ascii') as stream:
                stream.write(f'max_size = {CCACHE_MAXSIZE}\n')
        except FileExistsError:
            pass
        except OSError as exc:
            raise SDKError(f'cannot initialize compiler cache {cache}: {exc}') from exc
    return str(cache)


def ccache_environment(base, namespace, *, compiler_check='content'):
    """Give direct Clang and the Ports wrappers one shared cache policy."""
    return dict(CCACHE_COMPILERTYPE='clang', CCACHE_MAXSIZE=CCACHE_MAXSIZE,
                CCACHE_NAMESPACE=namespace, CCACHE_COMPILERCHECK=compiler_check,
                CCACHE_NOHASHDIR='true', CCACHE_BASEDIR=str(base))


def cache_root(host_prefix, *, fallback=None):
    """Share build data under the selected writable SDK, or on an explicit volume."""
    selected = os.environ.get('EMBERBSD_CACHE_ROOT')
    if selected is None:
        selected = str(Path(host_prefix) / 'var/cache')
        if fallback is not None and not writable_directory(Path(selected) / 'ccache'):
            selected = str(fallback)
    if not Path(selected).is_absolute() or '..' in Path(selected).parts:
        raise SDKError('EMBERBSD_CACHE_ROOT must be absolute and normalized')
    return str(Path(selected))


def compile_cache(native, base, namespace, *, compiler_check='content'):
    """Return the selected SDK launcher and environment, if installed."""
    from .host_prefix import validate_host_executable
    root = Path(native.bundle_root)
    launcher = root / 'bin/ccache'
    if not launcher.is_file():
        return None
    validate_host_executable(str(root), str(launcher), native.host, search_path=native.path)
    cache = ccache_directory(root, Path.home() / '.cache/emberbsd')
    env = ccache_environment(base, namespace, compiler_check=compiler_check)
    env['CCACHE_DIR'] = cache
    return str(launcher), env


def os_compile_environment(native, env, source, namespace, *, objects=None, compiler_check='content'):
    """Share target objects across reproducible builds of the same source tree."""
    cache = compile_cache(native, source, namespace, compiler_check=compiler_check)
    if cache is None:
        return env
    launcher, settings = cache
    # Keep ccache's directory check. Clang's debug maps identify the
    # logical working directory. Do not rewrite unrelated host paths.
    settings = dict(settings, CCACHE_BASEDIR='')
    settings.pop('CCACHE_NOHASHDIR', None)
    if objects and os.path.isabs(objects) and os.path.isabs(source):
        roots = (os.fspath(source), os.fspath(objects))
        relative = os.path.relpath(source, objects)
        if relative.split(os.sep)[0] == '..' and all(os.pathsep not in p and p != '/' for p in roots):
            settings.update(CCACHE_BASEDIR=os.pathsep.join(roots), EMBER_CCACHE_SRC_FROM_OBJ=relative)
    return dict(env, EMBER_CCACHE=launcher, **settings)


def pkgsrc_export_root(host_prefix, *, configured=None, source_pkgsrc=None):
    """Select the shared stage root used by profile and release producers.

    source_pkgsrc, when present, names ROOT/FINGERPRINT/pkgsrc. Keeping that
    relationship prevents the client and OS builders from exporting copies.
    """
    root = None
    if source_pkgsrc is not None:
        tree = Path(source_pkgsrc)
        if not tree.is_absolute() or tree.name != 'pkgsrc' or not re.fullmatch(r'[0-9a-f]{64}', tree.parent.name):
            raise SDKError('source.pkgsrc must name a shared export ROOT/FINGERPRINT/pkgsrc')
        root = tree.parent.parent
    if configured is not None:
        selected = Path(configured)
        if not selected.is_absolute():
            raise SDKError('build.pkgsrc_export_root must be absolute')
        if root is not None and os.path.normpath(str(selected)) != os.path.normpath(str(root)):
            raise SDKError('build.pkgsrc_export_root differs from the export selected by source.pkgsrc')
        root = selected
    if root is None:
        root = Path(cache_root(host_prefix)) / 'pkgsrc-export'
    if not root.is_absolute():
        raise SDKError('shared pkgsrc export root must be absolute')
    if os.path.lexists(root) and root.is_symlink():
        raise SDKError('shared pkgsrc export root must not be a symlink')
    return str(root)


def pkgsrc_export_stage(root, fingerprint, source_pkgsrc=None):
    """Return ROOT/FINGERPRINT, refusing a second stage before it is created."""
    if not isinstance(fingerprint, str) or not re.fullmatch(r'[0-9a-f]{64}', fingerprint):
        raise SDKError('invalid shared pkgsrc export fingerprint')
    root = Path(root)
    if not root.is_absolute():
        raise SDKError('shared pkgsrc export root must be absolute')
    stage = root / fingerprint
    if source_pkgsrc is not None and os.path.normpath(str(stage / 'pkgsrc')) != os.path.normpath(str(source_pkgsrc)):
        raise SDKError('source.pkgsrc does not select the current shared export fingerprint')
    return str(stage)


def _export_identity(stage, ports_root):
    identity = Path(ports_root) / 'scripts/pkgsrc-source-identity.py'
    if not identity.is_file():
        raise SDKError('Ports source lacks the shared pkgsrc export identity helper')
    name = f'_emberbsd_pkgsrc_identity_{os.getpid()}_{id(stage)}'
    spec = importlib.util.spec_from_file_location(name, identity)
    if spec is None or spec.loader is None:
        raise SDKError('cannot load the shared pkgsrc export identity helper')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def lock_source_query(pkgsrc, ports_root, stack):
    """Protect a read-only make query against removal of a shared export."""
    tree = Path(pkgsrc).resolve()
    stage = tree.parent
    receipt = stage / 'pkgsrc-export.json'
    if not receipt.is_file() and not (tree.name == 'pkgsrc' and re.fullmatch('[0-9a-f]{64}', stage.name)):
        return ()
    descriptor = _export_identity(stage, ports_root).open_stage_lock(stage, fcntl.LOCK_SH)
    stack.callback(os.close, descriptor)
    if not receipt.is_file():
        raise SDKError('the selected Ports export is no longer available')
    return (descriptor,)


def hold_shared_pkgsrc_export(stage, ports_root, sdk_source, git, patch, *, verification=None, sources=None):
    """Verify the selected Ports export and return its held shared-lock fd."""
    module = _export_identity(stage, ports_root)
    stage = Path(stage)
    descriptor = None
    try:
        descriptor = module.open_stage_lock(stage, fcntl.LOCK_SH)
        if verification is not None and verification.profile_cache is not None:
            # Check the receipt and the tree pin under the shared lock. Only
            # the computation of the expected Git identity can be reused.
            receipt = module.read_shared_export(stage)
            revisions = [sources[name]['commit'] for name in ('ports', 'sdk')]
            expected = verification.query(
                'export-inputs', [str(stage), str(ports_root), str(sdk_source), *revisions],
                [git, patch], lambda: module.export_identity(ports_root, git, sdk_source, patch))
            if not module.equivalent_export_inputs(receipt['identity'], expected):
                raise ValueError('shared pkgsrc export was made from different inputs')
            result = stage / 'pkgsrc'
        else:
            result = module.verify_shared_export(stage, str(Path(ports_root)), str(Path(git)),
                                                 str(Path(sdk_source)), str(Path(patch)))
    except (OSError, ValueError, KeyError, TypeError, SDKError) as exc:
        if descriptor is not None:
            os.close(descriptor)
        raise SDKError(f'shared pkgsrc export identity or lock check failed: {exc}') from exc
    return descriptor, str(result)


def release_shared_pkgsrc_export(descriptor):
    """Release a descriptor returned by hold_shared_pkgsrc_export."""
    try:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def target_manifest(target):
    definition = target_definition(target, BUILD_TARGETS)
    return MANIFEST | dict(version=2, target=target, triplet=definition['triplet'])


def read_manifest(path):
    value = read_json(path, max_bytes=MAX_MANIFEST, max_depth=8)
    if not isinstance(value, dict) or type(value.get('version')) is not int:
        raise SDKError(f'unsupported or malformed layout manifest: {path}')
    expected = MANIFEST if value['version'] == 1 else target_manifest(value.get('target'))
    if value != expected:
        raise SDKError(f'unsupported or malformed layout manifest: {path}')
    return value


def inspect_layout(root):
    try:
        logical = path_string(root)
        canonical = canonical_existing(logical)
        identity = real_directory(canonical)
        marker = os.path.join(canonical, INCOMPLETE_NAME)
        if entry(marker) is not None:
            raise SDKError(f'incomplete workspace creation: {marker}')
        paths = {}
        for name in REQUIRED:
            child = os.path.join(canonical, name)
            real_directory(child)
            paths[name] = child
        receipts = os.path.join(canonical, 'receipts')
        paths['receipts'] = None
        if entry(receipts) is not None:
            real_directory(receipts)
            paths['receipts'] = receipts
        manifest = os.path.join(canonical, MANIFEST_NAME)
        managed = entry(manifest) is not None
        metadata = {}
        if managed:
            metadata = read_manifest(manifest)
            if paths['receipts'] is None:
                raise SDKError('managed layout has no receipts directory')
        current = real_directory(canonical)
        if canonical_existing(logical) != canonical or (identity.st_dev, identity.st_ino) != (current.st_dev, current.st_ino):
            raise SDKError('workspace root changed during inspection')
        return dict(format='emberbsd-prebuild-sdk-inspection', version=1, scope='workspace-layout', logical_root=logical, canonical_root=canonical, structural_status='managed' if managed else 'adoptable-existing', qualification='not-assessed', not_checked=['ABI', 'ELF', 'compiler', 'sysroot-cohort', 'packages', 'SDK-release'], manifest=manifest if managed else None, directories=paths, layout_version=metadata.get('version'), target=metadata.get('target'), triplet=metadata.get('triplet'), target_status='declared' if metadata.get('version') == 2 else 'unknown')
    except OSError as exc:
        raise SDKError(str(exc)) from exc


def require_target(layout, target):
    definition = target_definition(target, BUILD_TARGETS)
    if layout['layout_version'] != 2 or layout['target'] is None:
        raise SDKError('workspace target is unknown; create a new target workspace; legacy migration is separate')
    if layout['target'] != target or layout['triplet'] != definition['triplet']:
        raise SDKError(f'workspace target mismatch: declared {layout["target"]}, requested {target}')


def create(root, adopt=None, *, target=None):
    try:
        if adopt is None or target is not None:
            target_definition(target, BUILD_TARGETS)
        logical = path_string(root)
        canonical_existing(os.path.dirname(logical))
        if adopt is not None:
            return adopt_layout(logical, adopt, target=target)
        os.mkdir(logical)
        marker = os.path.join(logical, INCOMPLETE_NAME)
        with open(marker, 'xb') as handle:
            handle.write(b'workspace creation is incomplete\n')
        for name in DIRECTORIES:
            os.mkdir(os.path.join(logical, name))
        write_json(os.path.join(logical, MANIFEST_NAME), target_manifest(target))
        os.unlink(marker)
        return inspect_layout(logical)
    except OSError as exc:
        raise SDKError(str(exc)) from exc


def adopt_layout(logical, existing, *, target=None):
    source = path_string(existing)
    real_directory(source)
    source_layout = inspect_layout(source)
    if target is not None:
        require_target(source_layout, target)
    expected = source_layout['canonical_root']
    try:
        os.symlink(expected, logical)
    except NotImplementedError as exc:
        raise SDKError(f'symbolic-link adoption is unavailable: {exc}') from exc
    except FileExistsError:
        info = entry(logical)
        if info is None or not stat.S_ISLNK(info.st_mode) or canonical_existing(logical) != expected:
            raise SDKError(f'destination is not an alias to the requested workspace: {logical}')
    result = inspect_layout(logical)
    if result['canonical_root'] != expected:
        raise SDKError('alias target changed during adoption')
    if target is not None:
        require_target(result, target)
    return result
