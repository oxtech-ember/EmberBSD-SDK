# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""First-base LLVM ordering, using the common OS and Ports producers."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import time

from . import inventory, jsonio, llvm_runtime, llvm_stage_inputs, paths, prepared_sources, process, runtime_refresh, workspace
from .errors import SDKError
from .elf import read_archive, read_elf_header
from .sysroot_builder import SysrootBuilder, apply_os_make_options
from .verification_receipts import RunReceipts
from .llvm_runtime import runtime_paths

PRODUCER = 'pkgsrc/lang/compiler-rt/files/runtime.py'


def llvm_flags(selected, *, phase, base_cxx=False):
    if phase not in ('headers', 'base', 'final'):
        raise SDKError('unsupported LLVM OS phase')
    if type(base_cxx) is not bool:
        raise SDKError('base C++ selection must be boolean')
    flags = ['EMBER_COMPILER_FAMILY=clang', 'EXTERNAL_TOOLCHAIN=' + selected['compiler'],
             'EMBER_LLVM_SOURCE=' + selected['llvm-source'],
             'MKCXX=' + ('yes' if phase == 'final' else 'no'),
             'MKLIBCXX=' + ('yes' if phase == 'final' and base_cxx else 'no')]
    if 'clang-resource' in selected:
        flags.append('EMBER_CLANG_RESOURCE_DIR=' + selected['clang-resource'])
    if phase != 'headers':
        flags += ['EMBER_LIBUNWIND_ARCHIVE=' + (selected.get('llvm-libc-unwind', selected['llvm-unwind'])
                                               if phase == 'final' else selected['llvm-unwind']),
                  'EMBER_LLVM_RUNTIME_PHASE=' + ('full' if phase == 'final' else 'bootstrap'),
                  'EMBER_EXTERNAL_LLVM_RUNTIME=' + selected['runtime-prefix'],
                  'EMBER_LLVM_RESOURCE_DIR=' + selected['llvm-resource']]
    return flags


class LLVMPhaseBuilder(SysrootBuilder):
    """Use the ordinary locked builder for the two incomplete OS inputs."""
    def __init__(self, options, phase, *, receipts=None, select_only=False, resume=False,
                 stage_inputs=None):
        if phase not in ('headers', 'base'):
            raise SDKError('unsupported LLVM OS bootstrap phase')
        self.FLAGS = apply_os_make_options(self.FLAGS, options.get('mk', ()))
        super().__init__(options, receipts=receipts)
        self.llvm_phase = phase
        # Selects the stage key from the inputs; its destination is not used.
        self.select_only = select_only
        self.resume = resume
        # The stage set's recorded OS inputs, when it has an inputs.json.
        self.stage_inputs = stage_inputs
        self.coordinator_tools_ready = False
        self.tools_built_this_run = False

    def empty_destination(self):
        if self.select_only:
            return
        destination = self.paths['destination']
        if paths.entry(destination) is not None and os.listdir(destination):
            saved = jsonio.read_json(os.path.join(destination, self.RECEIPT))
            if self.failed_attempt(saved):
                # Preflight accepts it; the locked build moves it aside and restarts.
                if self.locks:
                    set_aside(os.path.dirname(destination), [destination])
                    super().empty_destination()
                return
            if (paths.entry(os.path.join(destination, self.MARKER)) is not None or
                    saved.get('format') != 'emberbsd-llvm-os-stage' or
                    saved.get('qualification') != 'built-and-inspected' or
                    saved.get('phase') != self.llvm_phase):
                raise SDKError('incomplete or unrelated LLVM OS stage; leave it unchanged')
            self.completed = saved
            return
        super().empty_destination()

    def failed_attempt(self, saved):
        # Only a stage built with these objects: holding their lock proves
        # that no other build is still writing it.
        return (self.resume and paths.entry(os.path.join(self.paths['destination'], self.MARKER)) is not None and
                saved.get('format') == 'emberbsd-llvm-os-stage' and saved.get('phase') == self.llvm_phase and
                saved.get('qualification') == 'incomplete' and
                saved.get('paths', {}).get('objects') == self.paths['objects'])

    def prepared_source_traversals(self):
        if self.llvm_phase == 'headers':
            return prepared_sources.TOOLS_TRAVERSALS + prepared_sources.BOOTSTRAP_HEADERS_TRAVERSALS
        if self.options.get('llvm-link-base'):
            return prepared_sources.TOOLS_TRAVERSALS + prepared_sources.LLVM_LINK_TRAVERSALS
        if self.options.get('c-foundation'):
            return prepared_sources.TOOLS_TRAVERSALS + prepared_sources.C_FOUNDATION_TRAVERSALS
        return super().prepared_source_traversals()

    def preflight(self):
        result = super().preflight()
        result.update(format='emberbsd-llvm-os-stage', phase=self.llvm_phase,
                      scope='llvm-' + self.llvm_phase)
        result.pop('copy', None)
        operations = list(self.os_build_operations)
        target = None
        if self.options.get('llvm-link-base'):
            target = 'bootstrap-llvm-headers' if self.llvm_phase == 'headers' else 'bootstrap-llvm'
        elif self.llvm_phase == 'headers':
            target = 'bootstrap-headers'
        elif self.options.get('c-foundation'):
            target = 'bootstrap-c'
        if target:
            operations = (['tools'] if not self.coordinator_tools_ready else []) + [target]
            self.build_command = self.build_command[:-len(self.os_build_operations)] + operations
            self.phase_commands = [self.build_command]
        else:
            self.phase_commands = [self.build_command, self.loader_command, self.install_command]
        self.os_build_operations = operations
        self.builds_native_tools = 'tools' in operations
        result['plan'] = self.phase_commands
        return result

    def build_payload(self):
        for command in self.phase_commands:
            self.dispatch(command)

    def inspect_payload(self):
        if self.llvm_phase == 'base':
            if self.verify_runtime(base=self.paths['destination']) != self.runtime_record:
                raise SDKError('bootstrap LLVM runtime changed during OS base build')
            if self.options.get('llvm-link-base'):
                for name in ('libc', 'libm', 'libpthread', 'librt'):
                    for suffix in ('.so', '.a'):
                        name_in_base = os.path.join(self.paths['destination'], 'usr/lib', name + suffix)
                        if not os.path.isfile(name_in_base):
                            raise SDKError('missing LLVM link input: ' + name + suffix)
            elif not self.options.get('c-foundation'):
                return super().inspect_payload()
            root = self.paths['destination']
            abi = dict(riscv32_soft_float=self.options.get('target') == 'riscv32',
                       arm_eabihf=self.options.get('target') == 'earmv7hf')
            for name in ('crt0.o', 'crti.o', 'crtbegin.o', 'crtend.o', 'crtn.o'):
                path = inventory.required_file(root, 'usr/lib/' + name)
                if read_elf_header(path, self.target['elf'], 1, **abi) is None:
                    raise SDKError('required ELF CRT missing: ' + name)
            archive = inventory.required_file(root, 'usr/lib/libc.a')
            if not read_archive(archive, self.target['elf'], **abi)['elf_members']:
                raise SDKError('empty C foundation libc archive')
        for name in ('stdio.h', 'sys/types.h', 'sys/param.h', 'stdint.h', 'limits.h', 'math.h', 'pthread.h'):
            inventory.required_file(self.paths['destination'], 'usr/include/' + name)
        return inventory.snapshot_tree(self.paths['destination'],
            exclude=(self.RECEIPT, self.MARKER, self.LOG))

    def run(self):
        self.tools_built_this_run = False
        self.preflight()
        if self.options.get('plan'):
            return self.receipt
        if hasattr(self, 'completed'):
            return self.reuse_completed()
        self.require_runtime_work()
        result = self._run_preflighted()
        self.tools_built_this_run = self.builds_native_tools
        return result

    def reuse_completed(self):
        # Selection can precede the lock. Read the current receipt and marker
        # under the object locks before accepting the immutable stage.
        with process.ContextLocks([self.paths[name] for name in ('objects', 'tools')],
                                  os.path.join(self.paths['sdk'], 'obj')):
            del self.completed
            self.empty_destination()
            if not hasattr(self, 'completed') or not self.compatible_stage():
                raise SDKError('LLVM OS stage inputs changed; select new stage objects')
            self.validate_source_history(self.completed, self.paths['destination'])
            # Object reuse permits incremental rebuilding after source changes.
            # Returning a completed stage does not rebuild, so the OS files
            # it read must still be identical. Ports recipes are checked in
            # preflight.
            self.require_unchanged_inputs()
            return self.completed

    def compatible_stage(self, *, saved=None, inputs=None, traversals=None):
        """Check a completed link stage against only the source trees it uses."""
        path = self.paths['objects']
        if saved is None:
            saved, inputs = self.completed, self.stage_inputs
        if self.compatible_context(saved, path):
            return True
        if not (self.options.get('llvm-link-base') and inputs and inputs.get('link_base')):
            return False
        # Only a changed prepared source can justify a graph query. Most
        # runs take the exact match above. Keep all other inputs strict.
        previous = saved['signature']
        current = self.context_signature(path)
        before = previous.get('common_sources', {})
        after = current.get('common_sources', {})
        if not isinstance(before, dict) or not isinstance(after, dict) or before.keys() != after.keys():
            return False
        changes = {name for name in after if before[name] != after[name] or
                   saved['paths'].get(name + '-source') != self.paths.get(name + '-source')}
        if not changes or not changes <= dict(self.COMMON_SOURCES).keys():
            return False
        flags = list(previous['flags'])
        variables = set()
        for name in changes:
            variable = 'EMBER_' + name.upper().replace('-', '_') + '_SOURCE'
            variables.add(variable)
            option = prepared_sources.source_option(variable)
            old_path = saved['paths'].get(option)
            new_path = self.paths.get(option)
            if not old_path or not new_path:
                return False
            old_flag = variable + '=' + old_path
            new_flag = variable + '=' + new_path
            if flags.count(old_flag) != 1 or current['flags'].count(new_flag) != 1:
                return False
            flags[flags.index(old_flag)] = new_flag
        # Test the remaining bindings before asking make which producers
        # these goals reach. Never rewrite a saved receipt or a source tree.
        candidate = dict(saved, signature=dict(previous, flags=flags, common_sources=after))
        if not self.compatible_context(candidate, path):
            return False
        from . import build_profile
        if traversals is None:
            traversals = self.prepared_source_traversals()

        def material():
            # All candidate stages query the same selected OS checkout.
            # Each still needs its own OS input check before reuse.
            return dict(root=self.paths['os'],
                        os_commit=self.sources['os']['commit'], query=build_profile._file_key(__file__),
                        target=self.target['arch'], flags=self.flags,
                        traversals=[[directory, sorted(goals)] for directory, goals in traversals],
                        make=current['native_toolset']['tools']['make'],
                        contract=self.native_contract_sha256)

        def query():
            names = sorted(self.require_prepared_sources(self.flags, traversals))
            return dict(names=names, digest=build_profile._key(names))

        cache = Path(self.paths['sdk'], 'obj', 'plan-cache')
        needed = build_profile._cached(cache, 'llvm-source-walk', material, query)
        if not isinstance(needed, dict) or not isinstance(needed.get('names'), list):
            return False
        names = needed['names']
        return (all(isinstance(name, str) for name in names) and
                needed.get('digest') == build_profile._key(names) and variables.isdisjoint(names))

    def require_unchanged_inputs(self):
        root = self.sources['os']['path']
        built = self.completed['sources']['os']['commit']
        current = self.sources['os']['commit']
        if self.stage_inputs is None:
            # A stage without an input record compares the whole OS tree.
            try:
                self.git(root, 'diff', '--quiet', built, current, '--')
            except SDKError as exc:
                raise SDKError('LLVM OS source tree changed; build a new stage with compatible objects') from exc
            return
        directories = self.stage_inputs['directories']
        if (self.stage_inputs['os_commit'] != built or
                llvm_stage_inputs.selected_inputs_changed(
                    self.git, root, built, current, directories, self.stage_inputs.get('private_headers', ()),
                    link_base=self.stage_inputs.get('link_base', False),
                    unread_files=self.stage_inputs.get('unread_files', ()), receipts=self.verification)):
            raise SDKError('LLVM stage OS inputs changed; build a new stage with compatible objects')


def set_aside(root, outputs):
    """Keep a failed attempt's outputs for inspection under ROOT/failed-N."""
    number = 1
    while paths.entry(os.path.join(root, f'failed-{number}')) is not None:
        number += 1
    failed = os.path.join(root, f'failed-{number}')
    os.mkdir(failed)
    for output in outputs:
        if paths.entry(output) is not None:
            os.rename(output, os.path.join(failed, os.path.basename(output)))


class LLVMCoordinator:
    """Headers -> PIC unwind/builtins -> libc/CRT -> C++ runtimes -> final SDK."""
    def __init__(self, options, builder_type, *, receipts=None):
        self.options = options.copy()
        self.builder_type = builder_type
        # All phases of this run share the receipts; a new run starts empty.
        self.receipts = RunReceipts() if receipts is None else receipts
        if getattr(builder_type, 'LLVM_LINK_BASE', False) is True:
            self.receipts.profile_cache = Path(self.options['sdk'], 'obj', 'plan-cache')
        self.work = os.path.abspath(self.options['runtime-work'])
        # Without an explicit --llvm-stages, stages are keyed by their content
        # inputs, so an OS change selects a new stage instead of refusing the old one.
        self.keyed = 'llvm-stages' not in self.options
        cohort = 'llvm-c-foundation' if self.options.get('c-foundation') else 'llvm-bootstrap'
        self.link_base = (self.keyed and not self.options.get('c-foundation') and
                          getattr(builder_type, 'LLVM_LINK_BASE', False) is True)
        if self.link_base:
            cohort = 'llvm-link'
        if self.options.get('no-jemalloc'):
            cohort += '-phkmalloc'
            self.work = os.path.join(self.work, 'phkmalloc')
        # llvm-stage-root moves the keyed stages into another directory below
        # SDK/stages; they stay keyed and can restart.
        self.stage_root = self.options.get('llvm-stages', os.path.join(
            self.options.get('llvm-stage-root', os.path.join(self.options['sdk'], 'stages')),
            cohort + '-' + self.options['target']))
        self.runtime_root = self.work
        self.stage_inputs = None
        # Set by prepare(): whether this run found the tools directory new.
        self.tools_new = False
        # Only SDK-named stages restart; explicit stage directories are left as they are.
        self.resume = self.keyed and builder_type.RESUMES_FAILED_STAGES
        self.object_root = self.options.get('llvm-objects', os.path.join(
            self.options['sdk'], 'obj', cohort, self.options['target']))
        self.tools = self.options.get('tools', os.path.join(self.object_root, 'tools'))

    def stage_options(self, phase):
        options = self.options | {'destination': os.path.join(self.stage_root, phase),
                                  'objects': os.path.join(self.object_root, phase),
                                  'tools': self.tools}
        options.pop('llvm-runtime-stage', None)
        if phase != 'final':
            if self.link_base:
                options['llvm-link-base'] = True
                options['objects'] = os.path.join(self.object_root, 'link-' + phase)
            options.pop('update-stage', None)
            options['base-cxx'] = False
        if phase == 'base':
            options['llvm-runtime-stage'] = os.path.join(self.runtime_root, 'bootstrap-stage')
            options['llvm-runtime-base'] = os.path.join(self.stage_root, 'headers')
        return options

    def prepare(self):
        layout = workspace.inspect_layout(self.options['sdk'])
        workspace.require_target(layout, self.options['target'])
        prepared = None
        if self.keyed:
            options = self.stage_options('headers')
            # Use the last destination for selection. Only a full input match
            # lets the selected builder keep this preflight.
            hint = self.last_stage() if self.link_base and not self.options.get('plan') else None
            if hint:
                options['destination'] = os.path.join(self.stage_root, hint, 'headers')
            selector = LLVMPhaseBuilder(options, 'headers', receipts=self.receipts, select_only=True)
            selector.preflight()
            match = self.matching_stage(selector)
            if hint and hint == match:
                prepared = selector
            key = match or self.stage_key(selector)
            self.stage_root = os.path.join(self.stage_root, key)
            self.runtime_root = os.path.join(self.work, key)
        record = os.path.join(self.stage_root, llvm_stage_inputs.RECORD)
        if paths.entry(record) is not None:
            self.stage_inputs = llvm_stage_inputs.read_record(record)
            if self.stage_inputs['target'] != self.options['target']:
                raise SDKError(f'LLVM stage input record is for another target: {record}')
        if prepared is not None:
            self.headers = prepared
            prepared.select_only = False
            prepared.stage_inputs = self.stage_inputs
            prepared.resume = self.resume
            prepared.empty_destination()
        else:
            self.headers = LLVMPhaseBuilder(self.stage_options('headers'), 'headers', receipts=self.receipts,
                                           resume=self.resume, stage_inputs=self.stage_inputs)
            self.headers.preflight()
        self.require_prepared_sources()
        self.headers.output_path(self.object_root, os.path.join(self.headers.paths['sdk'], 'obj'))
        self.headers.output_path(self.stage_root, os.path.join(self.headers.paths['sdk'], 'stages'))
        self.work = self.headers.output_path(self.work, os.path.join(self.headers.paths['sdk'], 'obj'))
        self.runtime_root = self.headers.output_path(self.runtime_root, os.path.join(self.headers.paths['sdk'], 'obj'))
        for name, value in self.headers.paths.items():
            if name != 'sdk':
                paths.reject_overlap(self.work, value)
        # Refuse an already used final destination before building its prerequisites.
        final = self.headers.output_path(self.options.get('destination',
            os.path.join(self.options['sdk'], 'sysroot')), self.headers.paths['sdk'])
        if paths.inside(final, os.path.join(self.headers.paths['sdk'], 'sysroot')):
            raise SDKError('destination must not be below the active sysroot; use SDK/stages/NAME')
        paths.reject_overlap(final, self.work)
        paths.reject_overlap(final, self.stage_root)
        if self.options.get('update-stage'):
            if not paths.inside(final, os.path.join(self.headers.paths['sdk'], 'stages')):
                raise SDKError('update destination must be inside SDK/stages')
            self.builder_type.validate_update_stage_structure(final, self.options['target'])
        elif paths.entry(final) is not None and os.listdir(final):
            raise SDKError('destination must be new or empty; active sysroot is never overwritten')
        # The OS phases build the shared tools first; a fresh release needs
        # them new at the start of the run. Its objects are checked by the
        # final builder.
        self.tools_new = paths.entry(self.tools) is None or not os.listdir(self.tools)
        if self.options.get('object-mode') == 'fresh' and not self.tools_new:
            raise SDKError('fresh object mode needs a new or empty tools directory: ' + self.tools)

    def require_prepared_sources(self):
        """Refuse, before the first phase, sources a later phase will need.

        The base phase builds "tools libs" with the headers phase's flags;
        the final builder uses its own profile with the final LLVM knobs."""
        if self.options.get('c-foundation') and not self.options.get('heimdal-source'):
            raise SDKError('C foundation requires EMBER_HEIMDAL_SOURCE for tools/asn1_compile and tools/compile_et')
        if not self.options.get('plan'):
            return
        headers = self.headers
        if self.options.get('c-foundation'):
            headers.require_prepared_sources(headers.flags, prepared_sources.TOOLS_TRAVERSALS +
                                             prepared_sources.C_FOUNDATION_TRAVERSALS)
            return
        base = (prepared_sources.TOOLS_TRAVERSALS + prepared_sources.LLVM_LINK_TRAVERSALS
                if self.link_base else SysrootBuilder.prepared_source_profile(self.options)[1])
        headers.require_prepared_sources(headers.flags, base)
        flags, traversals = self.builder_type.prepared_source_profile(self.options)
        final_cxx = ['MKCXX=yes', 'MKLIBCXX=' + ('yes' if self.options.get('base-cxx', False) else 'no')]
        replaced = {flag.split('=', 1)[0] for flag in [*SysrootBuilder.FLAGS, *flags, *final_cxx]}
        selected = [flag for flag in headers.flags if flag.split('=', 1)[0] not in replaced]
        final_keys = {flag.split('=', 1)[0] for flag in final_cxx}
        flags = [flag for flag in flags if flag.split('=', 1)[0] not in final_keys]
        headers.require_prepared_sources(flags + final_cxx + selected, traversals)

    def stage_key(self, selected):
        """Name a stage set by its OS tree, LLVM source and compiler.

        The OS tree, not the commit, matches the completed-stage check; the
        other inputs are still checked against each stage's receipt."""
        source = selected.sources['os']
        # The bootstrap installs libedit. Keep completed stages immutable
        # while the shared build objects use the source refresh contract.
        material = dict(format='emberbsd-llvm-stage-key', version=2, target=self.options['target'],
                        libedit=selected.libedit_record, libedit_source=selected.paths['libedit-source'],
                        os_tree=selected.git(source['path'], 'rev-parse', source['commit'] + '^{tree}'),
                        llvm_source=selected.llvm_source_record, compiler=selected.compiler_record)
        if self.link_base:
            material['scope'] = 'llvm-link-headers'
            # Name a new directory only after the existing stages fail the
            # consumer check. Never collide with an incompatible stage built
            # from the same OS commit and a different prepared source.
            material['prepared'] = {
                name: (record, selected.paths[name + '-source'])
                for name, record in selected.signature['common_sources'].items()}
        encoded = json.dumps(material, sort_keys=True, separators=(',', ':')).encode('utf-8')
        return 'os-' + hashlib.sha256(encoded).hexdigest()[:20]

    def last_stage(self):
        hint = Path(self.stage_root, '.last-stage')
        if hint.is_file() and not hint.is_symlink():
            try:
                value = jsonio.read_json(hint)
                if isinstance(value, str) and re.fullmatch(r'os-[0-9a-f]{20}', value):
                    return value
            except (SDKError, OSError, ValueError):
                pass
        return None

    def stage_candidates(self):
        """Try the last completed stage first. The hint never authorizes reuse."""
        name = self.last_stage()
        if name:
            yield name
        for candidate in sorted(os.listdir(self.stage_root)):
            if candidate != name:
                yield candidate

    def remember_stage(self):
        if self.keyed:
            stage = Path(self.stage_root)
            hint = stage.parent / '.last-stage'
            if re.fullmatch(r'os-[0-9a-f]{20}', stage.name):
                try:
                    if hint.is_file() and not hint.is_symlink() and jsonio.read_json(hint) == stage.name:
                        return
                except (SDKError, OSError, ValueError):
                    pass
                try:
                    jsonio.write_json(hint, stage.name, exclusive=False)
                except (OSError, SDKError):
                    # A read-only cache still provides usable receipts.
                    pass

    def matching_stage(self, selected):
        """Return the name of a completed stage set whose recorded inputs match.

        A stage set records the OS files its build read (inputs.json). It is
        reused when the Git ids of those files, the LLVM source and the
        compiler are unchanged at the selected OS commit, so an OS change that
        the stage never reads, such as usr.bin/config, keeps the stage."""
        if paths.entry(self.stage_root) is None:
            return None
        paths.real_directory(self.stage_root)
        source = selected.sources['os']
        for name in self.stage_candidates():
            stage = os.path.join(self.stage_root, name)
            info = paths.entry(stage)
            if info is None:
                continue
            if stat.S_ISREG(info.st_mode):
                # Finder metadata and other regular files are not stage sets.
                continue
            if not stat.S_ISDIR(info.st_mode):
                raise SDKError(f'not a real LLVM stage directory: {stage}')
            record = os.path.join(stage, llvm_stage_inputs.RECORD)
            if paths.entry(record) is None:
                continue
            record = llvm_stage_inputs.read_record(record)
            if record['target'] != self.options['target'] or record.get('link_base', False) != self.link_base:
                continue
            if self.link_base and 'unread_files' not in record:
                continue
            if llvm_stage_inputs.selected_inputs_changed(
                    selected.git, source['path'], record['os_commit'], source['commit'],
                    record['directories'], record.get('private_headers', ()), link_base=self.link_base,
                    unread_files=record.get('unread_files', ()), receipts=self.receipts):
                continue
            if llvm_stage_inputs.stage_key(
                    self.options['target'], selected.llvm_source_record, selected.compiler_record,
                    record['inputs'], libedit=selected.libedit_record,
                    libedit_source=selected.paths['libedit-source'],
                    unread_files=record.get('unread_files', ())) == record['key']:
                if self.link_base:
                    # The OS Git tree does not cover separately prepared trees.
                    # Both phases share their source bindings. Check both sets
                    # of goals before committing to an immutable stage.
                    saved = jsonio.read_json(os.path.join(stage, 'headers', selected.RECEIPT))
                    goals = prepared_sources.TOOLS_TRAVERSALS + prepared_sources.LLVM_LINK_TRAVERSALS
                    if not selected.compatible_stage(saved=saved, inputs=record, traversals=goals):
                        continue
                return name
        return None

    def record_inputs(self, receipts):
        """Write the stage set's input record once both OS phases completed."""
        if self.stage_inputs is not None:
            return
        record = llvm_stage_inputs.make_record(receipts, self.headers.git, self.options['target'],
                                                link_base=self.link_base, runtime_root=self.runtime_root)
        llvm_stage_inputs.write_record(os.path.join(self.stage_root, llvm_stage_inputs.RECORD), record)
        self.stage_inputs = record

    def lock(self):
        return process.ContextLocks([self.work], os.path.join(self.headers.paths['sdk'], 'obj'))

    def runtime_command(self, phase, base, *, verify=False):
        selected = self.headers
        stage = os.path.join(self.runtime_root, phase + '-stage')
        command = [selected.paths['python'], '-B', os.path.join(selected.paths['ports'], PRODUCER),
                   '--sdk-source', selected.paths['sdk-source']]
        if verify:
            command += ['verify', '--stage', stage, '--target', self.options['target'],
                        '--phase', phase, '--git', selected.git_command]
            # A profile checks the base in validate_stage below. Do not hash
            # the same headers and libraries again in the Ports subprocess.
            if not self.link_base:
                command += ['--base', base]
            if self.options.get('llvm-runtime-original-source'):
                command += ['--source', selected.paths['llvm-source'], '--original-source',
                            paths.canonical_existing(self.options['llvm-runtime-original-source'])]
            return command
        command += ['build', '--source', selected.paths['llvm-source'],
                    '--target', self.options['target'], '--phase', phase,
                    '--sysroot', base, '--os-source', selected.paths['os'],
                    '--host-prefix', selected.paths['host-prefix'],
                    '--host-compiler-family', self.options.get('host-compiler-family', 'clang'),
                    '--target-prefix', selected.paths['compiler'], '--git', selected.git_command,
                    '--jobs', str(self.options['jobs'] if self.link_base else selected.options['jobs']),
                    '--work', os.path.join(self.runtime_root, phase + '-work'), '--stage', stage]
        if phase == 'full':
            command += ['--bootstrap-stage', os.path.join(self.runtime_root, 'bootstrap-stage')]
        return command

    def runtime(self, phase, base):
        selected = self.headers
        stage = os.path.join(self.runtime_root, phase + '-stage')
        # The producer writes runtime.json last and removes it on failure.
        outputs = [os.path.join(self.runtime_root, phase + suffix)
                   for suffix in ('-stage', '-work', '.json', '.log')]
        if (self.resume and paths.entry(os.path.join(stage, 'runtime.json')) is None and
                any(paths.entry(output) is not None for output in outputs)):
            set_aside(self.runtime_root, outputs)
        if paths.entry(stage) is None:
            selected.mkdirs(self.runtime_root, os.path.join(selected.paths['sdk'], 'obj'))
            selected.execute_external(self.runtime_command(phase, base),
                os.path.join(self.runtime_root, phase + '.json'), os.path.join(self.runtime_root, phase + '.log'))
        command = self.runtime_command(phase, base, verify=True)
        record = SysrootBuilder.runtime_report(self.receipts, command, selected.environment, stage)
        llvm_runtime.validate_identity(record, target=self.options['target'])
        recipe_check = ({} if self.options.get('llvm-runtime-original-source') else
                        dict(ports=selected.paths['ports'], ports_revision=record['recipe']['ports_revision']))
        expected = llvm_runtime.validate_stage(stage, target=self.options['target'],
            required_components=('builtins', 'libunwind-static') if phase == 'bootstrap' else llvm_runtime.FULL_COMPONENTS,
            base=base, content=False, receipts=self.receipts, **recipe_check)
        if record != expected:
            raise SDKError('LLVM runtime producer and shared validator disagree')
        return record

    def compiler_inputs(self, full):
        # Keep GNU compiler paths stable for an identical runtime. The final
        # distribution installs current headers. Track their changes separately
        # from the original, verified stage manifest.
        self.compiler_headers = {}
        current = self.runtime_root, self.stage_root
        if not self.link_base:
            return current
        context = Path(self.options['objects'], SysrootBuilder.CONTEXT)
        if not context.is_file() or context.is_symlink():
            return current
        try:
            signature = jsonio.read_json(str(context))['signature']
            prefix = Path(signature['runtime_prefix'])
            selected = Path(self.runtime_root, 'full-stage', full['prefix'])
            if prefix == selected:
                return current
            key = prefix.relative_to(self.work).parts[0]
            if not re.fullmatch(r'os-[0-9a-f]{20}', key):
                return current
            root = Path(self.work, key)
            foundation = Path(self.stage_root).parent / key
            stage = root / 'full-stage'
            if (prefix != stage / full['prefix'] or
                    any(p.resolve(strict=True) != p for p in
                        (stage, root / 'bootstrap-stage', foundation / 'base'))):
                return current
            old = signature['runtime']['manifest']
            changes = runtime_refresh.compiler_header_changes(old, full)
            if changes is None:
                return current
            target = self.options['target']
            measured = llvm_runtime.validate_stage(str(stage), target=target,
                required_components=llvm_runtime.FULL_COMPONENTS)
            if old != measured:
                return current
            llvm_runtime.validate_bootstrap_pair(str(root / 'bootstrap-stage'), measured, target=target)
            # The final builder checks the selected base, source history,
            # compiler and recipe again under the usual context locks.
            self.compiler_headers = changes
            return str(root), str(foundation)
        except (SDKError, KeyError, IndexError, ValueError, TypeError, OSError, RuntimeError):
            return current

    @contextmanager
    def phase_jobs(self, options):
        """Acquire the available CPU slots again for each profile phase."""
        if not self.link_base:
            yield
            return
        from . import jobserver
        original = options['jobs']
        with jobserver.slots(os.environ.get('MAKEFLAGS'), int(original)) as count:
            options['jobs'] = count
            try:
                yield
            finally:
                options['jobs'] = original

    def timed_stage(self, name, function, *args):
        if not self.link_base:
            return function(*args)
        if name in ('headers', 'base'):
            marker = os.path.join(self.stage_root, name, SysrootBuilder.RECEIPT)
        else:
            marker = os.path.join(self.runtime_root, name + '-stage', llvm_runtime.MANIFEST)
        before = paths.entry(marker)
        started = time.monotonic()
        result = function(*args)
        after = paths.entry(marker)
        reused = (before and after and paths.stable_identity(before) == paths.stable_identity(after))
        action = 'reuse' if reused else 'build'
        print(f'LLVM {name} ({action}) {time.monotonic() - started:.2f}s', file=sys.stderr, flush=True)
        return result

    def run(self):
        self.prepare()
        check_host = getattr(self.builder_type, 'check_release_host_tools', None)
        if check_host and not self.options.get('c-foundation'):
            check_host(self.headers)
        if self.options.get('plan'):
            phases = [
                self.headers.receipt,
                {'phase': 'bootstrap', 'command': self.runtime_command('bootstrap', os.path.join(self.stage_root, 'headers'))},
                {'phase': 'base', 'inputs': ['headers', 'bootstrap']}]
            if self.options.get('c-foundation'):
                return dict(format='emberbsd-llvm-build-plan', version=1, phases=phases)
            phases += [{'phase': 'full', 'command': self.runtime_command('full', os.path.join(self.stage_root, 'base'))},
                {'phase': 'final', 'inputs': ['full'], 'destination': self.options.get('destination')}]
            return dict(format='emberbsd-llvm-build-plan', version=1, phases=phases)
        with self.lock():
            tools_ready = False
            with self.phase_jobs(self.options):
                if self.link_base and hasattr(self.headers, 'completed'):
                    headers = self.timed_stage('headers', self.headers.reuse_completed)
                else:
                    headers_builder = LLVMPhaseBuilder(self.stage_options('headers'), 'headers',
                        receipts=self.receipts, resume=self.resume, stage_inputs=self.stage_inputs)
                    headers = self.timed_stage('headers', headers_builder.run)
                    tools_ready = headers_builder.tools_built_this_run
            with self.phase_jobs(self.options):
                self.timed_stage('bootstrap', self.runtime, 'bootstrap', os.path.join(self.stage_root, 'headers'))
            with self.phase_jobs(self.options):
                base_builder = LLVMPhaseBuilder(self.stage_options('base'), 'base', receipts=self.receipts,
                                                resume=self.resume, stage_inputs=self.stage_inputs)
                base_builder.coordinator_tools_ready = tools_ready
                base = self.timed_stage('base', base_builder.run)
            tools_ready = tools_ready or base_builder.tools_built_this_run
            if not self.link_base:
                self.record_inputs(dict(headers=headers, base=base))
            if self.options.get('c-foundation'):
                self.remember_stage()
                return dict(format='emberbsd-llvm-c-foundation', version=1,
                            scope='c-foundation', target=self.options['target'],
                            target_execution='not-run', headers=headers, base=base,
                            bootstrap_runtime=os.path.join(self.runtime_root, 'bootstrap-stage'))
            with self.phase_jobs(self.options):
                full = self.timed_stage('full', self.runtime, 'full', os.path.join(self.stage_root, 'base'))
            if self.link_base:
                self.record_inputs(dict(headers=headers, base=base))
            self.remember_stage()
            runtime, foundation = self.compiler_inputs(full)
            final_options = self.options | {'llvm-runtime-stage': os.path.join(runtime, 'full-stage'),
                                            'llvm-runtime-base': os.path.join(foundation, 'base'),
                                            'llvm-bootstrap-stage': os.path.join(runtime, 'bootstrap-stage'),
                                            'tools': self.tools}
            with self.phase_jobs(final_options):
                final = self.builder_type(final_options, receipts=self.receipts)
                final.compiler_headers = self.compiler_headers
                final.coordinator_tools_ready = tools_ready
                if self.tools_new:
                    final.tools_new_in_run = True
                return final.run()
