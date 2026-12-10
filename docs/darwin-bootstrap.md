# Configure the first Darwin Ports prefix

`scripts/prepare-darwin-bootstrap.py` writes an ordinary MAKECONF for Darwin arm64.
It selects explicit initial tools before the final Ports prefix exists.
It needs no tool descriptor, producer receipt, inventory hash, or independent admission.
The current exported Ports profile owns package options, dependencies, and tool handoff.

First prepare the pkgsrc export using the Ports [Darwin profile](https://github.com/oxtech-ember/EmberBSD-Ports/blob/main/profiles/development-toolchain/darwin-bootstrap.md).
It describes the pkgsrc export stage.
Use the common Clang, LLVM, and LLD recipes and their complete Darwin patches.
The default family is `clang`. `--compiler-family gcc` selects the GCC alternative explicitly.

## Explicit inputs

Pass every tool as `--tool ROLE=/absolute/executable`.
Repeated `--tool-root` options name the initial installations that contain these tools.
Tools and their script interpreters must resolve inside those roots and match the host CPU.
Executable aliases retain their invocation spelling.
No missing command is found through the ambient PATH.

Required command roles are `cc`, `cxx`, `cpp`, `make`, `sh`, `as`, `ld`,
`dsymutil`, `ar`, `ranlib`, `nm`, `strip`, `uname`, `pkg_info`, `pkg_admin`,
`pkg_add`, `pkg_create`, `od`, `lipo`, and `otool`.
The three Mach-O tools resolve runtime imports structurally, including
`@rpath` and `@loader_path`, before library checks and package `REQUIRES` are
written. They are explicit initial inputs; no ambient tools are substituted.
The selected Ports profile supplies its additional early utility roster.
The result prints these required roles and every selected role.
Later recipes can require more tools. Their normal pkgsrc checks remain active.
Declare those tools explicitly, or select their shared source providers with `--source-tool ROLE`.
Only the profile's missing `gzip`, `gunzip`, and `gzcat` providers default to source builds.

On a fresh macOS host, select these initial providers:

- Command Line Tools: `clang` for `cc`, `cxx` and `cpp`, `as`, `ld`, `dsymutil`,
  `ar`, `ranlib`, `nm`, `strip`, `lipo`, `otool`, `install_name_tool`,
  `libtool` as `libtool_darwin` and `llvm-readtapi` as `llvm_readtapi`
  (CMake requires the TAPI tool).
- The exported pkgsrc bootstrap prefix: `bmake` as `make`, and `digest`.
- The binary SDK bootstrap prefix: `mksh` as `sh`, `nbsed` as `sed`, `nawk` as
  `awk`, `xz`, `xzcat` and the four package tools.
- `/usr/bin`, `/bin` and `/usr/sbin`: the remaining parse-time utilities.
- `--source-tool` for the build tools that the closure declares: `bash`,
  `bsdtar`, `gtar`, `nroff`, `perl`, `pkg-config`, `install-info`, `makeinfo`,
  `gm4`, `bison`, `bison-yacc`, `yacc`, `flex`, `cmake`, `cpack`, `itstool`,
  `gs`, `openssl`, the autotools (`autoconf`, `autoheader`, `autoreconf`,
  `automake`, `aclocal`) and the gettext tools (`gettext`, `msgfmt`,
  `msgmerge`, `xgettext`).
- `--source-tool fetch` and `--source-tool patch`: the shared recipes build
  the fetch client and nbpatch, the pkgsrc patch tool.

Do not select a GNU make. The renderer always declares `gmake` a source
tool, so every recipe that uses GNU make depends on the Ports `devel/gmake`
and runs `PREFIX/bin/gmake` in the same build. The Command Line Tools GNU
make 3.81 cannot evaluate the gettext 1.0 catalog rules, and the renderer
rejects a `gmake` role.

Use repeatable `--cc-arg`, `--cxx-arg`, and `--cpp-arg` options for complete compiler arguments.
Use `--cc-arg=-OPTION` when an argument starts with a dash.
Keep the actual `-B`, specs, native ABI, and deployment arguments in their original order.
`--ldflag` adds a selected link-only argument. It does not change compiler arguments.
The renderer checks executable paths and CPU. It does not query compilers or compile probes.
The caller must select complete native compiler commands, including their driver routes.
It emits `EMBERBSD_COMPILER_FAMILY` and generic `EMBERBSD_DARWIN_*` tool variables.

For Clang, put a link-only `--ld-path=/absolute/linker` argument between
`--start-no-unused-arguments` and `--end-no-unused-arguments`.
This keeps the selected linker for link commands. Compile-only configure probes
can then use `-Werror` without rejecting that intentionally unused linker argument.
Keep the scope limited to that argument. Do not disable the warning category
or the package's compiler checks.

`--makefiles` selects the complete initial system-makefile tree.
Its `sys.mk` must select the same shell with `.SHELL: name=sh path=/absolute/shell`.
Use the common Ports [make binding](https://github.com/oxtech-ember/EmberBSD-Ports/blob/main/profiles/common-build-tools/bootstrap/README.md).
For the makefiles installed by the pkgsrc bootstrap, bind the selected shell:

```sh
cp -Rp /absolute/seed/share/mk /absolute/bootstrap-work/bound-mk
mv /absolute/bootstrap-work/bound-mk/sys.mk /absolute/bootstrap-work/bound-mk/sys-upstream.mk
sed 's|@QUALIFIED_SH@|/absolute/host-pkg-llvm/bin/mksh|' \
  /absolute/EmberBSD-Ports/profiles/common-build-tools/bootstrap/sys.mk.in \
  > /absolute/bootstrap-work/bound-mk/sys.mk
```
No historical binding receipt is required. Keep the upstream rules and include tree intact.
The emitted bmake command retains `-m`, `SHELL`, and `MAKECONF`.

`--macos-sdk` supplies native ABI headers and libraries, including `SDKSettings.plist`
and `usr/lib/libiconv.tbd`. It supplies no build executable.
The renderer reads host OS facts and that SDK version directly.

## Write and use the configuration

Start with the explicit tool selections in shell arguments. For example:

```sh
set -- --tool cc=/absolute/initial/llvm/bin/clang \
       --tool cxx=/absolute/initial/llvm/bin/clang++ \
       --tool cpp=/absolute/initial/llvm/bin/clang-cpp
# Append --tool ROLE=/absolute/path for each remaining required and selected role.
# Append the actual compiler argument words; do not replace a bound command with its first word.

/absolute/control/python3.15 -B scripts/prepare-darwin-bootstrap.py \
  --sdk-source /absolute/EmberBSD-SDK \
  --tool-root /absolute/initial --tool-root /absolute/initial-utilities \
  --pkgsrc /absolute/pkgsrc --makefiles /absolute/initial-mk \
  --macos-sdk /absolute/MacOSX.sdk --deployment 15.0 \
  --prefix /absolute/host-pkg-llvm --pkgdb /absolute/host-pkg-llvm/pkgdb \
  --work-root /absolute/bootstrap-work \
  --distfiles /absolute/distfiles --packages /absolute/packages \
  --output /absolute/bootstrap-work/mk.conf \
  --utility-bin /absolute/bootstrap-work/tools \
  --link-python /absolute/initial/bin/python3.15 \
  "$@"
```

Create the work directory and output parents first. Paths must exclude whitespace and make metacharacters.
The MAKECONF and utility mapping stay inside the explicit work directory.
The prefix, package database, distfiles, and packages retain their separately selected paths.
The renderer writes only the configuration and utility mapping.
It does not install packages, alter the selected tools, or execute make.
Rerunning replaces the configuration atomically and adds newly selected utility roles.
Existing roles must remain selected with the same targets; conflicts fail without changing the mapping.

The command prints the exact `initial_command` and its environment as JSON data.
This is an invocation description, not a receipt.
If a compatible bmake closure is not installed, run that command with the
returned environment and ordinary process failure handling. It builds and installs
`devel/bmake` and its dependencies through the shared recipes. If the first
pkgsrc bootstrap already installed compatible bmake, makefiles and mksh, reuse
them instead. A prefix installed from an earlier binary SDK can hold a package
older than the Ports profile requires: `bootstrap-mk-files` without the Darwin
builtin helper, or `pkg_install` below the revision the foundation pins.
A dependency install does not upgrade an installed package; `pkg_add` stops
with `A different version of ... is already installed`. Replace each such
package first using its ordinary recipe and the returned environment, for example
`bmake ... -C /absolute/pkgsrc/pkgtools/pkg_install replace`. Follow the Ports
[make handoff](https://github.com/oxtech-ember/EmberBSD-Ports/blob/main/profiles/common-build-tools/bootstrap/README.md#make-handoff).

The returned environment sets `PATH_SEPARATOR` to the native Python `os.pathsep`.
Autoconf must not discover it by running a shell from `/bin`.
The utility mapping contains only explicit selected utility links.
It excludes raw compiler and make names whose plain links would lose command arguments.

Use the resulting bmake, makefiles, and mksh for the remaining closure.
If the native package closure needs gettext, first run the Ports
[plain-to-full gettext sequence](https://github.com/oxtech-ember/EmberBSD-Ports/blob/main/profiles/development-toolchain/darwin-bootstrap.md#first-tools)
with those selected tools and the same prefix. The sequence avoids the
gettext/GLib dependency cycle and retains an already installed full package.
Then build the remaining closure:

```sh
/absolute/host-pkg-llvm/bin/bmake \
  -m /absolute/host-pkg-llvm/share/mk \
  SHELL=/absolute/host-pkg-llvm/bin/mksh \
  MAKECONF=/absolute/bootstrap-work/mk.conf \
  EMBERBSD_DARWIN_BOOTSTRAP=yes -C /absolute/pkgsrc/lang/clang build install
```

Retain the returned utility PATH and selected environment for this command.
The Ports profile owns the later make, shell, and gzip transitions.
`--jobs` sets positive package build parallelism. Its default is the CPU count
available to the process (`os.process_cpu_count()` when available, otherwise
Linux affinity or `os.cpu_count()`). `--jobs 1` selects a serial build. The
resolver does not sample current load or free memory.
`--cpu-budget` defaults to that job count and must be at least `--jobs`.
For parallel builds, including the default, also select `--link-python`. The
Python executable must belong to a declared tool root.
The selected Python and the SDK link launcher hold one host link slot per
concurrent heavy link; see [link-launcher](link-launcher.md). For example,
provide `--link-python /absolute/host-pkg-llvm/bin/python3.15`.

The renderer uses this SDK's existing `scripts/link-launcher.py` service.
It persists the CMake command list, and the GCC command prefix when GCC is
selected, in mk.conf with the job count and CPU budget. This is necessary
because recursive dependency/barrier invocations can discard outer command
overrides. Adding `MAKE_JOBS=18` only to the outer make is insufficient.
`--tool-phase` forwards the profile's
`initial` or `full` choice; the default is `full`. It does not change package checks.
The normal recipe still performs compiler configuration, build tests, and installation checks.

`tests/darwin-makeconf-parallel.py --make /absolute/bmake --shell /absolute/mksh
--pkgsrc /absolute/exported-pkgsrc` evaluates the real exported profile and
pkgsrc barrier with a temporary leaf fixture. Its negative control loses an
outer job override with the old serial configuration; the persisted configuration
retains jobs, budget and launcher in the recursive leaf. No package or compiler runs.

Once the native Ports tools are installed, use [host prefix selection](native-toolset.md).
Configuration success does not claim a compiler build, runtime check, or complete package graph.

## Explicit SDK metadata

`emberbsd_sdk.darwin_sdk` provides `DARWIN_SDK_API = 1` and
`read_metadata(macos_sdk, xcode_version_plist=...)` for native build consumers.
Both inputs must be absolute paths. The reader accepts an SDK directory alias,
then checks the canonical root. SDK metadata links cannot leave that root.

```sh
python3 scripts/darwin-sdk.py \
  --macos-sdk /absolute/MacOSX.sdk \
  --xcode-version-plist /absolute/SelectedXcode.app/Contents/version.plist
```

The JSON result contains `sdk_path`, `sdk_version`, `sdk_name`, `sdk_build`,
`xcode_version`, `xcode_build`, and SHA256 values for the three input plists.
The reader uses `SDKSettings.plist`, the SDK's
`System/Library/CoreServices/SystemVersion.plist`, and the explicit Xcode
version plist. It requires matching macOS SDK version fields and rejects
missing or malformed values. Version strings retain their declared form.
Consumers own build-system-specific formatting, such as Chromium's DTXcode.

This operation does not execute `xcrun`, `xcodebuild`, or another tool. It does
not discover a compiler. Select native Clang and LLVM tools through the common
native prefix API. The metadata describes the selected Darwin ABI inputs;
it does not qualify a package or target sysroot.
