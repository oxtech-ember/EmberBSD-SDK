# Install the SDK client

The Darwin arm64 bootstrap runs on macOS 27 or newer. It installs the SDK
client and native tools. It does not include a compiler, target sysroot, GUI,
or source checkout. Linux users should follow the [Linux bootstrap](linux-bootstrap.md).

The default prefix is `/opt/emberbsd`. Run the installer as the ordinary SDK
owner. Use a new empty directory owned by that user. Only directory creation
and the first ownership change need administrator rights. Keep existing
installations at their selected paths and use their own `bin/ember-sdk`.

```sh
(
  set -e
  if [ -e /opt/emberbsd ] || [ -L /opt/emberbsd ]; then
    echo 'Check the existing prefix before installation.' >&2
    exit 1
  fi
  curl -fL https://raw.githubusercontent.com/oxtech-ember/EmberBSD-SDK/main/scripts/install-sdk.sh -o install-sdk.sh
  if [ ! -d /opt ]; then sudo mkdir -m 0755 /opt; fi
  sudo mkdir -m 0755 /opt/emberbsd
  sudo chown "$(id -un)" /opt/emberbsd
  sh install-sdk.sh
)
```

After installation, list and install the native sets that you need.

```sh
/opt/emberbsd/bin/ember-sdk list
/opt/emberbsd/bin/ember-sdk plan --set host-fetch
/opt/emberbsd/bin/ember-sdk install --set host-fetch
/opt/emberbsd/bin/ember-sdk install --set sdk-source-tools
```

For another prefix, pass its absolute path to the installer, then use that
prefix's client. The installer accepts a missing destination or an empty
directory owned and writable by the current user with no group or world write
bits. It refuses to replace a nonempty prefix. It does not change existing
ownership or permissions or run downloaded code with elevated privilege.
Choose a path without spaces or shell metacharacters, as required by Ports.

For the development commands in `ember-sdk app`, see
[the published client](applications.md#use-the-published-client).
Darwin arm64 client 0.27 can download the new client without a source checkout.

## Installation paths

Keep the prefix path stable while its tools are in use. Before moving a prefix,
stop its processes, copy it, and run the copied `bin/ember-sdk installed`. The
client updates indexed paths and registers the package database. Only first
installation runs package hooks. Earlier published clients, including Darwin
0.27, require their original installation path. See the
[maintainer procedure](bootstrap-client-maintainers.md) for relocation and
legacy recovery details.

The default state and cache live under `var/sdk` and `var/cache/packages`.
Use `--config /absolute/client.json` for explicit configuration and common
Ports source-build inputs. A missing binary reports the required inputs. With
a published compiler set and target sysroot, `ember-sdk install --set sdk-c
--target aarch64` installs the target compiler commands. Repeating `install`
also applies compatible component updates. See the [client update boundary](sdk-client.md#cache-and-interruption).
