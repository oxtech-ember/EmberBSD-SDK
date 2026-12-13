# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Run and debug one explicitly selected EmberBSD device over SSH."""

import hashlib
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess


_SSH_OPTIONS = ('-o', 'BatchMode=yes', '-o', 'PasswordAuthentication=no',
                '-o', 'KbdInteractiveAuthentication=no', '-o', 'StrictHostKeyChecking=yes',
                '-o', 'ClearAllForwardings=yes', '-o', 'ForwardAgent=no',
                '-o', 'PermitLocalCommand=no')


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


def _ssh_program(host_prefix):
    """Use an SSH client from the selected prefix, then the host OpenSSH client."""
    prefix = Path(host_prefix).resolve()
    for candidate in (prefix / 'bin/ssh', prefix / 'gnu/bin/ssh'):
        if (_inside(candidate, prefix) and candidate.is_file() and os.access(candidate, os.X_OK)):
            return str(candidate)
    program = shutil.which('ssh')
    if program is None:
        raise RuntimeError('OpenSSH client is unavailable in host_prefix and PATH')
    return program


def _tool(host_prefix, name):
    prefix = Path(host_prefix).resolve()
    candidates = (prefix / 'bin' / name, prefix / 'gnu/bin' / name)
    for candidate in candidates:
        if _inside(candidate, prefix) and candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise RuntimeError(f'{name} is not installed in host_prefix: {prefix}')


def _inside(path, root):
    try:
        path.resolve().relative_to(root)
        return True
    except ValueError:
        return False


def _ssh_command(ssh, device, remote_words):
    remote = shlex.join(remote_words)
    return [ssh, '-T', *_SSH_OPTIONS, '--', device, remote]


def _capture(command, *, input_data=None):
    return subprocess.run(command, input=input_data, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, check=False)


def _remote_path(executable):
    with executable.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    cache = os.environ.get('EMBERBSD_DEVICE_CACHE', '.ember-apps')
    if cache != '.ember-apps' and (not re.fullmatch(r'/[a-zA-Z0-9_./+-]+', cache)
                                   or '..' in Path(cache).parts or Path(cache) == Path('/')):
        raise ValueError('EMBERBSD_DEVICE_CACHE must be a private absolute directory')
    return digest, f'{cache}/{digest}'


def _deliver(ssh, device, executable, remote_path, digest):
    # The SSH login starts in the account's home directory. Use a private
    # cache there or in a user-selected directory on a larger file system.
    directory = str(Path(remote_path).parent)
    setup = (
        'set -eu; umask 077; '
        f'root={shlex.quote(directory)}; target={shlex.quote(remote_path)}; '
        f'expected={shlex.quote(digest)}; '
        'if [ ! -d "$root" ]; then mkdir "$root" || test -d "$root"; fi; '
        'test ! -L "$root"; test "$(stat -f %u "$root")" = "$(id -u)"; '
        'test "$(stat -f %Lp "$root")" = 700; test ! -L "$target"; '
    )
    probe = setup + ('if [ -f "$target" ] && [ -x "$target" ] && '
                     '[ "$(sha256 -q "$target")" = "$expected" ]; then exit 0; fi; exit 42')
    result = _capture(_ssh_command(ssh, device, ['sh', '-c', probe]), input_data=b'')
    if result.returncode == 42:
        upload = setup + (
            'tmp=$(mktemp "$root/.upload.XXXXXXXX"); '
            'trap \'rm -f "$tmp"\' EXIT HUP INT TERM; '
            'cat > "$tmp"; test "$(sha256 -q "$tmp")" = "$expected"; '
            'chmod 700 "$tmp"; mv -f "$tmp" "$target"; trap - EXIT HUP INT TERM'
        )
        with executable.open('rb') as stream:
            result = subprocess.run(_ssh_command(ssh, device, ['sh', '-c', upload]),
                                    stdin=stream, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    if result.returncode:
        detail = result.stderr.decode('utf-8', 'replace').strip()
        suffix = f': {detail}' if detail else ''
        raise RuntimeError(f'could not deliver application to {device} (ssh exit {result.returncode}){suffix}')



def _run_remote(ssh, device, remote_path, arguments):
    result = subprocess.run(_ssh_command(ssh, device, ['exec', remote_path, *arguments]), check=False)
    return result.returncode


def _debug_remote(ssh, device, executable, remote_path, arguments, sysroot, host_prefix):
    gdb = _tool(host_prefix, 'gdb')
    sysroot = Path(sysroot).resolve()
    if not sysroot.is_dir():
        raise ValueError(f'sysroot is not a directory: {sysroot}')
    # NetBSD gdbserver accepts "-" as its stdio transport. The SSH channel
    # carries the GDB remote protocol, so no target TCP port is opened.
    server = _ssh_command(ssh, device, ['gdbserver', '-', remote_path, *arguments])
    pipe_command = shlex.join(server)
    commands = [f'set sysroot {shlex.quote(str(sysroot))}',
                f'target remote | {pipe_command}']
    command = [gdb, '--quiet', str(executable)]
    for item in commands:
        command.extend(('-ex', item))
    return subprocess.run(command, check=False).returncode


def run_device(executable: Path, device: str, arguments: list[str], *, debug: bool,
               sysroot: Path, host_prefix: Path) -> int:
    """Deliver an executable by content and run it on one selected SSH device."""
    executable = _file(executable, 'executable')
    device = _device_name(device)
    arguments = _arguments(arguments)
    if not isinstance(debug, bool):
        raise ValueError('debug must be a boolean')
    ssh = _ssh_program(host_prefix)
    if debug:
        _tool(host_prefix, 'gdb')
        if not Path(sysroot).is_dir():
            raise ValueError(f'sysroot is not a directory: {sysroot}')
    digest, remote = _remote_path(executable)
    _deliver(ssh, device, executable, remote, digest)
    if debug:
        return _debug_remote(ssh, device, executable, remote, arguments, sysroot, host_prefix)
    return _run_remote(ssh, device, remote, arguments)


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
