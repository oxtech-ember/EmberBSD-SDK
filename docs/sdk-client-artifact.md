# Standalone client artifacts

## Client artifact and validation boundary

```sh
python3 scripts/package-client.py --output /work/ember-sdk.pyz
python3 /work/ember-sdk.pyz --config /work/client.json install --set host-fetch
```

The zipapp contains the SDK Python modules, license and public signing root.
It needs no SDK/Ports checkout for binary operations and contains no compiler,
sysroot, tests or private keys. It requires the selected Python/native runtime;
its archive size is **not** the size of a self-contained initial SDK.
A [self-contained initial runtime](bootstrap-client.md) supplies these tools
on Darwin arm64. pkg_add prefix relocation alone does not rewrite binary load
paths or producer paths in scripts. Only host packages explicitly qualified by
the publisher's signed prefix-independent contract may use another prefix;
unqualified packages still require the archive's declared destination.
The sysroot delivery and compiler-binding contracts do not establish availability
of a compiler/sysroot pair on current. Clean-host C/aarch64 execution remains
separate distribution acceptance work until a published pair passes that check.

The current self-contained archive is authenticated by the release referenced
by [`current.p7m`](https://emberbsd-pkg.oxteam.me/current.p7m). The self-contained
bootstrap covers Darwin arm64/macOS 27. The signed `bootstrap-darwin-arm64-client` zipapp
lets [existing Darwin users run the new client](applications.md#use-the-published-client) with SDK Python 3.15.
The separate
`bootstrap-netbsd-aarch64-client` zipapp uses an installed Python 3.15 and
native pkg_tools. On an EmberBSD 11 aarch64 VM it reads 14 installed runtime
packages and plans the Python closure without downloads. The native signed
package lifecycle regression also passes installation hooks and replacement.
This checks package operations, not a compiler, graphical session or device
hardware.

Checks cover shared dependencies, repeat installation, missing binaries versus
broken downloads, resumed transfers, insufficient disk, wrong platforms,
escaping archive links and target scripts. A native installation test uses real
pkg_tools and signed fixture archives. These contracts do not themselves prove
a complete portable compiler or application execution on EmberBSD. The source-free zipapp
also reads the live public current and reuses installed fetch/OpenSSL on the
developer host without downloading or rebuilding them.
`tests/test_package_state.py` covers actual-pkgdb update selection, independent
repositories, removed packages, catalog additions, offline versions and CLI
dispatch. These fixture checks do not establish live update acceptance.
