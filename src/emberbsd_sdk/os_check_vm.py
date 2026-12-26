# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Run a local OS check in an isolated, disposable QEMU guest."""

import gzip
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from .errors import SDKError
from .target_acceptance import _efi_boot_inputs, _qemu_efi_command


def _stage(base, root, device, rc, files):
    # Copy only system components. Never use the installed /etc/rc or user data.
    for name in ('bin', 'sbin', 'lib', 'libexec', 'usr/bin', 'usr/sbin',
                 'usr/lib', 'usr/libexec'):
        shutil.copytree(base / name, root / name, symlinks=True)
    for name in ('etc', 'dev', 'root', 'tmp', 'var/run', 'var/db', 'var/tmp',
                 'mnt', 'proc', 'kern', 'tests', 'usr/pkg/llvm/lib'):
        (root / name).mkdir(parents=True, exist_ok=True)
    for name in ('services', 'protocols', 'passwd', 'group', 'pwd.db', 'nsswitch.conf'):
        shutil.copyfile(base / 'etc' / name, root / 'etc' / name)
    for lib in ('libunwind', 'libc++', 'libc++abi'):
        for path in (base / 'usr/pkg/llvm/lib').glob(lib + '.so*'):
            shutil.copy2(path, root / 'usr/pkg/llvm/lib', follow_symlinks=False)
    (root / 'etc/hosts').write_text("127.0.0.1 localhost\n::1 localhost\n")
    (root / 'etc/resolv.conf').write_text("nameserver 127.0.0.1\noptions attempts:1 timeout:1\n")
    (root / 'etc/fstab').write_text(f"/dev/{device}a / ffs ro 1 1\n")
    (root / 'etc/rc').write_text(rc)
    (root / 'etc/rc').chmod(0o755)
    for name, path in files.items():
        dest = root / name
        if not dest.parent.resolve().is_relative_to(root):
            raise SDKError(f'invalid guest destination: {name}')
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.unlink(missing_ok=True)
        shutil.copy2(path, dest)


def _boot_command(target, kernel, base, host, cwd, makefs, serial):
    mdec = base / 'usr/mdec'
    if target == 'amd64':
        boot = cwd / 'cd'
        boot.mkdir()
        for item in ('boot', 'bootxx_cd9660'):
            shutil.copyfile(mdec / item, boot / item)
        (boot / 'boot.cfg').write_text(
            'menu=EmberBSD:consdev com0;root wd0a;modules off;boot netbsd.gz\ntimeout=1\n')
        with kernel.open('rb') as src, gzip.open(boot / 'netbsd.gz', 'wb', compresslevel=2) as dst:
            shutil.copyfileobj(src, dst)
        makefs('-t', 'cd9660', '-B', 'little', '-o',
               'bootimage=i386;cd/bootxx_cd9660,no-emul-boot,allow-multidot', 'boot.iso', 'cd')
        return [host / 'bin/qemu-system-x86_64', '-M', 'q35', '-cpu', 'max',
                '-boot', 'd', '-cdrom', 'boot.iso', '-drive', 'file=root.img,if=ide,format=raw',
                '-accel', 'tcg', '-m', '1024', '-smp', '2', '-display', 'none',
                '-monitor', 'none', '-no-reboot', '-serial', 'file:' + str(serial), '-nic', 'none']
    boot = cwd / 'esp'
    (boot / 'EFI/BOOT').mkdir(parents=True)
    firmware, loader = _efi_boot_inputs(host, base)
    shutil.copyfile(loader, boot / 'EFI/BOOT/BOOTAA64.EFI')
    shutil.copyfile(kernel, boot / 'netbsd')
    (boot / 'boot.cfg').write_text(
        'menu=EmberBSD:boot fs0:\\netbsd root=ld4a console=plcom0\ndefault=1\ntimeout=1\n')
    makefs('-t', 'msdos', '-s', '96m', '-o', 'F=16', 'boot.img', 'esp')
    return _qemu_efi_command(host / 'bin/qemu-system-aarch64', firmware,
                             'root.img', 'boot.img', serial)


def run_guest(args, files, rc, log):
    """Create private root and boot images. Keep only the serial transcript."""
    device = 'wd0' if args.target == 'amd64' else 'ld4'
    tools = args.tools / 'bin'
    serial = args.work / 'console.txt'
    serial.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(dir=args.work, prefix='vm-') as tmp:
        cwd = Path(tmp)
        root = cwd / 'root'
        _stage(args.root, root, device, rc, files)
        host = args.host_prefix
        env = dict(PATH=os.pathsep.join(str(host / d) for d in ('bin', 'gnu/bin')),
                   HOME=tmp, LC_ALL='C', HOST_SH=str(host / 'bin/mksh'))

        def capture(*cmd):
            return subprocess.check_output(cmd, env=env, cwd=cwd, text=True, stderr=log)

        def execute(cmd, timeout=120):
            subprocess.run(cmd, cwd=cwd, env=env, check=True, timeout=timeout,
                           stdin=subprocess.DEVNULL, stdout=log, stderr=log)

        def makefs(*opts):
            execute([tools / 'nbmakefs', *opts])

        devices = capture(host / 'bin/mksh', args.root / 'dev/MAKEDEV', '-s', 'std', device)
        tree = capture(tools / 'nbmtree', '-c', '-p', root, '-k', 'type,mode,link')
        with (cwd / 'spec').open('w') as spec:
            spec.write('/set uid=0 gid=0\n' + tree + '\n')
            for line in devices.splitlines():
                if line.startswith('./'):
                    spec.write('./dev/' + line[2:] + '\n')
        makefs('-t', 'ffs', '-B', 'little', '-o', 'version=2,bsize=16384,fsize=2048',
               '-F', 'spec', '-N', args.source / 'etc', 'root.img', 'root')
        cmd = _boot_command(args.target, args.kernel, args.root, host, cwd, makefs, serial)
        execute(cmd, timeout=240)
    return serial.read_text(errors='replace')
