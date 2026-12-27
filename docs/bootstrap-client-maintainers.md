# Bootstrap client maintenance

This page documents bootstrap qualification, legacy recovery and package
contracts. For installation, see the [user guide](bootstrap-client.md).

## Publish a Darwin client update

Use a clean SDK checkout and the SDK Python. [Fetch the signed catalog](s3-read.md)
and its current Darwin arm64 bootstrap archive. Keep the original archive compressed.
Select a new numeric version and an unused output directory.

```sh
python3 scripts/prepare-client-update.py --host-prefix "$HOST" \
  --snapshot "$CATALOG" --archive "$ARCHIVE" --version "$VERSION" \
  --trust-root trust/emberbsd-release-root.pem --output "$OUTPUT" \
  --forbid-prefix "$HOME/" --forbid-prefix "$PWD"
python3 scripts/release.py --host-prefix "$HOST" seal-release "$OUTPUT/draft.json" \
  --directory "$OUTPUT" --output "$OUTPUT/release.p7m" \
  --signer-directory "$SIGNER" --trust-root trust/emberbsd-release-root.pem \
  --reuse-current "$CATALOG/release.p7m"
```

Preparation checks the signed snapshot and the original archive.
It preserves the runtime packages and all package indexes.
It replaces the embedded client and its digest and stages the same client as a separate zipapp.
Check a clean installation and run the zipapp with an existing SDK.
Follow the [sparse publication procedure](s3-publish.md#publish) with the printed current SHA-256.
If the channel changed, prepare a new draft from the new snapshot.

## First-install implementation

The first installer uses macOS curl, LibreSSL, plutil, osascript and tar.
It selects the host archive in one pass over the verified manifest. Each initial
HTTPS transfer has finite connection and transfer timeouts and allows up to
three curl retries for transient network failures. If an archive transfer ends
with a partial file, the installer makes up to three further requests. It resumes
from the saved offset when the server supports byte ranges and starts again if
the server declines a range. The installer pins the signing root fingerprint,
verifies both CMS envelopes and checks the archive size and SHA256 from the signed
release before unpacking. A failed transfer leaves the destination available for
a new installation. The first RSA-3072/SHA256 certificate profile is explicit.
Changing that profile requires updating the installer. No Python,
Homebrew, compiler or SDK is required beforehand. Further operations use the
installed Python/OpenSSL and the [normal client](sdk-client.md), including its
bounded shared cache and authenticated current metadata.

`sdk-source-tools` adds digest, awk, sed, patch and the Ports mktools/cwrappers
helpers, reusing fetch and OpenSSL when present. Its roots live in Ports, without
duplicated version pins. This prepares source handling; a compiler, make and
target sysroot remain separate selections.

Choose a path without spaces or shell metacharacters, as required by Ports.
An archive can be installed at any such path outside its producer prefix.
The installer and the [copy procedure](distribution.md#qualify-relocation-and-host-platforms)
use one bootstrap manifest. Before a move, stop all processes that use the
prefix. Run the new location's `bin/ember-sdk installed` before using its tools.
The client updates the indexed paths and registers the package database.
Only initial installation runs package hooks. Earlier published clients,
including Darwin 0.27, require the original installation path. Use the
current copy procedure to prepare installed tools with the new client.

The default state and cache live in `var/sdk` and `var/cache/packages` under the
SDK. `--config /absolute/client.json` selects an explicit configuration, including
the common Ports source-build inputs. A missing binary without those inputs
reports what needs to be prepared. With a published compiler set and target
sysroot, `ember-sdk install --set sdk-c --target aarch64` acquires both and
creates the target compiler commands. Repeating `install` also applies compatible
component updates; see the [client update boundary](sdk-client.md#cache-and-interruption).
Coordinated ABI transitions and additional host platforms remain separate work.


## Native package signatures

The bootstrap sets `CERTIFICATE_ANCHOR_PKGS` in `etc/pkg_install.conf` under the SDK prefix.
It points to the public release root in `etc/emberbsd-release-root.pem`.
The Darwin installer also sets this path for signed bundles with an older client.
The client updates SDK paths after a move and preserves an explicit owner policy.
This setting applies to package signatures only. HTTPS uses a separate CA store.

Test a signed package with the native tools after installation and after a move.
Set `sdk` to the prefix and `archive` to a signed package path.

```sh
"$sdk/sbin/pkg_admin" check-signature "$archive" &&
  "$sdk/sbin/pkg_info" -q -f "$archive"
```

Check the manifest and standard error. `pkg_info` can report a signature failure
and still return zero. Keep the signature check in the installation transaction.

## Select the native catalog in an existing Darwin 0.27 prefix

An early Darwin 0.27 archive stored the server URL in the `repository` field of
`share/emberbsd/bootstrap.json`. Its client can report a source build for a
published native package. To keep using that prefix, use the configuration
example in [SDK client](sdk-client.md). Set `host_prefix`, `prefix` and `pkgdb`
to the existing installation. Use the catalog ID `darwin-arm64` as the key
under `repositories` and the package server URL as `url`. Set `sdk` to the
existing SDK prefix and `config` to the path of this configuration file.

```sh
"$sdk/bin/ember-sdk" plan --config "$config" --package lang/python315@native
"$sdk/bin/ember-sdk" install --config "$config" --package lang/python315@native
```

The plan lists the signed Python package under `packages` and leaves
`build_roots` empty.

## Recover an interrupted Darwin gperf 3.3 installation

The first Darwin `gperf-3.3` package used a producer path for its shell.
New installations get `gperf-3.3nb1` from the signed catalog. If the first
PRE-INSTALL hook failed to start because that shell was missing, the old package
can remain registered with `+EMBERBSD_RELOCATION_READY`. Its deinstall hook
uses the same missing shell.

For this case, set `prefix` and `pkgdb` to the native repository paths in your
client configuration. Set `sdk` to the bootstrap prefix and `config` to the
configuration file. Confirm the first command selects `gperf-3.3nb1` or newer.
Then remove the unconfigured package and install its replacement. The
`-D` option skips the old deinstall hook and keeps the reverse dependency check.

```sh
"$sdk/bin/ember-sdk" plan --config "$config" --package devel/gperf@native
"$sdk/sbin/pkg_delete" -D -K "$pkgdb" -p "$prefix" gperf-3.3 &&
    "$sdk/bin/ember-sdk" install --config "$config" --package devel/gperf@native
```

## Producing the archive

Pass the native catalog ID from the signed release with `--repository`.
For the public Darwin arm64 channel, use `--repository darwin-arm64`.
The installed client uses this ID to select packages from the native catalog.

`scripts/package-bootstrap.py --help` accepts complete Ports package archives,
a selected native prefix, trusted release root and explicit Mach-O editing/ad-hoc
signing tools. Every archive must have a verified signature and the current
`package-portable.py` qualification. Qualified packages may originate from
different producer prefixes. The producer stages them under `/usr/pkg`, keeps
package identity and ABI metadata, normalizes `BUILD_HOST`, omits raw configure
settings, and removes fields containing producer paths. It rejects producer
paths or host names found in the final archive. It does not run package hooks or
bytecode while bundling. `--forbid-prefix` adds explicit producer roots to the
archive scan. `--client-pyz` with `--client-sha256` reuses an already verified
client archive; the bundle records its digest and scans the zip members too.
Use the `sdk-bootstrap` Ports roots with Python's `no-test-modules -x11` options
and their actual runtime closure. Include the native mksh and bootstrap-mk-files
providers required by generated package installation scripts. The Mozilla CA
package supplies `etc/openssl/certs/ca-certificates.crt`; private HTTPS trust and
release signing keys are never included. The public EmberBSD signing root is
part of the client.

Mach-O dependency load commands are made relative before the release is signed.
Dylib IDs use `@rpath/<basename>` so newly linked consumers resolve the provider
through their declared library-directory RPATH, including programs in `bin`.
Existing runtime loads retain image-relative paths. Ports buildlink supplies
the provider RPATH; a nested library requires its own library-directory contract. OpenSSL's
common Ports recipe resolves standard configuration, certificate and module
paths relative to its loaded library. First initialization adjusts textual
prefixes and package checksums, runs package hooks, then rebuilds pkgdb.
`+BUILD_VERSION` remains package provenance. The bundle keeps safe `+BUILD_INFO`
fields such as `PKGPATH`, `LOCALBASE`, `REQUIRES`, `PROVIDES`, and `LICENSE`.
`LOCALBASE` in package inputs must name the consumer prefix because Ports
buildlink reads it to find installed headers and libraries.

The archive preserves every exact payload name from the package packing lists,
including names that differ only by case on the producer filesystem. Each file
has independent archive data; aliases do not become self-hardlinks during
extraction. Text relocation includes every spelling, so an archive prepared on
a case-insensitive filesystem can initialize on a case-sensitive destination.
Package file timestamps survive staging. Initialization refreshes owned Python
bytecode only when stale or when its source was relocated, preserving hash and
optimization modes before updating package checksums. Ordinary Python imports
do not then rewrite the installed cache files; `-B` is not an installation rule.

Publish the archive as a `bootstrap` artifact in the same signed release as its
component catalog; [S3 publication](s3-distribution.md) replaces the previous
current. Read the Darwin `bootstrap` record in the signed release to plan disk
space. `size` gives the download size in bytes. `unpacked_size` gives the total
size of regular files in the archive.

## Prefix-independent component packages

`scripts/package-portable.py --help` qualifies simple Darwin packages such as
fetch before signing. For large trees or slow storage, `--pkg-create-timeout SECONDS`
sets the time available to write the final archive. The default is 120 seconds.
The tool adjusts Mach-O references, validates their dependency
closure against the selected prefix, rejects unqualified hooks and packing-list commands, and rejects
payloads still containing the producer prefix by default. Prefix-local `REQUIRES` are replaced
by the existing package dependencies only after checking library ownership;
system requirements stay unchanged. CMake import files record the same install name as each packaged dylib.
CMake can then add the installed library directory to a consumer's build RPATH. It then uses native pkg_create to
preserve metadata (including protection and display notices) and regenerate
checksums. Changing already-published package bytes requires a new Ports package
revision; the first publication can qualify an existing recipe's package.

The signed `@comment emberbsd-prefix-independent-v1` packing-list marker permits
host installation at another prefix. Unqualified packages retain the exact-prefix
check; target packages retain their fixed target prefix. Sysroot installs suppress
scripts, while native target installs run them.
This deliberately narrow contract is not a generic relocator for arbitrary
applications, scripts or configuration files.

New portable archives use `/usr/pkg` as their packing-list prefix.
Their default numeric owner and group are zero. Explicit packing-list owners take precedence.
The producer rewrites its own prefix in build metadata and qualified hooks.
It also rewrites the declared text files and refreshes their owned Python caches.
The client uses the archive prefix to relocate these files at installation.

For compiler packages, `--relocate-text` records the owned text files that need
prefix replacement and permits prefix-local library `PROVIDES`. The signed
`emberbsd-prefix-relocation-v1` marker declares this contract. After successful
`pkg_add`, the client adjusts those text files and active provider metadata,
then refreshes checksums for the changed files. Both portable package contracts
update active `LOCALBASE` metadata, including recovery after an interrupted
metadata update, without changing payload checksums. An interrupted relocation can
resume; a failed package installation must be repaired first.
Overlapping old and new prefixes are refused when a replacement
would not be safe to repeat.

For relocated Python sources, native package configuration refreshes only their
package-owned bytecode caches and corresponding checksums, before running deferred
hooks. It uses the running SDK Python and requires a matching cache tag, retaining
each cache's optimization and invalidation mode. Batch installation postpones this
step until configuration; unrelated caches and local configuration files are left
unchanged. Target sysroot packages are not executed or bytecode-refreshed on the host.

`--package-revision N` increases a package's pkgsrc `nb` revision while
qualifying it, without changing its upstream version or compiled provenance.
First bump the matching Ports recipe; use this only for a metadata or packaging
change that does not require recompilation. Existing `+BUILD_VERSION` remains
the record of the source used to build the package.
Choose that revision for the intended package change, not for each packaging
attempt. After a successful qualification/signing, retain and reuse the exact
archive for publication retries. Rebuilding or resigning an archive is not
guaranteed to reproduce its bytes; immutable-name conflicts must be investigated,
not repaired by automatically increasing `N`. If an earlier packaging attempt
failed, inspect its output and retry from the same original input and revision
into a new output path. Feeding the revised result back into this command is
another transformation, not an idempotent publication retry.
For an installation-script fix, `--install-script` and `--deinstall-script`
accept replacements generated by the current Ports recipe. They require the
revision bump and `--defer-hooks`; generate the scripts for the archive's prefix.
The qualifier checks the interpreter path on the shebang line of each hook.
Use the declared package prefix or a standard Darwin system directory for this path.
An already qualified package can be repacked with one new relocation declaration.
This preserves compiled payloads when only package metadata changed. Check the
new hooks at a fresh prefix before publication.

`--allow-binary-prefix` additionally permits binary build-path strings that
cannot be rewritten as text. It requires `--relocate-text` and an actual
compiler check at a different prefix before publication. Mach-O load commands
and their transitive package-provided libraries are still checked and made
relative; this option does not prove that embedded paths are inactive.

Packages with configuration scripts additionally need `--defer-hooks`. This
explicit qualification requires their PRE-INSTALL and POST-INSTALL actions to
work after extraction and to be repeatable. The client uses `pkg_add -I`,
relocates payload text and both hook scripts, then runs the same package
configuration helper as the bootstrap. A hook failure leaves pending state;
the next client operation retries configuration before accepting the package
as installed. This contract applies only to signed native packages; target
scripts are never executed on the development host. The producer must test
these hooks and the package at a different prefix before publication.

Validated on Darwin arm64: isolated bootstrap startup and HTTPS with all reads
from the producer prefix denied; Python/OpenSSL default trust paths; dynamic
legacy-provider and CT configuration loading; package registration/checksums;
signed component installation and repeated-install reuse. These results do not
establish a complete compiler SDK, another host OS, or an EmberBSD device install.

`tests/source-tools-runtime.py` checks signed source-tool installation, SHA256,
text processing, patch application, buildlink symlinks and wrapper argument
forwarding in a disposable bootstrap. It also checks package ownership,
preservation markers and nbpatch's original redistribution notices.
