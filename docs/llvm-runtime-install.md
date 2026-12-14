# Install and package LLVM runtime files

## Base install aliases

`emberbsd_sdk.llvm_runtime_install` provides an opt-in base install adapter for
a verified full runtime. `base_alias_plan(record)` derives relative leaf links
from the existing artifact roles and payload inventory: C++ headers appear
under `usr/include/c++`, and the selected static libraries, shared libraries,
SONAME links and linker entries appear under `usr/lib`. The directories remain
real directories. Library content and headers remain solely in `usr/pkg/llvm`;
there is no second header inventory or copied runtime implementation.

Call `preflight_base_aliases(sysroot, record)` before copying the runtime to
refuse existing conflicts without modifying the destination. After importing
the payload, `install_base_aliases(sysroot, record)` checks its bytes and target
object metadata, repeats the complete preflight and creates the links. Hold the
existing sysroot writer lock throughout both operations. Exact existing links
and expected real directories can be reused; unrelated C++ header paths,
different files, symlink ancestors and case-insensitive path collisions are
errors. The adapter never removes conflicting files.

`validate_base_aliases(sysroot, record)` checks the imported runtime and all
derived base paths, including refusal of unlisted legacy C++ headers. These
checks are enabled for build/import records that select base libc++. Transfer
provenance records the optional value `base_cxx: libcxx`; older manifests and
build records without the selection retain their existing format and behavior.
Preliminary C-only and explicit GCC runtimes do not use the adapter.
The aliases preserve installation paths, not a claim of binary compatibility
with the former libcxxrt implementation. Exceptions, TLS and shared-library
execution still need target runtime checks.
## Native base installation and set lists

`SysrootBuilder.copy_runtime(destination=..., installer=...)` uses the same
verified runtime inventory as an ordinary sysroot copy.
The optional destination must be inside the producer's owned output. Base
aliases use the same installer through
`llvm_runtime_install.install_base_aliases(root, record, installer=...)`.
Omitting these arguments preserves the existing Python copy operation.

`native_runtime_install.NativeRuntimeInstaller(destination, tools, os_source,
run)` supplies the three operations `directory(path, mode)`,
`file(source, destination, mode)` and `link(literal_target, destination, mode)`.
`tools['install']` is the already selected native OS `TOOL_INSTALL` executable;
`run(argv)` executes it in that native environment and reports failures. The
adapter requires the existing distribution `METALOG`, uses native `-U/-M/-D/-N`
metadata handling and literal `-l s` links, and preserves existing directories.
On hosts without `lchmod`, the native set writer uses each symbolic link's
recorded `METALOG` mode when it creates the archive.
It does not select tools again for each file or implement an mtree serializer.

`llvm_runtime_sets.prepare_sets_overlay(source_lists, destination, record)`
creates a complete list root from the OS `distrib/sets` root and the verified
runtime record (manifest, observed inventory and root mode). The original
lists remain unchanged; only the overlay's base/comp `mi` lists gain derived
payload and alias rows, including observed empty directories. ET_DYN files
and links resolving to them belong to base, including unversioned links that
may also serve the loader. Licenses belong to base. Headers, static archives,
text linker scripts and other development files belong to comp. An alias
inherits its runtime leaf's set. Native list syntax cannot represent whitespace,
backslash or `#` in these paths; such an input is refused before creating output.

Enable the returned root with `EMBER_SETS_SOURCE` only after a clean distribution
has been checked and the runtime imported. Final checkflist and packaging must
use that same root. The helpers provide installation and list mechanisms;
they do not establish C++ ABI or target execution acceptance.
