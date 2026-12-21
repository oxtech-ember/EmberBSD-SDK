# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
# Origin: EmberBSD (AI-assisted).
"""Build profiles and the build plan of a profile.

A profile selects a platform, an OS composition and Ports roots. It contains
no paths and no versions. The plan finds the closure of a profile and writes
one document: the nodes, their input keys, the reasons that include them and
a decision for each node. The plan does not build and does not write build
results. The OS supplies the dependency facts: the makefile guards of its
prepared sources, its native-tool contract and ember/shared-sources.json.
"""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile

from . import build_diagnostics, libedit, paths, prepared_sources, process
from .graph import dependency_waves
from .errors import CommandError, SDKError
from .jsonio import json_bytes, loads_json, read_json, write_json
from .targets import BUILD_TARGETS, target_definition

PROFILE_SCHEMA = 'emberbsd.build-profile.v1'
PLAN_SCHEMA = 'build-graph-v2'
SHARED_SOURCES = 'ember/shared-sources.json'
SHARED_TOOL = 'ember/tools/shared-sources.py'
NATIVE_CONTRACT = 'tools/native-tools/contract'
COMPILERS = ('clang', 'gcc')
# The Ports source producers share these helpers.
PORTS_PRODUCER_HELPERS = ('scripts/source-inputs/common', 'scripts/prepared_receipt.py', 'scripts/source_distdir.py',
                          'scripts/pkgsrc-source-identity.py', 'pkgsrc/lang/llvm/files/sdk_source.py')
# Ports producers with the common interface; they use the shared export.
COMMON_PRODUCERS = 'ports:scripts/source-inputs/'
# The SDK prepares libedit with this module, not through the script.
LIBEDIT = 'sdk:scripts/prepare-libedit.py'
LIBEDIT_MODULE = 'src/emberbsd_sdk/libedit.py'
# Ports tools: the current recipe of a source, and the shared pkgsrc export.
RECIPE_TOOL = 'scripts/prepared-source-current.py'
EXPORT_TOOL = 'scripts/pkgsrc-export-stage.py'
EXPORT_NODE = 'ports:pkgsrc-export'
LIBTOOL_PACKAGES = ('cross/cross-libtool-base', 'devel/libtool-base', 'devel/libtool')
# The make flags of the tools build in ember/build-kernel.sh, which builds them
# with the target compiler of the host prefix.
KERNEL_TOOLS_FLAGS = ('TOOLCHAIN_MISSING=yes', 'MKCROSSGDB=no')
# The OS kernel builder; `--outputs CONFIG` prints the kernel files of a
# build for EMBER_KERNEL_TARGET, one per line.
KERNEL_BUILDER = 'ember/build-kernel.sh'
# SDK-side files read by the profile node, ember/build-kernel.sh and the two
# native runners, including the per-host child launchers and bindings snapshot.
OS_SCRIPTS = ('scripts/packages.py', 'scripts/run-native-check.py', 'scripts/run-native-os.py')
HOST_MODULES = (
    '__init__', '_darwin_process', '_linux_process', '_linux_supervisor', '_netbsd_launcher', '_netbsd_process',
    'cpu_capacity', 'elf', 'errors', 'host_identity', 'host_prefix', 'host_services', 'inventory',
    'jsonio', 'native_toolset', 'paths', 'process', 'publication')
# The query imports the host API. Only the extraction and preparation
# helpers can change the files in the shared tree.
SOURCE_PAYLOAD_MODULES = ('archive_metadata', 'sourceprep')
SOURCE_MODULES = (*HOST_MODULES, 'provenance', *SOURCE_PAYLOAD_MODULES)
OS_MODULES = (
    *HOST_MODULES, 'build_profile', 'client_config', 'client_entry', 'command_directory', 'compiler_bindings', 'graph', 'jobserver', 'link_slots',
    'native_checks', 'native_os', 'native_os_routing', 'prefix_lock', 'prepared_sources', 'profile_build', 'sdk_client', 'targets',
    'workspace')
# Extra producers for the release traversal, including the SDK API used by
# the Ports LLVM runtime and target libtool producers.
SETS_MODULES = (
    'app_inputs', 'application_toolchain', 'distribution', 'libedit', 'llvm_runtime', 'llvm_runtime_install', 'llvm_runtime_sets',
    'llvm_source_refresh', 'llvm_stage_inputs', 'llvm_sysroot', 'native_runtime_install', 'os_release',
    'os_release_builder', 'prepared_refresh', 'provenance', 'runtime_refresh', 'sourceprep', 'sysroot_builder',
    'sysroot_transfer', 'target_toolchain', 'tarstream', 'verification_receipts')
# Outside the pkgsrc export, the Clang release invokes the prepared-source
# validators and the common cross-libtool producer, including their helpers.
PORTS_RELEASE_PATHS = (
    EXPORT_TOOL, RECIPE_TOOL, 'scripts/pkgsrc-source-identity.py',
    'scripts/source-inputs', 'scripts/prepared_receipt.py', 'scripts/source_distdir.py',
    'profiles/common-build-tools/cross', 'pkgsrc/defaults.mk.conf',
    'profiles/common-build-tools/patches/cross-libtool-tool-paths.patch')
# The external Clang toolchain programs that an OS build uses.
TARGET_REQUIRED = ('bin/clang', 'bin/ld.lld')
TARGET_TOOLCHAIN = ('bin/clang', 'bin/clang++', 'bin/ld.lld', 'bin/llvm-ar', 'bin/llvm-nm',
                    'bin/llvm-objcopy', 'bin/llvm-objdump', 'bin/llvm-ranlib', 'bin/llvm-readelf',
                    'bin/llvm-strip')
_CONFIG = re.compile(r'[A-Za-z0-9_]+\Z')
_SET = re.compile(r'[a-z][a-z0-9-]*\Z')
_MK = re.compile(r'MK[A-Z0-9_]+\Z')
# The producer names its package in one of these forms.
_PRODUCER_PACKAGE = (re.compile(r"^PACKAGE = '([^']+)'", re.M),
                     re.compile(r"(?:NetworkOwner\(|__init__\()__file__, '([^']+)'"))


def _require(condition, message):
    if not condition:
        raise SDKError(message)


def _key(value):
    return hashlib.sha256(json_bytes(value)).hexdigest()


def _file_key(path):
    """Return a key of the file, link or directory at PATH; None if it is missing.

    A file has the sha256 of its bytes. A directory has the name, size and
    modification time of each entry: an untracked build directory can be
    large, and a change of a file changes its time."""
    try:
        if os.path.islink(path):
            return 'link:' + os.readlink(path)
        if os.path.isfile(path):
            with open(path, 'rb') as stream:
                return 'file:' + hashlib.file_digest(stream, 'sha256').hexdigest()
        if os.path.isdir(path):
            entries = []
            for directory, names, files in os.walk(path):
                names.sort()
                for name in sorted(names + files):
                    item = os.lstat(os.path.join(directory, name))
                    entries.append([os.path.relpath(os.path.join(directory, name), path),
                                    item.st_mode, item.st_size, item.st_mtime_ns])
            return 'tree:' + _key(entries)
    except OSError as exc:
        # The key of a path that cannot be read changes when the error changes.
        return f'error:{exc.errno}'
    return None


def content_key(identity):
    """Return a key of the files of a checkout: its Git tree and each changed path.

    A changed submodule has the commit of its checkout: the Ports tools read
    the submodule through Git objects. Ignored files are not in the key."""
    changed = {}
    for path in identity['dirty']:
        full = os.path.join(identity['root'], path.rstrip('/'))
        if os.path.exists(os.path.join(full, '.git')):
            changed[path] = 'commit:' + _git(full, 'rev-parse', 'HEAD')
        else:
            changed[path] = _file_key(full)
    return _key(dict(tree=identity['tree'], changed=changed))


# The SDK code of the plan queries: a change of it gives other results.
_CODE = [os.path.join(os.path.dirname(__file__), name) for name in ('build_profile.py', 'prepared_sources.py',
                                                                      'process.py')]


def _walk_changes(root, previous, current):
    """Return edited regular translation units, or None for a structural change."""
    if previous == current:
        return set()
    if not all(isinstance(tree, str) and re.fullmatch(r'[0-9a-f]{40,64}', tree)
               for tree in (previous, current)):
        return None
    fields = _git(root, 'diff-tree', '--no-commit-id', '--no-renames', '-r', '--raw',
                  '-z', previous, current, '--').split('\0')
    if len(fields) % 2 != 1 or fields[-1]:
        return None
    changed = set()
    for metadata, name in zip(fields[::2], fields[1::2]):
        # New files, changed modes, symlinks and deleted paths can change
        # exists(), includes and SUBDIR even without a makefile edit.
        if not metadata.startswith(':100644 100644 ') or not metadata.endswith(' M'):
            return None
        changed.add(name)
    return changed


def _walk_matches(previous, current, watched, changes):
    """A compiler input can change without changing source selection."""
    if not isinstance(previous, dict) or not isinstance(watched, list):
        return False
    if any(not isinstance(name, str) for name in watched):
        return False
    dirty = previous.get('dirty')
    if not isinstance(dirty, dict):
        return False
    if previous == current:
        return True
    edited = changes(previous.get('tree'), current['tree'])
    if edited is None:
        return False
    local = current['dirty']
    paths = edited | {name for name in dirty.keys() | local.keys() if dirty.get(name) != local.get(name)}
    return all(name.endswith(prepared_sources.TRANSLATION_UNITS) and
               os.path.basename(name) not in watched and
               all(record.get(name, {}).get('tracked') for record in (dirty, local) if name in record)
               for name in paths)


def _cached(cache, kind, material, compute, *, walk=None, files=None):
    """Return the result of COMPUTE() that the CACHE directory keeps for MATERIAL.

    The slow plan queries keep their results there, keyed by all of their
    inputs: MATERIAL() returns them, and it also gets the SDK code and the
    Python of the plan. Without CACHE, compute it each time. A result is kept
    only when its inputs did not change while it was computed. Remove the
    directory to remove old results."""
    if cache is None:
        return compute()

    def inputs():
        digest = files or _file_key
        return loads_json(json_bytes(dict(material(), code=[digest(path) for path in _CODE],
                                          python=sys.executable)))
    before = inputs()
    path = Path(cache, f'{kind}-{_key(before)}.json')
    if walk is not None:
        snapshot, watched, changes = walk
        state = snapshot()
    try:
        record = read_json(path)
        if isinstance(record, dict) and record.get('material') == before and 'result' in record:
            if walk is None:
                return record['result']
            if _walk_matches(record.get('os'), state, record.get('watched'), changes):
                if record['os'] != state:
                    write_json(path, dict(record, os=state), exclusive=False)
                return record['result']
    except (OSError, SDKError, ValueError, TypeError, AttributeError):
        pass
    result = compute()
    if inputs() == before and (walk is None or snapshot() == state):
        path.parent.mkdir(parents=True, exist_ok=True)
        record = dict(material=before, result=result)
        if walk is not None:
            record.update(os=state, watched=sorted(watched))
        write_json(path, record, exclusive=False)
    return result


def _names(value, pattern, label):
    _require(isinstance(value, list) and all(isinstance(item, str) and pattern.match(item) for item in value)
             and len(set(value)) == len(value), f'profile {label} must be a list of unique names')
    return sorted(value)


def validate_profile(value):
    """Return the normalized profile. Refuse unknown fields, paths and versions."""
    _require(isinstance(value, dict) and set(value) == {'schema', 'platform', 'os', 'ports'} and
             value['schema'] == PROFILE_SCHEMA, f'profile must be {PROFILE_SCHEMA} with platform, os and ports')
    platform, system, ports = value['platform'], value['os'], value['ports']
    _require(isinstance(platform, dict) and set(platform) == {'target', 'compiler'},
             'profile platform needs target and compiler')
    target_definition(platform['target'], BUILD_TARGETS)
    compiler = platform['compiler']
    _require(isinstance(compiler, dict) and set(compiler) == {'host', 'target'} and
             compiler['host'] in COMPILERS and compiler['target'] in COMPILERS,
             'profile compiler needs host and target families: clang or gcc')
    _require(isinstance(system, dict) and set(system) <= {'kernels', 'sets', 'mk'},
             'profile os accepts kernels, sets and mk')
    kernels = _names(system.get('kernels', []), _CONFIG, 'os.kernels')
    sets = _names(system.get('sets', []), _SET, 'os.sets')
    mk = system.get('mk', {})
    _require(isinstance(mk, dict) and all(_MK.match(name) and value in ('yes', 'no') for name, value in mk.items()),
             'profile os.mk maps MK* names to yes or no')
    _require(kernels or sets, 'profile os selects no kernel and no set')
    _require(isinstance(ports, dict) and set(ports) <= {'sets', 'packages'}, 'profile ports accepts sets and packages')
    _require(not ports.get('sets') and not ports.get('packages'),
             'profile ports must be empty: select Ports roots with --set or --package of the package '
             'client (plan, source-plan or install)')
    return dict(schema=PROFILE_SCHEMA, platform=dict(platform, compiler=dict(compiler)),
                os=dict(kernels=kernels, sets=sets, mk=dict(sorted(mk.items()))),
                ports={})


def _git(root, *arguments):
    try:
        env = process.git_environment()
        if arguments[0] == 'status':
            # Let Git refresh the stat and fsmonitor caches when the index
            # is writable. An existing lock only prevents this optional write.
            env['GIT_OPTIONAL_LOCKS'] = '1'
        data = process.capture(['git', '-C', root, *arguments], env=env).stdout
        return data.decode('utf-8').rstrip('\n')
    except CommandError as exc:
        raise SDKError(f'cannot read Git state of {root}') from exc
    except UnicodeError as exc:
        raise SDKError(f'Git reports a name in {root} that is not UTF-8') from exc


def checkout(root):
    """Return the Git identity of a checkout: commit, tree, commit time and changed paths."""
    root = os.path.realpath(root)
    _require(_git(root, 'rev-parse', '--show-toplevel') == root, f'{root} is not the top of a Git checkout')
    entries = iter(_git(root, 'status', '--porcelain=v2', '-z', '--untracked-files=normal').split('\0'))
    dirty, modified = set(), set()
    for entry in entries:
        if not entry:
            continue
        # Git reports the modes in HEAD, the index and the working tree.
        # Only an ordinary edit to an existing file can skip a graph walk.
        if entry.startswith('1 '):
            fields = entry.split(' ', 8)
            if fields[1] in ('.M', 'M.', 'MM') and fields[3:6] == ['100644'] * 3:
                modified.add(fields[8])
            dirty.add(fields[8])
        elif entry.startswith('2 '):
            dirty.add(entry.split(' ', 9)[9])
            dirty.add(next(entries))  # original name with -z
        elif entry.startswith('u '):
            dirty.add(entry.split(' ', 10)[10])
        elif entry.startswith('? '):
            dirty.add(entry[2:])
        else:
            raise SDKError(f'{root}: cannot read Git status record {entry!r}')
    # git status does not report a submodule without a checkout.
    for line in _git(root, 'submodule', 'status').splitlines():
        state, path = line[:1], line[1:].split()[1]
        _require(state != '-', f'{root}: initialize submodule {path} at its recorded commit')
        if state in '+U':
            dirty.add(path)
    commit, tree, timestamp = _git(root, 'log', '-1', '--format=%H %T %ct', 'HEAD').split()
    return dict(root=root, commit=commit, tree=tree, time=int(timestamp), dirty=sorted(dirty), modified=sorted(modified))


def _producer_objects(checkouts, wanted, known):
    """Read each producer object once, at the commit selected by the plan."""
    missing = set(wanted).difference(known)
    for repository in sorted({repo for repo, _ in missing}):
        owner = checkouts(repository)
        names = sorted(path for repo, path in missing if repo == repository)
        specs = [owner['commit'] + ':' + path for path in names]
        objects = _git(owner['root'], 'rev-parse', *specs).splitlines()
        _require(len(objects) == len(names), f'{repository}: missing source producer at the selected commit')
        for path, digest in zip(names, objects):
            dirty = any(name == path or name.startswith(path.rstrip('/') + '/') for name in owner['dirty'])
            known[repository, path] = dict(repository=repository, path=path, object=digest, dirty=dirty)


def _git_paths(checkout, repository, paths):
    """Return the selected Git files, trees or gitlinks and their worktree status."""
    paths = set(paths)
    entries = _git(checkout['root'], 'ls-tree', '-z', checkout['tree'], '--', *sorted(paths))
    objects = {}
    for entry in entries.split('\0'):
        if entry:
            metadata, path = entry.split('\t', 1)
            mode, _, digest = metadata.split()
            objects[path] = dict(mode=mode, object=digest)
    # status may collapse an untracked directory into a single name.
    dirty = {path for path in paths
             if any(path == name or name.startswith(path + '/') or
                    (name.endswith('/') and path.startswith(name)) for name in checkout['dirty'])}
    return [dict(repository=repository, path=path, dirty=path in dirty,
                 **objects.get(path, dict(mode=None, object=None)))
            for path in sorted(objects.keys() | dirty)]


def _sdk_paths(modules, scripts=()):
    return {*scripts, *(f'src/emberbsd_sdk/{name}.py' for name in modules)}


def read_shared_sources(os_root):
    """Return ember/shared-sources.json as the OS tool checks and prints it."""
    tool = os.path.join(os_root, SHARED_TOOL)
    _require(os.path.isfile(tool), f'the OS has no {SHARED_TOOL}')
    try:
        data = process.capture([sys.executable, '-I', '-B', tool, 'describe',
                                os.path.join(os_root, SHARED_SOURCES)]).stdout
    except CommandError as exc:
        raise SDKError(exc.stderr.decode('utf-8', 'replace').strip() or 'OS shared sources are invalid') from exc
    return loads_json(data)


def kernel_outputs(os_root, target, config):
    """Return the kernel files that the OS kernel builder makes for TARGET and CONFIG."""
    builder = os.path.join(os_root, KERNEL_BUILDER)
    _require(os.path.isfile(builder), f'the OS has no {KERNEL_BUILDER}')
    environment = dict(process.sanitized_environment(), EMBER_KERNEL_TARGET=target)
    try:
        data = process.capture(['/bin/sh', builder, '--outputs', config], env=environment).stdout
    except CommandError as exc:
        raise SDKError('profile os.kernels: the OS kernel builder refuses the target or configuration: ' +
                       (exc.stderr.decode('utf-8', 'replace').strip() or f'{KERNEL_BUILDER} failed')) from exc
    names = data.decode('utf-8', 'replace').split()
    _require(names and all(re.fullmatch(r'[A-Za-z0-9_.-]+', name) for name in names),
             f'{KERNEL_BUILDER} --outputs printed no valid output names')
    return names


def kernel_sources(document, config):
    return sorted(document['kernel']['configs'].get(config, document['kernel']['default']))


def _producer_paths(entry, checkouts):
    """Return the Git objects that identify a source producer."""
    repository, path = entry['producer'].split(':', 1)
    owner = checkouts(repository)
    ports = checkouts('ports')
    script = Path(owner['root'], path)
    script = script / 'source.py' if script.is_dir() else script
    if script.is_file():
        named = [match.group(1) for pattern in _PRODUCER_PACKAGE
                 for match in pattern.finditer(script.read_text(encoding='utf-8'))]
        if named and entry['package'] not in named:
            raise SDKError(f'{entry["producer"]} prepares {named[0]}, not {entry["package"]}')
    objects = [(repository, path)]
    if entry['producer'] == LIBEDIT:
        objects.append((repository, LIBEDIT_MODULE))
    if repository == 'ports':
        objects += [('ports', helper) for helper in PORTS_PRODUCER_HELPERS
                    if Path(ports['root'], helper).exists()]
    return objects


def _owners(prefix, paths):
    """Map each tool below PREFIX to its pkgdb owner. Read pkgdb; run no tool."""
    prefix = os.path.realpath(prefix)
    wanted = {}
    for path in paths:
        for spelling in (path, os.path.realpath(path)):
            relative = os.path.relpath(spelling, prefix)
            _require(not relative.startswith('..'), f'tool is outside the prefix: {path}')
            wanted[relative] = os.path.relpath(path, prefix)
    found = {}
    try:
        for entry in sorted(Path(prefix, 'pkgdb').iterdir()):
            contents = entry / '+CONTENTS'
            if entry.is_symlink() or not contents.is_file():
                continue
            for line in contents.read_text(encoding='utf-8', errors='replace').splitlines():
                if line in wanted:
                    found.setdefault(wanted[line], set()).add(entry)
        result = {}
        for path in sorted(set(wanted.values())):
            owners = found.get(path, set())
            _require(len(owners) == 1, f'host tool has no unique package owner: {path}')
            owner = owners.pop()
            result[path] = dict(package=owner.name, **{
                name.strip('+').lower(): hashlib.sha256((owner / name).read_bytes()).hexdigest()
                for name in ('+CONTENTS', '+BUILD_VERSION')})
        return result
    except OSError as exc:
        raise SDKError(f'cannot read the pkgdb of {prefix}: {exc}') from exc


def prepared_tree(prefix, variable, key):
    """Address a complete producer output. A dirty producer has no shared path."""
    from . import workspace
    if key is None:
        return None
    _require(re.fullmatch(r'EMBER_[A-Z0-9_]+_SOURCE', variable) and re.fullmatch(r'[0-9a-f]{64}', key),
             'invalid prepared source identity')
    return Path(workspace.cache_root(prefix, fallback=Path.home() / '.cache/emberbsd'),
                'prepared-sources', f'{variable}-{key}')


def prepared_stamp(tree):
    """Track the root and its producer manifest without walking the payload."""
    if tree is None or not tree.is_dir() or tree.is_symlink():
        return None
    for name in ('emberbsd-prepared-source.json', libedit.RECEIPT, 'llvm-source.json'):
        manifest = tree / name
        if manifest.is_file() and not manifest.is_symlink():
            def stamp(path):
                st = path.stat()
                return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]
            return [name, stamp(tree), stamp(manifest)]
    return None


def prepared_output(tree, *, physical=False):
    """Resolve one completion marker to a stamped immutable sibling."""
    if tree is None:
        return None
    try:
        marker = tree.with_suffix('.ready')
        if not marker.is_file() or marker.is_symlink():
            return None
        value = read_json(marker)
        if not physical and isinstance(value, dict):
            key = value.get('key')
            if not isinstance(key, str) or not re.fullmatch('[0-9a-f]{64}', key):
                return None
            tree = tree.with_name(tree.name.rsplit('-', 1)[0] + '-' + key)
            if not prepared_ready(tree):
                return None
            value = value.get('stamp')
        return tree if value is not None and value == prepared_stamp(tree) else None
    except (OSError, SDKError, ValueError):
        return None


def prepared_ready(tree):
    """Check a physical output without following another marker."""
    return prepared_output(tree, physical=True) is not None


def in_sets_workspace(node_id, identity):
    """These results belong to the shared sets producer, including its kernel."""
    return node_id in ('os:sets', 'os:tools') or identity.get('provider') == 'os:sets'


def result_path(state, node_id):
    """The record of a built node: STATE/results/<node id with ':' as '_'>.json."""
    return Path(state, 'results', node_id.replace(':', '_') + '.json')


def _record(state, node_id, key, outputs, *, decision=None, explain=None):
    """Return the record of NODE_ID if it has KEY and its outputs exist."""
    if state is None or not result_path(state, node_id).is_file():
        return None
    record = read_json(result_path(state, node_id))
    if not isinstance(record, dict) or not isinstance(record.get('outputs'), dict):
        return None
    if record.get('input_key') != key:
        if decision is not None:
            previous = record.get('reason_inputs')
            if explain and isinstance(previous, dict):
                current = build_diagnostics.record_reason_inputs(
                    *explain, ordering_dependency=EXPORT_NODE)
                decision['why'] = build_diagnostics.input_change_reason(
                    previous, current, ordering_dependency=EXPORT_NODE)
            else:
                decision['why'] = build_diagnostics.INPUT_CHANGED
        return None
    # os:tools is a virtual dependency. Each OS producer owns its actual tools.
    expected = set() if node_id == 'os:tools' else set(outputs)
    paths = record['outputs']
    for name in sorted(expected):
        path = paths.get(name)
        if not isinstance(path, str) or not os.path.exists(path):
            if decision is not None:
                decision['why'] = build_diagnostics.missing_output_reason(name)
            return None
        if node_id.startswith('source:'):
            tree = Path(path)
            if not (prepared_ready(tree) if tree.parent.name == 'prepared-sources' else prepared_stamp(tree)):
                if decision is not None:
                    decision['why'] = build_diagnostics.incomplete_output_reason(name)
                return None
    if set(paths) != expected:
        if decision is not None:
            decision['why'] = build_diagnostics.OUTPUT_NAMES_CHANGED
        return None
    return record


def sets_kernel_files(outputs, target, *, locations=None):
    """Identify the products needed only when a sets kernel needs packaging."""
    from .os_release_builder import KERNEL_CONFIGS, OSReleaseBuilder

    try:
        receipt = Path(outputs['base.tar.xz']).parents[4] / OSReleaseBuilder.RECEIPT
        if locations is None:
            locations = read_json(receipt)['paths']
        kernel = Path(locations['objects'], 'kernels', KERNEL_CONFIGS[target])
        routing = Path(locations['native-routing'])
        files = [receipt, kernel / 'netbsd', kernel / 'netbsd.img',
                 Path(locations['tools'], 'bin/nbmake-evbarm'), routing / 'contract',
                 routing / 'make', routing / 'sh']
        if target == 'earmv7hf':
            files.append(kernel / 'netbsd.ub')
        return {str(file): list(paths.stable_identity(file.stat())) for file in files}
    except (KeyError, IndexError, TypeError, OSError, SDKError):
        return None


def ports_tool(ports_root, sdk_root, prefix, script, *arguments):
    """Run a Ports tool that reads Git objects and prints one JSON document."""
    git = shutil.which('git')
    _require(git is not None, 'install Git on the host')
    command = [sys.executable, '-B', os.path.join(ports_root, script), *arguments, '--sdk-source', sdk_root,
               '--git', git, '--patch', os.path.join(prefix, 'bin/gpatch')]
    try:
        return loads_json(process.capture(command, env=process.sanitized_environment()).stdout)
    except CommandError as exc:
        message = exc.stderr.decode('utf-8', 'replace').strip().splitlines()
        raise SDKError(f'{script}: ' + (message[-1] if message else 'failed')) from exc


def source_manifest_digest(root):
    """Hash the manifest that identifies a prepared source for planning and execution."""
    for name in ('emberbsd-prepared-source.json', libedit.RECEIPT, 'llvm-source.json'):
        manifest = Path(root, name)
        if manifest.is_file():
            return hashlib.sha256(manifest.read_bytes()).hexdigest()
    raise SDKError(f'{root} is not a prepared source: it has no manifest')


def host_sysroot_flags(root):
    """Select only the native system headers and libraries for OS producers."""
    if root is None:
        return {}
    _require(re.fullmatch(r'/[A-Za-z0-9_./+@-]+', root) and os.path.isdir(root),
             'build.host_sysroot needs an absolute directory without shell metacharacters')
    return {name: ['-isysroot', root] for name in ('cppflags', 'cflags', 'cxxflags', 'ldflags')}


class _Planner:
    """The checkouts, OS source list, host prefix and nodes of one plan."""

    def __init__(self, *, os_root, ports_root, sdk_root, host_prefix, host_compiler, target_name, state,
                 selected_sources, required_sources, native, jobs, cache=None, host_sysroot=None):
        from .native_os_routing import parse_native_os_contract
        self.state, self.cache, self.target_name = state, cache, target_name
        self.sets_state = state
        self.target = target_definition(target_name, BUILD_TARGETS)
        self.selected_sources = dict(selected_sources or {})
        # Inspect independent worktrees concurrently, also for a plan with no build edges.
        with ThreadPoolExecutor(max_workers=min(2, jobs or 2)) as workers:
            self.found = dict(zip(('os', 'ports'), workers.map(checkout, (os_root, ports_root))))
        self.sdk_root = sdk_root
        self.shared = read_shared_sources(self.found['os']['root'])
        _require(set(self.selected_sources) <= set(self.shared['sources']),
                 'build.sources names unknown sources: ' +
                 ' '.join(sorted(set(self.selected_sources) - set(self.shared['sources']))))
        try:
            _, self.rows, roles = parse_native_os_contract(
                Path(self.found['os']['root'], NATIVE_CONTRACT).read_bytes())
        except OSError as exc:
            raise SDKError(f'the OS has no {NATIVE_CONTRACT}') from exc
        if native is None:
            from .host_prefix import load_host_prefix
            native = load_host_prefix(host_prefix, required_roles=set(roles) | {'make'},
                                      compiler_family=host_compiler, abi_flags=host_sysroot_flags(host_sysroot) or None)
        self.native, self.jobs = native, jobs
        self.prefix = os.path.realpath(native.bundle_root)
        self.required = required_sources or self.walk
        self.nodes, self.recipes, self.export = {}, {}, []
        self.producers = {}
        self.source_helpers = None
        self.sdk_entries = None
        self.walk_deltas = {}
        self.file_keys = {}
        self.make_context = {}

    def checkouts(self, name):
        if name not in self.found:
            self.found[name] = checkout(self.sdk_root)
        return self.found[name]

    def sdk_files(self, modules, scripts=()):
        if self.sdk_entries is None:
            paths = _sdk_paths((*SOURCE_MODULES, *OS_MODULES, *SETS_MODULES), OS_SCRIPTS)
            self.sdk_entries = _git_paths(self.checkouts('sdk'), 'sdk', paths)
        selected = _sdk_paths(modules, scripts)
        return [dict(entry) for entry in self.sdk_entries if entry['path'] in selected]

    def file_key(self, path):
        # Share only identical regular files within one plan. A replaced
        # executable or a concurrent edit must invalidate the saved key.
        try:
            info = os.lstat(path)
        except OSError:
            return _file_key(path)
        if not stat.S_ISREG(info.st_mode):
            return _file_key(path)
        key = (path, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        if key not in self.file_keys:
            self.file_keys[key] = _file_key(path)
        return self.file_keys[key]

    def walk_state(self):
        os_id = self.found['os']
        root, dirty = os_id['root'], os_id['dirty']
        tracked = set(os_id['modified'])
        files = {}
        for name in dirty:
            path = os.path.join(root, name.rstrip('/'))
            key = self.file_key(path)
            files[name] = dict(key=key, tracked=name in tracked and isinstance(key, str)
                               and key.startswith('file:') and not os.access(path, os.X_OK))
        return dict(tree=os_id['tree'], dirty=files)

    def walk_changes(self, previous, current):
        pair = previous, current
        if pair not in self.walk_deltas:
            self.walk_deltas[pair] = _walk_changes(self.found['os']['root'], previous, current)
        return self.walk_deltas[pair]

    def walk(self, traversals, flags):
        """Return the sources that the bmake guards of TRAVERSALS under FLAGS need.

        The result depends on the OS files, the flags, the directories, the
        target and the host make only; the plan cache keeps it."""
        os_identity = self.found['os']
        watched = set()

        def compute():
            with tempfile.TemporaryDirectory(prefix='emberbsd-plan-') as temporary:
                objects = os.path.join(temporary, 'obj')
                query = prepared_sources.os_query(
                    self.native, self.rows, os_identity['root'], objects=objects,
                    tools=os.path.join(objects, 'tools'), machine=self.target['machine'], arch=self.target['arch'],
                    timestamp=os_identity['time'], traversals=traversals, flags=flags,
                    env=process.sanitized_environment(), context=self.make_context, watched=watched,
                    empty_objects=True)
                return prepared_sources.required_sources(os_identity['root'], query, traversals, jobs=self.jobs)
        make = self.native.tool('make')

        def material():
            return dict(root=os_identity['root'], host=dict(self.native.host), release=os.uname().release,
                        flags=list(flags), traversals=[[path, sorted(targets)] for path, targets in traversals],
                        machine=self.target['machine'], arch=self.target['arch'],
                        make=[make, self.file_key(os.path.realpath(make))], rows=self.rows)
        return _cached(self.cache, 'walk', material, compute, files=self.file_key,
                       walk=(self.walk_state, watched, self.walk_changes))

    def ports_tool(self, script, *arguments):
        """Return the output of a Ports tool. It reads the Ports and SDK files and
        the host gpatch only; the plan cache keeps it."""
        ports, sdk = self.found['ports'], self.checkouts('sdk')
        # The tool gets this path of gpatch, and the export fingerprint has it.
        gpatch = os.path.join(self.prefix, 'bin/gpatch')

        def material():
            # These Ports tools import the source-preparation API only. Keep
            # diagnostic and unrelated client modules out of this query key.
            sdk_api = self.sdk_files(SOURCE_MODULES)
            for entry in sdk_api:
                if entry['dirty']:
                    entry['worktree'] = _file_key(os.path.join(sdk['root'], entry['path']))
            return dict(script=script, arguments=list(arguments), ports=content_key(ports), sdk=sdk_api,
                        roots=[ports['root'], sdk['root']], gpatch=[gpatch, self.file_key(os.path.realpath(gpatch))])
        return _cached(self.cache, 'ports-tool', material,
                       lambda: ports_tool(ports['root'], sdk['root'], self.prefix, script, *arguments),
                       files=self.file_key)

    def add(self, node_id, kind, identity, inputs, dependencies, outputs, reason, ready=None):
        nodes = self.nodes
        if node_id in nodes:
            nodes[node_id]['reasons'].append(reason)
            return node_id
        dirty = [item['repository'] + ':' + item['path'] for item in inputs.get('git', []) if item['dirty']]
        changed = [item for item in sorted(dependencies) if nodes[item]['input_key'] is None]
        key = None
        if dirty:
            # A local edit has no reusable identity; its record never makes it ready.
            decision = dict(action='build', why=build_diagnostics.worktree_inputs_reason(dirty))
        elif changed:
            decision = dict(action='build', why=build_diagnostics.dependencies_reason(changed))
        else:
            dependency_keys = {item: nodes[item]['input_key'] for item in sorted(dependencies)}
            key = _key(dict(id=node_id, identity=identity, inputs=inputs, dependencies=dependency_keys))
            decision = dict(action='build', why=build_diagnostics.NO_RECORD)
            if ready is not None:
                decision = dict(action='ready', why=ready)
            elif kind == 'source' and prepared_output(prepared_tree(self.prefix, identity['variable'], key)) is not None:
                decision = dict(action='ready', why=build_diagnostics.SHARED_SOURCE)
            elif _record(self.sets_state if in_sets_workspace(node_id, identity) else self.state,
                         node_id, key, outputs, decision=decision,
                         explain=(identity, inputs, dependency_keys)) is not None:
                decision = dict(action='ready', why=build_diagnostics.RECORDED_RESULT)
            elif kind == 'runtime':
                decision = dict(action='ready', why=build_diagnostics.INSTALLED_OUTSIDE_PLAN)
        nodes[node_id] = dict(id=node_id, kind=kind, identity=identity, input_key=key, inputs=inputs,
                              dependencies=sorted(dependencies), reasons=[reason] if reason else [],
                              decision=decision, outputs=outputs)
        return node_id

    def describe(self, names, extra=()):
        # A single query can share the export configuration and patch parsing.
        _require(set(names) <= set(self.shared['sources']),
                 'OS needs a source that ember/shared-sources.json does not name: ' +
                 ' '.join(sorted(set(names) - set(self.shared['sources']))))
        wanted = {self.shared['sources'][name]['package'] for name in names if name not in self.selected_sources}
        packages = sorted((wanted | set(extra)) - self.recipes.keys())
        if packages:
            self.recipes.update(self.ports_tool(RECIPE_TOOL, *[word for package in packages
                                                               for word in ('--describe', package)]))

    def pkgsrc_export(self, reason):
        # One shared pkgsrc export for all Ports producers, keyed by the Git
        # fingerprint of its inputs.
        if not self.export:
            fingerprint = self.ports_tool(EXPORT_TOOL, 'fingerprint').get('fingerprint')
            _require(isinstance(fingerprint, str) and re.fullmatch(r'[0-9a-f]{64}', fingerprint),
                     f'{EXPORT_TOOL} printed no fingerprint')
            self.export.append(fingerprint)
        return self.add(EXPORT_NODE, 'export', dict(producer='ports:' + EXPORT_TOOL),
                        dict(fingerprint=self.export[0]), [], ['pkgsrc-export'], reason)

    def require_export(self, node_id):
        # A producer needs the export to run. Only the recipes it reads affect
        # its result. Add the ordering edge after computing the input key.
        node = self.nodes[node_id]
        if node['decision']['action'] == 'build' and EXPORT_NODE not in node['dependencies']:
            node['dependencies'].append(self.pkgsrc_export('needed by ' + node_id))
            node['dependencies'].sort()
        return node_id

    def source(self, variable, reason, producer):
        entry = self.shared['sources'][variable]
        identity = dict(variable=variable, package=entry['package'], producer=entry['producer'])
        if variable in self.selected_sources:
            digest = source_manifest_digest(self.selected_sources[variable])
            return self.add('source:' + variable, 'source', identity,
                            dict(manifest_sha256=digest), [],
                            [variable], reason, ready=build_diagnostics.SELECTED_SOURCE)
        recipe = self.recipes[entry['package']]
        if self.source_helpers is None:
            self.source_helpers = self.sdk_files(SOURCE_PAYLOAD_MODULES)
        git_inputs = [self.producers[item] for item in producer] + self.source_helpers
        # The producer selects its archives in the distfiles directory and
        # names a missing one; the plan does not.
        node = self.add('source:' + variable, 'source', dict(identity, distfiles=recipe['distfiles']),
                        dict(recipe=recipe['effective'], git=git_inputs), [], [variable], reason)
        return self.require_export(node) if entry['producer'].startswith(COMMON_PRODUCERS) else node

    def sources(self, names, reason):
        """Add the source nodes of NAMES; return their node ids."""
        self.describe(names)
        producers = {name: _producer_paths(self.shared['sources'][name], self.checkouts)
                     for name in sorted(names) if name not in self.selected_sources}
        _producer_objects(self.checkouts, (item for group in producers.values() for item in group), self.producers)
        return [self.source(name, reason(name), producers.get(name, ())) for name in sorted(names)]

    def document(self, profile):
        nodes = self.nodes
        waves = dependency_waves({name: node['dependencies'] for name, node in nodes.items()})
        plan = dict(schema=PLAN_SCHEMA, profile=profile, profile_sha256=_key(profile),
                    checkouts={name: dict(commit=item['commit'], tree=item['tree'], dirty=item['dirty'])
                               for name, item in sorted(self.found.items())},
                    nodes=[nodes[item] for wave in waves for item in wave], waves=waves)
        plan['plan_sha256'] = _key(plan)
        return plan


def source_plan(*, os_root, ports_root, sdk_root, host_prefix, host_compiler, target, flags, traversals,
                read=(), state=None, cache=None, selected_sources=None, required_sources=None, native=None,
                jobs=None):
    """Return a plan of the prepared sources that an OS build needs. Build nothing.

    FLAGS and TRAVERSALS are the make flags and directories of the build, as
    the prepared_source_profile of its builder names them. The plan also
    selects release.select of ember/shared-sources.json. It has the source
    nodes and the shared pkgsrc export only. READ names the sources that the
    builder reads in all builds. CACHE, REQUIRED_SOURCES and NATIVE are as for
    make_plan."""
    planner = _Planner(os_root=os_root, ports_root=ports_root, sdk_root=sdk_root, host_prefix=host_prefix,
                       host_compiler=host_compiler, target_name=target, state=state,
                       selected_sources=selected_sources, required_sources=required_sources, native=native,
                       jobs=jobs, cache=cache)
    _require('release' in planner.shared, 'the OS has no release.select in ember/shared-sources.json; update the OS')
    needed = planner.required(traversals, flags)
    release = set(planner.shared['release']['select'])

    def reason(name):
        if name in needed:
            return f'needed by the OS build ({needed[name]})'
        return 'needed by the OS build (release.select)' if name in release else 'read by the OS builder'
    planner.sources(set(needed) | release | set(read), reason)
    return planner.document(dict(platform=dict(target=target), os=dict(flags=list(flags))))


def _require_make_options(os_root, mk):
    """Refuse an MK* name that no OS file of share/mk names. make ignores
    an unknown name, but it changes the options of the build: the build then
    uses new object directories and builds all again."""
    if not mk:
        return
    known = set()
    for path in Path(os_root, 'share/mk').glob('*.mk'):
        known.update(re.findall(r'\bMK[A-Z0-9_]+\b', path.read_text(errors='replace')))
    unknown = sorted(set(mk) - known)
    _require(not unknown, 'profile os.mk names options that the OS does not have (share/mk): ' + ', '.join(unknown))


def kernel_config(os_root, machine, directories, name):
    """Return the path of kernel configuration NAME in DIRECTORIES, or None
    when it is a configuration of the OS. Refuse a name in both: the kernel
    objects and outputs are named by it."""
    in_os = Path(os_root, 'sys/arch', machine, 'conf', name).is_file()
    found = [Path(directory, name) for directory in directories or () if Path(directory, name).is_file()]
    _require(not (in_os and found), f'kernel configuration {name} is in the OS and in {found and found[0].parent}: '
             'give the trial another name')
    _require(len(found) <= 1, f'kernel configuration {name} is in more than one of build.kernel_configs')
    _require(in_os or found, f'kernel configuration {name} is missing: not in the OS for {machine}' +
             (' or build.kernel_configs' if directories else ''))
    return found[0] if found else None


_INCLUDE = re.compile(r'^[ \t]*c?include[ \t]+(?:"([^"\n]*)"|([^\s"]+))', re.M)


def _config_digest(path, os_root):
    """SHA256 of trial kernel configuration PATH and of every file that it
    includes, found as config(1) finds them: an absolute path as it is, ./NAME
    from the directory of the including file, any other path from the OS sys
    directory. The includes of an OS file are OS files, which the OS tree keys."""
    os_root = Path(os_root).resolve()
    top = Path(path).resolve()
    digest, seen = hashlib.sha256(), set()

    def follow(file, name):
        if file in seen:
            return
        seen.add(file)
        if not file.is_file():
            digest.update(name.encode() + b'\0missing')
            return
        data = file.read_bytes()
        digest.update(name.encode() + b'\0' + hashlib.sha256(data).digest())
        if file != top and file.is_relative_to(os_root):
            return
        for quoted, bare in _INCLUDE.findall(data.decode(errors='replace')):
            included = quoted or bare
            if included.startswith('/'):
                target = Path(included)
            elif included.startswith('./'):
                target = file.parent / included[2:]
            else:
                target = os_root / 'sys' / included
            follow(target.resolve(), included)

    follow(top, top.name)
    return digest.hexdigest()


def make_plan(profile, *, os_root, ports_root, sdk_root, host_prefix, host_bfd_config, state=None, cache=None,
              selected_sources=None, required_sources=None, native=None, jobs=None, kernel_configs=(),
              host_sysroot=None, sets_state=None):
    """Return the build-graph-v2 plan of PROFILE. Build nothing.

    The CACHE directory keeps the results of the bmake guard walks and the
    Ports tools for the same inputs; the plan writes nothing else.

    SELECTED_SOURCES maps EMBER_*_SOURCE to a prepared tree that the
    configuration selects; the plan does not prepare it. Ports names the
    current recipe and the distfiles of each source. REQUIRED_SOURCES(traversals,
    flags) -> {VARIABLE: directory} can replace the bmake guard walk;
    NATIVE can replace the loaded host prefix. KERNEL_CONFIGS lists directories
    of local trial kernel configurations."""
    profile = validate_profile(profile)
    compiler = profile['platform']['compiler']
    _require(compiler['target'] == 'clang', 'the build plan supports the Clang target toolchain only')
    planner = _Planner(os_root=os_root, ports_root=ports_root, sdk_root=sdk_root, host_prefix=host_prefix,
                       host_compiler=compiler['host'], target_name=profile['platform']['target'], state=state,
                       selected_sources=selected_sources, required_sources=required_sources, native=native,
                       jobs=jobs, cache=cache, host_sysroot=host_sysroot)
    if sets_state is not None and profile['os']['sets']:
        planner.sets_state = sets_state
    native, prefix, shared, target = planner.native, planner.prefix, planner.shared, planner.target
    os_identity, add, nodes = planner.found['os'], planner.add, planner.nodes
    _require_make_options(os_identity['root'], profile['os']['mk'])
    mk = [f'{name}={value}' for name, value in profile['os']['mk'].items()]
    tools = [native.tool(role) for role in sorted(native.tools)]
    host = add('runtime:host-prefix', 'runtime', dict(compiler=compiler['host']),
               dict(host=dict(native.host),
                    abi_flags={name: list(flags) for name, flags in sorted(dict(native.abi_flags).items())},
                    packages=_owners(prefix, tools)),
               [], [], 'profile platform.compiler.host')
    _require(all(os.path.exists(os.path.join(prefix, path)) for path in TARGET_REQUIRED),
             'the host prefix has no Clang target toolchain (bin/clang and bin/ld.lld)')
    toolchain = add('runtime:target-toolchain', 'runtime', dict(compiler=compiler['target']),
                    dict(packages=_owners(prefix, [os.path.join(prefix, path) for path in TARGET_TOOLCHAIN
                                                   if os.path.exists(os.path.join(prefix, path))])),
                    [], [], 'profile platform.compiler.target')
    bfd = Path(host_bfd_config)
    record = bfd.with_name('inputs.txt')
    _require(bfd.is_absolute() and bfd.name == 'host-bfd.mk' and bfd.is_file() and record.is_file(),
             'select the host-bfd.mk of the common Binutils build, next to its inputs.txt')
    binutils = add('runtime:host-binutils', 'runtime', dict(producer='common Ports Binutils'),
                   dict(inputs_sha256=hashlib.sha256(record.read_bytes()).hexdigest()), [], [],
                   'needed by os:tools (EMBER_HOST_BFD_CONFIG)')

    os_inputs = dict(git=[dict(repository='os', path='.', object=os_identity['tree'],
                               dirty=bool(os_identity['dirty'])), *planner.sdk_files(OS_MODULES, OS_SCRIPTS)],
                     target=dict(name=profile['platform']['target'], **target),
                     mk=profile['os']['mk'], repro_timestamp=os_identity['time'])

    def stage(node_id, identity, needed, flags, extra, outputs, reason, inputs):
        dependencies = [host, toolchain] + planner.sources(
            set(needed) | set(extra),
            lambda name: f'needed by {node_id}' + (f' ({needed[name]})' if name in needed else ''))
        if node_id == 'os:tools':
            dependencies.append(binutils)
        else:
            dependencies.append(tools_stage)
            nodes[tools_stage]['reasons'].append('needed by ' + node_id)
        if identity.get('provider') == 'os:sets':
            dependencies.append('os:sets')
            nodes['os:sets']['reasons'].append('needed by ' + node_id)
        # The release builder uses the export for the gettext libtool. Its
        # recipe inputs are independent of the selected prepared gettext tree.
        libtool = node_id == 'os:sets' and 'source:EMBER_GETTEXT_SOURCE' in dependencies
        if libtool:
            inputs = dict(inputs, libtool={name: planner.recipes[name] for name in LIBTOOL_PACKAGES})
        node = add(node_id, 'os-stage', identity, dict(inputs, flags=list(flags)), dependencies, outputs, reason)
        return planner.require_export(node) if libtool else node

    tools_flags = [*KERNEL_TOOLS_FLAGS, *mk]
    tools_needed = planner.required(prepared_sources.TOOLS_TRAVERSALS, tools_flags)
    if profile['os']['sets']:
        from .os_release_builder import KERNEL_CONFIGS, flags_for, release_sets
        names = sorted(name.removesuffix('.tar.xz') for name in release_sets())
        _require(profile['platform']['target'] in ('aarch64', 'earmv7hf') and compiler['target'] == 'clang',
                 'profile os.sets needs the aarch64 or earmv7hf target and Clang')
        _require(sorted(profile['os']['sets']) == names,
                 'profile os.sets must be ' + ', '.join(names) + ': the OS release builder makes them together')
        owned = {'MKCXX', 'MKLIBCXX', 'MKLLVM', 'MKLLVMRT', 'MKX11', 'MKREPRO'} & set(profile['os']['mk'])
        _require(not owned, 'profile os.sets does not accept ' + ', '.join(sorted(owned)) +
                 ': the release builder sets the C++ and LLVM runtime, X11 and reproducible build options')
        # The final release build adds the libc++ of the LLVM runtime to the base.
        flags = [flag for flag in flags_for(profile['platform']['target'], 'clang', mk=mk) if not flag.startswith(('MKCXX=', 'MKLIBCXX='))]
        flags += ['MKCXX=yes', 'MKLIBCXX=yes']
        _require('release' in shared, 'profile os.sets needs an OS whose ember/shared-sources.json '
                 'names release.select; update the OS')
        # The OS names the sources that a release selects although no make guard
        # requires them (release.select of ember/shared-sources.json).
        # The release builder also reads the Ports producers and names the OS commit.
        ports_identity = planner.checkouts('ports')
        sets_inputs = dict(os_inputs, os_commit=os_identity['commit'], git=[*os_inputs['git'],
            *planner.sdk_files(SETS_MODULES),
            *_git_paths(ports_identity, 'ports', PORTS_RELEASE_PATHS)])
        sets_needed = planner.required(prepared_sources.RELEASE_TRAVERSALS, flags)
        sources = set(sets_needed) | set(shared['release']['select'])
        planner.describe(sources | set(tools_needed), LIBTOOL_PACKAGES if 'EMBER_GETTEXT_SOURCE' in sources else ())

    tools_stage = stage('os:tools', dict(stage='tools'), tools_needed, tools_flags, [], ['tools'], None, os_inputs)
    if profile['os']['sets']:
        stage('os:sets', dict(stage='sets', sets=profile['os']['sets']), sets_needed,
              flags, shared['release']['select'], [name + '.tar.xz' for name in profile['os']['sets']],
              'profile os.sets', sets_inputs)

    for config in profile['os']['kernels']:
        # The builder checks the target before the configuration file.
        outputs = kernel_outputs(os_identity['root'], profile['platform']['target'], config)
        path = kernel_config(os_identity['root'], target['machine'], kernel_configs, config)
        # A configuration outside the OS is keyed by its bytes and the files that it includes.
        inputs = os_inputs if path is None else dict(os_inputs,
                                                     kernel_config=_config_digest(path, os_identity['root']))
        identity = dict(stage='kernel', config=config)
        flags = [*KERNEL_TOOLS_FLAGS, *mk]
        if 'os:sets' in nodes and path is None and config == KERNEL_CONFIGS[profile['platform']['target']]:
            # Use the release kernel and its own tools. Only the board files
            # and modules still need the OS kernel producer.
            identity['provider'] = 'os:sets'
            flags = nodes['os:sets']['inputs']['flags']
        node = stage('os:kernel:' + config, identity, {}, flags, kernel_sources(shared, config),
                     outputs, 'profile os.kernels', inputs)
        if (identity.get('provider') == 'os:sets' and nodes[node]['decision']['action'] == 'build'
                and nodes['os:sets']['decision']['action'] == 'ready'):
            sets = nodes['os:sets']
            result = _record(planner.sets_state, 'os:sets', sets['input_key'], sets['outputs'])
            if (not result or not result.get('kernel_files') or
                    result['kernel_files'] != sets_kernel_files(result['outputs'], profile['platform']['target'])):
                sets['decision'] = dict(action='build', why=build_diagnostics.SETS_KERNEL_CHANGE)
                if 'source:EMBER_GETTEXT_SOURCE' in sets['dependencies']:
                    planner.require_export('os:sets')
        if path is not None:
            # The build uses the file that the key was computed from.
            nodes[node]['kernel_config'] = str(path)

    return planner.document(profile)


def load_profile(path):
    return validate_profile(read_json(path))


def summary(plan):
    """Return the node counts of each action, then one line for each node to build, with its reason."""
    actions = {}
    for node in plan['nodes']:
        actions.setdefault(node['decision']['action'], []).append(node)
    lines = ['; '.join(f'{action} {len(nodes)}' for action, nodes in sorted(actions.items()))]
    lines += [f'  build {node["id"]}: {node["decision"]["why"]}' for node in actions.get('build', [])]
    return '\n'.join(lines)
