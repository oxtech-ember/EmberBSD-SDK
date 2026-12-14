# Common LLVM runtime stages

Use the coordinator for the first Clang sysroot. It builds headers, the C base, the full runtime, and the final target sysroot in dependency order.

The pages below describe stage construction, validation, installation, source preparation, and the C-only foundation.

<a id="bootstrap-order"></a>
[Bootstrap order](llvm-runtime-build.md#bootstrap-order) — Build the bootstrap and application runtime stages.

<a id="base-install-aliases"></a>
[Base install aliases](llvm-runtime-install.md#base-install-aliases) — Install verified runtime files and base aliases.

<a id="manifest"></a>
[Manifest](llvm-runtime-format.md#manifest) — Read the stage manifest and its artifact profiles.

<a id="shared-validator"></a>
[Shared validator](llvm-runtime-format.md#shared-validator) — Validate stages, installed runtimes, and paths.

<a id="native-base-installation-and-set-lists"></a>
[Native base installation and set lists](llvm-runtime-install.md#native-base-installation-and-set-lists) — Install through native tools and prepare distribution set lists.

<a id="shared-source-extraction"></a>
[Shared source extraction](llvm-runtime-sources.md#shared-source-extraction) — Extract bounded, checked source archives.

<a id="intermediate-static-c-foundation"></a>
[Intermediate static C foundation](llvm-runtime-build.md#intermediate-static-c-foundation) — Build the C-only foundation for static consumers.
