# Read packages and artifacts from S3

## Read

```sh
python3 scripts/s3-release.py --host-prefix /work/host-pkg-llvm fetch \
  --url https://emberbsd-pkg.oxteam.me \
  --trust-root trust/emberbsd-release-root.pem \
  --output /work/catalog \
  --repository darwin-arm64
```

For an explicit HTTP CONNECT proxy, place `--https-proxy http://host:port`
before the subcommand. TLS authentication still verifies the final HTTPS server;
proxy environment variables are not selected automatically.

The output parent must exist and the output directory must be new. The reader
verifies current, its exact manifest and selected index sizes/hashes, then
publishes the local snapshot without persistent channel replay state. Indexes
stream to disk; package archives are not downloaded. If superseded metadata
disappears during reading, it retries once only when current has changed.
An ordinary missing file, invalid signature or corrupt bytes is an error. Public
snapshot export uses atomic no-replace directory publication; client reads and
artifact downloads use private temporary metadata cleaned up after the operation.

Download one artifact by its exact ID from authenticated current. Use a
directory owned by the calling user. Only its owner may write to it. For a
privileged download, select a path controlled by root. On EmberBSD, a private
work directory on FFS is suitable.

```sh
mkdir -m 700 "$HOME/client-download"
python3 scripts/s3-release.py --host-prefix /work/host-pkg-llvm fetch-artifact \
  --url https://emberbsd-pkg.oxteam.me \
  --trust-root trust/emberbsd-release-root.pem \
  --artifact bootstrap-netbsd-amd64-client --output "$HOME/client-download/ember-sdk.pyz"
```

For an EmberBSD aarch64 device, select `bootstrap-netbsd-aarch64-client`.
This portable Python zipapp requires Python 3.15 and native pkg_tools already
installed on the device; it does not contain a compiler or a Python runtime.

The command verifies the signed channel and release and the selected artifact's
size and SHA-256 before atomically creating or replacing the regular output file.
A sibling `.sdk-lock` serializes writers; download or verification failure leaves
the previous file intact. After an interruption the verified replacement may have
committed; rerunning is safe. It does not install packages or choose a platform. A standalone client can be
run with the selected Python and an explicit `--config` JSON file; deployment
to another host is an administrator operation.

Choose package sets from the snapshot with `scripts/binary-catalog.py plan`.
The [SDK client](sdk-client.md) finishes downloading and verifying its whole selection
before modifying installed state; if the server has removed a superseded
package, it re-reads current and re-plans first. These installation operations
remain separate from the metadata-only fetch command.

The `pkg_summary` format is unchanged. Direct stock pkgin does not authenticate
our manifest or select its metadata snapshot: its verified repository adapter
remains a separate integration. This tool does not claim a working pkgin install.


## Reuse a target build

Ports requests one authenticated snapshot at the first local miss in a
build. Use an empty output path for the snapshot, inside a private work
directory. These operations need the SDK trust root and public HTTPS access.

```sh
"$sdk/bin/python3.15" -B scripts/s3-release.py --host-prefix "$sdk" fetch \
    --url "$url" --trust-root trust/emberbsd-release-root.pem \
    --output "$work/snapshot" --list-reuse-keys
"$sdk/bin/python3.15" -B scripts/s3-release.py --host-prefix "$sdk" fetch-reuse \
    --url "$url" --trust-root trust/emberbsd-release-root.pem \
    --snapshot "$work/snapshot" --reuse-key "$key" --output "$work/package.tgz"
```

The first command prints only the available target keys. If several records
claim a key, the SDK [omits that key](input-keys.md) and warns on standard
error. A list entry is a lookup hint. The second command verifies the signed channel and its
lifetime, release, catalog and summary before download. It verifies the
archive size and SHA256 before the atomic rename. Exit status 4 means no
matching package. A missing, expired or invalid snapshot cannot supply
a package. Ports can continue with the local source recipe. The format is
in [binary catalogs](binary-catalog.md#reuse-target-packages-from-another-build).
