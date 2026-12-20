# Build an OS release

Use the native Ports tool prefix with `--host-prefix`.
The builder checks prefix paths and host architecture, then uses the OS command mapping.
No independent native-tool qualification or admission receipt is required.

SDK owns release orchestration, kit composition and immutable publication.
The OS owns `build.sh`, distribution rules, media layout and installer checks.
Ports owns the common Clang/LLVM compiler and runtime, and the explicit GCC alternative.
Use [release tags](release-tags.md) for coordinated OS/Ports/SDK version preparation;
that command does not publish binary OS kits.

The release tools are Python standard-library commands. They use the shared
SDK compiler, runtime, source, object-context and process-ownership checks.
They do not define another toolchain recipe. The migration originates in
`EmberBSD@4a4c98bb99999836103d3fe63fd6f4c98013f0c5:ember/release/`
and its `ember/tests/release-*.rb` contracts. The source license is BSD-2-Clause.

The script prepares and selects the shared sources of the OS build as
described in [sysroot preparation](sysroot.md#prepared-sources). Select the
distfiles directory of these sources with `--distdir`.
The `--host-binutils` work directory selects the matching common BFD and
`elfedit` build used by OS host tools; see the [sysroot inputs](sysroot.md#required-inputs).

Use [release index](os-release.md) for kit preparation, publication and private root personalization.

## Build inputs and commands

The OS installer records public LLVM runtime permissions in `METALOG`.
It installs directories and executables with mode `0755` and data files with
mode `0644`. The build workspace can stay private. Kit verification checks
these permissions in both `base` and `comp`. A regular user must be able to
follow the C++ library links in `/usr/lib` to `/usr/pkg/llvm/lib`.

For a development build of kernels and sets, use a [build profile](build-profile.md).
The commands below build a release kit for verification and publication.

Read [sysroot inputs](sysroot.md#required-inputs) and
[host requirements](host-platforms.md). Use CPython 3.15+, Git, the OS host
build prerequisites and an ISO-capable libarchive `tar`. Each source checkout
must be clean and fully materialized. Select exact OS, Ports and SDK commits.
Clang is the default target family and installs the common C++ runtime in the
base sets by default. Use `--no-base-cxx` for the historical build-only Clang
layout; explicit GCC builds keep base C++ disabled. Native compilation uses
the independently selected host prefix. Prepare `--llvm-source` with the common Ports source
producer. Without `--llvm-runtime-stage`, the [LLVM coordinator](llvm-runtime.md)
builds headers, the initial runtime, C base and full C++ runtime before the
release. An explicitly supplied full stage is checked against these same inputs. When selecting a full stage directly, also pass `--llvm-bootstrap-stage` for the exact bootstrap stage recorded by that full runtime. For a separate recorded foundation, select `--llvm-runtime-base` as described in [the runtime guide](llvm-runtime.md). The OS embeds its checked static libunwind archive into libc; the full runtime remains the application runtime.

Select `aarch64-sysroot` for complete base/comp sets, the etc set and an EMBER64
test kernel. A VM or a board boots from the sets only with etc. Profiles built
before the etc set record base and comp only; they stay verifiable without it.
Select `amd64` for the reduced UEFI ISO, USB image and installation sets.
The product version comes from canonical `EMBER_VERSION` in the pinned
`share/mk/bsd.own.mk`. Release tags set this source value before a build.
Images, manifests, notes and publication titles use that version. The compatibility
base remains 11.0. Verification uses each kit's recorded version and does not
rewrite historical receipts. A build reads the version with
`git show COMMIT:share/mk/bsd.own.mk`; preparation reads it again from the
recorded OS checkout and checks that commit's Git tree. Profiles before schema 6
read it from their git-archive export instead. Of those, only historical AArch64
receipts with agreeing explicit version overrides can be prepared after that
archive is removed.

The OS source of a build is its commit and the commit's Git tree
(`git rev-parse COMMIT^{tree}`), recorded as `source_tree` in build profile
schemas 6, 7 and 8 and in the version 4 kit manifests. The builder writes no
`source.tar.gz`, and a kit has no `source-export.sha256`; the published outputs
keep their SHA256 hashes. Older kits keep their `source_archive_sha256` and
`source-export.sha256` and remain verifiable.

Canonical version behavior follows OS commit
`70368a97ed5be79e3594d9f596e0e57b8a781593`.

```sh
/absolute/host-pkg-llvm/bin/python3.15 -B scripts/build-os-release.py --help
/absolute/host-pkg-llvm/bin/python3.15 -B scripts/build-os-release.py \
  --profile aarch64-sysroot \
  --sdk-source /absolute/EmberBSD-SDK \
  --sdk /absolute/prebuild-sdk-aarch64 \
  --os-source /absolute/EmberBSD \
  --ports /absolute/EmberBSD-Ports \
  --distdir /absolute/distfiles \
  --host-prefix /absolute/host-pkg-llvm \
  --host-binutils /absolute/binutils-aarch64 \
  --compiler /absolute/host-pkg-llvm \
  --llvm-source /absolute/prepared-llvm \
  --runtime-work /absolute/prebuild-sdk-aarch64/obj/llvm-runtime \
  --destination /absolute/prebuild-sdk-aarch64/stages/release-candidate --plan
```

Remove `--plan` to run the build. If `--jobs` is omitted, the builder uses the
CPUs available to its process, respecting process affinity when the host
exposes it. An explicit `--jobs` overrides that count; no CPU-load or free-memory
sampling is used. The workspace target must match the
profile. The destination must be new or empty and must be outside the active
sysroot. Use paths without whitespace. `--objects` and `--tools` select shared
workspace object paths; reuse requires an identical compatible context.
Select an object directory with this producer's compatible context; keep incompatible core-sysroot objects separate.

`--object-mode incremental` (the default) keeps the objects and tools of the
same profile between builds. The kept trees are reused only when their recorded
context matches the profile, the toolchain (compiler, LLVM runtime and stage
records, native tools), the SDK build configuration and every compiled input;
any difference refuses them, and the build needs new directories. Only the
flags that name the OS commit (`MKREPRO_TIMESTAMP`, `EMBER_BUILD_ID`,
`BUILDINFO`) are left out of that comparison, so a new OS commit updates the
kept trees with `build.sh -u`. The selected commits can be later, earlier or of
other history than the commits of the kept trees, if an OS commit that is not
a descendant removes no file of them other than documents (see
[source history](source-history.md)).
`--object-mode fresh` requires new or empty `--objects` and `--tools`
directories at the start of the run, so the OS phases of this run are the only
producers of the tools; use it for a published release. The selected mode is
recorded as `object_mode` in the build receipt and in `build-profile.json`.
Completed LLVM bootstrap stages are keyed by their recorded inputs (see
`native-os-routing.md`) and are reused in both modes.

A profile that needs `EMBER_GETTEXT_SOURCE` builds the common cross-libtool from a
pkgsrc export. Before building the OS libraries, the SDK checks the host prefix
with the same Ports tool that prepares cross-libtool. Install any missing host
tool in that prefix. When the selected Ports checkout has
`scripts/pkgsrc-export-stage.py`, preflight takes that export's Git fingerprint
and selects `stages/pkgsrc-export/FINGERPRINT` under the SDK work root. The
stage is created or verified as its own step before the first OS build
command, so it never runs alongside the compile;
later builds with the same pkgsrc inputs reuse it, and the receipt records the
fingerprint and whether the stage was reused as `pkgsrc_export`. The libtool
producer only reads the stage. Older Ports checkouts keep the per-run export.
Pass `--distdir /absolute/existing/cache` to reuse downloaded source archives
in every cross-libtool context. Recipes still check their source checksums.
The cache path is recorded with the build inputs; it does not change compiler
flags or force compatible object files to be rebuilt. Build runners do not
inherit ambient proxy settings, so fetch missing archives through the declared
network route before starting a build that needs the cache.
No compilation or output writes occur in plan mode.
The three optional driver/interpreter path options are checked aliases for the selected
native prefix roles. The context binds the complete normalized native selection.
Only native `HOST_*` flags receive its ABI arguments. Saved profile verification
checks command and selection consistency; it does not requalify local tools.

A Clang release with the common C++ runtime uses schema 8. With gettext,
the AArch64 and ARMv7 profiles build the kernel, run `libs`, then prepare
cross-libtool. The SDK locks the work area and checks the installation and
make wrapper before it continues `distribution`. It reuses the tools,
object directories, headers and libraries from that run. The SDK imports
the C++ runtime into `dest` after the OS checks the distribution. The native
installer records these files in METALOG. The final `sets` command checks the
combined list against the SDK overlay before it creates the archives.
The receipt field `signature.distribution_after_libs` binds this command
sequence. Profiles without the field must match their original commands.

On amd64, the SDK checks the imported runtime before it builds the release
media, UEFI install image and ISO. Schema 7 builds omit the runtime import.
A build profile does not establish target execution or runtime acceptance.

Both Clang profiles omit native bootstrap compiler commands, X11, rump and
lint libraries (`MKLINT=no`). The amd64 profile enabled lint libraries before;
an amd64 build profile recorded with `MKLINT=yes` no longer verifies. Published
schema 1 amd64 kits carry no build profile and are unaffected.
The `aarch64-sysroot` release build can add the X11 sets with `--x11-source`
(see `native-os-routing.md`); published sysroot manifests still require
`MKX11=no`.
New AArch64 sysroot and amd64 release manifests are version 4 for every
build-profile schema that names its source by Git tree. The explicit GCC
alternative uses build profile schema 6. For GCC and Clang schema 7 (or 4),
select one matching Ports runtime provider separately and check image
dependency closure before VM qualification; those release kits do not compose
that runtime package. Clang schema 8 (or 5) includes the selected common C++
runtime in the base set.

The producer records exact commands, source commits, compiler/runtime
hashes, the OS source tree and output hashes. It sanitizes inherited make controls.
The common SDK log and incomplete receipt remain on failure. `build-success`
appears only after all producer operations and receipt checks succeed.
A build result is not a VM, hardware or publication qualification.

Clang release profiles use schema 7 for the build-only runtime command
sequence, or schema 8 when the common runtime is installed into the base set
through the SDK-derived overlay. The explicit GCC alternative uses schema 6.
All three use version 4 outer kit manifests. Historical Clang schemas 4 and 5
(version 3 manifests) and GCC schemas 2 and 3 (version 2 manifests) differ only
in their git-archive source identity and remain verifiable. Portable verification binds the native selection,
input pins, tool paths, ABI flags, and environment. It does not read the original compiler files.
Historical schema 2 profiles retain their original command contract and acquire no native-toolset qualification.
For GCC, add `--compiler-family gcc`, select the GCC16 cross prefix and runtime
work tree, and supply its `--gcc-archive` and `--pkgsrc` inputs. That path still
uses `--llvm-source` for libc and kernel builtins; it does not consume an LLVM
application runtime stage or require the GCC and LLVM version numbers to match.
