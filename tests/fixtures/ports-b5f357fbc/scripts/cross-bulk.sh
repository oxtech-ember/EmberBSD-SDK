#!/bin/sh
# SPDX-License-Identifier: BSD-2-Clause
# Origin: EmberBSD contributors (AI-assisted).
# Build a list of pkgsrc packages in dependency order with the cross MAKECONF.
#
#   order  Find all dependencies of the list and sort them. Writes STATE/order.
#          Independent frontier queries use CROSS_BULK_JOBS (default: CPUs).
#          List entries the profile skips (PKG_SKIP_REASON) go to
#          STATE/skipped. A graph in which a package reaches a skipped
#          package is refused: no order is written.
#   fetch  Get the distfiles for STATE/order. Only network and DISTDIR.
#          A package whose distinfo distfiles are all in DISTDIR with
#          their recorded sizes is not queried; the build verifies the
#          checksums.
#   build  Build and install each node of STATE/order, several at once
#          (CROSS_BULK_JOBS, see build below).
#          Independent work drains after a failure. Exit 0 means the pass
#          has no failed or blocked packages; exit 1 means it does.
#
# The graph has two kinds of nodes. PKGPATH is a target package: its
# DEPENDS and BUILD_DEPENDS are target nodes, its TOOL_DEPENDS and
# BOOTSTRAP_DEPENDS are native nodes PKGPATH@native, built for the native
# host prefix (USE_CROSS_COMPILE=no). Every dependency of a native node is
# native. So the build installs each native tool once, as its own job,
# before the packages that need it, and pkgsrc's depends step finds it.
#
# Fetch and build check PKG_SKIP_REASON again before they act on a package:
# an order written by an older tree or by hand may name a package that the
# profile now skips. Such a package goes to STATE/skipped, never to a
# failure list, and the packages that depend on it are blocked.
#
# The build options of target dependencies that are not installed come
# from the tree (mk/pkg-build-options.mk). Order keeps a pkgsrc
# PBULK_CACHE_DIRECTORY in STATE/build-options, as a pbulk scan does.
# A repeat order reuses it while the tree, MAKECONF, native selection and
# bmake environment match. It tracks PKG_OPTIONS only for queried providers
# and installed versions only for native nodes in the graph. Unrelated package
# registrations do not invalidate it. Fetch uses the same gate. Build does not
# use it: installed dependencies answer there.
#
# Each pass checks every done package by its PKGNAME, and a target-mode
# parse costs seconds. Order and build keep show-vars answers in STATE/vars
# with the makefiles that parse read (.MAKE.MAKEFILES) and the device, inode,
# size and modification time of each of them and their parent directories.
# Order and build also bind answers to their make/configuration context. A
# changed makefile or a file added next to one invalidates its answer.
# CROSS_BULK_VARS_CACHE=no turns the cache off.
#
# Before a package builds, build renames its old WRKDIR into a trash
# directory on the same file system (WRKOBJDIR/.cross-bulk-trash), so the
# WRKDIR path is free at once and pkgsrc's clean step has nothing left to
# remove. One deleter per build removes the trash in the background, one
# tree at a time and at the lowest priority, and stops with the build. A
# build that runs to its end then empties the trash before it returns; the
# next build also removes what a stopped or crashed run left there. Without a
# WRKOBJDIR, or for a WRKDIR on another file system, the clean step removes
# the WRKDIR as before.
#
# A successful package's WRKDIR goes to the trash too, once its archive is
# written and its install or replace succeeded. A failed package keeps its
# WRKDIR for diagnosis and retry.
#
# A built package is recorded in STATE/done with its PKGNAME and SHA256 and in
# PACKAGES/reuse-keys by its reuse key. Source reuse looks the key up and
# checks archive bytes and package requirements (source_archive_current).
# Leaves of the order that are not installed yet are only packaged.
# Failures go to STATE/failed. Packages with a failed dependency go to
# STATE/blocked. Logs are in STATE/logs.
set -eu
umask 022
# The tool-call identifier is invocation metadata, not a recipe input.
unset CODEX_TOOL_CALL_ID

[ "$#" -eq 3 ] || {
    echo 'Usage: scripts/cross-bulk.sh order|fetch|build|selected-order|selected-build PKGPATH_LIST ABSOLUTE_STATE' >&2
    echo '       scripts/cross-bulk.sh package|package-install|patch-refresh|buildlink-refresh PKGPATH[@native] ABSOLUTE_STATE' >&2
    exit 2
}
bulk_command=$1
mode=$bulk_command
list=$2
state=$3
# A saved selection already has the full graph. The supervisor also
# re-enters after ordering. Both use the same build without another query.
if [ "$mode" = selected-build ] &&
    { [ "$list" = "$state/order" ] || [ -n "${CROSS_BULK_SUPERVISED:-}" ]; }; then
    mode=build
fi
# Only dependency workers may inherit the controller's selected stage Python.
stage_python_context=
if [ "$mode" = deps ]; then stage_python_context=${CROSS_BULK_STAGE_HOST_PYTHON:-}; fi
unset CROSS_BULK_STAGE_HOST_PYTHON
unset host_python sdk_source stage_python
# Only the outer build may retire the export that its caller replaced.
unset retire_stage
retire_stage=
case "$mode" in
    build|selected-build) retire_stage=${CROSS_BULK_RETIRE_STAGE:-} ;;
esac
unset CROSS_BULK_RETIRE_STAGE
# Only the scheduler reads the SDK selection. Keep its path out of the
# package environment and the cache identity derived from that environment.
unset binary_selection_file
binary_selection_file=${CROSS_BULK_BINARY_INSTALLED:-}
unset CROSS_BULK_BINARY_INSTALLED CROSS_BULK_PKG_ADD_JOB
stage_lock_data=${CROSS_BULK_STAGE_LOCKS:-}
unset CROSS_BULK_STAGE_LOCKS
unset CROSS_BULK_RECEIPT_ROOT CROSS_BULK_RECEIPT_NAME CROSS_BULK_RECEIPT_ARCHIVE
# CPU capacity and the worker limit control scheduling. Keep them out
# of recipe queries and their environment identity.
unset scheduler_cpus scheduler_jobs
scheduler_cpus=${CROSS_BULK_CPUS:-}
scheduler_jobs=${CROSS_BULK_JOBS:-}
unset CROSS_BULK_CPUS CROSS_BULK_JOBS
case "$state" in
    /*) ;;
    *) echo "Not an absolute path: $state" >&2; exit 2 ;;
esac
: "${BMAKE:?Set BMAKE to the host bmake}"
: "${MAKECONF:?Set MAKECONF to the cross MAKECONF}"
: "${PKGSRCDIR:?Set PKGSRCDIR to the prepared pkgsrc tree}"
# Order sorts its graph with tsort. Without tsort every graph would be
# refused as cyclic after all queries, so refuse before the first one.
case "$mode" in
    order|selected-order|selected-build)
        command -v tsort > /dev/null 2>&1 || {
            echo 'The selected PATH must provide tsort for the dependency order' >&2
            exit 2
        } ;;
esac
export MAKECONF
# Target and native compiler roles are selected by MAKECONF and the SDK
# mapping. An inherited host CPP (or binutils role) must not leak into an
# Autoconf process after bmake resolves a different target tool.
unset CC CXX CPP AR AS LD NM RANLIB STRIP CLANGBASE
controller_shell=${CROSS_BULK_SHELL:-sh}
if [ -n "${CROSS_BULK_SHELL:-}" ]; then
    case "$controller_shell" in /*) ;; *) echo 'CROSS_BULK_SHELL must be an absolute selected shell path' >&2; exit 2 ;; esac
    [ -x "$controller_shell" ] || { echo 'CROSS_BULK_SHELL is not executable' >&2; exit 2; }
fi
state_lock_owned=no
state_lock_release_safe=yes
stage_supervised=no
if [ -n "${CROSS_BULK_SUPERVISED:-}" ]; then
    [ "$CROSS_BULK_SUPERVISED" = "$PPID|$bulk_command|$list|$state" ] || {
        echo 'Invalid supervised cross-bulk context' >&2; exit 2;
    }
    stage_supervised=yes
    unset CROSS_BULK_SUPERVISED
fi
state_lock_acquire()
{
    mkdir -p "$state"
    if ! mkdir "$state/build.lock" 2> /dev/null; then
        other=$(cat "$state/build.lock/pid" 2> /dev/null || :)
        echo "Another build${other:+ ($other)} uses $state" >&2
        return 2
    fi
    state_lock_owned=yes
    if ! printf '%s\n' "$$" > "$state/build.lock/pid"; then
        rmdir "$state/build.lock" 2> /dev/null || :
        state_lock_owned=no
        return 1
    fi
}
state_lock_release()
{
    [ "$state_lock_owned" = yes ] || return 0
    rm -f "$state/build.lock/pid" "$state/build.lock/stop"
    rmdir "$state/build.lock" 2> /dev/null || :
    state_lock_owned=no
}
case "$mode" in
    order|fetch|build|package|package-install|patch-refresh|buildlink-refresh|selected-order|selected-build)
        if [ "$stage_supervised" = no ]; then state_lock_acquire || exit $?; fi
        trap 'if [ "$state_lock_release_safe" = yes ]; then state_lock_release; else echo "Workers may not have drained; keeping lock $state/build.lock" >&2; fi' EXIT
        ;;
esac
mkdir -p "$state/logs"

# The selected native prefix may provide the BSD awk implementation as nawk.
# Use it only when the curated PATH has no awk command; never fall through to
# an unselected host copy.
if ! command -v awk > /dev/null 2>&1; then
    if command -v nawk > /dev/null 2>&1; then
        awk() { nawk "$@"; }
    else
        echo 'The selected native prefix must provide awk or nawk' >&2
        exit 2
    fi
fi

# Hash the complete NUL-delimited environment without writing its values to
# disk. If a selected env/sort implementation cannot provide a trustworthy
# digest, the order still runs but gets no persistent query/options cache.
environment_identity()
{
    env_status=$state/environment.$$.env-status
    sort_status=$state/environment.$$.sort-status
    digest_file=$state/environment.$$.digest
    rm -f "$env_status" "$sort_status" "$digest_file"
    if (env -0 || { status=$?; printf '%s\n' "$status" > "$env_status"; exit "$status"; }) |
        (LC_ALL=C sort -z || { status=$?; printf '%s\n' "$status" > "$sort_status"; exit "$status"; }) |
        shasum -a 256 > "$digest_file"; then
        status=0
    else
        status=$?
    fi
    if [ "$status" -ne 0 ] || [ -e "$env_status" ] || [ -e "$sort_status" ] ||
        [ ! -s "$digest_file" ]; then
        rm -f "$env_status" "$sort_status" "$digest_file"
        return 1
    fi
    digest=$(awk 'NR == 1 { print $1 }' "$digest_file")
    rm -f "$env_status" "$sort_status" "$digest_file"
    case "$digest" in ''|*[!0-9a-f]*) return 1 ;; esac
    [ "${#digest}" -eq 64 ] || return 1
    printf '%s\n' "$digest"
}

# Verify the selected native prefix once per run. Every later bmake call,
# and its recursive queries, receive the verified selection on the command
# line and skip the per-parse verifier.
# Parallel order queries run as child runs of this script (mode deps) and
# get the verified selection in CROSS_BULK_NATIVE.
unset EMBERBSD_NATIVE_TOOLSET_VERIFIED EMBERBSD_BULK_WORKER_BUDGET EMBERBSD_BULK_WORKER_RUNNER EMBERBSD_BULK_WORKER_ACTIVE EMBERBSD_BULK_WORKER_CAPACITY
case "$mode" in
    order|fetch|selected-order|selected-build)
        unset CROSS_BULK_ENV_IDENTITY
        env_identity=$(environment_identity) || env_identity= ;;
    deps) env_identity=${CROSS_BULK_ENV_IDENTITY:-} ;;
    *) env_identity= ;;
esac
export CROSS_BULK_ENV_IDENTITY=$env_identity
refresh_native_tools()
{
    "$@" -C "$PKGSRCDIR/pkgtools/pkg_install" EMBERBSD_NATIVE_TOOLSET_REFRESH=yes \
        show-var VARNAME=EMBERBSD_NATIVE_TOOLSET_VERIFIED < /dev/null
}

cache=$state/build-options
cachearg=
vars_cache=
vars_context=
build_vars_context=
gnu_stat=no
case "$mode" in
    order|fetch|selected-order|selected-build) ! stat -c %i / > /dev/null 2>&1 || gnu_stat=yes ;;
    deps) [ -z "${CROSS_BULK_VARS_CONTEXT:-}" ] ||
        ! stat -c %i / > /dev/null 2>&1 || gnu_stat=yes ;;
esac
if [ "$mode" = deps ] && [ -n "${CROSS_BULK_OPTIONS_CACHE:-}" ]; then
    expected_cache=$(dirname "$state")/build-options
    [ "$CROSS_BULK_OPTIONS_CACHE" = "$expected_cache" ] || {
        echo 'The order query cache is outside its owning state directory' >&2
        exit 2
    }
    cache=$CROSS_BULK_OPTIONS_CACHE
    cachearg=$cache
fi

mk()
{
    mk_lock_was_safe=$state_lock_release_safe
    if [ "$state_lock_owned" = yes ]; then state_lock_release_safe=no; fi
    if "$BMAKE" EMBERBSD_NATIVE_TOOLSET_VERIFIED="$native" \
        ${cachearg:+"PBULK_CACHE_DIRECTORY=$cachearg"} "$@"; then
        mk_status=0
    else
        mk_status=$?
    fi
    if [ "$state_lock_owned" = yes ] && [ "$mk_status" -lt 128 ]; then
        state_lock_release_safe=$mk_lock_was_safe
    fi
    return "$mk_status"
}

# pkg-build-options.mk keys cache files by PKGBASE. One graph can contain a
# target package and its native build tool with the same base but different
# installed options, so keep the existing node role in the cache directory.
option_cache_role()
{
    [ -n "$cachearg" ] || return 0
    case "$1" in
        *@native) cachearg=$cache/native ;;
        *) cachearg=$cache/target ;;
    esac
}

# Inputs for cached dependency queries and pkg-build-options results: native
# selection, tree identity, selected make tool, environment, pkg_install
# makefiles and the target/native installed package metadata read for PKG_OPTIONS.
cache_identity()
{
    [ -n "$env_identity" ] || return 1
    files=$(var pkgtools/pkg_install .MAKE.MAKEFILES) || return 1
    printf '%s\n' "PKGSRCDIR=$PKGSRCDIR" "BMAKE=$BMAKE" "MAKECONF=$MAKECONF" \
        "native=$native" "environment-sha256=$env_identity"
    ls -id "$PKGSRCDIR/" | awk '{ print $1 }'
    for file in $files; do
        case "$file" in /*) printf '%s\0' "$file" ;; esac
    done | xargs -0 -r shasum -a 256 || return 1
}

# Only native satisfaction and the options of queried providers affect
# dependency discovery. Package files and pkgdb.byfile.db are build inputs
# for other stages. A single pass over directory names selects these records.
pkgdb_snapshot_one()
{
    db=$1 role=$2
    printf 'pkgdb=%s %s\n' "$role" "$db"
    [ -d "$db" ] || return 0
    [ -r "$db" ] && [ -x "$db" ] || return 1
    {
        if [ "$role" = native ]; then
            awk '$1 ~ /@native$/ { sub(/-[^-]+$/, "", $2); print "native", $2 }' "$state/packages"
        fi
        for opt in "$cache/$role"/build-options.*; do
            [ ! -f "$opt" ] || printf 'options %s\n' "${opt##*/build-options.}"
        done
        # Shell expansion is sorted. No process or stat per installed file.
        printf 'package %s\n' "$db"/*-*
    } | awk -v role="$role" '
        $1 == "native" { native[$2] = 1; next }
        $1 == "options" { options[$2] = 1; next }
        {
            name = $2; sub(/^.*\//, "", name)
            base = name; sub(/-[^-]+$/, "", base)
            if (base in native) print role, base, "installed", name
            if (!(base in options)) next
            info = $2 "/+BUILD_INFO"
            value = ""
            while ((rc = getline line < info) > 0)
                if (line ~ /^PKG_OPTIONS=/) value = line
            close(info)
            if (rc < 0) exit 1
            print role, base, "options", value
        }'
}

pkgdb_snapshot()
{
    [ -f "$state/packages" ] || return 1
    target_pkgdb=$(mk -C "$PKGSRCDIR/pkgtools/pkg_install" show-var VARNAME=_PKG_DBDIR < /dev/null) || return 1
    native_pkgdb=$(mk -C "$PKGSRCDIR/pkgtools/pkg_install" USE_CROSS_COMPILE=no \
        show-var VARNAME=_HOST_PKG_DBDIR < /dev/null) || return 1
    case "$target_pkgdb:$native_pkgdb" in /*:/*) ;; *) return 1 ;; esac
    pkgdb_snapshot_one "$target_pkgdb" target || return 1
    pkgdb_snapshot_one "$native_pkgdb" native || return 1
}

refresh_dependencies()
{
    [ -f "$cache/providers" ] && pkgdb_snapshot > "$state/providers.new" || return 1
    cmp -s "$state/providers.new" "$cache/providers" && return 0
    [ "$mode" = order ] || return 1
    # Remove only options that changed. Node signatures reference the exact
    # option files, including a file created by the node on its first parse.
    awk '$3 == "options" { count[$0]++ }
        END { for (line in count) if (count[line] == 1) {
            split(line, f)
            if ((f[1] != "target" && f[1] != "native") || f[2] !~ /^[a-zA-Z0-9+_.-]+$/) exit 1
            print f[1] "/build-options." f[2]
        } }' "$cache/providers" "$state/providers.new" > "$state/options.removed" || return 1
    while read -r item; do rm -f "$cache/$item" || return 1; done < "$state/options.removed"
    providers_changed=yes
}

options_snapshot()
{
    for role in target native; do
        dir=$cache/$role
        printf 'options=%s\n' "$role"
        [ -d "$dir" ] || { printf 'missing\n'; continue; }
        if [ "$gnu_stat" = yes ]; then
            snapshot=$(find "$dir" \( -type d -o -type f -name 'build-options.*' \) \
                -exec stat -c '%d %i %s %.9Y %.9Z %n' {} +) || return 1
        else
            snapshot=$(find "$dir" \( -type d -o -type f -name 'build-options.*' \) \
                -exec stat -f '%d %i %z %Fm %Fc %N' {} +) || return 1
        fi
        printf '%s\n' "$snapshot" | sort
    done
}

cache_matches_current()
{
    cache_identity > "$state/identity" || { rm -f "$state/identity"; return 1; }
    [ -f "$cache/identity" ] && cmp -s "$state/identity" "$cache/identity" || return 1
    [ -f "$cache/options.identity" ] && options_snapshot > "$state/options.identity" &&
        cmp -s "$state/options.identity" "$cache/options.identity" || return 1
    refresh_dependencies || return 1
    [ "$mode" != order ] || cmp -s "$list" "$cache/order-roots" || return 1
    set -f
    set -- $(cat "$state/order" "$list" 2>/dev/null | sed 's/@native$//' | sort -u)
    set +f
    # In order mode, restore_cached_graph checks the recorded file and
    # directory signatures. Keep the per-node metadata cache on a graph miss
    # so one edited recipe does not force queries for every node.
    if [ "$mode" = order ]; then return 0; fi
    [ -z "$(cd "$PKGSRCDIR" && find mk "$@" -newer "$cache/identity" -print | head -n 1)" ]
}

new_cache()
{
    providers_changed=no
    cachearg=
    if cache_matches_current; then
        cachearg=$cache
        rm -f "$state/identity" "$state/options.identity" "$state/providers.new" "$state/options.removed"
        return 0
    fi
    rm -rf "$cache"
    rm -f "$state/options.identity" "$state/providers.new" "$state/options.removed"
    mkdir "$cache"
    if [ -s "$state/identity" ]; then
        mv "$state/identity" "$cache/identity"
    else
        rm -f "$state/identity"
        cache_identity > "$cache/identity" || { rm -rf "$cache"; return 0; }
    fi
    rm -f "$state/options.identity"
    cat "$list" > "$cache/order-roots"
    cachearg=$cache
}

# Use the order cache only with the same inputs, and if no file in mk/ or
# in an ordered package directory changed after the order run started.
reuse_cache()
{
    if cache_matches_current; then
        cachearg=$cache
    else
        echo 'The build options cache is not from this tree; querying without it' >&2
    fi
    rm -f "$state/identity" "$state/options.identity" "$state/providers.new" "$state/options.removed"
}

var()
{
    mk -C "$PKGSRCDIR/$1" show-var VARNAME="$2" < /dev/null
}

# The pkg_info of the native prefix, for the tools it already has.
native_info()
{
    [ -z "${native_pkg_info:-}" ] || return 0
    native_pkg_info=
    [ "$mode" != deps ] || native_pkg_info=${CROSS_BULK_PKG_INFO:-}
    [ -n "$native_pkg_info" ] ||
        native_pkg_info=$(mk -C "$PKGSRCDIR/pkgtools/pkg_install" USE_CROSS_COMPILE=no \
            show-var VARNAME=PKG_INFO < /dev/null)
    [ -n "$native_pkg_info" ] || { echo 'The native PKG_INFO is empty' >&2; exit 2; }
}

# Whether the native prefix has the package base $1 at the version of the
# PKGNAME $2 or newer. pkg_info matches BASE>=VERSION with the version
# order that pkgsrc uses for dependency patterns. The one selected
# installed name must also meet every incoming consumer requirement.
. "$(dirname "$0")/native-package-current.sh"

native_current()
(
    [ -n "$1" ] || return 1
    set -f
    matches=$(native_current_query "$1" "$2" $native_pkg_info) || return $?
    nc_recipe=$2 nc_node=$3
    set -- $matches
    [ "$#" -eq 1 ] || return 1
    candidate=$1
    requirements=$state/native-requirements
    if [ ! -f "$requirements" ]; then
        # A pre-change order has no incoming constraints. An exact recipe
        # identity remains usable; run order to qualify a newer host tool.
        [ "$candidate" = "$nc_recipe" ]
        return $?
    fi
    patterns=$(awk -v path="$nc_node" '$1 == path {print $2}' "$requirements") || return 2
    [ -n "$patterns" ] || return 0
    # Multiple versions or an unidentified successful match cannot bind an
    # installed provider to this node. pkg_info -e prints the matched names.
    for pattern in $patterns; do
        accepted=$($native_pkg_info -e "$pattern") || return $?
        printf '%s\n' "$accepted" | grep -Fxq -- "$candidate" || return 1
    done
)

# Print the PKG_SKIP_REASON of a node on the first line, then its
# dependency nodes, one per line. A dependency of a native node that the
# native prefix already satisfies is followed by the word "soft": sort_edges
# may drop its edge to break a cycle. A native node that the native prefix
# already satisfies for all consumers is not built again, so its own build
# tools do not matter. This is what breaks the cycles among the bootstrap
# tools (coreutils and gettext-tools need each other, python needs both).
# Its runtime dependencies (DEPENDS) remain its dependency nodes: its
# consumers run it, and it runs them. An installed meson runs ninja, so a
# ninja that this build updates is installed before meson's consumers start.
node_deps()
{
    case "$1" in
        *@native)
            node=$1
            if [ -n "${CROSS_BULK_CROSSFED:-}" ] && grep -qFx "$node" "$CROSS_BULK_CROSSFED"; then
                # Match build_native: target-fed native tools need the target identity.
                set -f
                set -- "${node%@native}" @native USE_CROSS_COMPILE=no $CROSS_BULK_TARGET_SETTINGS
                set +f
            else
                set -- "${node%@native}" @native USE_CROSS_COMPILE=no
            fi ;;
        *) set -- "$1" '' ;;
    esac
    dir=$1 suffix=$2
    shift 2
    option_cache_role "$suffix"
    # The dependencies come from the makefiles alone. A WRKDIR left by an
    # earlier build has the saved MAKEVARS of its phases
    # (WRKDIR/.PHASE_makevars.mk), and a parse includes the latest of them
    # unless _MAKEVARS_MK is defined: a USE_BUILTIN.openssl=yes saved before
    # security/heimdal chose PREFER.openssl=pkgsrc dropped its openssl edge.
    node_vnames='PKG_SKIP_REASON DEPENDS BUILD_DEPENDS TOOL_DEPENDS BOOTSTRAP_DEPENDS PKGBASE PKGNAME EMBERBSD_TARGET_BUILD_DEPENDS'
    vars=$(pkg_vars "$dir" "$node_vnames" "$@") ||
        return 1
    printf '%s\n' "$vars" | sed -n 1p || return 1
    # Reuse this already evaluated identity for binary-first clients.
    name=$(printf '%s\n' "$vars" | sed -n 7p) || return 1
    printf '%s %s\n' "$dir$suffix" "$name" > "$state/$key.package"
    current=no
    if [ -n "$suffix" ]; then
        base=$(printf '%s\n' "$vars" | sed -n 6p) || return 1
        name=$(printf '%s\n' "$vars" | sed -n 7p) || return 1
        if native_current "$base" "$name" "$dir$suffix"; then current=yes
        else case $? in 1) ;; *) return 2 ;; esac; fi
    fi
    # pkgsrc resolves each dependency directory from the package that declares
    # it. show-depends-pkgpaths keeps that directory with :C/^[^:]*://, the
    # text after the first colon. A same-category sibling is as real as
    # ../../category/package. A path that is not one category/package inside
    # this tree is an error: omitting it would build the dependent with that
    # provider absent.
    deps=$(printf '%s\n' "$vars" | awk -v suffix="$suffix" -v current="$current" -v pkgdir="$dir" '
        function fail(msg) {
            print "cross-bulk: " msg > "/dev/stderr"
            exit 2
        }
        function resolve(base, rel,    n, m, i, count, part, raw, stack) {
            if (rel ~ /^\//) fail("absolute dependency path in " base ": " rel)
            # A trailing slash is an empty component. graphics/MesaLib/ is the
            # same declaring package as graphics/MesaLib; "." is not a step.
            n = split(base, raw, "/")
            count = 0
            for (i = 1; i <= n; i++) {
                if (raw[i] == "" || raw[i] == ".") continue
                count++
                stack[count] = raw[i]
            }
            m = split(rel, part, "/")
            for (i = 1; i <= m; i++) {
                if (part[i] == "" || part[i] == ".") continue
                if (part[i] == "..") {
                    if (count < 1) fail("dependency path leaves the pkgsrc tree: " rel " from " base)
                    count--
                    continue
                }
                if (part[i] ~ /[^A-Za-z0-9_.+-]/)
                    fail("unsupported dependency path in " base ": " rel)
                count++
                stack[count] = part[i]
            }
            if (count != 2 || stack[1] == "" || stack[2] == "")
                fail("dependency path is not a category/package: " rel " from " base)
            return stack[1] "/" stack[2]
        }
        NR == 1 || NR == 6 || NR == 7 || (current == "yes" && NR != 2) { next }
        {
            s = NR <= 3 ? suffix : "@native"
            if (NR == 8) s = ""
            n = split($0, w, " ")
            for (i = 1; i <= n; i++) {
                if (w[i] == "") continue
                colon = index(w[i], ":")
                if (colon < 1) fail("dependency entry has no package path: " w[i] " from " pkgdir)
                pattern = substr(w[i], 1, colon - 1)
                rel = substr(w[i], colon + 1)
                if (pattern == "" || rel == "")
                    fail("malformed dependency entry: " w[i] " from " pkgdir)
                print resolve(pkgdir, rel) s, pattern, (NR == 2 ? "runtime" : "build")
            }
        }') || return 1
    printf '%s\n' "$deps" | awk '$1 ~ /@native$/ {print $1, $2}' > "$state/$key.patterns" || return 1
    [ "$current" != yes ] || printf '%s\n' "$dir$suffix" > "$state/$key.short"
    # A dependency is soft only when every pattern that names it is satisfied.
    soft_rows=$(set -f
        while read -r dep pattern phase; do
            [ -n "$dep" ] || continue
            if [ -n "$suffix" ] && [ "${dep%@native}" != "$dep" ] && $native_pkg_info -e "$pattern" > /dev/null; then
                echo "$dep 1 $phase"
            else
                rc=$?
                [ "$rc" -eq 1 ] || exit "$rc"
                echo "$dep 0 $phase"
            fi
        done <<EOF
$deps
EOF
    ) || return 2
    printf '%s\n' "$soft_rows" | awk 'NF == 3 {
            if (!($1 in soft)) soft[$1] = 1
            if ($2 == 0) soft[$1] = 0
            if ($3 == "runtime") runtime[$1] = 1
        }
        END { for (d in soft) {
            if (d !~ /@native$/ && !(d in runtime)) print d " target-build"
            else print d (soft[d] ? " soft" : "")
        } }' | sort -u
}

# Print "dependent -> skipped" for each edge in $2 that reaches a node
# listed in $1. A skipped package is outside this profile; nothing may
# depend on it.
skipped_deps()
{
    awk 'FILENAME == ARGV[1] { skip[$1] = 1; next } ($1 in skip) && $1 != $2 { print $2 " -> " $1 }' "$1" "$2"
}

# Sort the edges $1 into $2. A cycle between native nodes to build, such as
# coreutils and perl after a revision bump of both, is broken at the first
# (sorted) edge of the cycle listed in the soft edges $3: the native prefix
# already satisfies its dependency, so pkgsrc builds the dependent with the
# installed package. The dropped edge is removed from $1 and reported. Any
# other cycle is refused: tsort would still print an order, with some
# package before its dependency.
sort_edges()
{
    while ! { tsort "$1" > "$2" 2> "$state/tsort.err" && [ ! -s "$state/tsort.err" ]; }; do
        # A removed edge's endpoints may still belong to another cycle.
        # Select only soft edges that remain in the active graph.
        cut=$(awk 'FILENAME == ARGV[1] { if ($1 == "tsort:" && NF == 2) c[$2] = 1; next }
            FILENAME == ARGV[2] { active[$1, $2] = 1; next }
            ($1 in c) && ($2 in c) && $1 != $2 && (($1, $2) in active) { print $1, $2 }' \
            "$state/tsort.err" "$1" "${3:-/dev/null}" | sort -u | sed -n 1p)
        [ -n "$cut" ] || break
        echo "Cycle broken: ${cut#* } builds with the installed ${cut% *} (pattern satisfied)" >&2
        awk -v cut="$cut" '$1 " " $2 != cut' "$1" > "$1.cut" && mv "$1.cut" "$1" || return 1
    done
    [ -s "$state/tsort.err" ] || return 0
    echo 'Refused: the dependency graph has a cycle:' >&2
    cat "$state/tsort.err" >&2
    rm -f "$2"
    return 1
}

run_query_workers()
{
    CROSS_BULK_NATIVE=$native CROSS_BULK_PKG_INFO=$native_pkg_info \
        CROSS_BULK_OPTIONS_CACHE=$cachearg CROSS_BULK_VARS_CONTEXT="$vars_context" \
        CROSS_BULK_STAGE_HOST_PYTHON=${stage_host_python:-} \
        CROSS_BULK_CROSSFED="$q/crossfed" CROSS_BULK_TARGET_SETTINGS="$target_settings" \
        "$@"
}

# Freeze the signatures that the parsers actually used. Later partial queries
# can update individual variable records without updating the completed graph.
# Keep relative includes in their original directory, including symlink hops.
graph_signatures()
{
    awk -v base="$PKGSRCDIR" -v nodes="$deps_count" '
        NF != 2 || entries[$2]++ { exit 1 }
        {
            entry = $2
            if ((getline names < entry) != 1) exit 1
            close(entry)
            count = split(names, files)
            if (!count) exit 1
            for (i = 1; i <= count; ++i) {
                name = files[i]
                required[name] = NR
                if (name ~ /\/build-options\/(native|target)\/build-options\.[^\/]+$/) continue
                if (!sub("/[^/]*$", "", name)) name = "."
                if (name == "") name = "/"
                required[name] = NR
            }
            file = entry ".sig"
            while ((rc = getline line < file) > 0) {
                if (split(line, row) != 5 || required[row[5]] != NR) exit 1
                delete required[row[5]]
                path = row[5] ~ /^\// ? row[5] : base "/" $1 "/" row[5]
                stamp = row[1] " " row[2] " " row[3] " " row[4]
                if (path in seen) {
                    if (seen[path] != stamp) exit 1
                } else {
                    seen[path] = stamp
                    print stamp, path
                }
            }
            close(file)
            if (rc < 0) exit 1
            for (name in required) exit 1
        }
        END { if (NR != nodes) exit 1 }
    ' "$@"
}

restore_cached_graph()
{
    [ -n "$vars_context" ] || return 1
    graph=$cache/graph
    for file in edges order skipped packages native-requirements target-build-edges paths signatures; do
        [ -f "$graph/$file" ] || return 1
    done
    [ -s "$graph/signatures" ] && [ -s "$graph/paths" ] || return 1
    # One bounded stat batch per group of distinct paths, with no node workers.
    # Keep only the paths that differ. A removed input has no current stat.
    file_sigs batch < "$graph/paths" | awk '
        FILENAME == ARGV[1] { old[$5] = $0; next }
        { if (old[$5] != $0) print $5; delete old[$5] }
        END { for (path in old) print path }
    ' "$graph/signatures" - > "$state/graph-changed.paths" || return 1
    graph_compared=yes
    [ ! -s "$state/graph-changed.paths" ] && [ "$providers_changed" = no ] || return 1
    rm -f "$state/graph-changed.paths"
    cp "$graph/edges" "$state/edges.new" &&
        cp "$graph/order" "$state/order.new" &&
        cp "$graph/skipped" "$state/skipped.new" &&
        cp "$graph/packages" "$state/packages.new" &&
        cp "$graph/native-requirements" "$state/native-requirements.new" &&
        cp "$graph/target-build-edges" "$state/target-build-edges.new" || return 1
    sort -u "$state/packages.new" > "$state/packages.sorted" &&
        mv "$state/packages.sorted" "$state/packages.new" || return 1
    mv "$state/edges.new" "$state/edges" &&
        mv "$state/order.new" "$state/order" &&
        mv "$state/skipped.new" "$state/skipped" &&
        mv "$state/native-requirements.new" "$state/native-requirements" &&
        mv "$state/target-build-edges.new" "$state/target-build-edges" &&
        mv "$state/packages.new" "$state/packages" || return 1
    if [ "$list" != "$state/order" ] || [ ! -r "$state/roots" ]; then
        sort -u "$list" > "$state/roots.tmp" && mv "$state/roots.tmp" "$state/roots" || return 1
    fi
    echo "Reused dependency graph: $state/order"
    return 0
}

save_cached_graph()
{
    [ -n "$cachearg" ] || return 0
    set -- "$q"/node-*.deps
    [ -f "$1" ] || return 0
    deps_count=$#
    set -- "$q"/node-*.vars
    [ -f "$1" ] && [ "$#" -eq "$deps_count" ] || return 0
    graph_tmp=$cache/.graph.$$.tmp
    rm -rf "$graph_tmp"
    mkdir "$graph_tmp" || return 1
    cp "$state/edges" "$state/order" "$state/skipped" "$state/packages" \
        "$state/native-requirements" "$state/target-build-edges" "$graph_tmp/" || {
        rm -rf "$graph_tmp"
        return 1
    }
    graph_signatures "$@" > "$graph_tmp/signatures" &&
        awk '{print $5}' "$graph_tmp/signatures" | tr '\n' '\0' > "$graph_tmp/paths" || {
        rm -rf "$graph_tmp"
        return 1
    }
    mv "$graph_tmp" "$cache/graph"
}

# A consumer can read a cached PKG_BUILD_OPTIONS value without parsing
# its provider. Use the previous package name to retire that answer, even
# when the new recipe changes PKGBASE. No second stat pass or make query.
invalidate_changed_options()
{
    if [ "$graph_compared" = yes ] && awk -v tree="$PKGSRCDIR/" -v cache="$cache/" '
        FILENAME == ARGV[1] {
            node = $1
            role = sub(/@native$/, "", node) ? "native" : "target"
            sub(/-[^-]+$/, "", $2)
            if ($2 !~ /^[a-zA-Z0-9+_.-]+$/) exit 1
            files[node] = files[node] " " role "/build-options." $2
            next
        }
        index($0, cache) == 1 { next }
        index($0, tree) != 1 { exit 1 }
        {
            split(substr($0, length(tree) + 1), part, "/")
            node = part[1] "/" part[2]
            if (!(node in files)) exit 1
            if (!seen[node]++) print files[node]
        }' "$cache/graph/packages" "$state/graph-changed.paths" > "$state/graph-options"; then
        while read -r items; do
            for item in $items; do rm -f "$cache/$item" || return 1; done
        done < "$state/graph-options"
    else
        # An incomplete graph or a shared makefile can affect any answer.
        rm -f "$cache/target"/build-options.* "$cache/native"/build-options.* || return 1
    fi
    rm -f "$state/graph-changed.paths" "$state/graph-options"
}

order()
{
    order_stop=0
    trap 'order_stop=1' HUP INT TERM
    new_cache
    if [ -n "$cachearg" ] && [ "${CROSS_BULK_VARS_CACHE:-yes}" != no ]; then
        mkdir -p "$state/vars"
        vars_context="deps-v2|$BMAKE|$MAKECONF|$PKGSRCDIR|$native|$env_identity|$cachearg|$(cksum < "$cache/identity" | awk '{ print $1 ":" $2 }')"
    else
        vars_context=
    fi
    graph_compared=no
    if restore_cached_graph; then
        trap - HUP INT TERM
        [ "$order_stop" = 0 ] || return 143
        return 0
    fi
    # Only dependency queries need a native pkg_info command.
    native_info
    # An interrupted refresh must not revive a graph from a previous order.
    if [ -n "$cachearg" ]; then
        invalidate_changed_options || return 1
        rm -rf "$cache/graph"
    fi
    jobs=${scheduler_jobs:-$(host_cpus)}
    count CROSS_BULK_JOBS "$jobs"
    q=$state/order-query
    rm -rf "$q"
    mkdir "$q"
    : > "$q/failed"
    : > "$state/edges.new"
    : > "$state/target-build-edges.new"
    : > "$state/soft.new"
    : > "$state/skipped.new"
    : > "$state/packages.new"
    sort -u "$list" > "$state/queue"
    : > "$state/seen"
    : > "$q/native-pending"
    : > "$q/crossfed"
    : > "$q/native-requirements"
    : > "$q/short"
    target_settings=
    order_phase=target
    query_index=0
    while [ -s "$state/queue" ] || { [ "$order_phase" = target ] && [ -s "$q/native-pending" ]; }; do
        [ "$order_stop" = 0 ] || { trap - HUP INT TERM; return 143; }
        if [ "$order_phase" = target ]; then
            # No native query runs until every target edge has been seen. A
            # native root encountered early can also be a later target tool.
            awk '/@native[ \t]*$/ { print }' "$state/queue" >> "$q/native-pending"
            awk '!/@native[ \t]*$/ { print }' "$state/queue" > "$state/target-queue"
            mv "$state/target-queue" "$state/queue"
            if [ ! -s "$state/queue" ]; then
                order_phase=native
                sort -u "$q/native-pending" > "$state/queue"
                awk '$1 ~ /@native$/ && $2 !~ /@native$/ { print $1 }' "$state/edges.new" | sort -u > "$q/crossfed"
                if [ -s "$q/crossfed" ]; then
                    target_settings=$(var pkgtools/pkg_install CROSSTARGETSETTINGS) || return 1
                fi
            fi
        fi
        : > "$state/next"
        : > "$q/frontier"
        : > "$q/frontier-map"
        awk 'function trim(s) {
                 sub(/^[ \t]+/, "", s)
                 sub(/[ \t]+$/, "", s)
                 return s
             }
             FILENAME == ARGV[1] { seen[trim($0)] = 1; next }
             { path = trim($0) }
             !(path in seen) { seen[path] = 1; print path }' \
            "$state/seen" "$state/queue" > "$state/queue.filtered"
        cat "$state/queue.filtered" >> "$state/seen"
        mv "$state/queue.filtered" "$state/queue"
        while read -r path; do
            key=node-$query_index
            query_index=$((query_index + 1))
            printf '%s|%s\n' "$key" "$path" >> "$q/frontier"
            printf '%s %s\n' "$path" "$key" >> "$q/frontier-map"
        done < "$state/queue"
        if [ -s "$q/frontier" ]; then
            [ "$order_stop" = 0 ] || { trap - HUP INT TERM; return 143; }
            state_lock_release_safe=no
            if run_query_workers xargs -P "$jobs" -I '{}' "$controller_shell" "$0" deps '{}' "$q" \
                < "$q/frontier"; then
                xargs_status=0
            else
                xargs_status=$?
            fi
            if [ "$xargs_status" -ge 128 ]; then
                echo "Dependency query workers exited with status $xargs_status; keeping the state lock" >&2
                return "$xargs_status"
            fi
            state_lock_release_safe=yes
            [ "$order_stop" = 0 ] || { trap - HUP INT TERM; return 143; }
        fi
        : > "$q/frontier-patterns"
        while read -r path key; do
            # Retry only a missing parallel result with no diagnostic. The
            # other nodes in this frontier already have their final results.
            if [ "$jobs" -gt 1 ] && [ ! -f "$q/$key.deps" ] && [ ! -s "$q/$key.err" ]; then
                [ "$order_stop" = 0 ] || { trap - HUP INT TERM; return 143; }
                run_query_workers "$controller_shell" "$0" deps "$key|$path" "$q" || :
            fi
            [ ! -s "$q/$key.err" ] || cat "$q/$key.err" >> "$state/logs/order.err" || return 1
            if [ ! -f "$q/$key.deps" ]; then
                echo "$path $key" >> "$q/failed"
                echo "$path order" >> "$state/failed"
                continue
            fi
            {
                IFS= read -r skip || return 1
                if [ -n "$skip" ]; then
                    echo "$path $skip" >> "$state/skipped.new" || return 1
                    continue
                fi
                cat "$q/$key.package" >> "$state/packages.new" || return 1
                cat "$q/$key.patterns" >> "$q/frontier-patterns" || return 1
                [ ! -f "$q/$key.short" ] || cat "$q/$key.short" >> "$q/short" || return 1
                echo "$path $path" >> "$state/edges.new" || return 1
                while read -r dep edge_kind; do
                    [ -n "$dep" ] || continue
                    echo "$dep $path" >> "$state/edges.new" || return 1
                    case "$edge_kind" in
                    soft) echo "$dep $path" >> "$state/soft.new" || return 1 ;;
                    target-build) echo "$dep $path" >> "$state/target-build-edges.new" || return 1 ;;
                    esac
                    echo "$dep" >> "$state/next" || return 1
                done
            } < "$q/$key.deps"
        done < "$q/frontier-map"
        if [ -s "$q/failed" ]; then
            echo 'Refused: the dependencies of these packages could not be read:' >&2
            while read -r path key; do
                echo "$path order" >&2
                [ ! -s "$q/$key.err" ] || tail -n 5 "$q/$key.err" | sed 's/^/    /' >&2
            done < "$q/failed"
            return 1
        fi
        # A later consumer may constrain an already visited native package.
        # Reopen only previously elided nodes receiving a new requirement.
        sort -u "$q/frontier-patterns" > "$q/frontier-patterns.sorted"
        LC_ALL=C sort -u "$q/native-requirements" "$q/frontier-patterns.sorted" > "$q/merged"
        awk 'FILENAME == ARGV[1] {old[$0]=1; next} FILENAME == ARGV[2] {short[$1]=1; next}
             !($0 in old) && ($1 in short) {print $1}' "$q/native-requirements" "$q/short" "$q/merged" > "$q/reopen"
        mv "$q/merged" "$q/native-requirements" || return 1
        if [ -s "$q/reopen" ]; then
            awk 'FILENAME == ARGV[1] {r[$1]=1; next} !($1 in r)' "$q/reopen" "$state/seen" > "$q/seen"
            mv "$q/seen" "$state/seen" || return 1
            cat "$q/reopen" >> "$state/next"
        fi
        sort -u "$state/next" > "$state/queue"
    done
    [ "$order_stop" = 0 ] || { trap - HUP INT TERM; return 143; }
    refused=$(skipped_deps "$state/skipped.new" "$state/edges.new")
    if [ -n "$refused" ]; then
        echo 'Refused: these packages depend on packages the profile skips:' >&2
        echo "$refused" >&2
        return 1
    fi
    sort_edges "$state/edges.new" "$state/order.new" "$state/soft.new" || return 1
    if [ -n "$cachearg" ]; then
        if options_snapshot > "$cache/options.identity.tmp" &&
            mv "$cache/options.identity.tmp" "$cache/options.identity"; then
            :
        else
            rm -rf "$cache"
            cachearg=
            vars_context=
            echo 'Dependency queries completed, but cache validation failed; results will not be reused' >&2
        fi
    fi
    rm -f "$state/soft.new"
    mv "$state/skipped.new" "$state/skipped"
    rm -f "$state/target-build-edges" || return 1
    mv "$state/edges.new" "$state/edges" || return 1
    mv "$state/order.new" "$state/order"
    sort -u "$state/packages.new" > "$q/packages.sorted" && mv "$q/packages.sorted" "$state/packages" && rm "$state/packages.new" || return 1
    mv "$q/native-requirements" "$state/native-requirements" || return 1
    if [ "$list" != "$state/order" ] || [ ! -r "$state/roots" ]; then
        sort -u "$list" > "$state/roots.new" && mv "$state/roots.new" "$state/roots" || return 1
    fi
    mv "$state/target-build-edges.new" "$state/target-build-edges" || return 1
    if [ -n "$cachearg" ]; then
        if pkgdb_snapshot > "$cache/providers.tmp"; then
            mv "$cache/providers.tmp" "$cache/providers"
        else
            rm -rf "$cache"
            cachearg=
        fi
    fi
    save_cached_graph || {
        echo 'Dependency graph is valid, but its cache could not be saved' >&2
    }
    rm -f "$state/queue" "$state/next"
    rm -rf "$q"
    [ "$order_stop" = 0 ] || { trap - HUP INT TERM; return 143; }
    echo "Ordered $(wc -l < "$state/order") packages: $state/order; skipped $(wc -l < "$state/skipped")"
    trap - HUP INT TERM
}

# Emit a compact selected-target/closure summary while the state lock is held.
selected_summary()
{
    summary_cachearg=$cachearg
    cachearg=
    if mk -C "$PKGSRCDIR/pkgtools/pkg_install" show-vars \
        VARNAMES='OPSYS MACHINE_ARCH MACHINE_GNU_PLATFORM' \
        < /dev/null > "$state/selected-target.tmp"; then
        cachearg=$summary_cachearg
    else
        summary_status=$?
        cachearg=$summary_cachearg
        rm -f "$state/selected-target.tmp"
        return "$summary_status"
    fi
    identity=$(cat "$state/selected-target.tmp") || return 1
    rm -f "$state/selected-target.tmp"
    set -f
    set -- $identity
    set +f
    [ "$#" -eq 3 ] || { echo 'Unexpected target identity metadata' >&2; return 1; }
    target_opsys=$1 target_arch=$2 target_platform=$3
    roots_count=$(awk 'NF && $1 !~ /^#/ { n++ } END { print n + 0 }' "$list") || return 1
    counts=$(awk '$1 ~ /@native$/ { n++ } END { print NR + 0, n + 0 }' "$state/order") || return 1
    set -f
    set -- $counts
    set +f
    [ "$#" -eq 2 ] || return 1
    closure_count=$1 native_count=$2
    echo "Target: $target_opsys $target_arch ($target_platform)"
    echo "Selected roots: $roots_count"
    echo "Dependency closure: $closure_count packages ($((closure_count - native_count)) target, $native_count native)"
}

selected_order()
{
    mode=order
    order
    mode=summary
    selected_summary
}

# UI callers can order selected roots and build their graph under one lock.
# The outer dispatcher owns the state lock across both canonical operations.
selected_build()
{
    mode=order
    order
    mode=summary
    selected_summary
    mode=build
    # Order's PBULK options cache is for dependency planning only. Standalone
    # build queries installed dependencies and keys its answers separately.
    cachearg=
    vars_cache=
    vars_context=
    build_vars_context=
    env_identity=
    native_pkg_info=
    target_pkg_info=
    target_settings=
    build
}

# True if the distinfo of a package lists distfiles and DISTDIR has each
# with its recorded size. A package without distinfo asks bmake.
have_distfiles()
{
    : > "$state/sizes"
    [ -f "$PKGSRCDIR/$1/distinfo" ] || return 1
    awk '$1 == "Size" && $3 == "=" && NF == 5 { sub(/^\(/, "", $2); sub(/\)$/, "", $2); print $2, $4; n++ }
        END { exit !n }' "$PKGSRCDIR/$1/distinfo" > "$state/sizes" || return 1
    while read -r file size; do
        [ -f "$distdir/$file" ] && [ "$(wc -c < "$distdir/$file" | tr -d ' ')" = "$size" ] || return 1
    done < "$state/sizes"
}

fetch()
{
    reuse_cache
    distdir=$(var pkgtools/pkg_install DISTDIR)
    case "$distdir" in /*) ;; *) echo "DISTDIR is not absolute: $distdir" >&2; return 1 ;; esac
    # A native tool that a target package needs gets the target settings,
    # as in build (build_native): cross-libtool refuses to parse without them.
    target_settings=$(var pkgtools/pkg_install CROSSTARGETSETTINGS)
    crossfed=$(awk '$1 ~ /@native$/ && $2 !~ /@native$/ { print $1 }' "$state/edges" | sort -u)
    # selected-build already lets each package fetch its sources. This
    # explicit prefetch groups overlapping distinfo entries in one worker.
    limit=${scheduler_jobs:-$(host_cpus)}
    count CROSS_BULK_JOBS "$limit"
    queue=$(mktemp -d "$state/fetch.XXXXXXXX") || return 1
    : > "$queue/inputs"
    while read -r path; do
        dir=${path%@native}
        have_distfiles "$dir" && continue
        if [ -s "$state/sizes" ] && [ -f "$PKGSRCDIR/$dir/distinfo" ]; then
            awk -v node="$path" '{print node, $1}' "$state/sizes" >> "$queue/inputs"
        else
            # Generated or missing distinfo has no safe parallelism evidence.
            echo "$path" >> "$queue/serial"
        fi
    done < "$state/order"
    awk -v limit="$limit" -v dest="$queue" '
        function root(x) { while (x in parent) x = parent[x]; return x }
        {
            if (!seen[$1]++) nodes[++n] = $1
            if ($2 in owner) {
                a = root($1); b = root(owner[$2])
                if (a != b) parent[a] = b
            } else owner[$2] = $1
        }
        END {
            for (i = 1; i <= n; ++i) {
                r = root(nodes[i])
                if (!(r in worker)) worker[r] = (nextid++ % limit)
                file = dest "/worker." worker[r]
                print nodes[i] >> file
                close(file)
            }
        }' "$queue/inputs" || return 1
    pids=
    for job in "$queue"/worker.*; do
        [ -f "$job" ] || continue
        fetch_group "$job" &
        pids="$pids $!"
    done
    status=0
    for pid in $pids; do wait "$pid" || status=1; done
    if [ -s "$queue/serial" ]; then fetch_group "$queue/serial" || status=1; fi
    rm -rf "$queue"
    rm -f "$state/sizes"
    return "$status"
}

fetch_group()
{
    while read -r path; do
        dir=${path%@native}
        set -f
        if [ "$dir" = "$path" ]; then set --
        elif printf '%s\n' "$crossfed" | grep -qFx "$path"; then set -- USE_CROSS_COMPILE=no $target_settings
        else set -- USE_CROSS_COMPILE=no; fi
        set +f
        option_cache_role "$path"
        skip=$(mk -C "$PKGSRCDIR/$dir" "$@" show-var VARNAME=PKG_SKIP_REASON < /dev/null) || skip=
        if [ -n "$skip" ]; then
            echo "$path $skip" >> "$state/skipped"
            continue
        fi
        log=$state/logs/fetch-$(echo "$path" | tr / _).log
        mk -C "$PKGSRCDIR/$dir" "$@" fetch < /dev/null > "$log" 2>&1 ||
            echo "$path fetch" >> "$state/failed-fetch"
    done < "$1"
}

# Use the same role, variables and arguments as build_one and build_native.
stage_lock_rows()
{
    while IFS= read -r stage_node; do
        [ -n "$stage_node" ] || continue
        stage_lock_row "$stage_node" || return $?
    done
}

stage_lock_row()
{
    stage_node=$1
    case "$stage_node" in
        *@native)
            stage_path=${stage_node%@native}
            vars_context=${build_vars_context:+$build_vars_context|native}
            set -f
            set -- USE_CROSS_COMPILE=no PACKAGES="$native_packages"
            ! grep -qFx "$stage_node" "$run/crossfed" || set -- "$@" $target_settings
            set +f ;;
        *) stage_path=$stage_node; vars_context=${build_vars_context:+$build_vars_context|target}; set -- ;;
    esac
    stage_values=$(pkg_vars "$stage_path" 'PKGNAME WRKDIR PKG_SKIP_REASON PKGBASE PKGVERSION_NOREV PKGFILE WRKOBJDIR' "$@") || return $?
    stage_work=$(printf '%s\n' "$stage_values" | sed -n 2p)
    stage_root=$(printf '%s\n' "$stage_values" | sed -n 7p)
    [ -n "$stage_root" ] || stage_root=$(dirname "$stage_work")
    case "$stage_root:$stage_work" in /*:/*) ;; *) echo "Invalid stage metadata for $stage_node" >&2; return 1 ;; esac
    printf '%s\t%s\t%s\n' "$stage_root" "$stage_work" "$stage_node"
}

stage_lock_rows_indexed()
{
    stage_tab=$(printf '\t')
    while IFS="$stage_tab" read -r stage_index stage_node; do
        [ -n "$stage_node" ] || continue
        printf '%s\t' "$stage_index"
        stage_lock_row "$stage_node" || return $?
    done
}

# Query stage metadata in a round-robin split within the SDK job budget.
# Indexed rows restore the input order after workers finish at different times.
stage_collect_lock_rows()
{
    stage_count=$(awk 'NF { n++ } END { print n + 0 }' "$1") || return 1
    stage_limit=${scheduler_jobs:-$cpus}
    count CROSS_BULK_JOBS "$stage_limit"
    if [ "$stage_limit" -gt "$cpus" ]; then
        echo "CROSS_BULK_JOBS=$stage_limit exceeds resolved CPU capacity=$cpus" >&2
        return 1
    fi
    if [ "$stage_count" -le 1 ] || [ "$stage_limit" -eq 1 ]; then
        stage_lock_rows < "$1"
        return $?
    fi

    stage_dir=$(mktemp -d "$run/stage-queries.XXXXXXXX") || return 1
    if ! (cd "$stage_dir" && awk -v workers="$stage_limit" '
        NF {
            sequence = sequence + 1
            group = (sequence - 1) % workers + 1
            file = sprintf("%09d.nodes", group)
            print sequence "\t" $0 >> file
            close(file)
        }
    ') < "$1"; then
        rm -r "$stage_dir"
        return 1
    fi
    stage_prior_safe=$state_lock_release_safe
    state_lock_release_safe=no
    stage_pids=
    for stage_part in "$stage_dir"/*.nodes; do
        stage_lock_rows_indexed < "$stage_part" > "$stage_part.rows" &
        stage_pids="$stage_pids $!"
    done

    stage_status=0
    for stage_pid in $stage_pids; do
        while :; do
            stage_rc=0
            wait "$stage_pid" || stage_rc=$?
            # A trapped signal can interrupt wait before the child exits.
            [ "$stage_rc" -gt 128 ] && kill -0 "$stage_pid" 2>/dev/null || break
        done
        if [ "$stage_rc" -ge 128 ] || [ "$stage_status" -eq 0 ]; then
            stage_status=$stage_rc
        fi
    done
    [ "$stage_status" -lt 128 ] || return "$stage_status"
    state_lock_release_safe=$stage_prior_safe
    if [ "$stage_status" -eq 0 ]; then
        awk -F '\t' -v count="$stage_count" '
            NF != 4 || $1 !~ /^[0-9]+$/ || $1 < 1 || $1 > count || ($1 in rows) {
                invalid = 1
                next
            }
            { rows[$1] = $2 "\t" $3 "\t" $4; seen++ }
            END {
                if (invalid || seen != count) exit 1
                for (i = 1; i <= count; i++) {
                    if (!(i in rows)) exit 1
                    print rows[i]
                }
            }
        ' "$stage_dir"/*.rows || stage_status=$?
    fi
    rm -r "$stage_dir"
    return "$stage_status"
}

stage_supervise()
{
    stage_mode=$1
    stage_nodes=$2
    stage_rows=$state/.stage-locks.$$.tsv
    stage_json=$state/.stage-locks.$$.json
    stage_manifest=$state/.stage-locked.$$.txt
    stage_status=0
    stage_collect_lock_rows "$stage_nodes" > "$stage_rows" || stage_status=$?
    if [ "$stage_status" -ne 0 ] || [ "${stop:-0}" != 0 ]; then
        rm -f "$stage_rows"
        [ "$stage_status" -eq 0 ] || return "$stage_status"
        return 143
    fi
    "$host_python" -B -c 'import json,sys; rows=[x.rstrip("\n").split("\t") for x in open(sys.argv[1])]; assert all(len(x)==3 for x in rows); json.dump([{"root":a,"work":b,"node":c} for a,b,c in rows],open(sys.argv[2],"w"))' "$stage_rows" "$stage_json" || return 1
    rm -f "$stage_rows"
    stage_script=$(cd "$(dirname "$0")" && pwd -P)/$(basename "$0")
    stage_shell=$(command -v "$controller_shell") || return 1
    case "$stage_shell" in /*) ;; *) echo 'Cannot resolve the selected controller shell' >&2; return 1 ;; esac
    # Every stage uses host tools. Protect the target database for target
    # nodes and for native tools that receive target build settings.
    stage_reads_target=$(awk '
        FILENAME == ARGV[1] { crossfed[$0] = 1; next }
        NF && ($0 !~ /@native$/ || $0 in crossfed) { print "yes"; exit }
    ' "$run/crossfed" "$stage_nodes") || return 1
    state_lock_release_safe=no
    native_info
    stage_target_db=
    if [ "$stage_reads_target" = yes ]; then
        stage_target_db=$(k_database "${target_pkg_info:-}")
    fi
    set --
    for stage_db in "$(k_database "$native_pkg_info")" "$stage_target_db"; do
        case "$stage_db" in /*) set -- "$@" --prefix-database "$stage_db" ;; esac
    done
    # The SDK accounts for the implicit slot of an inherited jobserver.
    if [ "$mode" = build ] && [ -z "$scheduler_cpus" ]; then
        set -- "$@" --host-jobs "$cpus"
    fi
    set -- "$host_python" -B -E -S "$(dirname "$stage_script")/stage-context-supervisor.py" \
        --sdk-source "$sdk_source" --locks "$stage_json" --manifest "$stage_manifest" \
        --packages "${packages%/All}" --native-packages "$native_packages" \
        "$@" --bulk -- "$stage_shell" "$stage_script" "$stage_mode" "$list" "$state"
    if [ "$mode" = build ]; then
        # A signal to the state owner must reach its trap while the supervisor runs.
        CROSS_BULK_CPUS="$scheduler_cpus" CROSS_BULK_JOBS="$scheduler_jobs" \
            CROSS_BULK_BINARY_INSTALLED="$binary_selection_file" \
            CROSS_BULK_STAGE_LOCKS="$stage_json" "$@" < /dev/null &
        stage_pid=$!
        while :; do
            stage_status=0
            wait "$stage_pid" || stage_status=$?
            [ "$stage_status" -gt 128 ] && kill -0 "$stage_pid" 2>/dev/null || break
        done
    else
        CROSS_BULK_CPUS="$scheduler_cpus" CROSS_BULK_JOBS="$scheduler_jobs" \
            CROSS_BULK_BINARY_INSTALLED="$binary_selection_file" CROSS_BULK_STAGE_LOCKS="$stage_json" "$@" || stage_status=$?
    fi
    # A normal supervisor exit proves that the owned session was drained.
    if [ "$stage_status" -lt 128 ]; then state_lock_release_safe=yes; fi
    rm -f "$stage_json"
    if [ "$mode" = build ] && [ -f "$state/build.lock/stop" ]; then stop=1; fi
    if [ "${stop:-0}" = 1 ] && [ "$stage_status" = 0 ]; then return 143; fi
    return "$stage_status"
}

# Package-level parallelism. CROSS_BULK_JOBS packages build at once (default:
# the selected SDK CPU capacity), deepest dependency chains first. All of
# them share one GNU make jobserver FIFO with one token per CPU
# (cross-bulk-worker.py): GNU make, Cargo and Ninja take tokens while they have work,
# so the packages still compiling use the CPUs that others leave idle. Tools
# that cannot join the FIFO get MAKE_JOBS, the CPU count divided by
# CROSS_BULK_JOBS. CROSS_BULK_CPUS overrides the SDK's detected CPU count.
host_cpus()
{
    set --
    [ -z "$scheduler_cpus" ] || set -- --jobs "$scheduler_cpus"
    if [ -z "${host_python:-}" ] || [ -z "${sdk_source:-}" ]; then
        selected=$(mk -C "$PKGSRCDIR/pkgtools/pkg_install" \
            show-vars VARNAMES='EMBERBSD_HOST_PYTHON EMBERBSD_SDK_SOURCE' < /dev/null) || {
            echo 'Cannot read the selected SDK source and host Python from MAKECONF' >&2
            exit 2
        }
        [ "$(printf '%s\n' "$selected" | wc -l | tr -d ' ')" = 2 ] || {
            echo 'Unexpected selected SDK source and host Python metadata' >&2
            exit 2
        }
        host_python=$(printf '%s\n' "$selected" | sed -n 1p)
        sdk_source=$(printf '%s\n' "$selected" | sed -n 2p)
    fi
    case "$host_python" in /*) ;; *) echo 'EMBERBSD_HOST_PYTHON is not an absolute selected tool path' >&2; exit 2 ;; esac
    case "$sdk_source" in /*) ;; *) echo 'EMBERBSD_SDK_SOURCE is not an absolute SDK source path' >&2; exit 2 ;; esac
    n=$("$host_python" -B -E -S "$sdk_source/scripts/resolve-jobs.py" "$@") || {
        echo 'The SDK could not resolve the available CPU count' >&2
        exit 2
    }
    count SDK_CPU_COUNT "$n"
    echo "$n"
}

count()
{
    case "$2" in ''|*[!0-9]*|0) echo "$1 must be a positive number: $2" >&2; exit 2 ;; esac
}

# A node starts only when every dependency node in STATE/edges is done, so
# a package never builds a dependency itself. pkgsrc's depends step would
# still build one in place (DEPENDS_TARGET in the dependency's directory and
# WRKDIR) when the installed package does not match the required pattern,
# such as a buildlink pin older than the built PKGREVISION; two dependents
# would then build in one WRKDIR at once. So every build run gets a
# DEPENDS_TARGET that no makefile defines: such a dependent fails at once,
# and its log names the dependency ("Verifying
# emberbsd-refuse-unpreflighted-dependency for ...").
# Only the scheduler writes the
# state files; a node reports its result in STATE/run/KEY.result, written to
# a temporary name and renamed. Compiles never wait for a lock; only the
# installs into a shared prefix do. pkgsrc runs every pkg_add as
# NATIVE_PKG_ADD_CMD, which the build points at STATE/run/pkg_add. That
# wrapper runs pkg_add as the SDK writer of its package database (its first
# -K argument: the target sysroot or the native host prefix). Installs into
# one prefix never overlap, and an install stops before it changes a file
# when another build reads that prefix. The supervised stage of this build
# reads both prefixes, so its own installs continue.
#
# A native package built before the native profile kept rc.d in the host
# prefix (Ports 6869ff45) recorded "# DIR: /etc/rc.d m" in its +DIRS. When
# pkg_add -U replaces it, its +DIRS REMOVE runs "rmdir -p /etc/rc.d"; on
# macOS that path is protected, and the attempt waits on a privacy prompt
# (TCC SystemPolicySysAdminFiles) with the database lock held. The native
# prefix never owns a path outside it, so before each install into the native
# database the wrapper marks every refcounted directory or file outside the
# recording package's prefix (its +CONTENTS @cwd) as preexisting, the state
# that pkgsrc's +DIRS and +FILES record for a path that existed before the
# package: REMOVE then leaves it alone. Target databases are not changed.
# The package database of a pkg_info or pkg_add command: its first -K argument.
k_database()
(
    set -f
    set -- $1
    while [ "$#" -gt 1 ]; do [ "$1" != -K ] || { echo "$2"; return 0; }; shift; done
)

pkg_add_wrapper()
{
    native_info
    native_db=$(k_database "$native_pkg_info")
    cat <<WRAPPER
#!/bin/sh
# Written by scripts/cross-bulk.sh build: one pkg_add per package database.
host_python='$host_python'
prefix_lock='$sdk_source/scripts/prefix-lock.py'
receipt_tool='$(cd "$(dirname "$0")" && pwd -P)/cross-bulk-package-receipt.py'
target_db='${target_database:-}'
native_db='$native_db'
WRAPPER
    cat <<'WRAPPER'
if [ "${1:-}" = --check-depending ]; then
    # pkgsrc replace passes -U -D. Keep pkg_add's checks of all installed
    # reverse dependencies when the requested source would downgrade a tool.
    shift
    for arg do
        shift
        [ "$arg" = -D ] || set -- "$@" "$arg"
    done
fi
db=default
prev=
for arg do
    if [ "$prev" = -K ]; then db=$arg; break; fi
    prev=$arg
done
# Run again as the writer of this database; the lock stays until pkg_add exits.
case "$db" in /*) writer=$db ;; *) writer= ;; esac
report=
case "${CROSS_BULK_PKG_ADD_JOB:-}" in
    ''|*/*) ;;
    *) report=${0%/*}/$CROSS_BULK_PKG_ADD_JOB.pkg-add ;;
esac
# The public archive exists when pkgsrc calls pkg_add. Report it before the
# writer lock, including when this installation must wait for other jobs.
if [ -n "$report" ] && [ -n "$writer" ] && [ -n "${CROSS_BULK_RECEIPT_ARCHIVE:-}" ] &&
    { [ "$writer" = "$target_db" ] || [ "$writer" -ef "$target_db" ]; } &&
    [ "${CROSS_BULK_PREFIX_WRITER:-}" != "$db" ] &&
    { [ ! -f "${report%.pkg-add}.archive" ] || [ -f "${report%.pkg-add}.retry-archive" ]; }; then
    for archive_arg do :; done
    if [ "${archive_arg##*/}" = "${CROSS_BULK_RECEIPT_ARCHIVE##*/}" ]; then
        if [ "$archive_arg" -ef "$CROSS_BULK_RECEIPT_ARCHIVE" ] ||
            cmp -s "$archive_arg" "$CROSS_BULK_RECEIPT_ARCHIVE"; then
            "$host_python" -B -E -S "$receipt_tool" "${report%.pkg-add}" \
                "$CROSS_BULK_RECEIPT_ROOT" "$CROSS_BULK_RECEIPT_NAME" "$CROSS_BULK_RECEIPT_ARCHIVE" > /dev/null || exit 1
        elif [ -f "${report%.pkg-add}.retry-archive" ]; then
            echo 'Staged package differs from its completion receipt' >&2
            exit 1
        fi
    fi
fi
if [ -n "$writer" ] && [ "${CROSS_BULK_PREFIX_WRITER:-}" != "$db" ]; then
    CROSS_BULK_PREFIX_WRITER=$db
    export CROSS_BULK_PREFIX_WRITER
    case "$0" in /*) self=$0 ;; *) self=$(pwd -P)/$0 ;; esac
    rc=0
    "$host_python" -B -E -S "$prefix_lock" write --database "$db" -- "$self" "$@" || rc=$?
    # The lock helper returns EX_TEMPFAIL before it starts pkg_add. Keep a
    # real pkg_add failure with that same status on the normal error path.
    if [ "$rc" -eq 75 ] && [ -n "$report" ] && [ ! -f "$report.returned-75" ]; then
        printf '%s\n' "$db" > "$report.busy"
    fi
    exit "$rc"
fi
if [ -n "$native_db" ] && [ "$db" = "$native_db" ]; then
    grep -lE '^# (DIR|FILE): /' "$db"/*/+DIRS "$db"/*/+FILES 2> /dev/null |
    while read -r meta; do
        pkgdir=${meta%/*}
        prefix=$(sed -n '/^@cwd /{s/^@cwd //;p;q;}' "$pkgdir/+CONTENTS")
        case "$prefix" in /?*) ;; *) continue ;; esac
        case "$meta" in */+DIRS) kind=dirs ;; *) kind=files ;; esac
        sed -En 's/^# (DIR|FILE): (\/[^ ]*).*/\2/p' "$meta" |
        while read -r path; do
            case "$path" in "$prefix"|"$prefix"/*) continue ;; esac
            shadow=$db.refcount/$kind$path
            [ -d "$shadow" ] && [ ! -f "$shadow/+PREEXISTING" ] || continue
            echo "${pkgdir##*/}" > "$shadow/+PREEXISTING"
            echo "cross-bulk: $path is outside the native prefix of ${pkgdir##*/}; marked preexisting" >&2
        done
    done
fi
rc=0
WRAPPER
    printf '%s "$@" || rc=$?\n' "$1"
    cat <<'WRAPPER'
if [ "$rc" -eq 75 ] && [ -n "$report" ]; then : > "$report.returned-75"; fi
exit "$rc"
WRAPPER
}

dev_of()
{
    stat -c %d "$1" 2> /dev/null || stat -f %d "$1" 2> /dev/null
}

# The trash directory: WRKOBJDIR/.cross-bulk-trash, or none.
trash_init()
{
    trash=
    wrkobj=$(var pkgtools/pkg_install WRKOBJDIR)
    case "$wrkobj" in /?*) ;; *) return 0 ;; esac
    mkdir -p "$wrkobj/.cross-bulk-trash" 2> /dev/null || return 0
    trash=$(CDPATH= cd -- "$wrkobj/.cross-bulk-trash" && pwd -P) || trash=
    case "$trash" in */.cross-bulk-trash) ;; *) trash= ; return 0 ;; esac
    trash_dev=$(dev_of "$trash") || trash=
}

# Rename an old WRKDIR ($1) of job $2 into the trash: one rename on the
# same file system. Fails (and the clean step removes it) when there is
# no trash or the WRKDIR is on another file system.
retire()
{
    [ -n "$trash" ] || return 1
    case "$1" in /?*) ;; *) return 1 ;; esac
    [ -d "$1" ] && [ ! -L "$1" ] || return 0
    [ "$(dev_of "$(dirname "$1")")" = "$trash_dev" ] || return 1
    mv "$1" "$trash/$stamp.$2" 2> /dev/null && [ ! -e "$1" ]
}

# The build-input digest (scripts/cross-bulk-inputs.py) of package $1 with
# bmake arguments $2..., in inputs_digest; empty when it cannot be computed
# for the selected context. A shared stage binds the matched pair fields. A work directory
# keeps the digest of the inputs it was built from in .cross-bulk-inputs.
# The last name always has a value: command substitution drops trailing
# empty lines.
build_input_names='PKGPATH MAKECONF EMBERBSD_HOST_MAKECONF EMBERBSD_NATIVE_TOOLSET_MAKECONF EMBERBSD_NATIVE_CXX_BINDING_RECORD EMBERBSD_NATIVE_CXX_STAGE_ROOT WRKOBJDIR DISTDIR PACKAGES PKG_DBDIR LOCALBASE EMBERBSD_HOST_PREFIX EMBERBSD_CROSS_HOST_PREFIX EMBERBSD_CROSS_SYSROOT EMBERBSD_SDK_SOURCE TMPDIR TMP TEMP SYSROOT EMBERBSD_CACHE_ROOT EMBERBSD_BUILD_ROOT PKGVERSION_NOREV DISTINFO_FILE PATCHDIR FILESDIR LOCALPATCHES DISTFILES PATCHFILES PKG_OPTIONS USE_LANGUAGES USE_TOOLS GNU_CONFIGURE USE_LIBTOOL CONFIGURE_SCRIPT CONFIGURE_DIRS CONFIGURE_ARGS CONFIGURE_ENV MESON_ARGS CMAKE_ARGS CMAKE_CONFIGURE_ARGS MAKE_ENV MAKE_FLAGS BUILD_DIRS BUILD_TARGET INSTALL_DIRS INSTALL_TARGET INSTALL_ENV INSTALLATION_DIRS PLIST_SRC PLIST_SUBST SUBST_CLASSES DEPENDS CONFLICTS PREFIX PKGMANDIR CFLAGS CXXFLAGS CPPFLAGS LDFLAGS CC CXX CPP FC PBULK_CACHE_DIRECTORY _EMBER_PROVIDER_OPTIONS NATIVE_CC LD AS AR NM RANLIB OBJCOPY STRIP PATH MACHINE_GNU_PLATFORM EMBERBSD_CROSS_TOOLS _EMBER_TARGET_COMPILER_ID EMBERBSD_CROSS_TARGET EMBERBSD_CROSS_LIBC_MODE EMBERBSD_CROSS_COMPILER_FAMILY EMBERBSD_HOST_COMPILER_FAMILY EMBERBSD_NATIVE_TOOLSET_VERIFIED EMBERBSD_NATIVE_CXX_ABI_NAMESPACE MACHINE_ARCH OPSYS OS_VERSION .MAKE.MAKEFILES PKGNAME .CURDIR'
build_provider_options_arg='_EMBER_PROVIDER_OPTIONS=${MAKEVARS:MPKG_BUILD_OPTIONS.*:O:u:@o@${o}=${${o}:ts,}@}'

build_inputs()
{
    bi_path=$1
    shift
    inputs_digest=
    [ -n "${host_python:-}" ] && [ -x "$host_python" ] || return 0
    bi_fields=$build_input_names
    if [ "${bi_role:-target}" = target ]; then
        shared_pair_for_path "$bi_path" || :
        if [ -n "$shared_pair" ] && [ "$(cat "$run/shared-$shared_pair/enabled" 2>/dev/null)" = yes ]; then
            # The shared stage is reusable only in the same evaluated pair context.
            bi_fields=$(printf '%s\n' "$shared_fields $build_input_names" |
                awk '{ for (i=1; i<=NF; i++) if ($i != ".CURDIR" && !seen[$i]++) printf "%s ", $i } END { print ".CURDIR" }')
        fi
    fi
    # pkgsrc stores phase-local BUILDLINK_PREFIX and tool paths in WRKDIR.
    # Compare the same recipe evaluation before configure and on every retry.
    # Record the effective buildlink options on both a cold parse and a cache hit.
    bi_vars=$(pkg_vars "$bi_path" "$bi_fields" "$@" _MAKEVARS_MK=defined EMBERBSD_KEY_QUERY=yes "$build_provider_options_arg" 2>> "$log") || return 0
    bi_digest=$(printf '%s\n' "$bi_vars" | "$host_python" -B -E -S "$(dirname "$0")/cross-bulk-inputs.py" \
        --pkgsrc "$PKGSRCDIR" --wrkdir "$wrkdir" --names "$bi_fields" 2>> "$log") || return 0
    case "$bi_digest" in ''|*[!0123456789abcdef]*) return 0 ;; esac
    [ "${#bi_digest}" -eq 64 ] || return 0
    inputs_digest=$bi_digest
}

# Before a build, keep or drop the build-input record of WRKDIR $1 as
# prepare_wrkdir (or a stage-local run) decided in inputs_record. A new
# record (write) is made only by finish_build_inputs after the package was
# made. An interrupted fresh stage retains separate start-input evidence.
record_build_inputs()
{
    rbi_file=$1/.cross-bulk-inputs
    case "${inputs_record:-}" in
    write)
        rm -f "$rbi_file"
        if [ -n "$inputs_digest" ]; then
            mkdir -p "$1" && printf 'cross-bulk-inputs-v1 %s\n' "$inputs_digest" > "$1/.cross-bulk-start-inputs.tmp" &&
                mv "$1/.cross-bulk-start-inputs.tmp" "$1/.cross-bulk-start-inputs" || return 1
        fi ;;
    same)
        # Objects built from other inputs make the record unknown.
        if [ "${stage_local:-no}" = yes ]; then rm -f "$1/.cross-bulk-start-inputs"; fi
        if [ -z "$inputs_digest" ] || [ ! -f "$rbi_file" ] ||
            [ "$(cat "$rbi_file" 2>/dev/null)" != "cross-bulk-inputs-v1 $inputs_digest" ]; then
            rm -f "$rbi_file"
        fi ;;
    *) rm -f "$rbi_file" ;;
    esac
    return 0
}

# After a successful build, record the build inputs of the new objects in
# WRKDIR $1. Only a build that compiled its objects from a clean or empty
# WRKDIR writes a record (inputs_record=write from prepare_wrkdir). A retry
# in a kept WRKDIR and every stage-local run (package-install, patch-refresh,
# buildlink-refresh) only keep a present record that equals the current
# digest: they do not compile all objects from the current inputs. A record
# that cannot be written is removed: the next revision change then stops as
# before.
finish_build_inputs()
{
    fbi_file=$1/.cross-bulk-inputs
    if [ "${inputs_record:-}" != write ]; then
        [ "${inputs_record:-}" = same ] && [ -n "$inputs_digest" ] &&
            [ "$(cat "$1/.cross-bulk-start-inputs" 2>/dev/null)" = "cross-bulk-inputs-v1 $inputs_digest" ] || return 0
    fi
    [ -n "$inputs_digest" ] && [ -d "$1" ] && [ ! -L "$1" ] || return 0
    if printf 'cross-bulk-inputs-v1 %s\n' "$inputs_digest" > "$fbi_file.tmp" &&
        mv "$fbi_file.tmp" "$fbi_file"; then
        rm -f "$1/.cross-bulk-start-inputs"
    else
        rm -f "$fbi_file.tmp" "$fbi_file"
    fi
    return 0
}

# Set clean to the clean target, or to nothing when the WRKDIR ($1) went to
# the trash: each target-mode bmake run parses the whole package again
# (seconds each), and the clean step would have nothing to remove.
# $2 names the job, $3 is the PKGPATH and the rest are its bmake arguments.
prepare_wrkdir()
{
    clean=clean
    prepare_wrkdir_error=
    repackage_work=no
    inputs_record=write
    if [ -e "$1" ] || [ -L "$1" ]; then
        work_identity=$("$host_python" -B -E -S "$(dirname "$0")/cross-bulk-workdir.py" "$1" "$base" "$version" "$name" ${inputs_digest:+"$inputs_digest"}) || return 1
        case "$work_identity" in
        fresh) clean=; return 0 ;;
        pre-extract) clean=clean; return 0 ;;
        same)
            # Dependency names alone cannot establish object compatibility.
            # Keep the stage and stop on changes or resolver errors.
            work_dependencies_current "$@"
            case $? in
            0)
                clean=
                inputs_record=same
                # Dependency names changed but their providers are compatible:
                # the objects stay and only the package is made again.
                [ "${compatible_provider_change:-no}" != yes ] || repackage_work=yes
                return 0 ;;
            1)
                echo "$3: dependency metadata changed; WRKDIR preserved: $1" >&2
                echo "$3: inspect the dependency change, then use scoped package/package-install or reconfigure recovery for compatible inputs; rebuild incompatible objects explicitly" >&2
                prepare_wrkdir_error=workdir-dependency-change
                return 1
                ;;
            *) prepare_wrkdir_error=workdir-dependency-check; return 1 ;;
            esac
            ;;
        incompatible) ;;
        *) return 1 ;;
        esac
    fi
    if retire "$1" "$2"; then
        [ -e "$1" ] || [ -L "$1" ] || clean=
    else
        # Make it removable for the clean step: Go module caches are read-only.
        case "$1" in /*) [ ! -d "$1" ] || chmod -R u+w "$1" ;; esac
    fi
}


# Evaluate current dependency selection independently of the phase-local
# USE_BUILTIN and buildlink values saved by a previous configure/package.
query_dependencies()
{
    qd_path=$1 qd_output=$2 qd_last=$3
    shift 3
    if [ "${provider_role:-target}" = target ] && [ -n "${shared_arg:-}" ]; then set -- "$@" "$shared_arg"; fi
    bmk -C "$PKGSRCDIR/$qd_path" "$@" _MAKEVARS_MK=defined "_DEPENDS_FILE=$qd_output.depends" \
        "_RDEPENDS_FILE=$qd_output.rdepends" "$qd_output.$qd_last" < /dev/null
}

# pkgsrc lists the dependencies of a WRKDIR (.depends) and resolves them to
# installed packages (.rdepends) once, and a kept WRKDIR keeps both. When a
# dependency was replaced since then (expat-2.10.0 by expat-2.10.0nb1), the
# checks after the install compare the objects with the old names and refuse
# the newer package as no runtime dependency. List and resolve them again
# with the same bmake arguments ($1 WRKDIR, $2 job, $3 PKGPATH, then the
# arguments). Return 0 when both lists are unchanged, 1 when they changed
# (caller preserves WRKDIR and stops for scoped recovery), and 2 when the
# resolver fails (caller keeps WRKDIR, reports the cause, and stops the job).
work_dependencies_current()
{
    wdc_work=$1 wdc_check=$run/$2.dependencies wdc_path=$3
    shift 3
    if [ -f "$wdc_work/.rdepends" ]; then
        wdc_files='depends rdepends'
    elif [ -f "$wdc_work/.depends" ]; then
        wdc_files=depends
    else
        return 0
    fi
    rm -f "$wdc_check.depends" "$wdc_check.rdepends" "$wdc_check.log"
    if ! query_dependencies "$wdc_path" "$wdc_check" "${wdc_files##* }" "$@" > "$wdc_check.log" 2>&1; then
        echo "$wdc_path: kept WRKDIR dependency check failed:" >&2
        cat "$wdc_check.log" >&2
        rm -f "$wdc_check.depends" "$wdc_check.rdepends" "$wdc_check.log"
        return 2
    fi
    wdc_status=0
    for wdc_file in $wdc_files; do
        cmp -s "$wdc_check.$wdc_file" "$wdc_work/.$wdc_file"
        wdc_cmp=$?
        case $wdc_cmp in
        0) ;;
        1)
            wdc_status=1
            # Worker stderr is retained in its log; keep the exact changed
            # edges there before removing the temporary dependency lists.
            if diff -u "$wdc_work/.$wdc_file" "$wdc_check.$wdc_file" >&2; then
                :
            else
                wdc_diff=$?
                if [ "$wdc_diff" -ne 1 ]; then
                    echo "$wdc_path: kept WRKDIR dependency check failed: diff status $wdc_diff" >&2
                    rm -f "$wdc_check.depends" "$wdc_check.rdepends" "$wdc_check.log"
                    return 2
                fi
            fi
            ;;
        *)
            echo "$wdc_path: kept WRKDIR dependency check failed: cmp status $wdc_cmp" >&2
            rm -f "$wdc_check.depends" "$wdc_check.rdepends" "$wdc_check.log"
            return 2
            ;;
        esac
    done
    compatible_provider_change=no
    if [ "$wdc_files" = 'depends rdepends' ] && [ -s "$wdc_work/.rdepends" ] &&
        [ "${require_provider_inputs:-no}" = yes ] && [ ! -f "$wdc_work/.cross-bulk-providers" ] &&
        [ "${stage_local:-no}" != yes ]; then
        echo "$wdc_path: kept stage has no evidence for its resolved provider files" >&2
        wdc_status=1
    fi
    if [ "$wdc_files" = 'depends rdepends' ] && [ -f "$wdc_work/.cross-bulk-providers" ] && [ "${stage_local:-no}" != yes ]; then
        wdc_now=$(provider_inputs "$wdc_check.rdepends") || return 2
        if [ "$wdc_now" != "$(cat "$wdc_work/.cross-bulk-providers")" ]; then
            wdc_status=1
        elif [ "$wdc_status" = 1 ]; then
            compatible_provider_change=yes
            wdc_status=0
        fi
    fi
    rm -f "$wdc_check.depends" "$wdc_check.rdepends" "$wdc_check.log"
    return "$wdc_status"
}
# Retire a successful workdir. If a rename to the same-filesystem trash is
# unavailable, use pkgsrc's scoped clean target. Cleanup trouble is
# diagnostic; it must not undo a completed installation.
clean_success()
{
    if retire "$wrkdir" "$job.$key.complete" &&
        [ ! -e "$wrkdir" ] && [ ! -L "$wrkdir" ]; then
        return 0
    fi
    if ! bmk -C "$PKGSRCDIR/$path" "$@" clean < /dev/null >> "$log" 2>&1; then
        echo "WARNING: $node built successfully but WRKDIR cleanup failed: $wrkdir" >&2
        echo "WARNING: $node built successfully but WRKDIR cleanup failed: $wrkdir" >> "$log"
    fi
    return 0
}

# The command prefix that runs a removal at the lowest CPU and I/O priority.
trash_lowprio()
{
    lowprio='nice -n 19'
    if [ -x /usr/sbin/taskpolicy ]; then
        lowprio="/usr/sbin/taskpolicy -b $lowprio"
    elif command -v ionice > /dev/null 2>&1; then
        lowprio="ionice -c 3 $lowprio"
    fi
}

# Remove each entry of the trash once, without following symbolic links.
# Only this directory's own entries are removed. With a process ($1), stop
# after the entry in progress when it is gone. trash_busy says whether there
# was an entry.
trash_pass()
{
    trash_busy=
    for entry in "$trash"/* "$trash"/.[!.]*; do
        [ -e "$entry" ] || [ -L "$entry" ] || continue
        case "${entry#"$trash"/}" in ''|*/*) continue ;; esac
        if [ -d "$entry" ] && [ ! -L "$entry" ]; then
            $lowprio chmod -R u+w "$entry" 2> /dev/null || :
            $lowprio rm -rf "$entry" 2> /dev/null || :
        else
            rm -f "$entry" 2> /dev/null || :
        fi
        trash_busy=1
        [ -z "${1:-}" ] || kill -0 "$1" 2> /dev/null || return 0
    done
}

# Remove the entries of the trash one at a time at the lowest priority
# until the build ($1) is gone.
deleter()
{
    set +e
    trash_lowprio
    while kill -0 "$1" 2> /dev/null; do
        trash_pass "$1"
        [ -n "$trash_busy" ] || sleep 2
    done
}

# Links. Every build make gets the selected SDK link launcher as
# EMBERBSD_DARWIN_LINKER_LAUNCHER and EMBERBSD_GCC16_LINKER_LAUNCHER, and as
# the CMake list EMBERBSD_DARWIN_CMAKE_LINKER_LAUNCHER, so native links of the
# recipes that honour them hold a host link slot (SDK docs/link-launcher.md).
# Target links take the same slots in the SDK compiler bindings.
link_launcher= link_list=
link_launcher_args()
{
    case "$host_python$sdk_source" in
        *[[:space:]]*) echo 'The SDK Python and source paths of the link launcher must not contain whitespace' >&2; exit 2 ;;
    esac
    link_launcher="$host_python -B -E -S $sdk_source/scripts/link-launcher.py --"
    link_list="$host_python;-B;-E;-S;$sdk_source/scripts/link-launcher.py;--"
}

# Build runs: see the DEPENDS_TARGET note above.
bmk()
{
    mk MAKE_JOBS="$make_jobs" NATIVE_PKG_ADD_CMD="$run/pkg_add" \
        EMBERBSD_DARWIN_LINKER_LAUNCHER="$link_launcher" \
        EMBERBSD_GCC16_LINKER_LAUNCHER="$link_launcher" \
        EMBERBSD_DARWIN_CMAKE_LINKER_LAUNCHER="$link_list" \
        DEPENDS_TARGET=emberbsd-refuse-unpreflighted-dependency "$@"
}

# Configure under the existing stage lock before package compilation, so
# byte-identical Autoconf outputs retain their original input timestamps.
stage_configure_preserve()
{
    scp_path=$1 scp_work=$2
    shift 2
    set -- --sdk-source "$sdk_source" --bmake "$BMAKE" --recipe "$PKGSRCDIR/$scp_path" \
        --expected-work "$scp_work" --make-arg "EMBERBSD_NATIVE_TOOLSET_VERIFIED=$native" \
        --make-arg "MAKE_JOBS=$make_jobs" --make-arg "NATIVE_PKG_ADD_CMD=$run/pkg_add" \
        --make-arg DEPENDS_TARGET=emberbsd-refuse-unpreflighted-dependency \
        ${cachearg:+--make-arg "PBULK_CACHE_DIRECTORY=$cachearg"} \
        --make-arg "EMBERBSD_DARWIN_LINKER_LAUNCHER=$link_launcher" \
        --make-arg "EMBERBSD_GCC16_LINKER_LAUNCHER=$link_launcher" \
        --make-arg "EMBERBSD_DARWIN_CMAKE_LINKER_LAUNCHER=$link_list" -- "$@"
    "$host_python" -B -E -S "$(dirname "$0")/stage-local-configure-preserve.py" "$@"
}

# Shared-pair target_install adds a stage-specific argument. Until that
# complete invocation can be replayed here, keep its ordinary configure path.
stage_configure_preserve_target()
{
    shared_pair_for_path "$1" || :
    if [ -n "$shared_pair" ] && [ "$(cat "$run/shared-$shared_pair/enabled" 2>/dev/null)" = yes ]; then
        if [ -e "$2/.emberbsd-configure-preserve.json" ] || [ -L "$2/.emberbsd-configure-preserve.json" ]; then
            echo 'Cannot change to a shared stage while configure recovery is pending' >&2
            return 1
        fi
        return 0
    fi
    if [ "$install" = package-install ]; then
        set -- "$@" PKGSRC_KEEP_BIN_PKGS=yes
    fi
    if [ "${stage_local:-no}" = yes ] || [ "${metadata_repackage:-no}" = yes ]; then
        set -- "$@" _EMBER_STAGE_LOCAL_PACKAGE_INSTALL=yes \
            "_EMBER_STAGE_LOCAL_PKGPATH=$1" "_EMBER_STAGE_LOCAL_WRKDIR=$2"
    fi
    stage_configure_preserve "$@"
}

# Record mtime and ctime together so a restored mtime cannot hide an edit.
file_sigs()
{
    sig_mode=$1
    shift
    if [ "$gnu_stat" = yes ]; then
        set -- stat -c '%d %i %s %.9Y:%.9Z %n' "$@"
    else
        set -- stat -f '%d %i %z %Fm:%Fc %N' "$@"
    fi
    if [ "$sig_mode" = batch ]; then set -- xargs -0 -r "$@"; fi
    "$@" 2> /dev/null
}

sigs()
{
    file_sigs argv "$@" || :
}

# The signatures of the makefiles $2 that a parse in package directory $1
# read, and of their directories.
makefile_sigs()
{
    mf_dir=$1 mf_files=$2
    (
        cd "$PKGSRCDIR/$mf_dir" || exit 1
        set -f
        set -- $(printf '%s\n' $mf_files | awk '{ print; d = $0
            if (d ~ /\/build-options\/(native|target)\/build-options\.[^\/]+$/) next
            if (!sub("/[^/]*$", "", d)) d = "."
            if (d == "") d = "/"
            print d }' | sort -u)
        sigs "$@"
    )
}

graph_entry()
{
    [ "$mode" = deps ] || return 0
    printf '%s\t%s\n' "$vdir" "$ventry" > "$state/$key.vars"
}

# The values of the variables $2 of package directory $1, one per line, as
# show-vars prints them; further arguments go to bmake. See STATE/vars above.
pkg_vars()
{
    vdir=$1 vnames=$2
    shift 2
    ventry=
    if [ -n "$vars_cache" ]; then
        vkey="$vdir $vnames $*"
        [ -z "$vars_context" ] || vkey="$vars_context|$vkey"
        ventry=$vars_cache/$(printf '%s\n' "$vkey" | cksum | tr ' ' _)
        if [ -f "$ventry" ] && [ -f "$ventry.sig" ] &&
            makefile_sigs "$vdir" "$(sed -n 1p "$ventry")" | cmp -s - "$ventry.sig"; then
            graph_entry
            sed 1d "$ventry"
            return 0
        fi
        : > "$ventry.start"
    fi
    if [ "$mode" = deps ]; then
        vout=$(mk -C "$PKGSRCDIR/$vdir" "$@" _MAKEVARS_MK=defined show-vars \
            _EMBER_OPTION_INPUTS='${MAKEVARS:MPKG_BUILD_OPTIONS.*:S/^PKG_BUILD_OPTIONS.//:O:u}' \
            VARNAMES="$vnames .MAKE.MAKEFILES _EMBER_OPTION_INPUTS .CURDIR" < /dev/null) || return 1
    else
        vout=$(bmk -C "$PKGSRCDIR/$vdir" "$@" show-vars \
            VARNAMES="$vnames .MAKE.MAKEFILES .CURDIR" < /dev/null) || return 1
    fi
    vn=$(set -f; set -- $vnames; echo $#)
    vlines=$((vn + 2))
    if [ "$mode" = deps ]; then vlines=$((vn + 3)); fi
    if [ "$(printf '%s\n' "$vout" | wc -l | tr -d ' ')" != "$vlines" ]; then
        # Not one line per variable: use it as it is, keep nothing.
        printf '%s\n' "$vout"
        return 0
    fi
    printf '%s\n' "$vout" | sed -n "1,${vn}p"
    vfiles=$(printf '%s\n' "$vout" | sed -n "$((vn + 1))p")
    [ -n "$ventry" ] && [ -n "$vfiles" ] || return 0
    vfiles_sig=$vfiles
    if [ "$mode" = deps ]; then
        # Include observed options even if this parse first generated them.
        voptions=$(printf '%s\n' "$vout" | sed -n "$((vn + 2))p")
        for vbase in $voptions; do
            case "$vbase" in *[!A-Za-z0-9._+-]*) return 0 ;; esac
            [ -f "$cachearg/build-options.$vbase" ] || return 0
            vfiles_sig="$vfiles_sig $cachearg/build-options.$vbase"
        done
    fi
    # A makefile changed during the parse may not be what it read.
    (
        cd "$PKGSRCDIR/$vdir" || exit 1
        set -f
        [ -z "$(find $vfiles_sig -prune ! -path "$cache/*" -newer "$ventry.start" 2> /dev/null)" ]
    ) || return 0
    makefile_sigs "$vdir" "$vfiles_sig" > "$ventry.sig.tmp" &&
        { printf '%s\n' "$vfiles_sig"; printf '%s\n' "$vout" | sed -n "1,${vn}p"; } > "$ventry.tmp" &&
        mv "$ventry.sig.tmp" "$ventry.sig" && mv "$ventry.tmp" "$ventry" &&
        graph_entry || :
}

result()
{
    printf '%s\n' "$2" > "$run/$1.tmp" &&
        mv "$run/$1.tmp" "$run/$1.result" || return 1
    reported=1
}

package_failure()
{
    if [ -s "$run/$1.pkg-add.busy" ]; then
        echo "$(date '+%Y-%m-%d %H:%M:%S') deferred $2: package database busy" >> "$state/progress"
        result "$1" "deferred $2"
    else
        echo "$(date '+%Y-%m-%d %H:%M:%S') FAILED $2" >> "$state/progress"
        result "$1" "failed $2 $3"
    fi
}

# A native node is built and installed into the native host prefix as
# pkgsrc's depends step would do it. Its binary package goes to
# PACKAGES-native/All, not to PACKAGES/All, where the target package of
# the same PKGNAME is and where STATE/done has its record. One that a
# target package needs gets the target settings (CROSSTARGETSETTINGS)
# that pkgsrc passes to such a tool. It is done when the native prefix has
# a matching package at its version or newer accepted by all consumers. An older one is
# replaced (pkgsrc replace, pkg_add -U), which keeps the packages that
# depend on it registered. The replace runs alone (see exclusive).
stage_verify_locked()
{
    [ "$stage_supervised" = yes ] && [ -n "${CROSS_BULK_STAGE_MANIFEST:-}" ] &&
        [ -f "$CROSS_BULK_STAGE_MANIFEST" ] || return 1
    while IFS= read -r stage_locked_work; do
        [ "$stage_locked_work" = "$1" ] && return 0
    done < "$CROSS_BULK_STAGE_MANIFEST"
    return 1
}

binary_projected()
{
    case " $projected_binary_nodes " in *" $1 "*) return 0 ;; *) return 1 ;; esac
}

# A signed target archive removes only native build-tool edges after its
# exact package name is installed and its work directory is stage-locked.
# Keep target edges and every native node used by a source-built consumer.
project_binary_graph()
{
    build_order=$state/order
    build_edges=$state/edges
    projected_binary_nodes=
    [ -n "$binary_selection_file" ] && [ -r "$binary_selection_file" ] || return 0
    [ -n "$stage_lock_data" ] && [ -r "$stage_lock_data" ] || return 0
    binary_roots=$state/roots
    if [ ! -r "$binary_roots" ]; then
        [ "$list" != "$state/order" ] || [ "$bulk_command" = selected-build ] || return 0
        [ -r "$list" ] || return 0
        binary_roots=$list
    fi

    binary_helper=$(cd "$(dirname "$0")" && pwd -P)/cross-bulk-binary-graph.py
    set -f
    if ! $target_pkg_info -e '*' > "$run/target-installed" 2>> "$state/logs/binary-projection.log"; then
        set +f
        echo 'Binary graph projection skipped: target package inventory failed' >> "$state/logs/binary-projection.log"
        return 0
    fi
    set +f
    if ! "$host_python" -B -E -S "$binary_helper" prepare \
        --selection "$binary_selection_file" --packages "$state/packages" \
        --installed "$run/target-installed" --locks "$stage_lock_data" \
        --output "$run/binary-candidates.tsv" >> "$state/logs/binary-projection.log" 2>&1; then
        echo 'Binary graph projection skipped: package selection could not be verified' >> "$state/logs/binary-projection.log"
        return 0
    fi
    [ "$stage_supervised" = yes ] || return 0
    # An SDK wave keeps edges to consumers outside its order. Keep that
    # context when no installed target can remove a build dependency.
    [ -s "$run/binary-candidates.tsv" ] || return 0
    if ! "$host_python" -B -E -S "$binary_helper" project \
        --roots "$binary_roots" --order "$state/order" --edges "$state/edges" \
        --target-build-edges "$state/target-build-edges" \
        --candidates "$run/binary-candidates.tsv" --manifest "$CROSS_BULK_STAGE_MANIFEST" \
        --output-order "$run/order" \
        --output-edges "$run/edges" --projected "$run/projected-binaries" \
        >> "$state/logs/binary-projection.log" 2>&1; then
        echo 'Binary graph projection failed; no packages will start' >&2
        return 1
    fi
    build_order=$run/order
    build_edges=$run/edges
    while IFS= read -r binary_node; do
        [ -n "$binary_node" ] && projected_binary_nodes="$projected_binary_nodes $binary_node"
    done < "$run/projected-binaries"
}

# The adapter selects commands in these directories. A missing manifest
# cannot rule out a command. Do not scan the rest of the package database.
native_package_has_commands()
{
    [ -n "$native_db" ] && [ -r "$native_db/$1/+CONTENTS" ] || return 0
    grep -Eq '^(gnu/|qt6/)?bin/' "$native_db/$1/+CONTENTS" || [ "$?" -ne 1 ]
}

refresh_installed_native_tools()
{
    set -- "$BMAKE"
    if [ -n "$native_db" ]; then
        selected_bmake=$(command -v "$BMAKE") || return 1
        case "$selected_bmake" in /*) ;; *) selected_bmake="$PWD/$selected_bmake" ;; esac
        set -- "$host_python" -B -E -S "$sdk_source/scripts/prefix-lock.py" read \
            --database "$native_db" -- "$selected_bmake"
    fi
    verified=$(refresh_native_tools "$@") && [ "$verified" = "$native" ]
}

build_native()
{
    unset CROSS_BULK_PKG_ADD_JOB
    vars_context=${build_vars_context:+$build_vars_context|native}
    provider_role=native
    nnode=$1 key=$2 path=${1%@native}
    set -f
    set -- USE_CROSS_COMPILE=no PACKAGES="$native_packages"
    ! grep -qFx "$nnode" "$run/crossfed" || set -- "$@" $target_settings
    set +f
    varnames='PKGNAME WRKDIR PKG_SKIP_REASON PKGBASE PKGVERSION_NOREV PKGFILE WRKOBJDIR'
    vars=$(pkg_vars "$path" "$varnames" "$@") ||
        { result "$key" "failed $nnode vars"; return 0; }
    export CROSS_BULK_PKG_ADD_JOB="$key"
    name=$(printf '%s\n' "$vars" | sed -n 1p)
    wrkdir=$(printf '%s\n' "$vars" | sed -n 2p)
    stage_verify_locked "$wrkdir" || { result "$key" "failed $nnode stage-lock-mismatch"; return 0; }
    skip=$(printf '%s\n' "$vars" | sed -n 3p)
    base=$(printf '%s\n' "$vars" | sed -n 4p)
    version=$(printf '%s\n' "$vars" | sed -n 5p)
    log=$state/logs/$key.log
    if [ -n "$skip" ]; then
        result "$key" "skipped $nnode $skip"
        return 0
    fi
    stage_local_metadata_changed=no
    repackage_work=no
    inputs_record=same
    inputs_digest=
    if [ "${stage_local:-no}" = yes ]; then
        : > "$log"
        stage_local_identity=$(stage_local_preflight "$wrkdir" "$base" "$version" "$name" "$log") || {
            result "$key" "failed $nnode incompatible-stage"
            return 0
        }
        [ "$stage_local_identity" != revision ] || stage_local_metadata_changed=yes
        bi_role=native
        build_inputs "$path" "$@"
        bi_role=target
        set -- "$@" _EMBER_STAGE_LOCAL_PACKAGE_INSTALL=yes \
            "_EMBER_STAGE_LOCAL_PKGPATH=$path" \
            "_EMBER_STAGE_LOCAL_WRKDIR=$wrkdir"
        if work_dependencies_current "$wrkdir" "$job.$key" "$path" "$@" >> "$log" 2>&1; then
            :
        else
            case $? in
            1) stage_local_metadata_changed=yes ;;
            *) result "$key" "failed $nnode workdir-dependency-check"; return 0 ;;
            esac
        fi
    fi
    if [ "${stage_local:-no}" != yes ]; then
        if native_current "$base" "$name" "$nnode"; then
            result "$key" "done $nnode"
            return 0
        else
            case $? in 1) ;; *) result "$key" "failed $nnode native-pkgdb"; return 0 ;; esac
        fi
    fi
    install=install why=build old_commands=no
    set -f
    if [ -n "$base" ] && previous=$($native_pkg_info -e "$base" 2>/dev/null); then
        install=replace
        if native_package_has_commands "$previous"; then old_commands=yes; fi
    fi
    set +f
    if [ "${package_only:-no}" != yes ] && [ -f "$state/native-requirements" ] &&
        { [ "${stage_local:-no}" != yes ] || ! $native_pkg_info -e "$name" > /dev/null; }; then
        if ! native_recipe_satisfies_consumers "$@" >> "$log" 2>&1; then
            result "$key" "failed $nnode native-requirement"
            return 0
        fi
    fi
    echo "$(date '+%Y-%m-%d %H:%M:%S') start $nnode $name" >> "$state/progress"
    if [ "${stage_local:-no}" != yes ]; then
        bi_role=native
        build_inputs "$path" "$@"
        bi_role=target
        prepare_wrkdir "$wrkdir" "$job.$key" "$path" "$@" || { result "$key" "failed $nnode ${prepare_wrkdir_error:-incompatible-workdir}"; return 0; }
    fi
    [ "${stage_local:-no}" = yes ] || : > "$log"
    if [ "$repackage_work" = yes ]; then
        # The same stage-local metadata path as an explicit package-install.
        echo "$nnode: resolved providers changed compatibly; repackaging $name from the kept WRKDIR without compiling" >> "$log"
        set -- "$@" _EMBER_STAGE_LOCAL_PACKAGE_INSTALL=yes \
            "_EMBER_STAGE_LOCAL_PKGPATH=$path" \
            "_EMBER_STAGE_LOCAL_WRKDIR=$wrkdir"
        stage_local_metadata_changed=yes
    fi
    if { [ "${stage_local:-no}" = yes ] || [ -z "$clean" ] || bmk -C "$PKGSRCDIR/$path" "$@" clean < /dev/null >> "$log" 2>&1; } &&
        { [ "${stage_local_metadata_changed:-no}" != yes ] || bmk -C "$PKGSRCDIR/$path" "$@" depends-clean _package-clean < /dev/null >> "$log" 2>&1; } &&
        stage_configure_preserve "$path" "$wrkdir" "$@" _AUTOMATIC=yes >> "$log" 2>&1 &&
        record_build_inputs "$wrkdir" &&
        if [ "${package_only:-no}" = yes ]; then
            bmk -C "$PKGSRCDIR/$path" "$@" _AUTOMATIC=yes package < /dev/null >> "$log" 2>&1
        elif [ "$install" = replace ]; then
            bmk -C "$PKGSRCDIR/$path" "$@" _AUTOMATIC=yes package < /dev/null >> "$log" 2>&1 &&
                { why=replace; if [ "${stage_local:-no}" = yes ]; then
                    native_replace "$@" < /dev/null >> "$log" 2>&1
                else
                    exclusive "$key" native_replace "$@" < /dev/null >> "$log" 2>&1
                fi; }
        else
            bmk -C "$PKGSRCDIR/$path" "$@" _AUTOMATIC=yes install < /dev/null >> "$log" 2>&1
        fi; then
        if [ "${package_only:-no}" != yes ] &&
            { [ "$old_commands" = yes ] || native_package_has_commands "$name"; }; then
            refresh_installed_native_tools >> "$log" 2>&1 || {
                result "$key" "failed $nnode native-tools-refresh"
                return 0
            }
        fi
        [ "${stage_local:-no}" = yes ] || finish_build_inputs "$wrkdir"
        [ "${stage_local:-no}" = yes ] || clean_success "$@"
        echo "$(date '+%Y-%m-%d %H:%M:%S') done $nnode" >> "$state/progress"
        result "$key" "built $nnode $name native"
        return 0
    fi
    package_failure "$key" "$nnode" "$why"
}

native_recipe_satisfies_consumers()
(
    set -f
    patterns=$(awk -v node="$nnode" '$1 == node {print $2}' "$state/native-requirements") || return 1
    [ -n "$patterns" ] || return 0
    admin=$(mk -C "$PKGSRCDIR/$path" "$@" show-var VARNAME=PKG_ADMIN) || return 1
    [ -n "$admin" ] || { echo 'The native PKG_ADMIN is empty' >&2; return 1; }
    for pattern in $patterns; do
        $admin pmatch "$pattern" "$name" || {
            echo "Native recipe $name cannot satisfy $pattern required by the selected graph" >&2
            return 1
        }
    done
)

# Called after the worker receives its exclusive gate, or from a stage-local
# replacement that already owns the prefix context.
native_replace()
(
    set -f
    if current=$(native_current_query "$base" "$name" $native_pkg_info); then
        case "$current" in
            ''|*[[:space:]]*) echo "Cannot identify a single installed native $base to replace" >&2; return 1 ;;
            "$name") ;;
            *)
                # This is an actual downgrade. Require graph evidence and
                # keep pkg_add's checks of consumers outside that graph.
                [ -f "$state/native-requirements" ] || {
                    echo "Run order to establish the native requirements before replacing $current with $name" >&2
                    return 1
                }
                set -- "$@" "NATIVE_PKG_ADD_CMD=$run/pkg_add --check-depending"
                ;;
        esac
    else
        # The candidate pattern does not match an older installed version.
        [ "$?" = 1 ] || return 1
        current=$($native_pkg_info -e "$base") || {
            echo "Cannot identify the installed native $base to replace" >&2
            return 1
        }
        case "$current" in
            ''|*[[:space:]]*) echo "Cannot identify a single installed native $base to replace" >&2; return 1 ;;
        esac
    fi
    native_replace_keeps_libraries "$current" "$native_packages/All/$name" || return 1
    bmk -C "$PKGSRCDIR/$path" "$@" _AUTOMATIC=yes replace
)

# Whether replacing the installed native package $1 with the binary package
# $2 is the replacement package archive stem under PACKAGES-native/All.
# The caller holds the native prefix exclusive through this check and the
# package replacement, so no new consumer can appear between the two.
native_replace_keeps_libraries()
{
    nr_old_pkg=$1 nr_archive=$2
    nr_file=$(set +f; for nr_f in "$nr_archive".t*; do
        [ -f "$nr_f" ] && { printf '%s\n' "$nr_f"; break; }
    done)
    nr_old=$($native_pkg_info -q -Q PROVIDES "$nr_old_pkg" 2> /dev/null) || {
        echo "Cannot read PROVIDES for installed native package $nr_old_pkg"
        return 1
    }
    [ -n "$nr_old" ] || return 0
    [ -n "$nr_file" ] || { echo "Cannot find replacement native package archive for $nr_old_pkg"; return 1; }
    nr_new=$($native_pkg_info -q -Q PROVIDES "$nr_file" 2> /dev/null) || {
        echo "Cannot read PROVIDES for replacement native package $nr_file"
        return 1
    }
    nr_gone=$(printf '%s\n' "$nr_old" | NR_NEW="$nr_new" awk '
        BEGIN { n = split(ENVIRON["NR_NEW"], w, "\n"); for (i = 1; i <= n; i++) have[w[i]] = 1 }
        $0 != "" && !($0 in have)')
    [ -n "$nr_gone" ] || return 0
    nr_deps=$($native_pkg_info -q -R "$nr_old_pkg" 2> /dev/null) || {
        echo "Cannot read reverse dependencies for installed native package $nr_old_pkg"
        return 1
    }
    nr_deps=$(printf '%s\n' "$nr_deps" | awk 'NF')
    [ -n "$nr_deps" ] || return 0
    nr_prefix=${native#*'|'}
    nr_prefix=${nr_prefix%%'|'*}
    case "$nr_prefix" in /*) ;; *) echo 'Cannot read the selected native prefix'; return 1 ;; esac
    nr_check="$(dirname "$0")/cross-bulk-native-replace-check.py"
    [ -n "${host_python:-}" ] && [ -n "${sdk_source:-}" ] || {
        echo 'Cannot inspect native consumers without the selected SDK Python and source'
        return 1
    }
    nr_db=$(k_database "$native_pkg_info") || {
        echo 'Cannot read the selected native package database path'
        return 1
    }
    [ -n "$nr_db" ] || { echo 'Cannot read the selected native package database path'; return 1; }
    nr_proof=0
    "$host_python" -B -E -S "$nr_check" --sdk-source "$sdk_source" \
        --host-prefix "$nr_prefix" --prefix "$nr_prefix" --pkgdb "$nr_db" \
        --old-package "$nr_old_pkg" --new-package "$name" --archive "$nr_file" || nr_proof=$?
    if [ "$nr_proof" = 0 ]; then
        echo "Allowing replacement of $nr_old_pkg: SDK ABI and consumer checks passed"
        return 0
    fi
    echo "Refusing to replace $nr_old_pkg in the native prefix during a pass: ${nr_file:-$nr_archive} removes providers used by registered consumers"
    printf '    %s\n' $nr_gone
    echo "and these installed packages depend on $nr_old_pkg, but their images could not be proven independent of removed libraries:"
    for nr_d in $nr_deps; do
        nr_req=$($native_pkg_info -q -Q REQUIRES "$nr_d" 2> /dev/null | NR_GONE="$nr_gone" awk '
            BEGIN { n = split(ENVIRON["NR_GONE"], w, "\n"); for (i = 1; i <= n; i++) gone[w[i]] = 1 }
            $0 in gone' | tr '\n' ' ')
        echo "    $nr_d${nr_req:+ (loads $nr_req)}"
    done
    echo "Install the package and rebuild these between passes."
    return 1
}

# pkgsrc replace (pkg_add -U) deletes the files of the installed package
# before it adds those of the new one. A build that runs at that time in
# the same prefix or sysroot misses them: a tool linked with libffi from
# the native prefix fails with "Library not loaded" while libffi@native is
# replaced. Park until the scheduler drains readers of the affected
# installation. An ordinary native worker never reads the target sysroot.
exclusive()
{
    xkey=$1
    shift
    : > "$run/$xkey.replace"
    until [ -f "$run/$xkey.replacing" ]; do
        # A worker subshell keeps the scheduler's PID in $$.
        if ! kill -0 "$$" 2>/dev/null; then
            echo "Package scheduler exited before it approved replacement: $xkey" >&2
            return 1
        fi
        sleep 0.05
    done
    xrc=0
    "$@" || xrc=$?
    rm -f "$run/$xkey.replacing"
    return "$xrc"
}

# Run one target install through bmake. Preserve the binary package in the
# shared repository while cross-bulk installs it into the target sysroot.
target_install_bmake()
{
    tib_target=$1
    shift
    if [ "$tib_target" = package-install ]; then
        bmk "$@" PKGSRC_KEEP_BIN_PKGS=yes "$tib_target" < /dev/null
    else
        bmk "$@" "$tib_target" < /dev/null
    fi
}

# The recipe selects shared devel packaging by this argument. Query exactly
# that role as well. A verified archive can be checked after the stage was
# cleaned; materializing a package still requires a ready, physical stage.
target_stage_context()
{
    shared_arg= shared_provider=
    shared_pair_for_path "$1"
    [ -n "$shared_pair" ] || return 0
    if [ "$1" = "$shared_consumer" ]; then shared_provider=standalone; fi
    sc_dir=$run/shared-$shared_pair
    [ "$(cat "$sc_dir/enabled" 2>/dev/null)" = yes ] || return 0
    sc_stage=$(cat "$sc_dir/stage") || return 1
    if [ "$1" = "$shared_consumer" ]; then
        sc_key=$(echo "$shared_producer" | tr / _)
        case "$2" in
            stored-stage) [ -s "$run/$sc_key.verified-source" ] || return 0 ;;
            install) [ -f "$sc_dir/producer-ready" ] && [ -d "$sc_stage" ] || return 0 ;;
            standalone) return 0 ;;
        esac
        shared_provider=$sc_key
    fi
    sc_variable=$(cat "$sc_dir/variable") || return 1
    shared_arg=$sc_variable=$sc_stage
}

# Run the install targets $2... of target package $1, one bmake run each.
target_install()
{
    tpath=$1
    shift
    target_stage_context "$tpath" install || return 1
    for target do
        if [ -n "$shared_arg" ]; then
            if [ "${stage_local:-no}" = yes ] || [ "${metadata_repackage:-no}" = yes ]; then
                target_install_bmake "$target" -C "$PKGSRCDIR/$tpath" "$shared_arg" \
                    _EMBER_STAGE_LOCAL_PACKAGE_INSTALL=yes \
                    "_EMBER_STAGE_LOCAL_PKGPATH=$tpath" \
                    "_EMBER_STAGE_LOCAL_WRKDIR=$wrkdir" || return 1
            else
                target_install_bmake "$target" -C "$PKGSRCDIR/$tpath" "$shared_arg" || return 1
            fi
        else
            if [ "${stage_local:-no}" = yes ] || [ "${metadata_repackage:-no}" = yes ]; then
                target_install_bmake "$target" -C "$PKGSRCDIR/$tpath" \
                    _EMBER_STAGE_LOCAL_PACKAGE_INSTALL=yes \
                    "_EMBER_STAGE_LOCAL_PKGPATH=$tpath" \
                    "_EMBER_STAGE_LOCAL_WRKDIR=$wrkdir" || return 1
            else
                target_install_bmake "$target" -C "$PKGSRCDIR/$tpath" || return 1
            fi
        fi
    done
}

stage_local_preflight()
{
    sl_work=$1 sl_base=$2 sl_version=$3 sl_name=$4 sl_log=$5
    [ -n "$host_python" ] && [ -x "$host_python" ] || {
        echo 'Stage-local recovery requires the selected SDK Python' >> "$sl_log"
        return 1
    }
    "$host_python" -B -E -S "$PKGSRCDIR/mk/package/repackage-metadata-check.py" \
        --stage-local "$sl_work" "$sl_base" "$sl_version" "$sl_name" 2>> "$sl_log"
}

# A split package pair can share one compiled payload when the run contains
# both roles and their expanded source, toolchain and build inputs agree.
# Pair-specific data is kept here; staging and lifecycle are shared below.
shared_pair_for_path()
{
    case "$1" in
        lang/llvm|lang/llvm-devel) shared_pair=llvm ;;
        x11/qt6-qtbase|x11/qt6-qtbase-devel) shared_pair=qtbase ;;
        textproc/icu|textproc/icu-devel) shared_pair=icu ;;
        *) shared_pair= ;;
    esac
    [ -z "$shared_pair" ] || shared_pair_config "$shared_pair"
}

shared_pair_config()
{
    pair_key=$1
    shared_pair=$pair_key
    shared_producer=
    shared_consumer=
    shared_variable=
    shared_stage_name=
    shared_fields=
    case "$pair_key" in
        llvm)
            shared_producer=lang/llvm
            shared_consumer=lang/llvm-devel
            shared_variable=EMBERBSD_LLVM_SHARED_STAGE
            shared_stage_name=.llvm-shared-full-stage
            shared_fields='LLVM_VERSION WRKSRC DISTNAME PATCHDIR DISTINFO_FILE PKG_OPTIONS USE_CROSS_COMPILE OPSYS OS_VERSION MACHINE_ARCH MACHINE_GNU_PLATFORM EMBERBSD_CROSS_COMPILER_FAMILY PKGSRC_COMPILER CMAKE CFLAGS CXXFLAGS CPPFLAGS LDFLAGS CMAKE_CONFIGURE_ARGS CONFIGURE_ENV CC CXX CPP AR AS LD RANLIB STRIP CWRAPPERS_APPEND.cc CWRAPPERS_APPEND.cxx _CMAKE_BUILD_SYSTEM INSTALL_TARGET CMAKE_INSTALL_ARGS LLVM_TARGETS_TO_BUILD LLVM_EXPERIMENTAL_TARGETS_TO_BUILD CROSS_DESTDIR TOOLDIR TOOL_PYTHONBIN EMBERBSD_LLVM_NATIVE_TOOLS MAKE_ENV CMAKE_BUILD_ARGS _CMAKE_BUILD_TOOL CMAKE_GENERATOR CMAKE_BUILD_DIR BUILD_TARGET BUILD_DIRS CONFIGURE_DIR SETENV RUN INSTALL_ENV INSTALL_DIRS PREFIX' ;;
        icu)
            shared_producer=textproc/icu
            shared_consumer=textproc/icu-devel
            shared_variable=EMBERBSD_ICU_SHARED_STAGE
            shared_stage_name=.icu-shared-full-stage
            shared_fields='DISTNAME PKGVERSION_NOREV WRKSRC PATCHDIR DISTINFO_FILE FILESDIR PKG_OPTIONS USE_CROSS_COMPILE OPSYS OS_VERSION MACHINE_ARCH MACHINE_GNU_PLATFORM ABI EMBERBSD_HOST_PREFIX EMBERBSD_NATIVE_TOOLSET_MAKECONF EMBERBSD_CROSS_COMPILER_FAMILY PKGSRC_COMPILER CFLAGS CXXFLAGS CPPFLAGS LDFLAGS CONFIGURE_ARGS CONFIGURE_ENV CC CXX CPP AR AS LD RANLIB STRIP CWRAPPERS_APPEND.cc CWRAPPERS_APPEND.cxx ICU_CROSS_DIR ICU_STAGED_HOST_PREFIX CROSS_DESTDIR TOOLDIR TOOL_PYTHONBIN EMBERBSD_CROSS_BUILD_PYTHON MAKE_ENV MAKE_FLAGS BUILD_TARGET BUILD_DIRS CONFIGURE_DIR SETENV RUN INSTALL_ENV INSTALL_DIRS PREFIX' ;;
        qtbase)
            shared_producer=x11/qt6-qtbase
            shared_consumer=x11/qt6-qtbase-devel
            shared_variable=EMBERBSD_QTBASE_SHARED_STAGE
            shared_stage_name=.qtbase-shared-full-stage
            shared_fields='QTVERSION WRKSRC DISTNAME PATCHDIR DISTINFO_FILE FILESDIR PKG_OPTIONS USE_CROSS_COMPILE OPSYS OS_VERSION MACHINE_ARCH MACHINE_GNU_PLATFORM EMBERBSD_CROSS_COMPILER_FAMILY PKGSRC_COMPILER CMAKE CFLAGS CXXFLAGS CPPFLAGS LDFLAGS CMAKE_CONFIGURE_ARGS CONFIGURE_ARGS CONFIGURE_ENV CC CXX CPP AR AS LD RANLIB STRIP CWRAPPERS_APPEND.cc CWRAPPERS_APPEND.cxx _CMAKE_BUILD_SYSTEM INSTALL_TARGET CMAKE_INSTALL_ARGS CROSS_DESTDIR TOOLDIR TOOL_PYTHONBIN EMBERBSD_NATIVE_TOOLSET_MAKECONF EMBERBSD_WAYLAND_SCANNER MAKE_ENV CMAKE_BUILD_ARGS _CMAKE_BUILD_TOOL CMAKE_GENERATOR CMAKE_BUILD_DIR BUILD_TARGET BUILD_DIRS CONFIGURE_DIR SETENV RUN INSTALL_ENV INSTALL_DIRS PREFIX QTPREFIX' ;;
    esac
}

shared_pair_configure_one()
{
    shared_pair_config "$1"
    shared_dir=$run/shared-$shared_pair
    mkdir -p "$shared_dir"
    printf '%s\n' no > "$shared_dir/enabled"
    printf '%s\n' "$shared_variable" > "$shared_dir/variable"
    grep -qFx "$shared_producer" "$state/order" && grep -qFx "$shared_consumer" "$state/order" || return 0
    shared_runtime_wrkdir=$(pkg_vars "$shared_producer" WRKDIR _MAKEVARS_MK=defined) || {
        echo "$shared_pair producer inputs could not be queried; using ordinary package builds" >&2
        return 0
    }
    case "$shared_runtime_wrkdir" in /*) ;; *)
        echo "$shared_pair producer WRKDIR is not absolute; using ordinary package builds" >&2
        return 0 ;;
    esac
    shared_runtime_values=$(pkg_vars "$shared_producer" "$shared_fields" "WRKDIR=$shared_runtime_wrkdir" _MAKEVARS_MK=defined) || {
        echo "$shared_pair producer compile inputs could not be queried; using ordinary package builds" >&2
        return 0
    }
    shared_devel_values=$(pkg_vars "$shared_consumer" "$shared_fields" "WRKDIR=$shared_runtime_wrkdir" _MAKEVARS_MK=defined) || {
        echo "$shared_pair consumer compile inputs could not be queried; using ordinary package builds" >&2
        return 0
    }
    set -f
    set -- $shared_fields
    shared_expected=$#
    set +f
    if [ "$(printf '%s\n' "$shared_runtime_values" | wc -l | tr -d ' ')" != "$shared_expected" ] ||
        [ "$(printf '%s\n' "$shared_devel_values" | wc -l | tr -d ' ')" != "$shared_expected" ]; then
        echo "$shared_pair compile inputs are incomplete; using ordinary package builds" >&2
        return 0
    fi
    [ "$shared_runtime_values" = "$shared_devel_values" ] || {
        echo "$shared_pair producer and consumer compile inputs differ; using ordinary package builds" >&2
        return 0
    }
    shared_stage=$shared_runtime_wrkdir/$shared_stage_name
    printf '%s\n' "$shared_stage" > "$shared_dir/stage"
    printf '%s\n' "$shared_runtime_wrkdir" > "$shared_dir/wrkdir"
    printf '%s\n' "$shared_producer" > "$shared_dir/producer"
    printf '%s\n' "$shared_consumer" > "$shared_dir/consumer"
    printf '%s\n' yes > "$shared_dir/enabled"
    echo "$shared_pair producer and consumer compile inputs match; enabling same-run stage handoff"
}

shared_pairs_configure()
{
    [ "${CROSS_BULK_SHARED_BUILD:-yes}" = yes ] || return 0
    shared_pair_configure_one llvm
    shared_pair_configure_one qtbase
    shared_pair_configure_one icu
}

# A single-package invocation can also restore the producer or package its
# consumer. Lock that possible pair before evaluating the shared-stage inputs;
# a disabled/incompatible pair may use only the requested stage afterwards.
package_stage_nodes()
(
    printf '%s\n' "$requested"
    case "$mode:$role:${CROSS_BULK_SHARED_BUILD:-yes}" in
        package:target:yes|package-install:target:yes) ;;
        *) return 0 ;;
    esac
    shared_pair_for_path "$path"
    [ -n "$shared_pair" ] || return 0
    grep -qFx "$shared_producer" "$state/order" &&
        grep -qFx "$shared_consumer" "$state/order" || return 0
    if [ "$path" = "$shared_producer" ]; then
        printf '%s\n' "$shared_consumer"
    else
        printf '%s\n' "$shared_producer"
    fi
)

shared_pair_ready()
{
    shared_pair_for_path "$1"
    [ -n "$shared_pair" ] && [ "$(cat "$run/shared-$shared_pair/enabled" 2>/dev/null)" = yes ] &&
        [ -f "$run/shared-$shared_pair/producer-ready" ] &&
        [ -d "$(cat "$run/shared-$shared_pair/stage")" ]
}

shared_pair_producer_succeeded()
{
    shared_pair_for_path "$1"
    [ -n "$shared_pair" ] && [ "$1" = "$shared_producer" ] || return 0
    shared_dir=$run/shared-$shared_pair
    [ "$(cat "$shared_dir/enabled" 2>/dev/null)" = yes ] || return 0
    shared_stage=$(cat "$shared_dir/stage")
    if [ -d "$shared_stage" ]; then
        : > "$shared_dir/producer-ready.tmp"
        mv "$shared_dir/producer-ready.tmp" "$shared_dir/producer-ready"
        echo "$shared_pair complete stage retained at $shared_stage"
    else
        echo "$shared_pair producer completed without a complete stage; consumer will build normally"
    fi
}

# A ready binary has no local source proof. Snapshot only source producers
# that may supply a devel package in this run.
remember_source_producer()
{
    shared_pair_for_path "$path"
    [ -n "$shared_pair" ] && [ "$path" = "$shared_producer" ] &&
        [ "$(cat "$run/shared-$shared_pair/enabled" 2>/dev/null)" = yes ] || return 0
    cp "$state/source-inputs/$key" "$run/$key.verified-source"
}

# Restore a completed producer's full stage without rebuilding or reinstalling
# its package. All temporary producer variables stay inside this subshell.
shared_pair_restore_producer()
(
    shared_pair_for_path "$1"
    [ -n "$shared_pair" ] && [ "$1" = "$shared_consumer" ] || return 0
    shared_dir=$run/shared-$shared_pair
    [ "$(cat "$shared_dir/enabled" 2>/dev/null)" = yes ] || return 0
    [ ! -f "$shared_dir/producer-ready" ] || return 0
    shared_stage=$(cat "$shared_dir/stage") || return 1
    producer_vars=$(pkg_vars "$shared_producer" 'PKGNAME WRKDIR PKGBASE PKGVERSION_NOREV') || return 0
    producer_name=$(printf '%s\n' "$producer_vars" | sed -n 1p)
    producer_work=$(printf '%s\n' "$producer_vars" | sed -n 2p)
    producer_base=$(printf '%s\n' "$producer_vars" | sed -n 3p)
    producer_version=$(printf '%s\n' "$producer_vars" | sed -n 4p)
    [ "$producer_work" = "$(cat "$shared_dir/wrkdir")" ] || return 0
    [ -f "$packages/$producer_name.tgz" ] || return 0
    producer_key=$(echo "$shared_producer" | tr / _)
    cmp -s "$run/$producer_key.verified-source" "$state/source-inputs/$producer_key" || return 0
    read -r _ _ _ producer_providers < "$state/source-inputs/$producer_key" || return 0
    [ -n "$producer_providers" ] && [ "$producer_providers" = "$(cat "$producer_work/.cross-bulk-providers" 2>/dev/null)" ] || return 0
    wrkdir=$producer_work
    build_inputs "$shared_producer"
    [ -n "$inputs_digest" ] && [ "$(cat "$wrkdir/.cross-bulk-inputs" 2>/dev/null)" = "cross-bulk-inputs-v1 $inputs_digest" ] || return 0
    producer_build=$producer_work/.build_done
    [ ! -L "$producer_build" ] && [ -f "$producer_build" ] || return 0
    [ "$(cat "$producer_build")" = "$producer_name" ] || return 0
    stage_local_preflight "$producer_work" "$producer_base" "$producer_version" "$producer_name" "$log" >/dev/null || return 0
    stage_verify_locked "$producer_work" || {
        echo "Producer stage is not locked: $producer_work" >> "$log"
        return 1
    }
    stage_local=yes
    wrkdir=$producer_work
    shared_pair_reset_stage "$shared_producer" >> "$log" 2>&1 || return 1
    target_install "$shared_producer" stage-install >> "$log" 2>&1 || return 1
    shared_pair_producer_succeeded "$shared_producer" >> "$log" 2>&1
    shared_pair_ready "$shared_producer"
)

shared_pair_retire_producer()
{
    # Stage-local recovery (package, package-install) keeps the WRKDIRs, as clean_success does.
    [ "${stage_local:-no}" != yes ] || return 0
    shared_pair_for_path "$1"
    [ -n "$shared_pair" ] && [ "$1" = "$shared_consumer" ] || return 0
    shared_dir=$run/shared-$shared_pair
    [ "$(cat "$shared_dir/enabled" 2>/dev/null)" = yes ] && [ -f "$shared_dir/producer-ready" ] || return 0
    shared_wrkdir=$(cat "$shared_dir/wrkdir")
    if retire "$shared_wrkdir" "$job.$shared_pair-after-consumer" &&
        [ ! -e "$shared_wrkdir" ] && [ ! -L "$shared_wrkdir" ]; then
        return 0
    fi
    shared_variable=$(cat "$shared_dir/variable")
    if ! bmk -C "$PKGSRCDIR/$shared_producer" "WRKDIR=$shared_wrkdir" \
        "$shared_variable=$(cat "$shared_dir/stage")" clean < /dev/null >> "$log" 2>&1; then
        echo "WARNING: $node built successfully but $shared_pair producer WRKDIR cleanup failed: $shared_wrkdir" >&2
        echo "WARNING: $node built successfully but $shared_pair producer WRKDIR cleanup failed: $shared_wrkdir" >> "$log"
    fi
    return 0
}

shared_pair_reset_stage()
{
    shared_pair_for_path "$1"
    [ "${stage_local:-no}" = yes ] && [ -n "$shared_pair" ] || return 0
    [ "$(cat "$run/shared-$shared_pair/enabled" 2>/dev/null)" = yes ] || return 0
    reset_work=$(pkg_vars "$1" WRKDIR) || return 1
    stage_verify_locked "$reset_work" || {
        echo "Shared package stage is not locked: $reset_work" >&2
        return 1
    }
    bmk -C "$PKGSRCDIR/$1" _package-clean < /dev/null || return 1
    if [ "$1" = "$shared_producer" ]; then
        shared_dir=$run/shared-$shared_pair
        shared_stage=$(cat "$shared_dir/stage")
        shared_wrkdir=$(cat "$shared_dir/wrkdir")
        [ "$shared_stage" = "$shared_wrkdir/$shared_stage_name" ] || return 1
        if [ -L "$shared_stage" ]; then
            echo "Refusing symlinked $shared_pair producer stage: $shared_stage" >&2
            return 1
        fi
        if [ -e "$shared_stage" ]; then
            [ -d "$shared_stage" ] || return 1
            rm -r "$shared_stage" || return 1
        fi
    fi
}

# Resolve into the run directory so a pre-existing pkgsrc cookie cannot
# silently supply yesterday's dependency list. A resolver failure gives
# no evidence for reuse; the ordinary build retains its own diagnostics.
resolve_source_providers()
{
    rs_file=$1
    rm -f "$rs_file.depends" "$rs_file.rdepends"
    query_dependencies "$path" "$rs_file" rdepends >> "$log" 2>&1
}

start_source_providers()
{
    before_providers=
    [ "${stage_local:-no}" != yes ] && [ -n "$inputs_digest" ] || return 0
    if [ "$inputs_record" = write ]; then
        rm -f "$wrkdir/.cross-bulk-providers" || return 1
        rs_file=$run/$key.before
        resolve_source_providers "$rs_file" || return 0
        before_providers=$(provider_inputs "$rs_file.rdepends") || { before_providers=; return 0; }
        # New objects can resume after interruption only with this evidence.
        printf '%s\n' "$before_providers" > "$wrkdir/.cross-bulk-providers.tmp" &&
            mv "$wrkdir/.cross-bulk-providers.tmp" "$wrkdir/.cross-bulk-providers" || return 1
    elif [ -f "$wrkdir/.cross-bulk-providers" ]; then
        before_providers=$(cat "$wrkdir/.cross-bulk-providers") || return 1
    fi
}

archive_metadata_matches()
(
    set -f
    operation=$2
    [ "${package_only:-no}" != yes ] || operation=package
    "$host_python" -B -E -S "$(dirname "$0")/cross-bulk-archive.py" \
        --operation "$operation" "${3:-$package_file}" "$name" "$1" $target_pkg_info 2>> "$log"
)

# The reuse key of a source-built archive: the recipe digest of this
# evaluation (cross-bulk-inputs.py) and the interface of the providers that
# pkgsrc resolves now (cross_bulk_provider.py). The "Reuse key" section of
# profiles/common-build-tools/cross/README.md lists every input.
# PACKAGES/reuse-keys/KEY holds "PKGNAME SHA256" of the archive that these
# inputs produced; the archive itself stays in PACKAGES/All. The SDK
# publisher copies the key into the signed catalog, so other builds take the
# signed archive of the key from current (fetch_reused_archive).
reuse_key()
{
    rk_hash=$(printf 'cross-bulk-reuse-key-v1\n%s\n%s\n' "$inputs_digest" "$1" | shasum -a 256) || return 1
    printf '%s\n' "${rk_hash%% *}"
}

# An archive is current when the key store maps the current reuse key to
# this PKGNAME and to the archive bytes. Without such a local record and
# archive, the signed archive of the key is taken from current. A leaf of the order (package_only)
# is only packaged. A package that another package needs is installed from
# that verified archive when it is not installed yet; another installed
# version is replaced from it (pkgsrc replace-destdir, pkg_add -U), alone
# (see exclusive), with the replace bookkeeping in a scratch WRKDIR.
source_archive_current()
{
    s3_reason=not-queried
    reuse_reason=unknown-inputs
    [ -n "$inputs_digest" ] || return 1
    reuse_reason=no-archive
    # Do not resolve providers a second time on a cold or offline build.
    if [ ! -f "$package_file" ] && ! signed_keys_available; then return 1; fi
    reuse_reason=unresolved-providers
    target_stage_context "$path" stored-stage || return 1
    sac_check=$run/$key.current
    resolve_source_providers "$sac_check" || return 1
    sac_deps=$(provider_inputs "$sac_check.rdepends") || return 1
    sac_key=$(reuse_key "$sac_deps") || return 1
    reuse_reason=key-miss
    if local_archive_current; then
        reuse_reason=runtime-requirements
        sac_action=$(archive_metadata_matches "$sac_check.rdepends" reuse) || return 1
        sac_origin=archive-current
    else
        fetch_reused_archive || return 1
        sac_origin=signed-current
    fi
    reuse_reason=archive-install
    if [ "${package_only:-no}" != yes ]; then
        set -f
        if [ "$sac_action" != current ]; then
            if [ "$sac_action" = replace ] ||
                { [ -n "$base" ] && $target_pkg_info -e "$base" > /dev/null 2>&1; }; then
                set +f
                echo "$path: replacing the installed $base with the verified archive $package_file" >> "$log"
                exclusive "$key" archive_replace >> "$log" 2>&1 || return 1
            else
                set +f
                echo "$path: installing the verified archive $package_file" >> "$log"
                target_install_bmake real-package-install -C "$PKGSRCDIR/$path" \
                    "STAGE_PKGFILE=$package_file" >> "$log" 2>&1 || return 1
            fi
        fi
        set +f
    fi
    mkdir -p "$state/source-inputs" &&
        printf '%s %s %s %s\n' "$name" "$sac_archive" "$inputs_digest" "$sac_deps" > "$state/source-inputs/$key.tmp" &&
        mv "$state/source-inputs/$key.tmp" "$state/source-inputs/$key"
}

# Download the signed archive that the signed current catalog records for
# the reuse key into PACKAGES/All and record it under the key. The SDK
# verifies the snapshot's signatures and the archive's size and SHA256.
fetch_reused_archive()
{
    signed_keys_available || return 1
    s3_reason=key-not-in-catalog
    grep -qxF "$sac_key" "$run/signed-release.keys" || return 1
    s3_reason=archive-verification-failed
    # Keep the verified download on the package volume for atomic promotion.
    mkdir -p "$reuse_store" "${package_file%/*}" || return 1
    fra_dir=$(mktemp -d "${package_file%/*}/.reuse.XXXXXXXX") || return 1
    fra_partial=$fra_dir/$name.tgz
    fra_value=$("$host_python" -B -E -S "$sdk_source/scripts/s3-release.py" \
        --host-prefix "${host_python%/*/*}" --timeout 10 fetch-reuse --url "$release_url" \
        --trust-root "$sdk_source/trust/emberbsd-release-root.pem" --snapshot "$run/signed-release" \
        --reuse-key "$sac_key" --output "$fra_partial" 2>> "$log") || { rm -rf "$fra_dir"; return 1; }
    fra_record=$(printf '%s\n' "$fra_value" | "$host_python" -B -E -S -c 'import json, sys
value = json.load(sys.stdin)
print(value["pkgname"], value["sha256"])') || { rm -rf "$fra_dir"; return 1; }
    [ "${fra_record%% *}" = "$name" ] || { rm -rf "$fra_dir"; return 1; }
    # The SDK already checked the bytes. Check package requirements before
    # replacing any local archive. Complete the rename on its own volume.
    s3_reason=runtime-requirements
    sac_action=$(archive_metadata_matches "$sac_check.rdepends" reuse "$fra_partial") ||
        { rm -rf "$fra_dir"; return 1; }
    sac_archive=${fra_record#* }
    mv "$fra_partial" "$package_file" || { rm -rf "$fra_dir"; return 1; }
    rm -rf "$fra_dir"
    printf '%s\n' "$fra_record" > "$reuse_store/$sac_key.tmp.$$" &&
        mv "$reuse_store/$sac_key.tmp.$$" "$reuse_store/$sac_key" || return 1
    echo "$path: took signed $name of its reuse key from current" >> "$log"
}

# One worker fetches a snapshot on the first local miss. The key list is
# only a filter. The SDK authenticates the snapshot again on an actual hit.
signed_keys_available()
{
    s3_reason=disabled
    release_url=${CROSS_BULK_RELEASE_URL-https://emberbsd-pkg.oxteam.me}
    case "$release_url" in https://?*) ;; *) return 1 ;; esac
    s3_reason=client-unavailable
    [ -f "$sdk_source/scripts/s3-release.py" ] || return 1
    s3_reason=empty-catalog
    if [ -f "$run/signed-release.keys" ]; then
        [ ! -f "$run/reuse-fetch/failed" ] || s3_reason=catalog-unavailable
        [ -s "$run/signed-release.keys" ]
        return $?
    fi
    if mkdir "$run/reuse-fetch" 2>/dev/null; then
        if ! "$host_python" -B -E -S "$sdk_source/scripts/s3-release.py" \
            --host-prefix "${host_python%/*/*}" --timeout 10 fetch --list-reuse-keys \
            --url "$release_url" --trust-root "$sdk_source/trust/emberbsd-release-root.pem" \
            --output "$run/signed-release" > "$run/reuse-fetch/keys" 2> "$state/logs/signed-release.log"; then
            # A missing or unauthenticated index cannot supply any packages.
            s3_reason=catalog-unavailable
            : > "$run/reuse-fetch/failed"
            : > "$run/reuse-fetch/keys"
        fi
        mv "$run/reuse-fetch/keys" "$run/signed-release.keys"
    else
        srs_wait=0
        while [ ! -f "$run/signed-release.keys" ]; do
            [ "$srs_wait" -lt 100 ] || { s3_reason=catalog-timeout; return 1; }
            sleep 0.1
            srs_wait=$((srs_wait + 1))
        done
    fi
    [ -s "$run/signed-release.keys" ]
}

local_archive_current()
{
    [ -f "$reuse_store/$sac_key" ] && [ -f "$package_file" ] &&
        read -r sac_name sac_archive < "$reuse_store/$sac_key" || return 1
    [ "$sac_name" = "$name" ] || return 1
    sac_actual=$(shasum -a 256 "$package_file") || return 1
    [ "${sac_actual%% *}" = "$sac_archive" ]
}

archive_replace()
{
    ar_work=$run/$key.replace-work
    mkdir -p "$ar_work" &&
        target_install_bmake replace-names -C "$PKGSRCDIR/$path" "WRKDIR=$ar_work" &&
        target_install_bmake replace-destdir -C "$PKGSRCDIR/$path" "WRKDIR=$ar_work" \
            "STAGE_PKGFILE=$package_file" &&
        rm -rf "$ar_work"
}

provider_inputs()
(
    set -- "$1" "$target_database" "$native_database" --cache "$run/provider-cache"
    if [ "${provider_role:-target}" = native ]; then set -- "$@" --native; shared_provider=; fi
    pi_deps=$("$host_python" -B -E -S "$(dirname "$0")/cross_bulk_provider.py" "$@") || return 1
    case "${shared_provider:-}" in
        '') printf '%s\n' "$pi_deps" ;;
        standalone) printf 'standalone-%s\n' "$pi_deps" ;;
        *)
            # The runtime archive excludes development headers. Bind the
            # producer's verified name, archive, recipe AND provider inputs.
            pi_record=$run/$shared_provider.verified-source
            [ -s "$pi_record" ] && cmp -s "$pi_record" "$state/source-inputs/$shared_provider" || return 1
            pi_producer=$(cat "$pi_record") || return 1
            pi_hash=$(printf '%s\n%s\n' "$pi_deps" "$pi_producer" | shasum -a 256) || return 1
            printf 'stage-%s\n' "${pi_hash%% *}" ;;
    esac
)

record_source_archive()
{
    [ -n "$inputs_digest" ] && [ -f "$wrkdir/.rdepends" ] &&
        [ "$(cat "$wrkdir/.cross-bulk-inputs" 2>/dev/null)" = "cross-bulk-inputs-v1 $inputs_digest" ] || return 0
    [ -n "${before_providers:-}" ] || return 0
    rsa_deps=$(provider_inputs "$wrkdir/.rdepends") || return 1
    if [ "$before_providers" != "$rsa_deps" ]; then
        rm -f "$wrkdir/.cross-bulk-inputs"
        echo "$path: resolved provider inputs changed during the build" >> "$log"
        return 1
    fi
    # Record only the ordinary result that the next pass can validate.
    archive_metadata_matches "$wrkdir/.rdepends" verify || return 1
    rsa_key=$(reuse_key "$rsa_deps") || return 1
    rsa_reverse=${reuse_store%/*}/reuse-by-name
    rsa_history=${reuse_store%/*}/reuse-providers
    mkdir -p "$state/source-inputs" "$reuse_store" "$rsa_reverse" &&
        printf '%s %s %s %s\n' "$name" "$package_sha" "$inputs_digest" "$rsa_deps" > "$state/source-inputs/$key.tmp" &&
        mv "$state/source-inputs/$key.tmp" "$state/source-inputs/$key" &&
        printf '%s %s\n' "$name" "$package_sha" > "$reuse_store/$rsa_key.tmp.$$" &&
        mv "$reuse_store/$rsa_key.tmp.$$" "$reuse_store/$rsa_key" &&
        printf '%s %s\n' "$rsa_key" "$package_sha" > "$rsa_reverse/$name.tmp.$$" &&
        mv "$rsa_reverse/$name.tmp.$$" "$rsa_reverse/$name" &&
        remember_source_producer || return 1
    # An SDK schedule can use a different STATE on each pass. Save the
    # resolved tool names beside the archive, outside its reuse identity.
    # No package query or file hash is needed for these diagnostics.
    { [ -d "$rsa_history" ] || mkdir -p "$rsa_history"; } && {
        printf '%s %s %s %s\n' "$rsa_key" "$package_sha" "$inputs_digest" "$rsa_deps"
        while read -r rsa_kind rsa_pattern rsa_provider; do
            case "$rsa_kind" in tool|bootstrap) printf '%s %s\n' "$rsa_kind" "$rsa_provider" ;; esac
        done < "$wrkdir/.rdepends"
    } > "$rsa_history/$name.tmp.$$" &&
        mv "$rsa_history/$name.tmp.$$" "$rsa_history/$name" ||
        echo "$path: could not save provider diagnostics" >> "$log"
}

# A signed SDK selection is checked at the ready frontier, after all its
# providers finished. Such a node does not reserve CPU slots. The same
# predicate handles builds initiated without the scheduler.
selected_binary_installed()
{
    [ -n "$binary_selection_file" ] || return 1
    awk -v p="$1" -v n="$2" '$1 == p && $2 == n { found=1 } END { exit !found }' "$binary_selection_file" || return 1
    set -f
    $target_pkg_info -e "$2" > /dev/null
}

ready_binary()
(
    rb_path=$1
    case "$rb_path" in *@native) return 1 ;; esac
    awk -v p="$rb_path" '$1 == p {found=1} END {exit !found}' "$binary_selection_file" || return 1
    vars_context=${build_vars_context:+$build_vars_context|target}
    rb_vars=$(pkg_vars "$rb_path" 'PKGNAME WRKDIR PKG_SKIP_REASON PKGBASE PKGVERSION_NOREV PKGFILE WRKOBJDIR') || return 1
    rb_work=$(printf '%s\n' "$rb_vars" | sed -n 2p)
    rb_skip=$(printf '%s\n' "$rb_vars" | sed -n 3p)
    [ -z "$rb_skip" ] && stage_verify_locked "$rb_work" || return 1
    selected_binary_installed "$rb_path" "$(printf '%s\n' "$rb_vars" | sed -n 1p)"
)

# Report version changes only when the previous receipt and reverse index
# describe the same archive. Diagnostics never authorize an archive hit.
previous_build()
{
    prior_tools=
    prior_root=${reuse_store%/*}
    if [ -s "$prior_root/reuse-providers/$name" ] &&
        read -r prior_key previous_sha previous_inputs previous_providers < "$prior_root/reuse-providers/$name" &&
        [ -s "$prior_root/reuse-by-name/$name" ] &&
        read -r indexed_key indexed_sha < "$prior_root/reuse-by-name/$name" &&
        [ "$prior_key $previous_sha" = "$indexed_key $indexed_sha" ]; then
        previous_name=$name
        prior_tools=$prior_root/reuse-providers/$name
        return 0
    fi
    [ -s "$state/source-inputs/$key" ] &&
        read -r previous_name previous_sha previous_inputs previous_providers < "$state/source-inputs/$key"
}

changed_host_tools()
{
    awk '
        function base(name) { sub(/-[0-9][^-]*$/, "", name); return name }
        NR == FNR { if (FNR > 1) old[$1,base($2)] = $2; next }
        $1 == "tool" || $1 == "bootstrap" {
            prior = old[$1,base($3)]
            if (prior && prior != $3) printf " %s=%s->%s", $1, prior, $3
        }
    ' "$1" "$2"
}

explain_source_build()
{
    tool_changes=
    if [ "$reuse_reason" = key-miss ] && previous_build; then
        if [ "$previous_name" != "$name" ]; then
            reuse_reason=package-version
        elif [ "$previous_inputs" != "$inputs_digest" ]; then
            reuse_reason=recipe-or-toolchain
        elif [ "$previous_providers" != "$sac_deps" ]; then
            reuse_reason=provider-interface
            if [ -n "$prior_tools" ]; then
                tool_changes=$(changed_host_tools "$prior_tools" "$sac_check.rdepends") || tool_changes=
            fi
        else
            reuse_reason=archive-or-receipt
        fi
    fi
    echo "$path: source build ($reuse_reason)" >> "$log"
    printf '%s %s %s%s\n' "$path" "$reuse_reason" "${s3_reason:-not-queried}" "$tool_changes" >> "$state/reuse-misses"
}

build_one()
{
    unset CROSS_BULK_PKG_ADD_JOB
    vars_context=${build_vars_context:+$build_vars_context|target}
    provider_role=target
    path=$1
    key=$(echo "$path" | tr / _)
    case "$path" in *@native) build_native "$path" "$key"; return 0 ;; esac
    log=$state/logs/$key.log
    varnames='PKGNAME WRKDIR PKG_SKIP_REASON PKGBASE PKGVERSION_NOREV PKGFILE WRKOBJDIR'
    vars=$(pkg_vars "$path" "$varnames") ||
        { result "$key" "failed $path vars"; return 0; }
    export CROSS_BULK_PKG_ADD_JOB="$key"
    name=$(printf '%s\n' "$vars" | sed -n 1p)
    wrkdir=$(printf '%s\n' "$vars" | sed -n 2p)
    stage_verify_locked "$wrkdir" || { result "$key" "failed $path stage-lock-mismatch"; return 0; }
    skip=$(printf '%s\n' "$vars" | sed -n 3p)
    base=$(printf '%s\n' "$vars" | sed -n 4p)
    version=$(printf '%s\n' "$vars" | sed -n 5p)
    package_file=$(printf '%s\n' "$vars" | sed -n 6p)
    reuse_store=${package_file%/*/*}/reuse-keys
    if [ -n "$skip" ]; then
        result "$key" "skipped $path $skip"
        return 0
    fi
    repackage_work=no
    metadata_repackage=no
    inputs_record=same
    inputs_digest=
    if [ "${stage_local:-no}" = yes ]; then
        stage_local_identity=$(stage_local_preflight "$wrkdir" "$base" "$version" "$name" "$log") || {
            result "$key" "failed $path incompatible-stage"
            return 0
        }
        build_inputs "$path"
        stage_local_metadata_changed=no
        [ "$stage_local_identity" != revision ] || stage_local_metadata_changed=yes
        : > "$log"
        target_stage_context "$path" install || { result "$key" "failed $path shared-stage-context"; return 0; }
        if work_dependencies_current "$wrkdir" "$job.$key" "$path" >> "$log" 2>&1; then
            :
        else
            case $? in
            1) stage_local_metadata_changed=yes ;;
            *) result "$key" "failed $path workdir-dependency-check"; return 0 ;;
            esac
        fi
        shared_pair_for_path "$path"
        if [ -n "$shared_pair" ] && [ "$(cat "$run/shared-$shared_pair/enabled" 2>/dev/null)" = yes ]; then
            if [ "$stage_local_metadata_changed" = yes ] &&
                ! bmk -C "$PKGSRCDIR/$path" depends-clean < /dev/null >> "$log" 2>&1; then
                result "$key" "failed $path depends-clean"
                return 0
            fi
            if ! shared_pair_reset_stage "$path"; then
                result "$key" "failed $path shared-stage-cleanup"
                return 0
            fi
        elif [ "$stage_local_metadata_changed" = yes ] &&
            ! bmk -C "$PKGSRCDIR/$path" depends-clean _package-clean < /dev/null >> "$log" 2>&1; then
            result "$key" "failed $path package-clean"
            return 0
        fi
    fi
    # The SDK supplies only authenticated catalog selections. Recheck the
    # exact name in pkgdb; ordinary source builds retain their existing policy.
    if [ "${stage_local:-no}" != yes ] && binary_projected "$path"; then
        if ! selected_binary_installed "$path" "$name"; then
            result "$key" "failed $path selected-binary-disappeared"
            return 0
        fi
        [ ! -f "$state/pending-archives/$key.json" ] || rm -f "$state/pending-archives/$key.json" || :
        result "$key" "done $path"
        return 0
    elif [ "${stage_local:-no}" != yes ] && (selected_binary_installed "$path" "$name"); then
        [ ! -f "$state/pending-archives/$key.json" ] || rm -f "$state/pending-archives/$key.json" || :
        result "$key" "done $path"
        return 0
    fi
    if [ "${stage_local:-no}" != yes ]; then
        build_inputs "$path"
        reuse_reason=pending-install
        if [ ! -f "$state/pending-archives/$key.json" ]; then
            if source_archive_current; then
                remember_source_producer || { result "$key" "failed $path source-input-record"; return 0; }
                shared_pair_retire_producer "$path"
                result "$key" "$sac_origin $path $name $sac_archive"
                return 0
            fi
        fi
    fi
    if [ "${stage_local:-no}" != yes ]; then
        : > "$log"
        explain_source_build
    fi
    if [ "${stage_local:-no}" != yes ] && ! shared_pair_restore_producer "$path"; then
        result "$key" "failed $path shared-stage-restore"
        return 0
    fi
    target_stage_context "$path" install || { result "$key" "failed $path shared-stage-context"; return 0; }
    # One short line per append: O_APPEND keeps concurrent lines whole.
    echo "$(date '+%Y-%m-%d %H:%M:%S') start $path $name MAKE_JOBS=$make_jobs" >> "$state/progress"
    if [ "${stage_local:-no}" != yes ]; then
        require_provider_inputs=yes
        prepare_wrkdir "$wrkdir" "$job.$key" "$path" || { result "$key" "failed $path ${prepare_wrkdir_error:-incompatible-workdir}"; return 0; }
    fi
    pending_archive_loaded=no
    if [ "${stage_local:-no}" != yes ] &&
        [ -f "$state/pending-archives/$key.json" ]; then
        pending_result=$("$host_python" -B -E -S "$pending_archive_tool" restore \
            "$state" "$key" "$path" "$name" "$package_file" "$wrkdir" \
            "$inputs_digest" "$run/$key" 2>> "$log") || {
            result "$key" "failed $path pending-archive-integrity"
            return 0
        }
        case "$pending_result" in
            restored) pending_archive_loaded=yes ;;
            stale|none) ;;
            *) result "$key" "failed $path pending-archive-state"; return 0 ;;
        esac
    fi
    if [ "$pending_archive_loaded" = yes ]; then
        pending_sha=$("$host_python" -B -E -S "$receipt_tool" "$run/$key" "$path" "$name" "$package_file" 2>> "$log") || {
            result "$key" "failed $path pending-archive-integrity"
            return 0
        }
        printf 'packaged %s %s %s\n' "$path" "$name" "$pending_sha" > "$run/$key.packaged.result.tmp" &&
            mv "$run/$key.packaged.result.tmp" "$run/$key.packaged.result" || {
                result "$key" "failed $path pending-archive-receipt"
                return 0
            }
    fi
    if [ -f "$run/$key.retry-archive" ]; then
        # This worker only deferred registration. Keep its exact completed bytes.
        if [ ! -f "$run/$key.archive" ] || [ -n "$clean" ] ||
            { [ "$pending_archive_loaded" != yes ] &&
                { [ "$repackage_work" = yes ] || [ "$inputs_record" != same ]; }; } ||
            ! "$host_python" -B -E -S "$receipt_tool" "$run/$key" "$path" "$name" "$package_file" > /dev/null 2>> "$log"; then
            result "$key" "failed $path archive-integrity"
            return 0
        fi
    elif [ "$pending_archive_loaded" = yes ]; then
        if [ -n "$clean" ] || [ "$inputs_record" != same ]; then
            result "$key" "failed $path pending-archive-inputs"
            return 0
        fi
    elif [ "$repackage_work" = yes ] || { [ "${stage_local:-no}" != yes ] && [ -f "$package_file" ] &&
        [ -z "$clean" ] && [ "$inputs_record" != write ]; }; then
        # The same stage-local metadata path as an explicit package-install.
        echo "$path: the kept WRKDIR has the same recorded build inputs; repackaging $name without compiling" >> "$log"
        if ! bmk -C "$PKGSRCDIR/$path" depends-clean _package-clean < /dev/null >> "$log" 2>&1; then
            result "$key" "failed $path package-clean"
            return 0
        fi
        metadata_repackage=yes
    fi
    # One package-install run does depends, package and the install: each
    # target-mode bmake run parses the package again, and the pkg_add wrapper
    # already keeps installs into one database apart. The sysroot may
    # already have another version of the package, such as one from an
    # earlier pass before a PKGREVISION bump; pkg_add refuses to install
    # over it, so the package is built and then replaced (pkgsrc replace,
    # pkg_add -U), which keeps the packages that depend on it registered.
    # The replace runs alone (see exclusive).
    install=package-install
    replace=
    if [ "${stage_local:-no}" != yes ]; then
        export CROSS_BULK_RECEIPT_ROOT="$path" CROSS_BULK_RECEIPT_NAME="$name" CROSS_BULK_RECEIPT_ARCHIVE="$package_file"
    fi
    set -f
    if [ "${package_only:-no}" = yes ]; then
        install=package
    else
        [ -z "$base" ] || ! $target_pkg_info -e "$base" > /dev/null 2>&1 || { install=package; replace=replace; }
    fi
    set +f
    { [ "${stage_local:-no}" = yes ] || [ -z "$clean" ] || bmk -C "$PKGSRCDIR/$path" clean < /dev/null >> "$log" 2>&1; } &&
        stage_configure_preserve_target "$path" "$wrkdir" >> "$log" 2>&1 &&
        record_build_inputs "$wrkdir" && start_source_providers &&
        target_install "$path" $install >> "$log" 2>&1 &&
        { [ -z "$replace" ] || if [ "${stage_local:-no}" = yes ]; then
            target_install "$path" replace >> "$log" 2>&1
        else
            "$host_python" -B -E -S "$receipt_tool" "$run/$key" "$path" "$name" "$package_file" >> "$log" 2>&1 &&
            exclusive "$key" target_install "$path" replace >> "$log" 2>&1
        fi; } && {
        if [ ! -f "$package_file" ]; then
            echo "Package archive is missing: $package_file" >> "$log"
            result "$key" "failed $path package-archive"
            return 0
        fi
        if [ "${stage_local:-no}" = yes ]; then
            digest_output=$(shasum -a 256 "$package_file" 2>> "$log") || digest_output=
        else
            digest_output=$("$host_python" -B -E -S "$receipt_tool" "$run/$key" "$path" "$name" "$package_file" 2>> "$log") || digest_output=
        fi
        if [ -z "$digest_output" ]; then
            echo "Could not compute SHA256 for package archive: $package_file" >> "$log"
            result "$key" "failed $path package-hash"
            return 0
        fi
        package_sha=${digest_output%% *}
        case "$package_sha" in
            ''|*[!0123456789abcdef]*)
                echo "Invalid SHA256 output for package archive: $package_file" >> "$log"
                result "$key" "failed $path package-hash"
                return 0 ;;
        esac
        if [ "${#package_sha}" -ne 64 ]; then
            echo "Invalid SHA256 output for package archive: $package_file" >> "$log"
            result "$key" "failed $path package-hash"
            return 0
        fi
        if [ "${stage_local:-no}" != yes ]; then
            finish_build_inputs "$wrkdir"
            record_source_archive || { result "$key" "failed $path source-input-record"; return 0; }
            [ ! -f "$state/pending-archives/$key.json" ] || rm -f "$state/pending-archives/$key.json" ||
                echo "$path: could not clear the completed pending archive receipt" >> "$log"
        fi
        shared_pair_producer_succeeded "$path"
        if ! shared_pair_ready "$path" || [ "$path" != "$shared_producer" ]; then
            [ "${stage_local:-no}" = yes ] || clean_success
        fi
        shared_pair_retire_producer "$path"
        echo "$(date '+%Y-%m-%d %H:%M:%S') done $path" >> "$state/progress"
        result "$key" "built $path $name $package_sha"
        return 0
    }
    # A failed install can leave a valid archive. Withdraw its receipt only
    # if that archive changed or disappeared during the failed operation.
    if [ "${stage_local:-no}" != yes ] && [ -f "$run/$key.archive" ] &&
        ! "$host_python" -B -E -S "$receipt_tool" "$run/$key" "$path" "$name" "$package_file" > /dev/null 2>> "$log"; then
        result "$key" "failed $path package-hash"
        return 0
    fi
    if [ "${stage_local:-no}" != yes ] && [ -s "$run/$key.pkg-add.busy" ]; then
        if [ -z "$inputs_digest" ] || ! "$host_python" -B -E -S "$receipt_tool" \
            "$run/$key" "$path" "$name" "$package_file" > /dev/null 2>> "$log" ||
            ! "$host_python" -B -E -S "$pending_archive_tool" save \
                "$state" "$key" "$path" "$name" "$package_file" "$wrkdir" \
                "$inputs_digest" "$run/$key" >> "$log" 2>&1; then
            echo "$path: cannot preserve the completed archive after a deferred package install" >> "$log"
            result "$key" "failed $path pending-archive-integrity"
            return 0
        fi
    fi
    package_failure "$key" "$path" build
}

# Install one explicitly selected target or native package from its existing
# WRKDIR. This is an owner-directed recovery path, not archive reuse: it runs
# the same package-install/package+replace targets as build_one/build_native,
# while preserving the workdir and updating only this PKGPATH in state.
state_path_row()
{
    spr_file=$1 spr_path=$2 spr_row=${3:-}
    spr_tmp=$spr_file.tmp.$$
    [ -f "$spr_file" ] || : > "$spr_file"
    awk -v p="$spr_path" '$1 != p { print }' "$spr_file" > "$spr_tmp" &&
        { [ -z "$spr_row" ] || printf '%s\n' "$spr_row" >> "$spr_tmp"; } &&
        mv "$spr_tmp" "$spr_file"
}

package_install_one()
{
    requested=$list
    package_only=no
    [ "$mode" != package ] || package_only=yes
    case "$requested" in
        *@native) role=native; path=${requested%@native} ;;
        *@native*) echo 'Expected one PKGPATH with an optional @native suffix' >&2; return 2 ;;
        *) role=target; path=$requested ;;
    esac
    case "$path" in
        ''|/*|*@native|*..*|*\ *) echo 'Expected one safe PKGPATH' >&2; return 2 ;;
    esac
    [ -f "$state/order" ] && grep -qFx "$requested" "$state/order" || {
        echo "PKGPATH is not in the saved order: $requested" >&2
        return 2
    }
    run=
    recovery_cleanup()
    {
        [ -z "$run" ] || rm -rf "$run"
        if [ "$state_lock_release_safe" = yes ]; then state_lock_release; else
            echo "Workers may not have drained; keeping lock $state/build.lock" >&2
        fi
    }
    trap recovery_cleanup EXIT
    stop=0
    trap 'stop=1' HUP INT TERM
    run=$(mktemp -d "$state/package-install.run.XXXXXX") || {
        echo 'Cannot create a private package-install run directory' >&2
        return 2
    }
    vars_cache=
    gnu_stat=no
    clean=clean
    stage_local=yes
    job=1
    host_cpus > "$run/cpu-capacity"
    cpus=$(cat "$run/cpu-capacity")
    make_jobs=$cpus
    # These selections share the same recipe and query context. Read them
    # in one parse per process instead of four, without persisting a cache.
    # PACKAGES is last and nonempty, so shell command substitution cannot
    # discard an empty optional CROSSTARGETSETTINGS row.
    recovery_vars=$(mk -C "$PKGSRCDIR/pkgtools/pkg_install" show-vars \
        VARNAMES='NATIVE_PKG_ADD_CMD PKG_INFO CROSSTARGETSETTINGS PACKAGES' < /dev/null) || return 2
    [ "$(printf '%s\n' "$recovery_vars" | wc -l | tr -d ' ')" = 4 ] || {
        echo 'Unexpected package recovery environment metadata' >&2
        return 2
    }
    real_pkg_add=$(printf '%s\n' "$recovery_vars" | sed -n 1p)
    target_pkg_info=$(printf '%s\n' "$recovery_vars" | sed -n 2p)
    target_settings=$(printf '%s\n' "$recovery_vars" | sed -n 3p)
    packages=$(printf '%s\n' "$recovery_vars" | sed -n 4p)
    [ -n "$real_pkg_add" ] || { echo 'NATIVE_PKG_ADD_CMD is empty' >&2; return 2; }
    [ -n "$target_pkg_info" ] || { echo 'The target PKG_INFO is empty' >&2; return 2; }
    [ -n "$packages" ] || { echo 'PACKAGES is empty' >&2; return 2; }
    pkg_add_wrapper "$real_pkg_add" > "$run/pkg_add"
    chmod +x "$run/pkg_add"
    if [ "$role" = native ]; then native_info; fi
    packages=$packages/All
    native_packages=${packages%/All}-native
    if [ "$role" = native ]; then
        awk '$1 ~ /@native$/ && $2 !~ /@native$/ { print $1 }' "$state/edges" | sort -u > "$run/crossfed"
    else
        : > "$run/crossfed"
    fi
    stamp=$(date '+%Y%m%d%H%M%S')
    link_launcher_args
    if [ "$stage_supervised" = no ]; then
        package_stage_nodes > "$run/stage-node" || return 1
        stage_supervise "$mode" "$run/stage-node"
        return $?
    fi
    if [ "$mode" = buildlink-refresh ]; then
        : "${CROSS_BULK_LOCKED_WORK:?Missing supervised stage identity}"
        # Changed links leave the recorded build inputs unknown.
        rm -f "$CROSS_BULK_LOCKED_WORK/.cross-bulk-inputs" "$CROSS_BULK_LOCKED_WORK/.cross-bulk-start-inputs" "$CROSS_BULK_LOCKED_WORK/.cross-bulk-providers"
        : "${CROSS_BULK_BUILDLINK_PROVIDER:?Select a buildlink provider}"
        set -- --bmake "$BMAKE" --recipe "$PKGSRCDIR/$path" \
            --expected-work "$CROSS_BULK_LOCKED_WORK" --provider "$CROSS_BULK_BUILDLINK_PROVIDER"
        if [ "$role" = native ]; then
            set -- "$@" --native --make-arg USE_CROSS_COMPILE=no --make-arg "PACKAGES=$native_packages"
            if grep -qFx "$requested" "$run/crossfed"; then
                set -f
                for stage_arg in $target_settings; do set -- "$@" --make-arg "$stage_arg"; done
                set +f
            fi
        fi
        "$host_python" -B -E -S "$(dirname "$0")/stage-local-buildlink-refresh.py" "$@"
        return $?
    fi
    if [ "$mode" = patch-refresh ]; then
        : "${CROSS_BULK_LOCKED_WORK:?Missing supervised stage identity}"
        # Refreshed sources leave the recorded build inputs unknown.
        rm -f "$CROSS_BULK_LOCKED_WORK/.cross-bulk-inputs" "$CROSS_BULK_LOCKED_WORK/.cross-bulk-start-inputs" "$CROSS_BULK_LOCKED_WORK/.cross-bulk-providers"
        set -- --sdk-source "$sdk_source" --bmake "$BMAKE" --recipe "$PKGSRCDIR/$path" \
            --expected-work "$CROSS_BULK_LOCKED_WORK"
        if [ "$role" = native ]; then
            set -- "$@" --native --make-arg "PACKAGES=$native_packages"
            if grep -qFx "$requested" "$run/crossfed"; then
                set -f
                for stage_arg in $target_settings; do set -- "$@" --make-arg "$stage_arg"; done
                set +f
            fi
        fi
        if [ -n "${CROSS_BULK_PATCH_REFRESH_PREVIOUS_RECIPE:-}" ]; then
            case "$CROSS_BULK_PATCH_REFRESH_PREVIOUS_RECIPE" in
                /*) ;;
                *) echo 'Previous recipe must be an absolute path' >&2; return 2 ;;
            esac
            set -- "$@" --previous-recipe "$CROSS_BULK_PATCH_REFRESH_PREVIOUS_RECIPE"
        fi
        case "${CROSS_BULK_PATCH_REFRESH_RECONFIGURE:-no}" in
            yes) set -- "$@" --reconfigure ;;
            no) ;;
            *) echo 'CROSS_BULK_PATCH_REFRESH_RECONFIGURE must be yes or no' >&2; return 2 ;;
        esac
        case "${CROSS_BULK_PATCH_REFRESH_RECOVER_APPLIED_PATCHES:-no}" in
            yes) set -- "$@" --recover-applied-patches ;;
            no) ;;
            *) echo 'CROSS_BULK_PATCH_REFRESH_RECOVER_APPLIED_PATCHES must be yes or no' >&2; return 2 ;;
        esac
        if [ -n "${CROSS_BULK_PATCH_REFRESH_EXISTING_SUBST:-}" ]; then
            set -f
            for subst_class in $CROSS_BULK_PATCH_REFRESH_EXISTING_SUBST; do
                set -- "$@" --refresh-subst "$subst_class"
            done
            set +f
        fi
        if [ -n "${CROSS_BULK_PATCH_REFRESH_PREVIOUS_MAKEFILE:-}${CROSS_BULK_PATCH_REFRESH_SUBST_CLASS:-}" ]; then
            : "${CROSS_BULK_PATCH_REFRESH_PREVIOUS_MAKEFILE:?select the installed Makefile preimage}"
            : "${CROSS_BULK_PATCH_REFRESH_SUBST_CLASS:?select the added pre-configure SUBST class}"
            case "$CROSS_BULK_PATCH_REFRESH_PREVIOUS_MAKEFILE" in
                /*) ;;
                *) echo 'Previous Makefile must be an absolute path' >&2; return 2 ;;
            esac
            set -- "$@" --previous-makefile "$CROSS_BULK_PATCH_REFRESH_PREVIOUS_MAKEFILE" \
                --subst-class "$CROSS_BULK_PATCH_REFRESH_SUBST_CLASS"
        fi
        "$host_python" -B -E -S "$(dirname "$0")/stage-local-patch-refresh.py" "$@"
        return $?
    fi
    key=$(echo "$requested" | tr / _)
    node=$requested
    reported=
    if [ "$role" = target ]; then
        shared_pairs_configure
    fi
    [ "$stop" = 0 ] || return 143
    if [ "$role" = native ]; then build_native "$requested" "$key"; else build_one "$path"; fi
    outcome=$(cat "$run/$key.result" 2>/dev/null || :)
    set -f
    set -- $outcome
    set +f
    case "${1:-}" in
        built)
            shift 2
            if [ "$package_only" = yes ]; then
                state_path_row "$state/packaged" "$requested" "$requested $*"
                state_path_row "$state/package-failed" "$requested"
                echo "Packaged $requested from its current pkgsrc stage"
            else
                state_path_row "$state/done" "$requested" "$requested $*"
                # The same archive receipt as an ordinary build: a publisher
                # that selects packaged rows also sees a recovered package.
                state_path_row "$state/packaged" "$requested" "$requested $*"
                state_path_row "$state/package-failed" "$requested"
                state_path_row "$state/failed" "$requested"
                state_path_row "$state/blocked" "$requested"
                echo "Installed $requested from its current pkgsrc stage"
            fi
            [ "$stop" = 0 ] || return 143
            if [ "$role" = target ]; then shared_pair_for_path "$path"; else shared_pair=; fi
            if [ "$role" = target ] && [ -n "$shared_pair" ] && [ "$path" = "$shared_producer" ] && shared_pair_ready "$path"; then
                producer_path=$path
                partner=$shared_consumer
                key=$(echo "$partner" | tr / _)
                node=$partner
                log=$state/logs/$key.log
                reported=
                if ! shared_pair_reset_stage "$partner" >> "$log" 2>&1; then
                    if [ "$package_only" = yes ]; then
                        state_path_row "$state/package-failed" "$partner" "$partner shared-stage-cleanup"
                    else
                        state_path_row "$state/failed" "$partner" "$partner shared-stage-cleanup"
                        state_path_row "$state/blocked" "$partner" "$partner shared-stage-cleanup"
                    fi
                    echo "Could not reset the consumer package stage; retained producer WRKDIR: $producer_path" >&2
                    return 1
                fi
                [ "$stop" = 0 ] || return 143
                build_one "$partner"
                outcome=$(cat "$run/$key.result" 2>/dev/null || :)
                set -f
                set -- $outcome
                set +f
                case "${1:-}" in
                    deferred) echo "Package database busy; retry $partner from its retained stage" >&2; return 75 ;;
                    built)
                        shift 2
                        if [ "$package_only" = yes ]; then
                            state_path_row "$state/packaged" "$partner" "$partner $*"
                            state_path_row "$state/package-failed" "$partner"
                            echo "Packaged paired package $partner from the retained $shared_pair stage"
                        else
                            state_path_row "$state/done" "$partner" "$partner $*"
                            state_path_row "$state/failed" "$partner"
                            state_path_row "$state/blocked" "$partner"
                            echo "Installed paired package $partner from the retained $shared_pair stage"
                        fi
                        ;;
                    *)
                        reason=${outcome#failed "$partner" }
                        if [ "$package_only" = yes ]; then
                            state_path_row "$state/package-failed" "$partner" "$partner ${reason:-package}"
                        else
                            state_path_row "$state/failed" "$partner" "$partner ${reason:-package-install}"
                            state_path_row "$state/blocked" "$partner"
                        fi
                        echo "Paired package stage failed; retained producer WRKDIR: $producer_path" >&2
                        return 1
                        ;;
                esac
            fi
            ;;
        done)
            echo "$requested is already recorded done"
            ;;
        deferred) echo "Package database busy; retry $requested from its retained stage" >&2; return 75 ;;
        *)
            case "${1:-}" in
                skipped)
                    echo "Package is skipped by the current profile: $outcome" >&2
                    return 2
                    ;;
            esac
            reason=${outcome#failed "$requested" }
            if [ "$package_only" = yes ]; then
                state_path_row "$state/package-failed" "$requested" "$requested ${reason:-package}"
            else
                state_path_row "$state/failed" "$requested" "$requested ${reason:-package-install}"
                state_path_row "$state/blocked" "$requested"
            fi
            echo "Package stage failed; retained WRKDIR: $path" >&2
            return 1
            ;;
    esac
    [ "$stop" = 0 ] || return 143
}

# Rank ready nodes by the length of their longest remaining downstream
# chain. The original topological order breaks ties. This only changes
# dispatch priority; ready() still checks every dependency and failure.
dispatch_order()
{
    awk 'FILENAME == ARGV[1] { if ($1 != $2) children[$1] = children[$1] " " $2; next }
         { node[++n] = $1 }
         END {
             for (i=n; i>0; i--) {
                 p=node[i]; k=split(children[p], deps, " ")
                 for (j=1; j<=k; j++) if (deps[j] != "" && depth[deps[j]] + 1 > depth[p])
                     depth[p] = depth[deps[j]] + 1
                 print depth[p]+0, i, p
             }
         }' "$build_edges" "$build_order" | LC_ALL=C sort -k1,1nr -k2,2n | awk '{print $3}'
}

# A target update needs only the target readers to park. A native
# update must also wait for target workers that use the SDK host tools.
# Serialize package replacement and give waiting native updates priority.
replacement_window()
{
    dispatch=all
    parked=0
    first= active= native_update=no
    for request in "$run"/*.replacing "$run"/*.replace; do
        [ -f "$request" ] || continue
        case "$request" in
            *.replacing) active=$request ;;
            *.replace)
                parked=$((parked + 1))
                case "$request" in
                    *@native.replace) first=$request ;;
                    *) [ -n "$first" ] || first=$request ;;
                esac ;;
        esac
        case "$request" in *@native.*) native_update=yes ;; esac
    done
    [ -n "$first$active" ] || return 0
    dispatch=native
    [ "$native_update" = no ] || dispatch=none
    [ -z "$active" ] || return 0
    for entry in $worker_pids; do
        reader=${entry%%:*}
        [ ! -f "$run/$reader.replace" ] || continue
        case "$reader:$dispatch" in
            *@native:native) [ -f "$run/$reader.reads-target" ] || continue ;;
        esac
        return 0
    done
    mv "$first" "${first%.replace}.replacing" || return 1
    parked=$((parked - 1))
    poll_delay=0.05
}

# Read the scheduler clock once per batch. The selected mksh and bash
# provide SECONDS. A plain POSIX shell can use the SDK date command.
worker_clock()
{
    if [ -n "${KSH_VERSION:-}${BASH_VERSION:-}" ]; then
        tick=${SECONDS%%.*}
    else
        tick=$(date +%s)
    fi
}

# Print "R PATH" for up to $1 packages whose dependencies are all done and
# "B PATH DEP" for packages with a failed, blocked or skipped dependency.
ready()
{
    awk -v max="$1" -v dispatch="$dispatch" '
        FILENAME == ARGV[4] { crossfed[$1] = 1; next }
        FILENAME == ARGV[1] { st[$1] = $2; next }
        FILENAME == ARGV[2] { if ($1 != $2) deps[$2] = deps[$2] " " $1; next }
        { order[++n] = $1; listed[$1] = 1 }
        END {
            for (i = 1; i <= n; i++) {
                p = order[i]
                if (dispatch == "native" && (p !~ /@native$/ || (p in crossfed))) continue
                if (p in st && st[p] != "retry") continue
                k = split(deps[p], d, " ")
                bad = ""; wait = 0
                for (j = 1; j <= k; j++) {
                    s = st[d[j]]
                    if (s == "failed" || s == "blocked" || s == "skipped") { bad = d[j]; break }
                    if (s != "done" && (d[j] in listed)) wait = 1
                }
                if (bad != "") { print "B", p, bad; st[p] = "blocked"; continue }
                if (!wait && started < max) { print "R", p; started++; st[p] = "running" }
            }
        }' "$run/status" "$build_edges" "$run/dispatch-order" "$run/crossfed"
}

# Release a package worker's result and any unfinished replacement request.
finish_worker()
{
    rm -f "$run/$1.result" "$run/$1.replace" "$run/$1.replacing" "$run/$1.reads-target"
    running=$((running - 1))
}


# Read the database and package commands once from each make context.
# Read the exact records, including empty values and trailing empty lines.
build_environment()
{
    mk -C "$PKGSRCDIR/pkgtools/pkg_install" show-vars \
        VARNAMES='NATIVE_PKG_ADD_CMD PKG_INFO CROSSTARGETSETTINGS _PKG_DBDIR PACKAGES' \
        < /dev/null > "$run/environment.tmp" || return 1
    {
        IFS= read -r real_pkg_add && IFS= read -r target_pkg_info &&
        IFS= read -r target_settings && IFS= read -r target_database &&
        IFS= read -r packages && ! IFS= read -r extra
    } < "$run/environment.tmp" || { echo 'Unexpected target build metadata' >&2; return 1; }
    [ -n "$real_pkg_add" ] && [ -n "$target_pkg_info" ] && [ -n "$packages" ] || {
        echo 'Missing target package commands or archive directory' >&2
        return 1
    }
    mk -C "$PKGSRCDIR/pkgtools/pkg_install" USE_CROSS_COMPILE=no \
        show-vars VARNAMES='_HOST_PKG_DBDIR PKG_INFO' < /dev/null > "$run/environment.tmp" || return 1
    {
        IFS= read -r native_database && IFS= read -r native_pkg_info &&
        [ -n "$native_pkg_info" ] && ! IFS= read -r extra
    } < "$run/environment.tmp" || { echo 'Unexpected native build metadata' >&2; return 1; }
    rm -f "$run/environment.tmp"
}

build()
{
    if [ "$stage_supervised" = no ]; then
        stop=0
        trap 'stop=1; : > "$state/build.lock/stop"' HUP INT TERM
    fi
    cpu_file=$state/.cross-bulk-cpus.$$
    host_cpus > "$cpu_file" || return 1
    cpus=$(cat "$cpu_file")
    rm -f "$cpu_file"
    if [ -n "$scheduler_jobs" ]; then
        workers=$scheduler_jobs
    else
        workers=$cpus
    fi
    count CROSS_BULK_JOBS "$workers"
    if [ "$workers" -gt "$cpus" ]; then
        echo "CROSS_BULK_JOBS=$workers exceeds resolved CPU capacity=$cpus" >&2
        exit 2
    fi
    # Controller-side queries are serial. Package workers get the share.
    make_jobs=1
    worker_make_jobs=$(((cpus + workers - 1) / workers))
    worker_runner=$(cd "$(dirname "$0")" && pwd -P)/cross-bulk-worker.py
    receipt_tool=$(cd "$(dirname "$0")" && pwd -P)/cross-bulk-package-receipt.py
    pending_archive_tool=$(cd "$(dirname "$0")" && pwd -P)/cross-bulk-pending-archive.py
    run=$state/run
    # Locks and results of an interrupted run; its packages are rebuilt.
    rm -rf "$run" "$state/install.lock"
    mkdir "$run"
    : > "$run/status"
    : > "$state/reuse"
    : > "$state/reuse-misses"
    case "$(cd "$run" && pwd -P)" in
        *[[:space:]]*) echo "The jobserver FIFO path must not contain whitespace: $run" >&2; return 2 ;;
    esac
    build_environment || return 1
    build_order=$state/order
    build_edges=$state/edges
    projected_binary_nodes=
    project_binary_graph || return 1
    pkg_add_wrapper "$real_pkg_add" > "$run/pkg_add"
    chmod +x "$run/pkg_add"
    stamp=$(date '+%Y%m%d%H%M%S')
    vars_cache=
    if [ "${CROSS_BULK_VARS_CACHE:-yes}" != no ]; then
        vars_cache=$state/vars
        mkdir -p "$vars_cache"
        gnu_stat=no
        ! stat -c %i / > /dev/null 2>&1 || gnu_stat=yes
        # The supervised stage adds its own control variables and shell level.
        # It uses the identity of the build that started it, as deps mode does.
        if [ "$stage_supervised" = yes ] && [ -n "${CROSS_BULK_BUILD_ENV_IDENTITY:-}" ]; then
            build_env_identity=$CROSS_BULK_BUILD_ENV_IDENTITY
        else
            unset CROSS_BULK_BUILD_ENV_IDENTITY
            build_env_identity=$(environment_identity) || build_env_identity=
            CROSS_BULK_BUILD_ENV_IDENTITY=$build_env_identity
            export CROSS_BULK_BUILD_ENV_IDENTITY
        fi
        if [ -n "$build_env_identity" ]; then
            build_vars_context="build|$BMAKE|$MAKECONF|$PKGSRCDIR|$native|$build_env_identity"
            vars_context=$build_vars_context
        else
            # An incomplete environment identity cannot safely reuse answers.
            vars_cache=
        fi
    fi
    shared_pairs_configure
    deleter_pid=
    job=0
    # The native nodes that a target package needs as a tool.
    awk '$1 ~ /@native$/ && $2 !~ /@native$/ { print $1 }' "$build_edges" | sort -u > "$run/crossfed"
    # Install prerequisites for their consumers. Only the archive build
    # needs the leaf list. A selected build installs all nodes.
    if [ "$bulk_command" = build ] && [ "$stage_supervised" = yes ]; then
        awk '$1 != $2 { needed[$1] = 1 } { node[$2] = 1 }
            END { for (n in node) if (!(n in needed)) print n }' "$build_edges" > "$run/leaves"
    fi
    # Keep the results of an earlier run, but try its failures again.
    for list_name in failed blocked; do
        [ -s "$state/$list_name" ] && mv "$state/$list_name" "$state/$list_name.$stamp"
    done
    touch "$state/done" "$state/failed" "$state/blocked" "$state/skipped" "$state/packaged"
    prior_archives=$(awk '$1 !~ /@native$/ {printf "%s ", $1}' "$state/packaged") || return 1
    packages=$packages/All
    native_packages=${packages%/All}-native
    link_launcher_args
    if [ "$stage_supervised" = no ]; then
        stage_supervise "$bulk_command" "$state/order"
        return $?
    fi
    trash_init
    if [ -n "$trash" ]; then
        deleter $$ < /dev/null > /dev/null 2>&1 &
        deleter_pid=$!
    fi
    echo "Building with $workers packages at once (selected SDK CPU capacity=$cpus)"
    echo "One jobserver shares $cpus CPUs; MAKE_JOBS=$worker_make_jobs for tools outside it"
    if [ -n "${CROSS_BULK_HOST_FIFO:-}" ]; then
        jobserver=$CROSS_BULK_HOST_FIFO
        [ -p "$jobserver" ] || return 1
        unset CROSS_BULK_HOST_FIFO
    else
        # An explicit CPU override selects a separate budget.
        jobserver=$(cd "$run" && pwd -P)/jobserver
        mkfifo -m 600 "$jobserver" || return 1
        exec 7<> "$jobserver"
        printf "%${cpus}s" '' | tr ' ' + >&7
    fi
    stats_tool=${host_python%/*/*}/bin/ccache
    stats_dir=${EMBERBSD_CACHE_ROOT:-${host_python%/*/*}/var/cache}/ccache
    if [ -x "$stats_tool" ]; then
        CCACHE_DIR=$stats_dir "$stats_tool" --print-stats > "$run/ccache.before" 2>/dev/null || :
    fi
    dispatch_order > "$run/dispatch-order" || return 1
    stop=0
    stop_status=143
    trap 'stop=1' TERM INT HUP
    running=0
    worker_pids=
    parked=0
    changed=1
    prefix_deferred=no
    retried_prefix=no
    poll_delay=0.05
    while :; do
        tick=
        for res in "$run"/*.result; do
            [ -f "$res" ] || continue
            set -f
            set -- $(sed -n 1p "$res")
            set +f
            what=$1 path=$2
            shift 2
            case "$what" in
                packaged|archive-current|signed-current)
                    state_path_row "$state/packaged" "$path" "$path $*" || return 1
                    if [ -s "$state/package-failed" ]; then
                        state_path_row "$state/package-failed" "$path" || return 1
                    fi
                    if [ "$what" = packaged ]; then
                        rm -f "$res"
                        continue
                    fi
                    state_path_row "$state/done" "$path" "$path $*" || return 1
                    echo "$path done" >> "$run/status"
                    ;;
                built) echo "$path $*" >> "$state/done"; echo "$path done" >> "$run/status" ;;
                done) echo "$path done" >> "$run/status" ;;
                deferred) echo "$path deferred" >> "$run/status"; prefix_deferred=yes ;;
                skipped) echo "$path $*" >> "$state/skipped"; echo "$path skipped" >> "$run/status" ;;
                *)
                    case "${1:-}" in
                        package-archive|package-hash|archive-integrity)
                            state_path_row "$state/packaged" "$path" || return 1
                            state_path_row "$state/package-failed" "$path" "$path $1" || return 1 ;;
                    esac
                    echo "$path $*" >> "$state/failed"
                    echo "$path failed" >> "$run/status"
                    worker_key=$(echo "$path" | tr / _)
                    echo "Package worker log: $state/logs/$worker_key.worker.log" >&2
                    ;;
            esac
            case "$what" in
                built|done|archive-current|signed-current) echo "$path $what" >> "$state/reuse" ;;
            esac
            res=${res%.result}
            res_key=${res##*/}
            finish_worker "$res_key"
            remaining_workers=
            for worker in $worker_pids; do
                if [ "${worker%%:*}" = "$res_key" ]; then
                    [ -n "$tick" ] || worker_clock
                    started=${worker%:*}
                    elapsed=$((tick - ${started#*:}))
                    [ "$elapsed" -ge 0 ] || elapsed=0
                    printf 'Package time: %s %s %ss\n' "$path" "$what" "$elapsed"
                else
                    remaining_workers="$remaining_workers $worker"
                fi
            done
            worker_pids=$remaining_workers
            changed=1
            poll_delay=0.05
        done
        # A terminated worker, or a full filesystem, can leave no result.
        # Keep PIDs in memory so recovery itself does not require disk space.
        if [ "$poll_delay" = 1 ] || [ "$stop" = 1 ]; then
            remaining_workers=
            for worker in $worker_pids; do
                worker_key=${worker%%:*}
                worker_pid=${worker##*:}
                if kill -0 "$worker_pid" 2>/dev/null || [ -f "$run/$worker_key.result" ]; then
                    remaining_workers="$remaining_workers $worker"
                else
                    echo "Package worker $worker_key exited without a result; resume the build" >&2
                    finish_worker "$worker_key"
                    stop=1 stop_status=1
                fi
            done
            worker_pids=$remaining_workers
        fi
        previous_parked=$parked
        replacement_window || return 1
        # A worker waiting for pkg_add -U does no work. Its slot can run
        # a native job that does not read the target installation. The
        # active installer and all readers still count against the budget.
        if [ "$parked" -gt "$previous_parked" ]; then changed=1; fi
        available=$((workers - running + parked))
        if [ "$stop" = 0 ] && [ -f "$state/build.lock/stop" ]; then
            # The owner reports the signal after the supervisor confirms this drain.
            stop=1 stop_status=0
        fi
        if [ "$stop" = 1 ]; then
            [ "$running" -gt 0 ] || {
                echo 'Stopped; the running packages finished' >&2
                trap - TERM INT HUP
                stop_deleter
                wait || :
                state_lock_release_safe=yes
                return "$stop_status"
            }
        elif [ "$changed" = 1 ] && [ "$available" -gt 0 ] && [ "$dispatch" != none ]; then
            changed=0
            ready "$available" > "$run/ready"
            if [ -n "$binary_selection_file" ]; then
                # Recompute the ready frontier after satisfying verified nodes,
                # before starting the remaining source builds.
                binary_progress=no
                while read -r kind path dep; do
                    if [ "$kind" = R ] && ready_binary "$path"; then
                        echo "$path done" >> "$run/status"
                        echo "$path done" >> "$state/reuse"
                        binary_progress=yes
                    fi
                done < "$run/ready"
                if [ "$binary_progress" = yes ]; then changed=1; continue; fi
            fi
            while read -r kind path dep; do
                if [ "$kind" = B ]; then
                    echo "$path $dep" >> "$state/blocked"
                    echo "$path blocked" >> "$run/status"
                    changed=1
                    poll_delay=0.05
                else
                    # Remove a previous receipt before this worker can replace its archive.
                    budget_key=$(echo "$path" | tr / _)
                    if [ -f "$run/$budget_key.retry-archive" ]; then
                        : # Registration will reuse this worker's receipt.
                    elif [ -f "$run/$budget_key.archive" ]; then
                        state_path_row "$state/packaged" "$path" || return 1
                        rm "$run/$budget_key.archive" || return 1
                    else
                        case " $prior_archives" in
                            *" $path "*) state_path_row "$state/packaged" "$path" || return 1 ;;
                        esac
                    fi
                    case "$path" in
                        *@native)
                            if grep -qFx "$path" "$run/crossfed"; then
                                : > "$run/$budget_key.reads-target"
                            fi ;;
                    esac
                    echo "$path running" >> "$run/status"
                    running=$((running + 1))
                    job=$((job + 1))
                    worker_log=$state/logs/$budget_key.worker.log
                    : > "$worker_log"
                    [ -n "$tick" ] || worker_clock
                    # Without errexit: every package reports a result.
                    # The scheduler may take the result at once, so the
                    # check is a flag, not the file; build_one changes $path.
                    state_lock_release_safe=no
                    (
                        set +e
                        # The recipes name the shared jobserver FIFO the worker budget.
                        EMBERBSD_BULK_WORKER_BUDGET=$jobserver
                        EMBERBSD_BULK_WORKER_RUNNER=$worker_runner
                        EMBERBSD_BULK_WORKER_CAPACITY=$cpus
                        export EMBERBSD_BULK_WORKER_BUDGET EMBERBSD_BULK_WORKER_RUNNER EMBERBSD_BULK_WORKER_CAPACITY
                        make_jobs=$worker_make_jobs
                        node=$path
                        reported=
                        package_only=no
                        if [ "$bulk_command" = build ] && grep -qFx "$node" "$run/leaves"; then
                            package_only=yes
                        fi
                        trap '[ -n "$reported" ] || result "$budget_key" "failed $node build"' EXIT
                        build_one "$node"
                    ) < /dev/null > "$worker_log" 2>&1 &
                    worker_pids="$worker_pids $budget_key:$tick:$!"
                    poll_delay=0.05
                fi
            done < "$run/ready"
        fi
        if [ "$running" -eq 0 ] && [ "$changed" != 1 ]; then
            if [ "$prefix_deferred" = yes ] && [ "$retried_prefix" = no ]; then
                # Independent nodes have finished. Retry the installations once.
                # Another controller can hold its own reader until we return.
                prefix_deferred=no
                "$host_python" -B -E -S "$(dirname "$0")/cross-bulk-prefix-retries.py" \
                    "$sdk_source" "$run" > "$run/prefix-retries" || {
                    case $? in 75) prefix_deferred=yes ;; *) return 1 ;; esac
                }
                while read -r node _; do
                    retry_key=$(echo "$node" | tr / _)
                    if [ -f "$run/$retry_key.archive" ]; then
                        mv "$run/$retry_key.pkg-add.busy" "$run/$retry_key.retry-archive" || return 1
                    fi
                    rm -f "$run/$retry_key.pkg-add.busy" "$run/$retry_key.pkg-add.returned-75"
                done < "$run/prefix-retries"
                cat "$run/prefix-retries" >> "$run/status"
                retried_prefix=yes changed=1
                continue
            fi
            break
        fi
        # Poll promptly after progress, then back off while workers keep running.
        sleep "$poll_delay"
        case "$poll_delay" in
            0.05) poll_delay=0.1 ;;
            0.1) poll_delay=0.2 ;;
            0.2) poll_delay=0.4 ;;
            0.4) poll_delay=0.8 ;;
            *) poll_delay=1 ;;
        esac
    done
    trap - TERM INT HUP
    stop_deleter
    wait || :
    drain_trash
    state_lock_release_safe=yes
    awk '{ count[$2]++ }
        END { printf "Packages: installed=%d local=%d signed=%d built=%d\n",
            count["done"], count["archive-current"], count["signed-current"], count["built"] }' "$state/reuse"
    if [ -s "$run/ccache.before" ] &&
        CCACHE_DIR=$stats_dir "$stats_tool" --print-stats > "$run/ccache.after" 2>/dev/null; then
        awk '$1 == "direct_cache_hit" || $1 == "preprocessed_cache_hit" || $1 == "cache_miss" {
                delta[$1] += (FILENAME == ARGV[1] ? -1 : 1) * $2 }
            END { hits = delta["direct_cache_hit"] + delta["preprocessed_cache_hit"]
                if (hits >= 0 && delta["cache_miss"] >= 0)
                    printf "ccache (shared): hits=%d misses=%d\n", hits, delta["cache_miss"]
            }' "$run/ccache.before" "$run/ccache.after"
    fi
    awk '{ printf "%s: local=%s S3=%s", $1, $2, $3
        for (i=4; i<=NF; i++) printf " %s", $i
        print "" }' "$state/reuse-misses"
    failed=no
    [ ! -s "$state/failed" ] || failed=yes
    [ ! -s "$state/blocked" ] || failed=yes
    rm -rf "$run"
    [ "$failed" = no ] || return 1
    if [ "$prefix_deferred" = yes ]; then
        echo 'Package database busy; resume the saved order after the other build releases its prefix' >&2
        return 75
    fi
    return 0
}

# The deleter stops with the build (a tree it is removing is finished);
# the next build removes the rest.
stop_deleter()
{
    [ -n "$deleter_pid" ] || return 0
    kill "$deleter_pid" 2> /dev/null || :
    wait "$deleter_pid" 2> /dev/null || :
    deleter_pid=
}

# A build that ran to its end empties the trash before it returns, so the
# workdirs retired by its last packages do not stay on disk until the next
# build; a stopped build leaves them to the next one.
drain_trash()
{
    [ -n "$trash" ] || return 0
    (set +e; trash_lowprio; trash_pass) < /dev/null > /dev/null 2>&1 || :
}

run_bulk()
{
    if [ "$mode" = deps ] && [ -n "${CROSS_BULK_NATIVE:-}" ]; then
        native=$CROSS_BULK_NATIVE
    else
        native=$(refresh_native_tools "$BMAKE") || {
            echo 'The native host prefix selection failed verification' >&2
            exit 2
        }
    fi
    unset CROSS_BULK_NATIVE
    [ -n "$native" ] || { echo 'The MAKECONF has no native host prefix selection' >&2; exit 2; }

    case "$mode" in
        order) order ;;
        selected-order) selected_order ;;
        selected-build) selected_build ;;
        deps)
            native_info
            case "$list" in
                *'|'*) key=${list%%\|*}; path=${list#*\|} ;;
                *) key=$(echo "$list" | tr / _); path=$list ;;
            esac
            if [ -n "${CROSS_BULK_VARS_CONTEXT:-}" ] &&
                [ "${CROSS_BULK_VARS_CACHE:-yes}" != no ]; then
                vars_cache=$(dirname "$state")/vars
                mkdir -p "$vars_cache"
                case "$path" in *@native) vars_context="$CROSS_BULK_VARS_CONTEXT|native" ;; *) vars_context="$CROSS_BULK_VARS_CONTEXT|target" ;; esac
            fi
            node_deps "$path" > "$state/$key.tmp" 2> "$state/$key.err" &&
                mv "$state/$key.tmp" "$state/$key.deps" ;;
        fetch) fetch ;;
        build) build ;;
        package|package-install|patch-refresh|buildlink-refresh) package_install_one ;;
        *) echo "Unknown mode: $mode" >&2; exit 2 ;;
    esac
}

pkgsrc_path=$(CDPATH= cd -P "$PKGSRCDIR" && pwd -P)
stage_tree=${pkgsrc_path%/*}
stage_tree=${stage_tree:-/}
stage_name=${stage_tree##*/}
# A pruned ROOT/FINGERPRINT/pkgsrc must never enter the plain-tree path.
keyed_stage=no
case "$stage_name" in
    *[!0123456789abcdef]*) ;;
    *) if [ "${#stage_name}" -eq 64 ] && [ "${pkgsrc_path##*/}" = pkgsrc ]; then keyed_stage=yes; fi ;;
esac
if [ -n "$retire_stage" ] && [ "$keyed_stage" != yes ]; then
    echo 'CROSS_BULK_RETIRE_STAGE requires a fingerprinted PKGSRCDIR' >&2
    exit 2
fi
if [ "$keyed_stage" = yes ] || [ -f "$stage_tree/pkgsrc-export.json" ]; then
    # A deps worker already has the controller's verified native selection.
    # It also inherits the controller's selected SDK Python. Keep the export
    # lock check in each child, but do not ask bmake to select that Python again.
    stage_native=
    if [ "$mode" = deps ]; then stage_native=${CROSS_BULK_NATIVE:-}; fi
    stage_tool=$(cd "$(dirname "$0")" && pwd -P)/pkgsrc-export-stage.py
    # Open descriptor 8 on the group so mksh passes it to the lock helper
    # and to the workers. With a separate exec redirection it is close-on-exec.
    {
        stage_host_python=$stage_python_context
        if [ -z "$stage_host_python" ]; then
            stage_metadata=$("$BMAKE" -C "$PKGSRCDIR/pkgtools/pkg_install" \
                ${stage_native:+"EMBERBSD_NATIVE_TOOLSET_VERIFIED=$stage_native"} \
                show-vars VARNAMES='EMBERBSD_HOST_PYTHON EMBERBSD_SDK_SOURCE' < /dev/null) &&
                [ "$(printf '%s\n' "$stage_metadata" | wc -l | tr -d ' ')" = 2 ] || {
                echo 'Cannot read selected SDK metadata for the pkgsrc export stage' >&2; exit 2; }
            stage_host_python=$(printf '%s\n' "$stage_metadata" | sed -n 1p)
            sdk_source=$(printf '%s\n' "$stage_metadata" | sed -n 2p)
            host_python=$stage_host_python
        fi
        case "$stage_host_python" in /*) ;; *) echo 'EMBERBSD_HOST_PYTHON is not an absolute selected tool path' >&2; exit 2 ;; esac
        stage_python=$stage_host_python
        export CROSS_BULK_STAGE_HOST_PYTHON=$stage_host_python
        [ -z "${host_python:-}" ] || [ "$host_python" = "$stage_host_python" ] || {
            echo 'The staged host Python differs from the selected host Python' >&2; exit 2; }
        if [ -n "${sdk_source:-}" ]; then
            case "$sdk_source" in /*) ;; *) echo 'EMBERBSD_SDK_SOURCE is not absolute' >&2; exit 2 ;; esac
        fi
        "$stage_python" -B "$stage_tool" hold-fd 8 &&
            [ -f "$stage_tree/pkgsrc-export.json" ] || {
            echo "Cannot hold the pkgsrc export stage $stage_tree" >&2; exit 2; }
        run_bulk
        if [ -n "$retire_stage" ] && [ "$stage_supervised" = no ]; then
            # The supervisor has drained. Do not start cleanup after cancellation.
            trap 'exit 143' HUP INT TERM
            [ "${stop:-0}" = 0 ] && [ ! -f "$state/build.lock/stop" ] || exit 143
            "$stage_python" -B "$stage_tool" retire "$stage_tree" "$retire_stage" >&2
        fi
    } 8>> "${stage_tree%/*}/.lock-$stage_name"
else
    run_bulk
fi
