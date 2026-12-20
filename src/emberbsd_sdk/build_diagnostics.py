# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
# Origin: EmberBSD (AI-assisted).
"""Prepare and render explanations for profile build decisions.

This module only reads diagnostic metadata. Its fingerprints never decide
whether a node is valid or needs a build.
"""

import hashlib
import re

from .jsonio import json_bytes


SELECTED_SOURCE = 'selected in the configuration'
INPUT_CHANGED = 'the recorded input key changed'
OUTPUT_NAMES_CHANGED = 'recorded output names changed'
NO_RECORD = 'no recorded result has this input key'
SHARED_SOURCE = 'shared prepared source has this input key'
RECORDED_RESULT = 'recorded result has this input key'
INSTALLED_OUTSIDE_PLAN = 'installed outside the build plan'
SETS_KERNEL_CHANGE = 'the sets kernel inputs changed or are missing'


def _key(value):
    return hashlib.sha256(json_bytes(value)).hexdigest()


def record_reason_inputs(identity, inputs, dependency_keys, *, ordering_dependency):
    """Store field fingerprints for explanations, without paths or values."""
    result = {group + '.' + name: _key(value)
              for group, fields in (('identity', identity), ('inputs', inputs))
              for name, value in fields.items()}
    # require_export() adds this ordering edge after the planner computes the key.
    result.update({'dependency.' + name: key for name, key in dependency_keys.items()
                   if name != ordering_dependency})
    return result


def changed_fields(previous, current, *, ordering_dependency):
    """Return safe names of changed diagnostic fields, in stable order."""
    fields = (previous.keys() | current.keys()) - {'dependency.' + ordering_dependency}
    return sorted(name for name in fields
                  if previous.get(name) != current.get(name)
                  and re.fullmatch(r'[A-Za-z0-9_.:-]+', name))


def input_change_reason(previous, current, *, ordering_dependency):
    """Format the diagnostic explanation for a changed input key."""
    names = changed_fields(previous, current, ordering_dependency=ordering_dependency)
    return INPUT_CHANGED + (': ' + ', '.join(names[:8]) if names else '')


def missing_output_reason(name):
    """Format the diagnostic explanation for a missing recorded output."""
    return 'missing output: ' + name


def incomplete_output_reason(name):
    """Format the diagnostic explanation for an incomplete recorded output."""
    return 'incomplete output: ' + name


def worktree_inputs_reason(names):
    return 'changed worktree inputs: ' + ', '.join(names)


def dependencies_reason(names):
    return 'changed dependencies: ' + ', '.join(names)


def os_source_need_reason(variable, reasons):
    return f'the OS build needs {variable} ({"; ".join(reasons)})'
