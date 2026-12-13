#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Exercise a moved native SDK and build a separate EmberBSD AArch64 probe."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from emberbsd_sdk.bootstrap_bundle import check_copy
from emberbsd_sdk.cpu_capacity import resolve_jobs
from emberbsd_sdk.elf import read_elf_dynamic
from emberbsd_sdk.errors import SDKError

CMAKE = """cmake_minimum_required(VERSION 3.24)
project(consumer C)
find_package(LibXml2 CONFIG REQUIRED PATHS "${SDK}/lib/cmake/libxml2" NO_DEFAULT_PATH)
find_package(PkgConfig REQUIRED)
pkg_check_modules(ZLIB REQUIRED IMPORTED_TARGET zlib)
foreach(item LIBXML2_INCLUDE_DIR LIBXML2_LIBRARY ZLIB_PREFIX)
  file(REAL_PATH "${${item}}" value)
  cmake_path(IS_PREFIX SDK "${value}" NORMALIZE inside)
  if(NOT inside)
    message(FATAL_ERROR "External provider ${item}: ${value}")
  endif()
endforeach()
add_executable(consumer consumer.c)
target_link_libraries(consumer PRIVATE LibXml2::LibXml2 PkgConfig::ZLIB)
"""
HOST = """#include <stdio.h>
#include <libxml/parser.h>
#include <zlib.h>
int main(void) {
    xmlDocPtr doc = xmlReadMemory("<ok/>", 5, "probe", NULL, 0);
    if (!doc) return 1;
    xmlFreeDoc(doc);
    puts(zlibVersion());
    return 0;
}
"""
GRAMMAR = """%{
#include <stdio.h>
int yylex(void);
void yyerror(const char *);
int check_value(void);
%}
%%
start: 'x' { if (check_value() != 42) YYABORT; };
%%
int yylex(void) { static int n; return n++ ? 0 : 'x'; }
void yyerror(const char *s) { puts(s); }
int main(void) {
    if (yyparse() != 0) return 1;
    puts("EmberBSD AArch64 SDK relocation OK");
    return 0;
}
"""


def qualify(prefix, sysroot, work, forbid_prefix, darwin_sdk, jobs):
    prefix, sysroot = prefix.resolve(strict=True), sysroot.resolve(strict=True)
    if not forbid_prefix or any(os.access(p / 'bin/clang', os.R_OK) or p.exists() for p in forbid_prefix):
        raise SDKError('make every previous SDK root unavailable before the probe')
    protected = [prefix, sysroot, *(os.path.abspath(old) for old in forbid_prefix)]
    if (work.exists() or work.is_symlink() or
            any(work.resolve().is_relative_to(base) for base in protected)):
        raise SDKError('select a fresh probe directory outside the SDK, sysroot and old prefixes')
    work.mkdir()
    work = work.resolve()
    env = {'LC_ALL': 'C', 'HOME': str(work), 'TMPDIR': str(work),
           'PATH': os.pathsep.join([str(prefix / p) for p in ('bin', 'gnu/bin', 'sbin')] +
                                   ['/usr/bin', '/bin'])}
    tools = prefix / 'bin'
    def check(data):
        for old in forbid_prefix:
            if os.fsencode(old) in data:
                raise SDKError('probe contains a previous SDK path: ' + str(old))

    def run(command, *, extra=None):
        proc = subprocess.run(command, env=env | (extra or {}), cwd=work,
                              capture_output=True, timeout=180)
        if proc.returncode:
            raise SDKError(f'{command[0]} failed: ' + (proc.stdout + proc.stderr)[-2500:].decode(errors='replace'))
        check(proc.stdout + proc.stderr)
        return proc.stdout.decode().strip()

    installed = json.loads(run([tools / 'ember-sdk', 'installed']))
    check_copy(prefix, forbid_prefix, jobs=jobs)
    run([tools / 'python3.15', '-IBS', '-c',
         'import codecs; assert codecs.decode("FQX", "rot_13") == "SDK"'])
    version = run([tools / 'clang', '--version']).splitlines()[0]
    resource = Path(run([tools / 'clang', '-print-resource-dir'])).resolve(strict=True)
    if not resource.is_relative_to(prefix):
        raise SDKError('external Clang resource directory')
    linker = run([tools / 'ld.lld', '--version'])
    zlib = run([tools / 'pkg-config', '--modversion', 'zlib'])
    run([tools / 'pkg-config', '--cflags', '--libs', 'zlib'])
    if Path(run([tools / 'pkg-config', '--variable=prefix', 'zlib'])).resolve() != prefix:
        raise SDKError('unexpected pkg-config prefix')
    (work / 'CMakeLists.txt').write_text(CMAKE)
    (work / 'consumer.c').write_text(HOST)
    options = ['-DSDK=' + str(prefix), '-DCMAKE_C_COMPILER=' + str(tools / 'clang'),
               '-DCMAKE_MAKE_PROGRAM=' + str(tools / 'ninja'),
               '-DPKG_CONFIG_EXECUTABLE=' + str(tools / 'pkg-config')]
    if sys.platform == 'darwin':
        if not darwin_sdk:
            raise SDKError('select the macOS platform SDK')
        options.extend(['-DCMAKE_OSX_SYSROOT=' + str(darwin_sdk.resolve(strict=True)),
                        '-DCMAKE_EXE_LINKER_FLAGS=--ld-path=' + str(tools / 'ld64.lld')])
    elif sys.platform == 'linux':
        options.append('-DCMAKE_EXE_LINKER_FLAGS=--ld-path=' + str(tools / 'ld.lld'))
    else:
        raise SDKError('unsupported host')
    run([tools / 'cmake', '-S', '.', '-B', 'build', '-G', 'Ninja', *options])
    run([tools / 'cmake', '--build', 'build', '--parallel', str(resolve_jobs(jobs))])
    check((work / 'build/CMakeCache.txt').read_bytes())
    check((work / 'build/build.ninja').read_bytes())
    if run([work / 'build/consumer']) != zlib:
        raise SDKError('host zlib runtime differs from pkg-config')
    (work / 'enum.h').write_text('typedef enum {\n    SDK_ANSWER = 42\n} SdkResult;\n')
    header = run([tools / 'glib-mkenums', '--vprod',
                  '#define GENERATED_@VALUENAME@ @valuenum@\\n', 'enum.h'])
    if '#define GENERATED_SDK_ANSWER 42' not in header:
        raise SDKError('glib-mkenums did not generate the required value')
    (work / 'generated.h').write_text(header + '\n')
    (work / 'probe.y').write_text(GRAMMAR)
    run([tools / 'bison', '-o', 'probe.c', 'probe.y'])
    check((work / 'probe.c').read_bytes())
    (work / 'value.c').write_text('#include "generated.h"\n'
                                  'int check_value(void) { return GENERATED_SDK_ANSWER; }\n')
    (work / 'provider.ld').write_text('INPUT(value.o)\n')
    runtime = sysroot / 'usr/pkg/llvm/lib/clang' / resource.name
    target = [tools / 'clang', '--target=aarch64--netbsd', '--sysroot=' + str(sysroot),
              '-resource-dir=' + str(runtime.resolve(strict=True)), '-nobuiltininc',
              '-isystem', resource / 'include']
    run([*target, '-c', 'value.c', '-o', 'value.o'])
    output = work / 'ember-relocation'
    run([*target, '-v', '--ld-path=' + str(tools / 'ld.lld'), '--rtlib=compiler-rt',
         '--unwindlib=libunwind', '-L' + str(sysroot / 'usr/pkg/llvm/lib'),
         'probe.c', 'provider.ld', '-o', output])
    check(output.read_bytes())
    elf = read_elf_dynamic(output, machine=183)
    if elf['rpath'] or elf['runpath'] or 'libc.so.12' not in elf['needed']:
        raise SDKError('unexpected target runtime search or libc')
    return dict(compiler=version, linker=linker, zlib=zlib, generators=['bison', 'glib-mkenums'],
                packages={k: len(v['packages']) for k, v in installed['repositories'].items()},
                target='aarch64--netbsd', needed=elf['needed'], binary=str(output),
                sha256=hashlib.sha256(output.read_bytes()).hexdigest(), target_execution='pending')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('prefix', 'sysroot', 'work'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--forbid-prefix', type=Path, action='append', required=True)
    parser.add_argument('--darwin-sdk', type=Path)
    parser.add_argument('--jobs', type=int)
    args = parser.parse_args()
    try:
        print(json.dumps(qualify(**vars(args)), sort_keys=True))
    except (SDKError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()
