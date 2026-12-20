# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Compose an application sysroot from pinned EmberBSD sets and a Ports runtime."""

import importlib.util
import hashlib
from pathlib import Path
import platform
import shutil
import tempfile

from . import inventory, jsonio, llvm_runtime, llvm_runtime_install, sysroot_transfer as transfer
from .errors import SDKError
from .target_toolchain import CLANG_BINARIES, validate_clang_identity
from .targets import target_definition


def _select_sets(directory, pinned):
    """Check base and comp in directory against their (size, SHA256) pins."""
    selected = {}
    for name in ('base.tar.xz', 'comp.tar.xz'):
        size, digest = pinned[name]
        transfer._digest(digest)
        path = directory / name
        size = path.stat().st_size if size is None else size
        if type(size) is not int or path.stat().st_size != size or inventory.sha256_file(path) != digest:
            raise SDKError('release set size or SHA256 mismatch: ' + name)
        selected[name] = dict(size=size, sha256=digest)
    return selected


def _runtime_identity(sdk_receipt, target):
    try:
        runtime = sdk_receipt['signature']['runtime']['manifest']
        llvm_runtime.validate_identity(runtime, target=target,
                                       required_components=llvm_runtime.FULL_COMPONENTS)
    except (KeyError, TypeError) as exc:
        raise SDKError('release lacks its LLVM runtime identity') from exc
    return runtime


def build_inputs(sets, receipt, pins, target):
    """Pin published sets to the receipt of the OS build that made them.

    This serves a target without a release kit.  The composer then compares each
    runtime file of the sets with the inventory in the receipt.
    """
    sets = Path(transfer._directory(sets))
    data = transfer._read(Path(receipt), transfer.MAX_MANIFEST)
    record = jsonio.loads_json(data, max_bytes=transfer.MAX_MANIFEST)
    try:
        if (record['format'] != 'emberbsd-os-release-build' or
                record['qualification'] != 'built-and-inspected' or
                record['signature']['target'] != target_definition(target)):
            raise SDKError('select a completed OS build receipt of this target')
        revision = transfer._digest(record['sources']['os']['commit'], 40)
    except (KeyError, TypeError) as exc:
        raise SDKError('select a completed OS build receipt of this target') from exc
    selected = _select_sets(sets, {name: (None, pins.get(name)) for name in ('base.tar.xz', 'comp.tar.xz')})
    outputs = record.get('outputs')
    if not isinstance(outputs, dict) or any(
            outputs.get(f'release/evbarm-{target}/binary/sets/{name}') != row['sha256']
            for name, row in selected.items()):
        raise SDKError('release sets differ from the build receipt outputs')
    return (sets, revision, selected, _runtime_identity(record, target),
            dict(build_receipt_sha256=hashlib.sha256(data).hexdigest()))


def release_inputs(kit, pin, target):
    """Read only the pinned set contract, not historical producer host bindings."""
    kit = Path(transfer._directory(kit))
    transfer._digest(pin)
    data = transfer._read(kit / 'manifest.json', transfer.MAX_MANIFEST)
    if hashlib.sha256(data).hexdigest() != pin:
        raise SDKError('release manifest SHA256 mismatch')
    manifest = jsonio.loads_json(data, max_bytes=transfer.MAX_MANIFEST)
    if (manifest.get('repository') != 'oxtech-ember/EmberBSD' or
            manifest.get('architecture') != target):
        raise SDKError('select matching EmberBSD release sets')
    revision = transfer._digest(manifest.get('source_commit'), 40)
    pinned = {}
    for name in ('base.tar.xz', 'comp.tar.xz'):
        matches = [item for item in manifest.get('files', []) if item.get('name') == name]
        if len(matches) != 1:
            raise SDKError('release must contain one ' + name)
        if type(matches[0].get('size')) is not int:
            raise SDKError('release set size or SHA256 mismatch: ' + name)
        pinned[name] = (matches[0]['size'], matches[0].get('sha256'))
    selected = _select_sets(kit, pinned)
    try:
        sdk_receipt = manifest['build_profile']['sdk_receipt']
    except (KeyError, TypeError) as exc:
        raise SDKError('release lacks its LLVM runtime identity') from exc
    return kit, revision, selected, _runtime_identity(sdk_receipt, target), dict(manifest_sha256=pin)


def _copy_base(base, destination, old_runtime):
    # Remove only the old runtime's declared aliases, in our disposable copy.
    aliases = llvm_runtime_install.validate_base_aliases(base, old_runtime)
    for name in aliases:
        (base / name).unlink()
    shutil.rmtree(base / 'usr/include/c++')
    destination.mkdir()
    # usr/share/emberbsd/ports names the Ports sources the base was built
    # from: Ports builtin checks (editline, elftoolchain) accept a base
    # library only with its marker, and refuse to build a second provider.
    for name in ('lib', 'usr/include', 'usr/lib', 'usr/share/legal', 'usr/share/emberbsd/ports'):
        source = base / name
        if source.exists():
            shutil.copytree(source, destination / name, symlinks=True)
    loader = destination / 'libexec/ld.elf_so'
    loader.parent.mkdir()
    shutil.copy2(base / 'libexec/ld.elf_so', loader, follow_symlinks=False)


def compose(kit, output, *, manifest_sha256=None, runtime_stage, ports_source, target, compiler,
            sdk_revision, build_receipt=None, set_pins=None):
    """Export selected base files and a freshly verified runtime without rebuilding libc."""
    definition = target_definition(target)
    validate_clang_identity(compiler, definition['triplet'])
    transfer._digest(sdk_revision, 40)
    output = transfer._new_path(output)
    if (build_receipt is None) == (manifest_sha256 is None):
        raise SDKError('select a release kit pin or an OS build receipt')
    kit, revision, sets, old_runtime, origin_pin = (
        release_inputs(kit, manifest_sha256, target) if build_receipt is None else
        build_inputs(kit, build_receipt, set_pins or {}, target))
    extractor = Path(ports_source) / 'profiles/common-build-tools/cross/sysroot_archive.py'
    spec = importlib.util.spec_from_file_location('emberbsd_ports_sysroot_archive', extractor)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with tempfile.TemporaryDirectory(prefix='.sysroot-compose-', dir=Path(output).parent) as temporary:
        base, tree = Path(temporary) / 'base', Path(temporary) / 'sysroot'
        module.extract([kit / name for name in sets], base)
        if runtime_stage is None:
            stage = base
            runtime = llvm_runtime.validate_install(base, old_runtime, target=target)
            runtime_digest = hashlib.sha256(jsonio.json_bytes(runtime)).hexdigest()
        else:
            stage = Path(transfer._directory(runtime_stage))
            runtime = llvm_runtime.validate_stage(stage, target=target,
                required_components=llvm_runtime.FULL_COMPONENTS, base=base)
            runtime_digest = inventory.sha256_file(stage / 'runtime.json')
        # The OS builder can reuse an installed runtime from an earlier revision.
        # Only a separate replacement must name the exact release base.
        if (runtime['llvm_version'] != compiler['version'] or
                (runtime_stage is not None and runtime['base']['os_revision'] != revision)):
            raise SDKError('runtime differs from release base or selected compiler')
        _copy_base(base, tree, old_runtime)
        shutil.copytree(stage / runtime['prefix'], tree / runtime['prefix'], symlinks=True)
        llvm_runtime_install.install_base_aliases(tree, runtime)
        compact_compiler = dict(family='clang', version=compiler['version'], triplet=definition['triplet'],
            binaries={name: compiler['binaries'][name]['sha256'] for name in CLANG_BINARIES})
        sources = dict(os=revision, ports=runtime['recipe']['ports_revision'], sdk=sdk_revision)
        origin = dict(format='emberbsd-sysroot-composition', version=1, target=target, sources=sources,
            base=dict(origin_pin, sets=sets),
            extractor_sha256=inventory.sha256_file(extractor), compiler=compact_compiler,
            runtime_sha256=runtime_digest,
            execution_acceptance='not-assessed')
        origin_path = tree / 'usr/share/emberbsd/sysroot-origin.json'
        origin_path.parent.mkdir(parents=True, exist_ok=True)
        jsonio.write_json(origin_path, origin)
        rows = inventory.sysroot(tree, definition['elf'])
        prefix = runtime['prefix']
        record = dict(manifest=runtime, root_mode=rows[prefix]['mode'],
            inventory={name[len(prefix)+1:]: row for name, row in rows.items() if name.startswith(prefix + '/')})
        provenance = dict(sources=sources, build_host=platform.system().lower() + '-' + platform.machine(),
            compiler=compact_compiler, runtime_sha256=transfer._hash_json(record), base_cxx='libcxx',
            build_context_sha256=transfer._hash_json(origin), build_receipt_sha256=transfer._hash_json(origin))
        return transfer._export_tree(str(tree), output, target=target, rows=rows,
                                     provenance=provenance, runtime=record)
