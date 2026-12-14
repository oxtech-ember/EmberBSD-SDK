# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Run an application on an explicitly selected EmberBSD device over SSH."""

import hashlib
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import tempfile


_BLOCK = 64 * 1024
_SSH_OPTIONS = (
    '-o', 'BatchMode=yes', '-o', 'PasswordAuthentication=no',
    '-o', 'KbdInteractiveAuthentication=no', '-o', 'StrictHostKeyChecking=yes',
    '-o', 'ClearAllForwardings=yes', '-o', 'ForwardAgent=no',
    '-o', 'PermitLocalCommand=no', '-o', 'ControlMaster=auto', '-o', 'ControlPersist=60',
)
_CACHE_SETUP = r'''
set -eu
umask 077
digest=$1
size=$2
shift 2
uid=$(id -u)
home=${EMBERBSD_DEVICE_CACHE_PARENT:-${HOME:?SSH did not set HOME}}
case $home in /*) ;; *) echo "ember-sdk: device HOME is not absolute" >&2; exit 70 ;; esac
[ -d "$home" ] && [ ! -L "$home" ] || { echo "ember-sdk: unsafe device HOME" >&2; exit 70; }
[ "$(stat -f %u "$home")" = "$uid" ] || { echo "ember-sdk: device HOME has another owner" >&2; exit 70; }
root=$home/.ember-apps
if [ ! -e "$root" ] && [ ! -L "$root" ]; then mkdir -m 700 "$root" 2>/dev/null || :; fi
[ -d "$root" ] && [ ! -L "$root" ] || { echo "ember-sdk: unsafe application cache" >&2; exit 70; }
[ "$(stat -f %u "$root")" = "$uid" ] && [ "$(stat -f %Lp "$root")" = 700 ] || {
    echo "ember-sdk: application cache must be owned by this user with mode 700" >&2
    exit 70
}
lock=$root/.lock
locked=no
lock_pid=
lock_time=
owner_tmp=
tmp=
patch=
lease=
cleanup() {
    [ -z "$patch" ] || rm -f "$patch"
    [ -z "$tmp" ] || rm -f "$tmp"
    [ -z "$lease" ] || rm -f "$lease"
    [ -z "$owner_tmp" ] || rm -f "$owner_tmp"
    if [ "$locked" = yes ]; then
        if [ -f "$lock/owner" ] && [ ! -L "$lock/owner" ] &&
            [ "$(cat "$lock/owner" 2>/dev/null)" = "$lock_pid|$lock_time" ]; then
            rm -f "$lock/owner"
        fi
        exec 9<&-
    fi
}
trap cleanup EXIT
acquire() {
    if [ ! -e "$lock" ] && [ ! -L "$lock" ]; then mkdir -m 700 "$lock" 2>/dev/null || :; fi
    [ -d "$lock" ] && [ ! -L "$lock" ] &&
        [ "$(stat -f %u "$lock")" = "$uid" ] &&
        [ "$(stat -f %Lp "$lock")" = 700 ] || {
            echo "ember-sdk: unsafe application cache lock" >&2
            return 1
        }
    exec 9< "$lock" || { echo "ember-sdk: cannot open application cache lock" >&2; return 1; }
    # Keep the directory descriptor open after flock exits; the lock follows this open file description.
    # NetBSD sh closes extra descriptors on exec. Duplicate this one onto stdin.
    flock -x -w 30 0 <&9 || {
        exec 9<&-
        echo "ember-sdk: application cache is busy" >&2
        return 1
    }
    locked=yes
    lock_pid=$$
    lock_time=$(date +%s) || return 1
    owner_tmp=$lock/.owner.$lock_pid.$lock_time
    printf '%s|%s\n' "$lock_pid" "$lock_time" > "$owner_tmp" || return 1
    mv -f "$owner_tmp" "$lock/owner" || return 1
    owner_tmp=
}
release() {
    if [ "$locked" = yes ]; then
        if [ -f "$lock/owner" ] && [ "$(cat "$lock/owner" 2>/dev/null)" = "$lock_pid|$lock_time" ]; then
            rm -f "$lock/owner"
        else
            echo "ember-sdk: application cache lock ownership changed" >&2
        fi
        exec 9<&-
        locked=no
    fi
}
verify_entry() {
    candidate=$1
    expected=$2
    links=$3
    [ -f "$candidate" ] && [ ! -L "$candidate" ] || return 1
    [ "$(stat -f %u "$candidate")" = "$uid" ] || return 1
    [ "$(stat -f %Lp "$candidate")" = 700 ] || return 1
    [ "$(stat -f %l "$candidate")" = "$links" ] || return 1
    [ "$(sha256 -q "$candidate")" = "$expected" ] || return 1
}
'''


def _device_name(device):
    if (not isinstance(device, str) or not device or device.startswith('-') or
            any(ord(char) < 33 or ord(char) == 127 for char in device)):
        raise ValueError('device must be an explicit SSH host or user@host')
    return device


def _arguments(arguments):
    if not isinstance(arguments, list) or any(not isinstance(arg, str) or '\0' in arg for arg in arguments):
        raise ValueError('application arguments must be strings without NUL bytes')
    return arguments


def _file(path, label):
    path = Path(path)
    if not path.is_file():
        raise ValueError(f'{label} is not a regular file: {path}')
    return path.resolve()


def _inside(path, root):
    try:
        path.resolve().relative_to(root)
        return True
    except ValueError:
        return False


def _ssh_program(host_prefix):
    """Use an SSH client from the selected prefix, then the host OpenSSH client."""
    prefix = Path(host_prefix).resolve()
    for candidate in (prefix / 'bin/ssh', prefix / 'gnu/bin/ssh'):
        if _inside(candidate, prefix) and candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    program = shutil.which('ssh')
    if program is None:
        raise RuntimeError('OpenSSH client is unavailable in host_prefix and PATH')
    return program


def _tool(host_prefix, name):
    prefix = Path(host_prefix).resolve()
    for candidate in (prefix / 'bin' / name, prefix / 'gnu/bin' / name):
        if _inside(candidate, prefix) and candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise RuntimeError(f'{name} is not installed in host_prefix: {prefix}')


def _control_directory():
    """Return a short, per-user directory for private OpenSSH control sockets."""
    directory = Path('/tmp').resolve() / f'emberbsd-ssh-{os.getuid()}'
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError:
        pass
    info = directory.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or
            stat.S_IMODE(info.st_mode) != 0o700):
        raise RuntimeError(f'unsafe SSH control directory: {directory}')
    return directory


def _control_path(device):
    identity = f'{os.getuid()}\0{device}'.encode('utf-8')
    path = _control_directory() / ('c' + hashlib.sha256(identity).hexdigest()[:32])
    if len(os.fsencode(path)) >= 96:
        raise RuntimeError('SSH control socket path is too long')
    return str(path)


def _ssh_command(ssh, device, remote_words, control_path):
    parent = os.environ.get('EMBERBSD_DEVICE_CACHE_PARENT')
    if parent:
        if not Path(parent).is_absolute() or '..' in Path(parent).parts or '\n' in parent:
            raise ValueError('EMBERBSD_DEVICE_CACHE_PARENT must be an absolute directory')
        remote_words = ['env', 'EMBERBSD_DEVICE_CACHE_PARENT=' + parent, *remote_words]
    return [ssh, '-T', *_SSH_OPTIONS, '-o', f'ControlPath={control_path}',
            '--', device, shlex.join(remote_words)]


def _capture(command, *, input_data=None):
    return subprocess.run(command, input=input_data, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, check=False)


def _remote_probe(ssh, device, control_path, digest, size):
    script = _CACHE_SETUP + r'''
acquire || exit 75
target=$root/$digest
if [ -e "$target" ] || [ -L "$target" ]; then
    verify_entry "$target" "$digest" 1 || { echo "ember-sdk: existing cache entry is unsafe or corrupt" >&2; exit 74; }
    printf 'HIT\n'
    release
    exit 0
fi
printf 'MISS\n'
release
exit 42
'''
    return _capture(_ssh_command(ssh, device, ['sh', '-c', script, 'ember-app', digest,
                                               str(size)], control_path), input_data=b'')


def _upload(ssh, device, control_path, executable, digest, size, delta=None):
    script = _CACHE_SETUP + r'''
acquire || exit 75
target=$root/$digest
tmp=$(mktemp "$root/.upload.XXXXXXXX")
if [ "$#" = 0 ]; then
    head -c "$size" > "$tmp"
else
    base=$1
    block=$2
    shift 2
    # A concurrent run can evict the previous entry after the probe.
    if ! verify_entry "$root/$base" "$base" 1; then
        cat >/dev/null
        printf 'NOBASE\n'
        exit 42
    fi
    head -c "$size" "$root/$base" > "$tmp"
    patch=$(mktemp "$root/.patch.XXXXXXXX")
    cat > "$patch"
    offset=0
    while [ "$#" -gt 0 ]; do
        dd if="$patch" of="$tmp" bs="$block" skip="$offset" seek="$1" count="$2" conv=notrunc 2>/dev/null
        offset=$((offset + $2))
        shift 2
    done
fi
[ "$(stat -f %z "$tmp")" = "$size" ] || { echo "ember-sdk: incomplete application upload" >&2; exit 74; }
[ "$(sha256 -q "$tmp")" = "$digest" ] || { echo "ember-sdk: application upload hash mismatch" >&2; exit 74; }
chmod 700 "$tmp"
if [ ! -e "$target" ] && [ ! -L "$target" ]; then ln "$tmp" "$target" || :; fi
rm -f "$tmp"
tmp=
verify_entry "$target" "$digest" 1 || { echo "ember-sdk: cache entry changed during upload" >&2; exit 74; }
release
'''
    extra = []
    with executable.open('rb') as source, tempfile.SpooledTemporaryFile(max_size=2**20) as payload:
        stream = source
        if delta is not None:
            base, ranges = delta
            extra = [base, str(_BLOCK)]
            for start, count in ranges:
                extra.extend((str(start), str(count)))
                source.seek(start * _BLOCK)
                for _ in range(count):
                    payload.write(source.read(_BLOCK))
            payload.seek(0)
            stream = payload
        result = subprocess.run(_ssh_command(ssh, device,
            ['sh', '-c', script, 'ember-app', digest, str(size), *extra], control_path),
            stdin=stream, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    if delta is not None and result.returncode == 42 and result.stdout == b'NOBASE\n':
        return _upload(ssh, device, control_path, executable, digest, size)
    if result.returncode:
        detail = result.stderr.decode('utf-8', 'replace').strip()
        suffix = f': {detail}' if detail else ''
        raise RuntimeError(f'could not deliver application to {device} (ssh exit {result.returncode}){suffix}')


def _prune_script():
    return r'''
prune() {
    set -- "$root"/*
    [ "$#" -gt 5 ] || return 0
    list=$(mktemp "$root/.retention.XXXXXXXX") || return 1
    sorted=$(mktemp "$root/.retention.XXXXXXXX") || { rm -f "$list"; return 1; }
    for candidate in "$root"/*; do
        [ -e "$candidate" ] || [ -L "$candidate" ] || continue
        name=${candidate##*/}
        case $name in *[!0-9a-f]*|'') continue ;; esac
        [ "${#name}" = 64 ] || continue
        verify_entry "$candidate" "$name" 1 || continue
        mtime=$(stat -f %m "$candidate") || continue
        printf '%s %s\n' "$mtime" "$name" >> "$list"
    done
    sort -rn "$list" > "$sorted" || { rm -f "$list" "$sorted"; return 1; }
    count=0
    while IFS=' ' read -r mtime name; do
        [ -n "$name" ] || continue
        count=$((count + 1))
        if [ "$count" -gt 4 ]; then
            candidate=$root/$name
            if verify_entry "$candidate" "$name" 1; then rm -f "$candidate"; fi
        fi
    done < "$sorted"
    rm -f "$list" "$sorted"
}
'''


def _run_remote(ssh, device, control_path, digest, arguments):
    script = _CACHE_SETUP + _prune_script() + r'''
acquire || exit 75
target=$root/$digest
verify_entry "$target" "$digest" 1 || { echo "ember-sdk: cached application is unsafe or corrupt" >&2; exit 74; }
touch "$target"
lease=$(mktemp "$root/.use.$digest.XXXXXXXX")
rm -f "$lease"
ln "$target" "$lease"
prune || echo "ember-sdk: cache cleanup was skipped" >&2
release
set +e
# Some shells assign /dev/null to descriptor 0 before they apply the
# redirections of an asynchronous command. Save the SSH input first.
exec 3<&0
"$lease" "$@" <&3 3<&- &
pid=$!
exec 3<&-
trap 'kill -TERM "$pid" 2>/dev/null || :; wait "$pid" 2>/dev/null || :; exit 129' HUP
trap 'kill -INT "$pid" 2>/dev/null || :; wait "$pid" 2>/dev/null || :; exit 130' INT
trap 'kill -TERM "$pid" 2>/dev/null || :; wait "$pid" 2>/dev/null || :; exit 143' TERM
wait "$pid"
status=$?
trap - HUP INT TERM
rm -f "$lease"
lease=
exit "$status"
'''
    result = subprocess.run(_ssh_command(ssh, device,
        ['sh', '-c', script, 'ember-app', digest, '0', *arguments], control_path), check=False)
    return result.returncode


def _fingerprint(executable):
    digest = hashlib.sha256()
    size = 0
    blocks = []
    with executable.open('rb') as stream:
        for chunk in iter(lambda: stream.read(_BLOCK), b''):
            digest.update(chunk)
            blocks.append(hashlib.sha256(chunk).digest())
            size += len(chunk)
    return digest.hexdigest(), size, blocks


def _changed_blocks(previous, blocks):
    """Coalesce adjacent changes. Keep the SSH command and remote dd count bounded."""
    if len(previous) < 64 or len(previous) % 32:
        return None
    ranges = []
    for index, block in enumerate(blocks):
        if block == previous[(index + 1) * 32:(index + 2) * 32]:
            continue
        if ranges and sum(ranges[-1]) == index:
            ranges[-1][1] += 1
        else:
            ranges.append([index, 1])
        if len(ranges) > 64:
            return None
    if sum(count for _, count in ranges) == len(blocks):
        return None
    return previous[:32].hex(), ranges


def run_device(executable: Path, device: str, values: list[str], *, host_prefix: Path) -> int:
    """Run one executable on the selected SSH device and return its exit status."""
    executable = _file(executable, 'executable')
    device = _device_name(device)
    values = _arguments(values)
    ssh = _ssh_program(host_prefix)
    control_path = _control_path(device)
    digest, size, blocks = _fingerprint(executable)
    result = _remote_probe(ssh, device, control_path, digest, size)
    if result.returncode == 42 and result.stdout == b'MISS\n':
        previous = b''
        if len(blocks) > 1:
            key = hashlib.sha256(os.fsencode(device) + b'\0' + os.fsencode(executable.resolve())).hexdigest()
            receipt = _control_directory() / ('blocks-' + key)
            try:
                if not receipt.is_symlink():
                    previous = receipt.read_bytes()
            except OSError:
                pass
        _upload(ssh, device, control_path, executable, digest, size, _changed_blocks(previous, blocks))
        if len(blocks) > 1:
            # This is only a transport hint. The board checks the complete file.
            try:
                with tempfile.NamedTemporaryFile(dir=receipt.parent, delete_on_close=False) as tmp:
                    tmp.write(bytes.fromhex(digest))
                    tmp.writelines(blocks)
                    tmp.close()
                    os.replace(tmp.name, receipt)
            except OSError:
                pass
    elif result.returncode != 0 or result.stdout != b'HIT\n':
        detail = result.stderr.decode('utf-8', 'replace').strip()
        suffix = f': {detail}' if detail else ''
        raise RuntimeError(f'could not inspect application cache on {device} (ssh exit {result.returncode}){suffix}')
    return _run_remote(ssh, device, control_path, digest, values)


def symbolize(executable: Path, addresses: list[str], *, host_prefix: Path) -> int:
    """Resolve local addresses with the selected prefix's LLVM symbolizer."""
    executable = _file(executable, 'executable')
    if not isinstance(addresses, list) or any(not isinstance(address, str) or
                                               not re.fullmatch(r'(?:0x)?[0-9a-fA-F]+', address)
                                               for address in addresses):
        raise ValueError('addresses must be hexadecimal values such as 0x1234')
    if not addresses:
        raise ValueError('at least one address is required')
    tool = _tool(host_prefix, 'llvm-addr2line')
    return subprocess.run([tool, '-f', '-C', '-i', '-e', str(executable), *addresses],
                          check=False).returncode
