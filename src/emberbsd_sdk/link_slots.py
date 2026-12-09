# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
# Origin: EmberBSD (AI-assisted).
"""Memory slots for the links that run at once on one host.

Every link through an SDK compiler binding or the SDK link launcher holds one
slot while it runs. The host has one slot for each LINK_MEMORY bytes of its
physical memory, and at least one, so concurrent heavy links (LLVM, Qt,
WebKit) cannot together use more memory than the host has. A slot is an
flock on one file in a private directory of the user; the kernel releases it
when the link exits, also when it is killed. lld gets the CPU count divided
by the slot count as its thread count. A link inside a link holding a slot,
such as the compiler driver called by the launcher, uses the outer slot.
"""

import fcntl
import os
import stat
import time

from .cpu_capacity import available_cpu_count
from .errors import SDKError

LINK_MEMORY = 4 << 30
HELD = 'EMBERBSD_LINK_SLOT'
_POLL = 0.1


def slot_count():
    memory = os.sysconf('SC_PHYS_PAGES') * os.sysconf('SC_PAGE_SIZE')
    return max(1, memory // LINK_MEMORY)


def threads():
    """Return the lld thread count for one slot."""
    return max(1, (available_cpu_count() or 1) // slot_count())


def directory():
    root = f'/tmp/emberbsd-link-slots-{os.getuid()}'
    try:
        os.mkdir(root, 0o700)
    except FileExistsError:
        pass
    status = os.lstat(root)
    if (not stat.S_ISDIR(status.st_mode) or status.st_uid != os.getuid() or
            stat.S_IMODE(status.st_mode) & 0o077):
        raise SDKError(f'the link slot directory {root} is not a private directory of this user')
    return root


def acquire(wait=lambda: None):
    """Hold a free slot for this process and the commands it executes.

    Call WAIT, which may raise, while every slot is busy. Return the held
    descriptor, or None when an outer link already holds a slot."""
    root = directory()
    if os.environ.get(HELD) == root:
        return None
    count = slot_count()
    while True:
        for index in range(count):
            descriptor = os.open(os.path.join(root, f'slot-{index}'),
                                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(descriptor)
                continue
            # An executed linker keeps the descriptor and so the slot.
            os.set_inheritable(descriptor, True)
            os.environ[HELD] = root
            return descriptor
        wait()
        time.sleep(_POLL)


def release(descriptor):
    """Give back a slot that acquire returned to a process that continues."""
    if descriptor is not None:
        os.close(descriptor)
        os.environ.pop(HELD, None)
