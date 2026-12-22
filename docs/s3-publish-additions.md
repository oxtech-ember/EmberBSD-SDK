# Publish completed Ports additions

## Optional maintainer command: publish built additions

`scripts/publish-additions.py` automates fetch, catalog composition, sealing and
publication for an **existing** current repository. It is an explicit maintainer
operation. Ordinary `ember-sdk install` and Ports builds never invoke it, inspect
publisher credentials or warn about missing keys. Setting S3 environment variables
does not enable publication. Only this command needs the S3 credentials above and
the release signing identity.

Use the [existing package-build input and Ports graph](binary-catalog.md#produce-a-catalog)
to declare the selected repository, host or target ABI, source revisions and a new
`release_id`. The graph belongs to the producer; `--dependency-phase runtime`
can export just its runtime edges. No second resolver or build graph is inferred
from the untyped bulk-build edges. Existing `packages` maps work directly;
archive filenames must be the producer's `PKGNAME.tgz` and match their metadata.
For `netbsd-11`, supply the [reference base trees](binary-catalog.md#check-the-netbsd-11-package-abi)
in the repository entry. A retry checks the same signed additions before upload.

To collect a completed Ports batch without writing hundreds of archive paths,
select one repository in the input and supply its state and archive directory:

```sh
python3 scripts/publish-additions.py package-build.json \
  --host-prefix /work/host-pkg-llvm --ports-root /work/EmberBSD-Ports \
  --state /work/aarch64/state --packages /work/aarch64/packages/All \
  --workdir /work/package-publication \
  --url https://emberbsd-pkg.oxteam.me \
  --trust-root trust/emberbsd-release-root.pem \
  --signer-directory /private/release-signer
```

The input can leave `packages` empty in this mode. `STATE/packages` names must
match successful `STATE/done` entries and graph versions. Completed packages
outside the supplied graph are ignored, so tasks can share one STATE directory.
For ready archives from a target build or a native Ports `cross-bulk.sh package` run,
pass `--receipt packaged` to the publisher or to `publication-candidates`. This selects archive checksums from
`STATE/packaged` and excludes roots in `STATE/package-failed`. Use the same
producer graph and archive directory. The option also works with `--follow`.
For a rolling publication, export the typed runtime graph once for the producer
inputs. Reuse it for each batch from those inputs. Add one `--state-root PKGPATH`
per completed archive to the command above, for example
`--state-root devel/lib --state-root net/app`. These paths replace the input roots and sets for this
batch. The publisher keeps the sets in the signed current repository and reuses
its matching runtime providers. Include each new local provider in the batch.
Other workers can finish while the publisher retries the same batch.

For a running build, compare its completed receipts with a signed snapshot:

```sh
python3 scripts/binary-catalog.py --host-prefix /work/host-pkg-llvm \
  publication-candidates package-build.json --current /work/current \
  --state /work/aarch64/state --packages /work/aarch64/packages/All \
  --trust-root trust/emberbsd-release-root.pem
```

Use the graph and state from the same producer. The command reads metadata.
`missing` lists completed roots absent from the selected repository.
`changed` lists roots with a different published package name and gives both names.
Pass the selected roots and their new runtime providers to `publish-additions.py`
with `--state-root`. The publisher checks each new archive and the live catalog.

Install available binary providers before `cross-bulk.sh build` takes the prefix read lock.
Use a binary-only SDK configuration for the producer's prefix and target.
Match the catalog's repository, `root`, and `pkgname` to the entries in `STATE/packages`.
Set `config` to the client configuration file. The following commands request two providers.
Check the package names and the empty `build_roots` list in the plan before installing.

```sh
ember-sdk --config "$config" catalog
ember-sdk --config "$config" plan --package devel/zlib --package graphics/png
ember-sdk --config "$config" install --package devel/zlib --package graphics/png
```

Read the catalog again after a successful installation. For each exact target match with
`action=installed`, write one `PKGPATH PKGNAME` line to the file selected by
`CROSS_BULK_BINARY_INSTALLED`. Ports checks `@native` entries separately in the host prefix.
If the prefix is busy, retry after its owner releases the lock. If `pkg_add`
rejects an archive, keep its error and build the affected provider from source.
Start `publish-additions.py --follow` after the Ports build acquires `STATE/build.lock`.

Use `publication-candidates --ready` to group newly completed roots whose runtime
providers satisfy the graph dependency patterns in the signed catalog or in the same batch. The
`ready` list puts providers first. If another build published a newer version, the
publisher keeps it and evaluates consumers against its signed package name. The `waiting` map lists unavailable direct
providers. Use `--hold-root PKGPATH` to hold a known bad provider and its
consumers. Supply the resulting roots to the publisher. It checks the package
dependency patterns, runtime files and producer paths before signing.

For a live Ports build, pass `--follow` to `publish-additions.py` with its
`--state`, `--packages`, producer graph, private work directory and usual signing
options. For a target repository, the follower selects verified archives from
`STATE/packaged` while Ports installs or replaces them in the build sysroot.
For host repositories it selects `STATE/done` by default. Pass `--receipt`
to select a specific receipt. After publication, install the released packages
from the signed S3 catalog in a control prefix and run `pkg_admin check`.
The follower reads completion receipts when they change and emits one JSON
result per batch. Selection and composition reuse immutable release indexes by their
signed digests for the duration of the command. The publisher reads the current
pointer from S3 for each snapshot. It checks signed current again when missing providers can
arrive from another producer. It drains the final receipts when the build
releases `STATE/build.lock`. Start the follower after the producer takes the lock.
For an SDK source install, pass the configured source state directory. The
publisher reads completed packages from the active source wave and drains
the merged receipts when the SDK releases the lock.
For a finished build, it scans once and exits. Keep the state directory through
the final scan. Use a new invocation when the producer or its graph changes.
The input release ID is the prefix for each batch ID. Each batch is tied to
its signed parent and checksums. A displaced parent triggers fresh selection.
If another publisher holds the S3 lock, the follower retries at `--interval`.
It keeps the prepared batch and checks the signed parent after it obtains the lock.
An archive failure stops the follower. Fix the archive or restart with
`--hold-root PKGPATH` to release the independent packages.

The publisher excludes roots in the current `failed`, `blocked` and `skipped`
files. Cross-bulk archives prior failures on resume. A target repository
selects target entries from the state.
For native publication, select a host repository and its native archive directory.
The state can mix target archives and native tools installed by cross-bulk.
Two-column `STATE/done` rows omit the archive checksum. Host rows ending in
the exact `native` marker record local tool installations. Each supersedes
earlier rows for that root, and the publisher skips it. Only rows with a valid
archive SHA256 are publishable, including host rows. Other marker values are
rejected.
The command adds successful roots to the explicit selection; selected sets retain
their normal complete runtime requirements. It verifies the producer's recorded
SHA256 for each archive it actually uses. State records do not replace the
producer's runtime or hardware acceptance checks.

The command authenticates current and preserves unrelated repositories, sets,
bootstrap, sysroots and OS sets. It rejects downgrades and incompatible retained
consumers. Increase the package version or revision when the installed output changes.

## Publish target packages with reuse keys

Build target packages with Ports `cross-bulk.sh build` or `selected-build`.
A direct `bmake package` invocation omits the producer records.
Keep `PACKAGES/All`, `PACKAGES/reuse-by-name` and `PACKAGES/reuse-keys` together.
The publisher checks [both records](binary-catalog.md#reuse-target-packages-from-another-build) against each new unsigned target archive.
A missing or stale record stops publication before the channel changes.
Native packages and signed inputs use their existing verification procedures.

Ports can report `STATE/packaged` before it writes the two records.
During a live build, `--follow` lists those roots in `pending_keys` and
continues with independent packages. It checks pending records when it detects
a reverse index change or the end of the build.

To add a missing key, rebuild with the same inputs and submit the archive
with a new `release_id`. The publisher fetches only the affected current
archives and checks their signed sizes and digests. It compares the files,
permissions, links, hooks and package metadata. It permits archive timestamps
and `BUILD_DATE` to differ. For timestamp-based Python caches, it checks
the source timestamp, size and packing-list checksum before comparing the code.
A match updates the signed summary and keeps the existing package bytes.
An existing key stays unchanged. A repeated publication skips those downloads.

Compare the keys with the [authenticated key list](s3-read.md).
Repeat the build with empty `STATE`, `PACKAGES` and `WRKOBJDIR` directories
and the same providers. Check each root for `signed-current` in `STATE/reuse`.
Use `STATE/reuse-misses` to diagnose a source build.

## Check the result and resume

JSON output includes the channel and counts for added, replaced and reused
packages, plus upload candidate count/bytes and `built: 0`. The same counts are
summarized on stderr. Upload candidates describe the batch, not network traffic:
a retry can reuse objects uploaded before the interruption. A fully unchanged
selection returns current without signing, switching its pointer or cleanup.

Keep the private workdir outside source packages and graphs. After an interrupted
operation, rerun the same command: a prepared signed batch is frozen and resumes
with its original expected-current hash. Keep that batch unchanged until it finishes, then use a new `release_id`
for additional packages. If another publisher changed current,
the current-hash precondition refuses to overwrite it; coordinate the writer before
starting. This tool does not bypass the existing publication lock.
For a single batch reviewed against an explicit parent, pass
`--expected-current SHA256`. The publisher checks this hash against the
authenticated HTTPS snapshot before composing the batch and keeps the normal
S3 compare-and-swap check. Repeat the same option when resuming the batch.

The next invocation after success removes only the previous operation's snapshot
and signed output, then reads fresh current. Producer archives, build objects and
shared caches remain intact. Only one batch's additional copies are retained for
retry; there is no local release archive. Initial channel creation and explicit
expiry refresh remain operations of `s3-release.py publish`.

`--prefix` optionally selects an owned repository namespace shared by S3 and
HTTPS. It must not contain unrelated files under `current/`. Endpoint, region
and bucket have explicit options; keys come only from environment variables.
S3 uses path-style URLs and SigV4, including paginated ListObjectsV2 for cleanup.
No redirects, external S3 library or client write credentials are required.

Package and immutable metadata objects use long immutable caching. Current uses
`no-cache, max-age=0, must-revalidate`. Single PUT supports objects up to 5 GiB;
multipart remains unsupported. The public endpoint must permit object GET;
403 on its root can simply mean directory listing is disabled.
