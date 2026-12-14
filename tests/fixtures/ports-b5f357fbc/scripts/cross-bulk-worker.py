#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Run a pkgsrc build tool as a client of the build's shared jobserver.

cross-bulk serves one GNU make jobserver FIFO for the whole build, with one
token per CPU. Every top-level build tool first takes one token for its own
slot, so packages never run more jobs than CPUs in total. GNU make and
Ninja take further tokens from the same FIFO while they have work and return
them when they finish, so idle CPUs flow to the packages that still compile.
A recursive pkgsrc build inside a running tool uses its caller's slot
serially. BSD make, an explicit -j, MAKE_JOBS_SAFE=no and MAKE_JOBS.<PKGPATH>
take their extra tokens without waiting and run with that numeric -j.
"""

import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys

ACTIVE = 'EMBERBSD_BULK_WORKER_ACTIVE'


def _terminate(signum, _frame):
    raise SystemExit(128 + signum)


def _write(descriptor, data):
    while data:
        data = data[os.write(descriptor, data):]


@contextmanager
def tokens(fifo, wanted):
    """Take one token, waiting for it, then up to WANTED - 1 more without waiting.

    Yield the number taken and give them all back at the end, also after a
    SIGINT, SIGTERM or SIGHUP.
    """
    descriptor = os.open(fifo, os.O_RDWR)
    taken = b''
    previous = {sig: signal.signal(sig, _terminate) for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM)}
    try:
        if not stat.S_ISFIFO(os.fstat(descriptor).st_mode):
            raise ValueError(f'the jobserver {fifo} is not a FIFO')
        taken = os.read(descriptor, 1)
        if wanted > 1:
            os.set_blocking(descriptor, False)
            try:
                taken += os.read(descriptor, wanted - 1)
            except BlockingIOError:
                pass
            os.set_blocking(descriptor, True)
        yield len(taken)
    finally:
        if taken:
            _write(descriptor, taken)
        os.close(descriptor)
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def bmake_jobs(value, limit):
    """Resolve BSD make's numeric or CPU-relative -j argument within the allocation."""
    if re.fullmatch(r'[+]?0[xX][0-9a-fA-F]+', value):
        number = int(value, 16)
    elif re.fullmatch(r'[+]?0[0-7]+', value):
        number = int(value, 8)
    elif re.fullmatch(r'[+]?[1-9][0-9]*', value):
        number = int(value)
    elif re.fullmatch(r'[+]?(?:[0-9]+(?:[.][0-9]*)?|[.][0-9]+)?C|[+]?(?:[0-9]+[.][0-9]*|[.][0-9]+)', value):
        factor = float(value.removesuffix('C') or 1)
        number = int(factor * (os.cpu_count() or 1))
    else:
        raise ValueError(f'invalid BSD make job count: {value}')
    if number < 1:
        raise ValueError(f'nonpositive BSD make job count: {value}')
    return min(number, limit)


def explicit_limit(command, limit, engine):
    """Keep an explicit -j of COMMAND within LIMIT; return the largest resulting count, or 0."""
    explicit = 0
    # GNU Make accepts -krj8. Only flags without an argument may precede -j.
    short = r'(-[bBdehikLmnpqrRsStvw]*j)([0-9]*)' if engine == 'gmake' else r'(-j)([0-9]*)'
    for index, arg in enumerate(command[1:], start=1):
        if arg == '--':
            break
        if engine == 'bmake':
            match = re.fullmatch(r'(-[BNSWXeiknqrstw]*j)(.*)', arg)
            if match:
                flag, value = match.groups()
                if value:
                    number = bmake_jobs(value, limit)
                    command[index] = flag + str(number)
                elif index + 1 < len(command):
                    number = bmake_jobs(command[index + 1], limit)
                    command[index + 1] = str(number)
                else:
                    raise ValueError('missing BSD make job count')
                explicit = max(explicit, number)
            continue
        match = re.fullmatch(short, arg)
        if match:
            option, number = match.groups()
        elif engine == 'gmake' and (arg == '--jobs' or re.fullmatch(r'--jobs=[0-9]+', arg)):
            option, _, number = arg.partition('=')
            option += '='
        else:
            continue
        if number:
            number = min(int(number) or limit, limit)
            command[index] = option + str(number)
        elif index + 1 < len(command) and command[index + 1].isdigit():
            number = min(int(command[index + 1]) or limit, limit)
            command[index + 1] = str(number)
        elif engine == 'gmake':
            number = limit
            command[index] = option + str(number)
        else:
            continue
        explicit = max(explicit, number)
    return explicit


def worker_makeflags(inherited, fifo):
    # bmake quotes whitespace in command-line assignments. Preserve those words
    # and GNU make's -- variable section, replacing only the parent's job options.
    words = iter(re.findall(r'(?:\\.|[^\s\\])+', inherited or ''))
    kept = []
    word = next(words, None)
    while word is not None and word != '--':
        if word in ('-j', '--jobs', '-J'):
            option, word = word, next(words, None)
            argument = r'\d+,\d+' if option == '-J' else r'\d+'
            if word is not None and re.fullmatch(argument, word):
                word = next(words, None)
            continue
        if not re.fullmatch(r'-j\d+|-J\d+,\d+|--jobs=\d+|--jobserver-(?:auth|fds|style)=.*', word):
            kept.append(word)
        word = next(words, None)
    job_options = ['-j', f'--jobserver-auth=fifo:{fifo}'] if fifo is not None else []
    # Ninja treats 'n' in the first bare word as GNU make's dry-run flag.
    # bmake may put a package variable assignment in that position.
    if kept and not kept[0].startswith('-') and '=' in kept[0]:
        kept = job_options + kept
    else:
        kept.extend(job_options)
    if word == '--':
        kept.extend((word, *words))
    return ' '.join(kept)


def run_child(command, env):
    child = None
    received = []

    def stop(signum, _frame):
        if child is None:
            received.append(signum)
        else:
            child.send_signal(signum)

    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM)}
    try:
        child = subprocess.Popen(command, env=env)
        for signum in received:
            child.send_signal(signum)
        result = child.wait()
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    return result if result >= 0 else 128 - result


def run(fifo, jobs, command, safe, capped, engine):
    env = dict(os.environ)
    if engine == 'cargo':
        # cargo accepts -j after its subcommand. Keep the helper's arguments
        # intact and use Cargo's environment for a capped or recursive build.
        env.pop('CARGO_MAKEFLAGS', None)
        env.pop('CARGO_BUILD_JOBS', None)
        env.pop('MFLAGS', None)
        env.pop('MAKEFLAGS', None)
        if env.get(ACTIVE) == str(fifo):
            env['CARGO_BUILD_JOBS'] = '1'
            os.execvpe(command[0], command, env)
        env[ACTIVE] = str(fifo)
        capacity = int(env['EMBERBSD_BULK_WORKER_CAPACITY'])
        shared = safe != 'no' and capped != 'yes'
        limit = min(jobs, capacity) if safe != 'no' and not shared else 1
        with tokens(fifo, limit) as taken:
            if shared:
                env['MAKEFLAGS'] = worker_makeflags(None, fifo)
            else:
                env['CARGO_BUILD_JOBS'] = str(taken)
            return run_child(command, env)
    if engine == 'bmake':
        # The surrounding pkgsrc make can export descriptors closed at exec.
        for name in ('MAKEFLAGS', 'MFLAGS'):
            if name in env:
                env[name] = worker_makeflags(env[name], None)
    if env.get(ACTIVE) == str(fifo):
        # A recursive pkgsrc build already runs in its caller's slot.
        if not explicit_limit(command, 1, engine):
            command[1:1] = ['-j', '1']
        os.execvpe(command[0], command, env)
    capacity = int(env['EMBERBSD_BULK_WORKER_CAPACITY'])
    env[ACTIVE] = str(fifo)
    limit = 1 if safe == 'no' else min(jobs, capacity) if capped == 'yes' else capacity
    explicit = explicit_limit(list(command), limit, engine)
    # BSD make drains the pool and writes an abort token when a job fails,
    # so it, explicit -j counts and limited recipes get their tokens up front.
    shared = engine != 'bmake' and not explicit and capped != 'yes' and safe != 'no'
    with tokens(fifo, 1 if shared else explicit or limit) as taken:
        if shared:
            env['MAKEFLAGS'] = worker_makeflags(env.get('MAKEFLAGS'), fifo)
            if 'MFLAGS' in env:
                env['MFLAGS'] = worker_makeflags(env['MFLAGS'], fifo)
        elif not explicit_limit(command, taken, engine):
            command[1:1] = ['-j', str(taken)]
        return run_child(command, env)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest='action', required=True)
    action = subparsers.add_parser('run')
    action.add_argument('fifo', type=Path)
    action.add_argument('jobs', type=int)
    action.add_argument('safe')
    action.add_argument('capped', choices=('yes', 'no'))
    action.add_argument('sdk_source', type=Path)
    action.add_argument('engine', choices=('ninja', 'gmake', 'bmake', 'cargo'))
    action.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.jobs < 1 or not args.fifo.is_absolute():
        parser.error('select a positive job count and an absolute jobserver path')
    if not args.command:
        parser.error('select the build command')
    try:
        return run(args.fifo, args.jobs, args.command, args.safe, args.capped, args.engine)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        parser.exit(1, f'cross-bulk-worker: {error}\n')


if __name__ == '__main__':
    sys.exit(main())
