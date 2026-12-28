# Install and inspect target packages

## Target packages

With a Darwin bootstrap, use `--target` to select the signed target catalog.
The client matches the architecture, triplet and package ABI in the signed
release. It keeps the native tools in the host prefix. For example, to add
the optional home automation set to the AArch64 sysroot, run

```sh
ember-sdk show --target aarch64 --set smart-home
ember-sdk plan --target aarch64 --set smart-home
ember-sdk install --target aarch64 --set smart-home
```

An empty selection installs nothing. See the
[set definition and guest check](https://github.com/oxtech-ember/EmberBSD-Ports/tree/main/probes/smart-home).
Without `--target`, the default bootstrap only selects the host repository.

Use `--config` to select a separate sysroot or to resolve an ambiguous
catalog. The client keeps the repositories from that configuration.
If the configuration already selects a prepared target sysroot, omit
`--target` to install packages without requesting another base.

A target repository has a `target`, an absolute `sysroot` and a pkg_tools
`os_version`. Use the repository name from the signed release.

```json
"netbsd-aarch64": {
  "target": {"arch": "aarch64", "triplet": "aarch64--netbsd", "abi": "netbsd-11", "runtime": "libc++"},
  "sysroot": "/work/aarch64/sysroot",
  "prefix": "/usr/pkg",
  "pkgdb": "/usr/pkg/pkgdb",
  "os_version": "11.0"
}
```

The package ABI uses `11.0` for pkg_tools. The supported base is EmberBSD 11.2.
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
The pkg_tools `os_version` stays at `11.0` for the `netbsd-11` package ABI.
New native packages require EmberBSD 11.2. On an older system, use
`fetch-os-update` to download the update. Install and activate it with the
OS update tools before you install packages. Use target roots such as
`install --package www/blanc`. Normal `pkg_add` executes installation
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
