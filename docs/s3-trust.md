# S3 repository trust and lifetime

## Trust and lifetime

The default current lifetime is seven days. If the current pointer expires
later than that, the new pointer keeps the later time, so a routine publication
does not shorten the channel. `--ttl SECONDS` sets an exact positive lifetime,
also a shorter one; it starts after upload and read-back complete. `--refresh`
renews its validity without changing package bytes. Expiry
blocks accepting stale online metadata; it does not delete packages or stop
installed programs. Renewal is not automatic.

Rotate the working certificate under the same root before expiry. If the
previous pointer's signer has expired, explicit publisher-only
`--previous-channel-time UNIX_SECONDS` authenticates that pointer at a known
valid historical time, retaining its exact envelope and ETag. New packages,
metadata and signer still require current validity. Readers have no such flag.

HTTPS CA trust is separate from the release root. `--tls-ca-file FILE` selects
the HTTPS CA bundle when needed, for example a host CA bundle while preparing
the first toolset. There is no insecure TLS option. Bodyless GET/HEAD requests reuse HTTPS
connections only after successfully consuming the complete known-length response
(or a bodyless HEAD response). Chunked and unknown-length replies remain
supported but are not pooled. Partial reads and failed checks close the connection. Mutations use fresh
connections and are never retried; safe reads retain their bounded retries.
Callers close the transport after its requests complete.
