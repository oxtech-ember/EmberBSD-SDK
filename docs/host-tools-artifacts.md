# Inspect and partition host artifacts

## Inspect raw tar records

`emberbsd_sdk.tarstream` provides `TAR_STREAM_API = 1`.
`tar_records(stream)` yields `TarRecord(name, linkname, typeflag, size, payload)`.
Names, links and type flags remain bytes. `record.read(size)` reads at most one
MiB. Advancing the iterator drains unread payload and padding. A prior record
cannot be read after the iterator advances. A zero header ends traversal; the
producer wrapper drains remaining output. The reader never extracts a file.

`TAR_HEADER_FACTS_API = 1` adds raw ownership facts to each yielded record:
integer `uid` and `gid`, and byte strings `uname` and `gname`. Owner names stop at
the first NUL byte; they are not decoded or normalized. These are fixed-header
facts, without PAX overrides. The consumer still owns effective PAX policy.
The existing five-argument `TarRecord` constructor remains valid. Its omitted
ownership fields are `None`, which means unknown, not root ownership.

The standard-library `TarInfo.frombuf` validates each 512-byte header and its
numeric fields. The SDK retains the raw name, prefix, link and type fields.
It does not use `tarfile` stream traversal: that traversal applies PAX size
replacements and sparse transforms before a consumer can inspect them.
`x` and `g` records remain visible, including their original payload lengths.
Unknown and sparse member types also remain visible to consumer policy.

`pax_records(data, *, limit=1048576)` parses byte-counted records. It returns
byte keys and values, including empty values and sparse keys. The last duplicate
value wins. It rejects malformed, truncated and oversized record data. Consumers
must check an extension's declared size before reading its body, enforce their
member-type and path rules, reject unsupported sparse metadata, and apply their
own global/local PAX policy. Package manifests, ELF limits and package trust
remain Ports policy. These modules do not qualify an archive or a package set.

Run the focused contracts from the SDK checkout:

```sh
python3 -m unittest discover -s tests -p 'test_stream.py'
python3 -m unittest discover -s tests -p 'test_tarstream.py'
```

The process tests use real host subprocesses and synthetic parser failures.
They do not install packages or establish target execution.


## Partition a package stage

`emberbsd_sdk.stage` provides `STAGE_PARTITION_API = 1` and
`partition_stage(stage, full, partitions, selected, *, dependencies=None,
keep_empty=())`. The package producer must own the stage exclusively.
`full` lists every installed file and symbolic link. `partitions` maps each
package role to its members. The roles must form a disjoint, exhaustive union.
Directories are implicit. Package recipes parse their own manifests and define
the role policy; SDK does not parse pkgsrc PLIST syntax.

The operation validates the actual tree and every link before it removes
anything. A link may traverse another role only through an explicit dependency.
The dependency map permits transitive dependencies. Links terminate in listed
files or nonempty payload directories. Every member below a directory target
must have a permitted owner. For example, a developer package may link into its exact
runtime dependency; the runtime must not link back into the developer package.
`keep_empty` lists existing empty directories that the selected role must retain.

A second inventory must match before pruning starts. Validation failures leave
the stage unchanged. An I/O failure during deletion fails the producer and may
leave a partial stage. Do not package that stage. This API is not a concurrent
filesystem transaction or a security boundary against another stage writer.
The real filesystem contracts run on Linux with CPython 3.15. They do not qualify
a target package, a package transaction, or a native Windows build host.


## Keep acceptance separate

Platform qualification needs actual filesystem, process and producer checks
on the declared host. Start the Windows build path in WSL2 as described in
[host platforms](host-platforms.md). Qualify a native Windows backend separately.

Historical receipts keep their original inputs and hashes. A replacement
verifier must authenticate that history explicitly. A language migration does
not establish a new compiler build, package transaction or hardware result.
