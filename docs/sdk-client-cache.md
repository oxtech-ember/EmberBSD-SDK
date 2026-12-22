# SDK package cache and interrupted downloads

## Cache and interruption

Archives are stored once as `SHA256.tgz`, with partial downloads as `SHA256.part`.
The client fetches up to four distinct archives concurrently and shares each
SHA256 download across the selection. It checks every package for its selected
repository and checks the base sysroot before the first installation. Installation
then follows the dependency order. A fetch failure stops scheduling new archives.
Active transfers finish under the cache lock.
Sizes and SHA256 come from the signed release; pkg_admin also authenticates each
package. If an archive GET returns HTTP 403 or 404, the client reads signed metadata again.
It replans once only if the verified release digest changed. With the same
release, it reports the original HTTP error. Invalid signatures and corrupt
archives stop the installation. Source compilation uses the Ports reuse key.

The default cache budget is 512 MiB. The active selection may temporarily exceed
it; older archives are removed first and the budget is restored after success.
`CACHE/metadata/<sha256>` keeps the signed release envelope and package indexes
of the last seen release. The client fetches indexes only for configured
repositories. With these entries cached and current, a normal install reads
only the channel pointer from the network before it plans the selection.
The client checks the size and SHA256 of each entry against its signed reference.
Use `cache-clean --dry-run` to estimate archive, partial download and metadata bytes.
The preview does not lock the cache. A concurrent download can change the estimate.
`cache-clean` removes cached
archives/partials and that metadata only, preserving installed files,
pkgdb, incremental build objects and remembered roots. Writer locks fail quickly
instead of waiting indefinitely; after a crash, remove a named lock only after
confirming its owner stopped. Re-running a partially completed install reads
pkgdb and continues the missing packages. Qualified native package hooks are
deferred until all selected package payloads have been installed and relocated;
this lets one package's configuration use tools delivered by another selected
package. If a hook fails, its package remains registered and pending. The next
selection reads pkgdb without rerunning hooks, installs any missing packages,
then retries pending configuration. pkg_add does not provide an atomic
multi-package rollback, and the client does not claim one.
Re-running `install` selects the current versions of the requested components
and their dependencies. Exact installed versions are reused. Compatible
replacements use `pkg_add -U`, preserving the package database and reverse
dependencies. A split or renamed package declares `CONFLICTS` with the old
package that owned its files. `pkg_add` forgives a conflict only with the
version it replaces. The plan reads those patterns from the signed
`pkg_summary.gz` and matches them against installed packages. A match must
have a newer successor of its PKGBASE in the same current. That successor
joins the selection and the plan records the removal. Libraries that moved to
the conflicting package count as preserved for the successor's dependents.
`install` runs `pkg_delete -f` on the old package right before the
conflicting `pkg_add` and `pkg_admin rebuild-tree` after the batch. Without
a newer successor the plan stops before any download.
New transitive dependencies are marked automatic; new requested
roots are manual. Replacements preserve `automatic=yes`, `automatic=no`, or the
absence of that field, even for explicitly requested updates. The client records
an intent beside the package database before `pkg_add` and removes it only after
`pkg_admin` restores the field. A retry completes pending intents for installed
packages under the same database lock before further replacements. Before the first package changes, the client checks the installed
state under its database lock and checks every replacement against installed
consumers using pkg_tools dependency patterns. A library replacement must retain
its old providers while installed consumers exist; `REQUIRES` alone does not
describe all dynamically loaded libraries. Native provider paths are compared
relative to their package prefixes. A versioned regular ELF64 little-endian
implementation may replace a physical versioned filename when the actual old
and new payload bindings retain the same SONAME and ELF class, byte order,
machine, type, OS ABI, ABI version and flags. The retained SONAME must resolve
to the corresponding implementation. This proves neither complete C ABI nor
symbol or behavioral compatibility. A native thin Mach-O dylib can likewise
replace a versioned implementation behind the same owned stable install ID:
the alias must resolve to the declared implementation, and CPU, subtype,
file type, platform, minimum OS and compatibility version must match. The new
current version must not decrease; this is a conservative package policy, not
a claim about dyld compatibility rules. This check does not prove symbols or
behavior. Unqualified plugins and opaque, unsafe or malformed entries retain
the strict provider-path requirement.

The signed catalog pins exact package artifacts, while installed package
dependencies may allow a newer revision than the artifact selected by that
catalog. For a transitive dependency, the client reuses the newer installed
package when every selected direct consumer's authenticated `@pkgdep` pattern
accepts it and its installed providers satisfy the same provider retention or
proven ELF implementation substitution rule against the selected artifact. When
every direct consumer is already installed, it is also enough that none of their
ELF or Mach-O files loads a provider that only the catalog artifact has.
Explicitly requested roots are not elided. If metadata
is missing, ambiguous, or incompatible, the normal replacement checks still
apply; the client does not infer ABI compatibility from version numbers alone.

This supports in-place component and package revision updates. A replacement
may remove a library provider when the payloads prove a versioned implementation
of a retained loader identity, or when no ELF or Mach-O file of any installed
consumer loads a library with the removed name. A relocatable Mach-O object
(`MH_OBJECT`, such as `python.o` in python315) counts as readable only when all
its load commands are known and none records a library for the linker; it loads
only the libraries named by its dylib load commands. Static archives (`.a`) are
not inspected. An ELF file with another byte order or machine than the
repository platform, such as an emulator firmware image, loads no provider of
that platform and is not counted as an image. Without a known platform machine,
such a file keeps the refusal.
A consumer without a readable image, with a missing listed file or
with an unsupported image keeps the refusal;
dlopen users are not seen, as for `REQUIRES`.
An installed consumer can pin the old dependency exactly, as
`lz4-1.10.0{,nb*}`. The client replaces the dependency together with that
consumer when the same selection replaces the consumer later and the replacement
accepts the new dependency: the dependency is installed with `pkg_add -D`, and
the consumer follows it. The provider rule keeps the old consumer usable
between the two `pkg_add` calls; only its recorded dependency is unsatisfied.
If a later package fails, the error names the incomplete coordinated update,
and the same install completes it. The batch can also replace the consumer first. Its
replacement must then accept both the old and the new dependency, or not
depend on that package, as llvm 23.1.7 with no exact `py315-llvm-lit` pin.
Other transitions which remove providers or
replace an installed consumer before its dependency can change are refused;
they require a compatible package selection. Use an explicit target update
for a sysroot replacement. Update tools after active builds stop. A build that uses a prefix reads it: the supervised Ports
stage and `profile-build` with the host prefix. A writer of the prefix, an SDK
install or a Ports `pkg_add`, waits for other writers. It stops before it
changes a file when another build reads the prefix (`prefix-lock.py` exits
with 75). The installs of the reading build itself continue.
After its last install, a supervisor can call `stable_reading` to keep the prefix unchanged.
Other readers can enter. Writers wait until the final read phase ends.
If a writer already holds a lock, the supervisor keeps its exclusive outputs and can retry later. The locks are
`<pkgdb>.writer` and the files in `<pkgdb>.readers`
([prefix locks](../src/emberbsd_sdk/prefix_lock.py)). A configured Ports
source build and binary installation share the existing build lock. Existing
Ports source builds retain their owner-defined replacement rules.
Checking only the final dependency graph is not sufficient: each step must
leave the installed consumers usable. When an exactly pinned consumer is not
replaced in the same selection, or its replacement still rejects the new
dependency, preserve the accepted prefix and prepare the changed stack alongside
it through the owning producer.
