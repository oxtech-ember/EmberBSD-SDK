# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
# Origin: EmberBSD (AI-assisted).
"""A GNU make jobserver on a FIFO for one job budget.

The SDK keeps one job budget from resolve_jobs. Ninja 1.13 and later use a
FIFO jobserver as clients when MAKEFLAGS names it and no -j option is given.
Each client has one implicit job slot; the FIFO holds one token for each
other slot. bmake does not use the GNU protocol, so a stage that runs bmake
takes the free tokens before it starts and gives them back when it stops.
It takes them once: a stage that starts while other jobs hold tokens keeps
the smaller number of slots until it stops.

A job that stops on SIGKILL cannot give its tokens back, and the budget is
smaller for the lifetime of that jobserver.
"""

from contextlib import contextmanager, ExitStack
import os
from pathlib import Path
import re
import select
import signal
import stat

from .errors import SDKError

TOKEN = b'+'
_AUTH = re.compile(r'(?:^|\s)--jobserver-(?:auth|fds)=(\S+)')
_JOBS = re.compile(r'(?:^|\s)(?:-j\s*|--jobs(?:=|\s+))([1-9]\d*)(?=\s|$)')


def _options(makeflags):
    return re.split(r'(?:^|\s)--(?:\s|$)', makeflags or '', maxsplit=1)[0]


def _parent_jobs(makeflags):
    counts = _JOBS.findall(_options(makeflags))
    return int(counts[-1]) if counts else None


def _write(descriptor, data):
    """Write all of DATA; a pipe can take less than all of it at once."""
    while data:
        data = data[os.write(descriptor, data):]


def _terminate(signum, frame):
    raise SystemExit(128 + signum)


@contextmanager
def _return_on_signal():
    # Keep a supervising controller's own cancellation handlers.
    with ExitStack() as stack:
        for signum in (signal.SIGTERM, signal.SIGHUP):
            if signal.getsignal(signum) == signal.SIG_DFL:
                old = signal.signal(signum, _terminate)
                stack.callback(signal.signal, signum, old)
        yield


@contextmanager
def serve(path, jobs):
    """Create the FIFO PATH with JOBS - 1 tokens and yield its MAKEFLAGS value."""
    if type(jobs) is not int or jobs < 1:
        raise SDKError('the job budget must be a positive integer')
    path = Path(path)
    if path.is_dir() and not path.is_symlink():
        raise SDKError(f'the jobserver path {path} is a directory')
    path.unlink(missing_ok=True)
    os.mkfifo(path, 0o600)
    # Keep one descriptor open for reading and writing, so that the FIFO
    # never reports end of file while a client releases its tokens.
    descriptor = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    try:
        _write(descriptor, TOKEN * (jobs - 1))
        yield f'-j{jobs} --jobserver-auth=fifo:{path}'
    finally:
        os.close(descriptor)
        path.unlink(missing_ok=True)


def fifo(makeflags):
    """Return the jobserver FIFO that MAKEFLAGS names, or None."""
    # GNU make can override an earlier --jobserver-auth. Variables follow --.
    matches = _AUTH.findall(_options(makeflags))
    if not matches or not matches[-1].startswith('fifo:'):
        return None
    path = os.path.abspath(matches[-1][len('fifo:'):])
    try:
        mode = os.stat(path).st_mode
    except OSError as exc:
        raise SDKError(f'cannot open the jobserver {path}: {exc.strerror}') from exc
    if not stat.S_ISFIFO(mode):
        raise SDKError(f'the jobserver {path} is not a FIFO')
    return path


@contextmanager
def _limited_pool(path, parent, limit, *, implicit=0):
    """Lend up to LIMIT parent tokens to a local FIFO while its jobs run.

    The child can ask for more CPUs after another client exits. Return idle
    tokens when the parent runs out of free slots. Preserve the exact parent bytes, even on cancellation.
    The caller must stop all child processes before leaving this context.
    """
    if limit == 0:
        with serve(path, implicit + 1):
            yield
        return
    with serve(path, implicit + 1), ExitStack() as stack:
        def channel(name):
            descriptor = os.open(name, os.O_RDWR | os.O_NONBLOCK)
            stack.callback(os.close, descriptor)
            return descriptor

        upstream, local = channel(parent), channel(path)
        import threading
        stop = threading.Event()
        borrowed = bytearray()

        def take(fd, count):
            try:
                return os.read(fd, count)
            except BlockingIOError:
                return b''

        def fill(*, idle=False):
            # After an idle tick, offer only one token. A waiting worker
            # takes it and triggers a full refill on the next tick.
            data = take(upstream, 1 if idle else limit - len(borrowed))
            borrowed.extend(data)
            _write(local, TOKEN * len(data))

        def adjust():
            # Only a capped subtree needs a relay. Never remove a token in
            # use. Leave the implicit slot with its owner for the whole run.
            while not stop.wait(0.05):
                # Keep idle slots ready for a synchronous slots() call while
                # the parent still has spare capacity. Otherwise a phase can
                # start serially just because it ran between relay ticks.
                if borrowed and len(select.select([local, upstream], [], [], 0)[0]) == 2:
                    continue
                available = take(local, len(borrowed) + implicit)
                if available:
                    count = min(len(available), len(borrowed))
                    if count:
                        _write(upstream, bytes(borrowed[:count]))
                        del borrowed[:count]
                    _write(local, available[count:])
                elif len(borrowed) < limit:
                    fill(idle=not borrowed and not implicit)

        thread = threading.Thread(target=adjust, name='sdk-jobserver', daemon=True)
        try:
            fill()
            thread.start()
            yield
        finally:
            stop.set()
            if thread.ident is not None:
                thread.join()
            _write(upstream, bytes(borrowed))


@contextmanager
def budget(path, jobs, makeflags):
    """Join a parent FIFO, or give Ninja a local budget for its available slots."""
    if type(jobs) is not int or jobs < 1:
        raise SDKError('the job budget must be a positive integer')
    options = _options(makeflags)
    parent_jobs = _parent_jobs(makeflags)
    inherited = fifo(makeflags) if parent_jobs != 1 else None
    if inherited and parent_jobs is not None and parent_jobs <= jobs:
        # Ninja takes tokens dynamically. Only forward the budget and authentication.
        yield f'-j{parent_jobs} --jobserver-auth=fifo:{inherited}'
        return
    with ExitStack() as stack:
        if not inherited and (_AUTH.search(options) or parent_jobs is not None):
            # With no usable parent FIFO, only the caller's implicit slot is ours.
            jobs = 1
        if any(character.isspace() for character in str(path)):
            # GNU make and Ninja delimit the authentication word with whitespace.
            import tempfile
            directory = stack.enter_context(tempfile.TemporaryDirectory(dir='/tmp', prefix='emberbsd-jobserver-'))
            path = Path(directory, 'fifo')
        if inherited:
            # An explicit -j would disable Ninja's jobserver client.
            stack.enter_context(_limited_pool(path, inherited, jobs - 1))
            yield f'-j{jobs} --jobserver-auth=fifo:{path}'
        else:
            yield stack.enter_context(serve(path, jobs))


@contextmanager
def slots(makeflags, wanted):
    """Yield the number of job slots, 1 to WANTED, that this job may use.

    The job already has one slot from its client. Take the free tokens for
    the other slots without waiting, and give them back at the end. If
    MAKEFLAGS advertises a serial or unavailable parent jobserver, use only
    the implicit slot."""
    options = _options(makeflags)
    parent_jobs = _parent_jobs(makeflags)
    if parent_jobs == 1:
        yield 1
        return
    path = fifo(makeflags)
    if path is None:
        if parent_jobs is not None or _AUTH.search(options):
            yield 1
            return
        # Without parent parallelism, the job uses its own budget.
        yield max(1, wanted)
        return
    if wanted <= 1:
        yield 1
        return
    descriptor = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    taken = b''
    with _return_on_signal():
        try:
            try:
                taken = os.read(descriptor, wanted - 1)
            except BlockingIOError:
                taken = b''
            yield 1 + len(taken)
        finally:
            if taken:
                _write(descriptor, taken)
            os.close(descriptor)


@contextmanager
def host_pool(jobs):
    """Share all CPU tokens across independent top-level SDK clients.

    Unlike a nested make, a new client has no implicit slot. A Ports worker
    takes its first token itself. A Ninja root takes one in host_budget.
    """
    import fcntl
    from . import link_slots, process

    if type(jobs) is not int or jobs < 1:
        raise SDKError('the job budget must be a positive integer')
    directory = Path(link_slots.directory())
    fifo_path = directory / f'jobs-{jobs}.fifo'
    cohort = directory / f'jobs-{jobs}.active'
    with ExitStack() as stack:
        # Serialize the transition from no clients to the first live client.
        # A stale FIFO after a crash must start with a fresh set of tokens.
        with process.ContextLocks([str(fifo_path)], str(directory), wait=True):
            fd = os.open(cohort, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            stack.callback(os.close, fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                first = False
            else:
                first = True
                fifo_path.unlink(missing_ok=True)
                os.mkfifo(fifo_path, 0o600)
            fcntl.flock(fd, fcntl.LOCK_SH)
            pipe = os.open(fifo_path, os.O_RDWR | os.O_NOFOLLOW)
            stack.callback(os.close, pipe)
            if not stat.S_ISFIFO(os.fstat(pipe).st_mode):
                raise SDKError('invalid host jobserver FIFO')
            if first:
                _write(pipe, TOKEN * jobs)
        yield fifo_path, pipe


@contextmanager
def host_budget(path, jobs, makeflags):
    """Join the parent budget or reserve one implicit slot for a top-level Ninja."""
    from .cpu_capacity import resolve_jobs
    if _parent_jobs(makeflags) is not None or _AUTH.search(_options(makeflags)):
        with budget(path, jobs, makeflags) as flags:
            yield flags
        return
    capacity = resolve_jobs()
    with host_pool(capacity) as (shared, descriptor), _return_on_signal():
        token = b''
        try:
            token = os.read(descriptor, 1)
            flags = f'-j{capacity} --jobserver-auth=fifo:{shared}'
            with budget(path, jobs, flags) as selected:
                yield selected
        finally:
            if token:
                _write(descriptor, token)


@contextmanager
def worker_pool(path, jobs, makeflags):
    """Give Ports a FIFO with one token for each available worker slot."""
    from .cpu_capacity import resolve_jobs

    if type(jobs) is not int or jobs < 1:
        raise SDKError('the job budget must be a positive integer')
    if _parent_jobs(makeflags) is not None or _AUTH.search(_options(makeflags)):
        parent = fifo(makeflags) if _parent_jobs(makeflags) != 1 else None
        # A nested worker takes its caller's implicit slot explicitly.
        with _limited_pool(path, parent, jobs - 1 if parent else 0, implicit=1):
            yield path
        return
    capacity = resolve_jobs()
    with host_pool(capacity) as (shared, _):
        if jobs >= capacity:
            yield shared
        else:
            with _limited_pool(path, shared, jobs):
                yield path
