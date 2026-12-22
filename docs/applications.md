# Build and run an application

[Install the SDK](bootstrap-client.md) or use an existing prefix.
Run `ember-sdk app --help` to check the available commands.

## Use the published client

Use the bootstrap client when it supports your workflow.
If application commands are missing or the client cannot use the current Ports contract,
fetch the signed client for your host. On Darwin arm64, set `sdk` to the installed prefix.
The installed client verifies the archive. This leaves the installation intact.

```sh
sdk="$HOME/EmberSDK"
client_dir=$(mktemp -d "$HOME/ember-client.XXXXXXXX")
client="$client_dir/ember-sdk.pyz"
"$sdk/bin/ember-sdk" fetch-artifact --artifact bootstrap-darwin-arm64-client --output "$client"
ember_sdk() { "$sdk/bin/python3.15" -IBS "$client" "$@"; }
ember_sdk app --help
```

Use `ember_sdk` in place of `ember-sdk` below for this shell session.
The archive uses the SDK that supplies its Python interpreter.
Use `--config /path/to/client.json` before `app` to select a [configured provider](sdk-client.md).

## First build

Start with a Python application if you have only the bootstrap.
In an empty directory, run these commands.

```sh
ember-sdk app init --target aarch64 --name hello --backend python
ember-sdk app build
```

For a compiled application, use an SDK with a matching host toolchain and target sysroot.
A fresh bootstrap has no Clang. Check `ember-sdk plan --set sdk-c --target aarch64` before you rely on the binary channel.
If the set is empty or the plan lists `build_roots`, use a [configured Ports provider](sdk-client-packages.md)
with the required build tools or an existing development SDK.
A successful plan alone does not install the tools.

Start a CMake project in another empty directory. For a different build system,
select `--backend meson`, `--backend cargo` or `--backend go`.

```sh
ember-sdk app init --target aarch64 --name hello
ember-sdk app deps
ember-sdk app build
```

In an existing project, `init` detects the build file and adds only `ember-app.json`.
Specify `--backend` if the project contains several build files.
Use `--name` for the executable. Commit the manifest and source files.
The SDK keeps local work in `.ember-build`.

```json
{"name":"hello","target":"aarch64","backend":"cmake","packages":[]}
```

Add versionless Ports roots with `--package archivers/bzip2` or edit `packages`.
Use `@native` for host tools. Select a target repository for target packages.
Run `app deps` on a writable SDK when you change the SDK, target, tools or package selection.
It checks package paths once per selected database, including the Rust target library for Cargo.
It installs missing tools and selected packages. With a configured source provider,
it [selects published dependencies](sdk-client.md) before building missing packages.
A published library does not pull in tools needed only to compile that library.
Keep this step outside the edit loop.

## Prepare external modules

For Cargo or Go, install the SDK language tools first.
Run `ember-sdk app vendor` from the project root with network access.
Use a current `Cargo.lock` or `go.mod` and `go.sum`.
Run the same command after you change dependencies. The SDK prepares a new tree
and swaps it with `vendor/` only after the tool succeeds. Use a real directory.
The SDK keeps **one** previous tree in `.ember-build/vendor.previous` until the next refresh.
Keep your own changes in source control. A failed fetch keeps the active tree.

Go reads the original project, including relative module replacements.
Only `go.mod` and `go.sum` are copied for the resolver. If Go changes either file,
update the lock data before you retry. Cargo uses `--locked`.
Builds and tests use local dependencies and wait for any active refresh.

## Package Python resources

The zipapp preserves project-relative paths for sources, JSON, templates and binary data.
Read package data with `importlib.resources`. Keep secrets outside the project.
The SDK skips version control data, virtual environments, caches, build output,
`.local`, `.env` files, bytecode and other zipapps. It skips directory links and links outside the project.
It does not apply `.gitignore` as an archive filter.

## Edit and check

```sh
ember-sdk app build --explain
ember-sdk app test
ember-sdk app release
```

For repeated builds from an SDK checkout, let Python cache imported modules.

```sh
"$sdk/bin/python3.15" -IS "$checkout/scripts/packages.py" --config "$config" app build
```

Add `-B` to suppress cache writes. Both modes check tools and package inputs before they run Ninja.
A local sysroot reuses its compiler commands until the inputs or the SDK driver revision change.

To measure local changes, use a prepared CMake SDK and sysroot. Run from the SDK checkout.

```sh
"$sdk/bin/python3.15" -IS tests/measure_app_build.py --config "$config" --target aarch64
```

The test creates two temporary projects. It reports the median of five separate client runs per case.
It checks which objects Ninja updates after each edit. Setup and inspection time stay outside the measurement.
Compare runs on the same idle host with a warm compiler cache.

Builds use local inputs and the [shared CPU budget](build-profile.md#build-the-profile).
Use `--jobs` to limit a command. Keep dependency downloads out of project configuration.
Tests and releases include test programs. Release uses a separate output directory.
[Publication and signing](distribution.md) are separate operations.

| Backend | Project and checks |
| --- | --- |
| CMake | `CMakeLists.txt`. Build the named Ninja target. Test and release build the default targets and run CTest. |
| Meson | `meson.build`. Use the SDK cross file and Ninja. Test and release build the default targets and run Meson tests. |
| Cargo | `Cargo.toml` and `Cargo.lock`. Use offline crates, Rust and the target standard library. Compile target tests with `--no-run`. |
| Go | `go.mod` and a main package at the root. Use pure Go and vendor external modules. Compile root tests with `go test -c`. |
| Python | `__main__.py`. Package sources and resources. Run host unittest discovery in `tests/`. Install Python 3.15 on the device. |

Go and Cargo target `aarch64` and `amd64`. Cross-compiling a test does not execute it.
For CMake and Meson, put the executable in the top build directory.
Include separate test programs in the default build. Use host checks or an explicit target runner.
CMake writes `.ember-build/aarch64/debug/compile_commands.json` for editors.

The SDK configures ccache automatically for CMake and Meson.
The SDK shares the 20 GiB Ports cache with a separate namespace per application target.
If the SDK cache is read-only, builds use `.ember-build/cache`.
Set `EMBERBSD_CACHE_ROOT` to select a different writable volume.

## Run on a device

```sh
export EMBERBSD_DEVICE=user@board.local
ember-sdk app run
ember-sdk app run -- --help
ember-sdk app symbolize 0x201234
```

Use `--device user@board.local` to override the destination.
[SSH transport](app-device.md) reuses the connection and sends changed blocks when possible.

## Diagnose a device failure

Use `app run` to reproduce the failure. Keep the exact ELF file and debug symbols.
Pass the reported addresses to `app symbolize` before you rebuild the executable.
This resolves addresses locally. The supported workflow ends at symbolization.
Interactive debugging on the board is outside the SDK scope.
There is no `app debug` command. The Ports GDB recipe disables `gdbserver`.
