# Run and inspect host processes

## Select the source and interpreter

Ports consumers receive the SDK source through `--sdk-source` or the recipe's
`EMBERBSD_SDK_SOURCE`. They load modules from that source's `src` directory and
check the library API version. The initial API version is `1`.

Select the build-host Python executable explicitly for a build. Record its
resolved path, version and identity with the SDK/Ports source commits. Use that native Python executable for host controllers; reserve target Python for target execution.

The control modules require no third-party Python packages, `pip` installation
or virtual environment. Upstream components retain their documented tools and
package dependencies. Those tools do not become hidden imports in SDK control
modules.


## Check inputs and side effects

Use explicit validation for required fields, types and numeric ranges. Reject
duplicate JSON keys and nonfinite values. Keep text encodings explicit. Read
binary artifacts as bytes and hash the original bytes.

Use argument arrays to start programs. Supply the selected environment and
working directory. Check exit status and retain diagnostic output. Keep
platform process control behind the declared backend; POSIX process groups
do not establish native Windows support.

The Darwin producer backend uses base-system `ps` and the public
`proc_pid_rusage` interface through Python's standard-library `ctypes`. Linux
reads coherent session and birth fields from `/proc/PID/stat`. It pins each
process directory while it reads the effective UID from `/proc/PID/status`.
Linux sends signals through pidfds so PID reuse cannot redirect a signal.
No additional Python package is required.

Linux starts a private Python supervisor as each owned session's leader. The
producer inherits that session. Its ID is known before the supervisor can start
writable work. The supervisor acts as a child subreaper and reports the
producer's actual exit status. It waits for all its children before it confirms
shutdown. This contains orphan reaping without changing the controller's process-wide state
or waiting for unrelated children. Zombies remain owned until reaped.
Supervisor failure makes shutdown unproven and raises `ProcessOwnershipError`.

For an unsupervised Linux snapshot, vanished PIDs and births in or after the
snapshot's clock tick make an empty result uncertain. An owned session becomes
empty only after its supervisor proves that no descendants remain. Unrelated
process churn cannot substitute for this proof. The Linux effective-UID check
applies only to a session with a supervisor record, which exists only after a
build is launched. Before launch, the controller session can contain processes
of another user, such as `sudo` or a CI runner. They are not producers and do
not count as an ownership change. The backends check their native
prerequisites before they start a producer.

The backend must stop all process groups in its owned session before it
releases object locks. Commands must retain their effective UID and must not
start a different session. This contract does not contain arbitrary detached
daemons. Hosts other than Darwin and Linux require a separately qualified
process backend.

`process.ContextLocks(paths, lock_root, *, shared=False, wait=False)` keeps
`flock` handles open until the caller closes the context. By default acquisition
is nonblocking and refuses a busy context. `wait=True` waits for each lock in
the same sorted path order; interruption closes handles already acquired. It
does not promise a timeout, fairness or priority over later readers. The
default remains exclusive and is required for producers or installers. `shared=True` allows
concurrent read-only context users; an exclusive holder conflicts with it.
It does not authorize writes or installation; callers must acquire the default exclusive mode before mutation. Lock names, supplied path
identity, lock root and no-follow regular-file checks are the same in both
modes. Every user of a context must pass the same canonical path value and lock
root.

`CommandError` retains the completed command's exit status or signal.
`ProcessOwnershipError` means that producer shutdown could not be confirmed.
It contains the session ID, reason and optional log path. A consumer must keep
the work and reject its reuse after this error. Keep a persistent refusal
marker outside immutable input inventories. Classify an uncertain shutdown as an ownership error and retain its work for inspection.

Resolve source and destination identities before writes. Refuse overlapping
input/output trees and unexpected links. Keep exclusive creation, locks,
incomplete markers and receipts where the operation requires them. A failed
producer cannot authenticate an earlier artifact at the same path.

Use `unittest` for executable contracts and refusal cases. Keep tests of real
filesystem and process behavior separate from command fixtures. Record the
interpreter and platform for actual results. Type annotations document module
interfaces; they do not replace input validation or runtime checks.

Use the shared [`elf` inspection API](elf.md) for bounded header, dynamic and
relocation reads. It uses file bytes and does not invoke a loader or an external
ELF tool. Target relocation support remains policy in the Ports consumer.


## Run a logged producer

`process.run_logged(argv, log, *, cwd=None, env=None, append=False,
empty_snapshot_timeout=2, timeout_seconds=None)` uses the existing `OwnedProcessGroup` backend.
It returns `subprocess.CompletedProcess` on success. A failed command raises
`CommandError` with the producer's status and log path. The default creates an
exclusive log. `append=True` requires an existing regular log and retains its
identity checks.

`timeout_seconds` optionally accepts a finite positive `int` or `float`.
The default `None` adds no runtime deadline. A monotonic deadline starts before
owned leader startup and is checked while the producer is running.
The deadline is checked after every poll, including a completed result.
A completed result first observed at or after the deadline is refused.
Expiry raises `SDKError` with the timeout reason and retained log path.
The existing stop and full-session drain complete before return.
Startup qualification, a startup call, inspection, and drain proofs can take additional time.
This option does not promise a hard total wall-clock bound.
Invalid values fail before backend qualification, log creation, or producer startup.
An unproved drain still raises `ProcessOwnershipError`; callers must retain or quarantine work.

`empty_snapshot_timeout` accepts a finite positive `int` or `float` in seconds.
The default remains 2. The value reaches the inspector before its startup
qualification probes. It bounds each attempt to prove an empty session during
qualification and drainage. It is separate from the producer's runtime and the
session-stop grace periods. A larger value allows more inspection retries; it
does not relax ownership checks or make uncertain rows absent. Invalid values
fail before backend qualification, log creation, or producer startup.

The caller must retain its context locks until the function returns or raises.
`ProcessOwnershipError` still rejects reuse of writable work. The optional
keyword is an additive API1 interface; callers must select an SDK revision that
provides it. Existing calls retain their previous defaults and exit behavior.

If final drainage raises `ProcessOwnershipError`, the SDK makes one best-effort,
nonblocking poll of its owned leader. On Darwin, this reaps a leader that exited
during a failed session inspection. It does not wait for unrelated children or
prove an empty session. The original session ID, reason and producer log remain in the
ownership error, even if that poll also fails. Work reuse remains forbidden.

Run `python3 -m unittest discover -s tests -p 'test_inspection_budget.py'` and
`python3 -m unittest discover -s tests -p 'test_process.py'`. Clocked contracts
check startup qualification, completed-session inspection, and final drainage
without waiting 30 wall-clock seconds. Native producer contracts check both the
default and explicit inspection budgets. These checks do not change compiler
diagnostics or establish a target runtime result.
