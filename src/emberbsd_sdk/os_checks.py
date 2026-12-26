# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Build the OS regression programs and check them in one guest boot."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from .cpu_capacity import resolve_jobs
from .elf import read_elf_header
from .inventory import sha256_file
from .paths import build_path, reject_overlap, stable_identity
from .targets import target_definition
from .errors import SDKError
from .os_check_vm import run_guest
from .package_cache import directory_lock


LOADER = 'tests/libexec/ld.elf_so'
ATF = 'external/bsd/atf/lib/libatf-c'
# Directory, program, ATF cases. Keep the build and guest lists together.
PROGRAMS = (
    ('tests/lib/libc/string', 't_string_random', 'search compare span copy'),
    (LOADER, 't_lazy_args', 'first_call'),
    ('tests/modules', 't_tc_delta', 'counter_delta'),
    (LOADER, 't_ifunc', 'rtld_main_ifunc'),
    (LOADER, 't_ifunc_exec', 'rtld_main_ifunc'),
    (LOADER, 't_dlclose_thread', 'dlclose_order dlclose_recursive dlclose_recursive2 '
     'dlclose_thread dlclose_thread_recursive dlclose_thread_recursive2'),
    (LOADER, 't_dlsym_next', 'strong'),
    (LOADER, 't_dlsym_canonical', 'function_address'),
    (LOADER, 't_dlsym_canonical_nopie', 'function_address function_call'),
    ('tests/lib/libc/net/getaddrinfo', 't_numeric',
     'numeric_other_family scoped_numeric v4mapped_numeric'),
    ('tests/lib/libc/sys', 't_msync', 'msync_err msync_invalidate_locked msync_sync'),
    ('tests/net/sys', 't_rfc6056', 'dual_stack_tcp4 dual_stack_tcp6 dual_stack_udp4 dual_stack_udp6'),
    ('tests/lib/librt', 't_pset', 'pset_take_cpu'),
    ('tests/lib/libm', 't_fmaf', 'halfway_neighbors single_rounding'),
    ('tests/lib/libm', 't_fenv_dfl', 'default_subnormals'),
    ('tests/lib/libm', 't_fenv', 'fegetround fesetround'),
    ('tests/lib/libc/string', 't_string_arm_bounds', 'huge_bounds'),
    ('tests/lib/libc/sys', 't_timer_create',
     'timer_gettime_armed timer_invalidtime timer_create_mono_expire'),
)
HELPERS = ('order_a', 'order_b', 'order_c', 'next_strong', 'next_weak', 'dso1',
           'dso2', 'dso3', 'recurdso', 'recurdso2', 'ifunc_dso', 'args')
SHELL = {
    'tmpfs.small': 'dd if=/dev/zero of=a bs=4k count=1 && /tests/h_tools mmapwrite a 3',
    'tmpfs.repeat': 'dd if=/dev/zero of=b bs=1m count=1 && /tests/h_tools mmapwrite b 3 '
                    '&& /tests/h_tools mmapwrite b 3',
    'affinity.changepri': 'modload /tests/affinity_tester.kmod && { '
                          'sysctl -q -w kern.affinity_tester.run=changepri && '
                          'test "$(sysctl -n kern.affinity_tester.result)" = passed; code=$?; '
                          'modunload affinity_tester && test "$code" = 0; }',
}


def cases():
    checks = {f'{prog}.{case}': f'atf {prog} {case}'
              for _, prog, group in PROGRAMS for case in group.split()}
    return {**checks, **SHELL}


def guest_script(checks):
    script = """#!/bin/sh
export PATH=/bin:/sbin:/usr/bin:/usr/sbin
export LD_LIBRARY_PATH=/tests
ulimit -c 0
finish() {
    /sbin/halt -p -q
    exit 1
}
mount -t tmpfs tmpfs /tmp || finish
ifconfig lo0 inet 127.0.0.1 up || finish
ifconfig lo0 inet6 ::1 prefixlen 128
echo "OS-BOOT $(uname -m) $(uname -r)"
atf() {
    timeout 30 /tests/"$1" -s /tests -r result "$2" &&
        test "$(cat result)" = passed && return 0
    cat result
    return 1
}
"""
    for name, command in checks.items():
        script += f"""echo "OS-START {name}"
(
    mkdir /tmp/{name} && cd /tmp/{name} || exit 1
    {command}
)
echo "OS-RESULT {name} $?"
"""
    return script + 'echo OS-DONE\nfinish\n'


def check_results(text, checks):
    """Require an exact ordered transcript, including normal completion."""
    observed = [line for line in text.splitlines() if line.startswith('OS-RESULT ')]
    failed = [name for name in checks if f'OS-RESULT {name} 0' not in observed]
    if failed:
        raise SDKError('failed or missing checks: ' + ', '.join(failed))
    if (observed != [f'OS-RESULT {name} 0' for name in checks]
            or text.splitlines().count('OS-DONE') != 1 or 'panic:' in text
            or text.rfind('OS-DONE') < text.rfind('OS-RESULT ')):
        raise SDKError('unexpected guest transcript or kernel panic')


class Build:
    def __init__(self, args, log):
        self.args = args
        self.log = log
        target = target_definition(args.target)
        machine = target['machine']
        for path in (args.work, args.source, args.host_prefix, args.tools):
            build_path(str(path))
        for path in (args.source, args.root, args.tools):
            reject_overlap(str(args.work), str(path))
        self.make = args.tools / f'bin/nbmake-{machine}'
        self.obj = args.work / 'obj'
        self.env = dict(HOME=str(args.work), LC_ALL='C',
                        PATH=os.pathsep.join(str(args.host_prefix / p) for p in ('bin', 'gnu/bin')))
        self.jobs = resolve_jobs(args.jobs)
        for path in (self.make, args.kernel, args.root / 'dev/MAKEDEV', args.source / 'build.sh'):
            if not path.is_file():
                raise SDKError(f'missing OS check input: {path}')
        stamp = self.obj / 'inputs.json'
        for binary in (args.kernel, args.root / 'bin/sh', args.root / 'libexec/ld.elf_so'):
            if read_elf_header(binary, target['elf']) is None:
                raise SDKError(f'expected a target ELF file: {binary}')
        tools = [args.host_prefix / 'bin' / name for name in ('clang', 'ld.lld', 'bmake')]
        identity = json.dumps([str(args.source), str(args.host_prefix), str(self.make),
                               sha256_file(self.make), [stable_identity(p.stat()) for p in tools]])
        self.obj.mkdir(parents=True, exist_ok=True)
        if stamp.exists() and stamp.read_text() != identity:
            raise SDKError('source path or build tools changed; select a fresh --work directory')
        if not stamp.exists():
            stamp.write_text(identity)

    def command(self, directory):
        obj = self.obj / directory
        obj.mkdir(parents=True, exist_ok=True)
        return [self.make, '-C', self.args.source / directory,
                f'NETBSDSRCDIR={self.args.source}', f'MAKEOBJDIR={obj}',
                f'CLIBOBJ={self.obj}/lib/libc']

    def query(self, directory, *names):
        cmd = self.command(directory)
        for name in names:
            cmd.extend(('-v', name))
        return subprocess.check_output(cmd, env=self.env, text=True, stderr=self.log).splitlines()

    def build(self, directory, *goals, jobs=1):
        selected = [g for g in goals if isinstance(g, str) and g.startswith(('h_', 't_'))]
        limits = ['SUBDIR=']
        if selected:
            limits += ['PROGS=' + ' '.join(selected), 'PROGS_CXX=']
        subprocess.run([*self.command(directory), f'-j{jobs}', *limits, *goals, 'depend'],
                       env=self.env, check=True, stdout=self.log, stderr=self.log)

    def runtime(self):
        files = {}
        for lib in ('libc', 'libm'):
            directory = 'lib/' + lib
            major, minor, arch = self.query(directory, 'SHLIB_MAJOR', 'SHLIB_MINOR', 'MACHINE_ARCH')
            if arch != target_definition(self.args.target)['arch']:
                raise SDKError(f'unexpected tool architecture: {arch}')
            name = f'{lib}.so.{major}.{minor}'
            if not (self.args.root / 'lib' / name).is_file():
                raise SDKError(f'base set does not match the source: missing {name}')
            self.build(directory, name, jobs=self.jobs)
            files['lib/' + name] = self.obj / directory / name
        self.build('libexec/ld.elf_so', 'ld.elf_so', jobs=self.jobs)
        files['libexec/ld.elf_so'] = self.obj / 'libexec/ld.elf_so/ld.elf_so'
        return files

    def tests(self):
        root = self.args.source
        inc = self.obj / 'include/atf-c'
        inc.mkdir(parents=True, exist_ok=True)
        header = inc / 'defs.h'
        if header.is_symlink() and header.readlink() != root / ATF / 'defs.h':
            header.unlink()
        if not header.is_symlink():
            header.symlink_to(root / ATF / 'defs.h')
        # Read the OS makefile with additional search paths. Preserve its flags.
        mk = self.obj / 'checks.mk'
        contents = (f'CPPFLAGS+= -I{inc.parent} -I{root}/external/bsd/atf/dist\n'
                    f'LDFLAGS+= -L{self.obj / ATF}\n'
                    '.include "${.CURDIR}/Makefile"\n')
        if not mk.exists() or mk.read_text() != contents:
            mk.write_text(contents)
        flags = ['-f', mk, 'MKATF=yes', f'LIBATF_C={self.obj / ATF}/libatf-c.a']
        self.build(ATF, *flags, 'libatf-c.a', jobs=self.jobs)
        targets = {LOADER: ['h_ifunc'], 'tests/fs/tmpfs': ['h_tools']}
        for directory, prog, _ in PROGRAMS:
            targets.setdefault(directory, []).append(prog)
        module = 'tests/modules/affinity_tester'
        loader = targets.pop(LOADER)

        deps = {'order_b': 'order_c', 'dso2': 'dso1', 'recurdso2': 'recurdso'}
        # All PRINTOBJDIR calls in the loader suite query a sibling helper.
        lookup = f'PRINTOBJDIR=echo {self.obj / LOADER}/$$(basename "$$PWD")'

        def compile_helper(name):
            self.build(f'{LOADER}/helper_{name}', *flags, lookup, 'all')

        with ThreadPoolExecutor(max_workers=self.jobs) as pool:
            pending = {name: pool.submit(compile_helper, name)
                       for name in HELPERS if name not in deps}
            other = [pool.submit(self.build, directory, *flags, *goals)
                     for directory, goals in targets.items()]
            other.append(pool.submit(self.build, module, f'S={root}/sys', 'MKKMOD=yes',
                                     f'KMODSCRIPTSRC={root}/sys/modules/xldscripts/kmodule',
                                     'affinity_tester.kmod'))
            for name, provider in deps.items():
                pending[provider].result()
                pending[name] = pool.submit(compile_helper, name)
            for result in [*pending.values(), *other]:
                result.result()
        self.build(LOADER, *flags, lookup, *loader, jobs=self.jobs)
        targets[LOADER] = loader
        targets[module] = ['affinity_tester.kmod']
        files = {'tests/' + name: self.obj / directory / name
                 for directory, names in targets.items() for name in names}
        for name in HELPERS:
            lib = self.obj / LOADER / f'helper_{name}/libh_helper_{name}.so'
            files['tests/' + lib.name] = lib
            files['tests/' + lib.resolve(strict=True).name] = lib
        return files


def check(args):
    start = time.monotonic()
    with directory_lock(args.work / '.lock'), (args.work / 'build.log').open('w') as log:
        result = args.work / 'result.json'
        result.unlink(missing_ok=True)
        (args.work / 'console.txt').unlink(missing_ok=True)
        build = Build(args, log)
        files = build.runtime()
        runtime = time.monotonic()
        files.update(build.tests())
        ready = time.monotonic()
        checks = cases()
        text = run_guest(args, files, guest_script(checks), log)
        check_results(text, checks)
        seconds = {'runtime': runtime - start, 'programs': ready - runtime,
                   'guest': time.monotonic() - ready}
        stats = {k: round(v, 3) for k, v in seconds.items()}
        result.write_text(json.dumps(dict(target=args.target, passed=list(checks),
                                          seconds=stats), indent=2) + '\n')
        print(f'{args.target}: {len(checks)} passed, seconds {stats}')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', choices=('amd64', 'aarch64'), required=True)
    for name in ('source', 'tools', 'root', 'kernel', 'work', 'host-prefix'):
        parser.add_argument('--' + name, required=True, type=lambda p: Path(p).resolve())
    parser.add_argument('--jobs', type=int)
    args = parser.parse_args(argv)
    args.work = args.work / args.target
    try:
        check(args)
    except (OSError, subprocess.SubprocessError, SDKError, ValueError) as exc:
        print(f'check-os: {exc}\nDiagnostics: {args.work}', file=sys.stderr)
        return 1
    return 0
