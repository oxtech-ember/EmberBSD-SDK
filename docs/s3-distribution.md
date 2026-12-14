# One current S3 repository

`scripts/s3-release.py` publishes one signed current package set and retrieves
authenticated metadata through HTTPS. It uses the standard library and the
selected Ports OpenSSL and pkg_tools. Installation is a separate layer.

Bodyless GET and HEAD requests retry transient disconnects up to three times.
Validated package transfers can resume with bounded HTTP ranges. Only complete
ranges enter the artifact SHA256 calculation. Invalid certificates, HTTP
responses and signed-byte mismatches stop verification. S3 writes and deletes
do not retry; publication recovery uses locks, conditional operations and
reconciliation.

## Choose a task

- <a id="layout-and-retention"></a>[Repository layout and retention](s3-publish.md#layout-and-retention)
- <a id="publish"></a>[Publish a release](s3-publish.md#publish)
  - <a id="migrate-detached-os-archives"></a>[Migrate detached OS archives](s3-publish.md#migrate-detached-os-archives)
- <a id="check-package-names-before-a-bulk-build"></a>[Check package names before a bulk build](s3-publish.md#check-package-names-before-a-bulk-build)
- <a id="optional-maintainer-command-publish-built-additions"></a>[Publish completed Ports additions](s3-publish-additions.md#optional-maintainer-command-publish-built-additions)
- <a id="read"></a>[Read signed catalog data](s3-read.md#read)
- <a id="trust-and-lifetime"></a>[Trust and lifetime](s3-trust.md#trust-and-lifetime)
- <a id="validation-boundary"></a>[Validation boundary](s3-validation.md#validation-boundary)
- <a id="reuse-a-target-build"></a>[Reuse a target build](s3-read.md#reuse-a-target-build)
