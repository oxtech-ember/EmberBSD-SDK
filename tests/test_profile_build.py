# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""profile-build: Ninja runs the nodes of a build plan that are not ready."""

import copy
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import shutil
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
import unittest
from contextlib import redirect_stderr
from unittest import mock

from test_build_profile import KERNEL_OUTPUTS_SH, PROFILE, ProfileFixture, git
from emberbsd_sdk import build_profile, profile_build, workspace
from emberbsd_sdk.errors import SDKError
from emberbsd_sdk.jsonio import write_json
from emberbsd_sdk.sysroot_builder import SysrootBuilder

NINJA = shutil.which('ninja')
NEW_NINJA = bool(NINJA) and profile_build.ninja_version(NINJA) >= profile_build.NINJA_MINIMUM

# A Ports source producer with the common interface: find the archive of
# the recipe in --distdir and copy it into the new output tree.
PRODUCER = '''import os, sys
arguments = sys.argv[1:]
value = lambda name: arguments[arguments.index(name) + 1]
# A producer is one job and does not see the jobserver.
assert 'MAKEFLAGS' not in os.environ, os.environ['MAKEFLAGS']
assert arguments[4] == 'prepare' and os.path.isdir(value('--pkgsrc-export'))
archive = [name for name in os.listdir(value('--distdir')) if name.startswith(PACKAGE.split('/')[1])][0]
os.makedirs(value('--output'))
open(os.path.join(value('--output'), 'emberbsd-prepared-source.json'), 'w').write(archive)
open(os.environ['TEST_LOG'], 'a').write('prepare ' + archive + '\\n')
'''
# ember/build-kernel.sh: record the selected sources, then write the outputs.
KERNEL = '''set -eu
''' + KERNEL_OUTPUTS_SH + '''out=$1; config=${2##*/}
echo "kernel $2 byacc=$EMBER_BYACC_SOURCE llvm=$EMBER_LLVM_SOURCE jobs=$NETBSD2_JOBS target=$EMBER_KERNEL_TARGET sysroot=${EMBER_HOST_SYSROOT:-}" >> LOG
# The builder runs in a clean environment; a file selects the failure.
[ ! -e LOG.fail ] || exit 1
# Like the OS builder, only an aarch64 build makes a kernel image.
: > "$out/netbsd-$config"
[ "$EMBER_KERNEL_TARGET" != aarch64 ] || : > "$out/netbsd-$config.img"
'''


# Ninja: record the arguments and the free jobserver tokens.
FAKE_NINJA = '''import os, re, sys
if sys.argv[1:] == ['--version']:
    print(os.environ['FAKE_VERSION'])
    sys.exit(0)
path = re.search(r'--jobserver-auth=fifo:(\\S+)', os.environ['MAKEFLAGS']).group(1)
descriptor = os.open(path, os.O_RDWR | os.O_NONBLOCK)
tokens = os.read(descriptor, 64)
os.write(descriptor, tokens)
open(os.environ['FAKE_LOG'], 'w').write(' '.join(sys.argv[1:]) + ' tokens=%d' % len(tokens))
'''


class CompileEnvironmentTests(unittest.TestCase):
    def test_only_the_three_userland_steps_use_development_identity(self):
        builder = SimpleNamespace(paths={'destination': '/work/os'}, options={'target': 'aarch64'},
                                  signature={'distribution_after_libs': True})
        with mock.patch.object(profile_build, '_compile_environment', return_value={'keep': '1'}) as env:
            for phase in ('libs', 'distribution', 'sets'):
                self.assertEqual(profile_build._sets_environment(builder, [phase]), {
                    'keep': '1', 'EMBER_PREVIOUS_SETS': '/work/os.previous/release/evbarm-aarch64/binary/sets'})
            for phase in ('kernel=EMBER64', 'tools', 'prepare-libtool.py'):
                self.assertEqual(profile_build._sets_environment(builder, [phase]), {'keep': '1'})
            builder.signature.clear()
            self.assertEqual(profile_build._sets_environment(builder, ['distribution']), {'keep': '1'})
            self.assertEqual(env.return_value, {'keep': '1'})

    def test_only_development_object_commands_use_the_selected_cache(self):
        compiler = dict(version='1.2.3', triplet='aarch64--netbsd',
                        binaries={role: dict(sha256=role * 4) for role in ('cc', 'cxx')})
        builder = SimpleNamespace(paths={'os': '/src', 'tools': '/tools', 'objects': '/work/obj'},
                                  environment={}, native=object(),
                                  compiler_family=lambda: 'clang', compiler_record=compiler)
        argv = ['sh', '/src/build.sh', 'distribution']
        cache = ('/host/bin/ccache', {'CCACHE_DIR': '/cache', 'CCACHE_NOHASHDIR': 'true'})
        with mock.patch.object(workspace, 'compile_cache', return_value=cache) as select:
            env = profile_build._compile_environment(builder, argv)
            self.assertEqual(env['EMBER_CCACHE'], cache[0])
            self.assertEqual(env['CCACHE_BASEDIR'], '/src:/work/obj')
            self.assertEqual(env['EMBER_CCACHE_SRC_FROM_OBJ'], '../../src')
            self.assertNotIn('CCACHE_NOHASHDIR', env)
            self.assertEqual(builder.environment, {})
            original = select.call_args.kwargs['compiler_check']
            compiler['binaries']['cc']['sha256'] = 'changed'
            profile_build._compile_environment(builder, argv)
            self.assertNotEqual(original, select.call_args.kwargs['compiler_check'])
            wrapper = ['/tools/bin/nbmake-evbarm', '-C', '/src', '-j6', 'distribution']
            self.assertEqual(profile_build._compile_environment(builder, wrapper), env)
            select.reset_mock()
            for other in (['/other/bin/nbmake-evbarm', *wrapper[1:]], [*wrapper[:-1], 'checkflist']):
                self.assertIs(profile_build._compile_environment(builder, other), builder.environment)
            self.assertIs(profile_build._compile_environment(builder, ['python', 'prepare.py']), builder.environment)
            for key in ('CC_PRINT_HEADERS', 'CC_PRINT_HEADERS_FILE'):
                builder.environment = {key: 'value'}
                self.assertIs(profile_build._compile_environment(builder, argv), builder.environment)
                self.assertIs(profile_build._compile_environment(builder, wrapper), builder.environment)
            select.assert_not_called()
            builder.environment = {}
            select.return_value = None
            self.assertIs(profile_build._compile_environment(builder, argv), builder.environment)


class SharedSourceTests(unittest.TestCase):
    def test_source_publication_is_atomic_and_waiters_recheck_the_key(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
                os.environ, EMBERBSD_CACHE_ROOT=directory):
            root = Path(directory)
            variable = 'EMBER_BYACC_SOURCE'
            node = dict(id='source:' + variable, identity=dict(variable=variable), input_key='a' * 64)
            tree = build_profile.prepared_tree(root, variable, node['input_key'])
            started, release = threading.Event(), threading.Event()
            calls = []

            def producer(output):
                calls.append(output)
                output.mkdir()
                (output / 'emberbsd-prepared-source.json').write_text('{}')
                started.set()
                self.assertTrue(release.wait(5))

            def run(name):
                work = root / name
                profile_build._publish_source(work, node, root, producer)
                return (work / profile_build.record_name(node['id'])).read_bytes()

            with ThreadPoolExecutor(max_workers=2) as pool:
                a = pool.submit(run, 'first')
                self.assertTrue(started.wait(5))
                b = pool.submit(run, 'second')
                self.assertFalse(tree.exists())
                release.set()
                self.assertEqual(a.result(), b.result())
            self.assertEqual(len(calls), 1)
            self.assertTrue(build_profile.prepared_ready(tree))

    def test_shared_llvm_inputs_reuse_only_the_selected_components(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
                os.environ, EMBERBSD_CACHE_ROOT=directory):
            def extract(tree):
                tree.mkdir()
                (tree / 'llvm-source.json').write_text('{}')

            def source(key, producer):
                return profile_build.prepare_shared_source(
                    directory, 'EMBER_LLVM_HOST_SOURCE', key, producer)

            first = source('a' * 64, extract)
            self.assertEqual(first, source('a' * 64, self.fail))
            self.assertNotEqual(first, source('b' * 64, extract))
            (first / 'llvm-source.json').unlink()
            self.assertEqual(first, source('a' * 64, extract))
            self.assertTrue(build_profile.prepared_ready(first))

    def test_equal_prepared_receipts_retain_the_physical_path(self):
        from emberbsd_sdk import sourceprep
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
                os.environ, EMBERBSD_CACHE_ROOT=directory):
            root = Path(directory)
            name = 'EMBER_ZLIB_SOURCE'
            data = 'original'

            def produce(tree):
                tree.mkdir()
                (tree / 'zlib.h').write_text(data)
                sourceprep.write_prepared_tree_receipt(tree, package='devel/zlib', identity={'recipe': 1})

            def publish(key, previous=None):
                return profile_build.prepare_shared_source(root, name, key * 64, produce,
                                                           previous=str(previous) if previous else None)

            original = publish('a')
            self.assertEqual(publish('b', original), original)
            self.assertEqual(profile_build.prepare_shared_source(root, name, 'b' * 64, self.fail), original)
            data = 'new version'
            self.assertNotEqual(publish('c', original), original)
            self.assertEqual((original / 'zlib.h').read_text(), 'original')
            data = 'original'
            (original / 'zlib.h').write_text('tampered')
            self.assertNotEqual(publish('d', original), original)
            original.with_suffix('.ready').unlink()
            self.assertNotEqual(publish('b'), original)

    def test_incomplete_producer_does_not_publish(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
                os.environ, EMBERBSD_CACHE_ROOT=directory):
            root = Path(directory)
            variable = 'EMBER_BYACC_SOURCE'
            node = dict(id='source:' + variable, identity=dict(variable=variable), input_key='b' * 64)
            tree = build_profile.prepared_tree(root, variable, node['input_key'])
            with self.assertRaisesRegex(SDKError, 'no manifest'):
                profile_build._publish_source(root, node, root, lambda output: output.mkdir())
            self.assertFalse(tree.exists())
            self.assertFalse(tree.with_suffix('.ready').exists())
            self.assertFalse(list(tree.parent.glob('.preparing-*')))


class ReleaseNodeTests(ProfileFixture):
    """The os:sets edge runs the OS release builder; a stub stands for it."""

    def setUp(self):
        super().setUp()
        self.work = self.root / 'work'
        llvm = self.write('llvm/llvm-source.json', '{}').parent
        self.config = dict(host_prefix=str(self.native.bundle_root), os_source=str(self.os),
                           ports_root=str(self.ports), sdk_root=str(self.sdk), host_bfd_config=str(self.bfd),
                           distfiles=str(self.root / 'distfiles'),
                           selected_sources={'EMBER_LLVM_SOURCE': str(llvm)}, jobs=3)
        profile = copy.deepcopy(PROFILE)
        profile['os']['sets'] = ['base', 'comp', 'etc']
        self.plan_data = self.plan(profile, state=self.work, selected_sources=self.config['selected_sources'])
        self.nodes = {node['id']: node for node in self.plan_data['nodes']}
        self.work.mkdir()
        write_json(self.work / profile_build.PLAN_FILE, self.plan_data, exclusive=False)
        for variable, manifest in (('EMBER_BYACC_SOURCE', 'emberbsd-prepared-source.json'),
                                   ('EMBER_HEIMDAL_SOURCE', 'emberbsd-prepared-source.json'),
                                   ('EMBER_LIBEDIT_SOURCE', 'libedit-source.json')):
            tree = self.write(f'sources/{variable}/{manifest}', '{}').parent
            profile_build._write_record(self.work, self.nodes['source:' + variable], {variable: str(tree)})
        profile_build._workspace(self.work, self.plan_data, create=True)
        self.calls = []

    def run_sets(self):
        calls = self.calls
        commit = self.plan_data['checkouts']['os']['commit']

        class Builder:
            RECEIPT = '.prebuild-sdk-build.json'
            RESUMES_FAILED_STAGES = False

            def __init__(self, options):
                self.options = options

            def run(self):
                calls.append((dict(self.options), type(self).RESUMES_FAILED_STAGES))
                sets = Path(self.options['destination'], 'release/evbarm-aarch64/binary/sets')
                sets.mkdir(parents=True)
                for name in ('base', 'comp', 'etc'):
                    (sets / f'{name}.tar.xz').write_text(name)
                tools = Path(self.options['tools'])
                kernel = Path(self.options['objects'], 'kernels/EMBER64')
                routing = tools / 'native-routing'
                for item in (kernel / 'netbsd', kernel / 'netbsd.img', tools / 'bin/nbmake-evbarm',
                             routing / 'contract', routing / 'make', routing / 'sh'):
                    item.parent.mkdir(parents=True, exist_ok=True)
                    item.write_text(item.name)
                receipt = dict(format='emberbsd-os-release-build', qualification='built-and-inspected',
                               sources=dict(os=dict(commit=commit)), signature=dict(release_profile='aarch64'),
                               paths=dict(self.options, **{'native-routing': str(routing)}))
                write_json(Path(self.options['destination'], self.RECEIPT), receipt)

        with mock.patch('emberbsd_sdk.os_release_builder.OSReleaseBuilder', Builder):
            profile_build.run_node(self.work, 'os:sets', self.nodes['os:sets']['input_key'], self.config)

    def test_sets_run_the_release_builder_with_the_plan_inputs(self):
        self.run_sets()
        options, resume = self.calls[0]
        workspace = os.path.realpath(self.work / 'sdk')
        self.assertTrue(resume)
        self.assertEqual(options['sdk'], workspace)
        self.assertEqual((options['os'], options['target'], options['compiler-family']), (str(self.os), 'aarch64', 'clang'))
        self.assertEqual(options['llvm-source'], self.config['selected_sources']['EMBER_LLVM_SOURCE'])
        self.assertEqual(options['byacc-source'], str(self.root / 'sources/EMBER_BYACC_SOURCE'))
        self.assertEqual(options['host-binutils'], str(self.bfd.parent))
        self.assertIsInstance(options['jobs'], int)
        # The objects and tools of build.sh -u belong to the host and target tools.
        self.assertTrue(options['objects'].startswith(workspace + '/obj/os-'))
        key = Path(options['llvm-objects']).name.removeprefix('llvm-')
        self.assertEqual(Path(options['objects']).name, f'os-{key}-1102000000')
        self.assertTrue(options['destination'].startswith(workspace + '/stages/os-sets-'))
        record = json.loads((self.work / profile_build.record_name('os:sets')).read_text())
        self.assertEqual(sorted(record['outputs']), ['base.tar.xz', 'comp.tar.xz', 'etc.tar.xz'])
        self.assertTrue(all(Path(path).is_file() for path in record['outputs'].values()))

    def test_kernel_uses_the_inspected_sets_context_for_this_commit(self):
        self.run_sets()
        options = self.calls[-1][0]
        tools = Path(options['tools'])
        routing = tools / 'native-routing'
        destination = Path(options['destination'])
        path = destination / '.prebuild-sdk-build.json'
        receipt = json.loads(path.read_text())

        def context():
            return profile_build._sets_kernel(self.work, self.plan_data, self.nodes['os:sets'], self.config)

        self.assertEqual(context(), dict(EMBER_KERNEL_SETS_OBJECTS=options['objects'],
                         EMBER_KERNEL_SETS_TOOLS=str(tools), EMBER_KERNEL_SETS_ROUTING=str(routing)))
        (Path(options['objects']) / 'kernels/EMBER64/netbsd').write_text('other')
        with self.assertRaisesRegex(SDKError, 'inputs changed'):
            context()
        current = self.plan(self.plan_data['profile'], state=self.work, selected_sources=self.config['selected_sources'])
        self.assertEqual(next(n for n in current['nodes'] if n['id'] == 'os:sets')['decision']['action'], 'build')
        receipt['sources']['os']['commit'] = '0' * 40
        write_json(path, receipt, exclusive=False)
        with self.assertRaisesRegex(SDKError, 'does not belong'):
            context()

    def test_only_final_objects_follow_the_numeric_os_version(self):
        header = self.os / 'sys/sys/param.h'
        self.run_sets()
        initial = self.calls[-1][0]
        header.write_text('#define __NetBSD_Version__ 1102000000 /* revised comment */\n')
        self.run_sets()
        self.assertEqual(self.calls[-1][0]['objects'], initial['objects'])
        header.write_text('#define __NetBSD_Version__ 1103000000\n')
        self.run_sets()
        changed = self.calls[-1][0]
        self.assertNotEqual(changed['objects'], initial['objects'])
        for name in ('tools', 'llvm-objects', 'runtime-work', 'llvm-stage-root', 'destination'):
            self.assertEqual(changed[name], initial[name], name)
        for text in ('', '#define __NetBSD_Version__ 11.2\n', header.read_text() * 2):
            header.write_text(text)
            with self.assertRaisesRegex(SDKError, '__NetBSD_Version__'):
                self.run_sets()

    def test_prepared_sources_use_the_existing_refresh_context(self):
        self.run_sets()
        before = self.calls[-1][0]
        self.assertEqual(Path(before['llvm-stage-root']).name, 'llvm-' + Path(before['tools']).name.removeprefix('tools-'))
        self.run_sets()
        self.assertEqual(self.calls[-1][0]['objects'], before['objects'])
        tree = self.root / 'sources/EMBER_BYACC_SOURCE'
        moved = self.root / 'moved/EMBER_BYACC_SOURCE'
        moved.parent.mkdir()
        tree.rename(moved)
        profile_build._write_record(self.work, self.nodes['source:EMBER_BYACC_SOURCE'], {'EMBER_BYACC_SOURCE': str(moved)})
        self.run_sets()
        after_move = self.calls[-1][0]
        (moved / 'emberbsd-prepared-source.json').write_text('{"tree_sha256": "%s"}' % ('1' * 64))
        self.run_sets()
        after_edit = self.calls[-1][0]
        for name in ('objects', 'tools', 'llvm-objects', 'runtime-work', 'llvm-stage-root', 'destination'):
            self.assertEqual(after_move[name], before[name], name)
            self.assertEqual(after_edit[name], before[name], name)

    def test_libedit_source_changes_keep_the_object_and_tool_directories(self):
        self.run_sets()
        before = self.calls[-1][0]
        moved = self.write('updated/libedit-source.json', '{"tree_sha256": "%s"}' % ('1' * 64)).parent
        profile_build._write_record(self.work, self.nodes['source:EMBER_LIBEDIT_SOURCE'],
                                    {'EMBER_LIBEDIT_SOURCE': str(moved)})
        self.run_sets()
        after = self.calls[-1][0]
        self.assertEqual(after['libedit-source'], str(moved))
        for key in ('objects', 'tools', 'llvm-objects', 'runtime-work', 'llvm-stage-root', 'destination'):
            self.assertEqual(after[key], before[key], key)

    def test_failed_replacement_preserves_the_last_complete_sets(self):
        self.run_sets()
        destination = Path(self.calls[-1][0]['destination'])
        archive = next(destination.glob('release/*/binary/sets/base.tar.xz'))
        archive.write_bytes(b'previous')

        class Failure:
            def __init__(self, options):
                pass

            def run(self):
                destination.mkdir()
                raise SDKError('stopped')

        with mock.patch('emberbsd_sdk.os_release_builder.OSReleaseBuilder', Failure):
            with self.assertRaisesRegex(SDKError, 'stopped'):
                profile_build.run_node(self.work, 'os:sets', self.nodes['os:sets']['input_key'], self.config)
        self.assertEqual(archive.read_bytes(), b'previous')
        self.assertFalse(destination.with_suffix('.previous').exists())

    def test_profile_make_options_reach_the_builder_with_their_own_objects(self):
        self.run_sets()
        before = self.calls[-1][0]
        self.assertEqual(before['mk'], [])
        profile = copy.deepcopy(self.plan_data['profile'])
        profile['os']['mk'] = {'MKNTP': 'no'}
        self.plan_data = self.plan(profile, state=self.work, selected_sources=self.config['selected_sources'])
        self.nodes = {node['id']: node for node in self.plan_data['nodes']}
        write_json(self.work / profile_build.PLAN_FILE, self.plan_data, exclusive=False)
        # If the stage defaults already supply this value, its key is the old
        # final-only key. Leave existing objects there when the stages change.
        with mock.patch.object(SysrootBuilder, 'FLAGS', [*SysrootBuilder.FLAGS, 'MKNTP=no']):
            self.run_sets()
        legacy = Path(self.calls[-1][0]['llvm-objects'])
        legacy.mkdir(parents=True)
        marker = legacy / 'kept'
        marker.touch()
        self.run_sets()
        after = self.calls[-1][0]
        self.assertEqual(after['mk'], ['MKNTP=no'])
        for name in ('objects', 'tools', 'llvm-objects'):
            self.assertNotEqual(after[name], before[name], name)
        self.assertNotEqual(Path(after['llvm-objects']), legacy)
        self.assertTrue(marker.is_file())
        self.run_sets()
        self.assertEqual(self.calls[-1][0]['llvm-objects'], after['llvm-objects'])

    def test_separate_work_uses_the_same_llvm_context_and_sets_receipt(self):
        self.run_sets()
        first = self.calls[-1][0]
        other = self.root / 'other'
        other.mkdir()
        self.config['sets_work'] = str(self.work)
        plan = self.plan(self.plan_data['profile'], state=other, sets_state=self.work,
                         selected_sources=self.config['selected_sources'])
        sets = self.nodes['os:sets']
        node = next(n for n in plan['nodes'] if n['id'] == 'os:sets')
        self.assertEqual(node['decision']['action'], 'ready')
        self.assertEqual(node['input_key'], sets['input_key'])
        paths = profile_build._sets_kernel(other, plan, node, self.config)
        self.assertEqual(paths['EMBER_KERNEL_SETS_TOOLS'], first['tools'])
        self.assertFalse((other / 'sdk').exists())

    def test_sets_tools_and_kernel_are_ready_in_a_new_project(self):
        self.run_sets()
        other = self.root / 'other'
        other.mkdir()
        tools = self.nodes['os:tools']
        kernel = self.nodes['os:kernel:EMBER64']
        profile_build._write_record(self.work, tools, {})
        outputs = {name: str(self.write('artifacts/' + name, 'kernel')) for name in kernel['outputs']}
        profile_build._write_record(self.work, kernel, outputs)
        plan = self.plan(self.plan_data['profile'], state=other, sets_state=self.work,
                         selected_sources=self.config['selected_sources'])
        actions = {node['id']: node['decision']['action'] for node in plan['nodes']}
        for item in (kernel, tools, self.nodes['os:sets']):
            self.assertEqual(actions[item['id']], 'ready')
        Path(next(iter(outputs.values()))).unlink()
        plan = self.plan(self.plan_data['profile'], state=other, sets_state=self.work,
                         selected_sources=self.config['selected_sources'])
        node = next(n for n in plan['nodes'] if n['id'] == kernel['id'])
        self.assertEqual(node['decision']['action'], 'build')
        self.assertIn('missing', node['decision']['why'])

    def test_a_new_os_commit_installs_to_the_same_release_directory(self):
        # The compiler flags name the install directory: the same directory
        # keeps them, so make does not configure the GNU programs again.
        self.run_sets()
        before, key = self.calls[-1][0], self.nodes['os:sets']['input_key']
        self.write('os/bin/cat/cat.c', 'int main(void) { return 0; }\n')
        git(self.os, 'add', '-A')
        git(self.os, 'commit', '-q', '-m', 'cat')
        self.plan_data = self.plan(self.plan_data['profile'], state=self.work,
                                   selected_sources=self.config['selected_sources'])
        self.nodes = {node['id']: node for node in self.plan_data['nodes']}
        self.assertNotEqual(self.nodes['os:sets']['input_key'], key)
        write_json(self.work / profile_build.PLAN_FILE, self.plan_data, exclusive=False)
        self.run_sets()
        after = self.calls[-1][0]
        for name in ('destination', 'objects', 'tools'):
            self.assertEqual(after[name], before[name], name)

    def test_a_new_run_starts_the_release_again(self):
        self.run_sets()
        destination = Path(self.calls[0][0]['destination'])
        (destination / 'left-over').write_text('x')
        self.run_sets()
        self.assertFalse((destination / 'left-over').exists())

    def test_sets_with_local_changes_are_refused(self):
        node = dict(self.nodes['os:sets'], input_key=None)
        self.assertIn('commit the OS, Ports and SDK changes', profile_build.runnable(node))


class NinjaClientTests(ProfileFixture):
    def run_ninja(self, version):
        ninja = self.write('fake-ninja', f'#!{sys.executable}\n' + FAKE_NINJA, 0o755)
        log = self.root / 'ninja.log'
        os.environ.update(FAKE_VERSION=version, FAKE_LOG=str(log))
        self.addCleanup(os.environ.pop, 'FAKE_VERSION', None)
        self.addCleanup(os.environ.pop, 'FAKE_LOG', None)
        self.write('distfiles/byacc-1.tgz', '')
        self.write('distfiles/heimdal-7.tar.gz', '')
        llvm = self.write('llvm/llvm-source.json', '{}').parent
        plan = self.plan(selected_sources={'EMBER_LLVM_SOURCE': str(llvm)})
        status = profile_build.build(plan, work=self.root / 'work', command=['runner'], ninja=str(ninja), jobs=4)
        return status, log.read_text()

    def check_host_budget(self, capacity, tokens):
        # Isolate the FIFO from other SDK clients and the runner CPU count.
        with mock.patch('emberbsd_sdk.link_slots.directory', return_value=str(self.root)), \
                mock.patch('emberbsd_sdk.cpu_capacity.resolve_jobs', return_value=capacity), \
                mock.patch.dict(os.environ, MAKEFLAGS=''):
            status, log = self.run_ninja('1.13.2')
        self.assertEqual(status, 0)
        # The root owns one slot. Passing -j to Ninja would disable the FIFO.
        self.assertEqual(log, f'-C {self.root / "work"} tokens={tokens}')
        self.assertFalse((self.root / 'work/.jobserver').exists())

    def test_ninja_takes_the_budget_from_the_jobserver(self):
        self.check_host_budget(4, 3)

    def test_ninja_respects_a_smaller_host_budget(self):
        self.check_host_budget(3, 2)

    def test_ninja_shares_the_outer_fifo(self):
        from emberbsd_sdk import jobserver
        with jobserver.serve(self.root / 'outer', 3) as flags:
            with jobserver.slots(flags, 2), mock.patch.dict(os.environ, MAKEFLAGS=flags):
                status, log = self.run_ninja('1.13.2')
                self.assertEqual((status, log), (0, f'-C {self.root / "work"} tokens=1'))
            with jobserver.slots(flags, 9) as slots:
                self.assertEqual(slots, 3)

    def test_older_ninja_is_refused(self):
        with self.assertRaisesRegex(Exception, 'older than Ninja 1.13'):
            self.run_ninja('1.11.1')


@unittest.skipUnless(NEW_NINJA, 'Ninja 1.13 or later is not installed')
class ProfileBuildTests(ProfileFixture):
    def setUp(self):
        super().setUp()
        # The synthetic producers must not wait for a real OS build to finish.
        directory = mock.patch('emberbsd_sdk.link_slots.directory', return_value=str(self.root))
        directory.start()
        self.addCleanup(directory.stop)
        for path, text in (('scripts/source-inputs/byacc/source.py', "PACKAGE = 'devel/byacc'\n" + PRODUCER),
                           ('scripts/source-inputs/heimdal/source.py', "PACKAGE = 'security/heimdal'\n" + PRODUCER)):
            self.write('ports/' + path, text)
        git(self.ports, 'commit', '-q', '-am', 'producers')
        self.log = self.root / 'log'
        self.write('os/ember/build-kernel.sh', KERNEL.replace('LOG', str(self.log)))
        git(self.os, 'add', '-A')
        git(self.os, 'commit', '-q', '-m', 'kernel builder')
        prefix = Path(self.native.bundle_root)
        (prefix / 'bin/mksh').symlink_to(shutil.which('sh'))
        self.write('prefix/bin/gpatch', '#!/bin/sh\n', 0o755)
        for name in ('byacc-1.tgz', 'heimdal-7.tar.gz'):
            self.write('distfiles/' + name, name)
        self.llvm = self.write('llvm/llvm-source.json', '{}').parent
        self.work = self.root / 'work'
        self.config = dict(host_prefix=str(prefix), os_source=str(self.os), ports_root=str(self.ports),
                           sdk_root=str(self.sdk), host_bfd_config=str(self.bfd), distfiles=str(self.root / 'distfiles'),
                           selected_sources={'EMBER_LLVM_SOURCE': str(self.llvm)}, jobs=3, host_sysroot=str(self.root))
        runner = self.write('runner.py', '\n'.join([
            'import json, sys', f'sys.path.insert(0, {str(Path(profile_build.__file__).parents[1])!r})',
            'from emberbsd_sdk import profile_build',
            'arguments = sys.argv[1:]',
            f'config = json.load(open({str(self.root / "config.json")!r}))',
            'sys.exit(profile_build.run_node(sys.argv[1], arguments[arguments.index("--node") + 1],',
            '                                arguments[arguments.index("--key") + 1], config))', '']))
        self.write('config.json', json.dumps(self.config))
        self.command = [sys.executable, '-B', str(runner), str(self.work)]
        os.environ['TEST_LOG'] = str(self.log)
        self.addCleanup(os.environ.pop, 'TEST_LOG', None)

    def build(self, profile=PROFILE):
        plan = self.plan(profile, state=self.work,
                         selected_sources=self.config['selected_sources'])
        self.log.write_text('')
        with redirect_stderr(io.StringIO()):
            status = profile_build.build(plan, work=self.work, command=self.command, ninja=NINJA, jobs=2)
        return status, plan, self.log.read_text().splitlines()

    def test_build_runs_once_then_only_what_changed(self):
        status, plan, log = self.build()
        self.assertEqual(status, 0)
        prepared = Path(workspace.cache_root(self.config['host_prefix'])) / 'prepared-sources'
        self.assertEqual(sorted(line for line in log if line.startswith('prepare')),
                         ['prepare byacc-1.tgz', 'prepare heimdal-7.tar.gz'])
        kernel = [line for line in log if line.startswith('kernel')]
        self.assertEqual(len(kernel), 1)
        self.assertIn(f'byacc={prepared}/EMBER_BYACC_SOURCE-', kernel[0])
        # The kernel runs alone: it gets its own slot and the one free token.
        self.assertIn(f'llvm={self.llvm} jobs=2', kernel[0])
        # The OS kernel builder takes the target of the profile.
        self.assertIn('target=aarch64', kernel[0])
        self.assertIn(f'sysroot={self.root}', kernel[0])
        self.assertTrue((self.work / 'kernels/netbsd-EMBER64.img').is_file())
        # Nothing changed: the plan is ready and Ninja does not run.
        status, plan, log = self.build()
        self.assertEqual((status, log), (0, []))
        self.assertEqual({node['decision']['action'] for node in plan['nodes']}, {'ready'})
        # A new byacc recipe prepares byacc again and rebuilds the kernel, not Heimdal.
        self.write('ports/pkgsrc/devel/byacc/Makefile', 'DISTNAME= byacc-2\n')
        git(self.ports, 'commit', '-q', '-am', 'byacc 2')
        status, plan, log = self.build()
        self.assertEqual(status, 0)
        self.assertEqual([line.split()[0:2] for line in log], [['prepare', 'byacc-1.tgz'], ['kernel', 'EMBER64']])

    def test_an_amd64_kernel_is_built_once_without_a_kernel_image(self):
        profile = copy.deepcopy(PROFILE)
        profile['platform']['target'] = 'amd64'
        profile['os']['kernels'] = ['GENERIC_ARL']
        status, plan, log = self.build(profile)
        self.assertEqual(status, 0)
        kernel = [line for line in log if line.startswith('kernel')]
        self.assertEqual([line.split()[1] for line in kernel], ['GENERIC_ARL'])
        self.assertIn('target=amd64', kernel[0])
        self.assertTrue((self.work / 'kernels/netbsd-GENERIC_ARL').is_file())
        self.assertFalse((self.work / 'kernels/netbsd-GENERIC_ARL.img').exists())
        record = json.loads((self.work / profile_build.record_name('os:kernel:GENERIC_ARL')).read_text())
        self.assertEqual(sorted(record['outputs']), ['netbsd-GENERIC_ARL'])
        # The record has all outputs of the node: the next build is ready.
        status, plan, log = self.build(profile)
        self.assertEqual((status, log), (0, []))
        self.assertEqual({node['decision']['action'] for node in plan['nodes']}, {'ready'})

    def test_a_kernel_configuration_outside_the_os_is_built_by_its_path(self):
        trials = self.root / 'trials'
        self.write('trials/EMBER64_TRIAL', 'include "arch/evbarm/conf/EMBER64"\n')
        self.config['kernel_configs'] = [str(trials)]
        self.write('config.json', json.dumps(self.config))
        profile = copy.deepcopy(PROFILE)
        profile['os']['kernels'] = ['EMBER64_TRIAL']
        plan = self.plan(profile, state=self.work, selected_sources=self.config['selected_sources'],
                         kernel_configs=[str(trials)])
        self.log.write_text('')
        with redirect_stderr(io.StringIO()):
            status = profile_build.build(plan, work=self.work, command=self.command, ninja=NINJA, jobs=2)
        self.assertEqual(status, 0)
        kernel = [line for line in self.log.read_text().splitlines() if line.startswith('kernel')]
        self.assertEqual([line.split()[1] for line in kernel], [str(trials / 'EMBER64_TRIAL')])
        self.assertTrue((self.work / 'kernels/netbsd-EMBER64_TRIAL.img').is_file())

    def test_new_work_reuses_sources_and_repairs_only_a_missing_manifest(self):
        self.assertEqual(self.build()[0], 0)
        first = profile_build._record(self.work, 'source:EMBER_BYACC_SOURCE')
        self.work = self.root / 'other'
        self.command[-1] = str(self.work)
        status, plan, log = self.build()
        self.assertEqual(status, 0)
        self.assertNotIn('ports:pkgsrc-export', self.nodes(plan))
        self.assertEqual([line.split()[0] for line in log], ['kernel'])
        tree = Path(first['outputs']['EMBER_BYACC_SOURCE'])
        self.assertIn(str(tree), log[0])
        marker = tree / 'emberbsd-prepared-source.json'
        for break_tree in (marker.unlink, lambda: marker.write_text('changed manifest'),
                           lambda: (tree / 'unexpected').touch()):
            break_tree()
            status, _, log = self.build()
            self.assertEqual(status, 0)
            self.assertEqual(log, ['prepare byacc-1.tgz'])
            self.assertTrue(marker.is_file())

    def test_a_missing_output_runs_just_its_producer_with_the_same_key(self):
        status, plan, _ = self.build()
        self.assertEqual(status, 0)
        node_id = 'os:kernel:EMBER64'
        key = self.nodes(plan)[node_id]['input_key']
        image = self.work / 'kernels/netbsd-EMBER64.img'
        image.unlink()
        self.assertTrue((self.work / profile_build.record_name(node_id)).is_file())
        status, plan, log = self.build()
        self.assertEqual(status, 0)
        self.assertEqual(self.nodes(plan)[node_id]['input_key'], key)
        self.assertEqual([line.split()[0] for line in log], ['kernel'])
        self.assertTrue(image.is_file())
        self.assertEqual(self.build()[2], [])

    def test_local_changes_run_the_kernel_on_each_build(self):
        self.write('os/sys/arch/evbarm/conf/EMBER64', 'include "arch/evbarm/conf/std"\n# local\n')
        for _ in range(2):
            status, _, log = self.build()
            self.assertEqual(status, 0)
            self.assertEqual(sum(line.startswith('kernel') for line in log), 1)

    def test_failed_producer_leaves_no_record_and_is_planned_again(self):
        failure = self.write('log.fail', '')
        status, _, _ = self.build()
        self.assertNotEqual(status, 0)
        failure.unlink()
        status, plan, log = self.build()
        self.assertEqual(status, 0)
        actions = {node['id']: node['decision']['action'] for node in plan['nodes']}
        self.assertEqual(actions['os:kernel:EMBER64'], 'build')
        self.assertEqual(actions['source:EMBER_BYACC_SOURCE'], 'ready')
        self.assertFalse(any(line.startswith('prepare') for line in log))

    def test_missing_distfile_fails_its_source_and_stops_the_consumers(self):
        (self.root / 'distfiles/heimdal-7.tar.gz').unlink()
        status, _, log = self.build()
        self.assertNotEqual(status, 0)
        # The producer of Heimdal fails; the kernel does not start.
        self.assertFalse(any(line.startswith('kernel') for line in log))
        self.assertFalse((self.work / profile_build.record_name('source:EMBER_HEIMDAL_SOURCE')).exists())

    def test_failed_rebuild_does_not_revive_the_old_result(self):
        self.assertEqual(self.build()[0], 0)
        failure = self.write('log.fail', '')
        # The builder removes the old outputs, then fails.
        self.write('os/ember/build-kernel.sh', KERNEL.replace('LOG', str(self.log)).replace(
            'out=$1;', 'rm -f "$1/netbsd-$2" "$1/netbsd-$2.img"\nout=$1;'))
        git(self.os, 'commit', '-q', '-am', 'builder removes outputs first')
        plan = self.plan(state=self.work,
                         selected_sources=self.config['selected_sources'])
        with redirect_stderr(io.StringIO()):
            self.assertNotEqual(profile_build.build(plan, work=self.work, command=self.command, ninja=NINJA, jobs=2), 0)
        failure.unlink()
        status, plan, log = self.build()
        self.assertEqual(status, 0)
        self.assertEqual(sum(line.startswith('kernel') for line in log), 1)

    def test_paths_with_spaces_and_dollars_reach_the_runner(self):
        plan = self.plan(selected_sources=self.config['selected_sources'])
        text = profile_build.ninja_file(plan, command=['/a b/python', '$HOME'])
        self.assertIn("command = '/a b/python' '$$HOME' --node $id --key $key", text)


class BuilderSourcesTests(ProfileFixture):
    """build-sysroot.py and build-os-release.py prepare the sources of their build plan."""

    class Builder:
        @classmethod
        def prepared_source_profile(cls, options):
            return ['MKX11=no'], (('lib', frozenset(('dependall',))),)

    def setUp(self):
        super().setUp()
        for path, text in (('scripts/source-inputs/byacc/source.py', "PACKAGE = 'devel/byacc'\n" + PRODUCER),
                           ('scripts/source-inputs/heimdal/source.py', "PACKAGE = 'security/heimdal'\n" + PRODUCER),
                           ('pkgsrc/devel/editline/distinfo', 'SHA512 (libedit-1.tar.gz) = 00\n'
                                                              'Size (libedit-1.tar.gz) = 1 bytes\n')):
            self.write('ports/' + path, text)
        git(self.ports, 'add', '-A')
        git(self.ports, 'commit', '-q', '-m', 'producers')
        prefix = Path(self.native.bundle_root)
        (prefix / 'bin/mksh').symlink_to(shutil.which('sh'))
        self.write('prefix/bin/gpatch', '#!/bin/sh\n', 0o755)
        for name in ('byacc-1.tgz', 'heimdal-7.tar.gz', 'libedit-1.tar.gz'):
            self.write('distfiles/' + name, name)
        self.llvm = self.write('llvm/llvm-source.json', '{}').parent
        self.log = self.root / 'log'
        os.environ['TEST_LOG'] = str(self.log)
        self.addCleanup(os.environ.pop, 'TEST_LOG', None)
        workspace.create(str(self.root / 'sdk-work'), target='aarch64')

    def options(self, **changes):
        return {'sdk': str(self.root / 'sdk-work'), 'os': str(self.os), 'ports': str(self.ports),
                'sdk-source': str(self.sdk), 'host-prefix': self.native.bundle_root, 'target': 'aarch64',
                'llvm-source': str(self.llvm), 'distdir': str(self.root / 'distfiles'), 'jobs': 2} | changes

    def test_source_plan_uses_the_resolved_job_budget(self):
        with mock.patch.object(build_profile, 'source_plan', wraps=build_profile.source_plan) as plan:
            self.select(self.options(plan=True, jobs=12))
        self.assertEqual(plan.call_args.kwargs['jobs'], 12)

    def test_builder_runs_sources_together_after_one_export(self):
        import threading
        readers = threading.Barrier(2, timeout=15)
        original = profile_build.run_node
        prepared = []
        counts = []
        active = 0
        lock = threading.Lock()

        def run(work, node, key, config):
            nonlocal active
            if node == 'ports:pkgsrc-export':
                original(work, node, key, config)
                prepared.append(node)
                return
            self.assertEqual(prepared, ['ports:pkgsrc-export'])
            with lock:
                active += 1
                counts.append(active)
                first_pair = len(counts) <= 2
            try:
                if first_pair:
                    readers.wait()
                return original(work, node, key, config)
            finally:
                with lock:
                    active -= 1

        with mock.patch.object(profile_build, 'run_node', run):
            self.select(self.options(jobs=2))
        self.assertEqual(len(counts), 3)
        self.assertEqual(max(counts), 2)

    def select(self, options):
        log = self.log

        def libedit(ports, archive, output, patch_tool):
            # The SDK libedit producer; its own tests cover the tree.
            os.makedirs(output)
            Path(output, 'libedit-source.json').write_text(os.path.basename(archive))
            with open(log, 'a') as stream:
                stream.write('prepare ' + os.path.basename(archive) + '\n')

        self.log.write_text('')
        with mock.patch('emberbsd_sdk.libedit.prepare_source', libedit):
            result = profile_build.builder_sources(options, self.Builder, required_sources=self.required_sources,
                                                   native=self.native)
        return result, self.log.read_text().splitlines()

    def test_the_plan_names_the_sources_and_the_build_prepares_them_once(self):
        prepared = self.root / 'sdk-work' / profile_build.BUILDER_SOURCES
        options = self.options(plan=True)
        result, log = self.select(options)
        self.assertEqual(sorted(result['prepare']), ['ports:pkgsrc-export', 'source:EMBER_BYACC_SOURCE',
                                                     'source:EMBER_HEIMDAL_SOURCE', 'source:EMBER_LIBEDIT_SOURCE'])
        self.assertEqual(log, [])
        self.assertFalse(prepared.exists())
        options = self.options()
        result, log = self.select(options)
        self.assertIsNone(result)
        self.assertEqual(sorted(log), ['prepare byacc-1.tgz', 'prepare heimdal-7.tar.gz', 'prepare libedit-1.tar.gz'])
        for name, manifest, archive in (('byacc-source', 'emberbsd-prepared-source.json', 'byacc-1.tgz'),
                                        ('heimdal-source', 'emberbsd-prepared-source.json', 'heimdal-7.tar.gz'),
                                        ('libedit-source', 'libedit-source.json', 'libedit-1.tar.gz')):
            path = Path(options[name])
            self.assertEqual(path.parent, Path(workspace.cache_root(options['host-prefix'])) / 'prepared-sources')
            self.assertEqual((path / manifest).read_text(), archive)
        self.assertEqual(options['llvm-source'], str(self.llvm))
        # The next build and its plan use the same trees and prepare nothing.
        for changes in ({}, {'plan': True}):
            again = self.options(**changes)
            self.assertEqual(self.select(again), (None, []))
            self.assertEqual(again['byacc-source'], options['byacc-source'])

    def test_a_missing_distdir_stops_before_the_producer(self):
        options = self.options()
        del options['distdir']
        with self.assertRaisesRegex(SDKError, '--distdir'):
            self.select(options)
        self.assertEqual(self.log.read_text(), '')

    def test_a_source_without_a_producer_is_refused_before_all_producers(self):
        # release.select names LLVM; no common producer prepares it.
        for changes in ({}, {'plan': True}):
            options = self.options(**changes)
            del options['llvm-source']
            with self.assertRaisesRegex(SDKError, r'EMBER_LLVM_SOURCE \(.*release.select.*\): select --llvm-source'):
                self.select(options)
        self.assertFalse((self.root / 'sdk-work' / profile_build.BUILDER_SOURCES).exists())

    def test_the_walk_has_the_flags_and_directories_of_the_build(self):
        walks = []
        original = self.required_sources
        self.required_sources = lambda traversals, flags: walks.append((traversals, flags)) or original(traversals, flags)
        cases = (({}, ['MKCXX=yes', 'MKLIBCXX=yes'], ['lib']),
                 ({'base-cxx': False}, ['MKCXX=yes', 'MKLIBCXX=no'], ['lib']),
                 ({'c-foundation': True}, ['MKCXX=no', 'MKLIBCXX=no'],
                  ['etc/mtree', 'include', 'sys', 'lib/libpthread', 'lib/libedit', 'lib/libossaudio',
                   'lib/csu', 'lib/libc']))
        for changes, cxx, directories in cases:
            with self.subTest(changes=changes):
                walks.clear()
                self.Builder.FLAGS = ('MKCXX=yes', 'MKLIBCXX=no')
                self.select(self.options(plan=True, **changes))
                traversals, flags = walks[0]
                self.assertEqual([flag for flag in flags if flag.startswith('MK') and 'CXX' in flag], cxx)
                self.assertEqual([path for path, _ in traversals], ['tools'] + directories)
        # GCC keeps the flags of its builder.
        walks.clear()
        self.select(self.options(plan=True, **{'compiler-family': 'gcc'}))
        self.assertNotIn('MKCXX=yes', walks[0][1])

    def test_the_sdk_must_be_a_workspace_of_the_target(self):
        with self.assertRaisesRegex(SDKError, '--sdk is not a Prebuild SDK workspace for aarch64'):
            self.select(self.options(sdk=str(self.root / 'other')))


if __name__ == '__main__':
    unittest.main()
