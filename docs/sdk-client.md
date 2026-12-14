# Minimal SDK client

For CMake, Meson, Cargo, Go and Python applications, start with [app init, deps and build](applications.md).
Only `app deps` requests packages. Local builds reuse the selected tools and sysroot.

The client connects the signed `current` catalog to pkg_tools and the existing
Ports package selector. It prefers a compatible installed package, then a
published binary, and builds missing roots with Ports. Network, integrity and
signature failures are errors, not reasons to compile another package.

One configuration describes the native prefix, optional target sysroots, or a live target installation.
All tasks share these prefixes, package databases and a bounded SHA256 archive
cache. Selection remains versionless; host/target ABI comes from configuration.
The client reads authenticated metadata in a private temporary directory and
cleans it up after use. It downloads and verifies the entire binary selection
before installing.
Target sysroots use pkg_add's alternate root and no-script mode; an explicit live target uses native package hooks.
There is no separate dependency resolver or toolchain per task. Profile builds
keep project and target work directories apart while sharing the configured
distfiles and fingerprinted pkgsrc export.

The client starts `pkg_add` with `umask 022` in every install mode.
This gives implicit package directories consistent permissions.
The client keeps the caller's mask for its own files and directories.

## Use the client

For a machine without Python or SDK tools, use the [first-install bootstrap](bootstrap-client.md).
It provides an `ember-sdk` command and default configuration in one native prefix.

Use Python 3.15 and a native prefix containing OpenSSL and pkg_tools. No compiler
or bmake is loaded for binary-only operations. A client configuration is shared
by tasks using the same target/ABI; other targets can share its native prefix
and cache. Paths below are examples, not directories created automatically:

```json
{
  "schema": "emberbsd.sdk-client.v1",
  "host_prefix": "/work/host-pkg-llvm",
  "cache_dir": "/work/cache/packages",
  "state_dir": "/work/sdk-state",
  "url": "https://emberbsd-pkg.oxteam.me",
  "cache_limit": 536870912,
  "repositories": {
    "darwin-arm64": {
      "host": {"os": "Darwin", "arch": "arm64", "abi": "macos-27.0", "runtime": "libSystem"},
      "prefix": "/work/host-pkg-llvm",
      "pkgdb": "/work/host-pkg-llvm/pkgdb"
    }
  }
}
```

Platform identity must match the published repository exactly. Host OS/CPU must
also match the executing machine. Optional `https_ca` selects a public HTTPS CA
file; `trust_root` overrides the bundled EmberBSD signing root for private/test
repositories. They have different purposes. `url_prefix` selects a server
namespace. No S3 credentials are needed.

An optional `https_proxy` is an explicit HTTP CONNECT URL, such as
`http://proxy.example:8080`. TLS, SNI and certificate verification remain bound
to the repository hostname through the tunnel. Proxy credentials, paths,
queries, fragments and HTTPS-to-proxy transport are unsupported and refused.
Without this setting the client connects directly; environment proxy variables
are not consulted. This setting changes transport only, never release or package
authentication.

```sh
python3 scripts/packages.py --config /work/client.json list
python3 scripts/packages.py --config /work/client.json show --set host-fetch
python3 scripts/packages.py --config /work/client.json catalog --state-dir /work/user-state --cache-dir /work/user-cache
python3 scripts/packages.py --config /work/client.json plan --set host-fetch
python3 scripts/packages.py --config /work/client.json install --set host-fetch
python3 scripts/packages.py --config /work/client.json install --package net/fetch@native
python3 scripts/packages.py --config /work/client.json install --if-missing --package net/fetch@native
python3 scripts/packages.py --config /work/client.json installed
python3 scripts/packages.py --config /work/client.json plan --installed
python3 scripts/packages.py --config /work/client.json update
python3 scripts/packages.py --config /work/client.json cache-clean
```

Use `install --if-missing --package ROOT` in a development loop. Repeat
`--package` for more roots. The client checks the installed paths in each
selected host or target database. If all paths are present and no recovery
is pending, it skips the network and Ports. It accepts the installed versions.
If a path is missing or ambiguous, the client runs the normal installation
for the whole selection. This can require a network connection.
Use ordinary `install` for sets, sysroots and current recipe versions.
Use `update` to check for published updates.

`profile-plan --profile FILE` prints the build plan of a [build profile](build-profile.md);
`profile-build --profile FILE` builds it.
It reads the optional `build` section of the configuration and installs nothing.
Set `build.work` separately for each project and target. Otherwise the client
uses one workspace per target under `profile-work` in the shared cache.
The cache root is `EMBERBSD_CACHE_ROOT` or `$HOST_PREFIX/var/cache`. It holds
`distfiles` and the default `pkgsrc-export` directory. If you set `source.pkgsrc`,
the client derives the export root from that tree. An explicit
`build.pkgsrc_export_root` must agree with it. Profile builds and the standalone
OS release builder verify the same [Ports export](build-profile.md).

`catalog` prints every verified package in the configured repositories. It does
not install. `desktop_metadata` is false: the signed record is PKGPATH,
PKGNAME and artifact size. `catalog_role` is `library` for library categories
and `lib`/`py-` names, otherwise `package`. That value is not a GUI test.
`role` becomes `desktop` only when the installed pkgdb lists a regular
`share/applications/*.desktop` file for that package, the file is a visible
GUI application, and its executable resolves inside the configured prefix.
The name, icon, categories and `exec` come from that file. `desktop_binding`
is `installed-pkgdb` or `unavailable`. `counts.desktop` is the number of those
applications. `counts.total` stays the number of signed packages. `plan
--package` remains the closure of that one root, not this index. `--state-dir`
and `--cache-dir` redirect the temporary snapshot and cache for read-only
commands. They are rejected for `install`, `update` and `cache-clean`.

Empty `plan`/`install` does nothing. A withdrawal removes unavailable roots
from published sets; a selected set with no published packages is refused
and names the set to build with a configured Ports source. Plans show roots, exact package names,
dependencies, `installed`/`cache`/`download` actions, bytes to download/unpack,
replaced package names, and roots requiring compilation. Installation reports
reuse, additions, replacements, cache hits, download bytes and source roots.
Successful installs remember the union of
explicit roots in `selection.json`; pkg_tools remains the version/file owner.
No packages are removed merely because a later task selects fewer roots.

### Download one release artifact

On an EmberBSD device with the client zipapp installed, set `artifact_id` to
the exact artifact ID from the release instructions for your board. On FFS,
a private directory under your home is a suitable download location.

```sh
mkdir -m 700 "$HOME/os-download"
/usr/pkg/bin/python3.15 /usr/local/libexec/ember-sdk.pyz \
  --config /usr/local/etc/ember-sdk.json fetch-artifact \
  --artifact "$artifact_id" --output "$HOME/os-download/boot-set.tar.xz"
```

The ID selects one file from the signed current release across all platforms.
The command verifies the channel signature and expiry, the release signature,
and the file size and SHA256. It then creates the output file or atomically
replaces an existing regular file and prints the signed artifact record as JSON.
Download and verification failures preserve an existing file. Installation and
activation are separate steps.

### Download an OS update for the installed profile

Enrolled devices select and activate releases through the base `ember-update` service.
Image producers and installations with the SDK client can use the command below to obtain a verified kit.
[Device updates](https://github.com/oxtech-ember/EmberBSD-Docs/blob/main/modules/updates.md)

The installed OS supplies its profile name and stores the last installed and
failed generations. Set `floor` to the greater of those two numbers, or zero
on the first check. Select a new output name under a directory owned by the
caller. A private directory on FFS is suitable. The running kernel, libc and
filesystem must support atomic no-replace directory publication.

```sh
/usr/pkg/bin/python3.15 -I /usr/local/libexec/ember-sdk.pyz \
  --config /usr/local/etc/ember-sdk.json fetch-os-update \
  --os-profile "$profile" --after "$floor" --output "$work/candidate"
```

The client requires one configured native target repository. It authenticates
current and its release, then verifies the profile descriptor and the full
target tuple. All members come from that same release. A missing or superseded
object fails this attempt. The caller can check current again on the next pass.

Exit 0 publishes the complete directory with mode 0700. It contains the verified
`update.json`, `boot.tar.xz`, `base.tar.xz`, `etc.tar.xz`, the selected
`comp.tar.xz` if present, and both signed envelopes (`current.p7m` and
`release.p7m`). The client preserves the archive bytes and does not extract
them. An existing output entry is never replaced. Exit 3 means the authenticated
generation is at or below the floor. The client downloads no member archives
and creates no output on that path. Both results print the descriptor as JSON.
An input, trust, transfer or filesystem error returns 1. CLI syntax errors
return 2. If an error occurs during the final directory sync, check for the
complete committed directory before retrying.

An ordinary user can stage a download for inspection. A privileged installer
must control its staging directory and verify the signed records before
trusting a copy from another user. The OS owns profile selection, installation,
boot confirmation and the generation floor.
See the [OS update descriptor](signed-releases.md#os-update-descriptor).

## Installed versions and updates

`installed` reads each configured pkgdb with one `pkg_info -X -a` query.
It shows exact package versions, including `nbN`, and their versionless roots.
It needs no network, OpenSSL, compiler or Ports checkout, and runs no package hooks.
For an EmberBSD base, `os_release` shows the installed `/etc/release` header.
An absent header is reported as null. Configured ABI and the native kernel
release are separate fields; neither declares the EmberBSD product version.

`plan --installed` previews updates. `update` applies that selection through
the same download, signature, compatibility and pkg_tools installation path.
Both read the actual installed packages in each repository, including packages
installed outside this client. They never expand package sets or replay
`selection.json`. Removed packages stay removed. Adding another program to
current does not add it to an installation or invalidate an unchanged package.
Only installed roots and their published runtime dependencies are selected.
Two configured target roots retain separate package selections and databases.

Use `update --package category/package[@native]` to select one installed root.
The corresponding preview is `plan --installed --package ROOT`.
An uninstalled root is an error. Use `install` to add packages or a sysroot.
Installed packages absent from current, or lacking PKGPATH, are retained and
reported. Update does not compile them. A dependency cannot replace a retained
package by base name. Replacing packages with missing or different installed
PKGPATHs requires explicit migration, as do package renames.
Older catalog versions are refused before package mutation, using
pkg_tools version comparison. Compatible updates retain the safeguards below;
an incompatible ABI transition still stops before the first package changes.

The OS and each package have their own versions. The catalog is an authenticated
list, not a version of the installed system. There is no global generation or
persistent catalog replay state. Changing the catalog does not invalidate
unchanged installed packages. The current channel uses the single v2 contract;
old channel formats and command options are not supported. See the
[coordinated cutover](signed-releases.md#cutover-to-the-single-channel-contract).
Existing bootstrap archives retain their embedded client. Repackage the zipapp
from this SDK revision to use these commands with an existing configured prefix;
this does not rebuild installed packages. Source publication does not update
the client already installed on another host.

Use [`auto-update`](automatic-updates.md) for periodic installed-package updates.
It delegates each attempt to `update`, with no service installation or settings
changes. Starting the controller and delivering it to an existing bootstrap are
separate actions.

## Application compiler and sysroot

When the selected channel publishes the compiler set and a matching sysroot:

```sh
ember-sdk plan --set sdk-c --target aarch64
ember-sdk install --set sdk-c --target aarch64
/absolute/ember-sdk/bin/aarch64--netbsd-cc hello.c -o hello
```

`--target` adds one signed `sysroot` artifact to the selection. It uses the
matching target repository's configured `sysroot`, or `HOST_PREFIX/sysroots/TARGET`
when only a native repository is configured. An ambiguous target/ABI is refused;
no board or different compiler family is chosen implicitly. The native compiler
is shared by all targets. `--target` alone can acquire a sysroot before its compiler.
When the host prefix contains Clang, installation checks the target compiler
aliases before downloading the base or packages. For one host prefix and target
triplet, use the same SDK state directory and target sysroot for every install.
Give independent SDK installations their own host prefixes.
An install can share a prefix with a running build when it reuses every selected
package in that prefix. Adding compiler aliases, changing packages, and recovering
deferred hooks or automatic installation flags need exclusive access.

The archive contains the existing [sysroot transfer](sysroot-transfer.md) bundle.
All downloads are verified before installation. The base is restored at a new
path before target packages populate its pkgdb. An existing matching artifact
is reused without downloading or hashing the entire tree. A different or
unrecognized sysroot is preserved. To update an installed SDK sysroot, inspect
the target plan and run the component update:

```sh
ember-sdk plan --installed --target aarch64
ember-sdk update --target aarch64
```

The update selects that target's installed packages from the authenticated
catalog. It imports the signed base in a sibling directory, preserves package
registrations and local changes, and applies package revisions there. It checks
required target libraries and the LLVM runtime before it exchanges the two
directories. A required file is provided when it exists. A required shared
library `lib*.so.MAJOR.MINOR` is also provided
when its SONAME link `lib*.so.MAJOR` resolves in the new base to a file of the
same major with an equal or newer minor that declares that SONAME
(`requires.py`): pkgsrc records
the full file name, for example `/lib/libc.so.12.224`, while the dynamic linker
loads the SONAME. A package update
replaces an installed package file only when its bytes match the MD5 that
pkg_install recorded and its mode is the mode of the new package version:
pkg_install records no modes, so another mode can be a local change or a
mode that the new version of the package changed; either way the update stops
and names the `chmod` that accepts the package mode. A conflicting
local file, missing required library, incompatible compiler binding, or active
build leaves the original installation available.
The update preserves configured compiler commands and checks their runtime selection.
Use the matching host compiler for that target. Use `install --target` to add
compiler commands to a prefix that does not have a target binding.
The host kernel and filesystem must support atomic directory exchange.
The signed target runtime is part of the sysroot, with no external artifact dependencies.

Once Clang is present, installation creates the existing SDK's operation-aware
`TRIPLET-cc`, `TRIPLET-c++`, `TRIPLET-cpp`, `TRIPLET-as` and `TRIPLET-ld` bindings
in the native `bin` directory. They select the target, sysroot and matching LLVM
runtime without consulting a source checkout on each compilation. Direct `ld`
calls still require the caller to select its libraries. An absent sysroot artifact
is reported explicitly: the Ports package fallback does not build an OS base;
use the [sysroot builder](sysroot.md) for that producer.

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
The client does not order a native-only subset with `selected-build`.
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

A target repository configuration has `target` instead of `host`, plus the
absolute `sysroot` and pkg_tools `os_version`. For example:

```json
"aarch64": {
  "target": {"arch": "aarch64", "triplet": "aarch64--netbsd", "abi": "netbsd-11", "runtime": "libc++"},
  "sysroot": "/work/aarch64/sysroot",
  "prefix": "/usr/pkg",
  "pkgdb": "/usr/pkg/pkgdb",
  "os_version": "11.0"
}
```

These identity values illustrate configuration, not an available target release.
pkg_add receives `-P SYSROOT -I` and the explicit foreign platform. Its package
database lives inside that root; scripts, packing-list commands and replacement
deinstallation scripts are not run on the host. The client does not unpack
packages itself. Paths and links are inspected before installation, including
existing paths; escaping payload links are refused. An absolute symlink is
accepted only when its target stays inside the package's declared prefix
(pkgsrc Qt6 modules link `lib/pkgconfig/*.pc` into `qt6/`). The target reads
it with its own root; the host does not resolve it. Prefix-independent
packages must not contain one. Installed files are ordinary package files,
never mutable hardlinks into the archive cache.
This installs package payloads into an existing target environment; base headers,
CRT/libc and producer sysroot bundles retain their existing SDK/OS ownership.

### Packages on a running EmberBSD device

Newly enrolled devices use the native `ember-update` command for package installation and updates.
This section describes native package operations for systems managed by the SDK.
[Native package commands](https://github.com/oxtech-ember/EmberBSD/blob/main/usr.sbin/ember-update/README.md#store-catalog-and-application-installation)

The same signed target repository can install into a live matching system with
`"install_mode": "native"`, no `sysroot`, and the actual native `prefix`/`pkgdb`.
For example, a NetBSD 11.0 amd64 device using the published libc++ package graph:

```json
"netbsd-amd64": {
  "target": {"arch": "x86_64", "triplet": "x86_64--netbsd", "abi": "netbsd-11", "runtime": "libc++"},
  "install_mode": "native",
  "prefix": "/usr/pkg",
  "pkgdb": "/usr/pkg/pkgdb",
  "os_version": "11.0"
}
```

The target identity still must match the signed catalog exactly. Before accessing
its database, native mode checks the running CPU, triplet and major ABI.
NetBSD CPU detection uses `uname -p`, so an `evbarm` machine running AArch64
is checked as `aarch64`; a 32-bit ARM system is not accepted as AArch64.
pkg_tools `os_version` is the package ABI, so `11.0` matches a NetBSD 11.1 kernel.
A different major release is refused. It does not change the package graph into host `@native` roots: use
`install --package www/blanc`, for example. Normal `pkg_add` executes installation
and deinstallation hooks; it receives no alternate root, foreign platform, or
no-script flag. For a root installation into this matching live target, the client
enables package user/group creation so services declared by packages built with
unprivileged pkgsrc can add their accounts. Host-prefix and sysroot installs do not
enable account creation. Hooks can use the device's base OS utilities. Crypto and pkg_tools
remain explicitly selected executable paths from `host_prefix`; binary operation
needs no compiler. On devices with base pkg_tools under `/usr/sbin`, `/usr` can be
selected after the normal tool containment/architecture checks.

Live mode refuses an SDK sysroot and source-build fallback. Build missing packages
on the developer host through Ports and publish them before device installation.
The default target mode remains `sysroot`, with its non-root destination and
non-executing behavior; `install_mode` is not a platform or runtime override.

### Host replacement stage

For an isolated host package replacement, select `"install_mode": "native-stage"`
with the host identity, the final logical `prefix` and `pkgdb`, and an absolute
`stage_root` other than `/`. This mode is for host packages only; it does not
accept a target identity. The logical prefix and package database retain their
final names, while their physical files live below `stage_root`. Text and package
metadata relocation use the logical prefix, not the physical staging path.
The stage root must contain all resolved payload and database paths. The
physical stage prefix and database must not overlap the resolved live prefix or
database in either direction; unsafe paths or links are refused. The normal
signature verification remains required.

The client installs with `pkg_add -P STAGE_ROOT -I` and removes conflicts with
`pkg_delete -P STAGE_ROOT -D`. This suppresses install/deinstall scripts and
packing-list exec/unexec commands; it does not execute package hooks or generate
bytecode. Pending hooks and bytecode are not automatically run or recovered;
metadata-only automatic-state intents may be recovered. Inspect and repair an
interrupted stage explicitly before retrying. Staging does not activate the
packages, copy them into the live prefix, or establish target acceptance.
This install mode accepts signed binaries. If one is missing, build and sign
it with the explicit Ports stage configuration first; the SDK client refuses
source fallback before mutation because its live-prefix producer cannot
establish stage isolation.

### Packages in a target LLVM sysroot

An SDK-built or imported LLVM sysroot records the files and symlink targets
used by its application compiler. Before publishing a new base or installing
packages, the client compares target package writes in that runtime with the
record. An update must preserve each recorded path owned by the package it
replaces. Additional regular Clang resource headers are supported. A conflict
identifies the package and runtime path before installation. Existing directory
links are resolved in the target tree. If one selected package creates or changes
a link and a later package writes beneath it, install the link owner separately
so that the client can check the resulting directory. The client also checks the
actual destinations immediately before each package operation.

To obtain compatible archives, package the selected full LLVM stage or
completed application sysroot through the
[Ports target runtime recipes](https://github.com/oxtech-ember/EmberBSD-Ports/blob/main/pkgsrc/lang/compiler-rt/RUNTIME-PACKAGES.md).
To select a new runtime, compose and import its matching base at a new
destination. See [sysroot composition](sysroot-transfer.md).

## Cache and interruption

Archives are stored once as `SHA256.tgz`, with partial downloads as `SHA256.part`.
The client fetches up to four distinct archives concurrently and shares each
SHA256 download across the selection. It checks every package for its selected
repository and checks the base sysroot before the first installation. Installation
then follows the dependency order. A fetch failure stops scheduling new archives.
Active transfers finish under the cache lock.
Sizes and SHA256 come from the signed release; pkg_admin also authenticates each
package. If an archive GET returns HTTP 403 or 404, the client reads signed metadata again.
It replans once only if the verified release digest changed. With the same
release, it reports the original HTTP error. Invalid signatures and corrupt
archives stop the installation. Source compilation uses the Ports reuse key.

The default cache budget is 512 MiB. The active selection may temporarily exceed
it; older archives are removed first and the budget is restored after success.
`CACHE/metadata/<sha256>` keeps the signed release envelope and package indexes
of the last seen release. The client fetches indexes only for configured
repositories. With these entries cached and current, a normal install reads
only the channel pointer from the network before it plans the selection.
The client checks the size and SHA256 of each entry against its signed reference.
`cache-clean` removes cached
archives/partials and that metadata only, preserving installed files,
pkgdb, incremental build objects and remembered roots. Writer locks fail quickly
instead of waiting indefinitely; after a crash, remove a named lock only after
confirming its owner stopped. Re-running a partially completed install reads
pkgdb and continues the missing packages. Qualified native package hooks are
deferred until all selected package payloads have been installed and relocated;
this lets one package's configuration use tools delivered by another selected
package. If a hook fails, its package remains registered and pending. The next
selection reads pkgdb without rerunning hooks, installs any missing packages,
then retries pending configuration. pkg_add does not provide an atomic
multi-package rollback, and the client does not claim one.
Re-running `install` selects the current versions of the requested components
and their dependencies. Exact installed versions are reused. Compatible
replacements use `pkg_add -U`, preserving the package database and reverse
dependencies. A split or renamed package declares `CONFLICTS` with the old
package that owned its files. `pkg_add` forgives a conflict only with the
version it replaces. The plan reads those patterns from the signed
`pkg_summary.gz` and matches them against installed packages. A match must
have a newer successor of its PKGBASE in the same current. That successor
joins the selection and the plan records the removal. Libraries that moved to
the conflicting package count as preserved for the successor's dependents.
`install` runs `pkg_delete -f` on the old package right before the
conflicting `pkg_add` and `pkg_admin rebuild-tree` after the batch. Without
a newer successor the plan stops before any download.
New transitive dependencies are marked automatic; new requested
roots are manual. Replacements preserve `automatic=yes`, `automatic=no`, or the
absence of that field, even for explicitly requested updates. The client records
an intent beside the package database before `pkg_add` and removes it only after
`pkg_admin` restores the field. A retry completes pending intents for installed
packages under the same database lock before further replacements. Before the first package changes, the client checks the installed
state under its database lock and checks every replacement against installed
consumers using pkg_tools dependency patterns. A library replacement must retain
its old providers while installed consumers exist; `REQUIRES` alone does not
describe all dynamically loaded libraries. Native provider paths are compared
relative to their package prefixes. A versioned regular ELF64 little-endian
implementation may replace a physical versioned filename when the actual old
and new payload bindings retain the same SONAME and ELF class, byte order,
machine, type, OS ABI, ABI version and flags. The retained SONAME must resolve
to the corresponding implementation. This proves neither complete C ABI nor
symbol or behavioral compatibility. A native thin Mach-O dylib can likewise
replace a versioned implementation behind the same owned stable install ID:
the alias must resolve to the declared implementation, and CPU, subtype,
file type, platform, minimum OS and compatibility version must match. The new
current version must not decrease; this is a conservative package policy, not
a claim about dyld compatibility rules. This check does not prove symbols or
behavior. Unqualified plugins and opaque, unsafe or malformed entries retain
the strict provider-path requirement.

The signed catalog pins exact package artifacts, while installed package
dependencies may allow a newer revision than the artifact selected by that
catalog. For a transitive dependency, the client reuses the newer installed
package when every selected direct consumer's authenticated `@pkgdep` pattern
accepts it and its installed providers satisfy the same provider retention or
proven ELF implementation substitution rule against the selected artifact. When
every direct consumer is already installed, it is also enough that none of their
ELF or Mach-O files loads a provider that only the catalog artifact has.
Explicitly requested roots are not elided. If metadata
is missing, ambiguous, or incompatible, the normal replacement checks still
apply; the client does not infer ABI compatibility from version numbers alone.

This supports in-place component and package revision updates. A replacement
may remove a library provider when the payloads prove a versioned implementation
of a retained loader identity, or when no ELF or Mach-O file of any installed
consumer loads a library with the removed name. A relocatable Mach-O object
(`MH_OBJECT`, such as `python.o` in python315) counts as readable only when all
its load commands are known and none records a library for the linker; it loads
only the libraries named by its dylib load commands. Static archives (`.a`) are
not inspected. A consumer without a readable image, with a missing listed file or
with an unsupported image keeps the refusal;
dlopen users are not seen, as for `REQUIRES`.
An installed consumer can pin the old dependency exactly, as
`lz4-1.10.0{,nb*}`. The client replaces the dependency together with that
consumer when the same selection replaces the consumer later and the replacement
accepts the new dependency: the dependency is installed with `pkg_add -D`, and
the consumer follows it. The provider rule keeps the old consumer usable
between the two `pkg_add` calls; only its recorded dependency is unsatisfied.
If a later package fails, the error names the incomplete coordinated update,
and the same install completes it. Other transitions which remove providers or
replace an installed consumer before its dependency can change are refused;
they require a compatible package selection. Use an explicit target update
for a sysroot replacement. Update tools after active builds stop. A build that uses a prefix reads it: the supervised Ports
stage and `profile-build` with the host prefix. A writer of the prefix, an SDK
install or a Ports `pkg_add`, waits for other writers. It stops before it
changes a file when another build reads the prefix (`prefix-lock.py` exits
with 75). The installs of the reading build itself continue. The locks are
`<pkgdb>.writer` and the files in `<pkgdb>.readers`
([prefix locks](../src/emberbsd_sdk/prefix_lock.py)). A configured Ports
source build and binary installation share the existing build lock. Existing
Ports source builds retain their owner-defined replacement rules.
Checking only the final dependency graph is not sufficient: each step must
leave the installed consumers usable. When an exactly pinned consumer is not
replaced in the same selection, or its replacement still rejects the new
dependency, preserve the accepted prefix and prepare the changed stack alongside
it through the owning producer.

## Client artifact and validation boundary

```sh
python3 scripts/package-client.py --output /work/ember-sdk.pyz
python3 /work/ember-sdk.pyz --config /work/client.json install --set host-fetch
```

The zipapp contains the SDK Python modules, license and public signing root.
It needs no SDK/Ports checkout for binary operations and contains no compiler,
sysroot, tests or private keys. It requires the selected Python/native runtime;
its archive size is **not** the size of a self-contained initial SDK.
A [self-contained initial runtime](bootstrap-client.md) supplies these tools
on Darwin arm64. pkg_add prefix relocation alone does not rewrite binary load
paths or producer paths in scripts. Only host packages explicitly qualified by
the publisher's signed prefix-independent contract may use another prefix;
unqualified packages still require the archive's declared destination.
The sysroot delivery and compiler-binding contracts do not establish availability
of a compiler/sysroot pair on current. Clean-host C/aarch64 execution remains
separate distribution acceptance work until a published pair passes that check.

The current self-contained archive is authenticated by the release referenced
by [`current.p7m`](https://emberbsd-pkg.oxteam.me/current.p7m). The self-contained
bootstrap covers Darwin arm64/macOS 27. The separate
`bootstrap-netbsd-aarch64-client` zipapp uses an installed Python 3.15 and
native pkg_tools. On an EmberBSD 11 aarch64 VM it reads 14 installed runtime
packages and plans the Python closure without downloads. The native signed
package lifecycle regression also passes installation hooks and replacement.
This checks package operations, not a compiler, graphical session or device
hardware.

Checks cover shared dependencies, repeat installation, missing binaries versus
broken downloads, resumed transfers, insufficient disk, wrong platforms,
escaping archive links and target scripts. A native installation test uses real
pkg_tools and signed fixture archives. These contracts do not themselves prove
a complete portable compiler or application execution on EmberBSD. The source-free zipapp
also reads the live public current and reuses installed fetch/OpenSSL on the
developer host without downloading or rebuilding them.
`tests/test_package_state.py` covers actual-pkgdb update selection, independent
repositories, removed packages, catalog additions, offline versions and CLI
dispatch. These fixture checks do not establish live update acceptance.
