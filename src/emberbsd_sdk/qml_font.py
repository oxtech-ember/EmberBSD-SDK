# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Build-time glyphs and kerning from the font files of FontLoader.

FreeType draws the glyphs, and HarfBuzz, which Qt uses, too, gives the distances.
"""
import ctypes as c
import math
from pathlib import Path

# The letters of a label that the program can change: ASCII, Russian and the
# signs that the bitmap font of the Runtime has, too.
COMMON = {chr(code) for code in (*range(0x20, 0x7f), 0x401, *range(0x410, 0x450), 0x451)} | set("«»–—…°·•№„“”‘’€₽×²−±≈→Ω")

LOAD_RENDER, LOAD_NO_BITMAP, PIXEL_MODE_GRAY = 1 << 2, 1 << 3, 2
FT_Pointer, FT_Fixed = c.c_void_p, c.c_long


class Generic(c.Structure):
    _fields_ = [("data", FT_Pointer), ("finalizer", FT_Pointer)]


class Bitmap(c.Structure):
    _fields_ = [("rows", c.c_uint), ("width", c.c_uint), ("pitch", c.c_int), ("buffer", c.POINTER(c.c_ubyte)),
                ("num_grays", c.c_ushort), ("pixel_mode", c.c_ubyte), ("palette_mode", c.c_ubyte),
                ("palette", FT_Pointer)]


class GlyphSlot(c.Structure):
    _fields_ = [("library", FT_Pointer), ("face", FT_Pointer), ("next", FT_Pointer), ("glyph_index", c.c_uint),
                ("generic", Generic), ("metrics", c.c_long * 8), ("linearHoriAdvance", FT_Fixed),
                ("linearVertAdvance", FT_Fixed), ("advance", c.c_long * 2), ("format", c.c_int), ("bitmap", Bitmap),
                ("bitmap_left", c.c_int), ("bitmap_top", c.c_int)]


class Size(c.Structure):
    _fields_ = [("face", FT_Pointer), ("generic", Generic), ("x_ppem", c.c_ushort), ("y_ppem", c.c_ushort),
                ("x_scale", FT_Fixed), ("y_scale", FT_Fixed), ("ascender", c.c_long), ("descender", c.c_long),
                ("height", c.c_long), ("max_advance", c.c_long)]


class Face(c.Structure):
    _fields_ = [("num_faces", c.c_long), ("face_index", c.c_long), ("face_flags", c.c_long),
                ("style_flags", c.c_long), ("num_glyphs", c.c_long), ("family_name", c.c_char_p),
                ("style_name", c.c_char_p), ("num_fixed_sizes", c.c_int), ("available_sizes", FT_Pointer),
                ("num_charmaps", c.c_int), ("charmaps", FT_Pointer), ("generic", Generic), ("bbox", c.c_long * 4),
                ("units_per_EM", c.c_ushort), ("ascender", c.c_short), ("descender", c.c_short),
                ("height", c.c_short), ("max_advance_width", c.c_short), ("max_advance_height", c.c_short),
                ("underline_position", c.c_short), ("underline_thickness", c.c_short),
                ("glyph", c.POINTER(GlyphSlot)), ("size", c.POINTER(Size))]


class Axis(c.Structure):
    _fields_ = [("name", c.c_char_p), ("minimum", FT_Fixed), ("default", FT_Fixed), ("maximum", FT_Fixed),
                ("tag", c.c_ulong), ("strid", c.c_uint)]


class Variations(c.Structure):
    _fields_ = [("num_axis", c.c_uint), ("num_designs", c.c_uint), ("num_namedstyles", c.c_uint),
                ("axis", c.POINTER(Axis))]


class FreeType:
    def __init__(self, path):
        self.library = c.CDLL(str(path))
        self.handle = FT_Pointer()
        for name, arguments in (
                ("FT_Init_FreeType", (c.POINTER(FT_Pointer),)),
                ("FT_New_Memory_Face", (FT_Pointer, c.c_char_p, c.c_long, c.c_long, c.POINTER(c.POINTER(Face)))),
                ("FT_Set_Pixel_Sizes", (c.POINTER(Face), c.c_uint, c.c_uint)),
                ("FT_Load_Char", (c.POINTER(Face), c.c_ulong, c.c_int32)),
                ("FT_Get_Char_Index", (c.POINTER(Face), c.c_ulong)),
                ("FT_Get_MM_Var", (c.POINTER(Face), c.POINTER(c.POINTER(Variations)))),
                ("FT_Done_MM_Var", (FT_Pointer, c.POINTER(Variations))),
                ("FT_Set_Var_Design_Coordinates", (c.POINTER(Face), c.c_uint, c.POINTER(FT_Fixed)))):
            getattr(self.library, name).argtypes = arguments
        self.check("FT_Init_FreeType", c.byref(self.handle))

    def check(self, name, *arguments):
        error = getattr(self.library, name)(*arguments)
        if error:
            raise ValueError(f"{name} failed with error {error}")

    def face(self, data):
        face = c.POINTER(Face)()
        # FreeType reads the data later, so the caller must keep it.
        self.check("FT_New_Memory_Face", self.handle, data, len(data), 0, c.byref(face))
        return face

    def axes(self, face):
        """Return {tag: (minimum, default, maximum)} in the order of the font."""
        variations = c.POINTER(Variations)()
        if self.library.FT_Get_MM_Var(face, c.byref(variations)):
            return {}
        table = variations.contents
        result = {axis.tag.to_bytes(4, "big").decode("latin-1"):
                  tuple(value / 65536 for value in (axis.minimum, axis.default, axis.maximum))
                  for axis in table.axis[:table.num_axis]}
        self.library.FT_Done_MM_Var(self.handle, variations)
        return result


class Feature(c.Structure):
    _fields_ = [("tag", c.c_uint32), ("value", c.c_uint32), ("start", c.c_uint), ("end", c.c_uint)]


class Variation(c.Structure):
    _fields_ = [("tag", c.c_uint32), ("value", c.c_float)]


class GlyphInfo(c.Structure):
    _fields_ = [("codepoint", c.c_uint32), ("mask", c.c_uint32), ("cluster", c.c_uint32), ("var", c.c_uint32 * 2)]


class GlyphPosition(c.Structure):
    _fields_ = [("x_advance", c.c_int32), ("y_advance", c.c_int32), ("x_offset", c.c_int32),
                ("y_offset", c.c_int32), ("var", c.c_uint32)]


class HarfBuzz:
    # The Runtime has a glyph for each letter, thus no ligatures and no other forms.
    FEATURES = (Feature * 5)(*(Feature(int.from_bytes(tag, "big"), value, 0, 0xffffffff) for tag, value in (
        (b"kern", 1), (b"liga", 0), (b"clig", 0), (b"calt", 0), (b"ccmp", 0))))

    def __init__(self, path):
        library = self.library = c.CDLL(str(path))
        pointer, number = c.c_void_p, c.c_uint
        for name, result, *arguments in (
                ("hb_blob_create", pointer, c.c_char_p, number, c.c_int, pointer, pointer),
                ("hb_face_create", pointer, pointer, number), ("hb_font_create", pointer, pointer),
                ("hb_font_set_scale", None, pointer, c.c_int, c.c_int),
                ("hb_font_set_variations", None, pointer, c.POINTER(Variation), number),
                ("hb_buffer_create", pointer), ("hb_buffer_destroy", None, pointer), ("hb_font_destroy", None, pointer),
                ("hb_face_destroy", None, pointer), ("hb_blob_destroy", None, pointer),
                ("hb_buffer_add_utf32", None, pointer, c.POINTER(c.c_uint32), c.c_int, number, c.c_int),
                ("hb_buffer_guess_segment_properties", None, pointer),
                ("hb_shape", None, pointer, pointer, c.POINTER(Feature), number),
                ("hb_buffer_get_glyph_infos", c.POINTER(GlyphInfo), pointer, c.POINTER(number)),
                ("hb_buffer_get_glyph_positions", c.POINTER(GlyphPosition), pointer, c.POINTER(number))):
            function = getattr(library, name)
            function.restype, function.argtypes = result, arguments

    def pairs(self, data, size, axes, letters):
        """Return {(left, right): distance in 1/16 pixel} without the zeros."""
        library = self.library
        blob = library.hb_blob_create(data, len(data), 1, None, None)  # the caller keeps the data
        face = library.hb_face_create(blob, 0)
        font = library.hb_font_create(face)
        try:
            library.hb_font_set_scale(font, size * 1024, size * 1024)
            values = (Variation * len(axes))(*(Variation(int.from_bytes(tag.encode(), "big"), value)
                                               for tag, value in axes.items()))
            library.hb_font_set_variations(font, values, len(axes))
            plain, distances = {}, {}
            for letter in letters:
                plain[letter] = self.advances(font, [letter])[0]
            for left in letters:
                # One line has all pairs of a letter: "aa ab ac". The spaces hide
                # nothing, because a line has them only between the pairs.
                line = [letter for right in letters for letter in (left, right, "\n")]
                advances = self.advances(font, line)
                for index, right in enumerate(letters):
                    distance = round((advances[3 * index] - plain[left]) / 64)
                    if distance:
                        distances[left, right] = max(-128, min(127, distance))
            return distances
        finally:
            library.hb_font_destroy(font)
            library.hb_face_destroy(face)
            library.hb_blob_destroy(blob)

    def advances(self, font, line):
        library, count = self.library, c.c_uint()
        buffer = library.hb_buffer_create()
        try:
            codes = (c.c_uint32 * len(line))(*map(ord, line))
            library.hb_buffer_add_utf32(buffer, codes, len(line), 0, len(line))
            library.hb_buffer_guess_segment_properties(buffer)
            library.hb_shape(font, buffer, self.FEATURES, len(self.FEATURES))
            infos = library.hb_buffer_get_glyph_infos(buffer, c.byref(count))
            positions = library.hb_buffer_get_glyph_positions(buffer, c.byref(count))
            if [infos[i].cluster for i in range(count.value)] != list(range(len(line))):
                raise ValueError("HarfBuzz joined some letters")
            return [positions[i].x_advance for i in range(count.value)]
        finally:
            library.hb_buffer_destroy(buffer)


def kerning_classes(letters, distances):
    """Put letters with equal distances into classes, of which 0 has none.

    Return the classes of each letter as the left and as the right one, and the
    rows of the table.
    """
    right_of = {letter: tuple(distances.get((left, letter), 0) for left in letters) for letter in letters}
    columns = {(0,) * len(letters): 0}
    for column in right_of.values():
        columns.setdefault(column, len(columns))
    rows = {(0,) * len(columns): 0}
    classes = []
    for index, letter in enumerate(letters):
        row = tuple(column[index] for column in columns)
        classes.append((rows.setdefault(row, len(rows)), columns[right_of[letter]]))
    if max(len(rows), len(columns)) > 256 - 1:
        raise ValueError("a font has too many classes for the kerning")
    return classes, list(rows)


class FontAssets:
    """The fonts of a scene. Each size and style becomes one eqml_font."""

    def __init__(self, directory, library, letters=(), harfbuzz=None):
        self.directory = Path(directory).resolve()
        self.library = library
        if harfbuzz is not None and not Path(harfbuzz).is_absolute():
            raise ValueError("--harfbuzz requires an absolute path")
        self.harfbuzz = harfbuzz and HarfBuzz(harfbuzz)
        self.freetype = None
        # Any text of the translations can go into a label that changes.
        self.common = COMMON | {letter for letter in letters if ord(letter) >= 32}
        self.files = {}
        self.fonts = {}

    def load(self, source):
        """Read a font file. Return the name of its family."""
        relative = Path(source)
        if (relative.is_absolute() or ".." in relative.parts or ":" in source or
                relative.suffix.lower() not in (".ttf", ".otf")):
            raise ValueError("FontLoader source must be a local relative TTF or OTF path")
        path = (self.directory / relative).resolve(strict=True)
        if not path.is_relative_to(self.directory) or not path.is_file():
            raise ValueError("FontLoader source must be a file within the QML directory")
        if self.library is None or not Path(self.library).is_absolute():
            raise ValueError("FontLoader requires --freetype with the absolute path of the native FreeType library")
        if self.freetype is None:
            self.freetype = FreeType(self.library)
        data = path.read_bytes()
        face = self.freetype.face(data)
        family = (face.contents.family_name or b"").decode("utf-8", "replace")
        if family in self.files:
            raise ValueError(f"two font files have the family {family}")
        self.files[family] = data, self.freetype.axes(face)
        return family

    def use(self, family, size, weight, axes, letters):
        """Return the C symbol of a font that has these letters, or all common
        ones with None."""
        if family not in self.files:
            raise ValueError(f"no FontLoader has the family {family}")
        known = self.files[family][1]
        values = dict(axes)
        if weight is not None:
            if "wght" not in known:
                raise ValueError(f"{family} has one weight: load the file of the other one")
            values.setdefault("wght", weight)
        for tag, value in values.items():
            if tag not in known:
                raise ValueError(f"{family} has no axis {tag}")
            if not known[tag][0] <= value <= known[tag][2]:
                raise ValueError(f"{family}: axis {tag} is outside {known[tag][0]:g}..{known[tag][2]:g}")
        key = family, size, tuple(sorted(values.items()))
        symbol, wanted = self.fonts.setdefault(key, (f"font_{len(self.fonts)}", set()))
        # "?" stands for a missing letter, and the dots for a long text.
        wanted |= {"?", "…"} | (self.common if letters is None else set(letters) - {"\n", "\0"})
        return symbol

    def line_height(self, symbol):
        family, size, axes = next(key for key, (name, _) in self.fonts.items() if name == symbol)
        return min(sum(self.open(family, size, dict(axes))[1:]), 255)

    def open(self, family, size, axes):
        """Return a face and the parts of a line above and below its base."""
        data, known = self.files[family]
        face = self.freetype.face(data)
        if known:
            values = [round(axes.get(tag, default) * 65536) for tag, (_, default, _) in known.items()]
            self.freetype.check("FT_Set_Var_Design_Coordinates", face, len(values), (FT_Fixed * len(values))(*values))
        self.freetype.check("FT_Set_Pixel_Sizes", face, 0, size)
        # The line of Qt: the sum is a full number of pixels, but not its parts.
        info = face.contents
        ascent, height = (value * size / info.units_per_EM for value in
                          (info.ascender, info.ascender - info.descender))
        return face, round(ascent), math.ceil(height) - round(ascent)

    def lines(self):
        lines = []
        for (family, size, axes), (symbol, letters) in self.fonts.items():
            lines += self.compile(symbol, family, size, dict(axes), letters)
        return lines

    def compile(self, symbol, family, size, axes, letters):
        face, ascent, descent = self.open(family, size, axes)
        pixels, glyphs = bytearray(), []
        for letter in sorted(letters):
            if ord(letter) > 0xffff:
                raise ValueError(f"{family}: {letter!r} is outside the Basic Multilingual Plane")
            # The same letters go into each font, but not each font has all signs.
            if not self.freetype.library.FT_Get_Char_Index(face, ord(letter)):
                if letter in COMMON:
                    continue
                raise ValueError(f"{family} has no letter {letter!r}")
            self.freetype.check("FT_Load_Char", face, ord(letter), LOAD_RENDER | LOAD_NO_BITMAP)
            slot = face.contents.glyph.contents
            bitmap = slot.bitmap
            if bitmap.rows and bitmap.pixel_mode != PIXEL_MODE_GRAY:
                raise ValueError(f"{family}: {letter!r} has no shades")
            # In 1/64 pixel, and without the rounding of the hints.
            top, advance = ascent - slot.bitmap_top, (slot.linearHoriAdvance + 512) // 1024
            if not bitmap.rows:
                top = 0
            if not (bitmap.width < 256 and bitmap.rows < 256 and advance < 65536 and
                    -128 <= slot.bitmap_left < 128 and -128 <= top < 128):
                raise ValueError(f"{family}: {letter!r} is too large")
            glyphs.append((ord(letter), advance, bitmap.width, bitmap.rows,
                           slot.bitmap_left if bitmap.rows else 0, top, len(pixels)))
            for row in range(bitmap.rows):
                values = [(value + 8) // 17 for value in
                          bitmap.buffer[row * bitmap.pitch:row * bitmap.pitch + bitmap.width]]
                values += [0] * (len(values) % 2)
                pixels += bytes(high << 4 | low for high, low in zip(values[::2], values[1::2]))
        style = "".join(f", {tag} {value:g}" for tag, value in sorted(axes.items()))
        lines = [f"/* {family}, {size} pixels{style} */", f"static const struct eqml_glyph {symbol}_glyphs[] = {{"]
        lines += [f"    {{ {', '.join(map(str, glyph))} }}," for glyph in glyphs]
        lines += ["};", f"static const uint8_t {symbol}_pixels[] = {{"]
        data = pixels or bytes(1)
        lines += ["    " + ", ".join(f"0x{value:02x}" for value in data[at:at + 16]) + ","
                  for at in range(0, len(data), 16)]
        lines.append("};")
        kerning = self.kerning(symbol, family, size, axes, [chr(glyph[0]) for glyph in glyphs], lines)
        return lines + [f"static const struct eqml_font {symbol} = {{",
                        f"    .glyphs = {symbol}_glyphs, .glyph_count = {len(glyphs)}, .pixels = {symbol}_pixels,",
                        f"    .line_height = {min(ascent + descent, 255)}{kerning}", "};", ""]

    def kerning(self, symbol, family, size, axes, letters, lines):
        """Add the table to the lines. Return its fields for the font."""
        if self.harfbuzz is None:
            return ""
        data, known = self.files[family]
        values = {tag: axes.get(tag, default) for tag, (_, default, _) in known.items()}
        distances = self.harfbuzz.pairs(data, size, values, letters)
        if not distances:
            return ""
        classes, rows = kerning_classes(letters, distances)

        def table(kind, name, numbers):
            lines.append(f"static const {kind} {symbol}_{name}[] = {{")
            lines.extend("    " + ", ".join(map(str, numbers[at:at + 24])) + "," for at in range(0, len(numbers), 24))
            lines.append("};")
        table("uint8_t", "classes", [number for pair in classes for number in pair])
        table("int8_t", "kerning", [number for row in rows for number in row])
        return (f", .classes = {symbol}_classes,\n    .kerning = {symbol}_kerning, "
                f".kerning_columns = {len(rows[0])}")
