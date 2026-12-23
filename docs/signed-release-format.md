# Signed release format

`scripts/release.py` produces and verifies the current distribution format for
host packages, target packages, sysroots, OS sets, images and the minimal SDK
bootstrap. It uses Python's standard library and the explicitly selected native
Ports OpenSSL and pkg_tools. It neither builds packages nor installs them.
Existing OS/sysroot producer records remain payload provenance; they are not
alternative authenticated distribution formats.

This page defines trust provisioning, release inventories, OS update descriptors
and package withdrawal records. The [signed releases index](signed-releases.md)
links to channel and signing operations.

## Trust and files

Provision the root through a trusted bootstrap, OS image or administrator.
The initial public root is [bundled in this repository](../trust/README.md).
Never import a root offered by a package repository. A self-signed X.509 root
directly issues a separate release certificate. New RSA keys have 3072 bits;
certificates and CMS metadata use SHA256. The root has critical
`CA:TRUE,pathlen:0` and `keyCertSign,cRLSign`. The leaf has critical `CA:FALSE`
and `digitalSignature`, with exactly `codeSigning,emailProtection` EKUs as
required by pkg_tools.

Metadata is an attached binary CMS SignedData object in DER (`.p7m`), with one
signer. Verification authenticates the exact embedded UTF-8 JSON bytes before
parsing. JSON is never re-encoded to verify a signature. OpenSSL checks the
explicit trust root, certificate validity, purpose and security level 2,
without default CA files, directories or stores. The SDK checks the leaf
profile. There is no unsigned fallback.

Packages retain the standard pkg_tools archive and X.509 signature from
`pkg_admin x509-sign-package`. `pkg_admin check-signature` verifies the entire
package with explicit `CERTIFICATE_ANCHOR_PKGS`. A valid manifest does not
replace package verification. Installer integration must also configure
`VERIFIED_INSTALLATION=always`; pkgin alone does not verify channel metadata.

Package signing and verification each allow one second per 128 KiB of the
input archive, with a minimum of two minutes and a maximum of one hour.

Example layout, relative to the repository HTTPS base:

```text
current.p7m
current/host/darwin-arm64/example-1.0.tgz
current/target/aarch64/example-1.0.tgz
current/metadata/<manifest-sha256>/release.p7m
current/metadata/<manifest-sha256>/darwin-arm64/pkg_summary.gz
```

There is one current package set, without historical release retention. Upload
new payloads and metadata, then atomically replace the **single** current object.
After verification, remove obsolete packages and metadata. CMS combines content
and signature, avoiding a new pointer paired with an old detached signature.
The local sealer refuses existing output paths; remote publication and writer
coordination are separate transport responsibilities.
The [S3 publisher](s3-distribution.md) implements those conditional writes and
verifies public delivery before switching the channel.
## Release: `emberbsd.release.v1`

Every field below is required. Unknown fields, other schemas, duplicate keys,
invalid UTF-8 and non-finite numbers are rejected. Timestamps are positive
integer Unix seconds; numeric fields do not accept JSON booleans.

```json
{
  "schema": "emberbsd.release.v1",
  "release_id": "2026.11.03-1",
  "created_at": 1793664000,
  "sources": {"os": "<40 lowercase hex>", "ports": "<40 lowercase hex>", "sdk": "<40 lowercase hex>"},
  "artifacts": [{
    "id": "example-aarch64",
    "path": "target/aarch64/All/example-1.0.tgz",
    "kind": "target-package",
    "host": null,
    "target": {"arch": "aarch64", "triplet": "aarch64--netbsd", "abi": "netbsd11", "runtime": "libcxx"},
    "size": 1234,
    "unpacked_size": 5678,
    "sha256": "<64 lowercase hex>",
    "depends": [],
    "licenses": ["bsd-2-clause"]
  }]
}
```

| Kind | Platform | Purpose |
| --- | --- | --- |
| `host-package` | host only | Native developer tool, signed pkg_tools archive |
| `target-package` | target only | Target runtime/development package, signed archive |
| `sysroot` | target only | Headers, libraries and development metadata |
| `os-set` | target only | System set owned by the OS producer |
| `image` | target only | Complete installation image |
| `bootstrap` | host only | Minimal developer installer/client payload |
| `package-index` | Exactly one of host/target | Ordinary pkg_summary, optionally compressed |

The other platform field is null. `host` is `{os,arch,abi,runtime}`, for example
`Darwin`, `arm64`, `macos-15.0`, `libSystem-libcxx`. `target` is
`{arch,triplet,abi,runtime}`. These strings name the producer's compatibility
contract; the installer must match its consumer. Verification authenticates
declarations, not binary ABI compatibility. A NetBSD stable release uses
`netbsd-<major>`, for example `netbsd-11`. NetBSD trunk uses the same
label, so `11.99.11` is `netbsd-11`. The package publisher also
[checks system library compatibility](binary-catalog.md#check-the-netbsd-11-package-abi)
before admitting new NetBSD 11 packages.

A NetBSD host repository (`host.os` is `NetBSD`) uses the same label as a
native target. For a package with an
[exact prefix](binary-catalog.md#exact-prefix-host-packages), the signed
`pkg_summary` carries `EMBERBSD_EXACT_PREFIX` on every record, and
`catalog.json` has the key `exact_prefix`. Both name the one install prefix
the packages are built for. A client that knows the key compares it with the
configured prefix and refuses a different one. An older client refuses the
catalog, because it accepts only the five original keys. The summary field
alone would not stop an older client.

IDs use lowercase letters, digits, `.`, `_`, `-`, starting with a letter/digit.
Paths use nonempty ASCII segments of letters, digits, `.`, `_`, `+`, `-`.
Absolute paths, `.`/`..` segments, URL escapes, query/fragment syntax and
backslashes are forbidden. Paths are case-insensitively unique and cannot be
ancestors of each other. Local artifact components must be real directories
and regular files, without symlinks below the explicitly selected root.

`size` is a nonnegative byte count. Required `unpacked_size` is the producer's
nonnegative count of expanded regular-file payload bytes (expanded bytes for
an index, raw bytes for an uncompressed artifact). The sealer authenticates
this declaration; the extraction consumer must enforce it. It is not a claim
about filesystem allocation: inode/block overhead and staging add to it.
SHA256 covers the distributed bytes,
including the package signature. `depends` lists unique artifact IDs in the
same release; cycles are rejected. This is a projection of the Ports graph,
not another dependency solver. `licenses` is a nonempty list of identifiers.
Generate package indexes after signing packages; include them as artifacts
so their exact bytes are bound to this release.
## OS update descriptor

Reserve the artifact ID `os-update-PROFILE` for one OS installation profile.
Use the existing target-only `os-set` kind. Its immutable filename is
`os-update-PROFILE-gGENERATION.json`. A later generation keeps the same
artifact ID and target and selects a new filename. Earlier clients can continue
reading the same release schema.

The descriptor is strict UTF-8 JSON, at most 32 KiB, authenticated by the
artifact size and SHA-256 in the signed release. For example:

```json
{
  "schema": "emberbsd.os-update.v1",
  "profile": "sample-headless",
  "generation": 1,
  "target": {"arch": "aarch64", "triplet": "aarch64--netbsd", "abi": "netbsd-11", "runtime": "libc++"},
  "os_commit": "0123456789abcdef0123456789abcdef01234567",
  "sets": {"boot": "sample-boot-v1", "base": "sample-base-v1", "etc": "sample-etc-v1"}
}
```

The profile uses the artifact ID alphabet. Generation is an integer from 1 to
9223372036854775807. The descriptor's target must match its artifact record.
The OS producer qualifies the kernel, loader profile and matching userland and
records the full lowercase OS Git commit. The release-wide source record may
describe other components. Required roles are `boot`, `base` and `etc`. The
optional `comp` role adds development files. Each value names a different
nonempty `.tar.xz` leaf `os-set` with the same target. The descriptor record's `depends` must contain
exactly those IDs. Unknown fields and roles are errors.

For publication, stage the small descriptor file and add its record to the
complete merged draft. Set `unpacked_size` to its byte length. Use the
[sparse publication procedure](s3-distribution.md#publish)
to seal with `--reuse-current CURRENT_RELEASE.p7m` and publish with
`--reuse-current --expected-current CURRENT_POINTER_SHA256`. This reuses
the verified OS archives without rebuilding or uploading them. The SDK rejects
a generation regression and changes to a descriptor or its member records
under the same generation.

### Delta records of a set

A set archive `ID` can have two companion records, `ID-delta-index` and
`ID-delta-pack`. Each is an `os-set` with the target of the set, an empty
`depends` and the paths `.delta-index` and `.delta-pack` next to the archive.
Publish both or none, and always publish the full archive. The descriptor does
not name them. Clients without delta support ignore them.

Make the records for `base`, `comp` and `boot` in each OS release. The `etc`
archive is always downloaded in full. The work has two steps.

On the build host, after the sets are made, run:

```sh
python3 scripts/os-delta.py build --host-prefix PREFIX \
    --url https://emberbsd-pkg.example --trust-root trust/emberbsd-release-root.pem \
    --tool EmberBSD/usr.sbin/ember-update/tools/ember-set-delta.py \
    --store /data/ember/os-archive --output deltas \
    --set PROFILE:base=sets/base.tar.xz --set PROFILE:comp=sets/comp.tar.xz \
    --set PROFILE:boot=boot/boot.tar.xz
```

The command reads the authenticated current release. It keeps the published
archives of each profile in `--store` and checks each SHA256. A delta uses at
most two earlier archives. When profiles share an archive, it takes the newest
earlier archive of each profile first. Keep the store, because retirement removes archives
from S3. A new store has only the current release. The delta tool needs `zstd`.

Before you seal the draft, call `emberbsd_sdk.os_delta.add_records(artifacts,
payload_directory, deltas)` in the composer, or run:

```sh
python3 scripts/os-delta.py add draft.json --directory payload --deltas deltas
```

A delta belongs to the archive with the same SHA256. The command fails when the
draft does not hold that archive. Each set ID with those bytes gets the records.
A set that already has records keeps them. The command fails when such a record
has the path of another archive. The client format is in
`usr.sbin/ember-update/setdelta.h` of EmberBSD.

A new generation of a published profile needs the delta records of each changed
`base`, `comp` and `boot` archive. `seal-release --reuse-current` and the
publisher refuse a release without them. The publisher verifies each local
record on the public server and checks each reused record there. It changes
`current` only after that. One pack serves every earlier generation, because it
holds each file of its set. A released client does not take the full archive
when a listed pack is absent, so keep the records while `current` lists them.

Keep one current `boot`, `base`, `etc` and optional `comp` archive per profile.
For a new generation, update the descriptor, filename and signed dependency list
together. `retired_members` also returns the delta records of a displaced set. Use `emberbsd_sdk.os_update.retired_members(previous, candidate)` with
the authenticated previous and proposed inventories, each a dictionary from
artifact ID to artifact record. Exclude the returned leaves from the draft
before sealing it. This removes displaced members of the previous descriptor's
signed `depends` only when no retained artifact references them. Keep shared
members and unrelated records. The publisher rejects a signed candidate that
still includes a displaced, unreferenced member of the previous generation.

For already detached archives, use the
[one-time migration procedure](s3-distribution.md#migrate-detached-os-archives).
Publish a current compatible client before enabling
[profile downloads](sdk-client.md#download-an-os-update-for-the-installed-profile).
### Withdraw a package from the current channel

Use the package artifact ID and SHA-256 from an authenticated current
snapshot. Keep the original snapshot for restoration.

If a clean rebuild is ready, select it in the same release as the withdrawal.
Keep the artifact ID, platform, package directory and base name.
Increase the Ports revision or use a newer upstream version. The SDK checks
version changes with `pkg_admin pmatch`. Supply a different archive hash. Pass `--current SNAPSHOT` and one `--withdraw-artifact ID=SHA256` per
old archive to `binary-catalog.py compose`. Repeat the same pairs when you
publish. Check the runtime dependencies before publication. The publisher checks
the new object before it switches the channel and removes the old object.

You can withdraw archives that the current catalogs no longer select in the
same command. Pass their exact ID and hash too. Keep the signed artifact
records and dependency edges. The SDK records each withdrawal in the index
of its original repository. It rejects an unchanged selected package.

To withdraw a selected package without a replacement, first remove the package and its reverse runtime dependents
from the selectable catalog, summary and sets. Keep their artifact records and
dependency edges in the release.

Store the denied pairs in a signed `package-index` ending in
`/withdrawals.json`. Its schema is `emberbsd.withdrawals.v1`. Its
`artifacts` array contains objects with `id` and `sha256` strings.
Keep earlier pairs when replacing an index. One package ID can have
several withdrawn hashes.

Publish the sealed candidate with `--reuse-current`,
`--expected-current CURRENT_POINTER_SHA256`, and one
`--withdraw-artifact ID=SHA256` per new withdrawal. To retire a host
bootstrap, record its exact pair in the same signed index and omit its
artifact record from the candidate. This removes the installer for that
host. Publish a clean bootstrap with a new digest to restore installation.
For package withdrawals, the publisher removes
the exact package objects. Dependent archives remain available at their
existing paths. Check the old public URLs and an unrelated installation.

Later publications inherit the signed withdrawal history. Restore a
corrected package with its new Ports revision and hash. Restore selectable
dependents and sets when their whole runtime closure is available again.
