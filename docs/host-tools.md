# Shared host tools

SDK host commands and related Ports controllers use CPython 3.15 and its
standard library. Keep one implementation of each operation. Put reusable
mechanisms in `src/emberbsd_sdk`; keep compiler recipes and package policy in
their Ports owners. Imports do not download, build, install, change directories
or modify process environment.

## Choose a topic

- <a id="select-the-source-and-interpreter"></a>[Select source and interpreter](host-tools-process.md#select-the-source-and-interpreter)
- <a id="check-inputs-and-side-effects"></a>[Check inputs and side effects](host-tools-process.md#check-inputs-and-side-effects)
- <a id="run-a-logged-producer"></a>[Run a logged producer](host-tools-process.md#run-a-logged-producer)
- <a id="inspect-an-installed-tree"></a>[Inspect an installed tree](host-tools-filesystem.md#inspect-an-installed-tree)
- <a id="inspect-one-process-identity"></a>[Inspect a process identity](host-tools-filesystem.md#inspect-one-process-identity)
- <a id="publish-an-owned-directory"></a>[Publish an owned directory](host-tools-filesystem.md#publish-an-owned-directory)
- <a id="read-a-binary-producer-stream"></a>[Read a binary producer stream](host-tools-filesystem.md#read-a-binary-producer-stream)
- <a id="inspect-raw-tar-records"></a>[Inspect raw tar records](host-tools-artifacts.md#inspect-raw-tar-records)
- <a id="partition-a-package-stage"></a>[Partition a package stage](host-tools-artifacts.md#partition-a-package-stage)
- <a id="keep-acceptance-separate"></a>[Separate production and acceptance](host-tools-artifacts.md#keep-acceptance-separate)
- <a id="plan-ports-updates"></a>[Plan Ports updates](host-tools-maintenance.md#plan-ports-updates)
- <a id="prepare-and-tag-a-release"></a>[Prepare and tag a release](host-tools-maintenance.md#prepare-and-tag-a-release)
- <a id="run-diagnostic-fuzz-checks"></a>[Run diagnostic fuzz checks](host-tools-maintenance.md#run-diagnostic-fuzz-checks)
- <a id="normalize-a-gitiles-source-archive"></a>[Normalize a Gitiles source archive](host-tools-maintenance.md#normalize-a-gitiles-source-archive)
