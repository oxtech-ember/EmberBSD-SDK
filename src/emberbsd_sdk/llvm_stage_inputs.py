# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""The OS inputs that reach the LLVM bootstrap stages, as Git object ids.

A stage set (headers and base) is reused for a later OS commit when the Git
blob ids of its inputs are unchanged. The inputs are taken from the stage's
own build, not from a list of consumers:

* every OS directory with outputs in the stage object trees, and every
  directory named by a compiler dependency file there;
* for the OS host tools built into those trees, only the tools the stage's
  build log runs (matched by the installed binary), their host libraries
  and bmake. A tool that the stage never runs, such as config(1), cannot
  change the stage outputs;
* the shared build rules: build.sh, the top Makefile, share/mk, etc/mtree,
  tools/, every shared makefile fragment, and headers and makefiles below
  the trees that install headers. The driver export check below can exclude
  headers private to the kernel.

Use the files in each selected directory and the build rules of its ancestors.
Do not include Markdown documentation.
"""

import hashlib
import json
import os
import re
import stat

from . import jsonio, paths
from .errors import SDKError

FORMAT = 'emberbsd-llvm-stage-inputs'
VERSION = 1
RECORD = 'inputs.json'
PHASES = ('headers', 'base')
FIXED_FILES = ('build.sh', 'Makefile')
FIXED_TREES = ('share/mk', 'etc/mtree', 'tools')
HEADER_ROOTS = ('common', 'crypto', 'external', 'gnu', 'include', 'lib', 'sys')
# bmake runs every rule; it is started through the nbmake wrapper script.
ALWAYS_TOOLS = ('tools/make',)
_DEPENDENCY_NAMES = re.compile(r'(?:\.d|\.depend(?:\..*)?)\Z')
_PROGRAM = re.compile(r'[A-Za-z0-9_.+-]+')
# build.sh writes the nbmake-MACHINE wrapper; it runs bmake from tools/make.
WRAPPERS = (('nbmake-', 'tools/make'),)


def shared_makefile(name):
    return name == 'Makefile.inc' or name.startswith('Makefile.') or name.endswith('.mk')


def _relative(path, root):
    path = os.path.normpath(path)
    if path == root or not path.startswith(root + '/'):
        return None
    return path[len(root) + 1:]


def traced_headers(trace_path, sysroot):
    """Collect target headers from Clang's append-only CC_PRINT_HEADERS_FILE.

    The driver emits system includes even for failed configure probes. A
    symlink in the sysroot or the tool directory can give a file two names.
    Retain the physical file and the include spelling. Unknown input cannot
    authorize a narrower comparison.
    """
    try:
        if not stat.S_ISREG(os.lstat(trace_path).st_mode):
            return []
        root = os.path.realpath(sysroot, strict=True)
        aliases = {os.path.abspath(sysroot), root}
        result = set()
        with open(trace_path, encoding='utf-8') as stream:
            names = set()
            for line in stream:
                if not line.endswith('\n') or '\0' in line:
                    return []
                name = line[:-1]
                if '/usr/include/' in name:
                    names.add(name)
        for name in names:
            if not os.path.isabs(name):
                return []
            actual = os.path.realpath(name)
            physical = _relative(actual, root)
            spelling = next((p for alias in aliases if (p := _relative(name, alias))), None)
            if spelling and spelling.startswith('usr/include/'):
                if not physical or not physical.startswith('usr/include/'):
                    return []
                result.add(spelling)
            if physical and physical.startswith('usr/include/'):
                if not os.path.isfile(actual):
                    return []
                result.add(physical)
        return sorted(result)
    except (OSError, UnicodeError, ValueError):
        return []


def dependency_files(directory, root, observed=None):
    """Return OS-relative files named by the dependency files of one directory."""
    found = set()
    for name in sorted(os.listdir(directory)):
        if _DEPENDENCY_NAMES.search(name) is None:
            continue
        path = os.path.join(directory, name)
        if not stat.S_ISREG(os.lstat(path).st_mode):
            continue
        with open(path, 'rb') as handle:
            text = handle.read().decode('utf-8', 'surrogateescape')
        for token in text.replace('\\\n', ' ').split():
            token = token.rstrip(':')
            if observed is not None and token.endswith(('.h', '.c')):
                observed.add(os.path.basename(token))
            if token.startswith('/'):
                relative = _relative(token, root)
                if relative is not None:
                    found.add(relative)
                    if observed is not None and relative.endswith('.c'):
                        observed.add(relative)
    return found


def _executed(line, prefix):
    """Return the TOOLDIR/bin programs one log line runs, not ones it installs."""
    text = line.decode('utf-8', 'surrogateescape').strip()
    # bmake target banners, build.sh progress notes and wrapper creation name
    # a program without running it.
    if text.startswith(('---', '#', '===>')) or 'makewrapper:' in text:
        return set()
    tokens = text.split()
    if tokens and tokens[0].startswith(prefix) and tokens[0].endswith('install'):
        # An install command runs the installer; its last operand is the
        # destination being created.
        tokens = tokens[:-1]
    found = set()
    for token in tokens:
        start = token.find(prefix)
        while start >= 0:
            match = _PROGRAM.match(token, start + len(prefix))
            if match is not None:
                found.add(match.group(0))
            start = token.find(prefix, start + len(prefix))
    return found


def invoked_tools(log, tools):
    """Return the TOOLDIR/bin programs a stage build log runs."""
    prefix = os.path.join(tools, 'bin') + '/'
    names = set()
    with open(log, 'rb') as handle:
        for line in handle:
            names.update(_executed(line, prefix))
    return names


def log_sources(log, root):
    """Return OS-relative paths that commands in a stage build log read.

    Rules also read files that no dependency file lists, such as an awk script
    found through .PATH in another directory; the log names them in full.
    """
    prefix = root.rstrip('/') + '/'
    found = set()
    with open(log, 'rb') as handle:
        for line in handle:
            text = line.decode('utf-8', 'surrogateescape')
            start = text.find(prefix)
            while start >= 0:
                end = start
                while end < len(text) and not text[end].isspace() and text[end] not in '\'";:|<>()`,=':
                    end += 1
                relative = _relative(text[start:end], root.rstrip('/'))
                if relative is not None:
                    found.add(relative)
                start = text.find(prefix, end)
    return found


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def _regular_files(directory):
    for name in sorted(os.listdir(directory)):
        path = os.path.join(directory, name)
        info = os.lstat(path)
        if stat.S_ISREG(info.st_mode):
            yield name, path, info


def phase_inputs(objects, root, tools, log, observed=None):
    """Collect one phase's used directories from its object tree and log."""
    if paths.entry(objects) is None or paths.entry(log) is None:
        raise SDKError(f'LLVM stage inputs need the stage objects and build log: {objects}')
    invoked = {}
    for name in sorted(invoked_tools(log, tools)):
        program = os.path.join(tools, 'bin', name)
        if any(name.startswith(wrapper) for wrapper, _ in WRAPPERS):
            continue
        if paths.entry(program) is not None and stat.S_ISREG(os.lstat(program).st_mode):
            invoked[name] = _sha256(program)
    hashes = set(invoked.values())
    sizes = {os.lstat(os.path.join(tools, 'bin', name)).st_size for name in invoked}
    directories, used_tools, matched = set(), set(), set()
    tool_dirs = {}
    for current, subdirectories, _ in os.walk(objects):
        subdirectories.sort()
        relative = os.path.relpath(current, objects)
        relative = '' if relative == '.' else relative
        files = list(_regular_files(current))
        if not files or not relative:
            continue
        if relative == 'tools' or relative.startswith('tools/'):
            tool_dirs[relative] = (current, files)
            continue
        directories.add(relative)
        directories.update(os.path.dirname(name) for name in dependency_files(current, root, observed))
    for relative, (current, files) in sorted(tool_dirs.items()):
        used = relative in ALWAYS_TOOLS or relative in {tool for _, tool in WRAPPERS} or any(name.endswith('.a') for name, _, _ in files)
        for name, path, info in files:
            # Scripts such as genassym are installed from a generated, not
            # executable, file; compare content only.
            if info.st_size and info.st_size in sizes:
                value = _sha256(path)
                if value in hashes:
                    used = True
                    matched.add(value)
        if used:
            used_tools.add(relative)
    unmatched = sorted(name for name, value in invoked.items() if value not in matched)
    if unmatched:
        # A program without its object directory: keep every tool's inputs.
        used_tools = set(tool_dirs)
    unused = set()
    for relative, (current, _) in tool_dirs.items():
        owned = {relative} | {os.path.dirname(name) for name in dependency_files(current, root, observed)}
        if relative in used_tools:
            directories.update(owned)
        else:
            unused.update(owned)
    # The stage also builds the host tools; the log lines that compile a tool
    # the stage never runs name only that tool's sources.
    unused -= directories
    for relative in log_sources(log, root):
        if observed is not None and relative.endswith('.c'):
            observed.add(relative)
            observed.add(os.path.basename(relative))
        # A logged path may name a directory (cd, -I) or a file.
        if not os.path.isdir(os.path.join(root, relative)):
            relative = os.path.dirname(relative)
        if relative not in unused:
            directories.add(relative)
    directories.discard('')
    return dict(directories=directories, tools=sorted(used_tools), invoked=sorted(invoked),
                unmatched=unmatched)


def tree_rows(git, root, commit):
    """Return (mode, type, object id, path) rows of a commit, without trees."""
    output = git(root, 'ls-tree', '-r', '-z', '--full-tree', commit)
    rows = []
    for entry in output.split('\0'):
        if not entry:
            continue
        meta, _, path = entry.partition('\t')
        mode, kind, oid = meta.split(' ')
        rows.append((mode, kind, oid, path))
    return rows


def private_driver_headers(rows, receipts, root):
    """Find kernel-only headers outside the stage's observed inputs.

    bsd.kinc.mk installs a header under INCSDIR with its original name.
    A directory can have a different name in usr/include/dev. Check both
    phases against the actual source bytes before narrowing the selection.
    Keep every possible exporter, including ambiguous installed names.
    """
    names, required = set(), set()
    for receipt in receipts.values():
        exported = set()
        outputs = receipt.get('outputs')
        if not isinstance(outputs, dict):
            return []
        for path, meta in outputs.items():
            if not isinstance(meta, dict):
                return []
            if not path.startswith('usr/include/') or meta.get('kind') == 'directory':
                continue
            name = os.path.basename(path)
            names.add(name)
            if path.startswith('usr/include/dev/'):
                if meta.get('kind') != 'file' or not isinstance(meta.get('sha256'), str):
                    return []
                exported.add((name, meta['sha256']))
        if not exported:
            return []
        required.update(exported)
    drivers = {path: oid for mode, _, oid, path in rows
               if path.startswith('sys/dev/') and mode in ('100644', '100755')}
    owners = {os.path.dirname(path) for path in drivers if os.path.basename(path) == 'Makefile'}
    expected = {name for name, _ in required}
    candidates = []
    for path, oid in drivers.items():
        parent, name = os.path.split(path)
        if name in expected:
            # Never use a different checkout's bytes as evidence for this commit.
            try:
                with open(os.path.join(root, path), 'rb') as source:
                    blob = source.read()
            except OSError:
                return []
            header = f'blob {len(blob)}\0'.encode('ascii')
            if hashlib.sha1(header + blob, usedforsecurity=False).hexdigest() != oid:
                return []
            required.discard((name, hashlib.sha256(blob).hexdigest()))
        elif name not in names and name.endswith('.h') and parent != 'sys/dev' and parent not in owners:
            candidates.append(path)
    return [] if required else sorted(candidates)


def selected_rows(rows, directories, private_headers=(), *, link_base=False):
    selected = selected_directories(directories, private_headers, link_base=link_base)
    return [row for row in rows if selected_path(row[3], selected)]


def selected_directories(directories, private_headers=(), *, link_base=False):
    """Prepare the same path selector for full digests and commit deltas."""
    parents = set()
    for directory in directories:
        while directory:
            directory = os.path.dirname(directory)
            parents.add(directory)
    return set(directories), parents, set(private_headers), link_base


def selected_path(path, selected):
    """Whether a path contributes to the stage input digest."""
    used, parents, private_headers, link_base = selected
    parent, name = os.path.split(path)
    top = path.split('/', 1)[0]
    if shared_makefile(name):
        return True
    if name.endswith('.md'):
        return False
    if parent in used or (parent in parents and name.startswith('Makefile')):
        return True
    # The two link targets do not install driver headers or build modules.
    # A producer that reads a file directly still selects its directory above.
    if link_base and path.startswith(('sys/dev/', 'sys/modules/')):
        return False
    return (path in FIXED_FILES or
            any(path.startswith(tree + '/') for tree in FIXED_TREES) or
            (name.startswith('Makefile') and top in HEADER_ROOTS) or
            (top in HEADER_ROOTS and name.endswith('.h') and path not in private_headers))


def selected_inputs_changed(git, root, built, current, directories, private_headers=(), *,
                            link_base=False, unread_files=(), receipts=None):
    """Return whether selected source paths differ between two commit trees."""
    if built == current:
        return False
    selected = selected_directories(directories, private_headers, link_base=link_base)
    def changed_files():
        return git(root, 'diff-tree', '--no-commit-id', '--no-ext-diff', '--no-renames', '-r',
                   '--raw', '-z', built, current, '--')

    # The selector and the two phase checks use the same immutable Git pair.
    output = (receipts.once(('llvm-tree-delta', root, built, current), changed_files)
              if receipts is not None else changed_files())
    # Only content edits are eligible. Creation, removal, mode changes and
    # link replacement can change include lookup, including __has_include.
    unused = set(unread_files) if link_base else set()
    entries = iter(output.rstrip('\0').split('\0')) if output else iter(())
    for meta in entries:
        path = next(entries, None)
        if not path or not meta.startswith(':'):
            raise SDKError('invalid Git tree change for LLVM inputs')
        if path in unused and meta.startswith(':100644 100644 ') and meta.endswith(' M'):
            continue
        if selected_path(path, selected):
            return True
    return False


def inputs_digest(rows, directories, private_headers=(), *, link_base=False):
    lines = ''.join(f'{mode} {kind} {oid}\t{path}\n'
                    for mode, kind, oid, path in selected_rows(rows, directories, private_headers, link_base=link_base))
    return hashlib.sha256(lines.encode('utf-8', 'surrogateescape')).hexdigest()


def stage_key(target, llvm_source, compiler, digest, *, libedit=None, libedit_source=None,
              unread_files=()):
    material = dict(format='emberbsd-llvm-stage-key', version=3, target=target,
                    libedit=libedit, libedit_source=libedit_source,
                    inputs=digest, llvm_source=llvm_source, compiler=compiler)
    if unread_files:
        material['unread_files'] = unread_files
    encoded = json.dumps(material, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def unread_system_files(rows, observed, runtime_root, receipts):
    """Exclude content edits only after both Clang builds and OS dependencies.

    sys/sys installs headers by basename. For other include directories,
    require the same regular installed path in both phases. The base uses
    kernel sources through .PATH, such as subr_acl_nfs4.c in libc. Require a
    measured source in that directory and retain every ambiguous basename.
    """
    if not runtime_root or not any(name.endswith('.h') for name in observed):
        return []
    used = set(observed)
    for phase in ('bootstrap', 'full'):
        trace = os.path.join(runtime_root, phase + '-work', 'clang-headers.json')
        try:
            if not stat.S_ISREG(os.lstat(trace).st_mode):
                return []
            names = jsonio.read_json(trace)
            if (not isinstance(names, list) or not names or
                    not all(isinstance(name, str) and name.startswith('usr/include/') and
                            os.path.normpath(name) == name for name in names)):
                return []
            used.update(os.path.basename(name) for name in names)
        except (SDKError, OSError, ValueError):
            return []
    # An installed header selects its whole source directory. Without an
    # object directory, only individual C files can enter through .PATH or
    # an include. Keep every dependency and ambiguous basename in that case.
    includes = receipts['headers']['outputs']
    base = receipts['base']['outputs']
    header_dirs = set()
    candidates = []
    unused = []
    for mode, kind, _, path in rows:
        if mode != '100644' or kind != 'blob' or not path.startswith('sys/'):
            continue
        parent, name = os.path.split(path)
        if not re.fullmatch(r'sys/[a-zA-Z0-9_-]+', parent):
            continue
        if name.endswith('.c') and name not in used:
            candidates.append((parent, path))
        if not name.endswith('.h'):
            continue
        installed = 'usr/include/' + path[4:]
        header = includes.get(installed)
        if header and header.get('kind') == 'file' and header == base.get(installed):
            header_dirs.add(parent)
        elif parent != 'sys/sys':
            continue
        if name not in used:
            unused.append(path)
    borrowed = {directory for directory in header_dirs
                if all(not os.path.lexists(os.path.join(receipt['paths']['objects'], directory))
                       for receipt in receipts.values())}
    if any(os.path.dirname(path) == 'sys/kern' and path.endswith('.c') for path in observed):
        borrowed.add('sys/kern')
    unused.extend(path for parent, path in candidates if parent in borrowed)
    return sorted(unused)


def make_record(receipts, git, target, *, link_base=False, runtime_root=None):
    """Record the inputs of a completed stage set from its phase receipts."""
    if set(receipts) != set(PHASES):
        raise SDKError('LLVM stage inputs need the headers and base receipts')
    first = receipts['headers']
    for phase, receipt in receipts.items():
        if (receipt.get('format') != 'emberbsd-llvm-os-stage' or receipt.get('phase') != phase or
                receipt.get('qualification') != 'built-and-inspected'):
            raise SDKError('LLVM stage inputs need completed stage receipts')
        if receipt['paths']['os'] != first['paths']['os']:
            raise SDKError('LLVM stage phases use different OS checkouts')
        if receipt['sources']['os']['commit'] != first['sources']['os']['commit']:
            raise SDKError('LLVM stage phases were built from different OS commits')
    root = first['paths']['os']
    commit = first['sources']['os']['commit']
    directories, phases, observed = set(), {}, set()
    for phase in PHASES:
        receipt = receipts[phase]
        log = os.path.join(receipt['paths']['destination'], '.prebuild-sdk-build.log')
        found = phase_inputs(receipt['paths']['objects'], root, receipt['paths']['tools'], log, observed)
        directories |= found.pop('directories')
        phases[phase] = found
    directories = sorted(directories)
    base = receipts['base']['signature']
    rows = tree_rows(git, root, commit)
    if link_base:
        for phase, receipt in receipts.items():
            goal = 'bootstrap-llvm-headers' if phase == 'headers' else 'bootstrap-llvm'
            if (receipt['plan'][-1][-1] != goal or
                    any(path.startswith('usr/include/dev/') and meta.get('kind') != 'directory'
                        for path, meta in receipt['outputs'].items())):
                raise SDKError('LLVM link base includes an unexpected header tree or build goal')
        # A machine-private header (for example, in a bus driver) is
        # neither an installed API nor a direct compiler input. Keep all
        # include trees, ambiguous installed names and local makefile owners.
        installed = {os.path.basename(path) for receipt in receipts.values()
                     for path in receipt['outputs'] if path.startswith('usr/include/')}
        owners = {os.path.dirname(path) for _, _, _, path in rows
                  if path.startswith('sys/arch/') and os.path.basename(path) == 'Makefile'}
        private = sorted(path for mode, _, _, path in rows
                         if mode in ('100644', '100755') and path.startswith('sys/arch/')
                         and path.endswith('.h') and '/include/' not in path
                         and os.path.dirname(path) not in owners
                         and os.path.basename(path) not in installed)
    else:
        private = private_driver_headers(rows, receipts, root)
    unused = unread_system_files(rows, observed, runtime_root, receipts) if link_base else []
    digest = inputs_digest(rows, directories, private, link_base=link_base)
    return dict(format=FORMAT, version=VERSION, target=target, os_commit=commit, unread_files=unused,
                directories=directories, phases=phases, inputs=digest, private_headers=private, link_base=link_base,
                key=stage_key(target, base['llvm_source'], base['compiler'], digest,
                              libedit=base.get('libedit'), libedit_source=first['paths'].get('libedit-source'), unread_files=unused))


def read_record(path):
    record = jsonio.read_json(path)
    if (not isinstance(record, dict) or record.get('format') != FORMAT or
            type(record.get('version')) is not int or record['version'] != VERSION or
            type(record.get('link_base', False)) is not bool or
            not isinstance(record.get('unread_files', []), list) or
            not all(isinstance(name, str) and re.fullmatch(r'sys/[a-zA-Z0-9_-]+/[^/]+\.[ch]', name)
                    for name in record.get('unread_files', [])) or
            not isinstance(record.get('directories'), list) or
            not all(isinstance(value, str) and value and not value.startswith('/') and
                    '..' not in value.split('/') for value in record['directories']) or
            not isinstance(record.get('private_headers', []), list) or
            not all(isinstance(value, str) and value.startswith(('sys/dev/', 'sys/arch/')) and value.endswith('.h') and
                    '..' not in value.split('/') for value in record.get('private_headers', [])) or
            not isinstance(record.get('key'), str) or re.fullmatch('[0-9a-f]{64}', record['key']) is None or
            not isinstance(record.get('inputs'), str) or
            re.fullmatch('[0-9a-f]{64}', record['inputs']) is None or
            not isinstance(record.get('os_commit'), str) or
            re.fullmatch('[0-9a-f]{40}', record['os_commit']) is None):
        raise SDKError(f'invalid LLVM stage input record: {path}')
    return record


def write_record(path, record):
    """Publish a complete record once; an existing record must be identical."""
    if paths.entry(path) is not None:
        if read_record(path) != record:
            raise SDKError(f'LLVM stage input record differs: {path}')
        return
    partial = path + '.partial-' + str(os.getpid())
    jsonio.write_json(partial, record, exclusive=True)
    try:
        os.link(partial, path)
    except FileExistsError:
        if read_record(path) != record:
            raise SDKError(f'LLVM stage input record differs: {path}') from None
    finally:
        os.unlink(partial)
