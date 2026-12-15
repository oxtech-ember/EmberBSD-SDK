# Minimal SDK client

For an application, [prepare dependencies once](applications.md#first-build).
Use `app build` after each edit. Use [the installer](bootstrap-client.md) for a new SDK.

The client connects the signed `current` catalog to pkg_tools and the Ports
package selector. It prefers compatible installed packages, then published
binaries, and builds missing roots through Ports. Network, integrity and
signature failures stop the operation.

One configuration describes the native prefix, optional target sysroots, or a
live target installation. Tasks share configured prefixes, package databases
and a bounded SHA256 cache. Selection is versionless; configuration supplies
the host and target ABIs. Installation verifies the complete binary selection
before using pkg_add. Target sysroots use alternate-root and no-script mode.

## Topics

- <a id="use-the-client"></a>[Configure the client](sdk-client-install.md#use-the-client)
- <a id="installed-versions-and-updates"></a>[Install and update components](sdk-client-install.md#installed-versions-and-updates)
- <a id="application-compiler-and-sysroot"></a>[Install a compiler and sysroot](sdk-client-application.md#application-compiler-and-sysroot)
- <a id="missing-binaries-and-source-builds"></a>[Build missing packages](sdk-client-packages.md#missing-binaries-and-source-builds)
- <a id="target-packages"></a>[Install target packages](sdk-client-target-packages.md#target-packages)
- <a id="cache-and-interruption"></a>[Cache and interrupted downloads](sdk-client-cache.md#cache-and-interruption)
- <a id="client-artifact-and-validation-boundary"></a>[Client artifacts and validation](sdk-client-artifact.md#client-artifact-and-validation-boundary)
  - <a id="download-one-release-artifact"></a>[Download a release artifact](sdk-client-install.md#download-one-release-artifact)
  - <a id="download-an-os-update-for-the-installed-profile"></a>[Download an OS update](sdk-client-install.md#download-an-os-update-for-the-installed-profile)
  - <a id="packages-on-a-running-emberbsd-device"></a>[Install on a running EmberBSD device](sdk-client-target-packages.md#packages-on-a-running-emberbsd-device)
  - <a id="host-replacement-stage"></a>[Replace host tools in a stage](sdk-client-target-packages.md#host-replacement-stage)
  - <a id="packages-in-a-target-llvm-sysroot"></a>[Install packages in a target sysroot](sdk-client-target-packages.md#packages-in-a-target-llvm-sysroot)
