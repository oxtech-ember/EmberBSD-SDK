# Run and debug an application on a device

The SDK can deliver one application to an explicitly selected SSH device, run
it, and attach a local GDB session. It does not discover or select a device.
The caller supplies a host name or `user@host` SSH destination.

`emberbsd_sdk.app_device.run_device` implements this host API:

```python
run_device(executable: Path, device: str, arguments: list[str], *,
           debug: bool, sysroot: Path, host_prefix: Path) -> int
```

The module stores the executable at `$HOME/.ember-apps/<sha256>` on the
device. Set `EMBERBSD_DEVICE_CACHE` to a private absolute directory to use another volume.
Use an account-owned directory with mode `0700` under a trusted parent.
The SDK verifies the stored content before reusing it. A new file is written
to a temporary path, marked executable and renamed into place. Application
arguments pass as separate quoted shell words. The returned integer is the
remote application's exit status.

The OpenSSH client uses batch authentication, rejects unknown host keys and
disables agent forwarding. Configure the device's host key in the user's
normal SSH known-hosts file before connecting. The SSH client comes from
`host_prefix` when installed there; otherwise the host's OpenSSH client is
used. A failed SSH delivery raises `RuntimeError` with its diagnostic.

With `debug=True`, the SDK runs the local `gdb` from `host_prefix`, loads the
local executable with its symbols, sets the supplied target sysroot and starts
`gdbserver` on the device. The GDB remote protocol uses the SSH standard input
and output channel. This mode opens no listening TCP port. The target must
provide a compatible `gdbserver` that supports its standard I/O transport.
The AArch64 `devel/gdb` recipe builds a native debugger and disables gdbserver.
Installing it alone does not supply either endpoint of this remote session.
The target must also permit the selected user to execute and debug the
application. The GDB session is interactive, and its exit status is returned.
The SDK reports an error when local GDB or the sysroot is unavailable.

`symbolize` resolves local addresses with LLVM's `llvm-addr2line` from the
selected prefix:

```python
symbolize(executable: Path, addresses: list[str], *, host_prefix: Path) -> int
```

It prints function and source information, including inline frames, and
returns the symbolizer's exit status. It does not connect to a device.

These functions require Python 3.15 and the standard library. They do not
build the executable, install target libraries, configure SSH trust, or
establish compatibility between an arbitrary target and local debugger.
