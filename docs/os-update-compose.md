# Compose an OS update of a device profile

A device profile takes its OS update from one signed descriptor. The record name is
`os-update-PROFILE`. The descriptor names a generation and the base, comp, etc and
boot sets of one OS commit. The profile is `ember/image/os-profiles/PROFILE.json`
in the OS source.

These steps produce a signed candidate release. Only the last step publishes it.

## 1. Build the sets

Build the sets of the target architecture with a finished release stage.
Follow [build inputs and commands](os-release-build.md#build-inputs-and-commands).
An aarch64 profile uses `--profile aarch64-sysroot`. The sets and `BUILDID` are in
`release/evbarm-aarch64/binary/sets` of the stage destination.

## 2. Build the boot set

```sh
"$sdk/bin/python3.15" -IBS scripts/build-os-boot-set.py \
  --release-stage /absolute/release-stage \
  --profile a133-ys-m33 \
  --output /absolute/new-kernel-build \
  --jobs 8
```

The command reads the OS source, compiler, host tools and prepared sources from
the stage receipt. It runs `ember/build-kernel.sh` with the kernel of the profile.
The OS source must stay clean at the commit of the stage. The result is
`boot-set` in the output directory.

## 3. Fetch the current release

```sh
"$sdk/bin/python3.15" -IBS scripts/s3-release.py --host-prefix "$sdk" fetch \
  --url "$url" --trust-root trust/emberbsd-release-root.pem --output /absolute/snapshot
```

Make [delta records](signed-release-format.md#delta-records-of-a-set) when the current release
already has this profile.
Publication refuses a changed base, comp or boot set without them.

## 4. Compose and sign the candidate

```sh
"$sdk/bin/python3.15" -IBS scripts/compose-os-update.py \
  --host-prefix "$sdk" \
  --trust-root trust/emberbsd-release-root.pem \
  --signer-directory /absolute/signer \
  --snapshot /absolute/snapshot \
  --sets /absolute/sets \
  --boot-set /absolute/new-kernel-build/boot-set \
  --output /absolute/candidate
```

Add `--deltas` for the output of `os-delta.py build`. The command prints the
generation, the added and removed records, and `expected_current`.

### Generation

The composer takes the published generation of the profile plus one. The first
publication of a profile has generation 1.

An image can already carry a generation that no release has. A device with that
image accepts only a higher generation, or the identical descriptor. It refuses
a different descriptor with the same generation. Select the first acceptable
value with `--min-generation`. For example, an image with generation 1 needs
`--min-generation 2`.

The installed descriptor is `/var/db/ember-update/os-release.json` on the device.

## 5. Publish

Publication is a separate maintainer action. See [S3 and HTTPS](s3-distribution.md).

```sh
"$sdk/bin/python3.15" -IBS scripts/s3-release.py --host-prefix "$sdk" publish \
  --url "$url" --trust-root trust/emberbsd-release-root.pem \
  --signer-directory /absolute/signer \
  --reuse-current --expected-current SHA256 \
  /absolute/candidate/release.p7m
```

Use the `expected_current` value of the composer. The publisher then refuses a
current release that changed after the fetch.
