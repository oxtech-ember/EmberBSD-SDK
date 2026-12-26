# Check a kernel and its runtime

Run this command from the SDK source tree after a [profile build](build-profile.md).
It checks one target per invocation. You can run both targets in parallel.
The command builds selected OS components and boots one isolated QEMU guest.
It does not install packages, change the base directory or publish a release.

## Inputs

Use one EmberBSD 11.2 build for the kernel, native OS tools, sysroot and sets.
The source tree must include the current loader and string tests.

- Set `sdk` to the host SDK with Python, mksh and QEMU. AArch64 also needs the QEMU EDK2 firmware.
- Set `src` to the EmberBSD source tree. Set `tools` to the OS tools directory
  that contains `bin/nbmake-amd64` or `bin/nbmake-evbarm` and the image tools.
  The make wrapper must still reference its target sysroot.
- Set `base` to an extracted system root with `etc`, `dev/MAKEDEV`, the system
  programs and the boot files in `usr/mdec`. Use the matching base and etc sets.
- Set `kernel` to the uncompressed kernel ELF. Use GENERIC for amd64 or
  EMBER64 for AArch64. The kernel must support the test module.
- Use a separate writable `work` directory outside the inputs. Use paths
  that the OS makefiles accept.

```sh
"$sdk/bin/python3.15" scripts/check-os.py --target amd64 \
    --host-prefix "$sdk" --source "$src" --tools "$tools" \
    --root "$base" --kernel "$kernel" --work "$work"
```

For AArch64, select `--target aarch64` and its matching inputs.
The default job budget uses the available CPUs. Use `--jobs` to share
capacity across concurrent builds.

## Result

The runner builds libc, libm, the dynamic loader, ATF programs, helper
libraries and the affinity test module. It copies the results to a private
guest root. QEMU uses two virtual CPUs, software emulation and no network.
Each ATF case has a separate directory and a timeout. A skip fails the run.

The 36 core checks cover time counters, dynamic loading, address resolution,
memory mapping, dual-stack sockets, scheduling, floating point, string bounds,
timers and tmpfs writes. Four more cases compare string operations to reference
models at guarded page boundaries. One verifies the first lazy call with
integer and floating-point arguments. All 41 checks must pass in order.

Read `$work/<target>/result.json` for the passed cases and elapsed seconds.
On failure inspect `build.log` and, after boot, `console.txt` in that directory.
A repeat removes the previous result before it starts. The command removes
the guest disks and keeps the build objects for the next run.
Use a new work directory after a change to the toolchain or source location.
Rebuild the kernel separately after a kernel change.

Guest timings include emulation. Measure native CPU performance on the target.
