#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""The next OS update generation of one profile and the inputs of its boot set."""

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from emberbsd_sdk.errors import SDKError
from emberbsd_sdk.jsonio import json_bytes
from emberbsd_sdk import os_compose, os_update

TARGET = dict(arch='aarch64', triplet='aarch64--netbsd', abi='netbsd-11', runtime='libc++')
FIRST, SECOND = 'a' * 40, 'b' * 40


def script(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), ROOT / 'scripts' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def archive(path, content):
    with tarfile.open(path, 'w:xz') as stream:
        member = tarfile.TarInfo('file')
        member.size = len(content)
        stream.addfile(member, io.BytesIO(content))


def reference(path):
    data = path.read_bytes()
    return dict(size=len(data), sha256=hashlib.sha256(data).hexdigest())


class ComposeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        self.count = 0

    def inputs(self, commit, profile='p', content=None, boot=b'kernel'):
        self.count += 1
        sets, boot_set = self.work / f'sets{self.count}', self.work / f'boot{self.count}'
        sets.mkdir()
        boot_set.mkdir()
        (sets / 'BUILDID').write_text(commit + '\n')
        for role in ('base', 'comp', 'etc'):
            archive(sets / (role + '.tar.xz'), (content or commit).encode() + role.encode())
        archive(boot_set / 'boot.tar.xz', boot + commit.encode())
        receipt = dict(os_commit=commit, profile=profile, target=TARGET,
                       archive=reference(boot_set / 'boot.tar.xz'), unpacked_size=10)
        (boot_set / 'receipt.json').write_bytes(json_bytes(receipt))
        return sets, boot_set

    def compose(self, previous, inputs, **options):
        self.count += 1
        output = self.work / f'out{self.count}'
        output.mkdir()
        draft, summary = os_compose.compose(previous, *inputs, output, date='20260101', **options)
        return draft, summary, output

    def check(self, draft, output, previous):
        artifacts = {a['id']: a for a in draft['artifacts']}
        for name, record in artifacts.items():
            if name.startswith(os_update.PREFIX) and (output / record['path']).exists():
                os_update.read_descriptor((output / record['path']).read_bytes(), record, artifacts)
        inherited = {n for n, r in artifacts.items() if not (output / r['path']).exists()}
        os_update.check_publication(draft, output, previous, inherited=inherited)
        return artifacts

    def test_first_publication_starts_above_an_installed_image(self):
        previous = dict(release_id='r0', artifacts=[])
        draft, summary, output = self.compose(previous, self.inputs(FIRST))
        self.assertEqual(summary['generation'], 1)
        draft, summary, output = self.compose(previous, self.inputs(FIRST), min_generation=2)
        self.assertEqual(summary['generation'], 2)
        self.assertEqual(summary['release_id'], 'netbsd-aarch64-20260101-os-update-p-' + FIRST[:12])
        artifacts = self.check(draft, output, previous)
        descriptor = json.loads((output / artifacts['os-update-p']['path']).read_bytes())
        self.assertEqual(descriptor['generation'], 2)
        self.assertEqual(set(descriptor['sets']), {'base', 'comp', 'etc', 'boot'})
        self.assertEqual(sorted(descriptor['sets'].values()), artifacts['os-update-p']['depends'])

    def test_next_generation_retires_the_superseded_sets(self):
        empty = dict(release_id='r0', artifacts=[])
        first, _, _ = self.compose(empty, self.inputs(FIRST), min_generation=2)
        # Deltas of the changed sets come from "os-delta.py build"; here only etc changes.
        inputs = self.inputs(SECOND)
        for role in ('base', 'comp'):
            archive(inputs[0] / (role + '.tar.xz'), FIRST.encode() + role.encode())
        archive(inputs[1] / 'boot.tar.xz', b'kernel' + FIRST.encode())
        receipt = json.loads((inputs[1] / 'receipt.json').read_bytes())
        receipt['archive'] = reference(inputs[1] / 'boot.tar.xz')
        (inputs[1] / 'receipt.json').write_bytes(json_bytes(receipt))
        second, summary, output = self.compose(first, inputs, min_generation=2)
        self.assertEqual(summary['generation'], 3)
        artifacts = self.check(second, output, first)
        self.assertNotIn('os-etc-aarch64-sysroot-' + FIRST[:16], artifacts)
        self.assertIn('os-etc-aarch64-sysroot-' + SECOND[:16], artifacts)

    def test_two_profiles_share_the_sets_of_one_commit(self):
        first, _, _ = self.compose(dict(release_id='r0', artifacts=[]), self.inputs(FIRST))
        second, summary, output = self.compose(first, self.inputs(FIRST, profile='q', boot=b'other'))
        self.assertEqual(summary['added'], ['os-boot-q-' + FIRST[:16], 'os-update-q'])
        self.assertEqual(summary['removed'], [])
        self.check(second, output, first)
        with self.assertRaisesRegex(SDKError, 'published archive of this commit differs'):
            self.compose(first, self.inputs(FIRST, profile='q', content='changed'))

    def test_refuses_mixed_or_changed_inputs(self):
        empty = dict(release_id='r0', artifacts=[])
        sets, _ = self.inputs(FIRST)
        _, boot_set = self.inputs(SECOND)
        with self.assertRaisesRegex(SDKError, 'different commits'):
            self.compose(empty, (sets, boot_set))
        archive(boot_set / 'boot.tar.xz', b'another kernel')
        with self.assertRaisesRegex(SDKError, 'differs from its build receipt'):
            self.compose(empty, (sets, boot_set))


class BootSetTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        self.tool = script('build-os-boot-set')
        source = self.work / 'os'
        (source / 'ember/image/os-profiles').mkdir(parents=True)
        (source / 'ember/tools').mkdir()
        (source / 'ember/image/os-profiles/p.json').write_text(json.dumps(
            dict(slots=dict(kernel='(EMBER64_P)', target=TARGET))))
        (source / 'ember/build-kernel.sh').write_text(
            'mkdir -p "$1/boot-set" && { echo "config=$2"; env; } > "$1/boot-set/env"\n')
        (source / 'ember/tools/boot-set.py').write_text(
            'import sys\nfrom pathlib import Path\n(Path(sys.argv[1]) / "verified").write_text(sys.argv[2])\n')
        git = shutil.which('git')
        run = lambda *args: subprocess.check_output([git, '-C', str(source), *args], text=True).strip()
        run('init', '-q')
        run('add', '.')
        run('-c', 'user.name=t', '-c', 'user.email=t@invalid', 'commit', '-qm', 'source')
        self.commit = run('rev-parse', 'HEAD')
        host = self.work / 'host'
        (host / 'bin').mkdir(parents=True)
        (host / 'bin/python3.15').symlink_to(sys.executable)
        paths = dict(os=str(source), git=git)
        paths.update({name: str(self.work / name) for name in self.tool.INPUTS.values()})
        paths.update({'host-prefix': str(host), 'host-binutils': str(self.work / 'binutils')})
        self.receipt = dict(qualification='built-and-inspected', paths=paths,
                            sources=dict(os=dict(commit=self.commit)))
        self.stage = self.work / 'stage'
        self.stage.mkdir()

    def run_tool(self):
        (self.stage / '.prebuild-sdk-build.json').write_bytes(json_bytes(self.receipt))
        output = self.work / 'kernel'
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as error:
            status = self.tool.main(['--release-stage', str(self.stage), '--profile', 'p',
                                     '--output', str(output), '--jobs', '3'])
        return status, output / 'boot-set', error.getvalue()

    def test_takes_every_input_from_the_release_receipt(self):
        os.environ['EMBER_BUILD_MODE'] = 'native'  # The caller environment has no effect.
        self.addCleanup(os.environ.pop, 'EMBER_BUILD_MODE')
        status, boot_set, error = self.run_tool()
        self.assertEqual(status, 0, error)
        env = dict(line.split('=', 1) for line in (boot_set / 'env').read_text().splitlines() if '=' in line)
        self.assertEqual(env['config'], 'EMBER64_P')
        self.assertEqual(env['EMBER_KERNEL_BOOT_SET'], 'p')
        self.assertEqual(env['EMBER_KERNEL_TARGET'], 'aarch64')
        self.assertEqual(env['EMBER_BUILD_MODE'], 'cross')
        self.assertEqual(env['NETBSD2_JOBS'], '3')
        for name, key in self.tool.INPUTS.items():
            self.assertEqual(env[name], self.receipt['paths'][key])
        self.assertEqual(env['EMBER_HOST_BFD_CONFIG'], str(self.work / 'binutils/host-bfd.mk'))
        self.assertEqual((boot_set / 'verified').read_text(), self.commit)

    def test_refuses_an_unfinished_stage_and_another_commit(self):
        self.receipt['qualification'] = 'built'
        status, _, error = self.run_tool()
        self.assertEqual((status, 'has not completed' in error), (1, True))
        self.receipt['qualification'] = 'built-and-inspected'
        self.receipt['sources']['os']['commit'] = FIRST
        status, _, error = self.run_tool()
        self.assertEqual((status, 'was built from' in error), (1, True))


if __name__ == '__main__':
    unittest.main()
