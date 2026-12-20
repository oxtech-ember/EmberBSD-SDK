# Install and update SDK components

## Use the client

For a machine without Python or SDK tools, use the [first-install bootstrap](bootstrap-client.md).
It provides an `ember-sdk` command and default configuration in one native prefix.
To obtain a newer client, [fetch its signed archive](applications.md#use-the-published-client).
The `update` command updates installed components.

Use Python 3.15 and a native prefix containing OpenSSL and pkg_tools. No compiler
or bmake is loaded for binary-only operations. A client configuration is shared
by tasks using the same target/ABI; other targets can share its native prefix
and cache. Paths below are examples, not directories created automatically:

```json
{
  "schema": "emberbsd.sdk-client.v1",
  "host_prefix": "/work/host-pkg-llvm",
  "cache_dir": "/work/cache/packages",
  "state_dir": "/work/sdk-state",
  "url": "https://emberbsd-pkg.oxteam.me",
  "cache_limit": 536870912,
  "repositories": {
    "darwin-arm64": {
      "host": {"os": "Darwin", "arch": "arm64", "abi": "macos-27.0", "runtime": "libSystem"},
      "prefix": "/work/host-pkg-llvm",
      "pkgdb": "/work/host-pkg-llvm/pkgdb"
    }
  }
}
```

Platform identity must match the published repository exactly. Host OS/CPU must
also match the executing machine. Optional `https_ca` selects a public HTTPS CA
file; `trust_root` overrides the bundled EmberBSD signing root for private/test
repositories. They have different purposes. `url_prefix` selects a server
namespace. No S3 credentials are needed.

An optional `https_proxy` is an explicit HTTP CONNECT URL, such as
`http://proxy.example:8080`. TLS, SNI and certificate verification remain bound
to the repository hostname through the tunnel. Proxy credentials, paths,
queries, fragments and HTTPS-to-proxy transport are unsupported and refused.
Without this setting the client connects directly; environment proxy variables
are not consulted. This setting changes transport only, never release or package
authentication.

Use the installed command. Omit `--config /work/client.json` for its default configuration.
From a source checkout, use `python3 scripts/packages.py --config /work/client.json`.
Inspect available sets and the packages in the selected repositories first.

```sh
ember-sdk --config /work/client.json list
ember-sdk --config /work/client.json catalog
ember-sdk --config /work/client.json installed
```

Select a package root from the catalog. For example, if the host needs `net/fetch`, run

```sh
ember-sdk --config /work/client.json plan --package net/fetch@native
ember-sdk --config /work/client.json install --if-missing --package net/fetch@native
```

For a group, inspect `show --set NAME` and use `--set NAME` with `plan` and `install`.
Check [installed versions](#installed-versions-and-updates) before an update.
Use [cache-clean](sdk-client-cache.md) to release cache space.

Use `install --if-missing` with `--package ROOT`, `--set NAME`, or both in a
development loop. Explicit package paths only need a local database lookup.
For a set, a successful binary install saves a local receipt
for that exact request, its configured repository destinations, the accepted
release digest and the resolved package closure. A repeat checks every closure
root in the configured package databases and checks for pending recovery or
hooks. If the cached release, receipt or any installed root is missing, it follows the normal
signed release and installation flow. The receipt never replaces pkgdb as the
owner of installed versions, and it does not affect `update`.
Use `update` to check for published updates.

`profile-plan --profile FILE` prints the build plan of a [build profile](build-profile.md);
`profile-build --profile FILE` builds it.
It reads the optional `build` section of the configuration and installs nothing.
Set `build.work` separately for each project and target. Otherwise the client
uses one workspace per target under `profile-work` in the shared cache.
Project directories share clean source stages and the target sets workspace.
See [profile storage and CPU limits](build-profile.md).
The cache root is `EMBERBSD_CACHE_ROOT` or `$HOST_PREFIX/var/cache`. It holds
`distfiles` and the default `pkgsrc-export` directory. If you set `source.pkgsrc`,
the client derives the export root from that tree. An explicit
`build.pkgsrc_export_root` must agree with it. Profile builds and the standalone
OS release builder verify the same [Ports export](build-profile.md).

`catalog` prints every verified package in the configured repositories. It does
not install. `desktop_metadata` is false: the signed record is PKGPATH,
PKGNAME and artifact size. `catalog_role` is `library` for library categories
and `lib`/`py-` names, otherwise `package`. That value is not a GUI test.
`role` becomes `desktop` only when the installed pkgdb lists a regular
`share/applications/*.desktop` file for that package, the file is a visible
GUI application, and its executable resolves inside the configured prefix.
The name, icon, categories and `exec` come from that file. `desktop_binding`
is `installed-pkgdb` or `unavailable`. `counts.desktop` is the number of those
applications. `counts.total` stays the number of signed packages. `plan
--package` remains the closure of that one root, not this index. `--state-dir`
and `--cache-dir` redirect the temporary snapshot and cache for read-only
commands. They are rejected for `install`, `update` and `cache-clean`.

Empty `plan`/`install` does nothing. A withdrawal removes unavailable roots
from published sets; a selected set with no published packages is refused
and names the set to build with a configured Ports source. Plans show roots, exact package names,
dependencies, `installed`/`cache`/`download` actions, bytes to download/unpack,
replaced package names, and roots requiring compilation. Installation reports
reuse, additions, replacements, cache hits, download bytes and source roots.
Successful installs remember the union of
explicit roots in `selection.json`; pkg_tools remains the version/file owner.
No packages are removed merely because a later task selects fewer roots.

### Download one release artifact

On an EmberBSD device with the client zipapp installed, set `artifact_id` to
the exact artifact ID from the release instructions for your board. On FFS,
a private directory under your home is a suitable download location.

```sh
mkdir -m 700 "$HOME/os-download"
/usr/pkg/bin/python3.15 /usr/local/libexec/ember-sdk.pyz \
  --config /usr/local/etc/ember-sdk.json fetch-artifact \
  --artifact "$artifact_id" --output "$HOME/os-download/boot-set.tar.xz"
```

The ID selects one file from the signed current release across all platforms.
The command verifies the channel signature and expiry, the release signature,
and the file size and SHA256. It then creates the output file or atomically
replaces an existing regular file and prints the signed artifact record as JSON.
Download and verification failures preserve an existing file. Installation and
activation are separate steps.

### Download an OS update for the installed profile

Enrolled devices select and activate releases through the base `ember-update` service.
Image producers and installations with the SDK client can use the command below to obtain a verified kit.
[Device updates](https://github.com/oxtech-ember/EmberBSD-Docs/blob/main/modules/updates.md)

The installed OS supplies its profile name and stores the last installed and
failed generations. Set `floor` to the greater of those two numbers, or zero
on the first check. Select a new output name under a directory owned by the
caller. A private directory on FFS is suitable. The running kernel, libc and
filesystem must support atomic no-replace directory publication.

```sh
/usr/pkg/bin/python3.15 -I /usr/local/libexec/ember-sdk.pyz \
  --config /usr/local/etc/ember-sdk.json fetch-os-update \
  --os-profile "$profile" --after "$floor" --output "$work/candidate"
```

The client requires one configured native target repository. It authenticates
current and its release, then verifies the profile descriptor and the full
target tuple. All members come from that same release. A missing or superseded
object fails this attempt. The caller can check current again on the next pass.

Exit 0 publishes the complete directory with mode 0700. It contains the verified
`update.json`, `boot.tar.xz`, `base.tar.xz`, `etc.tar.xz`, the selected
`comp.tar.xz` if present, and both signed envelopes (`current.p7m` and
`release.p7m`). The client preserves the archive bytes and does not extract
them. An existing output entry is never replaced. Exit 3 means the authenticated
generation is at or below the floor. The client downloads no member archives
and creates no output on that path. Both results print the descriptor as JSON.
An input, trust, transfer or filesystem error returns 1. CLI syntax errors
return 2. If an error occurs during the final directory sync, check for the
complete committed directory before retrying.

An ordinary user can stage a download for inspection. A privileged installer
must control its staging directory and verify the signed records before
trusting a copy from another user. The OS owns profile selection, installation,
boot confirmation and the generation floor.
See the [OS update descriptor](signed-releases.md#os-update-descriptor).


## Installed versions and updates

`installed` reads each configured pkgdb with one `pkg_info -X -a` query.
It shows exact package versions, including `nbN`, and their versionless roots.
It needs no network, OpenSSL, compiler or Ports checkout, and runs no package hooks.
For an EmberBSD base, `os_release` shows the installed `/etc/release` header.
An absent header is reported as null. Configured ABI and the native kernel
release are separate fields; neither declares the EmberBSD product version.

`plan --installed` previews updates. `update` applies that selection through
the same download, signature, compatibility and pkg_tools installation path.
Both read the actual installed packages in each repository, including packages
installed outside this client. They never expand package sets or replay
`selection.json`. Removed packages stay removed. Adding another program to
current does not add it to an installation or invalidate an unchanged package.
Only installed roots and their published runtime dependencies are selected.
Two configured target roots retain separate package selections and databases.

Use `update --package category/package[@native]` to select one installed root.
The corresponding preview is `plan --installed --package ROOT`.
An uninstalled root is an error. Use `install` to add packages or a sysroot.
Installed packages absent from current, or lacking PKGPATH, are retained and
reported. Update does not compile them. A dependency cannot replace a retained
package by base name. Replacing packages with missing or different installed
PKGPATHs requires explicit migration, as do package renames.
Older catalog versions are refused before package mutation, using
pkg_tools version comparison. Compatible updates retain the safeguards below;
an incompatible ABI transition still stops before the first package changes.

The OS and each package have their own versions. The catalog is an authenticated
list, not a version of the installed system. There is no global generation or
persistent catalog replay state. Changing the catalog does not invalidate
unchanged installed packages. The current channel uses the single v2 contract;
old channel formats and command options are not supported. See the
[coordinated cutover](signed-releases.md#cutover-to-the-single-channel-contract).
Existing bootstrap archives retain their embedded client. Repackage the zipapp
from this SDK revision to use these commands with an existing configured prefix;
this does not rebuild installed packages. Source publication does not update
the client already installed on another host.

Use [`auto-update`](automatic-updates.md) for periodic installed-package updates.
It delegates each attempt to `update`, with no service installation or settings
changes. Starting the controller and delivering it to an existing bootstrap are
separate actions.
