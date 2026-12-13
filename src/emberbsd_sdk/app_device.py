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
tmp=
lease=
cleanup() {
    [ -z "$tmp" ] || rm -f "$tmp"
    [ -z "$lease" ] || rm -f "$lease"
    if [ "$locked" = yes ]; then rmdir "$lock" 2>/dev/null || :; fi
}
trap cleanup EXIT
acquire() {
    attempts=0
    while ! mkdir -m 700 "$lock" 2>/dev/null; do
        if [ -e "$lock" ] || [ -L "$lock" ]; then
            [ -d "$lock" ] && [ ! -L "$lock" ] &&
                [ "$(stat -f %u "$lock")" = "$uid" ] &&
                [ "$(stat -f %Lp "$lock")" = 700 ] || {
                    echo "ember-sdk: unsafe application cache lock" >&2
                    return 1
                }
        fi
        attempts=$((attempts + 1))
        [ "$attempts" -lt 300 ] || { echo "ember-sdk: application cache is busy" >&2; return 1; }
        sleep 0.1
    done
    locked=yes
}
release() {
    if [ "$locked" = yes ]; then rmdir "$lock"; locked=no; fi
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


def _upload(ssh, device, control_path, executable, digest, size):
    script = _CACHE_SETUP + r'''
acquire || exit 75
target=$root/$digest
tmp=$(mktemp "$root/.upload.XXXXXXXX")
head -c "$size" > "$tmp"
[ "$(stat -f %z "$tmp")" = "$size" ] || { echo "ember-sdk: incomplete application upload" >&2; exit 74; }
[ "$(sha256 -q "$tmp")" = "$digest" ] || { echo "ember-sdk: application upload hash mismatch" >&2; exit 74; }
chmod 700 "$tmp"
if [ ! -e "$target" ] && [ ! -L "$target" ]; then ln "$tmp" "$target" || :; fi
rm -f "$tmp"
tmp=
verify_entry "$target" "$digest" 1 || { echo "ember-sdk: cache entry changed during upload" >&2; exit 74; }
release
'''
    with executable.open('rb') as stream:
        result = subprocess.run(_ssh_command(ssh, device,
            ['sh', '-c', script, 'ember-app', digest, str(size)], control_path),
            stdin=stream, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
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


def _remote_path(executable):
    digest = hashlib.sha256()
    size = 0
    with executable.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def run_device(executable: Path, device: str, values: list[str], *, host_prefix: Path) -> int:
    """Run one executable on the selected SSH device and return its exit status."""
    executable = _file(executable, 'executable')
    device = _device_name(device)
    values = _arguments(values)
    ssh = _ssh_program(host_prefix)
    control_path = _control_path(device)
    digest, size = _remote_path(executable)
    result = _remote_probe(ssh, device, control_path, digest, size)
    if result.returncode == 42 and result.stdout == b'MISS\n':
        _upload(ssh, device, control_path, executable, digest, size)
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
