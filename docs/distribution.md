# SDK and binary package distribution

A [signed release](signed-releases.md) binds the inventory, package
signatures and replay-protected channel pointer. Maintainers publish it to
[S3](s3-distribution.md). The [bootstrap installer](bootstrap-client.md)
installs the SDK client on a supported host. The [SDK client](sdk-client.md)
reads the signed catalog over HTTPS, installs compatible packages and target
sysroots, and delegates missing package roots to Ports when source inputs are
configured. The [binary catalog](binary-catalog.md) supplies package runtime
closures for binary installation without a source checkout or bmake.

The [sysroot transfer commands](sysroot-transfer.md) export and import a
completed builder output with pinned hashes and portable provenance. For binary distribution,
the signed inventory identifies the target sysroot. Qualify the compiler
and sysroot together for each declared host and target.

## Keep the workspace and release separate

The shared workspace includes incremental object files and native build trees.
They can contain absolute source paths and host configuration. They are useful
for development reuse but are not automatically portable release inputs.

A redistributable SDK should contain the selected target headers, CRT,
development libraries and metadata; its supported host tools and selected
Clang/LLVM compiler, or explicit GCC platform compiler; licenses; and
authenticated build and compatibility receipts.
Package the required target runtime through its declared owner. Keep target
compiler executables out of a runtime-only package.

Do not distribute local credentials, private application files, installed
package databases from unrelated systems or arbitrary build caches as SDK data.

## Bind an SDK to a package cohort

Use the [source version and release-tag procedure](release-tags.md) to prepare
`EMBER_VERSION` before building. After the selected checks, create matching
`emberbsd-<version>` tags in OS, Ports, and SDK. Tags bind source identities.
They do not themselves publish or qualify a binary SDK.

Before publication, record:

- SDK format/version, target architecture and exact GNU triplet.
- Build-host operating system and architecture, with actual validation results.
- Full OS, Ports and SDK source commits and recipe/configuration hashes.
- Compiler family and compiler, linker and binary-tool identities, hashes
  and configuration.
- EmberBSD seed/sysroot provenance and the selected runtime provider.
- Package-profile identity and hashes of the matching binary packages.
- Output inventory, file/link hashes, licenses and relocation rules.
- Link, loader, runtime and representative consumer checks.

A package version alone is insufficient. The SDK and package cohort must agree
on headers, symbols, SONAMEs, target ABI and the supported build configuration.
Runtime and developer payloads need separate ownership even when they reuse
one compilation.

## Qualify relocation and host platforms

Test a copied SDK at a different absolute path on each declared host platform.
Check compiler subprocesses, linker scripts, CMake/pkg-config metadata, native
generators and runtime searches. Build and execute the resulting consumers on
the selected EmberBSD target. Compile success does not establish execution.

### Use one bootstrap layout

The [Darwin installer](bootstrap-client.md) accepts an explicit destination.
The destination changes only the root. A signed bootstrap and a copy of installed tools use
the same `share/emberbsd/bootstrap.json` manifest, client launcher and binding
code. Only a fresh installation runs package hooks. The client records the new
prefix after it updates the text index, Python caches, checksums and pkgdb.
It skips these operations on subsequent starts at the same path.

Stop all users of a prefix before moving it. Keep the original available
until the new location passes validation. For a bundle with this client,
copy the initialized prefix to a new location and run
`bin/ember-sdk installed` there before you run other commands. For a client bound to a fixed path, see the
[recovery procedure](bootstrap-client-maintainers.md).
Use the preparation step below to package the current client and
normalize an existing compiler installation. A local copy has no release
signature of its own.

### Prepare installed tools

Use a trusted, initialized native prefix with a complete package database.
Keep the source checkout, target sysroot and build trees separate. Use a
new output path that meets the
[Ports path rules](bootstrap-client.md#installation-paths).
Keep active builds and disposable `var/cache` data out of a copy.
Use `EMBERBSD_CACHE_ROOT` for a shared cache on another volume.
The local copy can include local configuration. Keep it out of release storage.

Run these commands from the SDK checkout. Set `$H` to the source prefix.
Set `$A` and `$B` to new absolute paths.
The preparation step needs Python 3.15, mksh and pkg_tools.
A Mach-O edit requires the LLVM install-name tool in the source prefix.
The full consumer probe also needs Clang, LLD and the host generators.

```sh
"$H/bin/python3.15" -IBS scripts/prepare-relocatable-sdk.py \
    --prefix "$H" --output "$A" \
    --codesign /usr/bin/codesign
cp -RP "$A" "$B"
```

For a [Linux Ports prefix](linux-bootstrap.md), use the matching SDK client
configuration and the native patchelf package. Keep the CA bundle in the
prefix. The configuration selects one Linux host repository and its pkgdb.

```sh
"$H/bin/python3.15" -IBS scripts/prepare-relocatable-sdk.py \
    --prefix "$H" --output "$A" --linux-config "$CONFIG" \
    --patchelf "$H/bin/patchelf"
cp -RP "$A" "$B"
```

The builder holds a read lock on the source package database. It copies the
installed tools and uses the same bootstrap client as the release builder.
It uses the SDK CPU budget. Use `--jobs` to override it. Mach-O loads use
`@loader_path` and local library IDs use `@rpath`. The builder signs changed
images locally. Linux ELF uses `$ORIGIN` for SDK search paths. pkg-config and
CMake use `${pcfiledir}` and `${CMAKE_CURRENT_LIST_DIR}`. Python resolves its
build variables relative to the module. The client binds literal fields
such as script interpreters and package records at the new location.

Before it publishes the output directory, preparation scans files and
symbolic links for the producer prefix. The consumer probe repeats the scan
for all `--forbid-prefix` values after initialization. Each scan reports all
offending paths. Fix an embedded path in its owning recipe. The scan belongs
to copy preparation and qualification, never to an ordinary build or startup.

### Run the consumer probe

Make both previous locations inaccessible to the probe. For example, use an
isolated runner that only mounts the new copy, checkout, platform inputs and
sysroot. Keep the shared producer available to its other users. Set `$SYSROOT`
to the EmberBSD AArch64 sysroot with the matching compiler runtime. Select
a fresh working directory outside both trees. On macOS set `$PLATFORM_SDK`
to the selected platform SDK. On Linux omit `--darwin-sdk`.

```sh
"$B/bin/python3.15" -IBS scripts/qualify-sdk-copy.py \
    --prefix "$B" --forbid-prefix "$H" --forbid-prefix "$A" \
    --work "$WORK" --sysroot "$SYSROOT" --darwin-sdk "$PLATFORM_SDK"
```

The probe initializes the copied client, checks Clang resources and invokes
LLD. It builds and runs a native CMake/Ninja consumer with the SDK LibXml2
and pkg-config zlib providers. Bison and glib-mkenums generate inputs for the
target program. A linker script supplies the object with the generated value.
Compare the SHA-256 in the JSON result with the file on the target. Execute
`$WORK/ember-relocation` there. Expect exit code 0 and
`EmberBSD AArch64 SDK relocation OK`. Record the target identity and result
separately. Repeat from a second location to test an initialized copy.

The macOS arm64 to EmberBSD AArch64 probe includes execution on hardware.
The cross-ELF tests cover Linux x86_64 and AArch64 file edits. Run the native
Linux probe on each candidate Linux host before declaring support. Set
`EMBERBSD_TEST_HOST_PREFIX` and `EMBERBSD_TEST_PATCHELF` for the optional
real ELF tests in `tests/test_relocate_elf.py`.

### Release scope

A development compiler prefix can link to shared LLVM or Binutils components.
Record those resolved providers in build receipts. Include their required host
payload in a release and validate its links after relocation. A reference to a
developer's shared object tree is not a portable compiler distribution.

Record unsupported hosts and target architectures explicitly. A portable
orchestration language does not make every upstream build backend native to
Windows or prove ABI compatibility between architectures.

Publish the accepted SDK artifact through the signed release inventory alongside
the matching binary package profile. Use its host/target, ABI/runtime, artifact
hashes and dependencies. Updates and installation must reuse that contract.
