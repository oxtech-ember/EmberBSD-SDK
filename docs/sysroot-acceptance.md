# Check and transfer a sysroot

## Output and acceptance

A completed build records source pins, tool/runtime identities, actual commands,
file/link inventory and SHA256 values. It checks required headers, CRT,
libraries and loader, target ELF architecture, and contained relative links.
An error retains an explicit incomplete state and its evidence; a previous
artifact does not become the result of that failed build.

Sysroot builds select `MKREPRO=yes` and pass `MKREPRO_TIMESTAMP` from the
selected OS commit time. The OS build maps the source and object roots to
`/usr/src` and `/usr/obj`. It maps the prepared libedit, libevent, libarchive
and LLVM sources to `/usr/src/external/NAME`, and the staged runtime to
`/usr/pkg/llvm` or `/usr/pkg/gcc16`. Ports maps the LLVM runtime phases to the
same roots. Shipped files then contain no build-host paths, and the output
does not depend on the directory layout of the build host. See the OS
[reproducible path rules](https://github.com/oxtech-ember/EmberBSD/blob/main/tools/docs/cross-build.md#reproducible-debug-paths).

The sysroot builder waits up to 120 seconds for a complete empty producer
session snapshot on Darwin. Unrelated host process churn can make a shorter
snapshot inconclusive. The builder still quarantines the object contexts if
it cannot prove drainage; it never treats an uncertain snapshot as empty.

A successful builder result qualifies a build artifact. Target execution,
loader/runtime behavior, package closure and physical hardware remain separate
checks. Run the producer's prebuilt consumers on the selected EmberBSD target.
Record target-check results from execution of the producer's prebuilt consumers on the selected EmberBSD target.

Use [sysroot transfer](sysroot-transfer.md) to export this completed output and
restore a pinned copy into a new local directory on a developer host.
A releasable SDK also needs the [distribution checks](distribution.md), including
host-platform and relocation acceptance. The initial workspace tests do not
establish a complete sysroot build on every advertised future platform.

For a reviewed, compatible change to target ELF object tools, an experienced
developer can bind an explicit one-run transition to the saved object context
and the selected tool, for example `--compatible-target-tool
objcopy:OLD_SHA256:NEW_SHA256`. The role must be `objcopy` or `strip`; repeat
the option for both when needed. The SDK compares both digests and keeps every
other compiler, path, ABI and object input strict. This is an explicit
developer assertion, not automatic proof that tool outputs are equivalent.
