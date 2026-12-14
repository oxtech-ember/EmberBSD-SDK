# Plan and build a sysroot

Use the native Ports tool prefix with `--host-prefix`.
The builder checks prefix paths and host architecture, then uses the OS command mapping.
No independent native-tool qualification or admission receipt is required.
Host and target compiler families are independent. Clang is the default for
both; `--compiler-family gcc` selects the GCC target runtime route explicitly.
The [common LLVM runtime contract](llvm-runtime.md) describes the Clang phases.

The recorded producer sequence covers target headers, OS CRT and libraries,
the dynamic loader, and the selected compiler's developer runtime. It does not install
a system on a board.

`--plan` also runs a prepared-source graph diagnostic of each build phase
before listing commands. A normal build walks the graph only for the source
plan (see [prepared sources](sysroot-inputs.md#prepared-sources)); the selected source
identities, target ABI, tools and build contexts are still checked, and the
actual OS makefiles retain their `.error` guards for sources the build reaches.
The graph diagnostic is not a guarantee that a build will succeed or that it
will discover every conditional source guard.
## Preflight and plan

Use the implemented script's help for the exact options:

```sh
/absolute/host-pkg-llvm/bin/python3.15 -B scripts/build-sysroot.py --help
/absolute/host-pkg-llvm/bin/python3.15 -B scripts/build-sysroot.py \
  --sdk-source /absolute/EmberBSD-SDK \
  --sdk /absolute/prebuild-sdk-aarch64 \
  --os /absolute/EmberBSD \
  --ports /absolute/EmberBSD-Ports \
  --distdir /absolute/distfiles \
  --host-prefix /absolute/host-pkg-llvm \
  --host-binutils /absolute/binutils-aarch64 \
  --compiler /absolute/host-pkg-llvm \
  --llvm-source /absolute/prepared-llvm \
  --runtime-work /absolute/prebuild-sdk-aarch64/obj/llvm-runtime \
  --destination /absolute/prebuild-sdk-aarch64/stages/sysroot-next \
  --target aarch64 --plan
```

The plan checks inputs and lists the build commands without creating outputs.
Remove `--plan` to run those commands.
By default, the builder uses the CPUs available to its process, respecting
process affinity when the host exposes it. Set `--jobs` to override that count;
`--jobs 1` selects a serial build. This choice does not sample CPU load or free
memory.

The final Clang build enables the common libc++ base layout by default. Use
`--no-base-cxx` to retain the historical build-only layout and `MKLIBCXX=no`;
`--base-cxx` explicitly enables it. GCC remains disabled by default, and
`--base-cxx` with `--compiler-family gcc` is refused. `build-os-release.py`
uses the same default and opt-out for its final Clang producer profile.

The builder first compares `--target` with the canonical layout declaration.
An unknown or different target fails before compiler, runtime or producer
queries and before output writes. A version 1 or manifestless tree remains
available to inspection and existing external producers. This builder does not
infer its target or migrate it. Create a separate version 2 workspace for new
builds; keep active build trees unchanged.

Select an explicit new destination stage. A nonempty destination
is rejected before build writes. For an update, select a new stage
such as `--destination /absolute/prebuild-sdk-aarch64/stages/sysroot-next` inside the
same shared workspace. A destination inside the active `sysroot` is rejected.
For an exclusively owned, completed SDK work stage, `--update-stage` reuses
its original destination and compatible objects. The builder marks the stage
incomplete during the update; a later invocation with the same option resumes
an interrupted update. Resume consumers only after the stage update completes.
Keep the active sysroot unchanged while other consumers use it.

`--objects` and `--tools` can select existing compatible component paths under
`obj`. Defaults use stable host/target names. Object reuse requires the recorded
compiler, runtime, host, target and configuration context. The tool does not
clear an incompatible context to make a build pass. When the selected OS provides a prepared-source refresh
contract, the SDK can selectively clean the affected objects under the existing
object-tree lock before recording the new source context. Other input changes
remain subject to the normal compatibility check.

An identical bootstrap runtime rebuilt against updated base headers can reuse
objects when its entire recorded payload, modes, links, LLVM source, recipe
files and target identity are unchanged. Changed base header files and links
refresh their consumers through the prepared-source dependency planner,
including dependencies that still name an older base stage. OS and Ports
commit pins may advance. Moving that runtime
still refreshes affected header consumers and verifies the selected unwind
archive against its recorded digest.

A full runtime rebuilt against updated base libraries can also reuse objects
when its entire recorded payload, modes, links, LLVM source, recipe files and
target identity are unchanged. Base provenance and the bootstrap manifest pin
may advance; the bootstrap archive digests and selected unwind binding must
still match. Changed base headers use the same dependency refresh; common base
libraries retain their prepared-source refresh paths. A moved runtime refreshes
its header and C++ link consumers.

For a Clang runtime update confined to C++ headers and the shared libc++ and
libc++abi libraries, the same planner refreshes their header and link consumers.
The LLVM release, target C ABI, artifact names, symlinks, builtins, unwinder and
static runtime archives must stay unchanged. A relocated runtime prefix also
refreshes these consumers so their dependency files use the new paths. Source
and runtime changes share one planning pass; unrelated C objects and native
tools remain available. Runtime differences are read from existing manifests,
without hashing the installed trees again.

The context includes the selected native prefix, tool paths, host and target, and flags.
SDK controller module updates do not by themselves invalidate objects: the
selected Python and API, computed build flags, compiler, runtime, and native ABI
still must match. When the loaded SDK package is the selected clean SDK
checkout, the build record names its modules by that checkout's Git commit
and does not hash them. Another SDK copy is compared with the loaded modules
file by file. An OS contract
may add an explicit utility role while every existing command, binding, tool
selection, and the relative order of existing search directories stays intact.
Removing or replacing a tool, changing a compiler binding, or changing ABI
inputs refuses reuse. The recorded commits must be in the repositories (see
[source history](source-history.md)).
Completed LLVM header/base stages use the same significant-input comparison
and retain their original build records when reused. Their complete output
inventory and the OS files recorded in the stage set's `inputs.json` (the
whole OS source tree without a record) must remain identical; an ancestor OS revision
alone cannot prove that a completed stage contains newer source changes.
Unrelated Ports commits and SDK controller changes do not require rebuilding
these stages when the measured common recipes and all compiled inputs match.
Changed recorded OS inputs need a new stage, reusing compatible objects incrementally.
Native-tool and headers-only contexts do not use the target linker and may
reuse their outputs after its binary changes at the same selected path.
Compiler identities, selected command routes and ABI inputs still must match.
Base/final object contexts retain the strict target linker comparison; linked
target outputs cannot silently bypass a required relink. Fingerprints remain
in each original record, including records for reused headers.
Native ABI flags use `EMBER_HOST_ABI_CPPFLAGS`, `EMBER_HOST_ABI_CFLAGS`,
`EMBER_HOST_ABI_CXXFLAGS`, and `EMBER_HOST_ABI_LDFLAGS`, separate from target flags.
Pass explicit values with the matching `--host-abi-*` options when the host
compiler needs an SDK or ABI search path. For example, set all four to
`-isysroot /path/to/MacOSX.sdk` for a native macOS SDK. These inputs are recorded
in the selected host prefix and object context; `SDKROOT` is not inherited or
used as a fallback.
The build environment uses prefix directories in `PATH`; Git source inspection remains separate.
Git is selected before narrowing that path. Repeated phase preflight checks use
the same executable and keep the build environment restricted to the native prefix.
The builder loads the OS contract roles and publishes `EMBER_NATIVE_TOOLS` in a
contract-keyed directory under the locked tools tree. New contracts leave earlier
mappings unchanged; the former fixed `native-routing` name remains reusable.
Reuse compares the old contract kept in that directory with the selected one.
Only the former fixed name reads it from the recorded OS commit, using local Git
objects: a partial OS checkout that lacks it stops with an error instead of
fetching it.
The selected toolset is fixed at preflight for the run.
New build records bind selected paths and commands. Historical records remain readable.
### Repeated input checks within one run

A run is one `build-sysroot.py` or `build-os-release.py` invocation, including
all of its LLVM phases. A common prepared source is identified by the receipt
its owner wrote when it prepared it; the SDK reads the receipt and neither runs
the owner again nor reads the tree. Once per run, before the build, Ports
`scripts/prepared-source-current.py` compares every selected receipt with the
effective recipe of the selected Ports checkout, from Git object ids and the
small recipe files only; a source prepared from another recipe (a stale Ports
pin) fails the run and must be prepared again. The Ports owner verifier of the common LLVM
source and of each LLVM runtime stage runs the first time the run needs it.
Later checks of the same input compare an in-memory metadata fingerprint
instead of running the verifier again.

The fingerprint covers only input-key files: the stage manifest
(`runtime.json`), the `llvm-source.json` manifest of a prepared LLVM source,
and the files named by the verifier command (Python, the owner script, patch,
lzip and Git). For each file it records the device, inode, mode, size,
modification time and change time. A stage or source tree is never walked:
its manifest is its [input key](input-keys.md). A changed manifest runs the
verifier again. A directory or a missing input gets no fingerprint and is
checked every time.

The LLVM or GCC runtime is verified once, at preflight. The build does not
verify it again before or after the copy into the sysroot or release, and does
not inventory the copied files again. The headers/base completion path also
returns its recorded outputs without another inventory.

The OS, Ports and SDK checkouts must be clean Git roots. Each checkout is
checked with Git (status, index entries and commit) once per run, by the first
phase that needs it. Later phases of the same run (the LLVM stage selection,
the headers and base stages, the final build and the libedit recipe check)
reuse that record without asking Git or walking the tree again, whether the
Git directory is inside the checkout or elsewhere (a linked worktree). The
checkouts are not checked again after the build: the record names the commit
the run builds, and the outputs are identified by their own hashes. Keep the
checkouts unchanged while a build runs. Release finalization publishes the
inspected outputs and does not inspect the checkouts.

Receipts are never written to disk. A new run starts with an empty set and
selects its inputs at preflight. Dispatch and completion reuse the selected
native toolset, target compiler and Python identity. The builder inspects newly
produced outputs before recording a successful build.
## Recorded producer sequence

The [OS command mapping](native-os-routing.md) supplies native make, shell, compilers, and utilities.
The builder does not use the old implicit make bootstrap.

The Clang path first uses `tools`, then the generated OS make wrapper's `obj`,
`do-distrib-dirs` and `includes` goals. Ports builds compiler-rt builtins and PIC
static libunwind against those headers. A C-only OS stage then supplies libc,
the remaining C libraries, the loader and fork-owned CRT. That stage selects
the initial LLVM runtime for C links; it never asks for `libgcc`. Ports can then
link libc++, libc++abi and shared libunwind against the actual base.

The C-base phase may consume bootstrap archives from an ancestor OS revision
when the preserved header files and symlinks still match their measured runtime
inputs. It compares those inputs again with the newly installed base headers
before qualifying the result. A changed header leaves that stage incomplete;
it requires rebuilding the affected runtime. The explicitly selected full
runtime may originate from a different OS revision; select one compatible
with the final OS ABI, including libc and C++ runtime interfaces.

With the full selected runtime, the OS source provides these operations:

1. `build.sh -U -u` selects the external compiler family and its matching runtime.
2. `tools libs` builds native tools, creates object directories and installs
   target headers, CRT and libraries through the fork's own rules.
3. The same generated make wrapper builds and installs `libexec/ld.elf_so`.
4. The builder copies the verified developer stage into `usr/pkg/llvm` for
   Clang, or `usr/pkg/gcc16` for the explicit GCC alternative.
5. It records the runtime by its preflight record; it does not verify it again.

The `libs` operation exists in the fork's
[`build.sh`](https://github.com/oxtech-ember/EmberBSD/blob/main/build.sh).
Its `buildlibs` implementation invokes `do-distrib-dirs`, `includes` and
`do-lib`. The OS runtime adapters select the matching compiler runtime during
compilation. Clang keeps the fork's CRT and uses the common Ports LLVM source
for the builtins incorporated into libc.
The SDK does not duplicate their source recipes.

The copied developer stage has no fabricated target package registration.
Select actual runtime and developer package ownership when composing a Ports
sysroot or device image. That package composition is a separate operation.
