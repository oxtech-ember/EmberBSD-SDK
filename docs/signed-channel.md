# Signed channel contract

This page defines the current channel pointer and the coordinated v2 cutover. See the [signed releases index](signed-releases.md) for the complete format.

## Channel: `emberbsd.channel.v2`

```json
{
  "schema": "emberbsd.channel.v2",
  "channel": "current",
  "issued_at": 1793664000,
  "expires_at": 1794268800,
  "release": {
    "id": "2026.11.03-1",
    "path": "current/metadata/<64 lowercase hex>/release.p7m",
    "size": 4321,
    "sha256": "<64 lowercase hex>"
  }
}
```

The channel has no version counter. `issued_at` and `expires_at` are Unix
seconds, with validity `issued_at <= now < expires_at`; they bound validity,
not package identity. The expected channel name is a client input to the
generic verifier; S3 delivery fixes it to `current`. The reference hashes the
complete release CMS envelope, whose ID must match the authenticated release.
Envelopes are limited to 16 MiB, embedded content to 15 MiB. Payloads are
streamed for hashing.

`verify-channel` verifies channel and release signatures and their exact binding.
It does not keep a local channel history or replay floor. Installers verify
hashes and signatures for selected components and refuse downgrades relative
to their installed package database. Package and OS versions are independent;
a catalog change does not require reinstalling unchanged components.

Signatures prove authenticity, not that a catalog is the newest one. An attacker
holding an older, still-valid signed catalog and archives can hide a newer
publication until expiry. Deleting old files on the origin does not erase such
copies. The client does not claim remembered catalog freshness; it still rejects
expired metadata, corrupted content and unsigned packages. No CLI option disables
signatures or time checks. Fix the clock or obtain fresh metadata when those
checks fail.

`verify-release` verifies a locally supplied signed release and all payloads,
including current certificate validity. Offline verification is not installation.
### Cutover to the single channel contract

Update publisher and client tooling together before switching the public channel
to v2. Repackage and deliver the client zipapp/bootstrap as part of that separate
release operation; publishing source code does not update installed clients.
Old v1 channels are rejected, not translated. Old `--expected-generation` and
channel `--state` options have no aliases. Existing installed package databases
and valid package caches are retained: they are not channel state.

The new client does not read or create former channel-state files. Those files
are obsolete. Migrate through the single v2 current contract with the intended
complete inventory and the existing publication lock/conditional-write rules.
Preserve installed packages and signature verification throughout the cutover.
