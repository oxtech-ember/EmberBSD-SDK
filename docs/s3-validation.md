# S3 distribution validation

## Validation boundary

The validated native catalog contained fetch, OpenSSL, mksh, digest, nawk, nbsed,
nbpatch, mktools and cwrappers for Darwin arm64, alongside the
[self-contained initial SDK](bootstrap-client.md). Select `host-fetch` or
`sdk-source-tools` to reuse installed bootstrap dependencies. In the validation
run with 16 bootstrap packages, source tools added seven packages with a
402,470-byte download and 1,513,876 unpacked bytes. Repeating the installation
downloaded nothing. That bootstrap archive was 38,862,758 bytes and contained
117,540,506 bytes of regular files. The Darwin arm64 bootstrap requires macOS 27+,
with no preinstalled Python, compiler or SDK. First installation, signed fetch
addition and HTTPS execution are checked with producer-prefix reads denied.
Compiler acquisition, target sysroot delivery and EmberBSD execution remain
separate acceptance work. The [current pointer](https://emberbsd-pkg.oxteam.me/current.p7m)
selects the active release. Its signed artifact records give the sizes. The publisher removes
displaced packages and previous metadata.

Tests cover conditional publication, interrupted upload and cleanup, version
replacement, unchanged archive reuse, competing writers, current changing
during a read, bad signatures/hashes, validity and streamed large indexes. Timeweb
S3 listing may omit Content-Length; listing responses are bounded independently
of it, while signed artifact downloads still require the exact size.

Protocol references: [AWS conditional writes](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html),
[AWS ListObjectsV2](https://docs.aws.amazon.com/AmazonS3/latest/API/API_ListObjectsV2.html),
[Timeweb S3 API](https://timeweb.cloud/docs/s3-storage/manage-storage/s3-guide).
