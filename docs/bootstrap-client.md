# Install the SDK client

The Darwin arm64 bootstrap requires macOS 27 or newer.
It supplies Python, package tools and the SDK client.
Add compilers, target libraries and a sysroot only for the selected task.
On Linux, follow the [Linux bootstrap](linux-bootstrap.md).

## First installation

Run the installer as the SDK owner. It creates `$HOME/EmberSDK` without administrator access.

```sh
curl -fL https://raw.githubusercontent.com/oxtech-ember/EmberBSD-SDK/main/scripts/install-sdk.sh -o install-sdk.sh &&
  sh install-sdk.sh
```

For a different location, pass an absolute path to the installer, for example
`sh install-sdk.sh "$HOME/EmberSDK-dev"`. The parent directory must exist.
Use a missing directory or an empty
one that you own and can write. Group and other users must have no write access.
Ports requires a path without spaces or shell metacharacters.
The installer preserves existing permissions and refuses to replace a nonempty installation.

## Use the SDK

Set `sdk` to your existing prefix or the new installation path.
Add its commands to the current shell.

```sh
sdk="$HOME/EmberSDK"
export PATH="$sdk/bin:$PATH"
ember-sdk app --help
```

- [Build a Python application](applications.md#first-build) with the bootstrap alone.
- [Prepare a compiled application](applications.md#first-build) with a compiler and target sysroot.
- [Use a signed client](applications.md#use-the-published-client) if your installed client lacks the required commands.
- [Install or update components](sdk-client-install.md#installed-versions-and-updates) in an existing SDK.

## Installation paths

Keep one compatible host prefix. Store projects and build trees separately.
The default state and package cache use `var/sdk` and `var/cache/packages` inside the prefix.
Use `--config /absolute/client.json` for [shared Ports inputs](sdk-client-packages.md).

Before you move an SDK, stop its processes and keep the original until validation passes.
For a relocatable client, run the copied `bin/ember-sdk installed` first.
It binds indexed paths and the package database at the new location.
Only a fresh installation runs package hooks.
See [relocation checks](distribution.md#qualify-relocation-and-host-platforms)
and [recovery for a client bound to one path](bootstrap-client-maintainers.md).

The SDK sets the package signing certificate for its own `pkg_info`.
For an existing SDK, run the updated client once with write access to the prefix.
It keeps an explicit `CERTIFICATE_ANCHOR_PKGS` setting from the owner.
