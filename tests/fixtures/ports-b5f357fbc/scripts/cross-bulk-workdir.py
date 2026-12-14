#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause
# Origin: EmberBSD contributors (AI-assisted).
"""Classify an existing pkgsrc work directory without modifying it.

Arguments: DIRECTORY PKGBASE VERSION PKGNAME [BUILD_INPUTS]. Prints
fresh (no retained work state), pre-extract (only recognized pkgsrc dependency
metadata exists before the extract cookie), same (matching package identity and recorded inputs),
incompatible (another upstream version) or preserve-and-stop. BUILD_INPUTS is
the scripts/cross-bulk-inputs.py digest of the current recipe. A change of the
package revision (nbN) alone is not a reason to reuse the objects: it stops
for an explicit decision.

--explain prints the same decision as read-only JSON, with the handling of
the build-input record that a bulk build then applies (inputs_record):
write (the objects are compiled from an empty or retired work directory and
a successful build writes the record), same (a present record is kept only
when it equals the current digest; none is written) or unchanged (the build
stops). A bulk build still
checks the dependency lists afterwards; --explain does not.
"""
import json
import re
import sys
from pathlib import Path

RECORD = '.cross-bulk-inputs'
START = '.cross-bulk-start-inputs'
SCHEMA = 'cross-bulk-inputs-v1'

args = sys.argv[1:]
explain = bool(args and args[0] == '--explain')
if explain:
    args = args[1:]
if len(args) not in (4, 5):
    sys.exit('cross-bulk: work directory check needs a directory, package base, version, and name')
root, base, version, current = Path(args[0]), *args[1:4]
inputs = args[4] if len(args) == 5 else ''
report = {'schema': 'ports-workdir-explanation-v1', 'read_only': True,
          'requested_package': current, 'requested_upstream_version': version,
          'recorded_package': None, 'phase_cookie': None,
          'build_inputs_supplied': bool(inputs), 'build_inputs_recorded': None,
          'build_inputs_started': None, 'build_inputs_match': None, 'dependency_checks': 'not-performed'}


# How a bulk build handles WRKDIR/RECORD after each decision (prepare_wrkdir
# and record_build_inputs in cross-bulk.sh).
INPUTS_RECORD = {'fresh': 'write', 'pre-extract': 'write', 'incompatible': 'write', 'same': 'same',
                 'preserve-and-stop': 'unchanged'}

PRE_EXTRACT_FILES = {
    '.barrier_cookie', '.cross-bulk-inputs', '.cross-bulk-providers',
    '.cross-bulk-start-inputs', '.depends', '.depends_done', '.rdepends', '.rrdepends',
}
PRE_EXTRACT_EMPTY_DIRS = {'.error', '.error-done', '.home', '.warning', '.warning-done'}


def finish(decision, reason, message, next_step):
    if explain:
        report.update(decision=decision, reason=reason, detail=message, next_step=next_step,
                      inputs_record=INPUTS_RECORD[decision])
        print(json.dumps(report, sort_keys=True))
        sys.exit(0)
    if decision == 'preserve-and-stop':
        sys.exit('cross-bulk: cannot safely reuse work directory: ' + message +
                 '; WRKDIR preserved; ' + next_step)
    print(decision)
    sys.exit(0)


def fail(message, reason='package-revision-changed'):
    finish('preserve-and-stop', reason, message,
           'inspect effective inputs and dependencies; explicitly reconfigure/rebuild '
           'or use scoped metadata package-install; clean only if incompatible')


def recorded(filename):
    path = root / filename
    if path.is_symlink() or not path.is_file():
        return ''
    try:
        fields = path.read_text(encoding='utf-8').split()
    except (OSError, UnicodeError):
        return ''
    if len(fields) != 2 or fields[0] != SCHEMA or not re.fullmatch(r'[0-9a-f]{64}', fields[1]):
        return ''
    return fields[1]
if inputs and not re.fullmatch(r'[0-9a-f]{64}', inputs):
    sys.exit('cross-bulk: invalid build-input digest')
if root.is_symlink() or not root.is_dir():
    fail('not a real directory', 'invalid-directory')
entries = list(root.iterdir())
if not entries:
    finish('fresh', 'empty-directory', 'no retained build state', 'continue the ordinary build')
cookie = root / '.extract_done'
if cookie.is_symlink() or not cookie.is_file():
    pre_extract_only = bool(entries)
    for path in entries:
        if path.is_symlink():
            pre_extract_only = False
            break
        if path.name in PRE_EXTRACT_FILES and path.is_file():
            continue
        if path.name in PRE_EXTRACT_EMPTY_DIRS and path.is_dir() and not any(path.iterdir()):
            continue
        pre_extract_only = False
        break
    if pre_extract_only:
        finish('pre-extract', 'pkgsrc-pre-extract-metadata',
               'only recognized pre-extract metadata remains',
               'run the ordinary pkgsrc clean target before the build')
    fail('missing extract identity', 'missing-extract-identity')
old = cookie.read_text(encoding='utf-8').strip()
report.update(recorded_package=old, phase_cookie='.extract_done')
stored_inputs = recorded(RECORD)
started_inputs = recorded(START)
known_inputs = stored_inputs or started_inputs
report.update(build_inputs_recorded=bool(stored_inputs), build_inputs_started=bool(started_inputs),
              build_inputs_match=(known_inputs == inputs) if known_inputs and inputs else None)
pattern = re.compile(re.escape(base) + r'-([0-9][A-Za-z0-9._+~-]*?)(?:nb[0-9]+)?\Z')
a, b = pattern.fullmatch(old), pattern.fullmatch(current)
if not a or not b or b.group(1) != version:
    fail('unknown package identity', 'unknown-package-identity')
if a.group(1) != version:
    finish('incompatible', 'upstream-version-changed', old + ' -> ' + current,
           'ordinary bulk preparation retires this upstream-version work directory')
else:
    latest = old
    # .patch_done contains applied patch paths, not a package identity.
    for name in ('.configure_done', '.build_done', '.install_done', '.package_done'):
        phase = root / name
        if phase.is_symlink() or (phase.exists() and not phase.is_file()):
            report['phase_cookie'] = name
            fail('invalid phase identity ' + name, 'invalid-phase-identity')
        if phase.is_file():
            latest = phase.read_text(encoding='utf-8').strip()
            report.update(recorded_package=latest, phase_cookie=name)
    if latest != current:
        changed = pattern.fullmatch(latest)
        # Selecting a source build does not prove that its objects are
        # incompatible. Preserve them for explicit scoped recovery.
        if not changed or changed.group(1) != version:
            fail('unknown phase identity ' + report['phase_cookie'], 'unknown-phase-identity')
        if not stored_inputs:
            detail = 'no recorded build inputs for this work directory'
        elif not inputs:
            detail = 'current build inputs unavailable to compare with the record'
        elif stored_inputs == inputs:
            detail = 'the package revision alone changed'
        else:
            detail = 'build inputs changed since this work directory was built'
        fail('revision changed (' + detail + ')')
    if inputs and (stored_inputs or started_inputs) and inputs != (stored_inputs or started_inputs):
        finish('incompatible', 'build-inputs-changed', 'same identity, different recorded build inputs',
               'ordinary build restarts this package from the changed inputs')
    if not inputs or not (stored_inputs or started_inputs):
        fail('no matching build-input evidence for this package identity', 'unknown-build-inputs')
    finish('same', 'package-identity-matches', 'latest recorded package identity matches',
           'continue dependency and normal phase checks; identity alone does not prove compatible inputs')
