# Build applications with the SDK

## Application compiler and sysroot

For a project with `ember-app.json`, use [app deps](applications.md#first-build).
For a standalone compiler, plan the selection first.
If the channel supplies the compiler set and a matching sysroot, install them as follows.

```sh
ember-sdk plan --set sdk-c --target aarch64
ember-sdk install --set sdk-c --target aarch64
aarch64--netbsd-cc hello.c -o hello
```

`--target` adds one signed `sysroot` artifact to the selection.
For `plan` and `install`, it also limits target packages to this architecture.
The default bootstrap also selects the [matching package catalog](sdk-client-target-packages.md#target-packages).
Native tools stay in the shared host prefix. Without `--target`, package
selection includes all configured target repositories.
The client uses the
matching target repository's configured `sysroot`, or `HOST_PREFIX/sysroots/TARGET`
when only a native repository is configured. An explicit target repository selects
its exact ABI and runtime. If the channel has several sysroots for the same target
and you did not configure one, the client selects the only sysroot with a matching
signed package index. If the choice remains ambiguous, configure the target
repository. An update cannot change the installed ABI. The native compiler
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
