# Initial SDK tools on Linux

Use an existing compatible native prefix when one is available. Use
`/opt/emberbsd` for a new standard prefix. Ask an administrator to reserve an
empty directory for the SDK owner. Build as that owner. Keep source checkouts,
the temporary compiler seed and `EMBERBSD_CACHE_ROOT` outside the prefix.

The [SDK controller](../scripts/linux-bootstrap.py) checks the host, CPython
modules and selected tools. It prepares the shared pkgsrc export, then starts
the pinned pkgsrc bootstrap with explicit compiler and configuration inputs.
It does not build the native package set. The common Ports recipes own those
packages and their version pins.

## Prepare and run the initial bootstrap

Read the Ports [initial Linux bootstrap](https://github.com/oxtech-ember/EmberBSD-Ports/blob/main/profiles/common-build-tools/cross/native-toolset.md#initial-linux-bootstrap)
and [gettext composition](https://github.com/oxtech-ember/EmberBSD-Ports/blob/main/profiles/common-build-tools/gettext-bootstrap.md).
The Ports guide defines seed selection, pkgsrc configuration, package
composition and the transition to the native prefix. Use authenticated
distribution packages or verified upstream sources for the temporary Clang
seed and host ABI development files. Record the SDK and Ports commits. Initialize
Ports' pinned `upstream/pkgsrc` submodule before the controller runs.

Build CPython 3.15 from its official source if the host has no compatible
interpreter. LLVM's xz source archive needs Python's `lzma` module; installing
the `xz` executable does not provide that module. Install the matching
development libraries before building Python. The [environment description](../cloud-init.json)
lists common and producer-specific modules.

Create two configuration fragments. The bootstrap fragment selects the seed
readelf tool, and the installed package fragment includes the exported
`EMBERBSD-DEFAULTS-MK.CONF` and pkgsrc bootstrap settings. Keep these inputs
separate from the later SDK-generated native-tool include.

First print the exact commands. Use one shared stage root for all Ports tasks
on this host:

```sh
/absolute/python/bin/python3.15 -B scripts/linux-bootstrap.py \
  --sdk-source /absolute/EmberBSD-SDK \
  --ports-source /absolute/EmberBSD-Ports \
  --python /absolute/python/bin/python3.15 \
  --git /absolute/bin/git --patch /absolute/bin/patch \
  --seed-prefix /absolute/llvm-seed \
  --clang /absolute/llvm-seed/bin/clang \
  --clangxx /absolute/llvm-seed/bin/clang++ \
  --readelf /absolute/llvm-seed/bin/llvm-readelf \
  --export-stages /absolute/stages/pkgsrc \
  --prefix /opt/emberbsd --workdir /absolute/common-build/native/bootstrap \
  --pkgdbdir /opt/emberbsd/pkgdb \
  --bootstrap-fragment /absolute/bootstrap-tools.mk \
  --mk-fragment /absolute/initial-make.conf --plan
```

Review the plan, then repeat the command without `--plan`. The controller
requires Linux, CPython 3.15 with `ctypes`, `ssl`, `zlib`, `lzma` and `bz2`,
absolute executable paths, and paths without whitespace. The selected Clang,
Clang++ and readelf must belong to the declared seed. The destination prefix
must be absent or empty. The controller checks the bootstrap fragment for the
exact `TOOLS_PATH.readelf` assignment before running pkgsrc.

The command prepares or reuses an immutable pkgsrc export keyed by committed
inputs and the pinned upstream gitlink. It then invokes that export's
`bootstrap/bootstrap` with the compiler seed, prefix, work directory, package
database and both configuration fragments. Source export and command routing
checks do not qualify a complete native toolset.

## Complete the native toolset

Continue with the Ports procedure. Select archive tools, linker, assembler and
readelf explicitly for nested builds. Set `PKG_AR`, `PKG_RANLIB`, `PKG_NM`,
`PKG_STRIP`, `PKG_LD` and `PKG_AS`, their ordinary make aliases, and matching
`TOOLS_PLATFORM` variables. Select the seed's LLVM archive tools and host
assembler and linker. `AR` alone does not set `TOOLS_PLATFORM.ar`.

Build native Clang and LLVM from common Ports recipes in the same prefix. Build
the host backend and every target backend required by the task. Install the
prefix's `mksh` before CMake. Set it as `SH`, `CONFIG_SHELL` and
`TOOLS_PLATFORM.sh`. Check the generated Unix Makefile's `SHELL`. Rebuild
CMake if it selected the host `/bin/sh`.

Follow the documented gettext sequence: plain tools, then GLib/libcroco, then
the full style variant. Keep object directories separate. After CMake becomes
available, replace the transitional `EMBERBSD_NATIVE_BOOTSTRAP` lz4 package
with its ordinary full package. This lifecycle requires the Ports procedure's
checks before consumers need CMake metadata.

For an initial `net/libfetch` and `net/fetch` build, set
`PKG_OPTIONS.libfetch+=openssl` and install the Mozilla CA packages. The normal
native profile uses these packages. Complete the task's native roles from
common Ports recipes, including fetch and its OpenSSL CA package. Generate the
SDK native-tool include with Python from the prefix and configure the normal
Ports native profile. Ordinary builds then use the selected prefix.

Native build runners discard ambient proxy settings. Fetch needed archives
through the declared network route before a closed build. Keep checksum checks
enabled and retain the shared distfile cache. An OS build that needs
`EMBER_GETTEXT_SOURCE` can also need native `sysutils/checkperms` and the
common Libtool source archive. Use `--distdir` on the cross-libtool producer or
OS release CLI to reuse verified cached archives. After a failed OS run, use a
new empty destination and retain compatible object, tool and runtime trees.

Retain verified source archives, installed packages and compatible build
objects. Label an incomplete prefix as partial until the native toolset checks
succeed. Use the SDK [client configuration](sdk-client.md#use-the-client) to
inspect the authenticated catalog and task plan. Native packages must match the
Linux host CPU, libc and runtime. A NetBSD target repository cannot provide
Linux executables. Catalog contents change; inspect the actual plan.

```sh
/absolute/host-pkg-llvm/bin/python3.15 /absolute/EmberBSD-SDK/scripts/packages.py \
  --config /absolute/client.json list
/absolute/host-pkg-llvm/bin/python3.15 /absolute/EmberBSD-SDK/scripts/packages.py \
  --config /absolute/client.json plan --set kernel-tools
```

Set the documented source inputs for missing packages. Reuse the native prefix
and package cache across targets. A kernel needs no application sysroot.
Applications also need a target/ABI sysroot and runtime. The Darwin arm64
first-install shell script does not provide the Linux seed. Network, signature
and integrity failures remain errors. A successful pkgsrc bootstrap alone does
not prove a complete compiler, OS build, booted kernel or hardware acceptance.
