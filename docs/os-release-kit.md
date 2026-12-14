# Prepare and publish an OS release kit

This guide covers kit verification, optional qualification receipts, immutable publication and validation limits. Build inputs are in [Build an OS release](os-release-build.md).

## Prepare a kit

```sh
python3 scripts/os-release.py --profile aarch64-sysroot \
  prepare /absolute/build /absolute/new-kit
python3 scripts/os-release.py --profile aarch64-sysroot verify /absolute/new-kit
python3 scripts/os-release.py --profile amd64 \
  prepare /absolute/build /absolute/new-amd64-kit --os-source /absolute/EmberBSD
```

Preparation requires a new output directory. A failed preparation leaves a
partial kit for inspection. Do not publish it.

For amd64, SDK calls the OS `ember/tests/installer-image.py` contract with the
actual image, source ID, version and GitHub host. `--os-source` selects that
checker independently from the build source. The checker must match its tracked
HEAD bytes. New manifests record its commit and SHA256 separately; they never
replace the producer's source identity. This permits a current Python checker
to inspect a preserved historical build. The tool defaults to the recorded OS
checkout for a build with a schema 2 or later profile. Historical exported trees need `--os-source`.

The amd64 kit takes sets from the actual ISO and verifies its embedded SHA512.
It compares the boot and installed kernel bytes and checks USB gzip integrity.
It includes the ISO, compressed USB image, required sets, release notes and
hash manifests. Optional omitted sets are named in the manifest.
The AArch64 kit checks required headers, CRT, libraries, loader architecture,
kernel build identity and the exact base/comp output receipts. It carries the
etc set exactly when the build profile records it.

Verification rejects extra files, missing files, symlinks, changed bytes,
unsafe or duplicate names, mixed source IDs and assets of 2 GiB or more.
It uses the original file order for SHA256 receipt checks.
Each asset is hashed once per verification. The `SHA256` file and the
build-output receipts are compared with those digests. A kit that `prepare`
has just sealed is not hashed again; only its sizes are checked.
## Optional qualification receipt

A person starts publication deliberately and does the release checks.
`publish` needs no qualification receipt. To record target results in the kit,
prepare it with `--qualification`. Run actual target checks first. The checker
validates receipt bindings; it cannot establish that claimed execution occurred.
For amd64, follow the OS
[VM installation guide](https://github.com/oxtech-ember/EmberBSD/blob/main/usr.sbin/sysinst/docs/vm-installation.md).
The receipt binds `source_commit`, `image_sha256`, `usb_image_sha256` and
`installed_kernel_sha256`. Its `checks` object must record true for:

- `local_install`, `https_install`, `first_boot_without_media`, `reboot_persistence`.
- `tls_reject_unknown_ca`, `tls_reject_wrong_name`, `tls_reject_missing_anchors`.
- `http_404_rejected`, `github_redirect`.

AArch64 uses the [target receipt](aarch64-sysroot-release.md).
Prepare another new kit with `--qualification /absolute/receipt.json`.
Without that option, the release notes state that no receipt is bound.
## Immutable publication

```sh
python3 scripts/os-release.py --profile amd64 draft /absolute/new-amd64-kit
python3 scripts/os-release.py --profile amd64 publish /absolute/new-amd64-kit
python3 scripts/os-release.py --profile amd64 verify-remote /absolute/new-amd64-kit
```

Use the same operations with `--profile aarch64-sysroot` for development sets.
The GitHub CLI needs `release verify` and `release verify-asset`, release write
access and permission to read the immutable-release setting. The publisher
does not change that setting. Source must belong to the OS repository's `main`.

Tags remain `build-FULL_OS_COMMIT-amd64-no-x11` and
`build-FULL_OS_COMMIT-aarch64-sysroot`. A draft can resume only with identical
assets and metadata. Published releases forbid asset writes. Foreign tags,
extra files and different bytes stop publication. The publisher never clobbers.
The local kit is verified and hashed once, when the publisher starts. Later
steps compare remote digests and downloads with those digests, and detect a
changed local kit by its file identity (size, inode and times). They do not
hash the local kit again.
It downloads and checks every asset, publishes an immutable prerelease without
changing `latest`, and verifies release and per-asset attestations.
If attestation verification fails after publication, retain the published
state and retry `verify-remote`; do not delete or replace its tag or assets.

For amd64, perform a separate GitHub-native installation and download check
before adding an accepted kit to download navigation. A custom download domain
needs its own accepted HTTPS frontend; a DNS alias alone is insufficient.
## Compatibility and validation limits

Existing schema 1 amd64 and `emberbsd.aarch64.sysroot.v1` manifests remain
verifiable without rewriting their receipts. Their bootstrap GCC12 provenance
stays explicit. It is not evidence for the current compiler/runtime profiles.
Historical schema 2 receipts retain their source, compiler, runtime and command
checks. They do not establish native toolset qualification. New Clang plans use
schema 7 or 8 and bind the selected native prefix. Builds use the OS native command mapping. Existing immutable tags must not
be repurposed.

Run `python3 -B -m unittest discover -s tests -p 'test_*.py'`.
The release tests exercise archive composition, optional qualification binding, actual
fixture command dispatch, failure isolation and immutable remote-state refusals.
They do not build an OS, run a VM, inspect hardware or write GitHub releases.
The Clang complete-release sequence needs an actual full build and target
acceptance before its binaries can be called qualified.

The automatic SDK workflow runs host contracts only. The manual
[OS release workflow](../.github/workflows/os-release.yml) requires a prepared
self-hosted runner labelled `emberbsd-release`. It requires explicit clean
source pins, workspace, distfiles directory, independent host/target compiler
families, and the matching LLVM source or GCC runtime/archive/pkgsrc inputs. Missing
inputs fail; the job does not substitute another compiler or report a skipped
producer as a successful binary build. This migration does not establish that
such a runner exists or qualify its complete producer pipeline.

For a developer-reviewed target ELF object-tool transition, the same scoped
`--compatible-target-tool ROLE:OLD_SHA256:NEW_SHA256` option documented in
[sysroot builds](sysroot.md) is available in incremental object mode.
