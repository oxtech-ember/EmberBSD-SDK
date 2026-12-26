# EmberBSD SDK

Developer tools and build contracts for [EmberBSD](https://github.com/oxtech-ember/EmberBSD).

- [Install the minimal SDK on macOS arm64](docs/bootstrap-client.md) in your home directory.
  On Linux, follow the [initial native bootstrap](docs/linux-bootstrap.md).
- [Build and run an application](docs/applications.md) with `ember-sdk app`.
  Start with Python on the bootstrap alone. Add a toolchain and target sysroot for compiled projects.
- [Install selected components](docs/sdk-client.md) or [prepare missing packages with Ports](docs/sdk-client-packages.md).
- [Check a change to the SDK](#check-the-tools) with the affected tests.

Reuse one compatible SDK and the selected target sysroot across projects.
After an edit, run `ember-sdk app build`. Use `--explain` to inspect a rebuild.

Read the [EmberBSD Developer Guide](https://github.com/oxtech-ember/EmberBSD-Docs/blob/main/modules/sdk.md)
for the SDK architecture, package selection and its boundaries with the target OS.

For small graphical applications, the optional [EmberBSD QML compiler](docs/qml.md)
translates a QML scene into C for the embedded RGB565 renderer.

Clang package reuse also depends on the host toolchain. `_EMBER_TARGET_COMPILER_ID`
includes SHA-256 digests of the host LLVM binaries. Identical target settings
on macOS and Linux can produce different keys. Moving an unchanged toolchain
does not change these digests.

## Prebuild SDK

Prebuild SDK is the shared development-host workspace for compiled objects,
the target sysroot, binary packages and build receipts. Reuse one compatible
workspace across tasks for one target. Use separate workspaces for `aarch64`
and `amd64`. Keep source checkouts separate from build outputs.

Start with the smallest SDK needed by the task: selected native tool roles and,
when required, one target/ABI sysroot. Kernel-only and freestanding work does
not require an application sysroot. Plasma, additional language toolchains,
firmware sources, documentation and diagnostics are explicit additions.
An exported Ports catalogue provides recipes; it does not select every package
for compilation. Add only the chosen packages and their dependencies, reusing
the existing compatible tools, objects and packages.
Use the [package selection CLI](docs/package-selection.md) to list package sets,
inspect roots, plan their dependency closure and build an explicit selection.

### Choose the work

| Task | Procedure |
| --- | --- |
| Create, inspect or adopt a workspace | [Workspace contract](docs/prebuild-sdk.md), [build workflow](docs/build-workflow.md) |
| Rebuild a kernel or an OS stage | [Build profile](docs/build-profile.md). Use `profile-plan` to inspect the work and `profile-build` to run it with Ninja. |
| Check a kernel and its runtime on amd64 or AArch64 | [Run the OS regression checks](docs/check-os.md) in one disposable QEMU guest. |
| Select a compiler and build a sysroot | [Host platforms](docs/host-platforms.md), [host tools](docs/host-tools.md), [sysroot builder](docs/sysroot.md) |
| Reuse compatible results | [Input keys](docs/input-keys.md), [sysroot export and import](docs/sysroot-transfer.md), [transfer checks](docs/sysroot-transfer.md#source-built-aarch64-check) |
| Evaluate a dependency change | [Ports update plans](docs/ports-plan.md), [libedit](docs/libedit.md), [libelf](docs/libelf.md) |
| Exercise a diagnostic build | [Fuzz checks](docs/fuzz-check.md) |

Choose one target when you create the workspace. The manifest records the target and triplet.
Inspect an existing tree before you adopt it. An alias alone cannot establish the target.

```sh
"$sdk/bin/python3.15" scripts/create-prebuild-sdk.py /absolute/prebuild-sdk --target aarch64
"$sdk/bin/python3.15" scripts/inspect-prebuild-sdk.py /absolute/prebuild-sdk
```

### Release and distribution

Build trees and source checkouts stay outside the installed host prefix.
Use [one bootstrap layout](docs/distribution.md#qualify-relocation-and-host-platforms)
for signed installations and local copies. Only the signed archive carries a release signature.
Ordinary builds and installations need no publication keys.

| Task | Procedure |
| --- | --- |
| Prepare an OS release | [Versions and tags](docs/release-tags.md), [OS release composition](docs/os-release.md) |
| Personalize a private image | [Private root personalization](docs/os-release.md#private-root-personalization). Keep the image separate from release kits. |
| Release an OS update of a device profile | [Compose an OS update](docs/os-update-compose.md) |
| Sign a release and verify delivery | [Distribution](docs/distribution.md), [signed releases](docs/signed-releases.md), [binary catalog](docs/binary-catalog.md) |
| Publish packages | [S3 and HTTPS](docs/s3-distribution.md), [publish built additions](docs/s3-distribution.md#optional-maintainer-command-publish-built-additions) |

## Repository structure

| Path | Purpose |
| --- | --- |
| `scripts/` | Host commands for workspace creation, inspection, sysroot builds, transfers and OS release composition |
| `src/emberbsd_sdk/` | Shared Python modules for SDK and Ports host commands |
| `tests/` | Executable contracts and refusal cases |
| `docs/` | Layout, compiler/sysroot workflow, reuse and distribution boundaries |
| [`SKILLS.md`](SKILLS.md) | AI assistant entry points and canonical skills |

Compiler and third-party recipes remain in
[EmberBSD-Ports](https://github.com/oxtech-ember/EmberBSD-Ports).
The [OS repository](https://github.com/oxtech-ember/EmberBSD) owns headers, libc,
CRT, drivers and system build rules. SDK connects those producers; it does not
maintain another compiler recipe or another libc.

## Build and validation boundaries

Follow the [SDK tool selection policy](docs/tool-selection.md).
The default native toolset is the `host-pkg-llvm` prefix built by Ports with Clang and LLVM.
Select it with `--host-prefix` for sysroot and OS release builds.
Use `--host-compiler-family gcc` only for an explicit platform exception.
No separate toolchain qualification, descriptor, acceptance receipt, or hash is required.
The [native prefix API](docs/native-toolset.md) checks contained executable paths,
host CPU, compiler driver routes, Clang resource files, and script interpreters.
The [OS command mapping](docs/native-os-routing.md) selects those tools for nested builds.
Select native and target compilers separately. Clang is the default family.
The [runtime boundary](docs/tool-selection.md#migration-boundary) describes the
phased LLVM producer and separates build records from target acceptance.
Reject implicit system build-tool selection.
The selected target architecture, ABI and runtime must agree. Build-host tools
remain host executables. Boards and VMs execute prepared acceptance programs.

Workspace checks, compiler checks, sysroot builds, package closure and target
execution are separate results. Record the exact sources, configuration,
compiler, runtime and output hashes for a build. Equal directory names or
package versions do not establish equivalent inputs.

Check the [host platform](docs/host-platforms.md) for the selected operation.
The [logged producer API](docs/host-tools.md#run-a-logged-producer)
defines process ownership, timeouts and recovery.

SDK scripts use Python and its standard library. Related Ports controllers use
the same SDK modules. The control tools need no third-party Python packages.
Optional third-party Ports profiles retain their upstream tool requirements;
see the [dependency boundary](docs/build-workflow.md#required-tools).

The declarative [cloud-init.json](cloud-init.json) separates common build
requirements from Linux, macOS and WSL2 host capabilities and a concrete Debian
reference profile. Host CPU and target CPU are independent. See its
[format and usage](docs/build-workflow.md#cloud-environment-description).

The application workflow builds projects. The device runtime, application ABI
and application distribution format have separate contracts.

## Check the tools

Use CPython 3.15 and its standard library for the complete tool set.
For source build tests, clone [EmberBSD-Ports](https://github.com/oxtech-ember/EmberBSD-Ports) beside this checkout.
For a different location, set `EMBERBSD_TEST_PORTS_ROOT` to the Ports checkout.
Only the controller tests skip when neither location is available.
An invalid explicit path fails the tests.
CI uses `scripts/` from Ports `main`. A Ports change alone can break SDK CI.
Before a push, run the tests affected by your changes against `origin/main`.
Use the selected SDK interpreter from the repository root.

```sh
"$sdk/bin/python3.15" -IBS scripts/select-tests.py --run
```

The selector follows imports between SDK modules, scripts and test helpers,
and tests that name a changed file. It runs the whole suite when a change
touches the shared core (a module that at least half of the tests use) or
cannot be mapped. It saves import edges in `.git/ember-sdk-tests.json`.
A changed file refreshes its edges. A change to the module list or selector rebuilds the index.
Documentation alone needs only the file references in tests.

CI runs the whole suite on every push and pull request. To reproduce it locally, run
`"$sdk/bin/python3.15" -B -m unittest discover -s tests -p 'test_*.py'`.

Tests requiring native OpenSSL/pkg_tools are gated by
`EMBERBSD_TEST_HOST_PREFIX`; the ordinary CI job reports this missing
prerequisite. Its green result covers the tests actually executed, not native
signing, package lifecycle or a complete SDK build. Publication recovery and
current-conflict tests also run autonomously with an authentication double
and the real local conditional object server.

The tests use temporary filesystem trees and build-command fixtures. Their
results do not establish a real sysroot build or target execution.

## Related projects

- [EmberBSD](https://github.com/oxtech-ember/EmberBSD): OS and system builds.
- [Ports](https://github.com/oxtech-ember/EmberBSD-Ports): recipes, patches and dependency profiles.
- [Examples](https://github.com/oxtech-ember/EmberBSD-Examples): runnable applications and demonstrations.
- [Runtime](https://github.com/oxtech-ember/EmberBSD-Runtime): planned application execution and lifecycle contracts.
- [Agent Skills](https://github.com/oxtech-ember/Ember-Agent-Skills): portable developer instructions for AI assistants.

## License

New SDK tools use [BSD-2-Clause](LICENSE). Each imported component retains its
own license and provenance. AI-assisted migrations record their source baseline
and origin in the change commits.
