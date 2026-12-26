# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Replace the components of a scene with the objects of their files.

The target has a fixed list of nodes, so that each instance of a component, each
row of a Repeater and each delegate of a ListView becomes objects of its own
here. A property of an instance does not exist on the target: its value goes to
all places that use it.
"""
from dataclasses import dataclass, field, replace
import re

from emberbsd_sdk.qml_script import Parser as ScriptParser, QmlScriptError, c_string, fold

KINDS = {"Text", "Rectangle", "Item", "Grid", "Row", "Column", "MouseArea", "Image", "Flickable"}
BUILTIN = KINDS | {"FontLoader", "Behavior", "NumberAnimation", "SequentialAnimation", "PauseAnimation", "Repeater",
                   "ListView"}
# In the value of a property these names are about the instance.
OWN = {"x", "y", "width", "height", "pressed", "containsPress"}
NAME = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
TYPES = {"int", "bool", "string", "color", "real", "var"}
MAX_ROWS, MAX_TOKENS = 256, 400_000
# What a ListView has from its Flickable. The rest is for its rows.
VIEW_FIELDS = ("id", "x", "y", "z", "width", "height", "clip", "visible", "boundsBehavior", "flickableDirection")


@dataclass
class Node:
    """An object as it is in the file."""
    kind: object
    members: list
    end: object


@dataclass
class Member:
    """form: bind, group, object, on, property or signal."""
    form: str
    key: str
    token: object
    value: object = None
    extra: object = None


@dataclass
class Scope:
    """The names that a place in a file can use."""
    context: object
    outer: object = None
    ids: dict = field(default_factory=dict)
    values: dict = field(default_factory=dict)
    signals: dict = field(default_factory=dict)
    root: object = None
    instances: dict = field(default_factory=dict)


class Reader:
    """Read a file into nodes, without a check of the fields."""

    def __init__(self, stream):
        self.stream, self.index = stream, 0

    @property
    def current(self):
        return self.stream[self.index]

    def take(self, expected=None):
        token = self.current
        if not token.text or (expected is not None and token.text != expected):
            raise token.error(f"expected {expected or 'a value'}, got {token.text or 'end of input'}")
        self.index += 1
        return token

    def name(self):
        token = self.take()
        if not NAME.fullmatch(token.text):
            raise token.error("expected an identifier")
        return token

    def file(self):
        while self.current.text == "import":
            token = self.take()
            if self.take().text != "QtQuick":
                raise token.error("only the import QtQuick is supported")
            if self.current.line == token.line and self.current.text not in ("", ";", "2.0"):
                raise self.current.error("only QtQuick 2.0 or an unversioned QtQuick import is supported")
            if self.current.text == "2.0":
                self.take()
            if self.current.text == ";":
                self.take()
        node = self.node(self.name())
        if self.current.text:
            raise self.current.error("unexpected content after the scene")
        return node

    def node(self, kind):
        self.take("{")
        members = []
        while self.current.text != "}":
            members.append(self.member())
            if self.current.text == ";":
                self.take()
            elif (members[-1].form not in ("object", "on") and self.current.text not in ("}", "") and
                    self.current.line == self.stream[self.index - 1].line):
                raise self.current.error("separate fields with a newline or semicolon")
        return Node(kind, members, self.take("}"))

    def member(self):
        token = self.name()
        following = self.current.text
        if token.text in ("readonly", "required", "default", "property") and following not in (":", "."):
            words = [token.text]
            while words[-1] != "property":
                words.append(self.name().text)
                if len(words) > 3:
                    raise token.error("expected a property")
            kind, name = self.name(), self.name()
            value = self.value() if self.current.text == ":" and self.take() else None
            return Member("property", name.text, name, value, (kind, set(words[:-1])))
        if token.text == "signal" and following not in (":", "."):
            name, parameters = self.name(), []
            if self.current.text == "(":
                self.take()
                while self.current.text != ")":
                    kind, parameter = self.name(), self.name()
                    parameters.append((kind.text, parameter.text))
                    if self.current.text != ")":
                        self.take(",")
                self.take()
            return Member("signal", name.text, name, None, parameters)
        key = token.text
        while self.current.text == ".":
            self.take()
            key += "." + self.name().text
        if self.current.text == "on" and "." not in key:
            self.take()
            prop = self.name().text
            return Member("on", prop, token, self.node(token))
        if self.current.text == "{":
            node = self.node(token)
            return Member("object" if key[0].isupper() else "group", key, token, node)
        self.take(":")
        if NAME.fullmatch(self.current.text) and self.current.text[0].isupper() and \
                self.stream[self.index + 1].text == "{":
            return Member("bind", key, token, self.node(self.name()))
        return Member("bind", key, token, self.value())

    def value(self):
        """Take the tokens of an expression or of a handler."""
        result, depth = [], 0
        while self.current.text:
            token = self.current
            if depth == 0:
                if token.text in (";", "}"):
                    break
                if result and token.line != result[-1].line and not continues(result[-1], token):
                    break
            if token.text in ("{", "(", "["):
                depth += 1
            elif token.text in ("}", ")", "]"):
                depth -= 1
            result.append(self.take())
        if not result:
            raise self.current.error("expected a property value")
        return result


def continues(before, token):
    """Report if an expression goes on in the next line, as in JavaScript."""
    return before.text in ("+", "-", "*", "/", "%", "?", ":", "&", "|", "=", "<", ">", ",", ".") or \
        token.text in ("+", "*", "/", "%", "?", ":", "&", "|", "=", "<", ">", ",", ".")


def source_of(tokens):
    """The text of tokens. Those that touch in the file do it here, too."""
    text, before = "", None
    for token in tokens:
        if before is not None and not (before.place == token.place and before.end == token.offset) and \
                "." not in (before.text, token.text):
            text += " "
        text += token.text
        before = token
    return text


def strip_group(tokens):
    """Remove brackets around a full expression."""
    while len(tokens) > 2 and tokens[0].text == "(":
        depth = 0
        for index, token in enumerate(tokens):
            depth += (token.text == "(") - (token.text == ")")
            if depth == 0:
                break
        if index != len(tokens) - 1 or (tokens[-1].text != ")"):
            break
        tokens = tokens[1:-1]
    return tokens


def split_commas(tokens):
    parts, depth = [[]], 0
    for token in tokens:
        depth += (token.text in ("(", "[", "{")) - (token.text in (")", "]", "}"))
        if token.text == "," and depth == 0:
            parts.append([])
        else:
            parts[-1].append(token)
    return parts if parts != [[]] else []


def closing(tokens, start):
    depth = 0
    for index in range(start, len(tokens)):
        depth += (tokens[index].text in ("(", "[", "{")) - (tokens[index].text in (")", "]", "}"))
        if depth == 0:
            return index
    raise tokens[start].error("expected a closing bracket")


class Expander:
    def __init__(self, tokenize, folder, context, taken):
        self.tokenize, self.folder, self.context = tokenize, folder, context
        self.taken = taken	# properties that each item of Qt has
        self.files, self.made, self.used, self.texts = {}, 0, 0, 0
        self.hidden = set()	# ids that the program does not see
        self.rows = {}		# id of a Repeater: the id of its delegate for each row

    # Files

    def component(self, token):
        """The node of a component file."""
        name = token.text
        if name not in self.files:
            path = None if self.folder is None else self.folder / f"{name}.qml"
            if path is None or not re.fullmatch(r"[A-Z][A-Za-z0-9_]*", name) or not path.is_file():
                raise token.error(f"unknown type {name}")
            source = path.read_text(encoding="utf-8")
            self.files[name] = Reader([replace(item, place=name) for item in self.tokenize(source)]).file()
        return self.files[name]

    def main(self, source):
        root = Reader(list(self.tokenize(source))).file()
        return self.emit(self.root(root))

    # Values

    def fresh(self, base):
        self.made += 1
        name = f"{base[0].lower()}{base[1:]}_{self.made}"
        self.hidden.add(name)
        return name

    def like(self, text, token):
        """Make tokens at the place of another one."""
        # The offsets show which of them touch, but none touches the other tokens.
        self.texts += 10 ** 6
        return [replace(item, line=token.line, column=token.column, place=token.place,
                        offset=self.texts + item.offset, end=self.texts + item.end)
                for item in self.tokenize(text)][:-1]

    def resolve(self, tokens, scope, handler=False, local=()):
        """Put the values of the properties into an expression, and give the ids
        their final names. The local names of a handler hide the others."""
        local = dict(local) if isinstance(local, dict) else {name: name for name in local}
        for word, after in zip(tokens, tokens[1:]):
            if handler and word.text in ("let", "const"):
                # A handler can go into another one, which has names of its own.
                self.made += 1
                local[after.text] = f"{after.text}_{self.made}"
        result, index, depth = [], 0, []
        while index < len(tokens):
            token = tokens[index]
            before = tokens[index - 1].text if index else ""
            after = tokens[index + 1].text if index + 1 < len(tokens) else ""
            # A key of an object literal is not a name.
            key = after == ":" and before in ("{", ",") and depth and depth[-1] == "{"
            if token.text in ("{", "(", "["):
                depth.append(token.text)
            elif token.text in ("}", ")", "]") and depth:
                depth.pop()
            if before != "." and not key and token.text in local:
                result.append(replace(token, text=local[token.text]))
                index += 1
                continue
            if before == "." or key or not NAME.fullmatch(token.text):
                result.append(token)
                index += 1
                continue
            if token.text == "qsTr" and after == "(" and scope.context is not None:
                result += self.like(f"qsTranslate({c_string(scope.context)},".replace(r"\?", "?"), token)
                index += 2
                depth.append("(")
                continue
            member = tokens[index + 2].text if after == "." and index + 2 < len(tokens) else None
            new, size = self.name(token, member, scope, tokens, index, handler, local)
            result += new
            index += size
        self.used += len(result)
        if self.used > MAX_TOKENS:
            raise tokens[0].error("the scene is too large")
        return result

    def name(self, token, member, scope, tokens, index, handler, local):
        """Resolve a name with its member. Return tokens and the used size."""
        at = scope
        while at is not None:
            inside = at.instances.get(token.text) if member else None
            if inside is None and member and token.text == at.root and at.values is not None:
                inside = at
            if inside is not None:
                if member in inside.values:
                    return self.group(inside.values[member], token), 3
                if member in inside.signals:
                    if inside is not at:
                        raise token.error(f"only the component can emit its signal {member}")
                    return self.call(tokens, index + 3, inside.signals[member], scope, token, handler, local)
            if token.text in at.ids:
                return [replace(token, text=at.ids[token.text])], 1
            if token.text in at.values:
                return self.group(at.values[token.text], token), 1
            if token.text in at.signals and not member:
                return self.call(tokens, index + 1, at.signals[token.text], scope, token, handler, local)
            at = at.outer
        return [token], 1

    def group(self, value, token):
        """A value in place of a name, in brackets if it is an expression."""
        if value is None:
            raise token.error(f"the property {token.text} has no value")
        value = [replace(value[0], offset=-1), *value[1:]]
        simple = all(NAME.fullmatch(item.text) or item.text == "." for item in value) or len(value) == 1
        if len(value) > 1 and value[0].text in ("qsTr", "qsTranslate", "qsTrId") and closing(value, 1) == len(value) - 1:
            simple = True
        if simple:
            return value
        return self.like("(", token) + value + self.like(")", token)

    def call(self, tokens, start, signal, scope, token, handler, local):
        """A call of a signal of the component: put the handler of the instance here."""
        parameters, body = signal
        if not handler or start >= len(tokens) or tokens[start].text != "(":
            raise token.error("call a signal in a handler")
        end = closing(tokens, start)
        arguments = [self.resolve(part, scope, local=local) for part in split_commas(tokens[start + 1:end])]
        if len(arguments) != len(parameters):
            raise token.error(f"the signal {token.text} has {len(parameters)} parameters")
        size = end + 1 - start + (3 if tokens[start - 2].text == "." else 1)
        if body is None:
            return self.like("{}", token), size
        names, body = body
        # Each argument is computed one time, before the handler.
        self.made += 1
        final = {name: f"{name}_{self.made}" for name in names}
        result = self.like("{", token)
        for name, argument in zip(names, arguments):
            if any(item.text == name for item in body):
                result += self.like(f"const {final[name]} =", token) + argument + self.like(";", token)
        for position, item in enumerate(body):
            here = item.text in final and (position == 0 or body[position - 1].text != ".")
            result.append(replace(item, text=final[item.text]) if here else item)
        return result + self.like("}", token), size

    @staticmethod
    def arrow(tokens):
        """Split a handler into the names of its parameters and its body."""
        text = [token.text for token in tokens]
        if text[:1] == ["function"]:
            end = closing(tokens, 1)
            return [name for name in text[2:end] if name != ","], tokens[end + 1:]
        if text[:1] == ["("]:
            end = closing(tokens, 0)
            if text[end + 1:end + 3] == ["=", ">"]:
                return [name for name in text[1:end] if name != ","], tokens[end + 3:]
        return [], tokens

    def folded(self, tokens):
        """Compute the constant parts of an expression."""
        tokens = strip_group(tokens)
        if len(tokens) == 1 or tokens[0].text in ("{", "["):
            return tokens
        try:
            text = fold(ScriptParser(source_of(tokens)).expression_source())
        except QmlScriptError:
            return tokens
        return self.like(text, tokens[0])

    # Objects

    def root(self, node):
        """The root of the scene keeps its properties, but not the constant ones."""
        scope = Scope(None)
        ids = [member for member in node.members if member.form == "bind" and member.key == "id"]
        if ids:
            scope.root = ids[0].value[0].text
        members = []
        for member in node.members:
            if member.form == "property" and "readonly" in member.extra[1]:
                if member.value is None or member.extra[0].text not in TYPES:
                    raise member.token.error("a readonly property needs a type and a value")
                scope.values[member.key] = self.folded(self.resolve(member.value, scope))
            else:
                members.append(member)
        self.collect(members, scope, lambda name: name)
        return Node(node.kind, self.members(members, scope), node.end)

    def collect(self, members, scope, rename):
        """Find the ids of the objects in a file, and what the instances have."""
        for member in members:
            if member.form == "bind" and member.key == "id":
                token = member.value[0]
                if token.text in scope.ids:
                    raise token.error(f"duplicate object id {token.text}")
                scope.ids[token.text] = rename(token.text)
        for member in members:
            # The ids in a delegate are only for the delegate.
            if member.form == "object" and member.value.kind.text not in ("Repeater", "ListView"):
                self.collect(member.value.members, scope, rename)
            elif member.form == "object":
                self.collect([item for item in member.value.members if item.key == "id"], scope, rename)

    def members(self, members, scope):
        result = []
        for member in members:
            if member.form == "object":
                for node in self.object(member.value, scope):
                    result.append(Member("object", node.kind.text, node.kind, node))
            elif member.form in ("group", "on"):
                node = member.value
                result.append(replace(member, value=Node(node.kind, self.members(node.members, scope), node.end)))
            elif member.form == "bind":
                result.append(self.bind(member, scope))
            else:
                result.append(member)
        return result

    def bind(self, member, scope):
        if isinstance(member.value, Node):
            raise member.token.error(f"unsupported object for {member.key}")
        if member.key == "id":
            return replace(member, value=[replace(member.value[0], text=scope.ids[member.value[0].text])])
        # signals can have a name such as onClicked only with "on" and a capital.
        if re.match(r"on[A-Z]", member.key):
            names, body = self.arrow(member.value)
            value = self.resolve(body, scope, True, names)
            if names:
                value = self.like(f"({', '.join(names)}) =>", member.value[0]) + value
            return replace(member, value=value)
        return replace(member, value=self.folded(self.resolve(member.value, scope)))

    def object(self, node, scope, name=None):
        """Return the built-in objects for an object of a file. Its id can get a name."""
        kind = node.kind.text
        if kind == "Repeater":
            return self.repeater(node, scope)
        if kind == "ListView":
            return [self.view(node, scope)]
        if kind in BUILTIN:
            result = Node(node.kind, self.members(node.members, scope), node.end)
            if name and not any(member.key == "id" for member in result.members):
                result.members.insert(0, self.id_member(name, node.kind))
            return [result]
        return [self.instance(node, scope, name)]

    def id_member(self, name, token):
        return Member("bind", "id", token, [replace(token, text=name)])

    def own(self, tokens, name):
        """A value of a property goes to other objects, but it is about this one."""
        result = []
        for index, token in enumerate(tokens):
            if index == 0 or tokens[index - 1].text != ".":
                if token.text == "parent":
                    raise token.error("a property of a component cannot use parent: use the id of the object")
                if token.text in OWN:
                    result += self.like(f"{name}.", token)
            result.append(token)
        return result

    def with_parameters(self, member, kind):
        """Name the parameters of a handler for a signal of a base component, which
        only that component declares."""
        seen = set()
        while kind.text not in BUILTIN and member.form == "bind" and not isinstance(member.value, Node):
            if kind.text in seen:
                raise kind.error("the components have no end")
            seen.add(kind.text)
            body = self.component(kind)
            for item in body.members:
                if item.form == "signal" and member.key == f"on{item.key[0].upper()}{item.key[1:]}":
                    names, handler = self.arrow(member.value)
                    names = names or [name for _, name in item.extra]
                    if not names:
                        return member
                    return replace(member, value=self.like(f"({', '.join(names)}) =>", member.value[0]) + handler)
            kind = body.kind
        return member

    def instance(self, node, scope, name):
        """An object of a component file, with the fields of its instance."""
        body = self.component(node.kind)
        depth, at = 0, scope
        while at is not None:
            depth, at = depth + 1, at.outer
        if depth > 32:
            raise node.kind.error("the components have no end")
        ids = [member.value[0] for member in node.members if member.form == "bind" and member.key == "id"]
        if ids:
            name = scope.ids[ids[0].text]
        name = name or self.fresh(node.kind.text)
        inner = Scope(node.kind.text, scope)
        inner.root = next((member.value[0].text for member in body.members
                           if member.form == "bind" and member.key == "id"), None)

        def rename(own):
            new = name if own == inner.root else f"{name}_{own}"
            if name in self.hidden:
                self.hidden.add(new)
            return new

        own, properties, defaults, place = [], {}, {}, None
        for member in body.members:
            if member.form == "property":
                kind, words = member.extra
                if kind.text == "alias" and "default" in words and member.value is not None:
                    # The objects in an instance go into this object.
                    place = [token.text for token in member.value]
                    if place[1:] != [".", "data"]:
                        raise member.token.error("a default property is an alias of the data of an object")
                    continue
                if kind.text not in TYPES:
                    raise kind.error(f"unsupported property type {kind.text}")
                if member.key in self.taken:
                    raise member.token.error(f"an item of Qt has a property {member.key}")
                properties[member.key] = member, words
            elif member.form == "signal":
                inner.signals[member.key] = member.extra, None
            else:
                own.append(self.with_parameters(member, body.kind))
        self.collect(own, inner, rename)
        given, handlers = [], {f"on{key[0].upper()}{key[1:]}": key for key in inner.signals}
        members = []
        for member in node.members:
            if member.form == "bind" and member.key in handlers and not isinstance(member.value, Node):
                key = handlers[member.key]
                parameters = inner.signals[key][0]
                names, handler = self.arrow(member.value)
                names = names or [own_name for _, own_name in parameters]
                if len(names) > len(parameters):
                    raise member.token.error("the handler has more parameters than the signal")
                inner.signals[key] = parameters, (names, self.resolve(handler, scope, True, names))
            elif member.key != "id":
                members.append(self.with_parameters(member, body.kind))
        for member in self.members(members, scope):
            if member.form == "bind" and member.key in properties:
                if "readonly" in properties[member.key][1]:
                    raise member.token.error(f"the property {member.key} is readonly")
                inner.values[member.key] = self.own(member.value, name)
            elif member.form in ("property", "signal"):
                raise member.token.error("declare properties and signals in the file of the component")
            else:
                given.append(member)
        for key, (member, words) in properties.items():
            if key in inner.values:
                continue
            if "required" in words:
                raise node.kind.error(f"{node.kind.text} requires the property {key}")
            if member.value is not None:
                defaults[key] = member
            else:
                empty = {"string": '""', "color": '"#000000"', "bool": "false", "var": "[]"}.get(member.extra[0].text, "0")
                inner.values[key] = self.like(empty, member.token)
        # A default can use the other properties, in any order.
        waiting = dict(defaults)

        def define(key):
            member = waiting.pop(key)
            for token in member.value:
                if token.text in waiting:
                    define(token.text)
            inner.values[key] = self.own(self.folded(self.resolve(member.value, inner)), name)
        while waiting:
            define(next(iter(waiting)))
        if ids:
            scope.instances[ids[0].text] = inner
        taken = {member.key for member in given if member.form == "bind"}
        merged = [self.id_member(name, node.kind)]
        for member in self.members([member for member in own if member.key != "id"], inner):
            if member.form == "bind" and member.key in taken:
                if member.key.startswith("on"):
                    raise member.token.error(f"the component and its instance have {member.key}")
                continue
            merged.append(member)
        if place is not None:
            objects = [member for member in given if member.form == "object"]
            given = [member for member in given if member.form != "object"]
            self.put_into(merged, inner.ids.get(place[0]), objects, node.kind)
        merged += given
        if body.kind.text in BUILTIN - {"Repeater", "ListView"}:
            return Node(body.kind, merged, body.end)
        # The root of a component can be another component.
        nested = [Member(member.form, member.key, member.token, member.value, member.extra) for member in merged]
        middle = Scope(None, scope)
        self.collect(nested, middle, lambda own: own)
        return self.instance(Node(body.kind, nested, body.end), middle, name)

    def put_into(self, members, name, objects, token):
        """Add objects to the one with this id."""
        for member in members:
            if member.form != "object":
                continue
            inner = member.value.members
            if any(item.key == "id" and item.form == "bind" and item.value[0].text == name for item in inner):
                inner.extend(objects)
                return True
            if self.put_into(inner, name, objects, None):
                return True
        if token is not None:
            raise token.error("the component has no object for its default property")
        return False

    def constant(self, tokens, message):
        if len(tokens) != 1 or not re.fullmatch(r"[0-9]+", tokens[0].text):
            raise tokens[0].error(message)
        return int(tokens[0].text)

    def changing(self, model):
        """Split Math.min(count, 24) into the count and the constant."""
        if [token.text for token in model[:4]] == ["Math", ".", "min", "("] and closing(model, 3) == len(model) - 1:
            parts = [self.folded(part) for part in split_commas(model[4:-1])]
            fixed = [part for part in parts if len(part) == 1 and re.fullmatch("[0-9]+", part[0].text)]
            if len(parts) == 2 and len(fixed) == 1:
                return next(part for part in parts if part is not fixed[0]), fixed[0]
        return None, model

    def repeater(self, node, scope, name=None):
        """One copy of the delegate for each row, with index and modelData."""
        fields, delegate, ident = {}, None, name
        for member in node.members:
            if member.form == "object" or (member.key == "delegate" and isinstance(member.value, Node)):
                if delegate is not None:
                    raise member.token.error("a Repeater has one delegate")
                delegate = member.value
            elif member.form == "bind" and member.key in ("id", "model") and not isinstance(member.value, Node):
                fields[member.key] = member.value
            else:
                raise member.token.error("a Repeater has only id, model and a delegate")
        if delegate is None or "model" not in fields:
            raise node.kind.error("a Repeater needs a model and a delegate")
        model = strip_group(self.resolve(fields["model"], scope))
        # As many rows as the model can have, of which some are hidden.
        count, model = self.changing(model)
        if model[0].text == "[":
            data = [self.folded(part) for part in split_commas(model[1:closing(model, 0)])]
        else:
            data = [None] * self.constant(self.folded(model), "a model is a constant number, a list, or Math.min() with a constant")
        if len(data) > MAX_ROWS:
            raise model[0].error(f"a model has at most {MAX_ROWS} rows")
        if "id" in fields:
            ident = scope.ids[fields["id"][0].text]
        shown = ident is not None and ident not in self.hidden
        base = ident or self.fresh("Repeater")
        result, names = [], []
        for index, value in enumerate(data):
            row = Scope(scope.context, scope)
            row.values["index"] = self.like(str(index), node.kind)
            if value is not None:
                row.values["modelData"] = value
            prefix = base if index == 0 else f"{base}_{index}"
            if index or not shown:
                self.hidden.add(prefix)

            def rename(own, prefix=prefix):
                new = f"{prefix}_{own}"
                if prefix in self.hidden:
                    self.hidden.add(new)
                return new
            self.collect(delegate.members, row, rename)
            root = f"{prefix}_item"
            if prefix in self.hidden:
                self.hidden.add(root)
            nodes = self.object(delegate, row, root)
            if len(nodes) != 1:
                raise delegate.kind.error("the delegate of a Repeater is one object")
            if count:
                shows = next((member for member in nodes[0].members if member.key == "visible"), None)
                condition = self.like(f"{index} <", node.kind) + self.like("(", node.kind) + count + \
                    self.like(")", node.kind)
                if shows is None:
                    nodes[0].members.append(Member("bind", "visible", node.kind, condition))
                else:
                    shows.value = condition + self.like("&& (", node.kind) + shows.value + self.like(")", node.kind)
            names.append(next(member.value[0].text for member in nodes[0].members if member.key == "id"))
            result += nodes
        if shown and names:
            self.rows[base] = names
        return result

    def view(self, node, scope):
        """A ListView is a Flickable with a Column of rows."""
        token = node.kind
        view = [member for member in node.members if member.key in VIEW_FIELDS and member.form == "bind"]
        rows = [member for member in node.members if member.form == "object" or member.key in ("model", "delegate")]
        spacing = [member for member in node.members if member.key == "spacing"]
        for member in node.members:
            if member not in view + rows + spacing:
                raise member.token.error(f"unsupported ListView field {member.key}")
        name = next((scope.ids[member.value[0].text] for member in view if member.key == "id"), None)
        shown = name is not None and name not in self.hidden
        name = name or self.fresh("ListView")
        column = f"{name}_column"
        self.hidden.add(column)
        repeater = Node(replace(token, text="Repeater"), rows, node.end)
        children = [Member("object", item.kind.text, item.kind, item)
                    for item in self.repeater(repeater, scope, name if shown else None)]
        body = [self.id_member(column, token), *self.members(spacing, scope), *children]
        result = [member for member in self.members(view, scope) if member.key != "id"]
        return Node(replace(token, text="Flickable"), [
            self.id_member(name, token), *result,
            Member("bind", "contentHeight", token, self.like(f"{column}.height", token)),
            Member("object", "Column", token, Node(replace(token, text="Column"), body, node.end))], node.end)

    # The result

    def emit(self, node):
        """Return the text and the tokens of the scene. A token has its place in
        the original file for the messages."""
        out, size, line = [], 0, 0
        parts = []

        def put(tokens):
            nonlocal size
            before = None
            for token in tokens:
                touch = before is not None and before.place == token.place and before.end == token.offset
                if not touch and (before is None or "." not in (before.text, token.text)):
                    parts.append(" ")
                    size += 1
                place = token.place if isinstance(token.place, tuple) else (token.place, token.line, token.column)
                out.append(replace(token, line=line, column=1, offset=size, end=size + len(token.text), place=place))
                parts.append(token.text)
                size += len(token.text)
                before = token

        def text(words, token):
            put(self.like(words, token))

        def write(node):
            nonlocal line
            put([node.kind])
            text("{", node.kind)
            for member in node.members:
                line += 1
                if member.form == "object":
                    write(member.value)
                elif member.form == "group":
                    write(Node(replace(member.token, text=member.key), member.value.members, member.value.end))
                elif member.form == "on":
                    put([member.token])
                    text(f"on {member.key}", member.token)
                    text("{", member.token)
                    for item in member.value.members:
                        line += 1
                        if item.form in ("object", "group"):
                            write(item.value)
                        else:
                            text(f"{item.key}:", item.token)
                            put(item.value)
                        text(";", item.token)
                    text("}", member.value.end)
                elif member.form == "property":
                    text(f"property {member.extra[0].text} {member.key}", member.token)
                    if member.value:
                        text(":", member.token)
                        put(member.value)
                elif member.form == "signal":
                    listed = ", ".join(f"{kind} {name}" for kind, name in member.extra)
                    text(f"signal {member.key}({listed})", member.token)
                else:
                    text(f"{member.key}:", member.token)
                    put(member.value)
                text(";", member.token)
            line += 1
            text("}", node.end)

        text("import QtQuick;", node.kind)
        line += 1
        write(node)
        out.append(replace(node.end, text="", line=line, offset=size, end=size))
        return "".join(parts), out


def needs_expansion(tokens, folder):
    """Report if a source uses something that only this module knows."""
    texts = [token.text for token in tokens]
    for before, name, after in zip([""] + texts, texts, texts[1:]):
        if name == "readonly" or (after == "{" and name in ("Repeater", "ListView")):
            return True
        if (after == "{" and re.fullmatch(r"[A-Z][A-Za-z0-9_]*", name) and name not in BUILTIN and
                folder is not None and before != "." and (folder / f"{name}.qml").is_file()):
            return True
    return False
