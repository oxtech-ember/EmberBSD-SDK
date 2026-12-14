# Inspect host files and streams

## Inspect an installed tree

`inventory.INSTALLED_TREE_INVENTORY_API = 1` provides
`snapshot_installed_tree(root, exclude=())`. It uses the common inventory walker.
It records real file bytes, hashes, modes and directory entries. It records each
symbolic link's literal target text. Absolute, dangling, escaping and cyclic
links are recorded without resolving or reading their destinations.
Paths and link targets must contain valid UTF-8 and no control characters.
Special files and changes during inspection cause refusal. The root must have
real directory ancestors. Exclusions use the same relative entry names as
`snapshot_tree`.

The result describes an existing installation. It does not authenticate link
destinations or qualify an archive. `snapshot_tree` retains its strict payload
link checks and its existing ELF inspection arguments. Use that operation for
prepared payloads and archive acceptance. The library API remains `1`.


## Inspect one process identity

`emberbsd_sdk.process_identity` provides `PROCESS_IDENTITY_API = 1`.
`process_identity(pid)` reads a native process birth identity, executable path,
and exact argument tuple. It returns `None` for an absent process or a Darwin
process with a confirmed exit record, including an unreaped child. It sends no
signal. A live access refusal does not prove absence. The caller must validate
a positive integer PID and recheck the full identity before an owned operation. PID alone does not prove
ownership. This snapshot does not make later signals process-bound.

Darwin uses the existing public `proc_pid_rusage` birth identity, `proc_pidpath`,
and `KERN_PROCARGS2`. It requires conventional nonempty `argv[0]` because the
native record does not distinguish an empty first argument from alignment NULs.
Later empty arguments, whitespace, quotes and shell characters remain distinct.
Linux pins the process directory and reads `stat`, `cmdline` and `exe`.
Repeated birth, executable and argv observations must agree. The native APIs do
not provide an atomic snapshot of all three fields.

Run `python3 -m unittest discover -s tests -p 'test_process_identity.py'`.
Native Darwin checks exercised exact argv, live/unreaped/reaped exit, and
birth preservation across `exec`. Refusal tests preserve live access errors
and reject a recycled birth identity. Parser fixtures cover malformed records.
The Linux implementation has not been executed in that acceptance; it needs a native Linux run before Linux
qualification.


## Publish an owned directory

Use the [shared linker resource](link-launcher.md) to run heavy native links
in host link slots without hiding their processes from the outer build
controller. Links through SDK compiler bindings take the same slots.

`emberbsd_sdk.publication` provides `DIRECTORY_PUBLICATION_API = 1`.
`require_directory_publication()` checks the host and native symbol without
filesystem writes. Call it before starting a producer. An old API1 source can
lack this capability; check the constant explicitly before using the module.

`publish_directory_noreplace(source, destination)` moves a real directory to a
new destination entry. It returns `None` on success. Parent aliases are resolved;
the source leaf must not be a symlink. An existing file, directory or symlink at
the destination is never replaced. A destination created after path validation
is also protected by the native operation.

Darwin uses `renamex_np` with `RENAME_EXCL`. Linux and EmberBSD use libc
`renameat2` with `AT_FDCWD` and `RENAME_NOREPLACE`. EmberBSD needs both libc and
kernel support. The availability check verifies the libc symbol and reads the
running kernel's `vfs.generic.renameat2_flags` before making a system call.
The destination filesystem can still reject the operation.
Native errors retain their errno, including `ENOSYS`, `EOPNOTSUPP`, and `EXDEV`.
The wrapper never falls back to ordinary rename or copy.

The caller must own the source and both parent directories throughout the call.
The API does not lock those paths against another writer. It does not validate
packages, drain producers, delete work, or establish crash durability. Those
contracts remain with the caller and the existing process APIs.

The wrapper derives from the BSD-licensed Ports
[`bundle-gcc16.py`](https://github.com/oxtech-ember/EmberBSD-Ports/blob/2313b5f8d9b124369310f2b9f4f9a94c4852861f/profiles/installer-desktop/bundle-gcc16.py).
The fixed native ABI follows Darwin `sys/stdio.h`, Linux UAPI
[`fs.h`](https://github.com/torvalds/linux/blob/v6.17/include/uapi/linux/fs.h) and
[`fcntl.h`](https://github.com/torvalds/linux/blob/v6.17/include/uapi/linux/fcntl.h),
and the matching EmberBSD `sys/fcntl.h` constants and libc declaration.

Run `python3 -m unittest discover -s tests -p 'test_publication.py'`.
The filesystem cases execute the current host's native operation. Separate ABI
fixtures check Darwin, Linux, and EmberBSD arguments and injected failures.


## Read a binary producer stream

`emberbsd_sdk.stream` provides `PRODUCER_STREAM_API = 1`.
`run_streamed(argv, consume, *, cwd=None, env=None, stderr_limit=1048576,
timeout=None, input=None, empty_snapshot_timeout=2)` calls `consume(reader)`
with binary stdout. The reader accepts explicit read sizes from zero through one MiB. Short reads are valid. The
callback must not retain the reader after it returns. Unread output is drained.
The returned `StreamResult` contains the callback value, stderr bytes and a
`stderr_truncated` flag. Stderr is drained concurrently. Only its first
`stderr_limit` bytes are retained. The limit is at most one MiB.

`capture_streamed(argv, *, stdout_limit=1048576, input=None, **options)` uses the same
producer contract and returns captured stdout as `StreamResult.value`.
It rejects stdout above the explicit limit. An output/parser error still drains
the pipes and checks the producer's completed status. A nonzero producer status
raises `CommandError` with that exact status and bounded stderr. It takes
precedence over a parser error. This includes status 97 and negative signal
statuses. The error also has a `stderr_truncated` flag. For `capture_streamed`,
the error contains the stdout prefix in `stdout`. This prefix is at most
`stdout_limit` bytes. Its `stdout_truncated` flag is true if the output exceeded
the limit. The extra byte used to detect overflow is not exposed.

The additive `PRODUCER_INPUT_API = 1` capability accepts `input=None` or bytes.
`None` keeps standard input at `/dev/null`. Bytes, including an empty value,
are staged in a private `tempfile.TemporaryFile` and rewound before the producer
starts. The producer receives a regular file as standard input. The controller
does not write a pipe while it waits to read stdout or stderr. This supports
input larger than a pipe buffer and producers that write output before reading
input. The temporary file closes on success, refusal, startup failure, timeout
and interruption, after any required session drainage. Invalid input types fail
before temporary-file allocation or producer startup. Staging uses the host's
configured temporary directory and may fail before a producer starts. The read
deadline begins after producer startup; it does not bound input staging.
Consumers that pass input must check `PRODUCER_INPUT_API` before startup.

The additive `PRODUCER_INSPECTION_API = 1` capability accepts a finite positive
`empty_snapshot_timeout`, in seconds. The default is 2. It bounds each attempt
to prove an empty session when process rows change during inspection. A caller
can select a larger budget for concurrent build activity. Unknown rows still
block empty-session proof. The polling interval and ownership checks do not
change. Persistent uncertainty still fails after this budget. This budget is
separate from the producer read timeout and the stop grace periods. It also
applies to the inspector's startup probes, before the read timeout starts.
Invalid budgets fail before input staging or producer startup. Consumers that
set this option must check `PRODUCER_INSPECTION_API` before startup.

`SessionInspector(env=None, empty_snapshot_timeout=2)` owns this policy.
`OwnedProcessGroup(..., empty_snapshot_timeout=2)` forwards the option when it
creates an inspector. An explicit inspector retains its own policy.

Both functions reuse `OwnedProcessGroup`. They do not create another process
backend. A producer that leaves a live descendant is rejected. Session drainage
finishes before return or exception. A signal handler can interrupt a read;
the CLI owns those handlers. A second signal cannot interrupt session drainage.
An optional finite positive timeout bounds waiting for output. A session
inspection can use its own budget before the next read-timeout check. The
existing session-stop grace periods apply after interruption. The callback must
also bound its own processing; the SDK cannot preempt arbitrary Python code.

`ProcessOwnershipError` remains distinct and takes precedence over other
failures. A consumer must retain and quarantine its writable work. Neither
function publishes, deletes or authenticates that work. An old API1 source may
lack this additive module. Consumers must check `PRODUCER_STREAM_API` explicitly
and report the missing capability before starting a producer.
