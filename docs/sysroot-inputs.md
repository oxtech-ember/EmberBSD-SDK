# Prepare sysroot inputs

## Required inputs

Use a qualified host process adapter with CPython 3.15 and the prerequisites of
the selected OS/Ports builders. Process adapters are available for Darwin and Linux.
See [host platforms](host-platforms.md).
Apply the [SDK tool selection policy](tool-selection.md).
Use SDK native Clang/LLVM for host programs, or GCC through an explicit platform profile.
The implemented GCC target route uses the matching SDK cross GCC16 and runtime.
Keep host tools and target inputs separate.
Select the [native Ports prefix](native-toolset.md).
The loader selects the roles required by the OS contract plus Python.
`--host-cc`, `--host-cxx`, and `--python` are optional checked aliases.
They must resolve to their corresponding prefix tools.

Provide:

- A version 2 Prebuild SDK workspace with the selected target and a new or empty destination.
- Clean, fully materialized EmberBSD and Ports Git superprojects at recorded commits.
- A Ports Clang/LLVM prefix with the selected target backend and LLD.
- The prepared common Ports LLVM source, passed as `--llvm-source`.
- The native [common Binutils build](https://github.com/oxtech-ember/EmberBSD-Ports/blob/main/profiles/development-toolchain/cross/binutils.md)
  selected with `--host-binutils`, including its matching `src`, `build`,
  `prefix` and `host-bfd.mk`. The OS host tools consume BFD and `elfedit`
  from this work tree through `EMBER_HOST_BFD_CONFIG`. Keep it unchanged
  while the tools are built or reused.
- A new runtime work path below the SDK object directory, or an explicitly
  selected completed full `--llvm-runtime-stage`. When selecting a full stage directly, also pass `--llvm-bootstrap-stage` for the exact bootstrap stage recorded by that full runtime. For a separate recorded foundation, select `--llvm-runtime-base` as described in [the runtime guide](llvm-runtime.md). The OS embeds its checked static libunwind archive into libc; the full runtime remains the application runtime.

The prepared common LLVM source is also required with GCC: libc and kernel
builtins use that source independently of the application runtime choice.
For the GCC exception, select `--compiler-family gcc`, the common GCC16.2.0
application cross compiler with the selected triplet and POSIX threads, its
Ports runtime work tree, original `--gcc-archive` and prepared `--pkgsrc` export.
The [GCC runtime verifier](https://github.com/oxtech-ember/EmberBSD-Ports/blob/main/profiles/development-toolchain/runtime/README.md)
checks that route. Neither family accepts arbitrary copied runtime libraries.

Sparse checkout, skip-worktree and assume-unchanged entries are rejected.
Tracked files and links must be present with their recorded types.
The Ports `upstream/pkgsrc` gitlink is recorded as an external pin without
claiming its payload is qualified. The selected runtime verifier uses the
explicit `--pkgsrc` export on the GCC route instead. The common libarchive and
libevent producers require the pinned pkgsrc checkout to prepare and verify
their export inputs. Other gitlinks are rejected by this backend.
## Prepared sources

The script selects the shared sources of the OS build itself. It makes the
[build plan](build-profile.md) of the selected OS, Ports and SDK checkouts for
the make flags of the build. The plan names each `EMBER_*_SOURCE` that the OS
directories need, each source in the OS `release.select` list and libedit,
which the builders read in all builds. An OS without `release.select` in
`ember/shared-sources.json` is refused. The builder prepares the common export once. It runs independent source
producers in parallel within the selected job budget. A retry selects
only the missing or changed trees.
The producers use the archives from `--distdir`. The builder keeps the plan and
local records in `SDK/obj/prepared-sources`. It reuses complete source trees by
full input key in the [shared source cache](build-profile.md).
The producers do not download archives; they name a missing archive.
Fetch it into `--distdir` with the recipe's ordinary `bmake fetch` and the
native MAKECONF, as for a [build profile](build-profile.md), then rerun.
`scripts/prepared-source-current.py --describe NAME` in Ports lists the
distfiles of each source, so all missing archives can be fetched at once.
A source whose producer has local changes has no input key: it is prepared
again in each run. A source that no common producer prepares, such as
`EMBER_LLVM_SOURCE`, is refused before a producer runs.
`--llvm-source` and `--x11-source` stay explicit selections.
With `--plan`, the script shows the sources that it must prepare and stops;
when all sources are ready, it shows the plan of the OS build.
