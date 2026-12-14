# Install packages and build missing tools

## Missing binaries and source builds

For one unpublished `--package`, a repeat `install` checks the installed
path and queries that recipe with the selected SDK make. If its platform,
destination and full package name match, the client skips dependency ordering.
A version or revision change goes through Ports. Keep the package revision
current when a patch or option changes the package contents.
`plan` still requests the full source graph.

Add `source` to the configuration when compilation is available:

```json
"source": {
  "ports_root": "/work/EmberBSD-Ports",
  "pkgsrc": "/work/stages/pkgsrc-export/FINGERPRINT/pkgsrc",
  "makeconf": "/work/config/aarch64.mk.conf",
  "state": "/work/build/aarch64/package-state"
}
```

Use Ports with the binary selection interface (first revision
[`c7cedf8b`](https://github.com/oxtech-ember/EmberBSD-Ports/commit/c7cedf8b)) and
the pkgsrc export stage of that Ports state (`scripts/pkgsrc-export-stage.py
prepare` prints `STAGE`; use `STAGE/pkgsrc` here and in `makeconf`), the
existing native compiler/tool selection and
the same shared cross-bulk state as ordinary source builds. The client checks
effective Ports destinations and platform against binary destinations before
running the producer. It does not silently invent another build configuration.
If missing binaries need this configuration and it is absent, installation
stops before changing packages and names the roots that require Ports.

Ports package sets supplement the published sets when `source` is configured.
If a requested package is missing, `plan` and `install` ask Ports for one dependency graph.
The client uses the same signed catalog snapshot for the entire selection.

- Match each host tool (`@native`) and target dependency in its configured repository.
  Require the platform, package path and full package name, including the revision.
  Check the signed runtime dependencies against the graph too.
- Stop at a current installation or a matching binary. Omit its build tools
  unless another source package needs them. Keep explicit requests.
- Verify and install the selected archives before starting one Ports controller.
  The controller can start a package as soon as its dependencies finish.
  For `install` it also installs the final target packages. The SDK checks
  their exact names in the target package database before it reports success.

This installation path uses signed package identities. It works with catalogs
that have no build reuse keys. For example, if only an application is missing,
its published target library and native generator can both come from the catalog.
A different revision or an incomplete runtime match leaves the dependency in Ports.

For source work, Ports checks [one reuse key](https://github.com/oxtech-ember/EmberBSD-Ports/blob/main/profiles/common-build-tools/cross/docs/reuse-key.md)
for local archives and the signed S3 cache. An explicit `packages.py build`
does not substitute an archive based on its package name alone.

The source schedule holds the Ports `build.lock` while it reads the saved graph
and runs the controller. The lock PID is the process
that starts the controller, not the client. That directory carries a token
only that owner writes. A second client whose `mkdir` is rejected does not
read, signal, or remove it. Before the controller may exec, the owner records its PID, the `ps` creation
time, and the kernel start time: the Linux `/proc` start tick, or, on Darwin,
the Mach birth tick from `proc_pid_rusage`. The owner does not
start a thread. It polls the death pipe while it waits, and the controller is
forked from that single-threaded process. An outer drainer survives the lock
PID and acts only when that PID was killed and the token is still its own. It
rereads the record after the death. It signals the recorded controller only
when a fresh `ps` row still matches and, if a kernel start time was stored,
that start time still matches. A controller that init or launchd has inherited
is not signaled when the only stamp on hand is the one-second `ps` creation
time. A stored kernel start time, including the Darwin Mach birth tick, is
enough to signal that recorded controller after its children are gone.
Children are taken from `ps`, and on Darwin also from `proc_listchildpids`,
because the real cross-bulk shell is a new session: `ps` can report it as
reparented while it is still a child of the stage supervisor. The recorded
controller is the outer shell, not the supervisor. That shell is frozen
before any descendant is killed, and a parent is killed only after the
children from that snapshot are gone. A child that appears in
`proc_listchildpids` after the `ps` snapshot has a kernel birth and no `ps`
stamp. That child does not cancel the freeze. It is stopped by that birth
and killed before its parent. The parent is not continued after a child from
the snapshot has been killed, so the Ports shell cannot start a replacement
`bmake`. One refused snapshot is not the last attempt. Killing the
supervisor, or killing the outer shell first, delivers `SIGHUP` to the
supervisor and leaves the real shell and `bmake` running under launchd. One
`SIGINT` closes the owner's death pipe; the drain does not depend on `recv`
raising `KeyboardInterrupt`. The owner reaps that recorded controller with
`waitpid` before it removes the lock. `ECHILD` is not an exit while a fresh
`ps` row is still that process or the stored kernel birth still matches. A
zombie is not signaled; if its identity cannot be shown to be gone, the lock
stays.
The drainer remembers descendants it actually saw in that tree. A process
that had already left the tree is not signaled from the `ps` creation time,
and the lock stays while any remembered identity is still alive. `ps` creation time is not absolute proof:
the same PID can be reused in the same second, and a double-fork that leaves
the tree before a poll can be missed. A reused PID, a failed receipt copy, a
failed log copy, or no record leaves the lock and the private schedule in
place. A killed client closes the death pipe; one interrupt does the same.
`STATE/order` is not rewritten. The controller receives a private copy of the
edges and receipts. Its logs are copied into `STATE/logs` before that private
directory is removed, both when the owner finishes and when a killed owner is
recovered. The controller's own `build.lock` is on that private copy because
the Ports lock is not reentrant. Do not remove `build.lock` while its PID is
alive, while the recorded controller is running, or while a remembered
descendant identity is still alive.
Every lock the client takes itself (`client.lock`, the cache `.lock`,
`.sdk-lock`, `update.lock`, `bootstrap.lock`, and `build.lock` when no
supervisor holds it) keeps a kernel `flock` on `held` inside the lock
directory. A killed client or a reboot leaves the directory, but the kernel
releases `held`; the next client reclaims that lock itself. A lock without
`held` belongs to another owner, or to a client killed in the short window
before `held` existed; it stays until that owner's recovery removes it.
Lock directories live on a host-local filesystem: `flock` is not shared
between hosts.
The private copy keeps the full edges, so a native tool that
a later target package feeds still receives that target's settings.
The client passes the private `STATE/order` to `selected-build`. Ports installs
the scheduled nodes and uses the saved edges without ordering the subset again.
Use matching SDK and Ports checkouts for source builds. The 0.29 client uses
`build` for saved schedules. Current Ports leaves the final archives uninstalled
with that command. Run the current SDK `scripts/packages.py` for these builds.
For each observed root, the SDK keeps the latest `reuse` and `reuse-misses` rows
in the shared state. A cache hit clears a previous miss for that root.
An interrupted run preserves the evidence for roots it did not reach.
Ports schedules the LLVM, Qt and ICU pairs with their shared stages.
A package recorded skipped or failed is not treated as
built, even when Ports exits 0 for a skip; its dependents do not start. A
done row names the PKGPATH and the PKGNAME that was built. That PKGNAME has
to be the graph package. A native package that Ports reused because the host
database already has `BASE>=version` has no done row and is accepted from
that host database; it is not scheduled again. A newer target package is the
same `BASE>=version` result and is not scheduled, because Ports would
otherwise `package` and `replace` it with the older graph package. An
installed target of the same package base is not scheduled when pkg_tools
cannot show that it is older. A target
package is accepted from an exact name in its own database or from a matching
done row. The same PKGNAME in the other database does not count. For an older
installed package, the client selects a matching binary or lets Ports
produce the exact package in the graph. It keeps newer installed packages.
If `STATE/order` or `STATE/edges` is
missing, or does not contain every source root, the client keeps one
`selected-build` of the remaining roots and does not split that build.

Compilation requires its usual prepared compiler/sysroot inputs. It may download
upstream sources, but it does not upload locally built packages or need a release
signing key. Use the existing source `packages.py build` command for an explicit
source build even when a published binary exists.


## Target packages

Read the [target package procedure](sdk-client-target-packages.md#target-packages).
