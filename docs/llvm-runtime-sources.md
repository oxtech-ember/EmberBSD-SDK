# Prepare LLVM runtime sources

## Shared source extraction

`sourceprep.apply_patch` can keep BSD patch backups outside prepared sources
through `backup_directory`. It passes `-b -B DIR/`, since `-B` alone only
names backups and GNU patch makes none without `-b`, and creates backup
parents for stripped header paths as well as unstripped paths; the caller
retains its other patch arguments. The checks pass with both NetBSD
`nbpatch` and GNU `gpatch`. Set `EMBERBSD_TEST_PATCH` to an absolute selected patch executable
and run `python3 -B -m unittest discover -s tests -p test_sourceprep_patch.py`
to check actual changed/new file bytes, source cleanliness, and strip levels
0, 1 and 2. BSD patch can report success after a failed backup while leaving
old bytes in place, so these checks inspect the output files.

Runtime preparation uses `emberbsd_sdk.sourceprep` with
`SOURCE_PREPARATION_API == 2`:

```python
sourceprep.extract_archive(
    archive, staging_directory, archive_root, "LLVM",
    components=("compiler-rt", "libunwind", "libcxx", "libcxxabi", "runtimes",
                "cmake", "third-party", "libc", "llvm/cmake"),
    max_members=500000, max_bytes=4 * 1024**3)
```

The caller verifies the archive checksum and chooses bounds for its recipe.
Components are relative paths below the archive root and may name files or
directories. Every requested component must exist. The member bound covers
the entire archive; the byte bound covers selected file data. Extraction checks
case collisions, including implicit directories, for filesystems without case
sensitivity. Links and special files remain unsupported. The LLVM 23.1.4
runtime source subset above contains no links.
The caller owns an empty staging directory and removes partial output after a
failure. Defaults retain the original 100,000-member, 256 MiB, no-links behavior
used by libedit and libelf preparation.

Archives without a top-level directory use `layout="flat"`; extracted files
are placed under the caller-selected root with the same path, type, size and
case-collision checks. Callers check `sourceprep.ARCHIVE_FLAT_LAYOUT_API == 1`.
The default remains `layout="rooted"`.

Archives that require relative symlinks can opt in with
`internal_symlinks=True` after checking `ARCHIVE_INTERNAL_SYMLINKS_API == 1`.
The selected archive root must not exist before extraction. The extractor
creates links after regular files and rejects absolute, escaping, dangling or
cyclic targets. Hard links and special files remain unsupported;
the default still rejects every link.

`skip_directories` names exact path components below the archive root whose
members are omitted before safety and link checks, while still counting toward
the member bound. Callers check `sourceprep.ARCHIVE_SKIP_DIRECTORIES_API == 1`.
The NetBSD `xsrc.tgz` release set uses it for `CVS` metadata, which the set
records as hard links.
