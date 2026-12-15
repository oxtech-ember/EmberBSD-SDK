# SDK instructions for AI assistants

For CMake, Meson, Cargo, Go and Python, use the [application workflow](docs/applications.md).
Reuse an installed SDK. Prepare dependencies when the selection changes.
Build locally after each edit. Run tests or deploy when the task requires it.

Use the same public commands and checks as a human developer.
Read [README.md](README.md) and the selected procedure before changing inputs.

| Task | Canonical skill or procedure |
| --- | --- |
| Create, inspect or reuse a Prebuild SDK workspace | [emberbsd-prebuild-sdk](https://github.com/oxtech-ember/Ember-Agent-Skills/blob/main/skills/emberbsd-prebuild-sdk/SKILL.md), [workspace contract](docs/prebuild-sdk.md) |
| Build development OS sets | [Build profile](docs/build-profile.md), `emberbsd-prebuild-sdk` |
| Build an application sysroot | [Sysroot procedure](docs/sysroot.md), `emberbsd-prebuild-sdk` |
| Select package roots for one SDK task | [Package selection CLI](docs/package-selection.md) |
| Export or import a sysroot through a shared store | [Sysroot transfer procedure](docs/sysroot-transfer.md) |
| Prepare the cross compiler or cross-build a kernel | [emberbsd-build-kernel](https://github.com/oxtech-ember/Ember-Agent-Skills/blob/main/skills/emberbsd-build-kernel/SKILL.md) |
| Run a diagnostic host fuzz campaign and check its evidence | [Diagnostic fuzz checks](docs/fuzz-check.md) |
| Plan a Ports update and verify result evidence | [Ports planning procedure](docs/ports-plan.md), `emberbsd-port-software` |
| Build, compose or publish an OS binary kit | [OS release procedure](docs/os-release.md); source checks and target qualification are separate |
| Set the product version and tag checked sources | [Release preparation and tags](docs/release-tags.md), `emberbsd-port-software` |
| Repair a shared dependency or cross recipe | [emberbsd-port-software](https://github.com/oxtech-ember/Ember-Agent-Skills/blob/main/skills/emberbsd-port-software/SKILL.md) |
| Develop an application | [emberbsd-develop-app](https://github.com/oxtech-ember/Ember-Agent-Skills/blob/main/skills/emberbsd-develop-app/SKILL.md) |

The [skill package](https://github.com/oxtech-ember/Ember-Agent-Skills)
provides standalone references and client adapters. It does not supply a
compiler or device runtime. Manual use of the SDK procedures does not require
an installed skill package.

Keep build-host tools and target output separate. Select tools by the
[tool selection policy](docs/tool-selection.md).
Keep the SDK minimal for the requested task: select only its required native roles and target/ABI sysroot.
Build optional package groups and additional targets only when selected for the task. Kernel-only work uses its freestanding inputs.
Keep diagnostic fuzz objects out of target packages and sysroots. Reuse shared
objects by their [input key](docs/input-keys.md): Git tree hashes and declared
compiler, configuration, ABI and target. A matching key means reuse without
rereading or rehashing. Reuse the recorded identification for inputs already covered by a Git hash or input key.

Treat workspace structure, completed sysroot, installed package closure and
target execution as separate evidence. Use the
[distribution boundary](docs/distribution.md) for future SDK releases.

Keep operation recovery separate from package identity. Retrying a build,
upload or cleanup after a transport error does not itself require a version,
package revision or release ID change. Inspect the committed state first and
reuse the exact signed archives and release envelope for publication recovery.
Change package identity when installed payload or package metadata changes;
derive exact dependencies and revision checks from the owning declarations.
Keep ABI/API compatibility floors explicit; they need not equal today's revision.

Pin the SDK, OS and Ports commits for one build and its recovery. Updating those
inputs starts a changed-input operation, with compatible reuse decided by the
existing input-key contracts. Keep the selected tools unchanged until their active build finishes.
Before an expensive build, evaluate the selected dependency plan and check
unsatisfied version patterns together through the owning Ports checks.

For changes to resumable operations, test first use, unchanged repeat,
compatible changed inputs, interruption before and after commit, recovery with
the same arguments, and a competing incompatible operation. Use representative
metadata, including read-only hooks, supported schemas and exact dependencies when
relevant. Test explicit rejection of retired schemas in normal operations. Remove legacy readers retained only to satisfy obsolete tests; update affected consumers and tests with the current contract. Keep state-machine regressions runnable without a production SDK;
native signing, package lifecycle and target tests remain separate evidence.
Report executed and skipped checks, including missing integration prerequisites.

Do not raise a package revision for accounting alone (review notes, CI evidence,
provenance or retries). Follow the [identity boundary](docs/input-keys.md#revision-is-not-bookkeeping).
For path defects, first diagnose the shared generator and distinguish producer,
stage, native-prefix and target-sysroot domains. Use the optional
[cross-root check](docs/package-path-qualification.md), not a blanket recipe
rewrite or a new release/signature gate on every local iteration.
