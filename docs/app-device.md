# Run an application on a device

The SDK can send a built application to an explicitly selected SSH device and
run it there. The caller selects the SSH destination as a host name or
`user@host`. The SDK does not discover devices or choose a destination.

The Python API is:

```python
run_device(executable: Path, device: str, values: list[str], *,
           host_prefix: Path) -> int
```

The SDK hashes the executable and stores it as
`$HOME/.ember-apps/<sha256>` on the device.
Set `EMBERBSD_DEVICE_CACHE_PARENT` to use an existing absolute directory owned by the remote user.
The SDK creates `.ember-apps` inside it. A cache hit verifies the file owner,
mode, link count, and content hash before running it. A hit sends no application data.
For larger files, the client keeps SHA-256 hashes of 64 KiB blocks for each path and device.
If the previous file is available, the device copies it and applies changed blocks with `dd`.
The client sends the complete file if the base is missing or more than 64 ranges changed.
The device checks the final size and SHA-256 before it installs a new entry.
Application arguments pass
as separate shell arguments. Standard input, output, and error use the SSH
session. The returned integer is the application's exit status.

The OpenSSH client uses batch authentication, requires the normal known-hosts
check, and disables password prompts, agent forwarding, and SSH forwarding.
Add the device host key to the user's normal known-hosts file before running an
application. The SDK uses an SSH client from `host_prefix` when available, then
uses the host's `ssh` from `PATH`.

OpenSSH multiplexing reuses one authenticated connection for the cache check,
optional upload, and run. The master remains available for up to 60 seconds, so
separate `app run` commands to the same user and device can reuse it. The
control socket is placed in an owned mode `0700` directory under `/tmp`. Its
short name is derived from the local user ID and SSH destination. It does not
change the user's SSH configuration or use a listening network port. The
server still applies its normal SSH authorization and host-key checks.

The device keeps the current application and up to four older verified
versions. Cleanup removes only regular, owned files with a matching hash and
private mode. Symbolic links, files with extra hard links, corrupt entries,
and other names are left alone. A running application holds a private hard-link
lease, so cleanup skips its executable. The cache and lock are private to the
device account. The device must supply `flock` with file descriptor support.
The remote shell locks the persistent `.lock` directory and records the PID and start time in `.lock/owner`.
It waits up to 30 seconds for another cache operation and releases the lock before it starts the application.
The kernel releases the lock when the holder exits. An old owner record does not block a new run.
Leave the lock directory in place.

For [device diagnostics](applications.md#diagnose-a-device-failure), use the SSH output and
the matching local ELF file. Use `symbolize` to resolve addresses against the executable and its
debugging symbols:

```python
symbolize(executable: Path, addresses: list[str], *, host_prefix: Path) -> int
```

The SDK runs `llvm-addr2line` from `host_prefix` and returns its exit status.
This operation is local and does not connect to a device.

These functions require Python 3.15 and the standard library. They do not build
the executable, install target libraries, configure SSH trust, or guarantee
that an arbitrary executable is compatible with the selected device. Running
the application requires an SSH account that can execute files in its home
directory and enough space in its private application cache.
