# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Parse and lower the bounded JavaScript subset used by embedded QML handlers.

This is a host compiler. No source text or interpreter is shipped to the target.
"""
from dataclasses import dataclass
import ast
import json
import math
import re


class QmlScriptError(ValueError):
    pass


SIGNALS = {
    "onEntered": "EQML_ENTERED", "onExited": "EQML_EXITED",
    "onPressed": "EQML_PRESSED", "onReleased": "EQML_RELEASED",
    "onClicked": "EQML_CLICKED", "onDoubleClicked": "EQML_DOUBLE_CLICKED",
    "onPressAndHold": "EQML_PRESS_AND_HOLD", "onTextChanged": "EQML_TEXT_CHANGED",
    "onPositionChanged": "EQML_POSITION_CHANGED", "onCanceled": "EQML_CANCELED",
}


def canonical_signal(name):
    if name not in SIGNALS:
        raise QmlScriptError(f"unsupported signal {name}")
    return name


def signal_enum(name):
    return SIGNALS[canonical_signal(name)]


TOKEN = re.compile(r"\s+|//[^\n]*|/\*[\s\S]*?\*/|(?:'(?:[^'\\\n]|\\.)*'|\"(?:[^\"\\\n]|\\.)*\")|"
                   r"(?:\+=|-=|===|!==|==|!=|<=|>=|&&|\|\||=>)|(?:0[xX][0-9a-fA-F]+|(?:[0-9]+\.[0-9]*|\.[0-9]+|[0-9]+))|"
                   r"[A-Za-z_$][A-Za-z0-9_$]*|[{}().,:;?+&|=!<>*/%-]")


def lex(source):
    result = []
    pos = 0
    while pos < len(source):
        match = TOKEN.match(source, pos)
        if match is None:
            raise QmlScriptError(f"unsupported expression near {source[pos:pos + 24]!r}")
        token = match.group()
        if not token.isspace() and not token.startswith("//") and not token.startswith("/*"):
            result.append(token)
        pos = match.end()
    result.append("<eof>")
    return result


@dataclass
class Expr:
    op: str
    value: object = None
    args: tuple = ()


@dataclass
class Stmt:
    op: str
    value: object = None
    args: tuple = ()


class Parser:
    def __init__(self, source):
        self.tokens = lex(source)
        self.i = 0

    @property
    def token(self):
        return self.tokens[self.i]

    def take(self, value=None):
        token = self.token
        if value is not None and token != value:
            raise QmlScriptError(f"expected {value}, got {token}")
        if token == "<eof>" and value is None:
            raise QmlScriptError("unexpected end of handler")
        self.i += 1
        return token

    def maybe(self, value):
        if self.token == value:
            self.i += 1
            return True
        return False

    def handler(self):
        # QML arrow handlers bind their single event argument to the canonical
        # local name `mouse`; a plain expression handler has no event argument.
        if self.token == "(":
            save = self.i
            self.take("(")
            arg = self.take()
            if self.maybe(")") and self.maybe("=>"):
                if not re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", arg):
                    raise QmlScriptError("handler argument must be an identifier")
                self.mouse_name = arg
            else:
                self.i = save
                self.mouse_name = None
        else:
            self.mouse_name = None
        if self.token == "{":
            result = self.block()
        else:
            result = self.statement()
            self.maybe(";")
        if self.token != "<eof>":
            raise QmlScriptError(f"unexpected token {self.token}")
        return result, self.mouse_name

    def block(self):
        self.take("{")
        statements = []
        while self.token != "}":
            if self.token == "<eof>":
                raise QmlScriptError("unterminated handler block")
            statements.append(self.statement())
            self.maybe(";")
        self.take("}")
        return Stmt("block", args=tuple(statements))

    def statement(self):
        if self.token == "{":
            return self.block()
        if self.token == "var":
            raise QmlScriptError("function-scoped var is outside the embedded profile")
        if self.token == "if":
            self.take("if")
            self.take("(")
            condition = self.expression()
            self.take(")")
            yes = self.statement()
            self.maybe(";")
            no = None
            if self.maybe("else"):
                no = self.statement()
            return Stmt("if", args=(condition, yes, no))
        if self.token in ("const", "let"):
            declaration = self.take()
            name = self.take()
            if not re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", name):
                raise QmlScriptError("expected a local variable name")
            self.take("=")
            return Stmt(declaration, name, (self.expression(),))
        expression = self.expression()
        if self.token in ("+=", "-="):
            operator = self.take()
            return Stmt("compound_assign", expression, (operator, self.expression()))
        if self.maybe("="):
            return Stmt("assign", expression, (self.expression(),))
        return Stmt("expr", args=(expression,))

    PRECEDENCE = {"||": 1, "&&": 2, "|": 3, "&": 4, "==": 5, "===": 5,
                  "!=": 5, "!==": 5, "<": 6, ">": 6, "<=": 6, ">=": 6, "+": 7, "-": 7,
                  "*": 8, "/": 8, "%": 8}

    def expression(self, minimum=0):
        token = self.take()
        if token in ("!", "+", "-"):
            left = Expr("unary", token, (self.expression(9),))
        elif token == "(":
            left = self.expression()
            self.take(")")
        elif token.startswith(("'", '"')):
            try:
                left = Expr("literal", ast.literal_eval(token))
            except (SyntaxError, ValueError):
                raise QmlScriptError("invalid string literal") from None
            if not isinstance(left.value, str) or not printable(left.value):
                raise QmlScriptError("strings must contain printable characters")
        elif token.lower().startswith("0x") or token.isdigit() or re.fullmatch(r"(?:[0-9]+\.[0-9]*|\.[0-9]+)", token):
            left = Expr("literal", float(token) if "." in token else int(token, 0))
        elif token in ("true", "false"):
            left = Expr("literal", token == "true")
        elif re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", token):
            left = Expr("name", token)
        else:
            raise QmlScriptError(f"unsupported expression token {token}")

        while True:
            if self.token == ".":
                self.take(".")
                field = self.take()
                if not re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", field):
                    raise QmlScriptError("expected a member name")
                left = Expr("member", field, (left,))
                continue
            if self.token == "(":
                self.take("(")
                args = []
                if self.token != ")":
                    while True:
                        args.append(self.expression())
                        if not self.maybe(","):
                            break
                self.take(")")
                left = Expr("call", None, (left, *args))
                continue
            if self.token == "?" and minimum <= 0:
                self.take("?")
                yes = self.expression()
                self.take(":")
                no = self.expression()
                left = Expr("conditional", None, (left, yes, no))
                continue
            precedence = self.PRECEDENCE.get(self.token, -1)
            if precedence < minimum:
                break
            operator = self.take()
            right = self.expression(precedence + 1)
            left = Expr("binary", operator, (left, right))
        return left

    def expression_source(self):
        value = self.expression()
        if self.token != "<eof>":
            raise QmlScriptError(f"unexpected token {self.token}")
        return value


RATIO = "(1 << 20)"	# the scale of visibleArea.heightRatio in a comparison


def constant(expr):
    """Return (value,) of a constant expression, or None."""
    if expr.op == "literal":
        return (expr.value,)
    if expr.op == "member":
        value = constant(expr.args[0]) if expr.value == "length" else None
        return (len(value[0]),) if value and type(value[0]) is str else None
    if expr.op == "call" and expr.args[0].op == "member" and expr.args[0].value in (
            "charAt", "charCodeAt", "toUpperCase", "toLowerCase"):
        value, name = constant(expr.args[0].args[0]), expr.args[0].value
        arguments = [constant(argument) for argument in expr.args[1:]]
        if value is None or type(value[0]) is not str or None in arguments:
            return None
        text = value[0]
        if name == "toUpperCase" and not arguments:
            return (text.upper(),)
        if name == "toLowerCase" and not arguments:
            return (text.lower(),)
        at = arguments[0][0] if len(arguments) == 1 else None
        if type(at) is not int or name.startswith("to"):
            return None
        if not 0 <= at < len(text):
            return ("",) if name == "charAt" else None
        return (text[at],) if name == "charAt" else (ord(text[at]),)
    if expr.op == "call":
        path = Emitter.member_path(expr.args[0])
        values = [constant(argument) for argument in expr.args[1:]]
        if None in values or not values or not path.startswith("Math."):
            return None
        numbers = [value for value, in values]
        if any(type(number) not in (int, float) for number in numbers):
            return None
        one = {"Math.round": lambda x: math.floor(x + 0.5), "Math.floor": math.floor, "Math.ceil": math.ceil,
               "Math.abs": abs}
        if path in one and len(numbers) == 1:
            return (one[path](numbers[0]),)
        if path in ("Math.min", "Math.max"):
            return ((min if path == "Math.min" else max)(numbers),)
        return None
    values = [constant(argument) for argument in expr.args]
    if None in values:
        return None
    values = [value for value, in values]
    if expr.op == "conditional":
        return (values[1] if values[0] else values[2],)
    if expr.op == "unary":
        if expr.value == "!":
            return (not values[0],)
        if type(values[0]) in (int, float):
            return (-values[0] if expr.value == "-" else values[0],)
        return None
    if expr.op != "binary":
        return None
    left, right = values
    operator = expr.value
    if operator == "&&":
        return (left and right,)
    if operator == "||":
        return (left or right,)
    strings = [type(value) is str for value in values]
    if any(strings) and operator == "+":
        left, right = (str(value).lower() if type(value) is bool else str(value) for value in values)
        return (left + right,)
    if any(strings) != all(strings) or any(type(value) is bool for value in values):
        return None
    if operator in ("==", "==="):
        return (left == right,)
    if operator in ("!=", "!=="):
        return (left != right,)
    if any(strings):
        return None
    if operator in ("&", "|") and any(type(value) is not int for value in values):
        return None
    if operator in ("/", "%") and right == 0:
        return None
    result = {"+": lambda: left + right, "-": lambda: left - right, "*": lambda: left * right,
              "/": lambda: left / right, "%": lambda: math.fmod(left, right), "<": lambda: left < right,
              "<=": lambda: left <= right, ">": lambda: left > right, ">=": lambda: left >= right,
              "&": lambda: left & right, "|": lambda: left | right}[operator]()
    # JavaScript has one type for numbers.
    if type(result) is float and result.is_integer() and abs(result) < 2 ** 31:
        result = int(result)
    return (result,)


def is_boolean(expr):
    """Report if an expression is a boolean for each value of its names."""
    if expr.op == "binary" and expr.value in ("&&", "||"):
        return all(map(is_boolean, expr.args))
    return (expr.op == "literal" and type(expr.value) is bool or expr.op == "unary" and expr.value == "!" or
            expr.op == "binary" and Parser.PRECEDENCE[expr.value] in (5, 6))


def fold(expr, minimum=0):
    """Return the source of an expression with its constant parts computed."""
    known = constant(expr)
    if known is not None:
        value = known[0]
        if type(value) is bool:
            return "true" if value else "false"
        if type(value) is str:
            return json.dumps(value, ensure_ascii=False)
        return f"({value!r})" if value < 0 and minimum else repr(value)
    if expr.op == "name":
        return expr.value
    if expr.op == "member":
        return f"{fold(expr.args[0], 10)}.{expr.value}"
    if expr.op == "call":
        return f"{fold(expr.args[0], 10)}({', '.join(fold(argument) for argument in expr.args[1:])})"
    if expr.op == "conditional":
        condition = constant(expr.args[0])
        if condition is not None:
            return fold(expr.args[1 if condition[0] else 2], minimum)
        text = f"{fold(expr.args[0], 1)} ? {fold(expr.args[1], 1)} : {fold(expr.args[2])}"
        return f"({text})" if minimum else text
    if expr.op == "unary":
        return f"{expr.value}{fold(expr.args[0], 9)}"
    if expr.op == "binary":
        level = Parser.PRECEDENCE[expr.value]
        sides = [constant(argument) for argument in expr.args]
        for side, other in zip(sides, reversed(expr.args)):
            if (side is not None and type(side[0]) is bool and expr.value in ("&&", "||") and
                    (is_boolean(other) or side is sides[0] and side[0] == (expr.value == "||"))):
                if side[0] == (expr.value == "||"):
                    return "true" if side[0] else "false"
                return fold(other, minimum)
        text = f"{fold(expr.args[0], level)} {expr.value} {fold(expr.args[1], level + 1)}"
        return f"({text})" if level < minimum else text
    raise QmlScriptError(f"unsupported expression {expr.op}")


def printable(text):
    """Report if the Runtime can keep the text: no control characters but a new line."""
    return not any((ord(char) < 32 and char != "\n") or 0x7f <= ord(char) < 0xa0 or 0xd800 <= ord(char) < 0xe000 for char in text)


def c_string(text):
    # C string escaping is deliberately independent of JavaScript escaping.
    # Escaping '?' also prevents trigraphs in strict C99 compilers.
    return json.dumps(text, ensure_ascii=False).replace("?", r"\?")


def translation(expression):
    """Return the source, the disambiguation, the context and the number of a call
    of qsTr(), qsTranslate() or qsTrId(), or None. qsTr() has the context None:
    that of the file. A message with an id has the context ""."""
    if expression.op != "call" or expression.args[0].op != "name" or \
            expression.args[0].value not in ("qsTr", "qsTranslate", "qsTrId"):
        return None
    name = expression.args[0].value
    given, number = list(expression.args[1:]), None
    if len(given) == {"qsTr": 3, "qsTranslate": 4, "qsTrId": 2}[name]:
        number = given.pop()
    if name == "qsTrId":
        if len(given) != 1 or given[0].op != "literal" or not isinstance(given[0].value, str):
            raise QmlScriptError("qsTrId needs an id as a literal string")
        return given[0].value, None, "", number
    arguments = [argument.value if argument.op == "literal" and isinstance(argument.value, str) else None
                 for argument in given]
    context = None
    if name == "qsTranslate" and arguments:
        context = arguments.pop(0)
        if context is None or not arguments:
            raise QmlScriptError("qsTranslate needs a context and a text as literal strings")
    if len(arguments) > 2:
        raise QmlScriptError(f"{name} has too many arguments")
    if not arguments or None in arguments:
        raise QmlScriptError(f"{name} needs literal strings, as lupdate does")
    return arguments[0], arguments[1] if len(arguments) == 2 else None, context, number


def translate(source, disambiguation, context=None):
    """The C expression of a translation. The compiler defines the context of the
    scene."""
    note = "NULL" if disambiguation is None else c_string(disambiguation)
    place = "_eqml_context" if context is None else c_string(context)
    return f"eqml_translate({place}, {c_string(source)}, {note})"


@dataclass
class Value:
    c: str
    type: str
    # A string that does not change: a literal or a translation.
    static: bool = False
    local: bool = False	# a text in a buffer of the block


class Emitter:
    def __init__(self, name, current_node, nodes, slots, mouse_name,
                 coordinates=None, signals=None,
                 geometry=None, locals_=None, checked_math=True, areas=None, item=None, parent=None):
        self.checked_math = checked_math
        self.areas = areas	# the ids of the MouseArea objects, if they are known
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise QmlScriptError("invalid generated handler name")
        self.name, self.current_node = name, current_node
        self.nodes, self.slots, self.mouse_name = nodes, slots, mouse_name
        self.lines, self.local_types, self.temp = [], {}, 0
        self.uses = set()	# what changes the value, for the bindings
        self.reads_text = False	# a property that is a text
        self.reads = set()	# the sizes and visibilities of nodes in it
        self.item, self.parent = item, parent	# the nodes of the expression
        self.geometry = geometry or {}
        self.coordinates = coordinates or {}
        self.signals = signals or {}
        for key, value in (locals_ or {}).items():
            self.local_types[key] = value if isinstance(value, (dict, str)) else {
                "type": "int", "code": str(value)}

    def fail(self, message):
        raise QmlScriptError(message)

    def slot(self, path):
        if path not in self.slots:
            self.fail(f"unknown property {path}")
        spec = self.slots[path]
        if spec.get("type") not in ("string", "int", "bool", "color"):
            self.fail(f"unsupported property type for {path}")
        return spec

    def read(self, spec, path):
        """The value of a slot or of a property of the scene."""
        if "visible_node" in spec:
            self.uses.add("GEOMETRY")
            self.reads.add((spec["visible_node"], "visible"))
        elif "code" not in spec:
            self.uses.add(f"VALUE({spec['int_index'] if 'int_index' in spec else spec['index']})")
        if spec["type"] == "string":
            self.reads_text = True
            return Value(f"eqml_ui_string(ui, {spec['index']})", "string")
        if "visible_node" in spec:
            return Value(f"eqml_ui_visible(ui, {spec['visible_node']})", "bool")
        if "int_index" in spec:
            return Value(f"eqml_ui_int(ui, {spec['int_index']})", spec["type"])
        if "code" in spec:
            return Value(str(spec["code"]), spec["type"])
        self.fail(f"reading {path} is not supported by the Runtime API")

    def size(self, node, key):
        self.uses.add("GEOMETRY")
        self.reads.add((node, key))
        if key in ("x", "y"):
            self.uses.add("PLACE")
            return Value(f"eqml_ui_coordinate(ui, {node}, EQML_AXIS_{key.upper()})", "int")
        return Value(f"eqml_ui_{key}(ui, {node})", "int")

    def node(self, name):
        if name not in self.nodes:
            self.fail(f"unknown object id {name}")
        return self.nodes[name]

    def name_value(self, name):
        if name in self.local_types:
            value = self.local_types[name]
            if isinstance(value, dict):
                return Value(value.get("code", name), value["type"])
            return Value(name, value)
        if name == self.mouse_name and self.mouse_name is not None:
            return Value("(*mouse)", "mouse")
        if name in ("pressed", "containsPress"):
            if self.current_node is None:
                self.fail(f"{name} needs the id of its MouseArea")
            self.uses.add("PRESS")
        if name == "pressed":
            return Value(f"eqml_ui_pressed(ui, {self.current_node})", "bool")
        if name == "containsPress":
            return Value(f"eqml_ui_contains_press(ui, {self.current_node})", "bool")
        if name in ("x", "y", "width", "height") and self.item is not None and name not in self.slots:
            return self.size(self.item, name)
        if name in self.slots:
            return self.read(self.slot(name), name)
        if name in ("true", "false"):
            return Value("1" if name == "true" else "0", "bool")
        self.fail(f"unknown identifier {name}")

    def expression(self, expr):
        op = expr.op
        if op == "call":
            known = constant(expr)
            if known is not None:
                expr, op = Expr("literal", known[0]), "literal"
        if op == "literal":
            if isinstance(expr.value, bool):
                return Value("1" if expr.value else "0", "bool")
            if isinstance(expr.value, int):
                if not -(2**31) <= expr.value < 2**31:
                    self.fail("integer literal outside the signed 32-bit range")
                return Value(str(expr.value), "int")
            if isinstance(expr.value, float):
                return Value(repr(expr.value), "float")
            return Value(c_string(expr.value), "string", True)
        if op == "color":
            return Value(str(expr.value), "color")
        if op == "name":
            return self.name_value(expr.value)
        if op == "member":
            base = expr.args[0]
            if base.op == "name" and base.value == self.mouse_name and self.mouse_name is not None:
                fields = {"x": "int", "y": "int", "button": "int", "modifiers": "int",
                          "isClick": "bool", "wasHeld": "bool"}
                if expr.value not in fields:
                    self.fail(f"unsupported mouse property {expr.value}")
                cfield = {"isClick": "is_click", "wasHeld": "was_held"}.get(expr.value, expr.value)
                return Value(f"mouse->{cfield}", fields[expr.value])
            if base.op == "name" and base.value == "Qt":
                constants = {"LeftButton": "EQML_BUTTON_LEFT", "RightButton": "EQML_BUTTON_RIGHT",
                             "MiddleButton": "EQML_BUTTON_MIDDLE", "BackButton": "EQML_BUTTON_BACK",
                             "ForwardButton": "EQML_BUTTON_FORWARD", "TaskButton": "EQML_BUTTON_TASK",
                             "ShiftModifier": "EQML_MODIFIER_SHIFT"}
                if expr.value in constants:
                    return Value(constants[expr.value], "int")
                match = re.fullmatch(r"ExtraButton([4-9]|1[0-9]|2[0-4])", expr.value)
                if match:
                    return Value(f"EQML_BUTTON_EXTRA{match.group(1)}", "int")
                if expr.value == "uiLanguage":
                    self.uses.add("LANGUAGE")
                    return Value("eqml_language()", "string")
                self.fail(f"unsupported Qt constant {expr.value}")
            if base.op == "name" and base.value in self.nodes and expr.value in ("containsPress", "pressed"):
                if self.areas is not None and base.value not in self.areas:
                    self.fail(f"{base.value} is not a MouseArea, thus it has no {expr.value}")
                self.uses.add("PRESS")
                call = "contains_press" if expr.value == "containsPress" else "pressed"
                return Value(f"eqml_ui_{call}(ui, {self.node(base.value)})", "bool")
            if base.op == "name" and base.value in self.nodes and expr.value == "contentY":
                self.uses.add("SCROLL")
                return Value(f"eqml_ui_content_y(ui, {self.node(base.value)})", "int")
            if (expr.value in ("yPosition", "heightRatio") and base.op == "member" and base.value == "visibleArea" and
                    base.args[0].op == "name"):
                self.uses.add("SCROLL")
                part = "y" if expr.value == "yPosition" else "height"
                return Value(f"eqml_ui_bar_{part}(ui, {self.node(base.args[0].value)}, ", "ratio")
            if base.op == "name" and base.value in self.local_types and expr.value in ("x", "y"):
                local = self.name_value(base.value)
                if local.type == "point":
                    return Value(f"{local.c}.{expr.value}", "int")
            path = self.member_path(expr)
            if path in self.coordinates:
                spec = self.coordinates[path]
                self.uses.add("PLACE")
                return Value(f"eqml_ui_coordinate(ui, {spec['node']}, {spec['axis']})", "int")
            if path in self.geometry:
                value = self.geometry[path]
                if isinstance(value, dict):
                    return Value(str(value["code"]), value["type"])
                if isinstance(value, float):
                    return Value(repr(value), "float")
                return Value(str(value), "int")
            if path in self.slots:
                return self.read(self.slot(path), path)
            if base.op == "name" and expr.value in ("x", "y", "width", "height"):
                if base.value in self.nodes:
                    return self.size(self.nodes[base.value], expr.value)
                if base.value == "parent" and self.parent is not None and self.parent >= 0:
                    return self.size(self.parent, expr.value)
            self.fail(f"unsupported property reference {path}")
        if op == "unary":
            operand = expr.args[0]
            if expr.value == "-" and operand.op == "literal" and type(operand.value) is int:
                return self.expression(Expr("literal", -operand.value))
            value = self.expression(expr.args[0])
            if expr.value == "+" and value.type == "int":
                return value
            if expr.value == "!" and value.type == "bool":
                return Value(f"(!({value.c}))", "bool")
            if expr.value == "-" and value.type == "int":
                return self.integer_math(Value("0", "int"), "-", value)
            if expr.value in ("+", "-") and value.type == "float":
                return Value(f"({expr.value}({value.c}))", "float")
            self.fail("unsupported unary operation")
        if op == "binary" and expr.value == "+":
            return self.addition(expr)
        if op == "binary":
            left = self.expression(expr.args[0])
            operator = expr.value
            if operator in ("&&", "||"):
                right, lines = self.apart(expr.args[1])
                if left.type != "bool" or right.type != "bool":
                    self.fail(f"unsupported typed operation {operator}")
                if lines:
                    # As in JavaScript, compute the second operand only if it counts.
                    other = Value("0" if operator == "&&" else "1", "bool")
                    sides = (right, lines), (other, [])
                    return self.choose(left, *(sides if operator == "&&" else sides[::-1]))
                return Value(f"(({left.c}) {operator} ({right.c}))", "bool")
            right = self.expression(expr.args[1])
            if operator in ("*", "%") and left.type == right.type == "int":
                if operator == "*":
                    return self.integer_math(left, operator, right)
                self.fail("the remainder is only for constants")
            if operator == "*" and {left.type, right.type} == {"ratio", "int"}:
                ratio, length = (left, right) if left.type == "ratio" else (right, left)
                return Value(f"{ratio.c}{length.c})", "part")
            if left.type == "ratio" and right.c == "1" and operator in ("<", ">=", "==", "==="):
                c_op = "==" if operator == "===" else operator
                return Value(f"({left.c}{RATIO}) {c_op} {RATIO})", "bool")
            if operator == "/":
                self.fail("use Math.round(a / b) or Math.floor(a / b)")
            if operator in ("+", "-") and left.type == right.type == "int":
                return self.integer_math(left, operator, right)
            if operator in ("+", "-") and left.type == right.type == "float":
                return Value(f"(({left.c}) {operator} ({right.c}))", "float")
            if operator in ("==", "===", "!=", "!==") and left.type == right.type:
                c_op = "==" if operator in ("==", "===") else "!="
                if left.type == "string":
                    return Value(f"(strcmp({left.c}, {right.c}) {c_op} 0)", "bool")
                return Value(f"(({left.c}) {c_op} ({right.c}))", "bool")
            if operator in ("<", "<=", ">", ">=") and left.type == right.type == "int":
                return Value(f"(({left.c}) {operator} ({right.c}))", "bool")
            if operator in ("&", "|") and left.type == right.type == "int":
                return Value(f"(({left.c}) {operator} ({right.c}))", "int")
            self.fail(f"unsupported typed operation {operator}")
        if op == "conditional":
            condition = self.expression(expr.args[0])
            yes, no = (self.apart(branch) for branch in expr.args[1:])
            if condition.type not in ("bool", "int") or yes[0].type != no[0].type:
                self.fail("conditional branches must have one common type")
            return self.choose(condition, yes, no)
        if op == "call":
            callee, *args = expr.args
            if self.member_path(callee) in self.signals:
                self.fail("a root signal call must be a standalone statement")
            if callee.op == "member" and callee.value == "mapToItem" and len(args) == 3:
                from_name = callee.args[0]
                to_name, x, y = args
                if from_name.op != "name" or to_name.op != "name":
                    self.fail("mapToItem targets must be object ids")
                x_value, y_value = self.expression(x), self.expression(y)
                if x_value.type != "int" or y_value.type != "int":
                    self.fail("mapToItem coordinates must be integers")
                ident = self.temp
                self.temp += 1
                local = f"_eqml_point_{ident}"
                self.uses.add("GEOMETRY")
                self.lines.append(f"\tconst struct eqml_point {local} = eqml_ui_map(ui, {self.node(from_name.value)}, {self.node(to_name.value)}, {x_value.c}, {y_value.c});")
                self.local_types[local] = "point"
                return Value(local, "point")
            if callee.op == "member" and callee.value in ("x", "y") and callee.args[0].op == "name":
                self.fail("point fields are properties, not calls")
            if callee.op == "name" and callee.value in ("qsTr", "qsTranslate", "qsTrId"):
                self.uses.add("LANGUAGE")
                source, note, context, number = translation(expr)
                call = translate(source, note, context)
                if number is None:
                    return Value(call, "string", True)
                value = self.expression(number)
                if value.type != "int":
                    self.fail(f"{callee.value} needs an integer for %n")
                name = f"_eqml_count_{self.temp}"
                self.temp += 1
                self.lines.append(f"\tchar {name}[EQML_STRING_CAP];")
                self.lines.append("\tif (" + call[:-1].replace(
                    "eqml_translate(", f"eqml_translate_count({name}, sizeof({name}), ", 1) +
                    f", {value.c}) != 0) return -1;")
                return Value(name, "string", local=True)
            if callee.op == "member" and callee.value == "arg" and len(args) == 1:
                text, value = self.expression(callee.args[0]), self.as_string(self.expression(args[0]))
                if text.type != "string":
                    self.fail("arg() is for a string")
                name = f"_eqml_arg_{self.temp}"
                self.temp += 1
                self.lines.append(f"\tchar {name}[EQML_STRING_CAP];")
                self.lines.append(f"\tif (eqml_string_arg({name}, {text.c}, {value.c}) != 0) return -1;")
                return Value(name, "string", local=True)
            if callee.op == "member" and callee.args[0].op == "name" and callee.args[0].value == "Math":
                return self.math_call(callee.value, args)
            if callee.op == "member" and callee.value == "log" and self.member_path(callee) == "console.log" and len(args) == 1:
                value = self.expression(args[0])
                string = self.as_string(value)
                self.lines.append(f"\teqml_ui_log(ui, {string.c});")
                return Value("0", "int")
            self.fail("unsupported function call")
        self.fail(f"unsupported expression {op}")

    def apart(self, expr):
        """Compute an expression that is not always necessary. Return its value and
        the lines for it."""
        before, self.lines = self.lines, []
        value = self.expression(expr)
        lines, self.lines = self.lines, before
        return value, lines

    def choose(self, condition, yes, no):
        kind = yes[0].type
        if not yes[1] and not no[1]:
            return Value(f"(({condition.c}) ? ({yes[0].c}) : ({no[0].c}))", kind, yes[0].static and no[0].static)
        if kind == "string":
            return self.choose_text(condition, yes, no)
        ctype = {"int": "int32_t", "bool": "int", "color": "int32_t"}.get(kind)
        if ctype is None:
            self.fail("conditional branch requires unsupported lazy evaluation")
        name = f"_eqml_choice_{self.temp}"
        self.temp += 1
        self.lines.append(f"\t{ctype} {name};")
        for head, (value, lines) in ((f"\tif ({condition.c}) {{", yes), ("\t} else {", no)):
            self.lines += [head, *("\t" + line for line in lines)]
            self.lines.append(f"\t\t{name} = {value.c};")
        self.lines.append("\t}")
        return Value(name, kind)

    def choose_text(self, condition, yes, no):
        """Copy only the result of a computation, so that a property can be long."""
        name = f"_eqml_choice_{self.temp}"
        self.temp += 1
        copied = yes[0].local or no[0].local
        self.lines += [f"\tchar {name}_text[EQML_STRING_CAP];"] * copied + [f"\tconst char *{name};"]
        parts = []
        for value, lines in (yes, no):
            # The buffers of a choice in this one live as long as its own.
            inner = [line for line in lines if re.match(r"\t+(const char \*|char )_eqml_choice_", line)]
            self.lines += ["\t" + line.lstrip() for line in inner]
            parts.append((value, [line for line in lines if line not in inner]))
        for head, (value, lines) in zip((f"\tif ({condition.c}) {{", "\t} else {"), parts):
            self.lines += [head, *("\t" + line for line in lines)]
            if value.local:
                self.lines.append(f"\t\tif (eqml_string_copy({name}_text, {value.c}) != 0) return -1;")
            self.lines.append(f"\t\t{name} = {name + '_text' if value.local else value.c};")
        self.lines.append("\t}")
        return Value(name, "string")

    def wide(self, expr):
        """An int64_t for a sum or a product of integers in a division."""
        if expr.op == "binary" and expr.value in ("+", "-", "*"):
            sides = expr.args
            if expr.value == "*" and any(side.op == "binary" and side.value == "*" for side in sides):
                self.fail("a division can have one product of two numbers")
            return f"({self.wide(sides[0])} {expr.value} {self.wide(sides[1])})"
        value = self.expression(expr)
        if value.type != "int":
            self.fail("a division needs integers")
        return f"(int64_t)({value.c})"

    def math_call(self, name, args):
        if name in ("round", "floor") and len(args) == 1:
            if args[0].op == "binary" and args[0].value == "/":
                return Value(f"eqml_{name}_div({self.wide(args[0].args[0])}, {self.wide(args[0].args[1])})", "int")
            value = self.expression(args[0])
            if value.type == "part" and name == "round" or value.type == "int":
                return Value(value.c, "int")
        if name in ("min", "max") and len(args) == 2:
            values = [self.expression(argument) for argument in args]
            if {value.type for value in values} == {"int"}:
                names = []
                for value in values:
                    names.append(f"_eqml_side_{self.temp}")
                    self.temp += 1
                    self.lines.append(f"\tconst int32_t {names[-1]} = {value.c};")
                return Value(f"({names[0]} {'<' if name == 'min' else '>'} {names[1]} ? {names[0]} : {names[1]})", "int")
        self.fail(f"unsupported use of Math.{name}")

    @staticmethod
    def member_path(expr):
        parts = []
        while expr.op == "member":
            parts.append(expr.value)
            expr = expr.args[0]
        if expr.op != "name":
            return "<expression>"
        return ".".join([expr.value, *reversed(parts)])

    def as_string(self, value):
        if value.type == "string":
            return value
        if value.type == "bool":
            return Value(f"(({value.c}) ? \"true\" : \"false\")", "string")
        if value.type == "float":
            name = f"_eqml_str_{self.temp}"
            self.temp += 1
            self.lines.append(f"\tchar {name}[32];")
            self.lines.append(f"\tif (snprintf({name}, sizeof({name}), \"%g\", (double)({value.c})) < 0) return -1;")
            return Value(name, "string", local=True)
        if value.type != "int":
            self.fail("only string, integer, and boolean values can be converted to text")
        name = f"_eqml_str_{self.temp}"
        self.temp += 1
        self.lines.append(f"\tchar {name}[32];")
        self.lines.append(f"\tif (snprintf({name}, sizeof({name}), \"%d\", (int)({value.c})) < 0) return -1;")
        return Value(name, "string", local=True)

    def integer_math(self, left, operator, right):
        if not self.checked_math:
            return Value(f"(({left.c}) {operator} ({right.c}))", "int")
        name = f"_eqml_wide_{self.temp}"
        self.temp += 1
        self.lines.append(f"\tint64_t {name} = (int64_t)({left.c}) {operator} (int64_t)({right.c});")
        self.lines.append(f"\tif ({name} < INT32_MIN || {name} > INT32_MAX) "
                          "{ errno = ERANGE; return -1; }")
        return Value(f"(int32_t){name}", "int")

    def addition(self, expr):
        # Preserve left-associative numeric addition until the first string.
        # Format a whole chain into one buffer on the embedded stack.
        tail = []
        while expr.op == "binary" and expr.value == "+":
            expr, term = expr.args
            tail.append(term)
        first = self.expression(expr)
        parts = []
        for term in reversed(tail):
            right = self.expression(term)
            if parts:
                parts.append(right)
            elif "string" in (first.type, right.type):
                parts = [first, right]
            elif first.type == right.type == "int":
                first = self.integer_math(first, "+", right)
            elif first.type == right.type == "float":
                first = Value(f"(({first.c}) + ({right.c}))", first.type)
            else:
                self.fail("unsupported typed operation +")
        if not parts:
            return first
        name = f"_eqml_concat_{self.temp}"
        length = f"_eqml_length_{self.temp}"
        self.temp += 1
        formats, arguments = [], []
        for part in parts:
            if part.type == "int":
                formats.append("%d")
                arguments.append(f"(int)({part.c})")
            else:
                formats.append("%s")
                arguments.append(self.as_string(part).c)
        self.lines.append(f"\tchar {name}[EQML_STRING_CAP];")
        self.lines.append(f'\tint {length} = snprintf({name}, sizeof({name}), "'
                          + "".join(formats) + '", ' + ", ".join(arguments) + ");")
        self.lines.append(f"\tif ({length} < 0 || (size_t){length} >= sizeof({name})) "
                          "{ errno = E2BIG; return -1; }")
        return Value(name, "string", local=True)

    def set_int(self, prefix, spec, path, value):
        if value.type != spec["type"]:
            self.fail(f"assignment to {path} requires the type {spec['type']}")
        self.lines.append(prefix + f"if (eqml_ui_set_int(ui, {spec['int_index']}, {value.c}) != 0) return -1;")

    def set_coordinate(self, prefix, spec, value):
        easing = spec.get("easing", "EQML_LINEAR")
        call = "eqml_ui_set_coordinate" if easing == "EQML_LINEAR" else "eqml_ui_animate"
        last = "" if easing == "EQML_LINEAR" else f", {easing}"
        self.lines.append(prefix + f"if ({call}(ui, {spec['node']}, {spec['axis']}, {value.c}, "
                          f"{spec['duration_ms']}{last}) != 0) return -1;")

    def settle_first(self, start, prefix):
        """A question about a place computes the bindings that wait, and these can
        change a text that the same statement reads. So compute them before it."""
        if self.reads_text and self.uses & {"PLACE", "GEOMETRY", "SCROLL", "PRESS"}:
            self.lines.insert(start, prefix + "if (eqml_ui_frame(ui) == NULL) return -1;")

    def statement(self, statement, indent=1):
        start = len(self.lines)
        self.reads_text = False
        self.uses.clear()
        self.one_statement(statement, indent, start)
        if statement.op not in ("block", "if"):
            self.settle_first(start, "\t" * indent)

    def one_statement(self, statement, indent, start):
        prefix = "\t" * indent
        if statement.op == "block":
            outer = self.local_types.copy()
            self.lines.append(prefix + "{")
            for child in statement.args:
                self.statement(child, indent + 1)
            self.lines.append(prefix + "}")
            self.local_types = outer
        elif statement.op == "if":
            condition = self.expression(statement.args[0])
            if condition.type not in ("bool", "int"):
                self.fail("if condition must be boolean")
            self.settle_first(start, prefix)
            self.lines.append(prefix + f"if ({condition.c}) {{")
            self.statement(statement.args[1], indent + 1)
            if statement.args[2] is not None:
                self.lines.append(prefix + "} else {")
                self.statement(statement.args[2], indent + 1)
            self.lines.append(prefix + "}")
        elif statement.op in ("let", "const"):
            if statement.value in self.nodes:
                self.fail(f"local variable shadows QML object id {statement.value}")
            value = self.expression(statement.args[0])
            ctype = {"int": "int32_t", "bool": "int", "string": "const char *", "point": "struct eqml_point"}.get(value.type)
            if ctype is None:
                self.fail(f"unsupported local type {value.type}")
            ident = f"_eqml_local_{self.temp}"
            self.temp += 1
            if value.type == "string":
                self.lines.append(prefix + f"char {ident}[EQML_STRING_CAP];")
                self.lines.append(prefix + f"if (eqml_string_copy({ident}, {value.c}) != 0) return -1;")
            else:
                self.lines.append(prefix + f"{ctype} {ident} = {value.c};")
                self.lines.append(prefix + f"(void){ident};")
            self.local_types[statement.value] = {"type": value.type, "code": ident,
                                                 "mutable": statement.op == "let"}
        elif statement.op == "assign":
            target, value = statement.value, self.expression(statement.args[0])
            if target.op == "member":
                path = self.member_path(target)
                if path in self.coordinates:
                    spec = self.coordinates[path]
                    if not spec.get("writable", True):
                        self.fail(spec.get("anchor_error", f"{path} is not writable"))
                    if value.type != "int":
                        self.fail(f"coordinate assignment requires an integer: {path}")
                    self.set_coordinate(prefix, spec, value)
                    return
                if target.args[0].op == "name" and target.value == "contentY" and target.args[0].value in self.nodes:
                    if value.type != "int":
                        self.fail("contentY requires an integer")
                    self.lines.append(prefix + f"if (eqml_ui_set_content_y(ui, {self.node(target.args[0].value)}, "
                                      f"{value.c}) != 0) return -1;")
                    return
                if path == "Qt.uiLanguage":
                    if value.type != "string":
                        self.fail("Qt.uiLanguage requires a string")
                    self.lines.append(prefix + f"if (eqml_ui_set_language(ui, {value.c}) != 0) return -1;")
                    return
                spec = self.slot(path)
                if spec.get("bound"):
                    self.fail(f"{path} has a binding")
                if "int_index" in spec:
                    self.set_int(prefix, spec, path, value)
                    return
                if "visible_node" in spec:
                    if value.type != "bool":
                        self.fail(f"visibility assignment requires a boolean: {path}")
                    self.lines.append(prefix + f"if (eqml_ui_set_visible(ui, {spec['visible_node']}, {value.c}) != 0) return -1;")
                    return
                if spec["type"] != value.type or spec["type"] != "string":
                    self.fail(f"assignment type does not match writable string slot {path}")
                self.lines.append(prefix + f"if (eqml_ui_set(ui, {spec['index']}, {value.c}) != 0) return -1;")
            elif target.op == "name" and target.value in self.local_types:
                spec = self.local_types[target.value]
                if not isinstance(spec, dict) or not spec.get("mutable"):
                    self.fail("assignment to a read-only local")
                if spec["type"] != value.type:
                    self.fail("local assignment changes its type")
                if value.type == "string":
                    self.lines.append(prefix + f"if (eqml_string_copy({spec['code']}, {value.c}) != 0) return -1;")
                else:
                    self.lines.append(prefix + f"{spec['code']} = {value.c};")
            elif target.op == "name" and target.value in self.slots:
                spec = self.slot(target.value)
                if "int_index" in spec:
                    self.set_int(prefix, spec, target.value, value)
                    return
                if spec["type"] != value.type or spec["type"] != "string":
                    self.fail(f"assignment type does not match writable string slot {target.value}")
                self.lines.append(prefix + f"if (eqml_ui_set(ui, {spec['index']}, {value.c}) != 0) return -1;")
            else:
                self.fail("assignment target must be a string property or local")
        elif statement.op == "compound_assign":
            target = statement.value
            path = target.value if target.op == "name" else self.member_path(target)
            if path in self.slots and self.slots[path].get("type") == "int" and "int_index" in self.slots[path]:
                spec = self.slots[path]
                right = self.expression(statement.args[1])
                if right.type != "int":
                    self.fail("integer arithmetic requires an integer")
                self.set_int(prefix, spec, path, self.integer_math(self.read(spec, path), statement.args[0][0], right))
                return
            if target.op != "member":
                self.fail("compound assignment target must be a coordinate property")
            if path not in self.coordinates:
                self.fail(f"unsupported compound assignment target {path}")
            spec = self.coordinates[path]
            if not spec.get("writable", True):
                self.fail(spec.get("anchor_error", f"{path} is not writable"))
            current = Value(f"eqml_ui_coordinate(ui, {spec['node']}, {spec['axis']})", "int")
            right = self.expression(statement.args[1])
            if right.type != "int":
                self.fail("coordinate arithmetic requires an integer")
            value = self.integer_math(current, statement.args[0][0], right)
            self.set_coordinate(prefix, spec, value)
        elif statement.op == "expr":
            expr = statement.args[0]
            if expr.op == "call":
                path = self.member_path(expr.args[0])
                if path in self.signals:
                    name, types = self.signals[path] if isinstance(self.signals[path], tuple) else (
                        self.signals[path], ())
                    if len(expr.args) != 1 + len(types):
                        self.fail(f"the signal {name} takes {len(types) or 'no'} arguments")
                    if expr.args[0].args[0].value == self.mouse_name:
                        self.fail("mouse event parameter shadows the root id")
                    if not types:
                        self.lines.append(prefix + f'eqml_ui_emit(ui, "{name}");')
                        return
                    values = [self.expression(argument) for argument in expr.args[1:]]
                    if [value.type for value in values] != list(types):
                        self.fail(f"the signal {name} takes {', '.join(types)}")
                    list_name = f"_eqml_values_{self.temp}"
                    self.temp += 1
                    self.lines.append(prefix + f"const int32_t {list_name}[] = {{ "
                                      + ", ".join(value.c for value in values) + " };")
                    self.lines.append(prefix + f'eqml_ui_emit_values(ui, "{name}", {list_name}, {len(values)});')
                    return
            value = self.expression(expr)
            self.lines.append(prefix + f"(void)({value.c});")
        else:
            self.fail(f"unsupported statement {statement.op}")

    def compile(self, tree):
        self.statement(tree)
        code = ["static int", f"{self.name}(struct eqml_ui *ui, size_t node, enum eqml_signal signal, const struct eqml_mouse *mouse)", "{"]
        code.append(f"\t(void)ui; (void)node; (void)signal; (void)mouse; /* current node {self.current_node} */")
        code.extend(self.lines)
        code.append("\treturn 0;")
        code.append("}")
        return "\n".join(code)


def compile_handler(source, name, *, current_node, nodes, slots, allow_mouse=True,
                    coordinates=None, signals=None, areas=None, item=None, parent=None):
    tree, mouse_name = Parser(source).handler()
    if mouse_name is not None and not allow_mouse:
        raise QmlScriptError("this signal has no mouse event parameter")
    return Emitter(name, current_node, nodes, slots, mouse_name,
                   coordinates=coordinates, signals=signals, areas=areas, item=item, parent=parent).compile(tree)


@dataclass(frozen=True)
class CExpression:
    code: str
    type: str
    prelude: tuple
    static: bool = False
    uses: frozenset = frozenset()
    reads: frozenset = frozenset()
    names: int = 0	# the first free number for a temporary name


def color_literals(expr, color):
    """Replace the strings that are the value of an expression with colors."""
    if expr.op == "literal" and isinstance(expr.value, str):
        return Expr("color", color(expr.value))
    if expr.op == "conditional":
        return Expr("conditional", None, (expr.args[0], *(color_literals(arg, color) for arg in expr.args[1:])))
    return expr


def compile_expression(source, *, nodes=None, slots=None, locals_=None, geometry=None, coordinates=None,
                       color=None, checked_math=False, area=None,
                       areas=None, item=None, parent=None, names=0):
    """Type and lower one side-effect-free binding expression to C."""
    tree = Parser(source).expression_source()
    if color is not None:
        tree = color_literals(tree, color)
    emitter = Emitter("_eqml_expression", area, nodes or {}, slots or {}, None,
                      geometry=geometry, locals_=locals_, coordinates=coordinates, checked_math=checked_math,
                      areas=areas, item=item, parent=parent)
    emitter.temp = names
    value = emitter.expression(tree)
    return CExpression(value.c, value.type, tuple(emitter.lines), value.static, frozenset(emitter.uses),
                       frozenset(emitter.reads), emitter.temp)


def emit_dispatch(name, signal_to_handler):
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise QmlScriptError("invalid generated dispatcher name")
    grouped = {}
    for (node, signal), callback in signal_to_handler.items():
        if signal in SIGNALS:
            signal = signal_enum(signal)
        if signal not in SIGNALS.values():
            raise QmlScriptError(f"unsupported signal {signal}")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", callback):
            raise QmlScriptError("invalid generated handler reference")
        grouped.setdefault(node, []).append((signal, callback))
    lines = ["static int", f"{name}(struct eqml_ui *ui, size_t node, enum eqml_signal signal, const struct eqml_mouse *mouse)", "{", "\tswitch (node) {"]
    for node, handlers in sorted(grouped.items()):
        lines.extend([f"\tcase {node}:", "\t\tswitch (signal) {"])
        for signal, callback in handlers:
            lines.append(f"\t\tcase {signal}: return {callback}(ui, node, signal, mouse);")
        lines.extend(["\t\tdefault: return 0;", "\t\t}"])
    lines.extend(["\tdefault: return 0;", "\t}", "}"])
    return "\n".join(lines)
