# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Build a CMake application with an installed SDK. Only deps can download packages."""

import argparse
import os
from pathlib import Path
import re
import subprocess

from . import app_cmake, jsonio, prefix_lock
from .cpu_capacity import resolve_jobs
from .errors import SDKError
from .process import ContextLocks
from .targets import target_definition

PROJECT = 'ember-app.json'
BUILD = '.ember-build'


def _project(value):
    from .client_config import _parse_root
    if not isinstance(value, dict) or set(value) - {'target', 'name', 'packages', 'ccache'}:
        raise SDKError(f'{PROJECT} accepts target, name, packages and ccache')
    target_definition(value.get('target'))
    name = value.get('name')
    if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.+-]*', name):
        raise SDKError('name must be one CMake executable target')
    roots = value.get('packages', [])
    if not isinstance(roots, list) or any(not isinstance(v, str) for v in roots):
        raise SDKError('packages must be a list of Ports roots')
    if type(value.get('ccache', False)) is not bool:
        raise SDKError('ccache must be a boolean')
    return dict(value, packages=sorted({_parse_root(v, PROJECT) for v in roots}), ccache=value.get('ccache', False))


def _init(source, args):
    name = args.name or re.sub('[^A-Za-z0-9_]', '_', source.name) or 'hello'
    project = _project(dict(name=name, target=args.target, packages=args.package, ccache=args.ccache))
    skeleton = not any(p.name != '.git' for p in source.iterdir())
    if not skeleton and not (source / 'CMakeLists.txt').is_file():
        raise SDKError('run init in an empty directory or a CMake project')
    jsonio.write_json(source / PROJECT, project)
    if skeleton:
        with (source / 'main.c').open('x') as stream:
            stream.write('#include <stdio.h>\n\nint\nmain(void)\n{\n\tputs("Hello, EmberBSD!");\n\treturn 0;\n}\n')
        with (source / 'CMakeLists.txt').open('x') as stream:
            stream.write('cmake_minimum_required(VERSION 3.22)\n'
                         f'project({name} LANGUAGES C)\nadd_executable({name} main.c)\n'
                         'enable_testing()\nadd_test(NAME elf COMMAND "${CMAKE_READELF}" '
                         '-h "$<TARGET_FILE:' + name + '>")\n'
                         'set_tests_properties(elf PROPERTIES PASS_REGULAR_EXPRESSION "Machine:")\n')
    print(f'Created {PROJECT} for {name}. Run ember-sdk app build with a prepared SDK.')
    return 0


def _selection(config, target):
    from .client_config import install_paths, target_sysroot
    host = Path(config['host_prefix']).resolve()
    triplet = target_definition(target)['triplet']
    repos = [r for r in config['repositories'].values() if r.get('target', {}).get('triplet') == triplet]
    if len(repos) > 1 or (repos and not target_sysroot(repos[0])):
        raise SDKError('select one application sysroot for ' + target)
    root = Path(repos[0]['sysroot']) if repos else host / 'sysroots' / target
    db = install_paths(repos[0])[1] if repos else root / 'usr/pkg/pkgdb'
    databases = [(r, install_paths(r)[1]) for r in config['repositories'].values()
                 if r.get('host') and install_paths(r)[0].resolve() == host]
    if not databases:
        raise SDKError('select a native SDK repository for the host prefix')
    if repos:
        databases.append((repos[0], db))
    return host, root.resolve(), databases, db


def _deps(config, project):
    from . import sdk_client
    host, root, repos, db = _selection(config, project['target'])
    requested = project['packages']
    if any(not v.endswith('@native') for v in requested) and not any(r.get('target') for r, _ in repos):
        raise SDKError('configure a target package repository for application dependencies')
    # Serialize preparation for this writable prefix. A waiter repeats the
    # local inventory after the previous installer finishes.
    with ContextLocks([str(host / 'pkgdb')], str(host), wait=True):
        with prefix_lock.reading(sorted({db, *(path for _, path in repos)})):
            found = _installed_roots(host, repos, requested)
            missing = [v for v in requested if v not in found]
            for tool, name in (('cmake', 'cmake'), ('ninja', 'ninja-build'), ('pkg-config', 'pkgconf')):
                if not os.access(host / 'bin' / tool, os.X_OK):
                    missing.append('devel/' + name + '@native')
            args = ['install']
            if not all(os.access(host / 'bin' / tool, os.X_OK) for tool in
                       ('clang', 'clang++', 'ld.lld', 'llvm-ar', 'llvm-ranlib', 'ccache')):
                args.extend(('--set', 'sdk-c'))
            if not root.is_dir():
                args.extend(('--target', project['target']))
            for name in dict.fromkeys(missing):
                args.extend(('--package', name))
        if len(args) == 1:
            print('All selected application dependencies are installed.')
            return 0
        selected = dict(config, repositories={k: v for k, v in config['repositories'].items()
                                             if any(v is repo for repo, _ in repos)})
        return sdk_client.main(args, default_config=selected)


def _installed_roots(host, repos, requested):
    if not requested:
        return {}
    from .host_prefix import load_host_prefix
    from .package_install import installed_inventory
    native = load_host_prefix(str(host), required_roles=('pkg_info',))
    found = {}
    for repo, _ in repos:
        if any(v.endswith('@native') == bool(repo.get('host')) for v in requested):
            for record in installed_inventory(native, repo):
                if record['root'] in requested:
                    found[record['root']] = record['pkgname']
    return found


def _check_roots(host, repos, requested):
    found = _installed_roots(host, repos, requested)
    missing = sorted(set(requested) - found.keys())
    if missing:
        raise SDKError('missing ' + ', '.join(missing) + '. Run ember-sdk app deps')
    return found


def _run(argv, env, descriptors):
    subprocess.run(argv, env=env, pass_fds=descriptors, check=True)


def _build(config, project, source, work, args, host, root, repos, descriptors):
    from . import jobserver
    target = project['target']
    definition = target_definition(target)
    jobs = resolve_jobs(args.jobs)
    if not root.is_dir():
        raise SDKError(f'missing {target} sysroot. Run ember-sdk app deps')
    tools = ['cmake', 'ninja', 'clang', 'clang++', 'ld.lld', 'llvm-ar', 'llvm-ranlib']
    if project['ccache']:
        tools.append('ccache')
    for tool in tools:
        if not os.access(host / 'bin' / tool, os.X_OK):
            raise SDKError(f'missing SDK tool {tool}. Run ember-sdk app deps')
    commands = app_cmake.binding(config, target, definition, root)
    from .workspace import cache_root
    env = app_cmake.environment(host, root, Path(cache_root(host)) / 'ccache')
    build_type = 'Release' if args.action == 'release' else 'Debug'
    state = work / 'inputs.json'
    previous = jsonio.read_json(state) if state.exists() else {}
    databases = {str(p): app_cmake.stamp(p) for _, p in repos}
    roots = project['packages']
    packages = (previous['installed'] if previous.get('databases') == databases and previous.get('roots') == roots
                else _check_roots(host, repos, roots))
    toolchain = work / 'toolchain.cmake'
    inputs = dict(host=str(host), root=str(root), target=target, type=build_type,
                  commands=str(commands), binding=app_cmake.stamp(commands / 'commands.json'),
                  tools={t: app_cmake.stamp(host / 'bin' / t) for t in tools},
                  ccache=project['ccache'], roots=roots, installed=packages, databases=databases)
    changed = [key for key, value in inputs.items() if previous.get(key) != value]
    if changed or not all((work / name).is_file() for name in ('build.ninja', 'toolchain.cmake', 'CMakeCache.txt')):
        if args.explain:
            print('Configure:', ', '.join(changed) or 'missing CMake output', flush=True)
        content = app_cmake.toolchain(host, root, commands, definition, project['ccache'])
        if not toolchain.exists() or toolchain.read_text() != content:
            toolchain.write_text(content)
        cmake = [host / 'bin/cmake', '-S', source, '-B', work, '-G', 'Ninja',
                 '-DCMAKE_TOOLCHAIN_FILE=' + str(toolchain), '-DCMAKE_BUILD_TYPE=' + build_type,
                 '-DCMAKE_MAKE_PROGRAM=' + str(host / 'bin/ninja'), '-DCMAKE_EXPORT_COMPILE_COMMANDS=ON']
        if previous and set(changed) - {'databases'}:
            cmake.append('--fresh')
        _run(cmake, env, descriptors)
        jsonio.write_json(state, inputs, exclusive=False)
    elif args.explain:
        print('Reuse the configured SDK and packages.', flush=True)
    ninja = [host / 'bin/ninja', '-C', work]
    if args.explain:
        ninja += ['-d', 'explain']
    with jobserver.host_budget(work / '.jobserver', jobs, os.environ.get('MAKEFLAGS')) as flags:
        _run([*ninja, project['name']], dict(env, MAKEFLAGS=flags), descriptors)
    if args.action in ('test', 'release'):
        _run([host / 'bin/ctest', '--test-dir', work, '--output-on-failure',
              '--no-tests=error', '-j', str(jobs)], env, descriptors)
    return work / project['name']


def _parser():
    parser = argparse.ArgumentParser(prog='ember-sdk app', description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    init = actions.add_parser('init', help='select an existing CMake target or create an example')
    init.add_argument('--target', required=True)
    init.add_argument('--name', help='CMake executable target (default: directory name)')
    init.add_argument('--package', action='append', default=[])
    init.add_argument('--ccache', action='store_true')
    actions.add_parser('deps', help='install the selected SDK components and packages')
    for action in ('build', 'run', 'debug', 'test', 'release'):
        p = actions.add_parser(action)
        p.add_argument('--jobs', '-j')
        p.add_argument('--explain', action='store_true')
        if action in ('run', 'debug'):
            p.add_argument('--device')
            p.add_argument('arguments', nargs=argparse.REMAINDER)
    actions.add_parser('symbolize').add_argument('addresses', nargs='+')
    return parser


def main(config, argv):
    args = _parser().parse_args(argv)
    source = Path.cwd()
    if args.action == 'init':
        return _init(source, args)
    manifest = source / PROJECT
    if not manifest.is_file():
        raise SDKError(f'no {PROJECT}. Run ember-sdk app init --target TARGET')
    project = _project(jsonio.read_json(manifest))
    if args.action == 'deps':
        return _deps(config, project)
    target = project['target']
    host, root, repos, db = _selection(config, target)
    base = source / BUILD
    work = base / target / ('release' if args.action == 'release' else 'debug')
    if any(p.is_symlink() for p in (base, work.parent, work)):
        raise SDKError('the application build directory must be local to this project')
    work.mkdir(parents=True, exist_ok=True)
    if not (base / '.gitignore').exists():
        try:
            with (base / '.gitignore').open('x') as stream:
                stream.write('*\n')
        except FileExistsError:
            pass
    with ContextLocks([str(work)], str(work), wait=True):
        if args.action == 'symbolize':
            from .app_device import symbolize
            return symbolize(work / project['name'], args.addresses, host_prefix=host)
        if args.action in ('run', 'debug'):
            device = args.device or os.environ.get('EMBERBSD_DEVICE')
            if not device:
                raise SDKError('select --device or set EMBERBSD_DEVICE')
        with prefix_lock.reading(sorted({db, *(path for _, path in repos)})) as descriptors:
            executable = _build(config, project, source, work, args, host, root, repos, descriptors)
            if args.action in ('release', 'run', 'debug'):
                from .elf import read_elf_header
                header = read_elf_header(str(executable), machine=target_definition(target)['elf'])
                if not header or header['type'] not in (2, 3):
                    raise SDKError('expected a target ELF executable')
            if args.action in ('run', 'debug'):
                from .app_device import run_device
                values = args.arguments
                if values[:1] == ['--']:
                    values = values[1:]
                return run_device(executable, device, values, debug=args.action == 'debug',
                                  sysroot=root, host_prefix=host)
    return 0
