# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Generate CMake rules from the SDK's selected Clang commands."""

import hashlib
import os
from pathlib import Path
import shlex

from . import jsonio, paths
from .errors import SDKError


def stamp(path):
    try:
        return list(paths.stable_identity(path.stat()))
    except FileNotFoundError:
        return None


def binding(config, target, definition, root):
    """Reuse installed commands or prepare one set per local SDK selection."""
    from .app_inputs import BUILD, IMPORT, ARTIFACT, INCOMPLETE
    from .process import ContextLocks
    if (root / INCOMPLETE).exists():
        raise SDKError('cannot select an incomplete application sysroot')
    host = Path(config['host_prefix'])
    installed = Path(config['state_dir']) / 'toolchains' / target
    if (installed / 'commands.json').is_file():
        return installed
    # A source workspace can use a built sysroot without an installed toolchain.
    # This local index selects commands. It is not a package or object reuse key.
    files = [host / 'bin' / name for name in ('clang', 'clang++', 'ld.lld')]
    files.extend(root / name for name in (BUILD, IMPORT, ARTIFACT, INCOMPLETE))
    identity = [(str(path), stamp(path)) for path in files]
    key = hashlib.sha256(jsonio.json_bytes([target, identity])).hexdigest()
    parent = Path(config['state_dir']) / 'app-toolchains'
    parent.mkdir(parents=True, exist_ok=True)
    destination = parent / key
    if not (destination / 'commands.json').is_file():
        with ContextLocks([str(destination)], str(parent), wait=True):
            if not (destination / 'commands.json').is_file():
                from . import application_toolchain, sysroot_package
                runtime = application_toolchain.load_clang_runtime(str(root), target=target)
                sysroot_package.prepare_compiler_binding(config, {'destination': str(root)},
                    destination, definition['triplet'], runtime)
    return destination


def _literal(value):
    text = str(value)
    if any(c in text for c in ('\n', '\r', ';', ']==]', '\0')):
        raise SDKError('unsupported character in CMake input')
    return '[==[' + text + ']==]'


def toolchain(host, root, commands, definition, cache):
    """Only plain object compilation bypasses the operation-aware driver."""
    from .compiler_bindings import compiler_argv
    record = jsonio.read_json(commands / 'commands.json')
    if record.get('version') != 1 or 'native_cxx_runtime' in record:
        raise SDKError('expected a target compiler binding')
    values = {
        'SYSTEM_NAME': 'NetBSD', 'SYSTEM_PROCESSOR': definition['arch'],
        'FIND_ROOT_PATH': root, 'FIND_ROOT_PATH_MODE_PROGRAM': 'NEVER',
        'FIND_ROOT_PATH_MODE_INCLUDE': 'ONLY', 'FIND_ROOT_PATH_MODE_LIBRARY': 'ONLY',
        'FIND_ROOT_PATH_MODE_PACKAGE': 'ONLY', 'PREFIX_PATH': '/usr/pkg',
        'AR': host / 'bin/llvm-ar', 'RANLIB': host / 'bin/llvm-ranlib',
        'READELF': host / 'bin/llvm-readelf', 'NM': host / 'bin/llvm-nm', 'STRIP': host / 'bin/llvm-strip',
        'LINKER': host / 'bin/ld.lld', 'OBJCOPY': host / 'bin/llvm-objcopy',
        'OBJDUMP': host / 'bin/llvm-objdump', 'EXPORT_COMPILE_COMMANDS': 'ON',
    }
    for language, role, name in (('C', 'cc', 'clang'), ('CXX', 'cxx', 'clang++')):
        argv = compiler_argv(record, role, ['-c'])
        if (argv[0] != str(host / 'bin' / name) or '--sysroot=' + str(root) not in argv or
                '--target=' + definition['triplet'] not in argv or argv[-1] != '-c'):
            raise SDKError('compiler commands differ from the selected SDK or target')
        values[language + '_COMPILER'] = commands / role
        values[language + '_COMPILER_AR'] = values['AR']
        values[language + '_COMPILER_RANLIB'] = values['RANLIB']
        values[language + '_COMPILE_OBJECT'] = (shlex.join(argv[:-1]) +
            ' <DEFINES> <INCLUDES> <FLAGS> -o <OBJECT> -c <SOURCE>')
        if cache:
            values[language + '_COMPILER_LAUNCHER'] = host / 'bin/ccache'
    lines = [f'set(CMAKE_{key} {_literal(value)})' for key, value in values.items()]
    lines.append(f'set(PKG_CONFIG_EXECUTABLE {_literal(host / "bin/pkg-config")})')
    return '\n'.join(lines) + '\n'


def environment(host, root, cache_dir):
    # Do not inherit native search paths, flags or toolchain choices from a shell.
    env = {key: os.environ[key] for key in ('HOME', 'USER', 'TMPDIR', 'TERM') if key in os.environ}
    env.update(PATH=os.pathsep.join(str(host / part) for part in ('bin', 'sbin', 'gnu/bin')),
               LC_ALL='C', PKG_CONFIG_SYSROOT_DIR=str(root), PKG_CONFIG_PATH='',
               PKG_CONFIG_LIBDIR=os.pathsep.join(str(root / part) for part in
                   ('usr/pkg/lib/pkgconfig', 'usr/pkg/share/pkgconfig', 'usr/lib/pkgconfig')),
               CCACHE_DIR=str(cache_dir))
    return env
