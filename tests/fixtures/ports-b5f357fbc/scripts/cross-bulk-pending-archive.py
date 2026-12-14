#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Keep a verified package archive across a deferred prefix installation."""

import json
import os
from pathlib import Path
import re
import sys

SCHEMA = "cross-bulk-pending-archive-v1"
INPUTS_SCHEMA = "cross-bulk-inputs-v1"


def atomic_bytes(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".tmp.{os.getpid()}")
    try:
        with temporary.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def identity_record(receipt):
    if (not isinstance(receipt, dict) or not isinstance(receipt.get("identity"), list) or
            len(receipt["identity"]) != 5 or
            not isinstance(receipt.get("sha256"), str) or
            not re.fullmatch(r"[0-9a-f]{64}", receipt["sha256"])):
        raise ValueError("invalid archive receipt")
    return receipt


def file_identity(path):
    value = path.stat()
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"not a package archive: {path}")
    return [value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns]


def inputs_evidence(work):
    values = []
    for name in (".cross-bulk-inputs", ".cross-bulk-start-inputs"):
        path = work / name
        if path.is_symlink() or not path.is_file():
            continue
        fields = path.read_text(encoding="utf-8").split()
        if len(fields) == 2 and fields[0] == INPUTS_SCHEMA:
            values.append(fields[1])
    return values


def save(state, key, root, name, archive, work, inputs_digest, receipt):
    if not re.fullmatch(r"[0-9a-f]{64}", inputs_digest):
        raise ValueError("missing or invalid build-input digest")
    if archive.is_symlink() or work.is_symlink():
        raise ValueError("pending archive paths must not be symlinks")
    archive = archive.resolve(strict=True)
    work = work.resolve(strict=True)
    saved_receipt = identity_record(json.loads(receipt.read_bytes()))
    if file_identity(archive) != saved_receipt["identity"]:
        raise ValueError("archive changed after its receipt was checked")
    if inputs_digest not in inputs_evidence(work):
        raise ValueError("WRKDIR does not retain the completed build-input evidence")
    data = {
        "schema": SCHEMA,
        "root": root,
        "name": name,
        "archive": str(archive),
        "wrkdir": str(work),
        "inputs_digest": inputs_digest,
        "receipt": saved_receipt,
    }
    record = state / "pending-archives" / (key + ".json")
    atomic_bytes(record, (json.dumps(data, sort_keys=True) + "\n").encode())


def restore(state, key, root, name, archive, work, inputs_digest, worker):
    metadata_path = state / "pending-archives" / (key + ".json")
    if metadata_path.is_symlink():
        raise ValueError("invalid pending archive record")
    if not metadata_path.exists():
        print("none")
        return 0
    data = json.loads(metadata_path.read_bytes())
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise ValueError("invalid pending archive schema")
    if data.get("root") != root or data.get("name") != name:
        metadata_path.unlink()
        print("stale")
        return 0
    if data.get("inputs_digest") != inputs_digest:
        metadata_path.unlink()
        print("stale")
        return 0
    if archive.is_symlink() or work.is_symlink():
        raise ValueError("pending archive paths must not be symlinks")
    if (not re.fullmatch(r"[0-9a-f]{64}", inputs_digest) or
            data.get("archive") != str(archive.resolve()) or
            data.get("wrkdir") != str(work.resolve())):
        raise ValueError("pending archive identity changed")
    if inputs_digest not in inputs_evidence(work):
        raise ValueError("pending archive WRKDIR input evidence changed")
    receipt = identity_record(data.get("receipt"))
    atomic_bytes(Path(str(worker) + ".archive"), (json.dumps(receipt) + "\n").encode())
    print("restored")
    return 0


def main(argv):
    action = argv[1]
    if action == "save" and len(argv) == 10:
        _, _, state, key, root, name, archive, work, inputs_digest, worker = argv
        save(Path(state), key, root, name, Path(archive), Path(work), inputs_digest,
             Path(worker + ".archive"))
        return 0
    if action == "restore" and len(argv) == 10:
        _, _, state, key, root, name, archive, work, inputs_digest, worker = argv
        return restore(Path(state), key, root, name, Path(archive), Path(work), inputs_digest,
                       Path(worker))
    raise ValueError("invalid pending archive command")


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as error:
        sys.exit(f"cross-bulk pending archive: {error}")
