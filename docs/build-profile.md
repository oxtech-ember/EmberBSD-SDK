# Build profiles and build plans

A build profile selects the target, compiler families and OS components.
`profile-plan` evaluates dependencies, caches its queries and prints the work
still needed. `profile-build` uses Ninja to prepare shared sources and build
the selected kernels or release sets with their OS tools. For an application
sysroot, [install a signed artifact](sdk-client.md#application-compiler-and-sysroot)
or [build the sysroot](sysroot.md).

## Profile

The profile is JSON with three independent inputs. It contains no paths, no
package versions and no recipes: versions come from the Ports recipes, paths
come from the client configuration. Start from an example:
[kernel](profiles/kernel.json) or [release sets](profiles/sets.json).

```json
{
  "schema": "emberbsd.build-profile.v1",
  "platform": {"target": "aarch64", "compiler": {"host": "clang", "target": "clang"}},
  "os": {"kernels": ["EMBER64"], "sets": [], "mk": {}},
  "ports": {}
}
```

- `platform.target` is a [target](../src/emberbsd_sdk/targets.py) name.
  `platform.compiler` selects the `host` and `target` families, `clang` or
  `gcc`. For the 32-bit ARMv7 hard-float kernel, select `earmv7hf` and put
  `GENERIC` in `os.kernels`. Set `build.host_bfd_config` to the `host-bfd.mk`
  from the common Binutils build for `armv7--netbsdelf-eabihf`.
- `os.kernels` names kernel configurations of the target machine: a
  general-purpose configuration of the OS, or a local trial configuration in
  a directory of `build.kernel_configs`. The OS kernel builder
  `ember/build-kernel.sh` receives the target in `EMBER_KERNEL_TARGET`. The
  plan takes the outputs of a kernel node from `build-kernel.sh --outputs
  CONFIG`. The builder also selects the modules of its target. The plan
  accepts targets and configurations that the OS builder accepts. `os.sets`
  names installation sets: the OS release builder makes `base`, `comp` and
  `etc` together, so the plan accepts exactly these three, for the aarch64 or earmv7hf
  target with Clang.
  `os.mk` maps `MK*` options to `yes` or `no`. The plan refuses a name that
  no file of the OS `share/mk` has: make ignores such a name, but the changed
  options would build all again in new directories. For OS sets, the LLVM
  headers, base libraries and final release use the selected options. For
  example, `MKLDAP=no` omits OpenLDAP from the build. The release builder sets `MKCXX`,
  `MKLIBCXX`, `MKLLVM`, `MKLLVMRT`, `MKX11` and `MKREPRO` itself. A release
  with other `MK*` options uses other object, tools and LLVM directories,
  because make does not see a changed option in the kept objects: the first
  build of a new set of options also builds the LLVM stages. The objects of
  each set of options are kept for the next build. A new numeric
  `__NetBSD_Version__` selects separate final OS objects. Linked programs
  can record this version without including `sys/sys/param.h` directly.
  Native tools and LLVM keep their own reuse checks. The receipt is for this
  profile build only: release finalization and target acceptance refuse it.
  The kernel records `EmberBSD:` and the revision of its own OS Git checkout
  in `kern.buildinfo`; `ember/build-kernel.sh` derives it and refuses a
  caller `BUILDINFO`.
  Select at least one kernel or set.
- Use `"ports": {}` or empty `sets` and `packages` lists. To select Ports
  roots, pass `--set` or `--package` to the package client's `plan`,
  `source-plan` or `install` command. [SDK package client](sdk-client.md)

## Plan the profile

Add the OS checkout and the common Binutils build to the
[client configuration](sdk-client.md). The Ports checkout is the existing
`source.ports_root`:

```json
"build": {
  "os_source": "/work/EmberBSD",
  "host_bfd_config": "/work/binutils/host-bfd.mk",
  "work": "/work/build",
  "distfiles": "/work/distfiles",
  "pkgsrc_export_root": "/work/shared/pkgsrc-export",
  "sources": {"EMBER_LLVM_SOURCE": "/work/llvm-source"}
}
```

Set optional `build.host_sysroot` to the absolute path of the host ABI directory
if the native compiler needs an explicit system SDK. For example, use a macOS SDK
with the selected Ports Clang. The plan records its resolved path. Kernel and
set builds pass `-isysroot` only to native tools. The target keeps its own sysroot.

Use `build.work` for project plans, Ninja files, kernel builds and result
records. The default is `CACHE/profile-work/TARGET/profile-build`, where
`CACHE` is `EMBERBSD_CACHE_ROOT` or the writable host cache. A separate
project directory does not change the shared sources or the sets workspace.
Sets builds for the same target wait for the current owner, then plan again.
Different targets can build at the same time. To keep existing objects in
place, set `build.sets_work` to the absolute path of the previous `build.work`
for that target in all projects. Use a separate directory for each target.
`distfiles` holds
the archives of the Ports recipes. Its default is the shared
`${EMBERBSD_CACHE_ROOT:-$HOST_PREFIX/var/cache}/distfiles` directory.

`pkgsrc_export_root` names one shared directory for the fingerprinted Ports
export, not the `pkgsrc` tree itself. The default is
`${EMBERBSD_CACHE_ROOT:-$HOST_PREFIX/var/cache}/pkgsrc-export`. When `source.pkgsrc` is set, the
client binds this root to `source.pkgsrc` at `ROOT/FINGERPRINT/pkgsrc`; an
explicit `pkgsrc_export_root` must identify the same root. The profile exporter
and standalone OS release builder use the same root, verify the export against
the current Ports inputs, and honor the export's shared reader lock. Keep the
root outside per-project and per-target work directories. The Ports stage lock
prevents concurrent duplicate exports and protects a stage from retirement
while a build reads it. Set `EMBERBSD_CACHE_ROOT` to one absolute shared cache
location when projects use a common cache on another volume. Keep build data out of binary SDK bundles. Use a writable SDK prefix or set an explicit cache directory.

Standalone `scripts/build-os-release.py` accepts `--pkgsrc-export-root ROOT`
and `--source-pkgsrc ROOT/FINGERPRINT/pkgsrc` for the same contract. Without an
explicit root, it uses the same user cache root as `profile-build`.

`sources` selects prepared
trees that the plan uses as they are; the common LLVM source is such an input.
`kernel_configs` lists local directories of trial kernel configurations. A
name there must not be the name of an OS configuration. The kernel key binds
the bytes of the trial configuration and of every file that it includes
(`include` and `cinclude`), found as `config(1)` finds them: an absolute path,
`./NAME` from the directory of the including file, any other path from the OS
`sys` directory. A missing file is in the key as missing. The includes of an
OS file are OS files, which the OS tree keys. Other files of the directory are
not in the key.

```sh
python3 scripts/packages.py --config /work/client.json profile-plan --profile /work/kernel.json > plan.json
```

The command prints the plan on standard output. On standard error it prints
the node count of each decision and one line for each node to build, with
the reason.

`profile-build` prints elapsed time for planning and for each executed
node. For Clang sets it also reports [LLVM stages](llvm-runtime-build.md)
and OS commands. A reused stage still takes time to check. Each command
receipt includes `elapsed_seconds`. Parallel node times overlap.
Compare elapsed time on the same profile,
workspace and inputs. On a large checkout, also measure `git status`.
The planner groups source producers by repository and looks up each Git
object once per plan. Git can refresh its index metadata during status.
A busy or read-only index still permits the check.
Git's built-in file system monitor and untracked cache can speed up status
on supported hosts. A multi-pack index speeds up Git object lookup in a
partial clone with many small pack files.

The plan keeps source guard walks and Ports queries in `CACHE_DIR/plan`.
A guard walk depends on make, the host and target, the traversal roots,
the selected flags, and the SDK code. The planner compares the current
OS files with the last walk. An edit to an existing tracked C, C++, or
assembly implementation can reuse the graph. An added or removed path,
a mode change, a make input, or an unknown change requires a new walk.
Makefiles must keep source selection independent of compilation text and
the release timestamp. Declare data used during parsing in a makefile or
a separate data file. The planner tracks included makefiles even when
they have a compiler source suffix. Product keys still include the OS
tree and the release timestamp.

A query uses the object mapping of `build.sh -O`. The empty plan tree
has no objects. Real builds retain their own object paths. The first
make query supplies the host type for the remaining directories.
Ports queries use the Ports tree, local changes, and the SDK source
preparation API. Git ignores do not provide inputs to the planner.
Remove the directory to remove
old results. `build-sysroot.py` and `build-os-release.py` keep the cache of
their source plans in `SDK/obj/plan-cache`.

## Plan schema `build-graph-v2`

`profile-plan` emits `build-graph-v2` for OS, prepared source, export and
runtime nodes. The Ports exporter and `ports-plan.py` use
[`ports-graph-v1`](ports-plan.md) for evaluated package dependencies.

The plan contains the normalized `profile` and its `profile_sha256`, the
commit, tree and changed paths of each checkout (`os`, `ports`, `sdk`), the
`nodes` and the `waves`. Each node has:

| Field | Value |
| --- | --- |
| `id`, `kind`, `identity` | What the node is: `runtime`, `source`, `export` or `os-stage` |
| `inputs` | The [input key](input-keys.md) parts: Git trees, target, compiler, `MK*` options, `MKREPRO_TIMESTAMP`, release metadata |
| `input_key` | SHA256 of the node identity, its inputs and the keys of its content dependencies |
| `dependencies` | Node IDs that must be ready first, including ordering dependencies |
| `reasons` | A profile field, or `needed by` the consumer node |
| `decision` | `ready` or `build`, with the reason |
| `outputs` | Outputs that the next stage reads |

`waves` lists the nodes in dependency order. A wave describes order, not
permission to run all its nodes at the same time.

The plan has these nodes:

- `runtime:host-prefix`: the selected native Ports prefix. Its key binds the
  host, the host ABI flags and each tool that the OS native-tool contract
  requires, by its prefix-relative path, to the `+CONTENTS` and
  `+BUILD_VERSION` of its pkgdb owner.
- `runtime:target-toolchain`: the Clang, LLD and LLVM programs of the same
  prefix that the OS builds with (`EXTERNAL_TOOLCHAIN`), keyed the same way.
  The plan supports only the Clang target family for now.
- `runtime:host-binutils`: the common Binutils build, keyed by the
  `inputs.txt` that its producer writes next to `host-bfd.mk`.
- `source:EMBER_*_SOURCE`: a prepared common source. The OS file
  `ember/shared-sources.json` names its Ports package and producer. The plan
  reads it through the OS tool `ember/tools/shared-sources.py describe`, which
  refuses names that differ from the source table of `share/mk/bsd.sys.mk`.
  The plan refuses a producer that names another `PACKAGE`. Ports names the
  current recipe: `scripts/prepared-source-current.py --describe <package>`
  prints the effective recipe identity (overlay or `upstream/pkgsrc`, with
  the Ports patches), for most owners the one that a prepared receipt records, and the distfiles of
  the effective `distinfo`. The key binds that identity and the Git trees of
  the producer, the shared Ports producer helpers and the SDK modules used
  to prepare and validate source trees. The libedit key also
  binds `src/emberbsd_sdk/libedit.py`, which prepares it. A source of a
  producer under `scripts/source-inputs/` needs the export only when it runs.
- `ports:pkgsrc-export` prepares one shared export. Its Git fingerprint
  selects the export directory. The export is an ordering dependency.
  Its key does not enter the keys of the source trees, tools, kernels or sets.
  When all consumers are ready, the planner omits the export. When a producer
  needs it, Ports checks its inputs and refuses a dirty export.
- `os:tools`, `os:kernel:<config>` and `os:sets` bind the OS Git tree,
  target, make flags, `MK*` options and `MKREPRO_TIMESTAMP` (the commit
  time). The plan lists the Git
  object and file mode of each SDK runner or shared module used by these
  stages. Sets additionally bind the release, sysroot and LLVM producers.
  When a producer starts using another SDK file, add it to its group in
  [build_profile.py](../src/emberbsd_sdk/build_profile.py). Changes confined
  to SDK documentation, tests or QML tooling preserve the OS keys. Old OS
  and prepared-source receipts made with broader or incomplete keys are
  reevaluated once under the new inputs.

For an explicitly selected source, planning and release reuse hash the same
manifest: `emberbsd-prepared-source.json`, `libedit-source.json` or
`llvm-source.json`, in that order.

The OS supplies the dependency facts; the plan does not list them a second
time. Tools and sets need the sources whose makefile guards their
[build traversal reaches](../src/emberbsd_sdk/prepared_sources.py). A kernel
needs the sources that `ember/shared-sources.json` declares for its
configuration; the OS kernel build stops when the kernel reads other sources.

A node with local changes in a keyed input path, or with such a dependency,
has a null `input_key`. The planner schedules it on each run. When a producer
succeeds, `profile-build` stores the node ID, input key, output paths and
small field fingerprints for explanations in the result record. The
`build_diagnostics` module prepares and displays those explanations. It does
not decide whether a node is valid or needs a build, and it is excluded from
node and plan-query keys. A diagnostic-only change therefore does not rebuild
stages or invalidate plan queries. The file is
`results/<id>.json` in the workspace that owns the result. Replace `:`
with `_` in the ID. Reuse requires a matching non-null key and all expected
outputs. The planner names missing outputs and reports changed fields or
dependency keys when the previous record has fingerprints. Ordering edges
do not explain a change to the key. A matching
record needs no new fingerprints for this explanation.

During source cleanup the builder records the start of the first
`cleandir`. It saves the ordered batch with the next producer or on
failure. A hard stop can lose intermediate progress. The incomplete
receipt cannot qualify a build.
The virtual `os:tools` edge records completion with an empty outputs map.
Runtime nodes are
`ready`: the plan does not install them. Downloads from signed
`current` exist only for packages; OS stages and sources have no download
decision. The plan does not fetch distfiles: fetch them with pkgsrc
(`bmake fetch`) into `build.distfiles`.

## Build the profile

```sh
python3 scripts/packages.py --config /work/client.json profile-build --profile /work/kernel.json
```

The command writes the plan and `build.ninja` into `work` and runs Ninja from
the host prefix. When all nodes are ready, Ninja does not run. `--explain`
passes `-d explain` to Ninja.

Ninja 1.13 or later receives a GNU make FIFO jobserver through `MAKEFLAGS`.
The SDK joins an inherited FIFO directly when its advertised capacity fits
the profile budget. Ninja receives no explicit `-j`. For a larger or
unspecified parent capacity, the SDK relays free slots up to the local limit.
The relay returns idle slots and can take more while the client runs.
A serial or unsupported parent jobserver gives the caller one slot.
Standalone Ninja builds and Ports workers share the detected host capacity.
Explicit job limits cap each client within that pool. Each Ninja root reserves
one implicit slot. The OS builder takes free slots again at each LLVM phase
and before the final sets build. Each bmake invocation keeps that count
until it exits. A source producer uses one slot.
SIGKILL can lose borrowed tokens for the lifetime of that jobserver.

Only pending nodes appear in the generated Ninja file. Each has a phony
prerequisite so an old Ninja stamp cannot suppress a decision to rebuild a
missing artifact, even when its recorded key still matches. Each edge writes
`results/<id>.json` after its producer succeeds. On the next invocation
the planner checks the outputs again. An owner with local changes can use
its incremental builder on each run.

- `ports:pkgsrc-export` runs `scripts/pkgsrc-export-stage.py prepare` into the
  common `build.pkgsrc_export_root` (or its user-cache default), outside
  `work/sdk`. OS release builds use the same fingerprinted stage.
- A source node runs its producer with the common interface of
  `scripts/source-inputs`: `prepare --distdir DISTFILES --pkgsrc-export STAGE`
  with `gpatch` of the host prefix; a recipe without distfiles gets no
  `--distdir`. The producer selects its archives and names a missing one.
  The SDK prepares libedit itself. A single producer publishes a complete
  tree under `CACHE/prepared-sources` by atomic rename. The source key
  tracks the recipe, producer and SDK extraction and preparation code.
  Changes to host diagnostics and Git checks leave the source key intact.
  When a new producer key yields an identical receipt, the SDK verifies
  the previous payload once and records its physical directory for the new
  key. This preserves the absolute paths in make dependencies. A changed
  receipt gets a separate directory.
  Other clients wait and check the completion stamp again. Treat the tree as
  immutable. The fast check reads the root and manifest file identities.
  It does not inspect nested files. Local edits with no input key stay
  under the project directory.
- `os:tools` has no command of its own: `build.sh` of each consumer builds
  or reuses the tools.
- `os:kernel:<config>` runs `ember/build-kernel.sh WORK/kernels CONFIG` with
  the selected host prefix, target toolchain, Binutils, prepared sources,
  `MKREPRO_TIMESTAMP` of the plan. If the profile includes sets and
  their default kernel (`EMBER64` for AArch64 or `GENERIC` for earmv7hf),
  the sets producer builds the kernel. The kernel edge uses the inspected
  objects and tools of that build for modules and device trees.
  The default kernel from a sets profile stays in the shared sets workspace
  under `kernels`. Each project gets a result record with its output paths. A kernel-only
  profile or a different configuration runs the standalone builder.
  OS stages share one Ninja
  pool of depth 1; `build.sh` runs the jobs that the stage took from the
  jobserver.
- `os:sets` runs the OS release builder (`OSReleaseBuilder`, the code of
  `build-os-release.py`) in the stable Prebuild SDK workspace
  `SETS_SDK=CACHE/profile-work/TARGET/profile-build/sdk`. It gives
  the builder the prepared sources of the plan, the host prefix as compiler
  and native tools, the Binutils directory of `host_bfd_config` and
  `build.distfiles`. The platform, toolchain, Binutils and make options
  select the build context `<ctx>`. The OS refresh map selects affected
  objects and native tools, including references to a moved source. The
  immutable LLVM stages also bind the libedit source and its receipt
  because the bootstrap installs libedit headers.
  When `devel/ccache` is installed in the host prefix, the development
  distribution uses it for Clang C and C++ objects, including GNU targets.
  With an explicit object root, the SDK selects the source and object
  roots for `CCACHE_BASEDIR`. Reproducible builds map these paths to
  `/usr/src` and `/usr/obj`. The cache checks the logical working directory.
  Host generators, configuration probes and links keep their selected tools.
  GNU targets record headers during configuration and the first successful
  build. That build runs the preprocessor even on a cache hit. Waf uses
  the configure trace and per-object dependencies to check changed headers.
  The standalone release command has no compiler cache requirement.
  The builder rejects incompatible object records.
  Keep `SETS_SDK/obj/os-<ctx>`, `tools-<ctx>`, `llvm-<ctx>` and
  `llvm-runtime-<ctx>` for `build.sh -u`. The LLVM stage records below
  `SETS_SDK/stages/llvm-<ctx>` select compatible inputs. Changes to Markdown
  documentation alone leave those bootstrap stages usable.
  The last LLVM stage is a hint. A matching stage can use the same header
  preflight for selection and reuse. The builder checks its receipt and
  completion marker under the object locks. Within a run, phases share
  Git history checks, identical source queries and runtime verifier reports.
  Each consumer still checks its base, artifacts and compiler inputs.
  A new run keeps the previous sets until replacements exist. For an ARM
  profile with base C++, `distribution_after_libs`, `MKKMOD=no` and
  `MKRUMP=no`, the SDK may reuse the installed libraries, gettext/libtool,
  distribution, sets and LLVM overlay when the only changes are existing
  `.c` driver files under `sys/arch` or `sys/dev`. Reuse requires confirmed
  kernel dependencies and no consumers in userland objects. The SDK checks
  build inputs and the file identities in the completed installation. It
  uses the existing host tools when the object context and the tool tree
  match the last successful build. Missing evidence or a tool change runs
  the tools target again. Both paths configure the kernel, check dependencies
  and build it. The SDK writes the new `BUILDID` and checks the
  archive hashes against the previous receipt. The new receipt identifies
  the original set producer. A failed stage restores the previous state.

  Use the full path when dependency evidence is missing, a header or regular
  userland source changes, a component changes, or the installed tree or
  archives fail validation. The full path prepares libraries and libtool in
  a clean root. It adds eligible files from the previous OS installation.
  Current libraries and unprivileged `METALOG` entries take precedence.
  The copy preserves hard-link groups and excludes the LLVM overlay.
  A damaged installation, a different build context or changed installation
  rules require a fresh root. File additions, deletions and renames also
  require a fresh root. The OS runs its incremental install and checks file lists.

  Development archives use a constant member time. The OS compares the
  complete pax stream and compressor inputs for each set and links an intact
  matching archive from the previous build. It rebuilds a changed or damaged
  archive. The OS revision belongs to the kernel, build receipt and `BUILDID`
  next to the archives. Run `sysctl -n kern.buildinfo` for the kernel
  identity. The development installer checks its source against that identity.
  The base set keeps the product version in `/etc/release`. Its build date
  and `user.built` use the reproducible userland epoch. These reuse rules are
  for development builds. The separate release command keeps the commit
  timestamp and builds its own archives.

  Development profiles cache successful recipe checks in `obj/plan-cache`.
  Each key binds the clean Ports and SDK revisions and the selected input
  files. The export lock, receipt, tree pin and checkout checks still apply.
  The builder needs clean OS, Ports and SDK checkouts, so `profile-build`
  refuses a sets node with local changes. The kept objects are used for an
  earlier OS commit too, if it removes no file of the kept objects other
  than documents (see [source history](source-history.md)). The build states of other contexts stay in `obj` and
  `stages`.

  The key of `os:sets` also binds the prepared-source validators and
  release producers. With gettext, the planner includes the effective
  cross-libtool and libtool recipes and orders the export before the
  release, even for a selected gettext tree. The release checks an existing
  export under its shared lock. It runs the export producer only when the
  selected stage is absent. The key binds the OS commit
  because the kernel and the set directory identify the revision.
  The plan walks the release tree with the final `MKCXX=yes` and
  `MKLIBCXX=yes` of the Clang release. It also selects the sources that
  `release.select` of `ember/shared-sources.json` names although no make guard
  requires them: LLVM, and the OpenSSL of Ports, for which the other Ports
  sources of the release are made. A sets plan needs an OS whose list has
  `release.select`.

