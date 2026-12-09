# Shared linker resource

Use `scripts/link-launcher.py` to run a memory-intensive foreground link in one
host link slot. The host has one slot for each 4 GiB of physical memory (and at
least one). Concurrent heavy links (LLVM, Qt, WebKit) therefore cannot together
use more memory than the host has. The same slots apply to every link through
an SDK compiler binding: every `cc`/`cxx`/`ld` link takes a slot, and an `lld`
link gets the host CPU count divided by the slot count as `--threads`. Nested
links share the outer slot. This does not replace the build controller's
source, prefix or workspace locks.

```sh
python3 scripts/link-launcher.py -- gcc-command link-arguments
```

Select one CPython 3.15 executable and one checked SDK revision for all
callers. The command inherits its exact arguments, environment, working
directory and standard input/output/error. No shell is added. Its normal exit
status is preserved. A command signal becomes `128 + signal`. Launcher failures
return 125. An interrupted waiter starts no command.

The launcher creates a separate process group in the inherited build session.
It does not create a new session. An outer SDK producer therefore retains its
normal visibility of the whole link chain. Link commands must retain their
effective UID, session ID and process group. Use foreground compiler and linker
drivers. Detached daemons and commands that change their process group are
outside this interface.

The parent retains its link slot until the leader is reaped and its group is
empty. A successful leader that leaves a live descendant is a failed launch.
`SIGINT`, `SIGTERM` and `SIGHUP` stop only that link group. Drainage sends TERM,
then KILL when necessary. If shutdown cannot be proved, the launcher prints
`HOLD` and retains the slot. Inspect the outer owned build session before
reuse. Uncatchable process termination and host failure cannot preserve a
process-owned flock fence.

When selected, the Darwin native make configuration exposes the same service as
`EMBERBSD_DARWIN_LINKER_LAUNCHER`, a shell-quoted argument prefix, and
`EMBERBSD_DARWIN_CMAKE_LINKER_LAUNCHER`, a CMake argument list. Consumers append
their selected compiler command to the appropriate form. The existing
`EMBERBSD_GCC16_LINKER_LAUNCHER` remains available to GCC bootstrap consumers.

For CMake, set `CMAKE_C_LINKER_LAUNCHER` and `CMAKE_CXX_LINKER_LAUNCHER` to the
semicolon-separated Python executable, launcher path and `--`. These launchers
apply to executable, shared-library and module links. They do not change the
compiler. Compile jobs are limited by the shared cross-bulk jobserver.

Run the native contracts with:

```sh
python3 -m unittest discover -s tests -p 'test_link_launcher.py'
python3 -m unittest discover -s tests -p 'test_link_slots.py'
```

The native tests cover Darwin, Linux and EmberBSD resource exclusion, inherited
stdio and session, normal/signal status, interrupted waiters and descendant
drainage. Other hosts are refused before a slot is taken. These controls do not
qualify a target package or a link result.
