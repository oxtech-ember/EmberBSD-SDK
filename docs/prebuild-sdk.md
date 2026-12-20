# Prebuild SDK workspace

A workspace groups build outputs on the development host. It is not an
application ABI, installed target system or released SDK archive.

## Layout

```text
prebuild-sdk-aarch64/
  .prebuild-sdk.json    Version 2 layout, declared target and triplet
  obj/                 Shared target objects and native build tools
  sysroot/             Target headers, CRT, libraries and dependency metadata
  packages/            Selected target packages and native tool packages
  receipts/            Source, configuration, tool and result records
```

Use a separate canonical root for each target. Recommended names are
`prebuild-sdk-aarch64` and `prebuild-sdk-amd64`. Names are labels, not evidence.
Only the canonical root's manifest declares its target. `aarch64` uses the
`aarch64--netbsd` triplet. `amd64` uses `x86_64--netbsd`.
The layout scope is `workspace-layout`; it does not qualify the ABI or payload.

## Minimal scope and additions

Creating a workspace selects no packages. Prepare only the native tool roles
needed by the task and a sysroot for the selected target/ABI when required.
Kernel-only and freestanding producers may work without an application sysroot.
Plasma, additional language toolchains, firmware sources, documentation and
diagnostics are optional. A complete Ports source export is a recipe catalogue,
not a request to build the whole catalogue.

Package groups select roots from the common Ports recipes. They do not define
another toolchain, prefix, package version or dependency resolver. Adding a
group reuses the same compatible workspace and builds only missing or
incompatible packages in its dependency closure. Package selection is separate
from the board, target/ABI and compiler selection. Removing a selection does
not automatically remove shared dependencies or compiled objects.

## Build contexts

Use stable component paths inside `obj`, such as `os`, `modules` and
`host-tools`. Reuse the selected component paths across tasks. Keep incompatible
host, target, ABI or compiler configurations separate. A source change uses the
producer's dependency tracking; a changed ABI or tool configuration requires
its own validated build context.

The sysroot contains target files. Native generators and compilers run on the
build host and belong outside the target prefix. An AArch64 macOS executable
and an AArch64 EmberBSD executable have different operating-system ABIs.

## Create

Run from this repository with Python and its standard library:

```sh
python3 scripts/create-prebuild-sdk.py /absolute/prebuild-sdk-aarch64 --target aarch64
python3 scripts/inspect-prebuild-sdk.py /absolute/prebuild-sdk-aarch64
```

Pass `--target` to create a workspace. Run `create-prebuild-sdk.py --help`
to list the targets. For an ARMv7 hard-float kernel, use `--target earmv7hf`.

The parent directory must exist. Use build paths without whitespace or control characters. The destination must be new. Creation leaves
an incomplete marker until the layout is complete. A failed creation does not
remove an existing directory or recursively roll back files.

Inspection checks the layout and reports logical and canonical paths. Its scope is `workspace-layout`; payload qualification is `not-assessed`. Empty directories do not establish a compiler,
EmberBSD provenance, dependency closure or target execution.

## Adopt existing outputs

```sh
python3 scripts/create-prebuild-sdk.py /absolute/prebuild-sdk --adopt /absolute/build
python3 scripts/inspect-prebuild-sdk.py /absolute/prebuild-sdk
```

The source must contain real `obj`, `sysroot` and `packages` directories.
Adoption creates an alias; it does not copy, relocate or rewrite their contents.
A repeated adoption of the same alias is read-only. A destination collision,
dangling link or symlinked mandatory child fails.

A legacy tree without a layout manifest is reported as an existing adoptable
tree. A version 1 manifest remains readable. Both report `target: null`,
`triplet: null` and `target_status: "unknown"`. Inspection never upgrades them.
If a manifest exists, its schema and mandatory directories must be valid.

To check a known target during adoption, add `--target TARGET`. This compares the existing canonical version 2 manifest.
A mismatch or an unknown target fails before alias creation. Adoption never
writes a sidecar declaration or changes the source manifest.

The sysroot builder accepts only a matching version 2 target. An inspection
alias to an older tree does not enable a build. Migration of existing metadata,
objects or payload requires a separate explicit operation. These commands
provide no automatic migration. Keep active source pins and producer paths.

Symbolic-link creation requires host support and the relevant permissions.
An unsupported operation fails; it does not copy a potentially large tree.
Keep the workspace separate from the [native prefix](distribution.md#qualify-relocation-and-host-platforms).
Package keys normalize build roots. A stage that records absolute commands still
needs its producer to regenerate them after a move. Tools that validate
`realpath` can reject aliases.

## Reuse contract

Reuse a component by its [input key](input-keys.md). The key covers the Git
tree hash of each source, the compiler key, the recipe and configuration, the
dependency ABI and the target/triplet. A matching key means reuse without
rereading, rehashing or re-archiving sources, stages or outputs. A different key
or a dirty worktree means a new build. Reuse the recorded identity of inputs already covered by a Git hash or input key. Keep the producer's
normal incremental rules. A failed build records no key, so a previous artifact
at the same output path is not reused.

The builder records all loaded SDK module hashes in its object signature.
A changed SDK implementation can make an old context incompatible. This
layout update does not rewrite such a context or clear its objects.
The shared host API version remains `1`; the layout schema version is `2`.

Build independent package roles from the same accepted objects when their
actual compilation inputs agree. Give each role a separate clean install stage
and its ordinary package checks. A runtime package and developer package can
share compilation without sharing installed-file ownership.

Use one coherent runtime selection for the chosen compiler family in each
target closure. Build-only SDK headers and static libraries do not create a
target compiler package identity.

## Prepared source updates

A changed source invalidates its declared producers and consumers. The OS
contract also identifies nested GNU build directories. For these directories,
the SDK checks Automake `.deps/*.Po` and libtool `.deps/*.Plo` rules for
references to changed headers. An archive can contain objects from other
subdirectories of the same build. The SDK matches those members by name and
content to objects with checked dependencies. Missing evidence or an affected
object causes the SDK to clean the owner. Unrelated GNU builds keep their
configuration.

The phases share installed native tools. Each phase keeps its own objects.
When the source of a native generator changes, the SDK cleans its declared
object directories even if another phase already installed the tool. This
removes links to older inputs without opening their targets.

## Verification in a phased LLVM build

The OS phases share a successful Ports recipe check for the same checkout,
selected sources and tools. Each phase checks the metadata of the named
producer receipts. A different selection, a changed receipt or a new build
requires a new check. A failed check never qualifies a stage. The stage
selector still checks the relevant OS inputs and the compiler and runtime
identities.
