#!/bin/sh
# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
# First acquisition uses macOS services; later operations use the installed SDK.
set -eu
LC_ALL=C; export LC_ALL

fail() { echo "install-sdk: $*" >&2; exit 1; }
[ "$#" -le 1 ] || fail "usage: sh install-sdk.sh [/absolute/new/sdk-directory]"
if [ "$#" -eq 1 ]; then
    destination=$1
else
    [ -n "${HOME:-}" ] || fail "set HOME or select an absolute SDK directory"
    destination=${HOME%/}/EmberSDK
fi
case "$destination" in /*) ;; *) fail "select an absolute SDK directory" ;; esac
case "$destination" in *[!A-Za-z0-9_./-]*) fail "Ports requires a path without spaces or shell metacharacters" ;; esac
[ "$(/usr/bin/id -u)" -ne 0 ] || fail "run this installer as the SDK owner, never as root"
destination_precreated=no
if [ -e "$destination" ] || [ -L "$destination" ]; then
    [ ! -L "$destination" ] && [ -d "$destination" ] || fail "destination exists and is not a real directory"
    owner=$(/usr/bin/stat -f %u "$destination")
    [ "$owner" = "$(/usr/bin/id -u)" ] || fail "precreated destination must be owned by the current user"
    [ -w "$destination" ] || fail "precreated destination must be writable by the current user"
    mode=$(/usr/bin/stat -f %Lp "$destination")
    [ "$((0$mode & 0022))" -eq 0 ] || fail "precreated destination must not be group- or world-writable"
    [ -z "$(/bin/ls -A "$destination")" ] || fail "destination is not empty; use its ember-sdk client"
    destination_precreated=yes
fi
[ "$(/usr/bin/uname -s)/$(/usr/bin/uname -m)" = Darwin/arm64 ] || fail "this binary bootstrap supports macOS arm64; for Linux use https://github.com/oxtech-ember/EmberBSD-SDK/blob/main/docs/linux-bootstrap.md"
major=$(/usr/bin/sw_vers -productVersion); major=${major%%.*}
[ "$major" -ge 27 ] || fail "this published bootstrap requires macOS 27 or newer"
parent=${destination%/*}; [ -n "$parent" ] || parent=/
[ -d "$parent" ] || fail "destination parent does not exist"
parent=$(CDPATH= cd -- "$parent" && pwd -P)
destination=$parent/${destination##*/}
if [ "$destination_precreated" = yes ]; then
    temporary=$(/usr/bin/mktemp -d "$destination/.ember-install.XXXXXX")
else
    temporary=$(/usr/bin/mktemp -d "$parent/.ember-install.XXXXXX")
fi
trap '/bin/rm -rf "$temporary"' EXIT HUP INT TERM
base=https://emberbsd-pkg.oxteam.me
get() {
    url=$1 output=$2
    shift 2
    /usr/bin/curl --fail --location --proto '=https' --proto-redir '=https' \
        --connect-timeout 15 --max-time 600 --retry 3 --retry-delay 2 \
        --retry-max-time 900 --silent --show-error "$@" "$url" -o "$output"
}
get_archive() {
    # A proxy may close a long successful response before its last byte.
    # Only resume the private partial archive. check_file verifies the complete
    # file against signed metadata before tar reads it.
    if get "$1" "$2"; then
        # Some curl builds report a partial response but exit successfully
        # with --retry. Resume only when the signed size shows a short file.
        received=$(/usr/bin/wc -c < "$2") || return 1
        [ "$received" -lt "$3" ] || return 0
        status=18
    else
        status=$?
    fi
    for attempt in 1 2 3; do
        case "$status" in
            18|28|56|92) [ -s "$2" ] || return "$status" ;;
            33) /bin/rm -f "$2" ;;  # The server did not support the byte range.
            *) return "$status" ;;
        esac
        if get "$1" "$2" --continue-at - --retry 0; then return 0; else status=$?; fi
    done
    return "$status"
}
field() { /usr/bin/plutil -extract "$2" raw -o - "$1"; }
# A signed bootstrap can predate client-side package trust setup.
# Bind the setting with the other indexed files, including on later moves.
seed_package_trust() {
    for item in etc etc/pkg_install.conf etc/emberbsd-release-root.pem; do
        [ ! -L "$1/$item" ] || fail "unsafe bootstrap path: $item"
        [ "$item" = etc ] || [ ! -e "$1/$item" ] || [ -f "$1/$item" ] || fail "unsafe bootstrap path: $item"
    done
    [ ! -f "$1/etc/pkg_install.conf" ] || return 0
    /bin/mkdir -p "$1/etc"
    manifest=$1/share/emberbsd/bootstrap.json
    old_prefix=$(field "$manifest" prefix)
    (set -C
     /usr/bin/openssl x509 -in "$2" -outform PEM > "$1/etc/emberbsd-release-root.pem"
     printf 'CERTIFICATE_ANCHOR_PKGS=%s/etc/emberbsd-release-root.pem\n' "$old_prefix" > "$1/etc/pkg_install.conf")
    /usr/bin/plutil -insert text_files.0 -string etc/pkg_install.conf "$manifest"
}
bootstrap_index() {
    /usr/bin/osascript -l JavaScript - "$1" <<'JAVASCRIPT'
ObjC.import('Foundation');
function run(args) {
    const data = $.NSString.stringWithContentsOfFileEncodingError(args[0], $.NSUTF8StringEncoding, null);
    const artifacts = JSON.parse(ObjC.unwrap(data)).artifacts;
    if (!Array.isArray(artifacts)) throw Error('invalid release artifact list');
    let selected = -1;
    for (const [index, artifact] of artifacts.entries()) {
        const host = artifact.host;
        if (artifact.kind !== 'bootstrap' || !host || host.os !== 'Darwin' ||
            host.arch !== 'arm64' || host.abi !== 'macos-27.0' || host.runtime !== 'libSystem' ||
            typeof artifact.path !== 'string' || !artifact.path.endsWith('.tar.gz')) continue;
        if (selected !== -1) throw Error('ambiguous bootstrap selection');
        selected = index;
    }
    if (selected === -1) throw Error('current has no self-contained bootstrap for this host');
    return String(selected);
}
JAVASCRIPT
}
verify() {
    /usr/bin/openssl cms -verify -binary -inform DER -in "$1" -CAfile "$temporary/root.pem" \
        -CApath "$temporary/empty-ca" -purpose smimesign -verify_depth 1 -x509_strict -check_ss_sig \
        -signer "$temporary/signer.pem" -out "$2" 2>"$temporary/verify.log" || {
        /bin/cat "$temporary/verify.log" >&2; fail "release signature verification failed";
    }
    [ "$(/usr/bin/grep -c '^-----BEGIN CERTIFICATE-----$' "$temporary/signer.pem")" = 1 ] || fail "expected one release signer"
    /usr/bin/openssl x509 -in "$temporary/signer.pem" -text -noout > "$temporary/signer.txt"
    # LibreSSL has no auth_level switch. The initial RSA-3072/SHA256 profile
    # meets the client's level-2 requirement without allowing a weaker signer.
    /usr/bin/grep -q 'Public-Key: (3072 bit)' "$temporary/signer.txt" || fail "unsupported release key profile"
    /usr/bin/grep -q 'Signature Algorithm: sha256WithRSAEncryption' "$temporary/signer.txt" || fail "unsupported release certificate signature"
    profile=$(/usr/bin/awk '
      /X509v3 Basic Constraints:/ { getline; gsub(/^[ \t]+|[ \t]+$/, ""); print "BC=" $0 }
      /X509v3 Key Usage:/ { getline; gsub(/^[ \t]+|[ \t]+$/, ""); print "KU=" $0 }
      /X509v3 Extended Key Usage:/ { getline; gsub(/^[ \t]+|[ \t]+$/, ""); print "EKU=" $0 }
    ' "$temporary/signer.txt" | /usr/bin/sort)
    [ "$profile" = 'BC=CA:FALSE
EKU=Code Signing, E-mail Protection
KU=Digital Signature' ] || fail "certificate is not an EmberBSD release signer"
}
check_file() {
    [ "$(/usr/bin/stat -f %z "$1")" = "$2" ] || fail "download size differs from the signed manifest"
    actual=$(/usr/bin/shasum -a 256 "$1"); actual=${actual%% *}
    [ "$actual" = "$3" ] || fail "download checksum differs from the signed manifest"
}

# The fingerprint pins the repository's public signing root before execution.
get https://raw.githubusercontent.com/oxtech-ember/EmberBSD-SDK/main/trust/emberbsd-release-root.pem "$temporary/root.pem"
fingerprint=$(/usr/bin/openssl x509 -in "$temporary/root.pem" -noout -fingerprint -sha256)
[ "${fingerprint#*=}" = D5:BF:B3:64:48:44:A5:3E:B8:37:92:98:52:8C:B4:9C:4A:81:0B:E3:B4:B7:E2:6B:54:2A:BA:72:BE:46:1B:0C ] || fail "unexpected EmberBSD trust root"
/bin/mkdir "$temporary/empty-ca"
get "$base/current.p7m" "$temporary/current.p7m"
verify "$temporary/current.p7m" "$temporary/current.json"
[ "$(field "$temporary/current.json" schema)" = emberbsd.channel.v2 ] || fail "unsupported current format"
[ "$(field "$temporary/current.json" channel)" = current ] || fail "unexpected channel"
now=$(/bin/date +%s)
[ "$(field "$temporary/current.json" issued_at)" -le "$now" ] && \
    [ "$now" -lt "$(field "$temporary/current.json" expires_at)" ] || fail "current is not valid at this time"
release=$(field "$temporary/current.json" release.path)
case "$release" in current/metadata/*/release.p7m) ;; *) fail "invalid release path" ;; esac
get "$base/$release" "$temporary/release.p7m"
check_file "$temporary/release.p7m" "$(field "$temporary/current.json" release.size)" "$(field "$temporary/current.json" release.sha256)"
verify "$temporary/release.p7m" "$temporary/release.json"
[ "$(field "$temporary/release.json" schema)" = emberbsd.release.v1 ] || fail "unsupported release format"
[ "$(field "$temporary/release.json" release_id)" = "$(field "$temporary/current.json" release.id)" ] || fail "release identity differs"
selected=$(bootstrap_index "$temporary/release.json") || fail "cannot select the bootstrap archive"
path=$(field "$temporary/release.json" "artifacts.$selected.path")
case "$path" in /*|*../*) fail "invalid bootstrap path" ;; esac
archive_size=$(field "$temporary/release.json" "artifacts.$selected.size")
get_archive "$base/current/host/darwin-arm64/${path##*/}" "$temporary/sdk.tar.gz" "$archive_size"
check_file "$temporary/sdk.tar.gz" "$archive_size" "$(field "$temporary/release.json" "artifacts.$selected.sha256")"
/bin/mkdir "$temporary/unpack"
/usr/bin/tar -xzf "$temporary/sdk.tar.gz" -C "$temporary/unpack"
[ -x "$temporary/unpack/ember-sdk/bin/ember-sdk" ] || fail "bootstrap has no SDK launcher"
payload=$temporary/unpack/ember-sdk
seed_package_trust "$payload" "$temporary/root.pem"
if [ "$destination_precreated" = yes ]; then
    for item in "$payload"/* "$payload"/.[!.]* "$payload"/..?*; do
        [ -e "$item" ] || [ -L "$item" ] || continue
        /bin/mv -n "$item" "$destination/"
        [ ! -e "$item" ] && [ ! -L "$item" ] || fail "destination changed during installation"
    done
else
    /bin/mv "$temporary/unpack/ember-sdk" "$destination"
fi
"$destination/bin/ember-sdk" --help >/dev/null
echo "SDK installed: $destination/bin/ember-sdk"
echo "Application commands: $destination/bin/ember-sdk app --help"
echo "List components: $destination/bin/ember-sdk list"
