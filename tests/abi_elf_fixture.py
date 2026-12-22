# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Small ELF64 fixtures for ABI-floor tests."""

import struct


def elf(*, machine=183, needed=(), imports=(), weak=(), exports=(),
        soname=None, version=None):
    """Return a little-endian, sectionless ELF64 shared object."""
    names = [b'']
    offsets = {b'': 0}

    def add_name(name):
        name = name.encode() if isinstance(name, str) else bytes(name)
        if b'\0' in name or not name:
            raise ValueError('ELF names must be non-empty and contain no NUL')
        if name not in offsets:
            offsets[name] = sum(len(item) + 1 for item in names)
            names.append(name)
        return offsets[name]

    needed_offsets = [add_name(name) for name in needed]
    soname_offset = add_name(soname) if soname is not None else None
    weak_names = set(weak)
    symbols = [(0, 0, 0, 0, 0, 0)]
    for name in imports:
        no = add_name(name)
        symbols.append((no, 0x12 if name not in weak_names else 0x22,
                        0, 0, 0, 0))
    for name in exports:
        symbols.append((add_name(name), 0x12, 0, 1, 0, 0))
    strtab = b'\0'.join(names) + b'\0'
    symtab = b''.join(struct.pack('<IBBHQQ', *symbol) for symbol in symbols)
    hash_table = struct.pack('<II', 1, len(symbols)) + bytes(4 * (1 + len(symbols)))

    dyn_entries = [(4, 0), (6, 0), (11, 24), (5, 0), (10, len(strtab))]
    dyn_entries.extend((1, value) for value in needed_offsets)
    if soname_offset is not None:
        dyn_entries.append((14, soname_offset))
    dyn_entries.append((0, 0))
    dynamic = b''.join(struct.pack('<qQ', *entry) for entry in dyn_entries)

    phnum = 2 + (version is not None)
    phoff = 64
    phsize = 56
    cursor = phoff + phnum * phsize
    cursor = (cursor + 7) & ~7
    hash_off = cursor
    cursor += len(hash_table)
    sym_off = (cursor + 7) & ~7
    cursor = sym_off + len(symtab)
    str_off = cursor
    cursor += len(strtab)
    dyn_off = (cursor + 7) & ~7
    cursor = dyn_off + len(dynamic)
    note = b''
    note_off = cursor
    if version is not None:
        if not isinstance(version, int) or version not in (1101000000, 1102000000):
            raise ValueError('version must be a supported NetBSD __NetBSD_Version__')
        desc = struct.pack('<I', version)
        note = struct.pack('<III', 7, len(desc), 1) + b'NetBSD\0\0' + desc

    dynamic = b''.join(struct.pack('<qQ', tag, {
        4: hash_off, 6: sym_off, 5: str_off,
    }.get(tag, value)) for tag, value in dyn_entries)
    loads = [(1, 5, 0, 0, 0, cursor + len(note),
              cursor + len(note), 0x1000),
             (2, 6, dyn_off, dyn_off, dyn_off, len(dynamic), len(dynamic), 8)]
    phdrs = [struct.pack('<IIQQQQQQ', *item) for item in loads]
    if version is not None:
        phdrs.append(struct.pack('<IIQQQQQQ', 4, 4, note_off, note_off,
                                 note_off, len(note), len(note), 4))
    ident = b'\x7fELF' + bytes((2, 1, 1, 0, 0)) + bytes(7)
    header = struct.pack('<16sHHIQQQIHHHHHH', ident, 3, machine, 1, 0,
                         phoff, 0, 0, 64, phsize, phnum, 0, 0, 0)
    image = bytearray(cursor + len(note))
    image[:64] = header
    image[phoff:phoff + phnum * phsize] = b''.join(phdrs)
    image[hash_off:hash_off + len(hash_table)] = hash_table
    image[sym_off:sym_off + len(symtab)] = symtab
    image[str_off:str_off + len(strtab)] = strtab
    image[dyn_off:dyn_off + len(dynamic)] = dynamic
    image[note_off:note_off + len(note)] = note
    return bytes(image)


def roots(directory, machine=183):
    """Two bases share a SONAME but only 11.2 supplies free_sized."""
    result = {}
    for release, number, names in [('11.1', 1101000000, ('puts',)),
                                   ('11.2', 1102000000, ('puts', 'free_sized'))]:
        root = directory / release
        lib = root / 'lib'
        lib.mkdir(parents=True)
        (lib / 'libc.so.12').write_bytes(elf(machine=machine, soname='libc.so.12',
                                             exports=names, version=number))
        result[release] = str(root.resolve())
    return result
