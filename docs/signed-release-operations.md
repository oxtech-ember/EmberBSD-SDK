# Sign and verify releases

Use the selected Ports prefix for signing operations. See the [release format](signed-release-format.md) and [channel contract](signed-channel.md) before publishing.

## Keys and commands

Use an existing compatible Ports prefix; signing needs no compiler or sysroot.
Start with `python3 scripts/release.py --help`. Below, `release` abbreviates that
invocation using the selected Ports Python, with
`--host-prefix /absolute/native-prefix` before the subcommand.

```sh
release create-root /private/signing/root
release issue-signer --root-directory /private/signing/root /private/signing/release-2026
release sign-package --trust-root /private/signing/root/certificate.pem \
  --signer-directory /private/signing/release-2026 --output signed.tgz unsigned.tgz
release seal-release --trust-root /private/signing/root/certificate.pem \
  --signer-directory /private/signing/release-2026 --directory /repository/releases/example \
  --output /repository/releases/example/release.p7m inventory.json
release seal-channel --trust-root /private/signing/root/certificate.pem \
  --signer-directory /private/signing/release-2026 --directory /repository \
  --output /staging/current.p7m channel.json
release verify-channel --trust-root /installed/trust/root.pem --directory /repository \
  --channel current /staging/current.p7m
release verify-release --trust-root /installed/trust/root.pem \
  --directory /repository/releases/example /repository/releases/example/release.p7m
```

Inventories use the schemas above. Sealers fill/recompute `size` and `sha256`,
so those two fields may be omitted in producer inputs. Other fields are checked
before accessing payloads. Sealing a channel verifies the referenced release
metadata; release sealing already checked its payloads. Sign native packages
explicitly before generating the index.
### Developer disk usage

The format separates download bytes from expanded payload bytes and identifies
identical compressed objects by SHA256. A binary client can therefore share one
content-addressed cache across releases and target profiles, download only
missing objects and keep one compatible installation of shared host tools.
Separate runtime, development, documentation and debug producer artifacts
where useful. Package the selected bootstrap components and metadata; keep source checkouts and build trees outside the bootstrap payload. Kernel-only work needs no application sysroot.

The installer must account for cache misses, new expanded components and peak
staging/rollback space before writing. Reflinks or hardlinks are optional local
optimizations only where mutation semantics allow them. Never share a writable
sysroot file with the immutable cache through a hardlink. Cleanup must preserve
components referenced by other projects, active tools and any explicitly retained
recovery artifacts. Cache limits and explicit garbage collection belong to the binary
client stage, not this signing command.

Key directories must be new (0700); private keys use 0600. Generated keys are
unencrypted PEM for the native pkg_tools signer. After issuing the leaf, keep
the root on protected offline storage with an encrypted administrator-controlled
backup. Keep only the leaf key on the signing machine. Neither private key
belongs in Git, S3, packages, images, logs or bootstrap. S3 credentials are separate.
Roots last 3650 days; leaves at most 365 days. Rotate the leaf into a new directory
under the same root; installed clients retain their root. CRL/OCSP and trusted
timestamping are not implemented. Root replacement needs trusted provisioning.
## Checks and integration boundary

`tests/test_release_catalog.py` covers the strict contract and concurrent atomic
state without external tools. `tests/test_release_signing.py` uses real OpenSSL
and pkg_tools, disposable roots, negative signature/time cases, leaf rotation,
complete release/channel verification and offline recovery. Run with
`EMBERBSD_TEST_HOST_PREFIX=/absolute/native-prefix`; without this input crypto
tests are skipped, not executed acceptance.

On 2026-11-03 the 32 catalog contracts and 10 signing/path contracts passed on
macOS arm64 with CPython 3.15.2, Ports OpenSSL 4.1.0 and pkg_install-20260227nb21.
The [Ports correction](https://github.com/oxtech-ember/EmberBSD-Ports/commit/1cafb55f)
also passes its native full-block and missing-input regression. This establishes
host protocol interoperability, not an on-device updater or a published channel.

S3 transport, the minimal bootstrap installer, pkgin integration and on-device
OS update/rollback are subsequent consumers of this contract. They must reuse
the provisioned root and format; this command does not implement them.
The protocol uses standard [OpenSSL CMS](https://docs.openssl.org/3.5/man1/openssl-cms/)
and [pkg_tools X.509](https://man.netbsd.org/pkg_admin.1) signatures.
