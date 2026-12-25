# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Write the files of the QML tools."""
from contextlib import ExitStack
from pathlib import Path
import stat
import tempfile

from emberbsd_sdk.qml import QmlError


def check_paths(paths):
    resolved = set()
    existing = set()
    for path in paths:
        real = path.resolve()
        identity = None
        try:
            info = path.stat()
            identity = (info.st_dev, info.st_ino)
        except FileNotFoundError:
            pass
        if real in resolved or (identity is not None and identity in existing):
            raise QmlError("source and output files must be different")
        resolved.add(real)
        if identity is not None:
            existing.add(identity)


def write_outputs(outputs):
    # Stage every changed output before atomically replacing each destination.
    with ExitStack() as stack:
        directories = {}
        pending = []
        for path, data in outputs:
            content = data.encode("utf-8")
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                mode = None
            if mode is not None and stat.S_ISDIR(mode):
                raise IsADirectoryError(str(path))
            regular = mode is not None and stat.S_ISREG(mode)
            if regular and path.read_bytes() == content:
                continue
            parent = path.parent.stat()
            identity = (parent.st_dev, parent.st_ino)
            if identity not in directories:
                directories[identity] = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=path.parent)))
            temp = directories[identity] / path.name
            with temp.open("xb") as target:
                target.write(content)
            if regular:
                temp.chmod(stat.S_IMODE(mode) & 0o777)
            pending.append((temp, path))
        for temp, path in pending:
            temp.replace(path)
