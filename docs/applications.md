# Build and run an application

Use `ember-sdk app --help` to check your client. [Install the SDK](bootstrap-client.md) first.
Version 0.27 lacks `app`. You can run a newer client beside it.

## Use the source client with an installed bootstrap

Use a fresh output file. The archive uses the SDK of the Python interpreter that starts it.
It leaves the installed client intact. Remove the archive to stop using it.

```sh
git clone --depth 1 https://github.com/oxtech-ember/EmberBSD-SDK.git
sdk=/opt/emberbsd
client=$PWD/ember-sdk-dev.pyz
"$sdk/bin/python3.15" -IBS EmberBSD-SDK/scripts/package-client.py --bootstrap --output "$client"
ember-sdk() { "$sdk/bin/python3.15" -IBS "$client" "$@"; }
ember-sdk app --help
```

To use an existing [configuration](sdk-client.md), run
`scripts/packages.py --config /path/to/client.json app …` with the SDK Python.
Use the configuration to select a source provider or a separate target repository.

## First build

In an empty project directory, select a target. The default example uses CMake.
Add `--backend meson`, `--backend cargo`, `--backend go` or `--backend python` for another example.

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
{"name":"hello","target":"aarch64","backend":"cmake","packages":[],"ccache":false}
```

Add versionless Ports roots with `--package archivers/bzip2` or edit `packages`.
Use `@native` for host tools. Select a target repository for target packages.
Run `app deps` on a writable SDK after changing dependencies.
It installs missing tools and selected packages. With a configured source provider,
it [selects published dependencies](sdk-client.md) before building missing packages.
A published library does not pull in tools needed only to compile that library.
Keep this step outside the edit loop.

## Edit and check

```sh
ember-sdk app build --explain
ember-sdk app test
ember-sdk app release
```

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
| Python | `__main__.py`. Package Python sources in a zipapp. Run host unittest discovery in `tests/`. Install Python 3.15 on the device. |

Go and Cargo target `aarch64` and `amd64`. Cross-compiling a test does not execute it.
For CMake and Meson, put the executable in the top build directory.
Include separate test programs in the default build. Use host checks or an explicit target runner.
CMake writes `.ember-build/aarch64/debug/compile_commands.json` for editors.

For CMake or Meson, use `--ccache` during initialization or set `ccache` to true.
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
[SSH transport](app-device.md) sends a changed executable once and reuses the connection.
Resolve ELF addresses locally with the matching debug build. Remote debugging requires a separate target debugger.
