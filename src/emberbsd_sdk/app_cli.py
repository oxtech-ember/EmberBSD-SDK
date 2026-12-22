# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Build an application with an installed SDK. Use deps for SDK tools and vendor for modules."""

from contextlib import nullcontext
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
BACKENDS = {'cmake': 'CMakeLists.txt', 'meson': 'meson.build', 'cargo': 'Cargo.toml',
            'go': 'go.mod', 'python': '__main__.py'}
NATIVE = {
    'cmake': {'bin/cmake': 'devel/cmake'},
    'meson': {'bin/meson': 'devel/meson'},
    'go': {'go127/bin/go': 'lang/go127'},
    'cargo': {'bin/cargo': 'lang/rust-bin', 'bin/rustc': 'lang/rust-bin'},
    'python': {'bin/python3.15': 'lang/python315'},
}
CLANG = ('clang', 'clang++', 'ld.lld', 'llvm-ar', 'llvm-ranlib')



def _project(value):
    from .client_config import _parse_root
    if isinstance(value, dict) and 'ccache' in value:
        raise SDKError(f'remove ccache from {PROJECT}. CMake and Meson use it automatically')
    if not isinstance(value, dict) or set(value) - {'target', 'name', 'packages', 'backend'}:
        raise SDKError(f'{PROJECT} accepts target, name, packages and backend')
    target_definition(value.get('target'))
    name = value.get('name')
    if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.+-]*', name):
        raise SDKError('name must be one executable name')
    roots = value.get('packages', [])
    if not isinstance(roots, list) or any(not isinstance(v, str) for v in roots):
        raise SDKError('packages must be a list of Ports roots')
    backend = value.get('backend', 'cmake')
    if not isinstance(backend, str) or backend not in BACKENDS:
        raise SDKError('select a supported build backend')
    return dict(value, backend=backend, packages=sorted({_parse_root(v, PROJECT) for v in roots}))


def _init(source, args):
    name = args.name or re.sub('[^A-Za-z0-9_]', '_', source.name) or 'hello'
    skeleton = not any(p.name != '.git' for p in source.iterdir())
    found = [k for k, v in BACKENDS.items() if (source / v).is_file()]
    if not args.backend and len(found) > 1:
        raise SDKError('multiple build files found. Select --backend')
    backend = args.backend or (found[0] if found else 'cmake')
    if not skeleton and backend not in found:
        raise SDKError(f'expected {BACKENDS[backend]} or an empty directory')
    project = _project(dict(name=name, target=args.target, packages=args.package,
                            backend=backend))
    if skeleton and backend not in ('cmake', 'meson'):
        from . import app_languages
        app_languages.init(source, name, backend)
    elif skeleton:
        with (source / 'main.c').open('x') as stream:
            stream.write('#include <stdio.h>\n\nint\nmain(void)\n{\n\tputs("Hello, EmberBSD!");\n\treturn 0;\n}\n')
        if backend == 'meson':
            (source / 'meson.build').write_text(
                f"project('{name}', 'c')\nexe = executable('{name}', 'main.c')\n"
                "test('elf', find_program('llvm-readelf', native: true), args: ['-h', exe])\n")
        else:
            with (source / 'CMakeLists.txt').open('x') as stream:
                stream.write('cmake_minimum_required(VERSION 3.22)\n'
                             f'project({name} LANGUAGES C)\nadd_executable({name} main.c)\n'
                             'enable_testing()\nadd_test(NAME elf COMMAND "${CMAKE_READELF}" '
                             '-h "$<TARGET_FILE:' + name + '>")\n'
                             'set_tests_properties(elf PROPERTIES PASS_REGULAR_EXPRESSION "Machine:")\n')
    jsonio.write_json(source / PROJECT, project)
    step = 'build' if backend == 'python' and not project['packages'] else 'deps'
    print(f'Created {PROJECT} for {name}. Run ember-sdk app {step}.')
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
    databases = []
    for repo in config['repositories'].values():
        if repo.get('host'):
            prefix, database = install_paths(repo)
            if prefix.resolve() == host:
                databases.append((repo, database))
    if not databases:
        raise SDKError('select a native SDK repository for the host prefix')
    if repos:
        databases.append((repos[0], db))
    return host, root.resolve(), databases, db


def _deps(config, project):
    host, root, repos, db = _selection(config, project['target'])
    requested = list(project['packages'])
    backend = project['backend']
    if backend == 'cargo':
        arch = target_definition(project['target'])['arch']
        if arch not in ('aarch64', 'x86_64'):
            raise SDKError('Cargo requires an SDK Rust target library for aarch64 or amd64')
        requested.append(f'lang/rust-std-{arch}-netbsd@native')
    if any(not v.endswith('@native') for v in requested) and not any(r.get('target') for r, _ in repos):
        raise SDKError('configure a target package repository for application dependencies')
    # Serialize preparation for this writable prefix. A waiter repeats the
    # local inventory after the previous installer finishes.
    with ContextLocks([str(host / 'pkgdb')], str(host), wait=True):
        with prefix_lock.reading(sorted({db, *(path for _, path in repos)})):
            found = _installed_roots(host, repos, requested, names=False)
            missing = [v for v in requested if v not in found]
            tools = dict(NATIVE[backend])
            if backend in ('cmake', 'meson'):
                tools.update({'bin/ninja': 'devel/ninja-build', 'bin/pkg-config': 'devel/pkgconf'})
            for path, name in tools.items():
                if not os.access(host / path, os.X_OK):
                    missing.append(name + '@native')
            args = ['install']
            if backend in ('cmake', 'meson', 'cargo'):
                if not all(os.access(host / 'bin' / tool, os.X_OK) for tool in CLANG):
                    args.extend(('--set', 'sdk-c'))
                if backend in ('cmake', 'meson') and not os.access(host / 'bin/ccache', os.X_OK):
                    missing.append('devel/ccache@native')
                if not root.is_dir():
                    args.extend(('--target', project['target']))
            for name in dict.fromkeys(missing):
                args.extend(('--package', name))
        if len(args) == 1:
            print('All selected application dependencies are installed.')
            return 0
        from . import client_entry
        selected = dict(config, repositories={k: v for k, v in config['repositories'].items()
                                             if any(v is repo for repo, _ in repos)})
        return client_entry.main(args, default_config=selected)


def _installed_roots(host, repos, requested, *, names):
    if not requested:
        return {}
    from .host_prefix import load_host_prefix
    from .package_inventory import installed_roots
    native = load_host_prefix(str(host), required_roles=('pkg_info',))
    return installed_roots(native, (repo for repo, _ in repos), requested, names=names)


def _check_roots(host, repos, requested, *, names):
    found = _installed_roots(host, repos, requested, names=names)
    missing = sorted(set(requested) - found.keys())
    if missing:
        raise SDKError('missing ' + ', '.join(missing) + '. Run ember-sdk app deps')
    return found


def _package_inputs(host, repos, roots, previous, *, names):
    """Reuse a local selection only under the locks for the same databases."""
    databases = {str(path): app_cmake.stamp(path) for _, path in repos} if roots else {}
    installed = previous.get('installed')
    if (previous.get('databases') != databases or previous.get('roots') != roots
            or not isinstance(installed, dict) or installed.keys() != set(roots)):
        installed = _check_roots(host, repos, roots, names=names)
    return dict(roots=roots, installed=installed, databases=databases)


def _run(argv, env, descriptors):
    subprocess.run(argv, env=env, pass_fds=descriptors, check=True)


def _build(config, project, source, work, args, host, root, repos, descriptors):
    from . import jobserver
    target = project['target']
    definition = target_definition(target)
    jobs = resolve_jobs(args.jobs)
    backend = project['backend']
    env = app_cmake.environment(host, root)
    if backend not in ('go', 'python') and not root.is_dir():
        raise SDKError(f'missing {target} sysroot. Run ember-sdk app deps')
    state = work / 'inputs.json'
    roots = project['packages']
    if backend not in ('cmake', 'meson'):
        from . import app_languages
        if roots:
            previous = jsonio.read_json(state) if state.exists() else {}
            packages = _package_inputs(host, repos, roots, previous, names=False)
            if previous != packages:
                jsonio.write_json(state, packages, exclusive=False)
        commands = (app_cmake.binding(config, target, definition, root, local_state=work.parent)
                    if backend == 'cargo' else None)
        with jobserver.host_budget(work / '.jobserver', jobs, os.environ.get('MAKEFLAGS')) as flags:
            if backend == 'cargo':
                env['MAKEFLAGS'] = flags
            # Cargo shares the FIFO. Python packs one archive in one process.
            with jobserver.slots(flags, jobs if backend == 'go' else 1) as reserved:
                return app_languages.build(backend, project, source, work, host, root, commands,
                                           env, reserved, args.action, args.explain, descriptors)
    tools = [backend, 'ninja', *CLANG, 'ccache']
    for tool in tools:
        if not os.access(host / 'bin' / tool, os.X_OK):
            raise SDKError(f'missing SDK tool {tool}. Run ember-sdk app deps')
    commands = app_cmake.binding(config, target, definition, root, local_state=work.parent)
    from .workspace import ccache_directory, ccache_environment
    env['CCACHE_DIR'] = ccache_directory(host, work.parents[1] / 'cache')
    env.update(ccache_environment(source, 'app-' + definition['triplet']))
    build_type = 'Release' if args.action == 'release' else 'Debug'
    previous = jsonio.read_json(state) if state.exists() else {}
    packages = _package_inputs(host, repos, roots, previous, names=True)
    meson = backend == 'meson'
    toolchain = work / ('cross.ini' if meson else 'toolchain.cmake')
    inputs = dict(backend=backend, host=str(host), root=str(root), target=target, type=build_type,
                  commands=str(commands), binding=app_cmake.stamp(commands / 'commands.json'),
                  tools={t: app_cmake.stamp(host / 'bin' / t) for t in tools},
                  **packages)
    changed = [key for key, value in inputs.items() if previous.get(key) != value]
    cache = work / ('meson-private/coredata.dat' if meson else 'CMakeCache.txt')
    configure = set(changed) - {'databases'}
    if configure or not (cache.is_file() and (work / 'build.ninja').is_file() and toolchain.is_file()):
        if args.explain:
            print('Configure:', ', '.join(changed) or 'missing build files', flush=True)
        generate = app_cmake.meson_file if meson else app_cmake.toolchain
        content = generate(host, root, commands, definition)
        if not toolchain.exists() or toolchain.read_text() != content:
            toolchain.write_text(content)
        if meson:
            setup = [host / 'bin/meson', 'setup', work, source, '--cross-file', toolchain,
                     '--buildtype=' + build_type.lower(), '--wrap-mode=nodownload']
            if cache.is_file():
                setup += ['--reconfigure', '--clearcache']
        else:
            setup = [host / 'bin/cmake', '-S', source, '-B', work, '-G', 'Ninja',
                     '-DCMAKE_TOOLCHAIN_FILE=' + str(toolchain), '-DCMAKE_BUILD_TYPE=' + build_type,
                     '-DCMAKE_MAKE_PROGRAM=' + str(host / 'bin/ninja'), '-DCMAKE_EXPORT_COMPILE_COMMANDS=ON']
            if previous and configure:
                setup.append('--fresh')
        _run(setup, env, descriptors)
        changed = True
    elif args.explain:
        print('Reuse the configured SDK and packages.', flush=True)
    if changed:
        jsonio.write_json(state, inputs, exclusive=False)
    ninja = [host / 'bin/ninja', '-C', work]
    if args.explain:
        ninja += ['-d', 'explain']
    checks = args.action in ('test', 'release')
    if not checks:
        ninja.append(project['name'])
    with jobserver.host_budget(work / '.jobserver', jobs, os.environ.get('MAKEFLAGS')) as flags:
        _run(ninja, dict(env, MAKEFLAGS=flags), descriptors)
        if checks:
            with jobserver.slots(flags, jobs) as reserved:
                if meson:
                    check = [host / 'bin/meson', 'test', '-C', work, '--no-rebuild',
                             '--print-errorlogs', '--num-processes', str(reserved)]
                else:
                    check = [host / 'bin/ctest', '--test-dir', work, '--output-on-failure',
                             '--no-tests=error', '-j', str(reserved)]
                _run(check, env, descriptors)
    return work / project['name']


def _parser():
    import argparse
    parser = argparse.ArgumentParser(prog='ember-sdk app', description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    init = actions.add_parser('init', help='select an existing project or create an example')
    init.add_argument('--target', required=True)
    init.add_argument('--name', help='executable target (default: directory name)')
    init.add_argument('--backend', choices=tuple(BACKENDS), help='default: detect project or create CMake')
    init.add_argument('--package', action='append', default=[],
                      help='select a Ports path, with @native for host tools. Repeat for more packages')
    actions.add_parser('deps', help='install the selected SDK components and packages')
    actions.add_parser('vendor', help='refresh locked Cargo or Go dependencies in vendor/',
                       description='Refresh vendor/ from locked Cargo or Go dependencies. '
                                   'Keep one previous tree in .ember-build/vendor.previous.')
    for action, help_text in (
            ('build', 'build the selected executable or Python archive'),
            ('run', 'build and run on the selected device'),
            ('test', 'build the tests and run the supported checks'),
            ('release', 'build a release and run the supported checks')):
        p = actions.add_parser(action, help=help_text)
        p.add_argument('--jobs', '-j', help='limit parallel jobs (default: available CPUs)')
        p.add_argument('--explain', action='store_true', help='explain build decisions')
        if action == 'run':
            p.add_argument('--device', help='SSH destination (default: EMBERBSD_DEVICE)')
            p.add_argument('arguments', nargs=argparse.REMAINDER)
    actions.add_parser('symbolize', help='look up device addresses in the local executable').add_argument(
        'addresses', nargs='+')
    return parser


def main(config, argv):
    if len(argv) == 1 and argv[0] == 'build':
        # The common invocation has no options or help text to parse.
        from types import SimpleNamespace
        args = SimpleNamespace(action='build', jobs=None, explain=False)
    else:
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
    mode = 'release' if args.action == 'release' else 'debug'
    work = base / target / (mode if project['backend'] == 'cmake' else project['backend'] + '-' + mode)
    if any(p.is_symlink() for p in (base, work.parent, work)):
        raise SDKError('the application build directory must be local to this project')
    base.mkdir(exist_ok=True)
    if not (base / '.gitignore').exists():
        try:
            with (base / '.gitignore').open('x') as stream:
                stream.write('*\n')
        except FileExistsError:
            pass
    modules = project['backend'] in ('cargo', 'go')
    vendor_lock = ContextLocks([str(source / 'vendor')], str(base),
                               shared=args.action != 'vendor', wait=True) if modules else nullcontext()
    if args.action == 'vendor':
        from . import app_languages
        with prefix_lock.reading(sorted({db, *(path for _, path in repos)})) as descriptors, vendor_lock:
            directory = app_languages.vendor(project['backend'], project, source, host,
                                               app_cmake.environment(host, root), descriptors)
        print(directory)
        return 0
    work.mkdir(parents=True, exist_ok=True)
    with ContextLocks([str(work)], str(work), wait=True):
        if args.action == 'symbolize':
            if project['backend'] == 'python':
                raise SDKError('symbolize requires an ELF application')
            from .app_device import symbolize
            return symbolize(work / project['name'], args.addresses, host_prefix=host)
        if args.action == 'run':
            device = args.device or os.environ.get('EMBERBSD_DEVICE')
            if not device:
                raise SDKError('select --device or set EMBERBSD_DEVICE')
        with prefix_lock.reading(sorted({db, *(path for _, path in repos)})) as descriptors:
            with vendor_lock:
                executable = _build(config, project, source, work, args, host, root, repos, descriptors)
            if args.action in ('release', 'run') and project['backend'] != 'python':
                from .elf import read_elf_header
                header = read_elf_header(str(executable), machine=target_definition(target)['elf'])
                if not header or header['type'] not in (2, 3):
                    raise SDKError('expected a target ELF executable')
            if args.action == 'run':
                from .app_device import run_device
                values = args.arguments
                if values[:1] == ['--']:
                    values = values[1:]
                return run_device(executable, device, values, host_prefix=host)
    return 0
