# Binary package catalogs

`scripts/binary-catalog.py` composes signed package repositories and lists or
plans their components. The producer uses the existing Ports graph; the reader
needs only the signed release, small catalogs and OpenSSL. It never runs bmake,
compiles a missing binary or installs a package.

The [release format](signed-releases.md) remains the trust and artifact format.
One release can include native and target repositories. One native tool archive
serves all targets on that host. Each repository has exactly one host or target
identity, including the declared ABI/runtime.
Sealing, offline verification and sparse publication validate each catalog against
the complete release inventory, including exact repository platform identities.
Correcting metadata does not require rebuilding unchanged package payloads.

## Produce a catalog

Build selected packages with their common Ports recipes. Reuse existing
runtime/development partitions and shared stages, such as `lang/llvm` and
`lang/llvm-devel`; composition does not compile or split files again.

Export a graph using Ports `scripts/export-build-graph.py`. Its
`--dependency-phase runtime` mode visits only installed dependencies without
querying build tools or tests. Existing `all` or `build` graphs also work:
composition projects their runtime edges. Version patterns remain the
responsibility of pkgsrc and `pkg_admin pmatch`.

Pass the source commits for the release and its graph, and an explicit package-file map:

```json
{
  "schema": "emberbsd.package-build.v1",
  "release_id": "preview-1",
  "created_at": 1793700000,
  "sources": {
    "os": "<full OS commit>",
    "ports": "<full Ports commit>",
    "sdk": "<full SDK commit>"
  },
  "repositories": [{
    "id": "darwin-arm64",
    "host": {"os": "Darwin", "arch": "arm64", "abi": "macos-27.0", "runtime": "libSystem"},
    "target": null,
    "graph": "/work/native-runtime-graph.json",
    "sets": ["host-fetch"],
    "packages": {
      "host:net/fetch": "/work/packages/fetch-1.9nb4.tgz",
      "host:security/openssl": "/work/packages/openssl-4.1.0nb1.tgz"
    }
  }]
}
```

Package sets use versionless roots. The graph supplies the versions.
The producer and the SDK client accept a `+CONTENTS` packing list of up to
16 MiB per archive. This limit also applies to installed lists during updates.
Graph `provenance.revision` must match `sources.ports`. These `sources` identify
the release inputs and graph, not the compile commit of each package. Compatible
previously built artifacts can be reused; the release-level fields do not prove
that every included binary was compiled from those commits. Use absolute local paths
and graph node IDs, including any context suffix. Sets come directly from the
Ports checkout's `profiles/package-sets/*.txt`. Repositories may also specify an optional
`"roots": ["devel/bmake@native"]` array to publish individual versionless
PKGPATHs. Roots union with selected sets and use the same runtime closure;
`"sets": []` is valid when roots are supplied. This does not add or change
named sets in the published catalog. A repository selects roots of
its own role: `@native` for host tools, unsuffixed roots for targets. Unknown
sets and missing or ambiguous roots fail. Unselected archive-map entries are
not read or copied.

### Check the NetBSD 11 package ABI

For each `netbsd-11` target or NetBSD host repository, add this field to its
producer entry in `repositories`. Use one local EmberBSD 11.2 base tree for
that CPU. The `netbsd-11` tag identifies the ABI family. The only supported
release for new packages is 11.2.

```json
{
  "abi_roots": {
    "11.2": "/work/reference/aarch64/11.2"
  }
}
```

Use a verified EmberBSD base set or a prepared SDK sysroot.
Keep the original `lib`, `usr/lib` and their link targets. Reuse the same
read-only tree across releases. Keep this input outside the publication
work directory. The publisher checks the ELF machine and the NetBSD version
note in `libc.so.12`. The path stays out of the signed catalog.

Composition and resumed publication check new packages before upload.
Data-only packages without system requirements and unchanged catalog entries
need no reference tree. The publisher reads system libraries on demand and
shares the results across the repository. It checks these inputs.

- System `REQUIRES` paths under `/lib` and `/usr/lib` must resolve in the
  reference tree under the SDK's target library rules.
- Each system `DT_NEEDED` library and its dependencies must be present.
  A plugin can omit package libraries from `REQUIRES`. For these libraries,
  the publisher checks exact names in the runtime graph of the consumer.
  A library from an unrelated root cannot satisfy the check.
  The publisher reads dynamic symbols and version requirements from ELF
  load segments. An unchanged SONAME alone is insufficient. For example,
  `libc.so.12` only provides `free_sized` from 11.2.
- Modules loaded with `dlopen` can bind to the process's `libc` without
  a direct dependency. The publisher checks these imports too.
  Undefined weak imports can remain unresolved. For plugins and mixed
  package and system dependencies, the check covers versioned system
  imports. It cannot attribute unversioned imports to a specific provider.

Both target packages and NetBSD host packages with an exact prefix need a
provider in their runtime graph for each required file under the prefix.
For a host library in the prefix, a system link can also supply the file.
The link must resolve to that file in the 11.2 base tree.
If a check fails, rebuild the package against the 11.2 sysroot and retry.
Also run the consumer on EmberBSD 11.2 with `LD_BIND_NOW=1`.
Static inspection cannot check names computed at run time for `dlsym` or kernel behavior.

### Publish an LLVM sysroot and its packages together

For each target, export the completed [sysroot transfer](sysroot-transfer.md).
Build the runtime packages from that same sysroot. Add the transfer to the
target repository in the package build file:

```json
"sysroot": {
  "directory": "/work/transfers/amd64",
  "manifest_sha256": "<SHA-256 from export-sysroot.py>"
}
```

Include archives for `lang/libunwind`, `lang/libcxxabi`, `lang/libcxx`
and their three `-devel` roots. For an unchanged package, pass the exact
signed archive from the current release. The publisher verifies its size
and digest and reuses it without signing or uploading it again.
Select the same OS and Ports commits as the
transfer. Put all affected repositories in one [publication](s3-publish.md)
with one expected current pointer. Use a completed batch without `--follow`.

Composition replaces only the existing sysroot for the exact target ABI.
It checks the packed transfer and compares the signed packages with its
runtime using the client installation rules. A missing package, a different
LLVM version or a conflicting file stops the release before publication.
To install the result, test a fresh prefix and an update for each target.

<a id="exact-prefix-host-packages"></a>
### Exact-prefix host packages

A NetBSD ELF package keeps its install prefix in RUNPATH, scripts and
generated files, so no marker can make it relocatable. A NetBSD host
repository (`host.os` is `NetBSD`) can instead state the one prefix its
packages are built for:

```json
{
  "id": "netbsd-amd64-host",
  "host": {"os": "NetBSD", "arch": "amd64", "abi": "netbsd-11", "runtime": "libc++"},
  "target": null,
  "exact_prefix": "/usr/pkg",
  "graph": "/work/native-runtime-graph.json",
  "sets": [],
  "roots": ["devel/cmake@native"],
  "packages": {"host:devel/cmake": "/work/packages-native/All/cmake-4.2.0.tgz"}
}
```

With `exact_prefix`, the publisher replaces the relocation requirement by
these checks. A package that fails one of them is not signed:

- The packing list has at least one `@cwd` line. Each one is exactly
  `@cwd PREFIX` with one space. The publisher splits the list at newlines
  only, as `pkg_install` does. A tab, a trailing space, a second prefix or a
  Unicode line separator in a `@cwd` line is an error.
- `+BUILD_INFO` is present once. It has one `LOCALBASE` equal to the prefix
  and one `OS_VERSION` whose label `netbsd-<major>` equals `host.abi`. A
  missing, repeated or different line is an error.
- The packing list has no relocation or deferred-hook declaration.
- The first 64 bytes of each regular file are read. An ELF header must have
  the host CPU, the host class (64 bit for `amd64`), little-endian byte order
  and OS/ABI 0 (SYSV) or 2 (NetBSD); NetBSD amd64 binaries use both values.
  Linkers set OS/ABI 3 (GNU) for GNU section and symbol kinds, also on NetBSD.
  The publisher reads such a file whole. It must have the NetBSD identification
  note in a `PT_NOTE` segment, and an interpreter, if it names one, must be the
  NetBSD `ld.elf_so`.
  Mach-O and PE headers are rejected. Static archives and files of other
  formats are not opened further, so an object inside `lib*.a` is not
  checked.
- A relocatable object (ELF `ET_REL` or Mach-O `MH_OBJECT`) with a `.o` or
  `.syso` name is not checked. It is linker input, like a member of a static
  archive. Other names are checked, so a kernel module needs the host CPU.
- A file in a `testdata` directory below a `src` directory is not checked. The
  Go package keeps programs for other systems there as test data.
- A PE file with an `.exe` name is not checked. The host cannot load it. Python
  installer packages carry such Windows launcher templates. A PE file with
  another name is refused.
- A symbolic or hard link to a file that was not checked is refused.
- The usual producer path scan still runs. `--forbid-prefix` cannot name the
  exact prefix or one of its parents.

The publisher writes `EMBERBSD_EXACT_PREFIX=PREFIX` to the signed
`pkg_summary` for each new package. An archive cannot supply this field.
It also writes `"exact_prefix": "PREFIX"` into `catalog.json`. This key
makes a client that does not know it refuse the catalog, because the strict
catalog parser rejects unknown keys. Later publications must keep the same
value: the prefix of a published repository cannot change or be dropped.

A client that knows the key checks three things before it plans an
installation. The configured repository `prefix` must equal the catalog
prefix. Every `pkg_summary` record of the repository must carry the same
`EMBERBSD_EXACT_PREFIX`. A catalog without the key must not have records that
carry the field. On NetBSD the configured `host.abi` must also equal the
label of the running OS. Other repositories are not checked against the
running OS, so a NetBSD host repository without `exact_prefix` can keep any
label.

The installer needs no marker. Without a relocation declaration it already
requires `@cwd` to equal the configured `prefix`, and it refuses the archive
before `pkg_add` otherwise. It reads `@cwd` as `pkg_install` does: the
command ends at any C whitespace and the list ends lines at newlines only.

Installation hooks (`+INSTALL`, `+DEINSTALL`, `@exec`, `@unexec`) are allowed
in an exact-prefix package. Many ELF packages need them to create users,
directories or configuration. The publisher lists them on standard error as
`warning: PKGNAME runs installation hooks: ...` and does not refuse them.
`pkg_add` runs hooks as the installing user, often root. Trust therefore
rests on the release signature. The publisher is accountable for the hook
text and must read the warning list before it publishes. The hook runs only in the prefix the
package was built for. Prefix-independent packages keep their stricter rule:
hooks need the deferred-hook declaration. `exact_prefix` does not apply to
target repositories or other host systems.

The host label follows the rule for a native target: `netbsd-<major>`, also
on trunk.
The configured `host` must equal the signed one. The repository `id` must not
be the target repository `id` for the same CPU, for example `netbsd-amd64`.
Use `netbsd-amd64-host`. The
[Ports guide](https://github.com/oxtech-ember/EmberBSD-Ports/blob/main/docs/netbsd-host-repository.md)
gives the build and publication order.

For targets, set `host` to null and provide `target` with `arch`, `triplet`,
`abi` and `runtime`. Graph architecture/triplet and the archives' native pkgsrc
`OPSYS=NetBSD` and `MACHINE_ARCH` must agree. Architecture aliases
`amd64`/`x86_64` and `arm64`/`aarch64` are recognized; ABI/runtime stay exact.

```sh
python3 scripts/binary-catalog.py --host-prefix /work/host-pkg-llvm compose \
  package-build.json --ports-root /work/EmberBSD-Ports \
  --signer-directory /private/release-signer \
  --trust-root trust/emberbsd-release-root.pem --output /work/releases/preview-1
```

The producer selects OpenSSL, pkg_info and pkg_admin from that prefix.
Public packages omit the producer's `CONFIGURE_ENV`, `CONFIGURE_ARGS` and
`CMAKE_CONFIGURE_ARGS` from `+BUILD_INFO`. Record selected features in `PKG_OPTIONS`.
If `BUILD_HOST` is present, record the host OS and machine type, such as
`Darwin arm64`. The catalog checks these fields before it signs new packages.

The release tool checks member names, links, metadata and uncompressed file
bytes in one archive pass. It uses the SDK relocation scanner for signed
and unsigned packages. Publication checks the selected host SDK, Ports
checkout and publication directory. It also checks the account home when
it contains a producer input. The target prefix `/usr/pkg` stays valid by
default. Pass `--forbid-prefix /work/producer` for each additional build
directory. Include the original paths when you sign packages from another
machine. Explicit exclusions also apply to `/usr/pkg`.

1. Projects runtime closures; build, tool and test edges stay out.
2. Checks path/version/platform, licenses, sizes and archive DEPENDS against
   the resolved runtime providers using pkg_tools.
3. Signs unsigned packages with the existing X.509 mechanism. Existing signed
   inputs are authenticated and inspected, then copied without re-signing.
4. Runs standard `pkg_info -X` on the **signed** archives and writes
   `pkg_summary.gz`; FILE_SIZE describes the distributed bytes.
5. Writes the component catalog, seals the release with package/index hashes
   and atomically publishes the complete output directory.

Existing output is never overwritten. Failure removes only the operation's
staging directory, preserving source packages, objects and caches. Only selected
archives get signed copies; no whole SDK or unpacked tree is copied. Shared
directory publication currently supports Darwin and Linux.

For an unchanged package, pass its existing signed archive in `packages`.
This preserves exact bytes and avoids uploading it again to `current`; signing
the same source again can change the signature container. A rebuilt or changed
package needs the appropriate version/revision before replacing its predecessor.
Both unsigned TARs and signed BSD-ar containers undergo the same payload checks.

For a sparse update, pass `--current /work/current-snapshot`, obtained with
`s3-release.py fetch`. Composition preserves all current artifacts and merges
the selected roots and sets. Selected roots and supplied archives must match
resolved source versions. An unselected dependency without a supplied archive
can keep its version and runtime edges from authenticated current metadata.
This does not select a second version or change the repository platform.
New archives must accept the retained provider through their actual `DEPENDS`
patterns and required runtime files; incompatible or missing providers fail.
Source-only descendants of a retained package are not required unless independently
selected. A source profile cannot replace an unchanged binary's signed edges.
New archives still need
their resolved runtime providers. Changed roots retain their artifact
IDs. Package version patterns are checked for changed archives and their direct
consumers. Target library paths are also checked for transitive consumers. Repository
platform identity cannot change. Package downgrades are refused.
The resulting directory contains new packages and all small indexes, without
copies of the old payloads; publish it with the existing sparse-release options.
The [optional maintainer command](s3-distribution.md#optional-maintainer-command-publish-built-additions)
automates this sequence and skips local duplicates of already published versions.

A missing or empty LICENSE is represented in the signed release as SPDX
[`NOASSERTION`](https://spdx.github.io/spdx-spec/v2.3/package-information/#713-concluded-license-field): no license terms are asserted. This identifier does not grant
redistribution rights. Declared nonempty LICENSE values are preserved. Duplicate
or malformed metadata, nonempty NO_BIN_ON_FTP/RESTRICTED and payload size
exceeding SIZE_PKG are rejected. For target packages, each `/usr/pkg/` REQUIRES path must be present in
PROVIDES of the package itself or its reachable runtime dependency closure.
PROVIDES carries no SONAME, so the path must match exactly.
For system libraries, see [the NetBSD 11 ABI check](#check-the-netbsd-11-package-abi).
Declared redistribution checks do not replace
license review. Target payloads are inspected without extraction: direct little-endian
ELF headers must match the CPU. The inspector rejects ordinary Mach-O and PE host files.
QEMU and device drivers can supply ELF firmware for a different CPU.
For each package path and version, the inspector accepts only the regular
firmware files listed in [the firmware table](../src/emberbsd_sdk/binary_release.py).
The path, mode (0644), size and SHA-256 digest must match. Verify the firmware
against the distfiles in the Ports recipe before you add an entry.
A PKGREVISION (`nbN`) keeps the entry of its version.
The inspector still checks the host paths in the firmware and the target CPU
of each emulator executable.
Native package composition requires exactly one qualified prefix-independent or
text relocation declaration in the packing list. This declaration does not
prove that binaries work after relocation; producers still run relocation-time
runtime checks. Target packages are unaffected.
A NetBSD host repository can use [`exact_prefix`](#exact-prefix-host-packages)
instead.
Nested static archives, universal Mach-O, linkage and runtime behavior
remain package-producer checks, not catalog guarantees. An exact-prefix
package also gets an ELF OS/ABI check.


## Recover selections after a package withdrawal

Use `recover-selections` after you publish clean replacements. Supply the
signed metadata snapshots immediately before and after each withdrawal.
The command restores hidden consumers whose exact archive records remain in
the current release. It preserves newer packages and current set choices.
It checks dependency patterns and package libraries against the available
closure. Supply a sysroot for each target repository to restore. The producer
checks the base library paths that a fresh `pkg_add` requires by the same
SONAME rule in the sysroot.
Target repositories without a selected sysroot keep their current selections. This operation reuses signed archive bytes.

To restore one package, add `--root REPOSITORY PKGPATH`. Repeat the option
for each required root. This mode preserves the current sets. Each selected
package must have its runtime dependencies in the current catalog or in the
same selection.

```sh
python3 scripts/binary-catalog.py --host-prefix "$HOST_PREFIX" recover-selections \
  --current "$CURRENT" --withdrawal "$BEFORE" "$AFTER" \
  --target-sysroot netbsd-amd64 "$AMD64_SYSROOT" \
  --release-id "$RELEASE_ID" --output "$OUTPUT" \
  --signer-directory "$SIGNER" --trust-root "$TRUST_ROOT"
```

The command returns the current release if every remaining consumer still has
a missing dependency. In that case it creates no output directory. Publish a
changed candidate with the current channel digest as the precondition.

## Reuse target packages from another build

The authenticated `pkg_summary.gz` index can carry one optional
`EMBERBSD_REUSE_KEY` per target package. This field has 64 lowercase hex
digits. The key identifies the recipe, effective options, selected compiler,
target ABI and resolved provider interfaces. The archive SHA256 identifies
the distributed bytes. A key alone cannot authorize a download.

For an unsigned archive in `PACKAGES/All`, the publisher reads
`PACKAGES/reuse-by-name/PKGNAME` (key, unsigned SHA256). It checks the
digest against the archive and the reverse relation in
`PACKAGES/reuse-keys/KEY` (package name, unsigned SHA256). These two direct
lookups do not scan previous builds. A missing or stale record supplies no
key. Composition reports coverage for new unsigned target packages, counts
signed inputs separately and names up to three missing keys by package.
Keep both record directories next to `All` when staging a build for publication.
The [additions publisher](s3-publish-additions.md#publish-target-packages-with-reuse-keys)
requires a verified key for each new unsigned target package. It can add a
missing key after it compares a rebuild with the authenticated current archive.
A retained package keeps any existing key. Catalog selection and the summary must agree. A withdrawn package cannot supply its retained artifact through this
mechanism.

The SDK accepts existing indexes without keys for normal installation. The
catalog JSON schema and the package archive format do not change. A reader
that needs an exact source match uses a verified key or builds from source.
See [signed archive reuse](s3-distribution.md#reuse-a-target-build).

## Read and select

```sh
python3 scripts/binary-catalog.py --host-prefix /work/host-pkg-llvm list \
  --release /mirror/preview-1/release.p7m --directory /mirror/preview-1 \
  --trust-root trust/emberbsd-release-root.pem

python3 scripts/binary-catalog.py --host-prefix /work/host-pkg-llvm plan \
  --release /mirror/preview-1/release.p7m --directory /mirror/preview-1 \
  --trust-root trust/emberbsd-release-root.pem \
  --repository darwin-arm64 --set host-fetch
```

`list` shows repositories and sets; `show --set NAME` shows versionless roots.
`plan` requires explicit `--repository` selections and accepts repeated `--set`
and `--package category/package[@native]`. Empty selection does no work.
Two sets union their dependencies. A second target does not repeat host tools.

Plans show exact artifacts, roles, dependencies, licenses, download bytes and
logical unpacked bytes. Totals precede cache/installed-component subtraction;
filesystem overhead, staging and rollback space are additional. Cache-aware
accounting is provided by the [SDK client](sdk-client.md).

Reading verifies CMS and selected catalog hashes. Package archives and
pkg_summary need not be downloaded merely to list, show or plan. A direct
release is a pinned/offline operation; online clients must first use existing
channel verification and replay state. Before pkgin imports pkg_summary, its
consumer must verify that artifact's hash; installation must verify selected
package hashes and signatures. This command does not modify installed state.

## Metadata and checks

Each `<repository>/catalog.json` is a `package-index` release artifact with
schema `emberbsd.packages.v1`. It contains `repository`, the `summary` artifact
ID, `packages` entries (`root`, `pkgname`, `artifact`), and `sets` mapping names
to versionless roots. An exact-prefix host catalog adds the key
`exact_prefix`. Hashes, sizes, dependencies and platforms stay in the
release inventory. One root/base name has one chosen package. Runtime edges
must remain within its platform repository. Build graphs, source paths and
producer receipts are not shipped to readers.

```sh
EMBERBSD_TEST_HOST_PREFIX=/work/host-pkg-llvm \
  python3 -B -m unittest discover -s tests -p test_binary_catalog.py
```

Tests use real pkg_create/pkg_admin/pkg_info and OpenSSL with test keys:
signed summary sizes, missing/incompatible dependencies, corrupt catalog,
wrong role/architecture, foreign host payload, shared libraries, development
roots, second target, kernel tools without sysroot, CLI selection and no overwrite.
Fixture packages establish the distribution contract, not a built compiler or
an application running on EmberBSD. [S3 delivery](s3-distribution.md) publishes
these catalogs and fetches authenticated metadata. The [SDK client](sdk-client.md)
adds installation, shared caching and source builds for missing binaries.
A complete portable C/C++ SDK remains separate acceptance work.
