#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause
# Origin: EmberBSD contributors (AI-assisted).
r"""Print the recipe digest of one evaluated pkgsrc package.

The recipe digest is the part of a package's reuse key that comes from its
own recipe; reuse_key in scripts/cross-bulk.sh adds the provider interfaces
(scripts/cross_bulk_provider.py). The target ABI is among the evaluated
variables. It covers, after the selected pkgsrc root is replaced by a fixed
token:

* the evaluated values of the build-relevant variables that cross-bulk.sh
  queries with EMBERBSD_KEY_QUERY=yes (build_input_names: package name and
  path, distfiles, patches, options, languages and tools, configure, CMake
  and Meson arguments, make and install environment, targets and
  directories, compiler flags and programs, dependency patterns, the cross
  context, the native toolset selection and its C++ runtime ABI namespace; a
  target ABI field without a value is not part of the digest);
  PATH without directories in the work directory;
* the effective pkgsrc build options of each dependency;
* every non-makefile file of the recipe directory, `distinfo`, patches,
  files and local patches, byte for byte; parsed makefiles use their logical
  statements with full and inline comments removed;
* every other parsed makefile: pkgsrc infrastructure, shared recipe
  fragments, `buildlink3.mk` files and `MAKECONF`, after comment and known
  build-path normalization;
* the prepared target compiler identity and effective command, or the
  resolved tool, its SHA256 and --version output for other programs.

Comments and blank lines in a makefile are not part of it, so a comment
rebuilds nothing. Its assignments and conditionals are:
the evaluated variables above are not every variable that a build reads
(SUBST_SED.*, BUILDLINK_TRANSFORM, the hardening and wrapper settings, ...).
Files under the work directory (pkgsrc's generated makevars) and pkgsrc's
build-options.* cache files, whose values are the dependency build options
above, are skipped.

Usage: cross-bulk-inputs.py --pkgsrc DIR --wrkdir DIR --names 'NAME ...'
The values follow on standard input, one line per name, in the same order.
The names must include .CURDIR, .MAKE.MAKEFILES and PKGNAME. Any error
prints nothing and exits 1.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import shlex
import subprocess
import sys
from cross_build_paths import (BUILD_PATH_TOKENS, add_makeconf_directory_roots,
                               normalize_job_value, normalize_makefile, normalize_path,
                               normalize_search_path)

SCHEMA = 'cross-bulk-inputs-v3'
TOKEN = '@PKGSRCDIR@'
TREES = ('PATCHDIR', 'FILESDIR')
PATH_STORAGE_VARIABLES = frozenset(BUILD_PATH_TOKENS.keys() |
                                   {'CCACHE_DIR', 'CCACHE_BASEDIR', 'WRKDIR'})
JOB_VARIABLES = re.compile(r'^MAKE_JOBS(?:\.[A-Za-z0-9_+./-]+)?$')
MAKEFILE_NAME = re.compile(r'^(?:Makefile.*|.*\.mk)$')
# Compiler variables whose programs identify the toolchain.
TOOL_VARIABLES = ('CC', 'CXX', 'CPP', 'FC', 'NATIVE_CC', 'LD', 'AS', 'AR', 'NM', 'RANLIB',
                  'OBJCOPY', 'STRIP')
# The target ABI. A field without a value selects nothing and is not in the
# digest, so adding such a field keeps the keys of builds that do not use it.
TARGET_ABI_VARIABLES = ('MACHINE_ARCH', 'OPSYS', 'OS_VERSION', 'EMBERBSD_CROSS_TARGET',
                        'EMBERBSD_NATIVE_CXX_ABI_NAMESPACE')


class InputError(ValueError):
    """The inputs cannot be identified reliably."""


def inside(path, root):
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def path_roots(values, pkgsrc, given, work, wrkdir):
    """Return only caller-known paths whose location cannot affect artifacts."""
    roots = {str(pkgsrc): TOKEN, given: TOKEN}
    if work is not None:
        roots[str(work)] = '@WRKDIR@'
    if wrkdir:
        roots[os.path.abspath(wrkdir)] = '@WRKDIR@'
    for name, token in BUILD_PATH_TOKENS.items():
        value = values.get(name, '')
        if not value or not os.path.isabs(value):
            continue
        path = os.path.normpath(value)
        roots[path] = token
        real = os.path.realpath(path)
        roots[real] = token
    add_makeconf_directory_roots(values.get('MAKECONF', ''), roots)
    # A native LOCALBASE follows its declared host prefix above. Other
    # runtime prefixes and arbitrary compiler input paths remain significant.
    # Only the first word of the command is verified as a tool below.
    for name in TOOL_VARIABLES:
        try:
            words = shlex.split(values.get(name, ''))
        except ValueError:
            continue
        if words and os.path.isabs(words[0]) and os.path.isfile(words[0]):
            resolved = os.path.realpath(words[0])
            roots[os.path.normpath(words[0])] = '@TOOL@/' + Path(resolved).name
            roots[resolved] = '@TOOL@/' + Path(resolved).name
    return roots


def tool_identities(values, work, root, roots):
    """The identity of each compiler that the build uses: its resolved path,
    the SHA256 of the program and its --version answer. A rebuilt or
    replaced toolchain at the same path gives another digest."""
    directories = [entry for entry in values.get('PATH', '').split(':')
                   if entry and not (work is not None and inside(Path(entry).resolve(), work))]
    # pkgsrc puts the cross tools context, not its bin directory, in PATH.
    if values.get('EMBERBSD_CROSS_TOOLS'):
        directories.append(os.path.join(values['EMBERBSD_CROSS_TOOLS'], 'bin'))
    tools = {}
    binary_digests = {}
    versions = {}
    target_id = values.get('_EMBER_TARGET_COMPILER_ID', '')
    if target_id and not re.fullmatch(r'[0-9a-f]{64}', target_id):
        raise InputError('_EMBER_TARGET_COMPILER_ID must be a lowercase SHA256')
    cross_tools = values.get('EMBERBSD_CROSS_TOOLS', '')
    cross_tools_root = Path(cross_tools).resolve() if cross_tools else None
    for name in TOOL_VARIABLES:
        raw_command = values.get(name, '')
        try:
            words = shlex.split(raw_command)
        except ValueError as error:
            raise InputError(f'invalid {name} command: {error}') from error
        if not words:
            continue
        program = words[0]
        found = program if os.path.isabs(program) else shutil.which(program, path=os.pathsep.join(directories))
        if not found or not os.path.isfile(found):
            tools[name] = ['missing', program]
            continue
        real = os.path.realpath(found)
        before = os.stat(found)
        identity = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
        target_compiler = (target_id and name in ('CC', 'CXX', 'CPP', 'FC') and
                           cross_tools_root is not None and
                           inside(Path(real).resolve(), cross_tools_root))
        # The prepared target.mk compiler ID is the verified content identity
        # for target drivers. It avoids hashing the same large Clang binaries
        # and starting version probes once per package. Other host tools still
        # use direct binary and version evidence.
        if target_compiler:
            binary_sha = target_id
        elif identity in binary_digests:
            binary_sha = binary_digests[identity]
        else:
            digest = hashlib.sha256()
            prefix = bytearray()
            wrapper = bytearray() if before.st_size <= 262144 else None
            with open(real, 'rb') as stream:
                for block in iter(lambda: stream.read(1 << 20), b''):
                    digest.update(block)
                    if len(prefix) < 65536:
                        prefix.extend(block[:65536 - len(prefix)])
                    if wrapper is not None:
                        wrapper.extend(block)
            binary_sha = digest.hexdigest()
            # Generated compiler wrappers are small shell scripts. Hash their
            # normalized contents, captured during the binary read above.
            if wrapper is not None and bytes(prefix).startswith(b'#!') and b'\0' not in prefix:
                script = normalize_path(bytes(wrapper).decode('utf-8', 'surrogateescape'), roots)
                binary_sha = hashlib.sha256(script.encode('utf-8', 'surrogateescape')).hexdigest()
            binary_digests[identity] = binary_sha
        invocation = (found, identity)
        if target_compiler:
            version_text = ''
        elif invocation in versions:
            version_text = versions[invocation]
        else:
            try:
                # Do not pass untrusted compiler command arguments to a
                # version probe. The complete evaluated command is keyed below.
                result = subprocess.run([found, '--version'], stdin=subprocess.DEVNULL, capture_output=True,
                                        timeout=60)
                version_text = result.stdout.decode('utf-8', 'replace')
            except (OSError, subprocess.SubprocessError):
                version_text = ''
            versions[invocation] = version_text
        after = os.stat(found)
        if identity != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise InputError('compiler changed during input inspection: ' + found)
        command = normalize_path(raw_command, roots)
        version = normalize_path(version_text, roots)
        tools[name] = [normalize_path(real, roots), binary_sha, version, command]
    return tools


def digest_inputs(pkgsrc, wrkdir, values):
    for required in ('.CURDIR', '.MAKE.MAKEFILES', 'PKGNAME'):
        if required not in values:
            raise InputError('missing variable ' + required)
    given = os.path.abspath(pkgsrc)
    pkgsrc = Path(pkgsrc).resolve(strict=True)
    work = Path(wrkdir).resolve() if wrkdir else None
    roots = path_roots(values, pkgsrc, given, work, wrkdir)
    curdir = Path(values['.CURDIR']).resolve(strict=True)
    if not inside(curdir, pkgsrc):
        raise InputError('recipe outside the selected pkgsrc root')
    own = {}

    def key_of(path):
        if inside(path, pkgsrc):
            return 'pkgsrc/' + path.relative_to(pkgsrc).as_posix()
        portable = normalize_path(str(path), roots)
        if portable != str(path):
            return 'external:' + portable
        return 'external:' + hashlib.sha256(str(path).encode()).hexdigest()[:16]

    def add(path):
        path = Path(path)
        if not path.is_absolute():
            path = curdir / path
        if path.is_symlink() and path.is_dir():
            raise InputError('directory symlink in package inputs')
        resolved = path.resolve()
        if work is not None and inside(resolved, work):
            return
        own[key_of(resolved)] = resolved if resolved.is_file() else None

    for path in sorted(curdir.iterdir()):
        if path.is_file():
            add(path)
    if values.get('DISTINFO_FILE'):
        add(values['DISTINFO_FILE'])
    trees = [values.get(name, '') for name in TREES]
    local = values.get('LOCALPATCHES', '')
    if local and values.get('PKGPATH'):
        trees.append(str(Path(local) / values['PKGPATH']))
    for value in trees:
        if not value:
            continue
        tree = Path(value) if Path(value).is_absolute() else curdir / value
        if tree.is_dir():
            for path in sorted(tree.rglob('*')):
                if path.is_symlink() and path.is_dir():
                    raise InputError('directory symlink in package inputs')
                if path.is_file():
                    add(path)
    makefile_list = values['.MAKE.MAKEFILES'].split()
    if not makefile_list:
        raise InputError('bmake did not report loaded makefiles')
    parsed_makefiles = set()
    for value in makefile_list:
        path = Path(value) if Path(value).is_absolute() else curdir / value
        parsed_makefiles.add(path.resolve())
    files = []
    for key, path in sorted(own.items()):
        if path is None:
            file_digest = 'missing'
        elif path in parsed_makefiles or path.parent == curdir and MAKEFILE_NAME.fullmatch(path.name):
            text = path.read_bytes().decode('utf-8', 'surrogateescape')
            content = '\n'.join(normalize_makefile(text, roots)).encode('utf-8', 'surrogateescape')
            file_digest = hashlib.sha256(content).hexdigest()
        else:
            file_digest = hashlib.sha256(path.read_bytes()).hexdigest()
        files.append([key, file_digest])
    options = dict(entry.split('=', 1) for entry in values.get('_EMBER_PROVIDER_OPTIONS', '').split())
    cache = values.get('PBULK_CACHE_DIRECTORY')
    cache = Path(cache).resolve() if cache else None
    shared = {}
    for value in makefile_list:
        path = Path(value) if Path(value).is_absolute() else curdir / value
        resolved = path.resolve()
        key = key_of(resolved)
        if key in own or (work is not None and inside(resolved, work)) or \
                (cache is not None and resolved.parent == cache and resolved.name.startswith('build-options.')):
            continue
        if not resolved.is_file():
            shared[key] = 'missing'
            continue
        content = resolved.read_bytes().decode('utf-8', 'surrogateescape')
        config = roots if roots.get(str(resolved)) == '@MAKECONF@' else None
        lines = normalize_makefile(content, roots, config_roots=config)
        if lines:
            shared[key] = hashlib.sha256('\n'.join(lines).encode('utf-8', 'surrogateescape')).hexdigest()
    root = str(pkgsrc)
    variables = {}
    for name, value in values.items():
        if name in ('.MAKE.MAKEFILES', 'PBULK_CACHE_DIRECTORY', '_EMBER_PROVIDER_OPTIONS'):
            continue
        if name in PATH_STORAGE_VARIABLES or JOB_VARIABLES.fullmatch(name):
            continue
        if name == 'PATH':
            value = normalize_search_path(value, roots,
                                          ambient=os.environ.get('PATH', '').split(os.pathsep),
                                          exclude_roots=(work,) if work is not None else ())
        if name == 'MAKE_FLAGS':
            value = normalize_job_value(value)
        # Runtime PREFIX is a target-visible install path and remains literal.
        if name != 'PREFIX':
            value = normalize_path(value, roots)
        if name in TARGET_ABI_VARIABLES and not value:
            continue
        variables[name] = value
    document = {'schema': SCHEMA, 'files': files, 'commands': shared, 'variables': variables,
                'tools': tool_identities(values, work, root, roots),
                'provider_build_options': {name: value for name, value in options.items() if value}}
    if values.get('_EMBER_TARGET_COMPILER_ID'):
        document['target_compiler_id'] = values['_EMBER_TARGET_COMPILER_ID']
    data = json.dumps(document, sort_keys=True, separators=(',', ':')).encode()
    return hashlib.sha256(data).hexdigest()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n', 1)[0])
    parser.add_argument('--pkgsrc', required=True)
    parser.add_argument('--wrkdir', default='')
    parser.add_argument('--names', required=True)
    args = parser.parse_args(argv)
    names = args.names.split()
    lines = sys.stdin.read().split('\n')
    if lines and lines[-1] == '':
        lines.pop()
    try:
        if len(names) != len(set(names)) or len(lines) != len(names):
            raise InputError('one value line per variable name is required')
        print(digest_inputs(args.pkgsrc, args.wrkdir, dict(zip(names, lines))))
    except (OSError, UnicodeError, InputError) as error:
        print('cross-bulk-inputs: ' + str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
