# Publish the signed package catalog

## Layout and retention

There is one `current`, with one package version per platform:

```text
current.p7m
current/host/darwin-arm64/openssl-4.1.0nb1.tgz
current/target/aarch64/openssl-4.1.0nb1.tgz
current/metadata/<manifest-sha256>/release.p7m
current/metadata/<manifest-sha256>/<repository>/catalog.json
current/metadata/<manifest-sha256>/<repository>/pkg_summary.gz
```

Packages retain pkgsrc names: `name-version[nbN].tgz`. The platform belongs in
the directory, and SHA256 belongs in the signed inventory. A changed package
must have a new version or package revision; the publisher refuses different
bytes under the same current filename. An unchanged signed package is reused
byte for byte. The [catalog composer](binary-catalog.md) accepts existing signed
archives for this purpose after verifying their signatures and payloads.

The small metadata directory lets the publisher prepare the new catalog while
the old one is readable. It is temporary coexistence, not release history.
After switching `current.p7m`, the publisher deletes obsolete packages, previous
metadata and abandoned upload files under its `current/` prefix. Only the
current set remains. Objects outside that prefix are never swept.

An OS profile selects one current `boot`, `base`, `etc` and optional `comp`
archive. Prepare a replacement using the signed dependencies of that profile's
previous descriptor. Keep archives still referenced by the candidate and preserve
other profiles and components. The publisher checks these rules and removes
superseded objects after it verifies the new pointer over HTTPS. Archive names
and ages do not determine which OS members to retire. The device keeps its
confirmed installation and follows its local update and rollback policy.
[OS update descriptor](signed-releases.md#os-update-descriptor)

There are no dated release directories or separate S3 content-addressed package
pool. Local client caches can use SHA256 to avoid repeated downloads across
projects; that does not require keeping historical server versions.

The CMS pointer uses channel schema v2 with the fixed name `current`,
issuance/expiry times and an exact manifest reference, without a generation.
The manifest keeps producer paths for local files; `artifact_key()` maps payloads to the platform directories
above. Repository IDs in metadata remain those selected by the producer.


## Channels

A channel is one signed pointer `NAME.p7m` with its objects below `NAME/`.
The default channel is `current`. Its keys are `current.p7m` and `current/`.
`--channel NAME` selects another channel with the same signer and bucket.
The pointer records the channel name. A client refuses a pointer of another channel.

The name has lowercase letters, digits, `.`, `_` and `-`.
`host`, `metadata` and `target` are reserved.

Target object paths contain the CPU architecture, not the ABI.
Two ABIs of one architecture therefore cannot share a channel.
The publisher refuses them with `multiple artifacts have the same current path`.

Select the channel from the target ABI:

| Target ABI | Channel | Publisher option | SDK client | Base `ember-update` |
|---|---|---|---|---|
| `netbsd-11.0` | `current` | none | none | default |
| `netbsd-11.99.11` (trunk) | `trunk` | `--channel trunk` | `"channel": "trunk"` | `ember_update_channel=trunk` in `rc.conf` |

One machine takes its OS sets and packages from the same channel with `ember-update`.
The `trunk` channel is temporary. When the `netbsd-11.0` packages retire,
publish trunk in the `current` channel and remove `trunk`.

Create a new channel with `binary-catalog.py compose` without `--current`.
Publish that release with `s3-release.py publish --channel NAME --expected-current absent`.
After that, `publish-additions.py --channel NAME` adds packages.

Publication deletes only obsolete objects of its own channel.
The `current` channel owns all of `current/`.
A named channel owns `NAME/host/`, `NAME/metadata/` and `NAME/target/`.
All channels of one prefix share the publisher lock.

A channel expires after its lifetime, seven days by default. Publish or refresh each channel.

`--prefix` is a key namespace for a separate repository, with its own channels.
Source builds of the SDK client still search reuse archives in the `current` channel.

## Publish

Provide credentials only to the publishing process, outside Git:

```text
EMBERBSD_S3_ENDPOINT
EMBERBSD_S3_REGION
EMBERBSD_S3_BUCKET
EMBERBSD_S3_ACCESS_KEY
EMBERBSD_S3_SECRET_KEY
```

```sh
python3 scripts/s3-release.py --host-prefix /work/host-pkg-llvm publish \
  /work/prepared-release/release.p7m --url https://emberbsd-pkg.oxteam.me \
  --trust-root trust/emberbsd-release-root.pem \
  --signer-directory /private/release-signer --expected-current absent
```

The example creates an initially empty repository. For an existing current,
use the verified snapshot hash as described below.

The publisher verifies local signatures and hashes, uploads missing packages
and new metadata, verifies new objects through public HTTPS, conditionally
switches `current.p7m`, then removes superseded files. Repeating the same
publication retains the current pointer and finishes any interrupted cleanup.
Keep the exact signed release envelope and archives after a failed attempt;
resealing equivalent metadata creates different bytes and is not recovery of
that publication. A transport, verification or cleanup failure alone requires
no package revision or release ID change.

For an add-only catalog update, `release.py seal-release --reuse-current
CURRENT_RELEASE.p7m` may fill a missing **non-index** artifact from an exact
record in that signed snapshot. The new draft still supplies the complete
merged inventory; every new or changed artifact must be local, and package
archives are verified with pkg_tools before signing. Indexes remain local so
the publisher can prepare the new catalog beside the release.

Publish that sparse release with both `--reuse-current` and the SHA256 of the
verified snapshot's `current.p7m` bytes:

```sh
CURRENT_SHA256=$(python3 -c 'import hashlib, pathlib; print(hashlib.sha256(pathlib.Path("/work/catalog/current.p7m").read_bytes()).hexdigest())')
python3 scripts/s3-release.py --host-prefix /work/host-pkg-llvm publish \
  /work/prepared-release/release.p7m --url https://emberbsd-pkg.oxteam.me \
  --trust-root trust/emberbsd-release-root.pem --signer-directory /private/release-signer \
  --expected-current "$CURRENT_SHA256" --reuse-current
```

Under the publisher lock, the tool authenticates current and its release
inventory. The candidate must retain each prior ID and platform except for
authorized withdrawals and superseded OS sets.
The publisher accepts a missing non-index payload only when its complete signed record
matches current. New and changed local objects receive normal size/SHA checks
and package signature checks; their public bytes are read back before switching.
For a reused object, HTTPS HEAD confirms that it is present with the signed
size. Its body is not downloaded or rehashed: the authenticated current record
is the reuse evidence, keeping large unchanged archives off the publisher's
disk and avoiding their transfer. Consumers verify downloaded bytes against the
signed SHA before installation. A missing reused object stops publication;
merge the latest snapshot and retry with its current-envelope SHA256.

The publisher checks up to four reused objects at a time. After a transport
failure it repeats the affected HEAD checks in sequence. It can also repeat
the public read of an immutable upload once after a transport failure.
These checks do not repeat a PUT. A certificate error, an HTTP error, or a
size or hash mismatch stops the operation before the channel switch.

When extending an existing catalog, preserve its current packages and sets.
When replacing an OS generation, exclude only the displaced members eligible for
retirement. Pass `--expected-current SHA256` from the verified snapshot.
This is a compare-and-swap precondition for that publication, not a package or
catalog version. Under the publisher lock, a changed current envelope stops a
different candidate before any upload or cleanup; merge the new catalog and retry.

An interrupted publication may finish the exact authenticated release already
selected by an unexpired current pointer. Its release ID, path, size and envelope
SHA256 must all match. Recovery verifies objects and finishes cleanup without
signing or switching the pointer again. A refresh or an expired pointer requires
the actual current hash; expiry during verification also stops a stale retry.
Use `--expected-current absent` for an initially empty repository and retain that
precondition when recovering the same publication. The option does not merge
catalogs. `publish-additions.py` obtains the hash from its authenticated snapshot
automatically; users never maintain a counter.

A create-only `.publisher-lock` serializes publication **and cleanup** across
publishers. The SDK publication commands defer `SIGTERM`, `SIGHUP` and
`SIGINT` until publication and cleanup finish and the lock is released.
A host crash or `SIGKILL` can leave the lock in S3. Its
`release_sha256` identifies the signed `release.p7m` in the producer's work
directory. Compare this digest and the start time with the producer. Remove
that exact object with the storage administrator's tools only when no publisher
is running, then retry. Current uses ETag compare-and-swap. HTTP 409/412
refuses a competing write. ETags are concurrency tokens, not integrity checksums.

A failed upload does not switch current. A failure after switching, including
cleanup failure, can leave a usable new current and extra old files: retry the
same input. Deletion never happens before public verification of current.

### Migrate detached OS archives

Use this one-time migration for OS archives that older publications left
without a reference. Approve the list using earlier signed releases or verified
release receipts. For each approved archive, take the exact artifact ID and
SHA256 from the authenticated current catalog.

Remove only the listed records from the draft and set a new `release_id` and
`created_at`. Keep all other catalog data, including the profile descriptor and
generation, exactly as it appears in the current catalog. Seal the draft and
pass one `--retire-os-set PROFILE:ID=SHA256` per record to the publisher.

```sh
python3 scripts/s3-release.py --host-prefix /work/host-pkg-llvm publish \
    /work/prepared-release/release.p7m --url https://emberbsd-pkg.oxteam.me \
    --trust-root trust/emberbsd-release-root.pem --signer-directory /private/release-signer \
    --reuse-current --expected-current "$CURRENT_SHA256" \
    --retire-os-set "sample-headless:${OLD_BOOT_ID}=${OLD_BOOT_SHA256}" \
    --retire-os-set "sample-headless:${OLD_BASE_ID}=${OLD_BASE_SHA256}"
```

Under the publisher lock, the SDK verifies the current profile descriptor,
the exact ID and SHA256, and the archive's OS-set type and target. The archive
must be a leaf with no references from any record in the current catalog.
After an interrupted cleanup, retry with the same signed candidate envelope
and publication inputs. Ordinary profile updates retire old members through
the signed dependencies and need no migration options.


## Check package names before a bulk build

After Ports writes its order, check the planned package names against one signed repository.
Run this maintainer command once for the batch. It needs permission to list the S3 package directory.

```sh
python3 scripts/s3-release.py --host-prefix "$HOST_PREFIX" check-package-names \
  --url "$PUBLIC_URL" --trust-root trust/emberbsd-release-root.pem \
  --repository netbsd-aarch64 --state "$STATE"
```

The command reads `STATE/packages` and the signed package metadata. Exact matches for the same root count as `reusable`.
For the remaining names it lists the selected host or target directory once.
Withdrawal records identify exact artifact IDs and SHA-256 values. The current and earlier signed releases supply their archive names.
Add `--history /path/to/release.p7m` for each earlier signed release that identifies removed archives by ID and SHA-256.
The JSON report lists each conflicting root, package name and next free revision above the known revisions for that version.
Exit status 3 means the report contains conflicts. Status 0 means the checked names are clear. Publication checks concurrent changes again.


## Optional maintainer command: publish built additions

Read the [maintainer publication procedure](s3-publish-additions.md#optional-maintainer-command-publish-built-additions).
