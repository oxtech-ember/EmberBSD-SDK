# Build the common LLVM runtime


The Clang `build-sysroot.py` path builds its first base in dependency order.
Supply `--llvm-source` prepared by the common Ports producer and a new
`--runtime-work` below the SDK object directory. The builder installs OS
headers, asks Ports for builtins and PIC static libunwind, builds the OS C
libraries and CRT, asks Ports for the full C++ runtime, and then builds the
final sysroot. This path does not require a previous application SDK.

For a development distribution, `profile-build` uses `bootstrap-llvm-headers`
and `bootstrap-llvm`. The second step builds the CRT, libc, libm, libpthread
and librt. Only the final OS build traverses all libraries. The full sysroot
and the C foundation keep their own configurations.

The link stages omit driver headers and modules. For a development profile,
the SDK combines OS compiler dependencies with the headers read by both
Clang runtime builds. The Clang records include CMake probes and link tests.
A content edit to an unused regular header in `sys/sys` can keep these stages.
For other `sys/<directory>/*.h` files, both phases must also record the
same regular file at `usr/include/<directory>/<name>`. A matching basename
in any compiler input keeps the dependency.
The C base also reads individual C files from `sys/kern` through `.PATH`.
The SDK records those dependencies so an unrelated kernel edit can keep LLVM.
A directory that supplies installed headers can also contain kernel C files.
If neither phase builds objects there, retain C files named in dependency
records or build commands. Keep ambiguous basenames in the input key.
If a prepared source changes, the SDK checks the make targets of a completed
link stage before it discards the stage. It keeps the stage only if these
targets do not use the changed sources and all other inputs still match.
The selector checks the goals of both phases, including native tools. It
chooses another stage when a required source changes or moves. This also
applies when the OS commit stays the same. A fresh directory keeps the
previous stage intact.
The plan cache stores the source list for the selected OS revision and flags.
The final distribution still checks its own sources.
New files, removals, type changes and missing dependency records keep the full
check. The final OS build installs the selected OS headers.

The coordinator reads each Git tree delta once per run. The SDK also passes
`GNU_HEADER_TRACE` to Clang builds that use the target libtool. After a
successful distribution it removes duplicate paths from large records.

When the verified runtime outputs and compiler inputs match, the SDK can
keep the previous compiler paths for GNU programs and libtool. It validates
the original bootstrap and full stages as a pair. For edits to regular
headers, the object context records the current hashes separately. The
planner refreshes consumers on each edit or revert. The final build uses
the current OS headers. Ports checks the libtool and GNU include records
before it reuses a configuration. Added, removed or retargeted headers
require a new selection. Each stage reports its time on standard error.

The headers, C base and final target objects have separate configurations.
They share the selected native tools tree. The first phase that actually runs
in a coordinator invocation builds native tools; later phases omit that
operation. Reusing a completed earlier stage does not count as building tools
in the current invocation, so the first phase that runs still builds them.
Completed bootstrap stages are checked against their inputs and payload before
reuse. Failed or incompatible stages are left intact for diagnosis. `--plan`
describes the dependency order without creating outputs; later commands
depend on the artifacts measured by their producers.

When the selected native tools directory moves, compatible headers objects may
be reused after the owner cleans their nested tools objects with the new routing.
This requires the same recorded native contract and unchanged compiler, target,
header inputs and relevant build environment. A completed stage remains strict.

The OS bootstrap-headers operation does not enter libc or consume the common
LLVM runtime source. Its object and completed-stage compatibility therefore
ignores that source manifest and its `EMBER_LLVM_SOURCE` path, while source
preflight still verifies the selected input. Compiler/ABI options, other build
flags, OS headers and output bytes retain their checks. C base and final
objects continue to depend on the selected LLVM runtime source.
When the full runtime owner verifies a compatible update to the prepared LLVM
source, the builder refreshes matching LLVM source dependency metadata and its
associated objects under the existing object lease. Unrelated objects are kept;
unsupported paths or incomplete dependency metadata are refused.

`--llvm-runtime-stage` explicitly reuses a completed full runtime and skips
the prerequisite coordinator. Its LLVM version, target, source archive and recipe files must match the
selected inputs. If source preparation selectors or the runtime CLI changed while
the prepared payload and build remain equivalent, pass
`--llvm-runtime-original-source` with the prepared source used by that runtime.
The Ports owner compares both trees, patches and build behavior before reuse.
For direct reuse, `--llvm-runtime-base` selects the unchanged foundation used
to build that runtime. Its recorded headers and libraries are checked against
this path; it does not replace the final target sysroot or release DESTDIR.
The coordinator supplies its own foundation when it builds the stages.
A reused stage is identified by its `runtime.json` manifest, its input key:
the SDK does not hash its file bytes again. It still checks the stage's file
names, links and modes, the object types of its artifacts and the recorded
recipe and base inputs, so a missing, extra or relinked file fails reuse. The
inventory of the runtime prefix takes its digests from the manifest. A changed
key builds a new stage.
Select a runtime whose
ABI is compatible with the chosen OS, including libc, C++ ABI, TLS and unwinder;
matching an OS commit alone does not establish compatibility. The manifest
retains the OS revision that actually produced the runtime, which may differ
from the final OS revision. The final SDK
copies `usr/pkg/llvm`; it does not substitute a GCC runtime. GCC retains its
explicit `--compiler-family gcc --gcc-archive ... --pkgsrc ...` path.
The final Clang build enables the base libc++ install paths by default on
`build-sysroot.py` and `build-os-release.py`. `--base-cxx` explicitly enables
this layout, while `--no-base-cxx` retains the historical build-only layout.
The enabled selection sets `MKCXX=yes` and `MKLIBCXX=yes`, and installs
relative aliases from the measured runtime into `usr/include/c++` and
`usr/lib`. Bootstrap phases and GCC builds never install these aliases.
The runtime manifest keeps the Ports revision that produced it. A later
unrelated Ports commit does not invalidate that origin when the relevant
recipe files still match; changing a recorded recipe file does invalidate it.

Ports owns LLVM runtime recipes, source preparation, compiler options and build
orchestration. SDK provides the shared stage validator in
`emberbsd_sdk.llvm_runtime`, with `LLVM_RUNTIME_API == 1`. The
[common runtime producer](https://github.com/oxtech-ember/EmberBSD-Ports/blob/main/pkgsrc/lang/llvm/README.runtime.md)
implements builtins, preliminary static unwind and full C++ runtime stages.
The OS consumes the prepared common sources and measured stage artifacts.
These interfaces still require actual end-to-end build and target checks;
a runtime stage is not a completed SDK, an execution result, or an ABI
compatibility claim.
## Bootstrap order

The first LLVM SDK cannot require an existing final LLVM SDK. Its producers
run in this order:

1. Prepare the limited EmberBSD base headers with the native OS
   [`bootstrap-headers` operation](https://github.com/oxtech-ember/EmberBSD/blob/main/tools/docs/cross-build.md#headers-and-crt-for-runtime-bootstrap)
   and prepare the common LLVM sources. The OS requires the canonical prepared
   libedit source and excludes the old compiler runtime headers. A builtins-only
   stage consumes these actual inputs without an application sysroot receipt.
2. Build PIC static libunwind with the common recipe. The base OS can consume
   that archive while building its libc.
3. Use the resulting base headers, libc and CRT to build shared libunwind,
   libc++abi and libc++. Keep the base input tree stable during this operation.
4. Build the complete application sysroot against the full runtime stage.

The OS owns crt0, crti, crtn, crtbegin and crtend. The common runtime producer
does not replace them with objects from another OS. The OS `bootstrap-crt`
operation installs the limited headers and builds only the OS CRT objects;
it may run before builtins or libunwind because it does not link a target
executable or shared library. These operations do not create a full base or
application sysroot. Their control-flow and make-metadata checks do not claim
actual compilation with the selected native prefix. Compiler-rt builtins must
be selected through the matching Clang NetBSD driver in its normal library
ordering; placing an archive before driver-added C++ libraries is insufficient.

The OS inputs are `EMBER_LLVM_SOURCE` for prepared common sources and
`EMBER_LIBUNWIND_ARCHIVE` for the preliminary stage archive. The SDK selects
them for the base build, replacing the bundled compiler-rt and libunwind inputs.
Both the C base and final build use `EMBER_EXTERNAL_LLVM_RUNTIME` and the
manifest-derived `EMBER_LLVM_RESOURCE_DIR`, with runtime phases `bootstrap`
and `full` respectively. Compiler resource headers remain separate and match
the selected native Clang. The application sysroot and release builders invoke
these stages; accepting their outputs still requires actual links and target
execution.
## Intermediate static C foundation

`build-sysroot.py --c-foundation` stops after headers, the common builtins and
PIC static libunwind stage, and the OS `bootstrap-c` operation. It supplies
an intermediate C foundation, not an application SDK, distribution, image, or
target execution result. A matching OS revision must provide `bootstrap-c`.
The operation uses static, non-PIE OS configuration and keeps its objects and
stages distinct from the complete SDK. `riscv32` currently selects only this
intermediate route; its ABI is little-endian RV32 soft-float `ilp32`.
Select `--target earmv7hf --c-foundation` for the ARMv7 hard-float ABI.
This route uses ELF32 ARM EABI5 and the `armv7--netbsdelf-eabihf` triplet.
The SDK checks the ELF header and explicit file-scope `Tag_ABI_VFP_args` values
in every CRT and static archive member. An object can omit the attribute.
The header alone cannot establish its floating-point calling convention.
Check scalar floating-point calls across separately compiled C files when
qualifying a target compiler and its linked programs.
The target's startup, filesystem and physical execution remain separate work.

For a small static appliance such as ESP-Mosaico, add `--no-jemalloc` to
`--c-foundation`. This passes `USE_JEMALLOC=no` to the OS and links libc
with its BSD page-and-bucket allocator (phkmalloc). The SDK uses separate
default object, stage and runtime directories for the selection. If passing
explicit `--llvm-objects`, `--llvm-stages` or `--tools`, give this build
its own directories. A build without the option follows the OS default.
Link each static consumer against the selected base sysroot. Programs that
call jemalloc-specific interfaces such as `mallctl` require the jemalloc
foundation. The compact allocator supports over-aligned allocations used
by the BSD ACL interfaces.

The additive `application_toolchain.clang_c_foundation_commands` and
`bind_clang_c_foundation_commands` API binds C target commands to this explicit
result. `FOUNDATION_TOOLCHAIN_API` identifies the interface version. The
result selects one concrete base sysroot and runtime stage; callers must pass
that same base sysroot, and the binding rejects a different path or mismatched
runtime manifest. A producer that installs ABI-compatible base libraries into
a separate root can pass that root as the compiler sysroot and name the
original base with the optional `runtime_base` argument to the C-foundation
binding. The runtime base must still match the selected result; compiler-rt and
libunwind come from its original runtime stage. This does not impose a second
inventory or archive-receipt gate on ordinary OS installation and package
outputs. It remains a C-only package-tool input, without C++ headers or runtime,
and is not a portable full application SDK. The ordinary
`clang_application_commands` path continues to select a complete application
runtime.
