# Build a CMake application

Use a client that lists `app` in its help. An older installed client needs an
update. From an SDK checkout you can use the selected SDK Python to run
`scripts/packages.py --config /path/to/client.json app ...`.
See [client configuration](sdk-client.md) and [compiler commands](application-toolchain.md).

## First build

In an empty directory, run these commands. For an existing CMake project,
use its root and specify the executable target with `--name`.

```sh
ember-sdk app init --target aarch64 --name hello
ember-sdk app deps
ember-sdk app build
```

The first command creates `ember-app.json`. In an empty directory it also
creates a small C example and a CTest check of the target ELF header.
It leaves an existing CMake project intact. Commit the project files.
Keep the generated `.ember-build` directory local.

```json
{
  "name": "hello",
  "target": "aarch64",
  "packages": [],
  "ccache": false
}
```

- Use one CMake executable target. The default name comes from the directory.
  Put the executable at the top of the CMake binary directory for device commands.
- Add versionless Ports roots with `--package archivers/bzip2` at initialization
  or edit `packages`. Add `@native` to host generators. Select a matching target
  repository in the client configuration for target packages.
- Run `app deps` after a dependency change. The SDK checks the local inventory first.
  It uses the existing binary-first
  installer for the SDK C/C++ tools, CMake, Ninja, pkgconf, the selected packages
  and a missing sysroot. A configured source provider can build missing packages.
  Skip this step if the components are present. Use the normal SDK update
  procedure to change versions.
- Use `--ccache` or set `ccache` to true to reuse previous compilations.
  This helps when you switch revisions. A cache miss can cost extra time.

## Edit, build and test

```sh
ember-sdk app build
ember-sdk app build --explain
ember-sdk app test
ember-sdk app release
```

A build uses local tools and the selected sysroot. It does not query a catalog,
walk Ports or run tests. Keep project configuration offline too. Select dependencies
from Ports instead of downloading source trees in CMake.

The SDK checks local input identities before reusing CMake state. Ninja tracks
project files, headers and link inputs. Its explanations include the files
that caused each rebuild. The SDK shares the [automatic CPU budget](build-profile.md#build-the-profile) across builds.
Use `--jobs N` to limit an invocation. CMake generates
`.ember-build/aarch64/debug/compile_commands.json` for an editor.
Point your editor at the directory for your target.

The SDK passes selected Clang arguments directly to C and C++ object compilation.
Compiler checks and links use the SDK driver. This keeps the target runtime
policy and shared link memory limits. CMake searches for headers, libraries
and packages in the target root. Host programs come from the SDK.

`app test` builds the debug target and runs CTest. Supply host checks or an
explicit cross-execution adapter for tests that run target code.
`app release` uses a separate Release directory, runs CTest and checks the target
ELF. Both commands report an empty test suite as an error. Publishing and signing
a package use the [distribution procedure](distribution.md).

## Run on a device

```sh
export EMBERBSD_DEVICE=user@board.local
ember-sdk app run
ember-sdk app run -- --help
ember-sdk app debug
ember-sdk app symbolize 0x201234
```

Use `--device user@board.local` to override the environment for one invocation.
The device needs compatible target libraries. Only a changed executable needs an
upload. Debugging needs GDB in the SDK and a compatible gdbserver on the device.
Use `symbolize` locally with the matching debug executable and ELF addresses.
Read [device access and debugging](app-device.md) before the first connection.
