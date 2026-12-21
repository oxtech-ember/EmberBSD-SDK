# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Check where release producers import the common base C++ runtime."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_core import SDK_SOURCE
from emberbsd_sdk.errors import SDKError
from emberbsd_sdk.llvm_sysroot import LLVMCoordinator
from emberbsd_sdk.os_release_builder import OSReleaseBuilder, compact_header_trace, producer_commands
from emberbsd_sdk.sysroot_builder import SysrootBuilder


class ReleaseRuntimeSequenceTests(unittest.TestCase):
    def test_compact_trace_preserves_paths_and_later_appends(self):
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp, 'gettext-libtool/current/gnu-headers.trace')
            trace.parent.mkdir(parents=True)
            lines = b'/dest/usr/include/a.h\n/dest/usr/include/b.h\n'
            trace.write_bytes(lines * 30000)
            compact_header_trace(tmp)
            self.assertEqual(trace.read_bytes(), lines)
            with trace.open('ab') as stream:
                stream.write(b'/dest/usr/include/c.h\n')
            before = trace.stat()
            compact_header_trace(tmp)
            self.assertEqual(trace.stat().st_ino, before.st_ino)
            self.assertEqual(trace.read_bytes(), lines + b'/dest/usr/include/c.h\n')
            partial = lines * 30000 + b'/dest/usr/include/incomplete'
            trace.write_bytes(partial)
            compact_header_trace(tmp)
            self.assertEqual(trace.read_bytes(), partial)

    def test_release_builder_releases_shared_export_lock_after_failure(self):
        from unittest import mock
        builder = OSReleaseBuilder.__new__(OSReleaseBuilder)
        builder.pkgsrc_export_lock = 123
        with mock.patch.object(SysrootBuilder, 'run', side_effect=SDKError('build stopped')), \
             mock.patch('emberbsd_sdk.workspace.release_shared_pkgsrc_export') as release:
            with self.assertRaisesRegex(SDKError, 'build stopped'):
                builder.run()
        release.assert_called_once_with(123)
        self.assertIsNone(builder.pkgsrc_export_lock)

    def test_gettext_preflight_checks_the_ports_host_tools_before_building_libs(self):
        builder = OSReleaseBuilder({'target': 'aarch64', 'compiler-family': 'clang', 'sdk': '/sdk',
                                    'runtime-work': '/work/runtime', 'destination': '/stage'})
        builder.paths = {'gettext-source': '/gettext', 'python': '/host/bin/python',
                         'ports': '/ports', 'sdk-source': '/sdk', 'host-prefix': '/host'}
        builder.native_selection = {'compiler': {'family': 'clang'}}
        def prepared(coordinator):
            coordinator.headers = builder

        with patch.object(SysrootBuilder, 'preflight'), patch.object(LLVMCoordinator, 'prepare', prepared), \
                patch.object(builder, 'capture', side_effect=SDKError('missing native tool: gsed')) as capture:
            with self.assertRaisesRegex(SDKError, 'missing native tool: gsed'):
                builder.preflight()
            for plan in (False, True):
                with self.subTest(plan=plan), self.assertRaisesRegex(SDKError, 'missing native tool: gsed'):
                    builder.options['plan'] = plan
                    builder.run()
        args = capture.call_args.args
        self.assertEqual(args[:-1], ('/host/bin/python', '-B',
                         '/ports/profiles/common-build-tools/cross/prepare-native-tools.py',
                         '--sdk-source', '/sdk', 'write', '--host-prefix', '/host',
                         '--compiler-family', 'clang', '--output'))
        self.assertFalse(Path(args[-1]).parent.exists())

    def test_release_reuse_normalizes_prepared_source_metadata(self):
        builder = object.__new__(OSReleaseBuilder)
        record = {'format': 'emberbsd-prepared-source', 'version': 1,
                  'package': 'devel/gettext', 'tree_sha256': 'a' * 64,
                  'identity': {'owner_sha256': 'b' * 64}}
        result = builder.reuse_signature({'flags': ['EMBER_BUILD_ID=old'],
                                          'common_sources': {'gettext': record}})
        self.assertNotIn('identity', result['common_sources']['gettext'])
        self.assertEqual(result['flags'], [])

    def test_optional_gnu_sources_reach_release_and_set_checks(self):
        """Each optional GNU prepared source reaches the release flags and each producer command."""
        for package in ['rcs', 'diffutils', 'grep']:
            with self.subTest(package=package):
                key = package.replace('_', '-')
                upper = package.upper()
                paths = {name: '/sdk/' + name for name in (
                    'compiler', 'runtime-prefix', 'llvm-source', 'llvm-unwind', 'llvm-resource',
                    'libedit-source', f'{key}-source', 'objects', 'tools', 'destination', 'os')}
                selection = {'format': 'emberbsd-host-prefix', 'version': 2,
                             'bundle_root': '/host',
                             'tools': {'cc': '/host/clang', 'cxx': '/host/clang++', 'gmake': '/host/gmake'},
                             'compiler': {'family': 'clang', 'triplet': 'aarch64-apple-darwin27.0.0'},
                             'abi_flags': {name: [] for name in ('cppflags', 'cflags', 'cxxflags', 'ldflags')}}
                flags, commands = producer_commands('aarch64', paths, {}, 'a' * 40, 1, '2',
                                    '/host/sh', compiler_family='clang', base_cxx=True,
                                    install_base_cxx=True, native_selection=selection)
                for flag in (f'EMBER_{upper}_SOURCE=/sdk/{key}-source', 'HOST_GMAKE=/host/gmake',
                             'EMBER_HOST_GNU_TRIPLE=aarch64-apple-darwin27.0.0'):
                    self.assertIn(flag, flags)
                    for command in commands:
                        self.assertIn(flag, command)

    def test_optional_sources_reach_release_and_set_checks(self):
        """Each optional prepared source reaches the release flags and each producer command."""
        for package in ['ekermit', 'nvi', 'top', 'libpcap', 'tcpdump', 'tcp_wrappers', 'ppp']:
            with self.subTest(package=package):
                key = package.replace('_', '-')
                upper = package.upper()
                paths = {name: '/sdk/' + name for name in (
                    'compiler', 'runtime-prefix', 'llvm-source', 'llvm-unwind', 'llvm-resource',
                    'libedit-source', f'{key}-source', 'objects', 'tools', 'destination', 'os')}
                selection = {'format': 'emberbsd-host-prefix', 'version': 2,
                             'bundle_root': '/host',
                             'tools': {'cc': '/host/clang', 'cxx': '/host/clang++'},
                             'compiler': {'family': 'clang', 'triplet': 'aarch64-apple-darwin27.0.0'},
                             'abi_flags': {name: [] for name in ('cppflags', 'cflags', 'cxxflags', 'ldflags')}}
                flags, commands = producer_commands('aarch64', paths, {}, 'a' * 40, 1, '2',
                                    '/host/sh', compiler_family='clang', base_cxx=True,
                                    install_base_cxx=True, native_selection=selection)
                self.assertIn(f'EMBER_{upper}_SOURCE=/sdk/{key}-source', flags)
                for command in commands:
                    self.assertIn(f'EMBER_{upper}_SOURCE=/sdk/{key}-source', command)

    def test_ntp_sources_reach_release_and_set_checks(self):
        paths = {name: '/sdk/' + name for name in (
            'compiler', 'runtime-prefix', 'llvm-source', 'llvm-unwind', 'llvm-resource',
            'libedit-source', 'iscsi-source', 'ntp-source', 'libopts-source', 'objects', 'tools', 'destination', 'os')}
        selection = {'format': 'emberbsd-host-prefix', 'version': 2,
                     'bundle_root': '/host',
                     'tools': {'cc': '/host/clang', 'cxx': '/host/clang++'},
                     'compiler': {'family': 'clang', 'triplet': 'aarch64-apple-darwin27.0.0'},
                     'abi_flags': {name: [] for name in ('cppflags', 'cflags', 'cxxflags', 'ldflags')}}
        flags, commands = producer_commands('aarch64', paths, {}, 'a' * 40, 1, '2',
                            '/host/sh', compiler_family='clang', base_cxx=True,
                            install_base_cxx=True, native_selection=selection)
        self.assertIn('EMBER_ISCSI_SOURCE=/sdk/iscsi-source', flags)
        for command in commands:
            self.assertIn('EMBER_ISCSI_SOURCE=/sdk/iscsi-source', command)
        for flag in ('EMBER_NTP_SOURCE=/sdk/ntp-source', 'EMBER_LIBOPTS_SOURCE=/sdk/libopts-source'):
            self.assertIn(flag, flags)
            for command in commands:
                self.assertIn(flag, command)

    def test_optional_tdb_source_reaches_release_and_set_checks(self):
        paths = {name: '/sdk/' + name for name in (
            'compiler', 'runtime-prefix', 'llvm-source', 'llvm-unwind', 'llvm-resource',
            'libedit-source', 'tdb-source', 'nvi-source', 'objects', 'tools', 'destination', 'os')}
        selection = {'format': 'emberbsd-host-prefix', 'version': 2,
                     'bundle_root': '/host',
                     'tools': {'cc': '/host/clang', 'cxx': '/host/clang++', 'python': '/host/python'},
                     'compiler': {'family': 'clang', 'triplet': 'aarch64-apple-darwin27.0.0'},
                     'abi_flags': {name: [] for name in ('cppflags', 'cflags', 'cxxflags', 'ldflags')}}
        flags, commands = producer_commands('aarch64', paths, {}, 'a' * 40, 1, '2',
                            '/host/sh', compiler_family='clang', base_cxx=True,
                            install_base_cxx=True, native_selection=selection)
        for flag in ('EMBER_TDB_SOURCE=/sdk/tdb-source', 'EMBER_NVI_SOURCE=/sdk/nvi-source',
                     'HOST_PYTHON=/host/python'):
            self.assertIn(flag, flags)
            for command in commands:
                self.assertIn(flag, command)

    def test_gettext_libtool_uses_final_foundation_and_tool_paths(self):
        from emberbsd_sdk.os_release_builder import gettext_libtool_command
        paths = {name: '/sdk/' + name for name in (
            'python', 'ports', 'sdk-source', 'host-prefix', 'compiler', 'tools',
            'destination', 'objects', 'pkgsrc-export', 'llvm-runtime-stage', 'llvm-runtime-base')}
        command = gettext_libtool_command(paths, '/usr/bin/git', 'aarch64', '2', 'clang', 'clang')
        self.assertEqual(command[0], '/sdk/python')
        self.assertIn('/sdk/ports/profiles/common-build-tools/cross/prepare-libtool.py', command)
        self.assertEqual(command[command.index('--sysroot') + 1], '/sdk/destination/dest')
        self.assertEqual(command[command.index('--output') + 1], '/sdk/tools/gettext-libtool')
        # The producer locks the prefix in its own lock directory.
        self.assertNotIn('--lock-directory', command)
        self.assertEqual(command[command.index('--runtime-stage') + 1], '/sdk/llvm-runtime-stage')
        self.assertEqual(command[command.index('--runtime-base') + 1], '/sdk/llvm-runtime-base')

    def test_gettext_libtool_reads_the_selected_pkgsrc_export_stage(self):
        from emberbsd_sdk.os_release_builder import gettext_libtool_command
        paths = {name: '/sdk/' + name for name in (
            'python', 'ports', 'sdk-source', 'host-prefix', 'compiler', 'tools', 'destination', 'objects')}
        paths['pkgsrc-export'] = '/sdk/stages/pkgsrc-export/' + 'f' * 64
        command = gettext_libtool_command(paths, '/usr/bin/git', 'aarch64', '2', 'clang', 'clang')
        self.assertEqual(command[command.index('--pkgsrc-export') + 1], paths['pkgsrc-export'])
        self.assertNotIn('--distdir', command)
        paths['distdir'] = '/shared/distfiles'
        command = gettext_libtool_command(paths, '/usr/bin/git', 'aarch64', '2', 'clang', 'clang')
        self.assertEqual(command[command.index('--distdir') + 1], paths['distdir'])

    def test_gettext_libtool_finds_the_database_of_a_moved_host_prefix(self):
        from emberbsd_sdk.os_release_builder import gettext_libtool_command
        paths = {name: '/sdk/' + name for name in (
            'python', 'ports', 'sdk-source', 'host-prefix', 'compiler', 'tools', 'destination', 'objects')}
        paths['pkgsrc-export'] = '/sdk/stages/pkgsrc-export/' + 'f' * 64
        command = gettext_libtool_command(paths, '/usr/bin/git', 'aarch64', '2', 'clang', 'clang')
        self.assertNotIn('--native-makeconf', command)
        # The recorded paths select the mk.conf; the command reads no host file.
        paths['native-makeconf'] = '/sdk/host-prefix/etc/mk.conf'
        command = gettext_libtool_command(paths, '/usr/bin/git', 'aarch64', '2', 'clang', 'clang')
        self.assertEqual(command[command.index('--native-makeconf') + 1], paths['native-makeconf'])

    def test_pkgsrc_export_stage_is_selected_and_prepared_before_the_os_build(self):
        import json, os, tempfile
        from pathlib import Path
        from unittest import mock
        from emberbsd_sdk.errors import SDKError
        from emberbsd_sdk.os_release_builder import OSReleaseBuilder
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'ports/scripts').mkdir(parents=True)
            (root / 'ports/scripts/pkgsrc-source-identity.py').write_text(
                'import fcntl, os\n'
                'def open_stage_lock(directory, operation):\n'
                '    path = os.path.join(os.path.dirname(directory), ".lock-" + os.path.basename(directory))\n'
                '    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)\n'
                '    fcntl.flock(fd, operation)\n'
                '    return fd\n'
                'def verify_shared_export(directory, ports_root, git, sdk_source, patch):\n'
                '    return os.path.join(directory, "pkgsrc")\n')
            (root / 'sdk').mkdir()
            (root / 'destination').mkdir()
            builder = OSReleaseBuilder.__new__(OSReleaseBuilder)
            builder.paths = {'ports': str(root / 'ports'), 'sdk': str(root / 'sdk'), 'python': '/host/python',
                             'git': '/host/git', 'sdk-source': '/source/sdk', 'gettext-source': '/sdk/gettext',
                             'destination': str(root / 'destination'), 'os': '/os',
                             'host-prefix': str(root / 'host')}
            builder.native = mock.Mock(bundle_root='/host')
            builder.options = {'pkgsrc-export-root': str(root / 'shared/pkgsrc-export')}
            builder.pkgsrc_export_lock = None
            builder.verification = None
            builder.receipt = {}
            builder.sources = {'os': {'commit': 'a' * 40}}
            calls, key = [], 'e' * 64
            stage = str(root / 'shared/pkgsrc-export' / key)
            replies = {'fingerprint': {'fingerprint': key}, 'prepare': {'directory': stage, 'fingerprint': key, 'reused': True}}
            def capture(*argv):
                calls.append(argv)
                if argv[3] == 'prepare':
                    Path(argv[4]).mkdir(parents=True, exist_ok=True)
                return json.dumps(replies[argv[3]]), ''
            builder.capture = capture
            selector = mock.Mock(**{'tool.return_value': '/host/bin/gpatch'})
            with mock.patch('emberbsd_sdk.native_toolset.load_host_prefix', return_value=selector):
                # An older Ports pin cannot silently select another producer.
                with self.assertRaisesRegex(SDKError, 'Ports source lacks the current pkgsrc export producer'):
                    builder.select_pkgsrc_export()
                self.assertNotIn('pkgsrc-export', builder.paths)
                self.assertEqual(calls, [])
                (root / 'ports/scripts/pkgsrc-export-stage.py').write_text('')
                builder.select_pkgsrc_export()
                self.assertEqual(builder.paths['pkgsrc-export'], stage)
                self.assertNotIn('native-makeconf', builder.paths)
                # The mk.conf of a moved host prefix names its package database.
                (root / 'host/etc').mkdir(parents=True)
                (root / 'host/etc/mk.conf').write_text('PKG_DBDIR= ' + str(root / 'host/pkgdb') + '\n')
                builder.select_pkgsrc_export()
                self.assertEqual(builder.paths['native-makeconf'], os.path.realpath(root / 'host/etc/mk.conf'))
                self.assertEqual(calls[-1], ('/host/python', '-B', str(root / 'ports/scripts/pkgsrc-export-stage.py'),
                                             'fingerprint', '--sdk-source', '/source/sdk',
                                             '--git', '/host/git', '--patch', '/host/bin/gpatch'))
                # The stage is prepared as its own step before the first OS command.
                events = []
                builder.signature = {}
                builder.flags, builder.release_commands = [], [['/tools/bin/nbmake-evbarm', 'tools']]
                def dispatch(command):
                    events.append(('dispatch', calls[-1][3]))
                    raise SDKError('stop after the commands')
                builder.dispatch = dispatch
                builder.verify_runtime = mock.Mock(side_effect=AssertionError('runtime verified again'))
                with self.assertRaisesRegex(SDKError, 'stop after the commands'):
                    builder.build_payload()
                self.assertEqual(events, [('dispatch', 'prepare')])
                self.assertEqual(calls[-1][3:5], ('prepare', str(root / 'shared/pkgsrc-export')))
                self.assertEqual(builder.receipt['pkgsrc_export'], {'fingerprint': key, 'reused': True})
                self.assertTrue(os.path.isdir(root / 'shared/pkgsrc-export'))
                from emberbsd_sdk.workspace import release_shared_pkgsrc_export
                release_shared_pkgsrc_export(builder.pkgsrc_export_lock)
                builder.pkgsrc_export_lock = None
                # A present stage still needs the held identity check, but
                # no second fingerprint or prepare process.
                Path(stage).mkdir()
                calls.clear()
                builder.prepare_pkgsrc_export()
                self.assertEqual(calls, [])
                self.assertEqual(builder.receipt['pkgsrc_export'], dict(fingerprint=key, reused=True))
                release_shared_pkgsrc_export(builder.pkgsrc_export_lock)
                builder.pkgsrc_export_lock = None
                with mock.patch('emberbsd_sdk.workspace.hold_shared_pkgsrc_export',
                                side_effect=SDKError('stale export')):
                    with self.assertRaisesRegex(SDKError, 'stale export'):
                        builder.prepare_pkgsrc_export()
                self.assertEqual(calls, [])
                Path(stage).rmdir()
                # A stage for other inputs is refused.
                replies['prepare'] = dict(replies['prepare'], directory=stage[:-1] + 'd')
                with self.assertRaisesRegex(SDKError, 'pkgsrc export stage differs'):
                    builder.prepare_pkgsrc_export()
                replies['fingerprint'] = {'fingerprint': 'short'}
                with self.assertRaisesRegex(SDKError, 'invalid pkgsrc export fingerprint'):
                    builder.select_pkgsrc_export()

    def test_profile_shares_export_fingerprint_only_for_same_tools_and_sources(self):
        import json
        from unittest import mock
        from emberbsd_sdk.verification_receipts import RunReceipts
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            builder = object.__new__(OSReleaseBuilder)
            tool = root / builder.PKGSRC_EXPORT_STAGE
            tool.parent.mkdir(parents=True)
            tool.write_text('export')
            builder.paths = {'gettext-source': '/gettext', 'ports': str(root), 'host-prefix': str(root)}
            builder.options = {'pkgsrc-export-root': str(root / 'exports')}
            builder.pkgsrc_export_command = lambda action: [str(tool), action]
            builder.sources = {name: {'commit': 'a' * 40} for name in ('ports', 'sdk')}
            builder.verification = RunReceipts()
            builder.verification.profile_cache = root / 'cache'
            builder.capture = mock.Mock(return_value=(json.dumps({'fingerprint': 'a' * 64}), ''))
            builder.select_pkgsrc_export()
            builder.select_pkgsrc_export()
            self.assertEqual(builder.capture.call_count, 1)
            builder.sources['ports']['commit'] = 'b' * 40
            builder.select_pkgsrc_export()
            tool.write_text('new export')
            builder.select_pkgsrc_export()
            self.assertEqual(builder.capture.call_count, 3)

    def test_gettext_release_builds_foundation_before_distribution(self):
        paths = {name: '/sdk/' + name for name in (
            'compiler', 'runtime-prefix', 'llvm-source', 'llvm-unwind', 'llvm-resource',
            'libedit-source', 'gettext-source', 'libxml2-source', 'objects', 'tools', 'destination', 'os',
            'python', 'ports', 'sdk-source', 'host-prefix', 'git', 'llvm-runtime-stage', 'pkgsrc-export')}
        roles = ('cc', 'cxx', 'gmake', 'python', 'pkg-config', 'od', 'msgfmt', 'msgmerge',
                 'xgettext', 'msginit', 'msgconv', 'msgfilter', 'sed')
        selection = {'format': 'emberbsd-host-prefix', 'version': 2,
                     'bundle_root': '/host',
                     'tools': {role: '/host/' + role for role in roles},
                     'compiler': {'family': 'clang', 'triplet': 'host-triplet'},
                     'abi_flags': {name: [] for name in ('cppflags', 'cflags', 'cxxflags', 'ldflags')}}
        flags, commands = producer_commands('aarch64', paths, {}, 'a' * 40, 1, '2',
                            '/host/sh', compiler_family='clang', base_cxx=True,
                            install_base_cxx=True, native_selection=selection)
        self.assertEqual(commands[0][-2:], ['tools', 'kernel=EMBER64'])
        self.assertEqual(commands[1][-1], 'libs')
        self.assertIn('profiles/common-build-tools/cross/prepare-libtool.py', commands[2][2])
        self.assertEqual(commands[3][-1], 'distribution')
        paths['distdir'] = '/shared/distfiles'
        cached_flags, cached = producer_commands('aarch64', paths, {}, 'a' * 40, 1, '2',
                            '/host/sh', compiler_family='clang', base_cxx=True,
                            install_base_cxx=True, native_selection=selection)
        self.assertEqual(cached_flags, flags)
        self.assertEqual(cached[:2] + cached[3:], commands[:2] + commands[3:])
        self.assertEqual(cached[2][cached[2].index('--distdir') + 1], paths['distdir'])

    def test_gettext_cxx_sysroot_imports_runtime_at_final_sets_check(self):
        paths = {name: '/sdk/' + name for name in (
            'compiler', 'runtime-prefix', 'llvm-source', 'llvm-unwind', 'llvm-resource',
            'libedit-source', 'gettext-source', 'libxml2-source', 'objects', 'tools', 'destination', 'os',
            'python', 'ports', 'sdk-source', 'host-prefix', 'git', 'llvm-runtime-stage', 'pkgsrc-export')}
        roles = ('cc', 'cxx', 'gmake', 'python', 'pkg-config', 'od', 'msgfmt', 'msgmerge',
                 'xgettext', 'msginit', 'msgconv', 'msgfilter', 'sed')
        selection = {'format': 'emberbsd-host-prefix', 'version': 2,
                     'bundle_root': '/host', 'tools': {role: '/host/' + role for role in roles},
                     'compiler': {'family': 'clang', 'triplet': 'host-triplet'},
                     'abi_flags': {name: [] for name in ('cppflags', 'cflags', 'cxxflags', 'ldflags')}}
        for target, kernel in (('aarch64', 'kernel=EMBER64'), ('earmv7hf', 'kernel=GENERIC')):
            with self.subTest(target=target):
                _, commands = producer_commands(target, paths, {}, 'a' * 40, 1, '2', '/host/sh',
                    compiler_family='clang', base_cxx=True, install_base_cxx=True,
                    native_selection=selection, continue_libs=True)
                self.assertEqual(commands[0][-1], kernel)
                self.assertEqual(commands[1][-1], 'libs')
                self.assertTrue(commands[2][2].endswith('/prepare-libtool.py'))
                self.assertEqual(commands[3][-1], 'distribution')
                self.assertEqual(commands[3][:4], ['/sdk/tools/bin/nbmake-evbarm', '-C', '/sdk/os', '-j2'])
                self.assertIn('EMBER_RELEASE_CONTINUE_DESTDIR=/sdk/destination/dest', commands[3])
                self.assertEqual(commands[4][-1], 'sets')
                self.assertEqual(len(commands), 5)
                self.assertIn('EMBER_SETS_SOURCE=/sdk/destination/llvm-sets', commands[-1])
                self.assertFalse(any(command[-1] == 'checkflist' for command in commands))

    def foundation(self, builder, destination):
        builder.paths = {'destination': destination, 'tools': destination + '/tools'}
        for name in ('dest/METALOG', 'dest/usr/include/sys/types.h', 'dest/usr/lib/libc.a', 'tools/bin/nbmake-evbarm'):
            path = Path(destination, name)
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_text(name)

    def test_runtime_import_hook_preserves_historical_checkflist_receipts(self):
        from tempfile import TemporaryDirectory
        for mode, commands, expected in (
            ('legacy', [['distribution'], ['checkflist'], ['sets']],
             ['distribution', 'import', 'checkflist', 'sets']),
            ('sets', [['libs'], ['libtool'], ['distribution'], ['sets']],
             ['libs', 'libtool', 'distribution', 'import', 'sets'])):
            with self.subTest(mode=mode), TemporaryDirectory() as destination:
                builder = OSReleaseBuilder.__new__(OSReleaseBuilder)
                self.foundation(builder, destination)
                builder.flags = ['MKCXX=yes', 'MKLIBCXX=yes']
                builder.signature = {} if mode == 'legacy' else {'distribution_after_libs': True}
                builder.options = {'target': 'aarch64'}
                builder.release_commands = commands
                builder.import_base_runtime = lambda: events.append('import')
                events = []
                class StopAfterSets(Exception):
                    pass
                def dispatch(command):
                    events.append(command[-1])
                    self.assertEqual(Path(destination, '.ember-libs-ready').exists(),
                                     mode == 'sets' and command[-1] == 'distribution')
                    if command[-1] == 'sets':
                        raise StopAfterSets
                builder.dispatch = dispatch
                with self.assertRaises(StopAfterSets):
                    builder.build_payload()
                self.assertEqual(events, expected)

    def test_continuation_requires_the_same_installed_foundation(self):
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as destination:
            builder = OSReleaseBuilder.__new__(OSReleaseBuilder)
            self.foundation(builder, destination)
            builder.signature = {'distribution_after_libs': True}
            builder.flags = ['MKCXX=yes', 'MKLIBCXX=yes']
            builder.options = {'target': 'aarch64'}
            builder.release_commands = [['libs'], ['libtool'], ['distribution']]
            dest = Path(destination, 'dest')
            def dispatch(command):
                if command == ['libtool']:
                    (dest / 'usr/lib/libc.a').write_text('replacement')
                self.assertNotEqual(command, ['distribution'])
            builder.dispatch = dispatch
            with self.assertRaisesRegex(SDKError, 'library destination changed'):
                builder.build_payload()

    def test_gettext_and_xml_reach_release_and_set_checks(self):
        paths = {name: '/sdk/' + name for name in (
            'compiler', 'runtime-prefix', 'llvm-source', 'llvm-unwind', 'llvm-resource',
            'libedit-source', 'gettext-source', 'libxml2-source', 'objects', 'tools', 'destination', 'os',
            'python', 'ports', 'sdk-source', 'host-prefix', 'git', 'llvm-runtime-stage', 'pkgsrc-export')}
        roles = ('cc', 'cxx', 'gmake', 'python', 'pkg-config', 'od', 'msgfmt', 'msgmerge',
                 'xgettext', 'msginit', 'msgconv', 'msgfilter', 'sed')
        selection = {'format': 'emberbsd-host-prefix', 'version': 2,
                     'bundle_root': '/host',
                     'tools': {role: '/host/' + role for role in roles},
                     'compiler': {'family': 'clang', 'triplet': 'host-triplet'},
                     'abi_flags': {name: [] for name in ('cppflags', 'cflags', 'cxxflags', 'ldflags')}}
        flags, commands = producer_commands('aarch64', paths, {}, 'a' * 40, 1, '2',
                            '/host/sh', compiler_family='clang', base_cxx=True,
                            install_base_cxx=True, native_selection=selection)
        for flag in ('EMBER_GETTEXT_SOURCE=/sdk/gettext-source',
                     'EMBER_LIBXML2_SOURCE=/sdk/libxml2-source',
                     'HOST_OD=/host/od', 'HOST_PKG_CONFIG=/host/pkg-config', 'HOST_PYTHON=/host/python',
                     'HOST_MSGINIT=/host/msginit',
                     'GNU_TARGET_LIBTOOL=/sdk/tools/bin/target-libtool',
                     'EMBER_TARGET_TOOL_DIR=/sdk/tools/gettext-libtool/current/target-tools'):
            self.assertIn(flag, flags)
            for command in commands:
                if command[0] != paths['python']:
                    self.assertIn(flag, command)

    def test_optional_texinfo_source_reaches_release_commands(self):
        paths = {name: '/sdk/' + name for name in (
            'compiler', 'runtime-prefix', 'llvm-source', 'llvm-unwind', 'llvm-resource',
            'libedit-source', 'texinfo-source', 'objects', 'tools', 'destination', 'os')}
        host = {'cc': {'path': '/sdk/host/bin/clang'}, 'c++': {'path': '/sdk/host/bin/clang++'}}
        _, commands = producer_commands('aarch64', paths, host, 'a' * 40, 1, '2',
                                        '/sdk/host/bin/sh', compiler_family='clang', base_cxx=True)
        for command in commands:
            self.assertIn('EMBER_TEXINFO_SOURCE=/sdk/texinfo-source', command)

    def test_texinfo_gnu_host_selection_reaches_release_and_set_checks(self):
        paths = {name: '/sdk/' + name for name in (
            'compiler', 'runtime-prefix', 'llvm-source', 'llvm-unwind', 'llvm-resource',
            'libedit-source', 'texinfo-source', 'objects', 'tools', 'destination', 'os')}
        selection = {'format': 'emberbsd-host-prefix', 'version': 2,
                     'bundle_root': '/host',
                     'tools': {'cc': '/host/clang', 'cxx': '/host/clang++', 'gmake': '/host/gmake'},
                     'compiler': {'family': 'clang', 'triplet': 'aarch64-apple-darwin27.0.0'},
                     'abi_flags': {name: [] for name in ('cppflags', 'cflags', 'cxxflags', 'ldflags')}}
        flags, commands = producer_commands('aarch64', paths, {}, 'a' * 40, 1, '2',
                            '/host/sh', compiler_family='clang', base_cxx=True,
                            install_base_cxx=True, native_selection=selection)
        for flag in ('HOST_GMAKE=/host/gmake', 'EMBER_HOST_GNU_TRIPLE=aarch64-apple-darwin27.0.0'):
            self.assertIn(flag, flags)
            for command in commands:
                self.assertIn(flag, command)

    def test_optional_byacc_source_reaches_release_commands(self):
        paths = {name: '/sdk/' + name for name in (
            'compiler', 'runtime-prefix', 'llvm-source', 'llvm-unwind', 'llvm-resource',
            'libedit-source', 'byacc-source', 'objects', 'tools', 'destination', 'os')}
        host = {'cc': {'path': '/sdk/host/bin/clang'}, 'c++': {'path': '/sdk/host/bin/clang++'}}
        _, commands = producer_commands('aarch64', paths, host, 'a' * 40, 1, '2',
                                        '/sdk/host/bin/sh', compiler_family='clang', base_cxx=True)
        for command in commands:
            self.assertIn('EMBER_BYACC_SOURCE=/sdk/byacc-source', command)

    def x11_flags(self, target='aarch64', family='clang', x11=True):
        paths = {name: '/sdk/' + name for name in (
            'compiler', 'runtime-prefix', 'llvm-source', 'llvm-unwind', 'llvm-resource',
            'libedit-source', 'objects', 'tools', 'destination', 'os')}
        if x11:
            paths['x11-source'] = '/sdk/xsrc'
        host = {'cc': {'path': '/sdk/host/bin/clang'}, 'c++': {'path': '/sdk/host/bin/clang++'}}
        return producer_commands(target, paths, host, 'a' * 40, 1, '2', '/sdk/host/bin/sh',
                                 compiler_family=family, base_cxx=family == 'clang')

    def test_x11_source_selects_x11_profile_and_sets(self):
        flags, commands = self.x11_flags()
        self.assertIn('MKX11=yes', flags)
        self.assertNotIn('MKX11=no', flags)
        self.assertIn('X11SRCDIR=/sdk/xsrc', flags)
        self.assertIn('MAKETARSETS=base comp etc xbase xcomp xetc xfont xserver', flags)
        for command in commands:
            if command[0] == '/sdk/host/bin/sh':
                self.assertIn('MKX11=yes', command)
                self.assertIn('X11SRCDIR=/sdk/xsrc', command)

    def test_default_profile_keeps_x11_disabled(self):
        flags, _ = self.x11_flags(x11=False)
        self.assertIn('MKX11=no', flags)
        self.assertNotIn('MKX11=yes', flags)
        self.assertFalse(any(flag.startswith('X11SRCDIR=') for flag in flags))
        self.assertIn('MAKETARSETS=base comp etc', flags)

    def test_x11_profile_requires_clang_aarch64(self):
        from emberbsd_sdk.errors import SDKError
        for target, family in (('amd64', 'clang'), ('aarch64', 'gcc')):
            with self.subTest(target=target, family=family), \
                    self.assertRaisesRegex(SDKError, 'X11 sets require'):
                self.x11_flags(target, family)

    def test_x11_source_must_match_os_pin(self):
        import json, tempfile
        from pathlib import Path
        from emberbsd_sdk.errors import SDKError
        from emberbsd_sdk.os_release_builder import check_x11_pin
        url = 'https://cdn.netbsd.org/pub/NetBSD/NetBSD-11.0/source/sets/xsrc.tgz'
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / 'ember').mkdir()
            (Path(root) / 'ember/source.json').write_text(json.dumps(
                {'x11SourceUrl': url, 'x11SourceSha512': 'a' * 128}))
            check_x11_pin(root, {'identity': {'url': url, 'sha512': 'a' * 128}})
            for identity in ({'url': url, 'sha512': 'b' * 128},
                             {'url': url + '.old', 'sha512': 'a' * 128}, {}):
                with self.subTest(identity=identity), self.assertRaisesRegex(SDKError, 'x11Source pin'):
                    check_x11_pin(root, {'identity': identity})

    def test_common_sources_reach_release_and_direct_make_commands(self):
        paths = {name: '/sdk/' + name for name in (
            'compiler', 'runtime-prefix', 'llvm-source', 'llvm-unwind', 'llvm-resource',
            'libedit-source', 'libarchive-source', 'libevent-source', 'libfido2-source', 'libcbor-source', 'expat-source', 'libfetch-source', 'openldap-source', 'unbound-source', 'wpa-source', 'mdns-source', 'dhcpcd-source', 'heimdal-source', 'openssh-source', 'objects', 'tools', 'destination', 'os')}
        host = {'cc': {'path': '/sdk/host/bin/clang'}, 'c++': {'path': '/sdk/host/bin/clang++'}}
        _, commands = producer_commands('aarch64', paths, host, 'a' * 40, 1, '2',
                                        '/sdk/host/bin/sh', compiler_family='clang', base_cxx=True)
        for command in commands:
            self.assertIn('EMBER_LIBARCHIVE_SOURCE=/sdk/libarchive-source', command)
            self.assertIn('EMBER_LIBEVENT_SOURCE=/sdk/libevent-source', command)
            self.assertIn('EMBER_LIBFIDO2_SOURCE=/sdk/libfido2-source', command)
            self.assertIn('EMBER_LIBCBOR_SOURCE=/sdk/libcbor-source', command)
            self.assertIn('EMBER_EXPAT_SOURCE=/sdk/expat-source', command)
            self.assertIn('EMBER_LIBFETCH_SOURCE=/sdk/libfetch-source', command)
            self.assertIn('EMBER_OPENLDAP_SOURCE=/sdk/openldap-source', command)
            self.assertIn('EMBER_UNBOUND_SOURCE=/sdk/unbound-source', command)
            self.assertIn('EMBER_WPA_SOURCE=/sdk/wpa-source', command)
            self.assertIn('EMBER_MDNS_SOURCE=/sdk/mdns-source', command)
            self.assertIn('EMBER_DHCPCD_SOURCE=/sdk/dhcpcd-source', command)
            self.assertIn('EMBER_HEIMDAL_SOURCE=/sdk/heimdal-source', command)
            self.assertIn('EMBER_OPENSSH_SOURCE=/sdk/openssh-source', command)

    def test_openssh_host_config_tools_are_optional_and_forwarded(self):
        names = ('compiler', 'runtime-prefix', 'llvm-source', 'llvm-unwind',
                 'llvm-resource', 'libedit-source', 'objects', 'tools', 'destination', 'os')
        paths = {name: '/sdk/' + name for name in names}
        selection = {'format': 'emberbsd-host-prefix', 'version': 2,
                     'bundle_root': '/host',
                     'tools': {'cc': '/host/clang', 'cxx': '/host/clang++',
                               'perl': '/host/perl', 'python': '/host/python',
                               'gmake': '/host/gmake', 'autoconf': '/host/autoconf'},
                     'compiler': {'family': 'clang', 'triplet': 'aarch64-apple-darwin27'},
                     'abi_flags': {name: [] for name in ('cppflags', 'cflags', 'cxxflags', 'ldflags')}}
        flags, _ = producer_commands('aarch64', paths, {}, 'a' * 40, 1, '2',
                                     '/host/sh', compiler_family='clang', base_cxx=True,
                                     native_selection=selection)
        self.assertNotIn('HOST_AUTOCONF=/host/autoconf', flags)
        paths['openssh-source'] = '/sdk/openssh-source'
        paths['openssl-source'] = '/sdk/openssl-source'
        flags, commands = producer_commands('aarch64', paths, {}, 'a' * 40, 1, '2',
                                            '/host/sh', compiler_family='clang', base_cxx=True,
                                            native_selection=selection)
        for flag in ('HOST_AUTOCONF=/host/autoconf', 'HOST_PERL=/host/perl',
                     'HOST_PYTHON=/host/python', 'HOST_GMAKE=/host/gmake',
                     'EMBER_HOST_GNU_TRIPLE=aarch64-apple-darwin27'):
            self.assertEqual(flags.count(flag), 1)
            for command in commands:
                self.assertIn(flag, command)

    def test_optional_openssl_source_reaches_release_commands(self):
        paths = {name: '/sdk/' + name for name in (
            'compiler', 'runtime-prefix', 'llvm-source', 'llvm-unwind', 'llvm-resource',
            'libedit-source', 'openssl-source', 'objects', 'tools', 'destination', 'os')}
        selection = {'format': 'emberbsd-host-prefix', 'version': 2,
                     'bundle_root': '/host',
                     'tools': {'cc': '/host/clang', 'cxx': '/host/clang++', 'perl': '/host/perl', 'python': '/host/python', 'gmake': '/host/gmake'},
                     'compiler': {'family': 'clang', 'triplet': 'aarch64-apple-darwin27'},
                     'abi_flags': {name: [] for name in ('cppflags', 'cflags', 'cxxflags', 'ldflags')}}
        flags, commands = producer_commands('aarch64', paths, {}, 'a' * 40, 1, '2',
                                        '/host/sh', compiler_family='clang', base_cxx=True,
                                        native_selection=selection)
        for flag in ('EMBER_OPENSSL_SOURCE=/sdk/openssl-source', 'HOST_PERL=/host/perl', 'HOST_PYTHON=/host/python', 'HOST_GMAKE=/host/gmake'):
            self.assertIn(flag, flags)
            for command in commands:
                self.assertIn(flag, command)

    def test_release_uses_bootstrap_libc_unwind_and_full_runtime(self):
        paths = {name: '/sdk/' + name for name in (
            'compiler', 'runtime-prefix', 'llvm-source', 'llvm-unwind', 'llvm-libc-unwind',
            'llvm-resource', 'libedit-source', 'objects', 'tools', 'destination', 'os')}
        host = {'cc': {'path': '/sdk/host/bin/clang'}, 'c++': {'path': '/sdk/host/bin/clang++'}}
        _, commands = producer_commands('aarch64', paths, host, 'a' * 40, 1, '2',
                                        '/sdk/host/bin/sh', compiler_family='clang', base_cxx=True)
        self.assertIn('EMBER_LIBUNWIND_ARCHIVE=/sdk/llvm-libc-unwind', commands[0])
        self.assertIn('EMBER_EXTERNAL_LLVM_RUNTIME=/sdk/runtime-prefix', commands[0])

    def commands(self, target, base_cxx, **selection):
        paths = {name: '/sdk/' + name for name in (
            'compiler', 'runtime-prefix', 'llvm-source', 'llvm-unwind',
            'llvm-resource', 'libedit-source', 'objects', 'tools', 'destination', 'os')}
        host = {'cc': {'path': '/sdk/host/bin/clang'},
                'c++': {'path': '/sdk/host/bin/clang++'}}
        return producer_commands(target, paths, host, 'a' * 40, 1, '2',
                                 '/sdk/host/bin/sh', compiler_family='clang',
                                 base_cxx=base_cxx, **selection)[1]

    def test_aarch64_separates_distribution_from_runtime_sets(self):
        commands = self.commands('aarch64', True)
        self.assertEqual([command[-1] for command in commands],
                         ['kernel=EMBER64', 'distribution', 'checkflist', 'sets'])
        self.assertFalse(any('EMBER_SETS_SOURCE=' in word
                             for command in commands[:2] for word in command))
        for command in commands[2:]:
            self.assertIn('EMBER_SETS_SOURCE=/sdk/destination/llvm-sets', command)
        self.assertIn('/sdk/tools/bin/nbmake-evbarm', commands[2])
        self.assertIn('/sdk/os/distrib/sets', commands[2])

    def test_amd64_keeps_release_media_after_import(self):
        commands = self.commands('amd64', True)
        self.assertEqual([command[-1] for command in commands],
                         ['distribution', 'checkflist', 'release', 'install_image', 'iso-image'])
        self.assertEqual(commands[0][-2:], ['tools', 'distribution'])
        self.assertEqual(commands[2][:3],
                         ['/sdk/tools/bin/nbmake-amd64', '-C', '/sdk/os/etc'])
        self.assertEqual(commands[2][3:5], ['-j2', 'DISTRIBUTION_DONE=1'])
        self.assertEqual(commands[1][-2:], ['makesetfiles', 'checkflist'])
        self.assertNotIn('DISTRIBUTION_DONE=1', commands[0])
        self.assertFalse(any('EMBER_SETS_SOURCE=' in word for word in commands[0]))
        for command in commands[1:3]:
            self.assertIn('EMBER_SETS_SOURCE=/sdk/destination/llvm-sets', command)

    def test_existing_profiles_keep_their_combined_operations(self):
        aarch64 = self.commands('aarch64', False)
        self.assertEqual(aarch64[1][-2:], ['distribution', 'sets'])
        amd64 = self.commands('amd64', False)
        self.assertEqual(amd64[0][-2:], ['tools', 'release'])
        self.assertFalse(any('EMBER_SETS_SOURCE=' in word
                             for command in aarch64 + amd64 for word in command))

    def test_historical_schema4_selection_keeps_its_old_commands(self):
        for target, expected in (('aarch64', ['distribution', 'sets']),
                                 ('amd64', ['tools', 'release'])):
            commands = self.commands(target, True, install_base_cxx=False)
            self.assertEqual(commands[1 if target == 'aarch64' else 0][-2:], expected)
            self.assertFalse(any('EMBER_SETS_SOURCE=' in word
                                 for command in commands for word in command))
