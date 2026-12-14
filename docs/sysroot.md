# Build an EmberBSD sysroot

Use `build-sysroot.py` to build target headers, CRT, libraries, loader, and the selected compiler runtime. This procedure describes a build artifact; it does not install a system on a board.

Start with the required inputs, then plan and run the build. Check and transfer the completed output with the final page.

<a id="required-inputs"></a>
[Required inputs](sysroot-inputs.md#required-inputs) — Select host tools, source checkouts, compiler, and runtime inputs.

<a id="prepared-sources"></a>
[Prepared sources](sysroot-inputs.md#prepared-sources) — Plan, prepare, and verify shared source inputs.

<a id="preflight-and-plan"></a>
[Preflight and plan](sysroot-build.md#preflight-and-plan) — Check the target, destination, build context, and reuse options.

<a id="repeated-input-checks-within-one-run"></a>
[Repeated input checks within one run](sysroot-build.md#repeated-input-checks-within-one-run) — Understand which inputs are checked once and reused during a run.

<a id="recorded-producer-sequence"></a>
[Recorded producer sequence](sysroot-build.md#recorded-producer-sequence) — Follow the OS and Ports producer order.

<a id="output-and-acceptance"></a>
[Output and acceptance](sysroot-acceptance.md#output-and-acceptance) — Review recorded outputs, target checks, and transfer steps.
