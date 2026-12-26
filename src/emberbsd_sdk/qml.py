# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Compile the EmberBSD embedded QML profile to the eqml scene ABI."""
from dataclasses import dataclass, field, replace
import json
import re
from pathlib import Path

from emberbsd_sdk.qml_component import KINDS, Expander, continues, needs_expansion
from emberbsd_sdk.qml_script import (Parser as ScriptParser, QmlScriptError,
                                     Expr, canonical_signal, compile_expression, constant,
                                     c_string, compile_handler, emit_dispatch, printable,
                                     signal_enum, translation)


class QmlError(ValueError):
    pass


TOKEN = re.compile(
    r'(?P<space>\s+)|(?P<comment>//[^\n]*|/\*[\s\S]*?\*/)'
    r'|(?P<string>"(?:[^"\\\n\r]|\\.)*"|\'(?:[^\'\\\n\r]|\\.)*\')'
    r'|(?P<int>-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?)'
    r'|(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)|(?P<punct>.)'
)


@dataclass(frozen=True)
class Token:
    text: str
    line: int
    column: int
    offset: int
    end: int
    # The component file, or its name with the line and the column there.
    place: object = None

    def error(self, message):
        file, line, column = self.place if isinstance(self.place, tuple) else (self.place, self.line, self.column)
        return QmlError(f"{file}.qml:{line}:{column}: {message}" if file else f"{line}:{column}: {message}")


@dataclass
class Item:
    kind: str
    fields: dict
    children: list
    handlers: dict
    properties: dict
    behaviors: dict
    animations: dict = field(default_factory=dict)
    token: object = None


@dataclass(frozen=True)
class RawValue:
    source: str
    token: Token
    # Why this is not a constant.
    error: object = field(default=None, compare=False)


@dataclass(frozen=True)
class Animation:
    """One property animation: a list of (to, duration, easing) keys."""
    token: Token
    start: object
    loops: int
    keys: list


# QML Easing types and the Runtime curves with the same formulas.
EASINGS = {name: "EQML_" + re.sub(r"(?<!^)([A-Z])", r"_\1", name).upper() for name in (
    "Linear", "InQuad", "OutQuad", "InOutQuad", "InCubic", "OutCubic", "InOutCubic",
    "InSine", "OutSine", "InOutSine", "InBack", "OutBack", "InBounce", "OutBounce")}


# The opaque basic SVG color keywords. Qt's "green" is distinct from "lime".
BASIC_COLORS = {
    "aqua": "#00ffff", "black": "#000000", "blue": "#0000ff", "fuchsia": "#ff00ff",
    "gray": "#808080", "green": "#008000", "lime": "#00ff00", "maroon": "#800000",
    "navy": "#000080", "olive": "#808000", "purple": "#800080", "red": "#ff0000",
    "silver": "#c0c0c0", "teal": "#008080", "white": "#ffffff", "yellow": "#ffff00",
}


def tokens(source):
    pos, line, column = 0, 1, 1
    while pos < len(source):
        match = TOKEN.match(source, pos)
        if not match:
            raise Token("", line, column).error("unexpected or unterminated token")
        value = match.group()
        if match.lastgroup not in ("space", "comment"):
            yield Token(value, line, column, pos, match.end())
        if "\n" in value:
            line += value.count("\n")
            column = len(value.rsplit("\n", 1)[1]) + 1
        else:
            column += len(value)
        pos = match.end()
    yield Token("", line, column, len(source), len(source))


class Parser:
    def __init__(self, source, stream=None):
        self.source = source
        self.stream = stream or list(tokens(source))
        self.index = 0
        self.last = self.current
        self.ids = set()
        self.root_signals = {}	# the types of the parameters
        self.strings = {}
        self.colors = {}
        self.static_bools = {}
        self.static_bool_uses = set()
        self.font_loaders = []

    @property
    def current(self):
        return self.stream[self.index]

    def take(self, expected=None):
        token = self.current
        if not token.text or (expected is not None and token.text != expected):
            raise token.error(f"expected {expected or 'a value'}, got {token.text or 'end of input'}")
        self.last = token
        self.index += 1
        return token

    def name(self):
        token = self.take()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", token.text):
            raise token.error("expected an identifier")
        return token

    def path(self):
        parts = [self.name().text]
        while self.current.text == ".":
            self.take(".")
            parts.append(self.name().text)
        return ".".join(parts)

    def object_id(self):
        token = self.name()
        if not re.fullmatch(r"[a-z][A-Za-z0-9_]*", token.text) or token.text in RESERVED:
            raise token.error("invalid object id")
        if token.text in self.ids:
            raise token.error(f"duplicate object id {token.text}")
        self.ids.add(token.text)
        return token.text

    def integer(self, low, high):
        token = self.take()
        if not re.fullmatch(r"-?(0|[1-9][0-9]{0,9})", token.text):
            raise token.error("expected a decimal integer")
        value = int(token.text)
        if not low <= value <= high:
            raise token.error(f"integer outside {low}..{high}")
        return value

    def string(self):
        token = self.take()
        try:
            value = json.loads(token.text)
        except ValueError:
            raise token.error("expected a double-quoted string") from None
        if not isinstance(value, str) or not printable(value):
            raise token.error("expected a string of printable characters")
        return value

    def color(self):
        token = self.current
        rgb = self.string()
        return _rgb565(rgb, token)

    def value(self, parse):
        """Read a constant with a function, or keep the expression."""
        index = self.index
        raw = self.raw_value()
        after, last = self.index, self.last
        self.index = index
        try:
            value = parse()
            if self.index == after:
                return value
            error = self.current.error("expected one value")
        except QmlError as problem:
            error = problem
        self.index, self.last = after, last
        if after - index == 1 and not re.match(r"[A-Za-z_]", raw.source):
            raise error
        return replace(raw, error=error)

    def boolean(self):
        token = self.take()
        if token.text not in ("true", "false"):
            raise token.error("expected true or false")
        return token.text == "true"

    def finish_field(self):
        if self.current.text == ";":
            self.take(";")
        elif self.current.text not in ("}", "") and self.current.line == self.last.line:
            raise self.current.error("separate fields with a newline or semicolon")

    def parent_anchor(self, key, start):
        path = self.path()
        if path != ANCHORS[key]:
            raise start.error(f"{key} requires {ANCHORS[key]}")
        return path

    def binding(self):
        # One integer reference, with optional literal text on either side.
        prefix, suffix, reference = "", "", None
        while True:
            if self.current.text.startswith('"'):
                text = self.string()
                if reference is None:
                    prefix += text
                else:
                    suffix += text
            else:
                token = self.current
                if reference is not None:
                    raise token.error("text bindings support a single integer reference")
                reference = (token, self.path())
            if self.current.text != "+":
                break
            self.take("+")
        if len(prefix.encode()) > 4096 or len(suffix.encode()) > 4096:
            raise self.last.error("each literal part of a text binding must fit in 4096 bytes")
        return prefix, reference, suffix

    def raw_value(self):
        start = self.current
        if not start.text:
            raise start.error("expected a property value")
        depths = {"{": 0, "(": 0, "[": 0}
        pairs = {"}": "{", ")": "(", "]": "["}
        conditional_depth = 0
        end = start.end
        previous = start
        while self.current.text:
            token = self.current
            if not any(depths.values()):
                if token.text in (";", "}") or (
                        token.line != previous.line and (token is start or not continues(previous, token))):
                    break
                if (self.index > 0 and
                    conditional_depth == 0 and
                    re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", token.text) and
                    self.index + 1 < len(self.stream) and self.stream[self.index + 1].text == ":"):
                    break
            if token.text == "?":
                conditional_depth += 1
            elif token.text == ":" and conditional_depth:
                conditional_depth -= 1
            if token.text in depths:
                depths[token.text] += 1
            elif token.text in pairs:
                opener = pairs[token.text]
                if depths[opener] == 0:
                    break
                depths[opener] -= 1
            end = token.end
            previous = self.take()
        if end <= start.offset:
            raise start.error("expected a property value")
        return RawValue(self.source[start.offset:end].strip(), start)

    def grouped_fields(self, item_fields, prefix):
        self.take("{")
        while self.current.text != "}":
            start = self.current
            name = self.path()
            key = f"{prefix}.{name}"
            if key in item_fields:
                raise start.error(f"duplicate field {key}")
            self.take(":")
            if name in ("top", "left", "right", "bottom", "fill", "horizontalCenter",
                        "verticalCenter", "centerIn"):
                item_fields[key] = self.raw_value()
            elif name == "margins":
                item_fields[key] = self.raw_value()
            else:
                raise start.error(f"unsupported grouped property {key}")
            self.finish_field()
        self.take("}")

    def font_field(self, fields, key, start):
        """Read a font property, also in a font { } group."""
        if key in fields:
            raise start.error(f"duplicate Text field {key}")
        self.take(":")
        if key == "font.pixelSize":
            fields[key] = self.integer(7, 64)
        elif key == "font.family":
            # A name, or a FontLoader with the name.
            literal = self.current
            fields[key] = literal, self.string() if literal.text[0] in "\"'" else self.path()
        elif key == "font.bold":
            fields[key] = self.one_of({"true": 700, "false": 400})
        elif key == "font.weight":
            fields[key] = self.one_of(FONT_WEIGHTS) if self.current.text == "Font" else self.integer(1, 1000)
        elif key == "font.variableAxes":
            value = self.raw_value()
            text = re.sub(r"([{,]\s*)([A-Za-z]\w{3})(\s*:)", r'\1"\2"\3', value.source)
            try:
                axes = json.loads(text)
            except ValueError:
                axes = None
            if not isinstance(axes, dict) or not all(
                    len(tag) == 4 and type(number) in (int, float) for tag, number in axes.items()):
                raise value.token.error("font.variableAxes needs tags of four letters with numbers")
            fields[key] = axes
        else:
            raise start.error(f"unsupported Text field {key}")

    def one_of(self, names):
        token = self.current
        path = self.path()
        if path not in names:
            raise token.error("expected " + ", ".join(names))
        return names[path]

    def font_loader(self, start):
        """FontLoader { id: name; source: "file.ttf" } gives a font to the scene."""
        fields = {}
        self.take("{")
        while self.current.text != "}":
            key = self.name()
            if key.text in fields:
                raise key.error(f"duplicate FontLoader field {key.text}")
            self.take(":")
            if key.text == "id":
                fields["id"] = self.object_id()
            elif key.text == "source":
                fields["source"] = self.current, self.string()
            else:
                raise key.error(f"unsupported FontLoader field {key.text}")
            self.finish_field()
        self.take("}")
        if "source" not in fields:
            raise start.error("FontLoader requires a source")
        self.font_loaders.append(fields)

    def text_item(self):
        fields, handlers = {}, {}
        self.take("{")
        while self.current.text != "}":
            start = self.current
            key = self.path()
            if key in fields or key in handlers:
                raise start.error(f"duplicate Text field {key}")
            if key == "anchors" and self.current.text == "{":
                self.grouped_fields(fields, "anchors")
                self.finish_field()
                continue
            if key == "font" and self.current.text == "{":
                self.take("{")
                while self.current.text != "}":
                    start = self.current
                    self.font_field(fields, "font." + self.name().text, start)
                    self.finish_field()
                self.take("}")
                self.finish_field()
                continue
            if key.startswith("font."):
                self.font_field(fields, key, start)
                self.finish_field()
                continue
            self.take(":")
            if key.startswith("on"):
                handlers[key] = self.raw_value()
            elif key == "text" and self.current.text in ("qsTr", "qsTranslate", "qsTrId"):
                value = self.raw_value()
            elif key == "text":
                begin = self.index
                raw = self.raw_value()
                self.index, end = begin, self.index
                value = self.value(self.binding)
                assert self.index == end
                fields["text_source"] = raw
            elif key == "id":
                value = self.object_id()
            elif key in ("x", "y", "visible"):
                value = self.raw_value()
            elif key == "z":
                value = self.integer(-(2**31), 2**31 - 1)
            elif key == "color":
                value = self.value(self.color)
            elif key == "width":
                value = self.value(lambda: self.integer(1, 4096))
            elif key == "maximumLineCount":
                value = self.integer(1, 255)
            elif key in TEXT_CHOICES:
                value = self.one_of(TEXT_CHOICES[key])
            elif key == "lineHeight":
                token = self.take()
                if not re.fullmatch(r"[0-9]+(\.[0-9]+)?", token.text) or not 0.5 <= float(token.text) <= 4:
                    raise token.error("lineHeight is a factor from 0.5 to 4")
                value = float(token.text)
            elif key in ANCHORS:
                value = self.raw_value()
            elif key.startswith("anchors."):
                fields[key] = self.raw_value()
                self.finish_field()
                continue
            else:
                raise start.error(f"unsupported Text field {key}")
            if not key.startswith("on"):
                fields[key] = value
            self.finish_field()
        end = self.take("}")
        check_anchors(fields, end)
        return Item("Text", fields, [], handlers, {}, {})

    def easing(self):
        token = self.current
        kind, dot, name = self.path().partition(".")
        if kind != "Easing" or name not in EASINGS:
            raise token.error("easing.type requires one of Easing." + ", ".join(EASINGS))
        return EASINGS[name]

    def animated_value(self, prop):
        if prop != "opacity":
            return self.integer(-(2**31), 2**31 - 1)
        token = self.take()
        if not re.fullmatch(r"[01](\.[0-9]+)?", token.text) or float(token.text) > 1:
            raise token.error("opacity must be between zero and one")
        return int(float(token.text) * 255 + 0.5)

    def animation_fields(self, start, allowed, prop=None):
        """Read the body of an animation object after its name."""
        fields = {}
        self.take("{")
        while self.current.text != "}":
            token = self.current
            key = self.path()
            if key not in allowed:
                raise token.error(f"{start.text} supports only {', '.join(allowed)}")
            if key in fields:
                raise token.error(f"duplicate {start.text} field {key}")
            self.take(":")
            if key == "duration":
                fields[key] = self.integer(0, 2**31 - 1)
            elif key == "easing.type":
                fields[key] = self.easing()
            elif key == "loops":
                fields[key] = self.loops()
            else:
                fields[key] = self.animated_value(prop)
            self.finish_field()
        self.take("}")
        if "duration" not in fields:
            raise start.error(f"{start.text} requires duration")
        return fields

    def loops(self):
        if self.current.text != "Animation":
            return self.integer(1, 2**31 - 1)
        token = self.current
        if self.path() != "Animation.Infinite":
            raise token.error("loops requires a positive integer or Animation.Infinite")
        return 0

    def property_animation(self, start):
        """NumberAnimation or SequentialAnimation as a property value source."""
        self.take("on")
        token = self.name()
        prop = token.text
        if prop not in ("x", "y", "opacity"):
            raise token.error("animations support only x, y or opacity")
        first, loops, keys = None, 1, []

        def number(name, fields):
            if "to" not in fields:
                raise name.error("NumberAnimation requires to")
            keys.append((fields["to"], fields["duration"], fields.get("easing.type", "EQML_LINEAR")))

        if start.text == "NumberAnimation":
            fields = self.animation_fields(
                start, ("from", "to", "duration", "easing.type", "loops"), prop)
            number(start, fields)
            first, loops = fields.get("from"), fields.get("loops", 1)
        else:
            self.take("{")
            seen = False
            while self.current.text != "}":
                name = self.name()
                if name.text == "loops" and not seen:
                    seen = True
                    self.take(":")
                    loops = self.loops()
                    self.finish_field()
                elif name.text == "NumberAnimation":
                    allowed = ("to", "duration", "easing.type")
                    fields = self.animation_fields(
                        name, ("from",) + allowed if not keys else allowed, prop)
                    number(name, fields)
                    first = fields.get("from", first)
                elif name.text == "PauseAnimation":
                    keys.append((None, self.animation_fields(name, ("duration",))["duration"], None))
                else:
                    raise name.error("SequentialAnimation supports one loops field, "
                                     "NumberAnimation and PauseAnimation")
                if self.current.text == ";":
                    self.take(";")
            self.take("}")
        if not any(duration for _, duration, _ in keys):
            raise start.error(f"{start.text} requires a duration above zero")
        return prop, Animation(start, first, loops, keys)

    def container(self, kind, depth, properties):
        if depth > 64:
            raise self.current.error("at most 64 nested containers are supported")
        self.take("{")
        fields, children, handlers, declared, behaviors, animations = {}, [], {}, {}, {}, {}
        while self.current.text != "}":
            start = self.name()
            key = start.text
            while self.current.text == ".":
                self.take(".")
                key += "." + self.name().text
            if key in KINDS:
                if kind == "Image":
                    raise start.error("Image children are unsupported")
                item = self.text_item() if key == "Text" else self.container(key, depth + 1, properties)
                item.token = start
                if any(key in item.fields for key in {"Grid": "xy", "Row": "x", "Column": "y"}.get(kind, "")):
                    raise start.error(f"{kind} determines the x and y of its children")
                children.append(item)
                if self.current.text == ";":
                    self.take(";")
                continue
            if key == "FontLoader":
                if depth:
                    raise start.error("FontLoader must be a child of the root")
                self.font_loader(start)
                if self.current.text == ";":
                    self.take(";")
                continue
            if key == "signal":
                if depth:
                    raise start.error("application signals must be declared on the root")
                token = self.name()
                signal = token.text
                if (not re.fullmatch(r"[a-z][A-Za-z0-9_]*", signal) or
                    signal in RESERVED or signal in SIGNAL_KEYWORDS or signal in self.root_signals):
                    raise token.error(f"invalid or duplicate root signal {signal}")
                types = []
                if self.current.text == "(":
                    self.take("(")
                    while self.current.text != ")":
                        parameter = self.name()
                        if parameter.text not in ("int", "bool") or len(types) == 8:
                            raise parameter.error("a root signal takes up to eight int or bool parameters")
                        types.append(parameter.text)
                        self.name()
                        if self.current.text != ")":
                            self.take(",")
                    self.take(")")
                self.root_signals[signal] = tuple(types)
            elif key == "property":
                type_token = self.name()
                token = self.name()
                property_name = token.text
                if not re.fullmatch(r"[a-z][A-Za-z0-9_]*", property_name):
                    raise token.error(f"invalid property name {property_name}")
                if property_name == "visible":
                    raise token.error("visible is a built-in boolean property")
                if kind == "MouseArea" and type_token.text == "string":
                    if property_name in declared:
                        raise token.error(f"duplicate property {property_name}")
                    declared[property_name] = "string"
                    if self.current.text == ":":
                        self.take(":")
                        if self.current.text not in ("\n", "}", ";"):
                            raise self.current.error("initialized MouseArea string properties are unsupported")
                elif depth == 0 and type_token.text in ("int", "bool", "string", "color"):
                    if (property_name in RESERVED or property_name in properties or property_name in self.strings or
                        property_name in self.colors or property_name in self.static_bools):
                        raise token.error(f"invalid or duplicate integer property {property_name}")
                    if type_token.text == "string":
                        self.strings[property_name] = self.string() if (
                            self.current.text == ":" and self.take(":")) else ""
                        self.finish_field()
                        continue
                    self.take(":")
                    if type_token.text == "color":
                        self.colors[property_name] = self.color()
                        self.finish_field()
                        continue
                    if type_token.text == "int":
                        properties[property_name] = self.integer(-(2**31), 2**31 - 1)
                    elif self.current.text in ("true", "false"):
                        self.static_bools[property_name] = int(self.take().text == "true")
                    else:
                        raise self.current.error("root boolean property requires a literal true or false")
                else:
                    raise start.error("only int, bool, string and color properties of the root and "
                                      "string properties of a MouseArea are supported")
            elif key == "anchors" and self.current.text == "{":
                self.grouped_fields(fields, "anchors")
                self.finish_field()
                continue
            elif key == "Behavior":
                self.take("on")
                axis = self.name().text
                if axis not in ("x", "y"):
                    raise start.error("Behavior supports only x or y")
                if axis in behaviors:
                    raise start.error(f"duplicate Behavior on {axis}")
                self.take("{")
                if self.name().text != "NumberAnimation":
                    raise self.last.error("Behavior requires NumberAnimation")
                number = self.animation_fields(self.last, ("duration", "easing.type"))
                self.finish_field()
                self.take("}")
                behaviors[axis] = (number["duration"], number.get("easing.type", "EQML_LINEAR"))
                self.finish_field()
                continue
            elif key in ("NumberAnimation", "SequentialAnimation"):
                if depth == 0 or kind not in ("Rectangle", "Item", "Image"):
                    raise start.error(f"{key} requires a nested Rectangle, Item or Image")
                prop, animation = self.property_animation(start)
                if prop in animations:
                    raise start.error(f"duplicate animation on {prop}")
                animations[prop] = animation
                self.finish_field()
                continue
            else:
                if key in fields or key in handlers:
                    raise start.error(f"duplicate {kind} field {key}")
                if self.current.text == "{" and key.startswith("anchors"):
                    self.grouped_fields(fields, key)
                    self.finish_field()
                    continue
                if self.current.text == "{":
                    raise start.error(f"unsupported object or grouped property {key}")
                self.take(":")
                if key.startswith("on"):
                    handlers[key] = self.raw_value()
                elif key == "id":
                    fields[key] = self.object_id()
                elif kind == "Image" and key == "source":
                    literal = self.current
                    fields[key] = (literal, self.string())
                elif kind in ("Rectangle", "Item", "Image") and depth == 0 and key in ("width", "height"):
                    fields[key] = self.integer(1, 4096)
                elif kind in ("Rectangle", "Item", "Image", "MouseArea", "Flickable") and key in ("width", "height"):
                    fields[key] = self.value(lambda: self.integer(0, 4096))
                elif kind == "Rectangle" and key == "color":
                    fields[key] = self.value(self.color) if depth else self.color()
                elif kind == "Rectangle" and key == "radius":
                    fields[key] = self.value(lambda: self.integer(0, 4096))
                elif kind in ("Rectangle", "Item", "Flickable") and key == "clip":
                    fields[key] = self.boolean()
                elif kind == "Flickable" and key == "contentHeight":
                    fields[key] = self.value(lambda: self.integer(0, 65535))
                elif kind == "Flickable" and key in ("boundsBehavior", "flickableDirection"):
                    fields[key] = self.one_of({"boundsBehavior": {"Flickable.StopAtBounds": True},
                                               "flickableDirection": {"Flickable.VerticalFlick": True}}[key])
                elif kind == "MouseArea" and key == "preventStealing":
                    fields[key] = self.boolean()
                elif kind == "MouseArea" and key == "pressAndHoldInterval":
                    fields[key] = self.integer(1, 60000)
                elif key == "objectName":
                    fields[key] = self.string()
                elif (kind in ("Rectangle", "Item", "Image") and key == "opacity") or (
                    kind != "Text" and key == "visible"):
                    fields[key] = self.raw_value()
                elif kind == "Grid" and key == "columns":
                    fields[key] = self.integer(1, 4096)
                elif kind == "Grid" and key == "spacing":
                    fields[key] = self.integer(0, 4096)
                elif kind == "Grid" and key in ANCHORS:
                    fields[key] = self.raw_value()
                elif kind in ("Row", "Column") and key == "spacing":
                    fields[key] = self.integer(0, 4096)
                elif kind == "Row" and key == "layoutDirection":
                    fields[key] = self.raw_value()
                elif kind == "Row" and key in ANCHORS:
                    fields[key] = self.raw_value()
                elif (kind == "MouseArea" and key in (
                    "acceptedButtons", "hoverEnabled", "anchors.fill", "drag.target",
                    "drag.axis", "drag.minimumX", "drag.maximumX", "drag.minimumY",
                    "drag.maximumY")):
                    fields[key] = self.raw_value()
                elif key.startswith("anchors."):
                    fields[key] = self.raw_value()
                elif key in ("x", "y"):
                    fields[key] = self.raw_value()
                elif depth and key == "z" and kind in KINDS:
                    fields[key] = self.integer(-(2**31), 2**31 - 1)
                else:
                    raise start.error(f"unsupported {kind} field {key}")
            self.finish_field()
        end = self.take("}")
        if depth == 0:
            for key in ("width", "height"):
                if key not in fields:
                    raise end.error(f"{kind} requires {key}")
            root_properties = properties.keys() | self.static_bools.keys() | self.strings.keys() | self.colors.keys()
            if self.root_signals:
                if "id" not in fields:
                    raise end.error("root signal declarations require a root id")
                members = ITEM_PROPERTIES | root_properties
                if kind == "Rectangle":
                    members |= RECTANGLE_PROPERTIES
                occupied = self.ids | members | ITEM_CALLS | {name + "Changed" for name in members}
                conflicts = self.root_signals.keys() & occupied
                if conflicts:
                    raise end.error(f"root signal name already in use: {min(conflicts)}")
            ambiguous = self.ids.intersection(root_properties)
            if ambiguous:
                raise end.error(f"object id also names a root property: {min(ambiguous)}")
        if kind in ("Grid", "Row"):
            check_anchors(fields, end)
        return Item(kind, fields, children, handlers, declared, behaviors, animations)

    def scene(self):
        self.take("import")
        self.take("QtQuick")
        if re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", self.current.text):
            version = self.take()
            if version.text != "2.0":
                raise version.error("only QtQuick 2.0 or an unversioned QtQuick import is supported")
        self.finish_field()
        start = self.name()
        if start.text not in ("Rectangle", "Item"):
            raise start.error("scene root must be Rectangle or Item")
        properties = {}
        root = self.container(start.text, 0, properties)
        if self.current.text:
            raise self.current.error("unexpected content after the scene")
        if interactive(root):
            return root, properties

        def place_rows(item):
            for child in item.children:
                place_rows(child)
                if item.kind in ("Row", "Grid") and child.kind != "Rectangle":
                    raise child.token.error(f"{item.kind} places fixed-size Rectangle children")
            if item.kind == "Grid":
                for child in item.children:
                    self.constants(child)
                place_grid(item.fields, item.children, self.last)
            if item.kind == "Row":
                for child in item.children:
                    if "y" in child.fields:
                        raise child.token.error("Row determines the x and y of its children")
                    self.constants(child)
                used = place_row(item.fields, item.children, self.last,
                                 self.static_bools)
                if used is not None:
                    self.static_bool_uses.add(used)
        for item in _walk(root):
            self.constants(item)
        place_rows(root)
        return root, properties

    @staticmethod
    def constants(item):
        """A static scene has no bindings."""
        for key in ("width", "height", "radius", "color", "text"):
            value = item.fields.get(key)
            if isinstance(value, RawValue) and value.error is not None:
                raise value.error


def interactive(root):
    return any(item.kind in ("MouseArea", "Column", "Flickable") or item.animations for item in _walk(root))


FONT_WEIGHTS = {"Font.Thin": 100, "Font.ExtraLight": 200, "Font.Light": 300, "Font.Normal": 400,
                "Font.Medium": 500, "Font.DemiBold": 600, "Font.Bold": 700, "Font.ExtraBold": 800,
                "Font.Black": 900}
TEXT_CHOICES = {
    "horizontalAlignment": {"Text.AlignLeft": "EQML_ALIGN_LEFT", "Text.AlignHCenter": "EQML_ALIGN_HCENTER",
                            "Text.AlignRight": "EQML_ALIGN_RIGHT"},
    "wrapMode": {"Text.NoWrap": "EQML_NO_WRAP", "Text.WordWrap": "EQML_WORD_WRAP", "Text.Wrap": "EQML_WRAP"},
    "elide": {"Text.ElideNone": 0, "Text.ElideRight": 1}}
ANCHORS = {"anchors.horizontalCenter": "parent.horizontalCenter",
           "anchors.verticalCenter": "parent.verticalCenter", "anchors.centerIn": "parent"}
RESERVED = {"id", "parent", "width", "height", "color", "anchors", "property", "import",
            "int", "x", "y", "z", "text", "font", "true", "false", "null", "undefined"}


# These QML / JavaScript tokens cannot declare a signal name.
SIGNAL_KEYWORDS = set("""
as break case catch class const continue debugger default delete do else enum export
extends finally for from function get if implements in instanceof interface let new of
on package private protected public readonly required return set signal static super
switch this throw try typeof var void while with
""".split())

# Public Item / Rectangle names already used by Qt. A new application signal
# must not capture a call or property notification belonging to these types.
ITEM_PROPERTIES = set("""
activeFocus activeFocusOnTab anchors antialiasing baseline baselineOffset bottom children
childrenRect clip containmentMask data enabled focus focusPolicy height horizontalCenter
implicitHeight implicitWidth layer left objectName opacity palette parent resources right
rotation scale smooth state states top transform transformOrigin transformOriginPoint
transitions verticalCenter visible visibleChildren width x y z
""".split())
RECTANGLE_PROPERTIES = set("""
border bottomLeftRadius bottomRightRadius color gradient radius topLeftRadius topRightRadius
""".split())
ITEM_CALLS = set("""
childAt contains destroy destroyed dumpItemTree ensurePolished forceActiveFocus grabToImage
mapFromGlobal mapFromItem mapToGlobal mapToItem nextItemInFocusChain paletteCreated
update windowChanged
""".split())


def check_anchors(fields, token):
    hc = "anchors.horizontalCenter" in fields
    vc = "anchors.verticalCenter" in fields
    both = "anchors.centerIn" in fields
    if (both and (hc or vc)) or ((both or hc) and "x" in fields) or ((both or vc) and "y" in fields):
        raise token.error("overlapping anchor and position constraints")


def place_grid(fields, children, end):
    cells = [child.fields for child in children
             if child.fields.get("width", 0) and child.fields.get("height", 0)]
    if not cells:
        return
    columns = fields.get("columns", 4)
    spacing = fields.get("spacing", 0)
    # Qt includes the first trailing empty column when the first row is short.
    widths = [0] * min(columns, len(cells) + 1)
    heights = [0] * ((len(cells) + columns - 1) // columns)
    for index, cell in enumerate(cells):
        row, col = divmod(index, columns)
        widths[col] = max(widths[col], cell["width"])
        heights[row] = max(heights[row], cell["height"])
    def offsets(sizes):
        result = [0]
        for size in sizes[:-1]:
            result.append(result[-1] + size + spacing)
        return result
    xs, ys = offsets(widths), offsets(heights)
    fields["width"], fields["height"] = xs[-1] + widths[-1], ys[-1] + heights[-1]
    if max(fields["width"], fields["height"]) > 4096:
        raise end.error("implicit Grid size exceeds 4096 pixels")
    for index, cell in enumerate(cells):
        row, col = divmod(index, columns)
        cell["x"], cell["y"] = xs[col], ys[row]


def place_row(fields, children, end, properties):
    cells = [child.fields for child in children
             if child.fields.get("width", 0) and child.fields.get("height", 0)]
    spacing = fields.get("spacing", 0)
    direction = fields.get("layoutDirection")
    reverse = False
    used = None
    if direction is not None:
        value = direction.source
        match = re.fullmatch(
            r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*\?\s*Qt\.RightToLeft\s*:\s*Qt\.LeftToRight\s*",
            value)
        if match is not None and match.group(1) in properties:
            reverse = bool(properties[match.group(1)])
            used = match.group(1)
        elif value.strip() == "Qt.RightToLeft":
            reverse = True
        elif value.strip() != "Qt.LeftToRight":
            raise direction.token.error("Row layoutDirection requires a supported static Qt direction")
    if not cells:
        fields["width"], fields["height"] = 0, 0
        return used
    offsets = []
    extent = 0
    for index, cell in enumerate(cells):
        if index:
            extent += spacing
        offsets.append(extent)
        extent += cell["width"]
    height = max(cell["height"] for cell in cells)
    if max(extent, height) > 4096:
        raise end.error("implicit Row size exceeds 4096 pixels")
    fields["width"], fields["height"] = extent, height
    for cell, x in zip(cells, offsets):
        cell["x"] = extent - x - cell.get("width", 0) if reverse else x
        cell["y"] = 0
    return used


def text_initializer(fields, root_id, indices, x, y, parent_width, parent_height):
    prefix, reference, suffix = fields.get("text", ("", None, ""))
    index = -1
    if reference is not None:
        token, path = reference
        if root_id and path.startswith(root_id + "."):
            path = path[len(root_id) + 1:]
        if path not in indices:
            raise token.error(f"unknown root integer property {reference[1]}")
        index = indices[path]
    anchors = []
    if "anchors.centerIn" in fields or "anchors.horizontalCenter" in fields:
        anchors.append("EQML_HCENTER")
    if "anchors.centerIn" in fields or "anchors.verticalCenter" in fields:
        anchors.append("EQML_VCENTER")
    return (f'    {{ .kind = EQML_TEXT, .data.text = {{\n'
            f'      .prefix = {c_string(prefix)}, .suffix = {c_string(suffix)}, .binding = {index},\n'
            f'      .x = {x}, .y = {y}, '
            f'.color = 0x{fields.get("color", 0):04x}, '
            f'.pixel_size = {fields.get("font.pixelSize", 14)}, .anchors = {" | ".join(anchors) or "0"},\n'
            f'      .parent_width = {parent_width}, .parent_height = {parent_height}'
            f'{translated(fields)}{fields.get("layout", "")} }} }},')


def translated(fields):
    """The initializers for a label that is one qsTr()."""
    if "translation" not in fields:
        return ""
    _, note, context = fields["translation"]
    return f", .context = {'_eqml_context' if context is None else c_string(context)}" + (f", .disambiguation = {c_string(note)}" if note is not None else "")


class TextStyles:
    """The layouts and fonts of the Text items."""

    def __init__(self, loaders, fonts, messages, context):
        self.fonts, self.messages, self.context = fonts, messages, context
        self.names = {}
        for loader in loaders:
            token, source = loader["source"]
            if fonts is None:
                raise token.error("FontLoader requires an explicit font loader")
            try:
                family = fonts.load(source)
            except (OSError, ValueError) as error:
                raise token.error(str(error)) from None
            if "id" in loader:
                self.names[loader["id"] + ".name"] = family

    def apply(self, item, changes):
        """Set fields["layout"]. The letters of a label that changes are not known."""
        fields = item.fields
        values = []
        if "font.family" in fields:
            token, family = fields["font.family"]
            text = None if changes else self.letters(fields)
            weight = fields.get("font.weight", fields.get("font.bold"))
            if self.fonts is None:
                raise token.error("font.family requires a FontLoader")
            try:
                symbol = self.fonts.use(self.names.get(family, family), fields.get("font.pixelSize", 14), weight,
                                        fields.get("font.variableAxes", {}), text)
                height = self.fonts.line_height(symbol)
            except ValueError as error:
                raise token.error(str(error)) from None
            values.append(f".font = &{symbol}")
        else:
            for key in ("font.weight", "font.bold", "font.variableAxes"):
                if key in fields:
                    raise QmlError(f"{key} requires font.family")
            size = fields.get("font.pixelSize", 14)
            height = size + (size + 7) // 8
        if "lineHeight" in fields:
            height = round(height * fields["lineHeight"])
            if not 1 <= height <= 255:
                raise QmlError("a line is limited to 255 pixels")
            values.append(f".line_height = {height}")
        for key, name in (("width", "width"), ("maximumLineCount", "max_lines"),
                          ("horizontalAlignment", "align"), ("wrapMode", "wrap"), ("elide", "elide")):
            if key in fields and not isinstance(fields[key], RawValue):
                values.append(f".{name} = {fields[key]}")
        if values:
            fields["layout"] = f", .layout = {{ {', '.join(values)} }}"

    def letters(self, fields):
        """The letters of a constant label and of its translations."""
        value = fields.get("text")
        if value is None:
            return ""
        if isinstance(value, RawValue):
            value = (_constant_string(ScriptParser(value.source).expression_source()), None, "")
        prefix, reference, suffix = value
        text = (prefix or "") + suffix + ("-0123456789" if reference is not None else "")
        if "translation" in fields:
            source, note, context = fields["translation"]
            context = self.context if context is None else context
            for messages in self.messages:
                for key in ((source, context, note or ""), (source, context, "")):
                    text += (messages.get(key) or "").replace("\0", "")
        return text


def paint_items(root, indices):
    def visit(item, x, y, parent_width, parent_height):
        fields = item.fields
        x += fields.get("x", 0)
        y += fields.get("y", 0)
        if item.kind == "Text":
            yield text_initializer(fields, root.fields.get("id"), indices, x, y, parent_width, parent_height)
            return
        width, height = fields.get("width", 0), fields.get("height", 0)
        if item.kind in ("Grid", "Row"):
            if "anchors.centerIn" in fields or "anchors.horizontalCenter" in fields:
                x += (parent_width + 1) // 2 - (width + 1) // 2
            if "anchors.centerIn" in fields or "anchors.verticalCenter" in fields:
                y += (parent_height + 1) // 2 - (height + 1) // 2
        children = sorted(item.children, key=lambda child: child.fields.get("z", 0))
        # Qt stacks siblings as subtrees. Negative-z children precede their parent.
        split = next((i for i, child in enumerate(children) if child.fields.get("z", 0) >= 0), len(children))
        for child in children[:split]:
            yield from visit(child, x, y, width, height)
        # The renderer already clears the scene to the root color before painting.
        if item.kind == "Rectangle" and width and height and (item is not root or split):
            yield (f'    {{ .kind = EQML_RECT, .data.rect = {{ .x = {x}, .y = {y}, '
                   f'.width = {width}, .height = {height}, .color = 0x{fields.get("color", 0xffff):04x}'
                   f'{", .radius = %d" % fields["radius"] if fields.get("radius") else ""} }} }},')
        if item.kind == "Image":
            yield (f'    {{ .kind = EQML_IMAGE, .data.image = {{ .x = {x}, .y = {y}, '
                   f'.bitmap = &{fields["bitmap"]} }} }},')
        for child in children[split:]:
            yield from visit(child, x, y, width, height)

    return list(visit(root, 0, 0, 0, 0))


def _script_path(expression):
    parts = []
    while expression.op == "member":
        parts.append(expression.value)
        expression = expression.args[0]
    if expression.op != "name":
        return None
    return ".".join([expression.value, *reversed(parts)])


def _constant_expression(expression, geometry=None, locals_=None):
    geometry = geometry or {}
    locals_ = locals_ or {}
    if expression.op == "literal" and type(expression.value) in (int, float):
        return expression.value
    if expression.op == "name" and expression.value in locals_:
        value = locals_[expression.value]
        return int(value["code"]) if isinstance(value, dict) else int(value)
    if expression.op == "member":
        path = _script_path(expression)
        if path in geometry:
            value = geometry[path]
            if isinstance(value, (int, float)):
                return value
    if expression.op == "unary" and expression.value in ("+", "-"):
        value = _constant_expression(expression.args[0], geometry, locals_)
        return value if expression.value == "+" else -value
    if expression.op == "binary" and expression.value in ("+", "-"):
        left, right = (_constant_expression(arg, geometry, locals_) for arg in expression.args)
        return left + right if expression.value == "+" else left - right
    raise ValueError("expression is not a constant arithmetic value")


def _raw(value):
    return value.source if isinstance(value, RawValue) else str(value)


def _expression_constant(raw, *, nodes=None, geometry=None, locals_=None):
    try:
        tree = ScriptParser(_raw(raw)).expression_source()
        expression = compile_expression(_raw(raw), nodes=nodes, geometry=geometry,
                                       locals_=locals_)
        if expression.type != "int" or expression.prelude:
            raise ValueError("expected a static integer expression")
        value = _constant_expression(tree, geometry, locals_)
        if not isinstance(value, int):
            raise ValueError("expected an integer expression")
        return value
    except (QmlScriptError, SyntaxError, ValueError) as error:
        token = raw.token if isinstance(raw, RawValue) else None
        raise (token.error(str(error)) if token else QmlError(str(error))) from None


def _interactive_nodes(root):
    nodes = []
    parents = []

    def visit(item, parent):
        index = len(nodes)
        nodes.append(item)
        parents.append(parent)
        children = sorted(item.children, key=lambda child: child.fields.get("z", 0))
        for child in children:
            if child.fields.get("z", 0) < 0:
                raise QmlError("negative z is unsupported in parent-first interactive scene order")
            visit(child, index)

    visit(root, -1)
    return nodes, parents


def _check_layout_cycles(parents, dependencies):
    edges = [[] for _ in parents]
    for index, parent in enumerate(parents):
        if parent >= 0:
            edges[parent].append(index)
    for index, target in dependencies.items():
        edges[target].append(index)
    state = [0] * len(edges)

    def visit(index):
        if state[index] == 1:
            raise QmlError("interactive anchors form a layout cycle")
        if state[index] == 2:
            return
        state[index] = 1
        for dependent in edges[index]:
            visit(dependent)
        state[index] = 2

    for index in range(len(edges)):
        visit(index)


def _known_number(raw, geometry, locals_=None):
    """Compute an expression of constants and of sizes that are constant. Return
    None if it has something else."""
    try:
        tree = ScriptParser(_raw(raw)).expression_source()
    except QmlScriptError as error:
        raise raw.token.error(str(error)) from None

    def known(node):
        path = _script_path(node) if node.op in ("name", "member") else None
        value = geometry.get(path, (locals_ or {}).get(path))
        if isinstance(value, dict):
            value = int(value["code"])
        if value is not None:
            return Expr("literal", value)
        return Expr(node.op, node.value, tuple(known(arg) for arg in node.args))
    value = constant(known(tree))
    if value is None:
        return None
    if type(value[0]) is not int:
        raise raw.token.error("expected a full number of pixels")
    return value[0]


def _anchor_source(fields, name):
    value = fields.get("anchors." + name)
    return _raw(value) if value is not None else None


def _string_expression(value, nodes, slots, limit):
    if value is None:
        return None
    if isinstance(value, tuple):
        prefix, reference, suffix = value
        if reference is not None:
            raise QmlError("integer model bindings are not supported in interactive text")
        literal = prefix + suffix
        if len(literal.encode()) > limit:
            raise QmlError(f"interactive Text initial text is limited to {limit} printable bytes")
        return c_string(literal)
    try:
        tree = ScriptParser(_raw(value)).expression_source()
        expression = compile_expression(_raw(value), nodes=nodes, slots=slots)
    except QmlScriptError as error:
        token = value.token if isinstance(value, RawValue) else None
        raise (token.error(str(error)) if token else QmlError(str(error))) from None
    literal = _constant_string(tree)
    if expression.type != "string" or expression.prelude or literal is None:
        token = value.token if isinstance(value, RawValue) else None
        raise (token.error("interactive labels require static printable text") if token
               else QmlError("interactive labels require static printable text"))
    if len(literal.encode()) > limit:
        token = value.token if isinstance(value, RawValue) else None
        raise (token.error(f"interactive Text initial text is limited to {limit} printable bytes") if token
               else QmlError(f"interactive Text initial text is limited to {limit} printable bytes"))
    return c_string(literal)


def _constant_string(expression):
    if expression.op == "literal" and isinstance(expression.value, str):
        return expression.value
    text = translation(expression)
    if text is not None:
        return text[0] if text[3] is None else None
    if expression.op == "binary" and expression.value == "+":
        left = _constant_string(expression.args[0])
        right = _constant_string(expression.args[1])
        # A translation of a part is not known here, and one of the whole text
        # reads better in other languages.
        if left is not None and right is not None and "call" not in [arg.op for arg in expression.args]:
            return left + right
    return None


def _find_translation(fields):
    if isinstance(fields["text"], RawValue):
        text = translation(ScriptParser(fields["text"].source).expression_source())
        if text is not None:
            fields["translation"] = text[:3]


def _referenced_text_targets(source):
    tree, _ = ScriptParser(source).handler()
    targets = set()

    def visit(node):
        if not hasattr(node, "op"):
            return
        if node.op == "member":
            path = _script_path(node)
            if path and path.endswith(".text"):
                targets.add(path.rsplit(".", 1)[0])
        if hasattr(node, "value"):
            visit(node.value)
        for child in node.args:
            visit(child)

    visit(tree)
    return targets


def _interactive_opacity(raw, nodes, ids):
    try:
        tree = ScriptParser(raw.source).expression_source()
        binding = compile_expression(raw.source, nodes=ids)
    except QmlScriptError as error:
        raise raw.token.error(str(error)) from None
    if tree.op == "literal" and type(tree.value) in (int, float):
        if not 0 <= tree.value <= 1:
            raise raw.token.error("opacity must be between zero and one")
        return -1, 0, int((1 - tree.value) * 255 + 0.5)
    condition, pressed, unpressed = tree.args if tree.op == "conditional" else (None, None, None)
    area_name = None
    if (condition is not None and condition.op == "member" and
        condition.value == "containsPress" and condition.args[0].op == "name"):
        area_name = condition.args[0].value
    if (binding.type != "float" or binding.prelude or area_name not in ids or
        (area_name in ids and nodes[ids[area_name]].kind != "MouseArea") or
        pressed.op != "literal" or type(pressed.value) not in (int, float) or
        unpressed.op != "literal" or type(unpressed.value) not in (int, float) or
        unpressed.value != 1.0):
        raise raw.token.error("opacity supports a containsPress ternary with opaque default")
    opacity = float(pressed.value)
    if not 0 <= opacity <= 1:
        raise raw.token.error("opacity must be between zero and one")
    return ids[area_name], int((1.0 - opacity) * 255 + 0.5), 0


def _anchored(fields):
    """Tell for each axis whether an anchor controls it."""
    return {
        "x": any(key in fields for key in ("anchors.fill", "anchors.left", "anchors.right",
                                             "anchors.horizontalCenter", "anchors.centerIn")),
        "y": any(key in fields for key in ("anchors.fill", "anchors.top", "anchors.bottom",
                                             "anchors.verticalCenter", "anchors.centerIn")),
    }


NODE_LIMIT, SLOT_LIMIT, GRID_COLUMNS = 2048, 1024, 32
POSITIONERS = ("Column", "Row", "Grid")


def _resolve_sizes(nodes, parents, geometry):
    """Find the sizes that do not change, also those from another item."""
    waiting = [(index, key) for index, item in enumerate(nodes) for key in ("width", "height")
               if isinstance(item.fields.get(key), RawValue) or "anchors.fill" in item.fields]
    while waiting:
        left = []
        for index, key in waiting:
            fields, parent = nodes[index].fields, nodes[parents[index]] if parents[index] >= 0 else None
            size = parent.fields.get(key, 0) if parent and parent.kind not in POSITIONERS else None
            if "anchors.fill" in fields:
                if _raw(fields["anchors.fill"]) != "parent" or parent is None or parent.kind in (
                        *POSITIONERS, "Text", "Flickable"):
                    raise fields["anchors.fill"].token.error("anchors.fill requires a parent with a size")
                margin = fields.get("anchors.margins", 0)
                if isinstance(margin, RawValue):
                    margin = _known_number(margin, geometry)
                value = None if not isinstance(size, int) or margin is None else max(size - 2 * margin, 0)
            else:
                known = dict(geometry)
                if isinstance(size, int):
                    known["parent." + key] = size
                other = "height" if key == "width" else "width"
                if size is not None and isinstance(parent.fields.get(other, 0), int):
                    known["parent." + other] = parent.fields.get(other, 0)
                value = _known_number(fields[key], known)
            if value is None:
                left.append((index, key))
                continue
            if not 0 <= value <= 4096:
                raise QmlError(f"{key} is outside 0..4096")
            fields[key] = value
            if "id" in fields:
                geometry[f"{fields['id']}.{key}"] = value
        if len(left) == len(waiting):
            break
        waiting = left
    for index, key in waiting:
        fields = nodes[index].fields
        if "anchors.fill" in fields:
            margin = fields.get("anchors.margins", 0)
            if isinstance(margin, RawValue):
                margin = _known_number(margin, geometry)
            if margin is None:
                raise fields["anchors.margins"].token.error("anchors.margins must be constant")
            fields[key] = RawValue(f"parent.{key} - {2 * margin}" if margin else f"parent.{key}",
                                   fields["anchors.fill"].token)


class Bindings:
    """The expressions that the program computes again after a change."""

    def __init__(self, ids, slots, geometry, areas, nodes, parents):
        self.ids, self.slots, self.geometry, self.areas = ids, slots, geometry, areas
        self.nodes, self.parents = nodes, parents
        self.blocks = []
        # What needs what: (node, "x", "y", "width", "height", "visible" or "text") with a set of the same.
        self.needs = {}
        self.order = {}

    def compile(self, raw, index, what=None, geometry=None, **options):
        try:
            value = compile_expression(raw.source, nodes=self.ids, slots=self.slots,
                                       geometry=geometry or self.geometry, coordinates={}, checked_math=True,
                                       item=index, parent=self.parents[index],
                                       area=index if self.nodes[index].kind == "MouseArea" else None,
                                       areas=self.areas, **options)
            if what:
                self.needs.setdefault((index, what), {}).update(dict.fromkeys(value.reads, raw))
            return value
        except QmlScriptError as error:
            # A plain word can be a wrong constant.
            if raw.error is not None and re.fullmatch(r"[A-Za-z_]\w*", raw.source):
                raise raw.error from None
            raise raw.token.error(str(error)) from None

    def check_loops(self):
        """Refuse a place, a size or a visibility that needs itself."""
        def places(index, what):
            parent, fields = self.parents[index], self.nodes[index].fields
            size = {"x": "width", "y": "height"}[what]
            kind = self.nodes[parent].kind if parent >= 0 else None
            if kind in {"x": ("Row", "Grid"), "y": ("Column", "Grid")}[what]:
                # The objects before this one move it, and the columns or rows of a grid.
                children = [child for child, other in enumerate(self.parents) if other == parent]
                columns = self.nodes[parent].fields.get("columns", 4)
                number = children.index(index)
                for at, child in enumerate(children):
                    moves = at < number if kind != "Grid" else at % columns < number % columns if what == "x" else \
                        at // columns < number // columns
                    if moves:
                        yield (child, size), None
                    if moves or at < number:
                        yield from self.needs.get((child, "visible"), {}).items()
            elif what == "y" and "anchors.bottom" in fields:
                target, _, edge = str(_anchor_source(fields, "bottom")).rpartition(".")
                yield (index, size), None
                if target == "parent":
                    yield (parent, size), None
                elif target in self.ids:
                    yield (self.ids[target], "y"), None
                    if edge == "bottom":
                        yield (self.ids[target], size), None
            elif parent >= 0 and ("anchors.centerIn" in fields or {
                    "x": "anchors.horizontalCenter", "y": "anchors.verticalCenter"}[what] in fields):
                yield (index, size), None
                yield (parent, size), None

        def needs(key):
            index, what = key
            yield from self.needs.get(key, {}).items()
            if what == "visible" and self.parents[index] >= 0:
                yield (self.parents[index], "visible"), None
            node = self.nodes[index]
            if what in ("x", "y"):
                yield from places(index, what)
            if node.kind == "Text":
                if what == "height":
                    yield (index, "width"), None
                if what == "height" or what == "width" and "width" not in self.nodes[index].fields:
                    yield (index, "text"), None
            if what in ("width", "height") and self.nodes[index].kind in POSITIONERS:
                for child, parent in enumerate(self.parents):
                    if parent == index:
                        yield (child, what), None
                        # Only the own visibility of a child counts.
                        yield from self.needs.get((child, "visible"), {}).items()
        state = {}

        def visit(key, raw):
            state[key] = 1
            for other, source in needs(key):
                if state.get(other) == 1:
                    raise (source or raw).token.error("this binding needs its own result")
                if other not in state:
                    visit(other, source or raw)
            state[key] = 2
            self.order[key] = len(self.order)
        for key, sources in self.needs.items():
            if key not in state:
                visit(key, next(iter(sources.values()), None))

    def check(self, raw, value, *types):
        if value.type not in types:
            raise raw.token.error(f"the binding has the type {value.type} and not {types[0]}")
        return value

    def add(self, values, call, *targets):
        """Add C code that uses the values and changes the targets, which are as in needs."""
        uses = sorted(set().union(*(value.uses for value in values)))
        if not uses:
            uses = ["START"]
        lines = [line for value in values for line in value.prelude]
        test = " | ".join(f"EQML_USES_{use}" for use in uses)
        self.blocks.append((targets, f"\tif (uses & ({test})) {{\n" + "".join(f"\t{line}\n" for line in lines) +
                           f"\t\tif ({call} != 0)\n\t\t\treturn -1;\n\t}}"))

    def function(self):
        # A long chain needs one step if each source comes before its users.
        last = len(self.order)
        blocks = sorted(self.blocks, key=lambda block: max((self.order[key] for key in block[0] if key in self.order), default=last))
        return ["static int", "_eqml_update(struct eqml_ui *ui, unsigned int uses)", "{", *(code for _, code in blocks),
                "\treturn 0;", "}", ""]


def interactive_scene(root, properties, name, bitmap_lines, bindings, parser, styles, expander=None):
    signal_paths = {f'{root.fields["id"]}.{signal}': (signal, types) for signal, types in parser.root_signals.items()}
    nodes, parents = _interactive_nodes(root)
    if len(nodes) > NODE_LIMIT:
        raise QmlError(f"interactive scenes are limited to {NODE_LIMIT} nodes")
    ids = {}
    for index, item in enumerate(nodes):
        ident = item.fields.get("id")
        if ident:
            ids[ident] = index
    geometry = {}
    for item in nodes:
        ident = item.fields.get("id")
        if ident and item.kind not in (*POSITIONERS, "Text"):
            for dimension in ("width", "height", "x", "y"):
                value = item.fields.get(dimension)
                if isinstance(value, int):
                    geometry[f"{ident}.{dimension}"] = value
    _resolve_sizes(nodes, parents, geometry)

    def controlled(index):
        """Tell for each axis what gives the position."""
        kind = nodes[parents[index]].kind if parents[index] >= 0 else None
        result = {axis: "anchors" if anchored else None for axis, anchored in _anchored(nodes[index].fields).items()}
        for axis in {"Column": "y", "Row": "x", "Grid": "xy"}.get(kind, ""):
            if result[axis] or axis in nodes[index].animations or axis in nodes[index].behaviors:
                raise QmlError(f"{kind} determines the {axis} of its children")
            result[axis] = f"its {kind}"
        return result

    coordinates = {}
    for index, item in enumerate(nodes):
        ident = item.fields.get("id")
        if not ident:
            if item.behaviors:
                raise QmlError("Behavior requires an identified Rectangle, Item or Image")
            continue
        if item.kind not in ("Rectangle", "Item", "Image"):
            if item.behaviors:
                raise QmlError("Behavior is supported only on Rectangle, Item and Image coordinates")
            continue
        fields = item.fields
        anchored = controlled(index)
        for axis in ("x", "y"):
            bound = isinstance(fields.get(axis), RawValue) and _known_number(fields[axis], {
                **geometry, **_sizes(nodes, parents, index)}, _own_sizes(fields)) is None
            if bound and axis in item.animations:
                raise item.animations[axis].token.error(f"animation on {axis} conflicts with a binding")
            if axis in item.behaviors and anchored[axis]:
                raise QmlError(f"Behavior on {axis} conflicts with anchors")
            if axis in item.behaviors and axis in item.animations:
                raise item.animations[axis].token.error(
                    f"animation on {axis} conflicts with Behavior on {axis}")
            duration, easing = item.behaviors.get(axis, (0, "EQML_LINEAR"))
            coordinates[f"{ident}.{axis}"] = {
                "node": index,
                "axis": "EQML_AXIS_X" if axis == "x" else "EQML_AXIS_Y",
                "duration_ms": duration,
                "easing": easing,
                "writable": not anchored[axis] and axis not in item.animations and not bound,
                "anchor_error": f"{axis} is controlled by " + (
                    anchored[axis] or ("a binding" if bound else "an animation")),
            }

    # Find Texts whose values can be changed by handlers before assigning the
    # stable string-slot indices used by both the node and generated callbacks.
    dynamic_texts = set()
    for item in nodes:
        if item.kind == "Text" and item.fields.get("text") == ("", None, "") and "id" in item.fields:
            # An empty text with a name is for the program, as one without a text.
            del item.fields["text"]
        if item.kind == "Text" and ("text" not in item.fields or item.handlers):
            dynamic_texts.add(item.fields.get("id"))
        for raw in item.handlers.values():
            try:
                dynamic_texts.update(_referenced_text_targets(raw.source))
            except QmlScriptError as error:
                raise raw.token.error(str(error)) from None
    slots = {f"{ident}.visible": {"type": "bool", "visible_node": index,
                                  "bound": "visible" in nodes[index].fields and
                                  _raw(nodes[index].fields["visible"]) not in ("true", "false")}
             for ident, index in ids.items()}
    text_slot = {}
    area_slot = {}
    slot_count = 0
    ints = []
    root_id = root.fields.get("id")

    def add_property(key, spec):
        slots[key] = spec
        if root_id:
            slots[f"{root_id}.{key}"] = spec
    for kind, table in (("int", properties), ("bool", parser.static_bools), ("color", parser.colors)):
        for key, value in table.items():
            add_property(key, {"type": kind, "int_index": len(ints)})
            ints.append(value)
    for key in parser.strings:
        add_property(key, {"type": "string", "index": slot_count})
        slot_count += 1
    areas = {ident for ident, index in ids.items() if nodes[index].kind == "MouseArea"}
    bound = Bindings(ids, slots, geometry, areas, nodes, parents)
    # A text can be a string property, a binding, or for the program.
    text_values = {}
    for index, item in enumerate(nodes):
        value = item.fields.get("text") if item.kind == "Text" else None
        if isinstance(value, tuple) and value[1] is not None:
            value = item.fields["text_source"]
        if not isinstance(value, RawValue):
            continue
        spec = slots.get(value.source)
        if spec and spec["type"] == "string" and "index" in spec:
            text_slot[index] = spec["index"]
            del item.fields["text"]
            continue
        try:
            tree = ScriptParser(value.source).expression_source()
            if _constant_string(tree) is not None:
                continue
        except QmlScriptError as error:
            raise value.token.error(str(error)) from None
        around = {**geometry, **_sizes(nodes, parents, index)}
        compiled = bound.compile(value, index, "text", geometry=around)
        if compiled.type in ("int", "float", "bool"):
            # As in Qt, a number becomes a text.
            compiled = bound.compile(replace(value, source=f'"" + ({value.source})'), index, "text", geometry=around)
        bound.check(value, compiled, "string")
        if item.fields.get("id") in dynamic_texts and "id" in item.fields:
            raise value.token.error("a handler assigns this text, and it has a binding")
        text_values[index] = compiled
        del item.fields["text"]
    for index, item in enumerate(nodes):
        ident = item.fields.get("id")
        if item.kind == "Text" and index not in text_slot and (
                text_values[index].static is False if index in text_values else ident in dynamic_texts):
            text_slot[index] = slot_count
            if ident:
                slots[f"{ident}.text"] = {"index": slot_count, "type": "string"}
            slot_count += 1
        if item.kind == "MouseArea":
            for property_name, property_type in item.properties.items():
                if property_type != "string":
                    raise QmlError(f"unsupported MouseArea property type {property_type}")
                area_slot[(index, property_name)] = slot_count
                if ident:
                    slots[f"{ident}.{property_name}"] = {"index": slot_count, "type": "string"}
                slot_count += 1
    if slot_count > SLOT_LIMIT:
        raise QmlError(f"interactive scenes are limited to {SLOT_LIMIT} string slots")

    callbacks = []
    dispatch = {}
    signal_masks = [set() for _ in nodes]
    for index, item in enumerate(nodes):
        for key, handler in item.handlers.items():
            try:
                canonical = canonical_signal(key)
                signal = signal_enum(canonical)
                if item.kind == "MouseArea" and canonical == "onTextChanged":
                    raise QmlScriptError("MouseArea has no textChanged signal")
                if item.kind == "Text" and canonical != "onTextChanged":
                    raise QmlScriptError("Text supports only onTextChanged")
                if item.kind not in ("Text", "MouseArea"):
                    raise QmlScriptError("this item kind does not support handlers")
                local_slots = dict(slots)
                if item.kind == "Text" and index in text_slot:
                    local_slots["text"] = {"index": text_slot[index], "type": "string"}
                for property_name in item.properties:
                    local_slots[property_name] = {
                        "index": area_slot[(index, property_name)], "type": item.properties[property_name]}
                function = f"_eqml_handler_{index}_{len(callbacks)}"
                allow_mouse = canonical not in ("onEntered", "onExited", "onTextChanged")
                callbacks.append(compile_handler(handler.source, function,
                    current_node=index, nodes=ids, slots=local_slots,
                    allow_mouse=allow_mouse, coordinates=coordinates, signals=signal_paths, areas=areas, item=index,
                    parent=parents[index]))
                dispatch[(index, signal)] = function
                signal_masks[index].add(signal)
            except QmlScriptError as error:
                raise handler.token.error(str(error)) from None

    # Fill node records after all ids and text slots are known. Geometry used
    # in arithmetic bindings is static for this profile except drag motion.
    records = []
    animation_lines, tracks = [], []
    bottom_dependencies = {}
    root_fields = root.fields
    for index, item in enumerate(nodes):
        fields = item.fields
        parent_index = parents[index]
        parent = nodes[parent_index] if parent_index >= 0 else None
        item_geometry = {**geometry, **_sizes(nodes, parents, index)}
        locals_ = _own_sizes(fields)

        def number(key, default=0, low=0, high=65535):
            """A constant, or the expression of a binding."""
            value = fields.get(key, default)
            if isinstance(value, RawValue):
                known = _known_number(value, item_geometry, locals_)
                if known is None:
                    return value
                value = known
            if not low <= value <= high:
                raise QmlError(f"{key} is outside {low}..{high}")
            return value

        def bind(raw, *types, what=None, **options):
            options.setdefault("geometry", {**item_geometry, **{key: value for key, value in locals_.items()}})
            return bound.check(raw, bound.compile(raw, index, what, **options), *types)

        width, height = number("width"), number("height")
        if isinstance(width, RawValue) or isinstance(height, RawValue):
            if item.kind == "Image":
                raise item.token.error("an Image has the size of its file")
            sizes, names = [], 0
            for key, value in (("width", width), ("height", height)):
                compiled = None if isinstance(value, int) else bind(value, "int", what=key, names=names)
                names = compiled.names if compiled else names
                sizes.append((None if compiled else str(value), compiled))
            bound.add([value for _, value in sizes if value], f"eqml_ui_set_size(ui, {index}, " + ", ".join(
                text or f"eqml_extent({value.code})" for text, value in sizes) + ")", (index, "width"), (index, "height"))
            width, height = (value if isinstance(value, int) else 0 for value in (width, height))
        place = {"x": number("x", 0, -(2**31), 2**31 - 1), "y": number("y", 0, -(2**31), 2**31 - 1)}
        for axis, value in place.items():
            if not isinstance(value, RawValue):
                continue
            compiled = bind(value, "int", what=axis)
            spec = coordinates.get(f'{fields.get("id")}.{axis}', {})
            bound.add([compiled], f"eqml_ui_animate(ui, {index}, EQML_AXIS_{axis.upper()}, {compiled.code}, "
                      f'{spec.get("duration_ms", 0)}, {spec.get("easing", "EQML_LINEAR")})', (index, axis))
            place[axis] = 0
        x, y = place["x"], place["y"]
        controlled(index)
        if not isinstance(x, int) or not isinstance(y, int):
            raise QmlError("node x and y must resolve to integer coordinates")
        if not -(2**31) <= x < 2**31 or not -(2**31) <= y < 2**31:
            raise QmlError("node coordinates must fit signed 32-bit integers")

        anchors = 0
        bottom_edge = "EQML_EDGE_NONE"
        bottom_target = -1
        bottom_margin = 0
        margin = fields.get("anchors.margins", 0)
        if isinstance(margin, RawValue):
            margin = _expression_constant(margin, nodes=ids, geometry=item_geometry)
        if not isinstance(margin, int) or not 0 <= margin <= 32767:
            raise QmlError("anchor margins must be an integer in 0..32767")
        fill = _anchor_source(fields, "fill")
        top = _anchor_source(fields, "top")
        left = _anchor_source(fields, "left")
        center = _anchor_source(fields, "centerIn")
        hcenter = _anchor_source(fields, "horizontalCenter")
        vcenter = _anchor_source(fields, "verticalCenter")
        bottom = _anchor_source(fields, "bottom")
        right = _anchor_source(fields, "right")
        if right is not None:
            raise QmlError("anchors.right is unsupported in the interactive profile")
        if parent is None and any(value is not None for value in
                                  (fill, top, left, center, hcenter, vcenter, bottom)):
            raise QmlError("interactive anchors require a parent item")
        if fill is not None:
            if item.kind in ("Text", "Image", *POSITIONERS) or any(
                value is not None for value in (top, left, center, hcenter, vcenter, bottom)):
                raise QmlError("anchors.fill is for a Rectangle, Item, MouseArea or Flickable without other anchors")
            x = y = margin
        if center is not None:
            if center != "parent" or any(value is not None for value in (hcenter, vcenter, top, left, bottom)):
                raise QmlError("anchors.centerIn supports only the immediate parent")
            anchors = 3
            x = y = 0
        if hcenter is not None:
            if hcenter != "parent.horizontalCenter" or left is not None:
                raise QmlError("anchors.horizontalCenter supports only the immediate parent")
            anchors |= 1
            x = 0
        if vcenter is not None:
            if vcenter != "parent.verticalCenter" or top is not None:
                raise QmlError("anchors.verticalCenter supports only the immediate parent")
            anchors |= 2
            y = 0
        if top is not None:
            if top != "parent.top" or anchors & 2:
                raise QmlError("anchors.top supports only an uncentered immediate parent")
            y = margin
        if left is not None:
            if left != "parent.left" or anchors & 1:
                raise QmlError("anchors.left supports only an uncentered immediate parent")
            x = margin
        if bottom is not None:
            if anchors & 2 or top is not None:
                raise QmlError("bottom anchors cannot be combined with vertical centering or top anchors")
            target, dot, edge = bottom.rpartition(".")
            if dot != "." or edge not in ("top", "bottom"):
                raise QmlError("bottom anchor target must end in .top or .bottom")
            if target == "parent":
                bottom_target = parent_index
            elif target in ids:
                bottom_target = ids[target]
            else:
                raise QmlError(f"unknown bottom anchor target {target}")
            if bottom_target < 0 or nodes[bottom_target].kind == "MouseArea":
                raise QmlError("bottom anchors must target a visual node")
            if bottom_target == index:
                raise QmlError("bottom anchor cannot target itself")
            bottom_dependencies[index] = bottom_target
            bottom_edge = "EQML_EDGE_TOP" if edge == "top" else "EQML_EDGE_BOTTOM"
            bottom_margin = margin
            y = 0
        if margin and top is None and left is None and bottom is None and fill is None:
            raise QmlError("anchors.margins needs a positional anchor")

        color = fields.get("color", 0xffff if item.kind == "Rectangle" else 0)
        if isinstance(color, RawValue):
            compiled = bind(color, "color", color=lambda text: _rgb565(text, fields["color"].token))
            bound.add([compiled], f"eqml_ui_set_color(ui, {index}, (uint16_t){compiled.code})")
            color = 0
        pixel_size = fields.get("font.pixelSize", 14)
        text = None
        if item.kind == "Text" and "text" in fields:
            text = _string_expression(fields["text"], ids, slots, 4095)
            _find_translation(fields)
        if index in text_values:
            value = text_values[index]
            bound.add([value], f"eqml_ui_set_label(ui, {index}, {value.code})" if value.static else
                      f"eqml_ui_set(ui, {text_slot[index]}, {value.code})", (index, "text"))
        if item.kind == "Text":
            styles.apply(item, index in text_slot or index in text_values)

        opacity_area, pressed_transparency, transparency = -1, 0, 0
        if "opacity" in fields:
            opacity_area, pressed_transparency, transparency = _interactive_opacity(
                fields["opacity"], nodes, ids)
        hidden = 0
        if "visible" in fields:
            value = _raw(fields["visible"])
            if value not in ("true", "false"):
                compiled = bind(fields["visible"], "bool", what="visible")
                bound.add([compiled], f"eqml_ui_set_visible(ui, {index}, {compiled.code})", (index, "visible"))
            hidden = int(value == "false")

        extra = "".join(f", .{key} = {value}" for key, value in (
            ("spacing", fields.get("spacing", 0)), ("clip", int(fields.get("clip", False))),
            ("keep_press", int(fields.get("preventStealing", False))),
            ("hold_ms", fields.get("pressAndHoldInterval", 0))) if value)
        if "radius" in fields:
            radius = number("radius")
            if isinstance(radius, RawValue):
                raise radius.token.error("radius must be constant")
            extra += f", .radius = {radius}"
        if item.kind == "Grid":
            columns = fields.get("columns", 4)
            if columns > GRID_COLUMNS:
                raise item.token.error(f"a Grid with other objects has at most {GRID_COLUMNS} columns")
            extra += f", .columns = {columns}"
        if item.kind == "Flickable":
            if "boundsBehavior" not in fields:
                raise item.token.error("a Flickable needs boundsBehavior: Flickable.StopAtBounds, "
                                       "because its content does not go over the end")
            content = number("contentHeight")
            target, more = -1, content
            if isinstance(content, RawValue):
                match = re.fullmatch(r"(\w+)\.height(?:\s*\+\s*([0-9]{1,4}))?", content.source)
                if match is None or match[1] not in ids:
                    raise content.token.error("contentHeight is a number, or the height of an object with a number")
                target, more = ids[match[1]], match[2] or 0
            extra += f", .content = {target}, .content_height = {more}"

        buttons = "EQML_BUTTON_LEFT"
        hover = 0
        drag_axes, drag_target = 0, -1
        min_x = max_x = min_y = max_y = 0
        if item.kind == "MouseArea":
            accepted = fields.get("acceptedButtons")
            if accepted is not None:
                accepted_value = _raw(accepted)
                if accepted_value == "Qt.AllButtons":
                    buttons = "EQML_BUTTON_ALL"
                else:
                    raise accepted.token.error("acceptedButtons supports Qt.AllButtons in this profile")
            if "hoverEnabled" in fields:
                value = _raw(fields["hoverEnabled"])
                if value not in ("true", "false"):
                    raise fields["hoverEnabled"].token.error("hoverEnabled must be a boolean literal")
                hover = int(value == "true")
            target = fields.get("drag.target")
            axis = fields.get("drag.axis")
            if target is not None or axis is not None:
                target_name = _raw(target) if target is not None else ""
                if target_name not in ids:
                    raise (target.token.error("drag.target must name an object id") if target else QmlError("drag.axis requires drag.target"))
                drag_target = ids[target_name]
                if nodes[drag_target].kind != "Rectangle":
                    raise (target.token.error("drag.target must name a Rectangle") if target
                           else QmlError("drag.target must name a Rectangle"))
                axis_name = _raw(axis) if axis is not None else "Drag.XAndYAxis"
                axes = {"Drag.XAxis": 1, "Drag.YAxis": 2, "Drag.XAndYAxis": 3}
                if axis_name not in axes:
                    raise (axis.token.error("unsupported drag.axis") if axis else QmlError("drag.target requires drag.axis"))
                drag_axes = axes[axis_name]
                for bit, name_ in ((1, "x"), (2, "y")):
                    if drag_axes & bit and name_ in nodes[drag_target].animations:
                        raise nodes[drag_target].animations[name_].token.error(
                            f"animation on {name_} conflicts with a drag")
                for key, dest in (("drag.minimumX", "min_x"), ("drag.maximumX", "max_x"),
                                  ("drag.minimumY", "min_y"), ("drag.maximumY", "max_y")):
                    raw = fields.get(key)
                    if raw is not None:
                        value = _expression_constant(raw, nodes=ids, geometry=item_geometry,
                                                     locals_=locals_)
                        if dest == "min_x": min_x = value
                        elif dest == "max_x": max_x = value
                        elif dest == "min_y": min_y = value
                        else: max_y = value
                if drag_axes & 1:
                    if "drag.minimumX" not in fields or "drag.maximumX" not in fields:
                        raise QmlError("horizontal drag requires minimumX and maximumX")
                    if min_x > max_x:
                        raise QmlError("drag.minimumX must not exceed drag.maximumX")
                elif any(key in fields for key in ("drag.minimumX", "drag.maximumX")):
                    raise QmlError("horizontal drag limits require an X drag axis")
                if drag_axes & 2:
                    if "drag.minimumY" not in fields or "drag.maximumY" not in fields:
                        raise QmlError("vertical drag requires minimumY and maximumY")
                    if min_y > max_y:
                        raise QmlError("drag.minimumY must not exceed drag.maximumY")
                elif any(key in fields for key in ("drag.minimumY", "drag.maximumY")):
                    raise QmlError("vertical drag limits require a Y drag axis")
            elif any(key in fields for key in ("drag.minimumX", "drag.maximumX", "drag.minimumY", "drag.maximumY")):
                raise QmlError("drag limits require drag.target")
            if any(not -(2**15) <= value < 2**15 for value in (min_x, max_x, min_y, max_y)):
                raise QmlError("drag limits must fit signed 16-bit integers")

        signal_bits = " | ".join(f"(1U << {signal})" for signal in sorted(
            signal_masks[index], key=lambda value: list(("EQML_ENTERED", "EQML_EXITED", "EQML_PRESSED",
            "EQML_RELEASED", "EQML_CLICKED", "EQML_DOUBLE_CLICKED", "EQML_PRESS_AND_HOLD",
            "EQML_TEXT_CHANGED", "EQML_POSITION_CHANGED", "EQML_CANCELED")).index(value))) or "0"
        for prop, animation in item.animations.items():
            if prop == "opacity" and opacity_area >= 0:
                raise animation.token.error("animation on opacity conflicts with an opacity binding")
            if prop in ("x", "y") and _anchored(fields)[prop]:
                raise animation.token.error(f"animation on {prop} conflicts with anchors")
            keys = f"_eqml_keys_{len(tracks)}"
            animation_lines.append(f"static const struct eqml_key {keys}[] = {{")
            for to, duration, easing in animation.keys:
                animation_lines.append(f"    {{ .duration = {duration}, .pause = 1 }}," if to is None else
                    f"    {{ .to = {to}, .duration = {duration}, .easing = {easing} }},")
            animation_lines.append("};")
            start = animation.start
            tracks.append(f"    {{ .node = {index}, .axis = EQML_AXIS_{prop.upper()}, "
                f".from = {start or 0}, .has_from = {int(start is not None)}, .loops = {animation.loops}, "
                f".keys = {keys}, .key_count = {len(animation.keys)} }},")
        text_slot_index = text_slot.get(index, -1)
        node_kind = {"Rectangle": "RECT", "Item": "ITEM", "Text": "TEXT", "MouseArea": "AREA",
                     "Image": "IMAGE", "Column": "COLUMN", "Row": "ROW", "Grid": "GRID",
                     "Flickable": "FLICKABLE"}[item.kind]
        records.append(
            "    { .kind = EQML_NODE_%s, .parent = %d, .x = %d, .y = %d, "
            ".width = %d, .height = %d, .color = 0x%04x, .pixel_size = %d, .anchors = %d, "
            ".bottom_edge = %s, .bottom_target = %d, .bottom_margin = %d, .text = %s, "
            ".text_slot = %d, .opacity_area = %d, .pressed_transparency = %d, "
            ".transparency = %d, .hidden = %d, .buttons = %s, .signals = %s, .hover = %d, .drag_axes = %d, .drag_target = %d, "
            ".min_x = %d, .max_x = %d, .min_y = %d, .max_y = %d%s }," % (
                node_kind, parent_index, x, y, width, height, color, pixel_size, anchors,
                bottom_edge, bottom_target, bottom_margin, text or "NULL", text_slot_index,
                opacity_area, pressed_transparency, transparency, hidden, buttons, signal_bits, hover, drag_axes, drag_target,
                min_x, max_x, min_y, max_y,
                ", .bitmap = &" + fields["bitmap"] if item.kind == "Image" else
                translated(fields) + fields.get("layout", "") + extra))

    if bindings is not None:
        for kind in (properties, parser.static_bools, parser.colors):
            bindings.extend((f"property_{key}", slots[key]["int_index"]) for key in kind)
        bindings.extend((f"text_{key}", slots[key]["index"]) for key in parser.strings)
        if expander:
            bindings.extend(_row_steps(expander, ids, text_slot))
        for ident, index in ids.items():
            if expander and ident in expander.hidden:
                continue
            bindings.append((f"node_{ident}", index))
            if index in text_slot:
                bindings.append((f"text_{ident}", text_slot[index]))
            for axis, (duration, _) in nodes[index].behaviors.items():
                bindings.append((f"duration_{axis}_{ident}", duration))

    _check_layout_cycles(parents, bottom_dependencies)
    lines = ['/* Generated by EmberBSD qml-compile. */', '#include "eqml.h"',
             '#include "eqml_input.h"', '#include <errno.h>', '#include <stdio.h>',
             '#include <stdint.h>', '#include <string.h>',
             '#if EQML_SCENE_ABI != 11', '#error "Expected EmberBSD QML scene ABI 11"', '#endif', '',
             *bitmap_lines, *(styles.fonts.lines() if styles.fonts else []),
             "static const struct eqml_node nodes[] = {", *records, "};", ""]
    if tracks:
        lines.extend([*animation_lines, "static const struct eqml_track tracks[] = {", *tracks, "};", ""])
    if ints:
        lines.extend([f"static const int32_t ints[] = {{ {', '.join(map(str, ints))} }};", ""])
    if any(parser.strings.values()):
        lines.extend(["static const char *const texts[] = {",
                      *(f"    {c_string(text)}," for text in parser.strings.values()),
                      *["    NULL,"] * (slot_count - len(parser.strings)), "};", ""])
    bound.check_loops()
    if bound.blocks:
        lines.extend(bound.function())
    lines.extend(callbacks)
    if callbacks:
        lines.append("")
    if callbacks:
        try:
            lines.append(emit_dispatch("_eqml_dispatch", dispatch))
        except QmlScriptError as error:
            raise QmlError(str(error)) from None
        handler = "_eqml_dispatch"
        lines.append("")
    else:
        handler = "NULL"
    lines.extend(["static const struct eqml_program program = {",
                  "    .nodes = nodes, .node_count = sizeof(nodes) / sizeof(nodes[0]),",
                  f"    .string_count = {slot_count}, .handler = {handler}" + (
                      "," if tracks or ints or bound.blocks else ""),
                  *([f"    .ints = ints, .int_count = {len(ints)},"] if ints else []),
                  *(["    .texts = texts,"] if any(parser.strings.values()) else []),
                  *(["    .update = _eqml_update,"] if bound.blocks else []),
                  *(["    .tracks = tracks, .track_count = sizeof(tracks) / sizeof(tracks[0]),"]
                    if tracks else []),
                  # Then an animation of a hidden object also has a visible effect.
                  *(["    .reads_places = 1,"] if tracks and (
                      any("eqml_ui_coordinate(" in line for line in lines) or
                      any(target != parents[index] for index, target in bottom_dependencies.items())) else []),
                  "};", "",
                  f"const struct eqml_scene eqml_{name} = {{",
                  f"    .width = {root.fields['width']}, .height = {root.fields['height']}, "
                  ".background = 0xffff,",
                  "    .items = NULL, .item_count = 0, .properties = NULL, .property_count = 0,",
                  "    .program = &program", "};", ""])
    return "\n".join(lines)


def _sizes(nodes, parents, index):
    """The size of the parent, if it is constant."""
    parent = nodes[parents[index]] if parents[index] >= 0 else None
    if parent is not None and parent.kind in (*POSITIONERS, "Text"):
        return {}
    sizes = {key: parent.fields.get(key, 0) if parent else 0 for key in ("width", "height")}
    return {f"parent.{key}": value for key, value in sizes.items() if isinstance(value, int)}


def _own_sizes(fields):
    return {key: {"type": "int", "code": str(fields.get(key, 0))} for key in ("width", "height")
            if isinstance(fields.get(key, 0), int)}


def _rgb565(text, token):
    text = BASIC_COLORS.get(text.lower(), text)
    if not re.fullmatch(r"#[a-fA-F0-9]{6}", text):
        raise token.error("expected an opaque #RRGGBB or basic SVG color")
    r, g, b = bytes.fromhex(text[1:])
    return (r >> 3) << 11 | (g >> 2) << 5 | (b >> 3)


def _row_steps(expander, ids, text_slot):
    """The constants for the rows of a Repeater: how many, and from one to the next."""
    for name, items in expander.rows.items():
        yield f"count_{name}", len(items)
        inner = [ident[len(name):] for ident in ids if ident.startswith(name + "_") and ident not in expander.hidden]
        step = ids[items[1]] - ids[items[0]] if len(items) > 1 else 0
        slot_step = 0
        for index in range(1, len(items)):
            for own in inner:
                first, other = ids[name + own], ids.get(f"{name}_{index}{own}")
                if other is None or other - first != index * step:
                    raise QmlError(f"the rows of {name} are not equal")
                if first in text_slot:
                    distance = text_slot[other] - text_slot[first]
                    if distance % index or (slot_step not in (0, distance // index)):
                        raise QmlError(f"the texts in the rows of {name} are not equal")
                    slot_step = distance // index
        yield f"step_{name}", step
        if slot_step:
            yield f"text_step_{name}", slot_step


def compile_scene(source, name="app", *, assets=None, context="Main", fonts=None, messages=(), folder=None):
    """Return a complete C99 translation unit; raise QmlError for unsupported input.

    The context is that of qsTr(): Qt uses the name of the file without its suffix.
    The messages are the translations, which give letters to the fonts. The folder
    has the files of the components.
    """
    return _add_context(_compile_scene(source, name, assets, None, fonts, messages, context, folder), context)


def _add_context(result, context):
    if "_eqml_context" not in result:
        return result
    head, end, rest = result.partition("#endif\n")
    return f"{head}{end}\nstatic const char _eqml_context[] = {c_string(context)};\n{rest}"


def compile_scene_with_header(source, name="app", *, assets=None, context="Main", fonts=None, messages=(),
                              folder=None):
    """Return the C translation unit and its C application bindings header."""
    bindings = []
    result = _add_context(_compile_scene(source, name, assets, bindings, fonts, messages, context, folder), context)
    guard = f"EMBERBSD_QML_SCENE_{name}_H"
    header = ["/* Generated by EmberBSD qml-compile. */", f"#ifndef {guard}", f"#define {guard}",
              "", '#include "eqml.h"', "", "#ifdef __cplusplus", 'extern "C" {', "#endif",
              f"extern const struct eqml_scene eqml_{name};", "#ifdef __cplusplus", "}", "#endif", ""]
    if bindings:
        header.append("enum {")
        header.extend(f"    eqml_{name}_{symbol} = {value}," for symbol, value in bindings)
        header.extend(["};", ""])
    header.extend([f"#endif /* {guard} */", ""])
    return result, "\n".join(header)


def _compile_scene(source, name, assets, bindings, fonts, messages, context, folder=None):
    if not re.fullmatch(r"[a-z][A-Za-z0-9_]*", name):
        raise QmlError("scene name must begin with a lowercase ASCII letter and contain only identifier characters")
    expander = None
    stream = list(tokens(source))
    if needs_expansion(stream, folder and Path(folder)):
        expander = Expander(tokens, folder and Path(folder), context, ITEM_PROPERTIES | RECTANGLE_PROPERTIES)
        parser = Parser(*expander.main(source))
    else:
        parser = Parser(source, stream)
    root, properties = parser.scene()
    for item in _walk(root):
        if item.kind != "Image":
            continue
        fields = item.fields
        if assets is None or "source" not in fields:
            raise QmlError("Image requires a local PNG source and an explicit asset loader")
        token, source_name = fields["source"]
        if any(key.startswith("anchors.") for key in fields):
            raise token.error("Image supports explicit x/y coordinates only")
        try:
            symbol, width, height = assets.load(source_name)
        except (OSError, ValueError) as error:
            raise token.error(str(error)) from None
        if fields.get("width", width) != width or fields.get("height", height) != height:
            raise token.error("Image width and height must match the PNG dimensions")
        fields.update(bitmap=symbol, width=width, height=height)
    bitmap_lines = assets.lines if assets else []
    styles = TextStyles(parser.font_loaders, fonts, messages, context)
    if interactive(root):
        return interactive_scene(root, properties, name, bitmap_lines, bindings, parser, styles, expander)
    if parser.strings or parser.colors:
        raise QmlError("string and color properties require an interactive scene")
    unused_bools = parser.static_bools.keys() - parser.static_bool_uses
    if unused_bools:
        raise QmlError("root boolean properties must select a supported static Row layout direction")
    for item in _walk(root):
        if item is not root and item.kind == "Item" and any(
                key.startswith("anchors.") for key in item.fields):
            raise QmlError("static nested Item supports only explicit geometry")
        if item.behaviors:
            raise QmlError("Behavior requires an interactive scene")
        if item.handlers:
            key, handler = next(iter(item.handlers.items()))
            raise handler.token.error(f"unsupported {item.kind} field {key}")
        if "visible" in item.fields:
            raise item.fields["visible"].token.error("visible requires an interactive scene")
        if "opacity" in item.fields:
            raise item.fields["opacity"].token.error(f"unsupported {item.kind} field opacity")
    _resolve_static_items(root)
    for item in _walk(root):
        if item.kind == "Text":
            styles.apply(item, False)
    fields = root.fields
    items = paint_items(root, {key: i for i, key in enumerate(properties)})
    lines = ['/* Generated by EmberBSD qml-compile. */', '#include "eqml.h"',
             '#if EQML_SCENE_ABI != 11', '#error "Expected EmberBSD QML scene ABI 11"', '#endif', '']
    lines.extend(bitmap_lines)
    if fonts:
        lines.extend(fonts.lines())
    if properties:
        lines.append("static const struct eqml_int properties[] = {")
        lines.extend(f'    {{ .name = {c_string(key)}, .initial = {value} }},' for key, value in properties.items())
        lines.extend(["};", ""])
    if items:
        lines.append("static const struct eqml_item items[] = {")
        lines.extend(items)
        lines.extend(["};", ""])
    lines.extend([f"const struct eqml_scene eqml_{name} = {{",
                  f'    .width = {fields["width"]}, .height = {fields["height"]}, '
                  f'.background = 0x{fields.get("color", 0xffff):04x},',
                  f'    .items = {"items" if items else "NULL"}, .item_count = {len(items)},',
                  f'    .properties = {"properties" if properties else "NULL"}, .property_count = {len(properties)},',
                  '    .program = NULL',
                  "};", ""])
    return "\n".join(lines)


def _walk(root):
    yield root
    for child in root.children:
        yield from _walk(child)


def _resolve_static_items(root):
    for item in _walk(root):
        for key in ("x", "y"):
            value = item.fields.get(key)
            if isinstance(value, RawValue):
                try:
                    tree = ScriptParser(value.source).expression_source()
                    expression = compile_expression(value.source)
                    if expression.type != "int" or expression.prelude:
                        raise ValueError("expected a constant integer")
                    coordinate = _constant_expression(tree)
                    if not -32768 <= coordinate <= 32767:
                        raise ValueError("coordinate is outside -32768..32767")
                    item.fields[key] = coordinate
                except (QmlScriptError, SyntaxError, ValueError) as error:
                    raise value.token.error(str(error)) from None
        text = item.fields.get("text")
        if isinstance(text, RawValue):
            try:
                tree = ScriptParser(text.source).expression_source()
                expression = compile_expression(text.source)
                if expression.type != "string" or expression.prelude:
                    raise ValueError("expected constant text")
                literal = _constant_string(tree)
                if literal is None:
                    raise ValueError("expected constant text")
                _find_translation(item.fields)
                item.fields["text"] = (literal, None, "")
            except (QmlScriptError, SyntaxError, ValueError) as error:
                raise text.token.error(str(error)) from None
