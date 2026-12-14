# SDK and Ports maintenance tools

## Plan Ports updates

`emberbsd_sdk.ports_plan` provides `PORTS_PLAN_API = 1`. It validates evaluated
package graphs, creates immutable locks and update plans, and checks explicit
result receipts against current artifact bytes. It never executes producers.
See [Ports update plans](ports-plan.md) for schemas, CLI commands, and limits.


## Prepare and tag a release

`emberbsd_sdk.ports_release` provides `PORTS_RELEASE_API = 2`. It prepares the
canonical source version and a source manifest before building. It creates
release tags for those sources without build receipts or check logs.
See [release preparation](release-tags.md) for the two-phase procedure and limits.

For bounded Libtool configuration text, use the [scalar parser](libtool-config.md).


## Run diagnostic fuzz checks

`emberbsd_sdk.fuzz_check` provides `FUZZ_CHECK_API = 1`. It runs prepared host
libFuzzer targets and corpus replays with the explicitly recorded production
compiler family through the shared process backend. Version 2 manifests record
Clang or the explicit GCC alternative; version 1 retains GCC16 replay.
See [diagnostic fuzz checks](fuzz-check.md) for manifests and evidence limits.


## Normalize a Gitiles source archive

`emberbsd_sdk.gitiles` provides `GITILES_API = 1`. `normalize(raw,
expected_tree, *, root_name=None)` checks bounded Gitiles archive contents against
an explicitly pinned Git tree and emits a deterministic uncompressed tar.
Paths, duplicate and case-colliding names, links and special files are checked
before output. With no root name it preserves the existing GN tar format; a
selected safe root name produces an archive for `sourceprep.extract_archive`.
The caller selects and obtains the archive and verifies the commit-to-tree
mapping; this API does not fetch sources or establish provenance by itself.
