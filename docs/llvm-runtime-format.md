# Runtime manifests and validation

## Manifest

The stage contains `runtime.json` and an install tree below `usr/pkg/llvm`.
Paths in the manifest are relative; the source archive field is a basename.
SHA256 and SHA512 values use lowercase hexadecimal. The object has exactly:

| Field | Meaning |
| --- | --- |
| `format`, `version` | `emberbsd-llvm-runtime`, integer `1` |
| `compiler_family`, `llvm_version` | `clang`, numeric LLVM release |
| `target`, `triplet`, `machine_arch`, `elf_machine` | One matching SDK target definition |
| `components` | One of the profiles below |
| `prefix` | `usr/pkg/llvm` |
| `source` | `{archive, sha512}` for the common source archive |
| `recipe` | `{ports_revision, files}` with recipe-relative file SHA256 values |
| `base` | `{os_revision, files, symlinks}` describing the actual base input tree |
| `artifacts` | Measured stage-relative output paths, described below |
| `files`, `symlinks` | Complete payload file SHA256 and relative symlink maps, excluding `runtime.json` |
| Optional `bootstrap` | `{manifest_sha256, files}` for a consumed bootstrap stage; artifact paths remain stage-relative |

The component profiles are:

- `['builtins']`: `artifacts.builtins` is the builtins archive.
- `['builtins', 'libunwind-static']`: additionally,
  `artifacts.libunwind = {static: PATH}` identifies the preliminary archive.
- `['builtins', 'libunwind', 'libcxxabi', 'libcxx']`: each named library has
  `{static: PATH, shared: PATH}` and `artifacts.cxx_headers` identifies the C++
  header directory. It contains `vector`. All artifact paths come from the
  installation, rather than an assumed library suffix or SONAME.

Full `libunwind` also satisfies a caller requesting `libunwind-static`.
Applications require all four full components. A preliminary archive does not
claim to supply a shared runtime. Record PIC and other ABI options through the
owning recipe and verify actual links; an ELF header alone cannot prove PIC.
When a full build consumes the earlier bootstrap rather than producing its own
builtins, the producer records `bootstrap` and verifies that stage's source,
recipe, target and unchanged base inputs before copying its artifacts. A record
without this field does not claim such an external dependency.
## Shared validator

```python
from emberbsd_sdk import llvm_runtime

assert llvm_runtime.LLVM_RUNTIME_API == 1
record = llvm_runtime.validate_stage(
    stage, target="aarch64", required_components=llvm_runtime.FULL_COMPONENTS,
    ports=ports_source, ports_revision=selected_ports_commit, base=base_sysroot)
```

`validate_identity(record, *, target=None, required_components=())` checks the
portable shape without accessing local paths. `validate_stage` additionally
checks the complete payload, contained links, target ELF types, LLVM shared
library SONAMEs, runtime dependencies/search paths and nonempty archive members.
Optional `ports` checks declared recipe files and requires the explicit
`ports_revision` from the caller's source inspection; it does not find Git on
`PATH`. Optional `base` checks the recorded input files and links as a subset,
so adding the next base layer does not invalidate unchanged headers. It never
requires a final SDK manifest. Both functions return the record or raise
`SDKError`. These checks cannot discover omitted recipe dependencies or prove
compiler options, runtime behavior, ABI compatibility or deployment closure.

`validate_install(sysroot, record, target=..., required_components=...)` checks
the recorded runtime subtree after installation or transfer while allowing
unrelated packages elsewhere in the sysroot. Every prefix ancestor must be a
real directory. All declared files and links must match. Extra regular files
are allowed only in the resource `include` directory derived from the builtins
path; extra links or other files in the runtime prefix are rejected. This
permits separately installed compiler headers without establishing their
provenance. Stage validation still requires an exact inventory.
`runtime_paths(root, record)` derives the target resource and
static unwind paths from measured artifact locations. Completed application
consumers use the [shared compiler commands](application-toolchain.md).
