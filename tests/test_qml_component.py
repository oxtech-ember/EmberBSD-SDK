# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Components, repeaters, lists and bindings of the QML compiler."""
from pathlib import Path
import re
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from emberbsd_sdk.qml import QmlError, compile_scene, compile_scene_with_header
from emberbsd_sdk.qml_script import Parser, fold

LAMP = """import QtQuick
Rectangle {
    id: lamp
    property string title
    property bool on: false
    property int side: 20
    readonly property color dark: "#000000"
    signal pressed(int number)
    width: lamp.side * 2; height: side; radius: side / 2
    color: lamp.on ? "#ffffff" : dark
    Text { id: label; text: lamp.title }
    MouseArea { id: area; anchors.fill: parent; onClicked: lamp.pressed(lamp.side + 1) }
}
"""
BOX = """import QtQuick
Item {
    default property alias content: column.data
    width: 90; height: 50
    Flickable {
        id: list; width: 90; height: 50; clip: true; boundsBehavior: Flickable.StopAtBounds
        contentHeight: column.height + 6
        Column { id: column; spacing: 4 }
    }
    Rectangle { y: 2 + Math.round(list.visibleArea.yPosition * 40); height: Math.round(list.visibleArea.heightRatio * 40)
        width: 3; visible: list.visibleArea.heightRatio < 1 }
}
"""


class ComponentTest(unittest.TestCase):
    def compile(self, body, root="", header=False, files=(), **options):
        source = "import QtQuick\nRectangle {\n    id: app; width: 100; height: 100\n" + root + "\n" + body + "\n}\n"
        with tempfile.TemporaryDirectory() as work:
            for name, text in {"Lamp": LAMP, "Box": BOX, **dict(files)}.items():
                Path(work, f"{name}.qml").write_text(text, encoding="utf-8")
            function = compile_scene_with_header if header else compile_scene
            return function(source, folder=work, **options)

    def test_instances(self):
        scene, header = self.compile(
            'Lamp { id: first; title: "One"; on: true; onPressed: (n) => app.go(n, app.level) }\n'
            'Lamp { x: 50; side: 30; title: qsTr("Two") }', "property int level: 3; signal go(int a, int b)", True)
        nodes = re.findall(r"\.kind = EQML_NODE_(\w+), .*", scene)
        self.assertEqual(nodes, ["RECT"] + ["RECT", "TEXT", "AREA"] * 2)
        self.assertIn(".width = 40, .height = 20, .color = 0xffff", scene)
        self.assertIn(".x = 50, .y = 0, .width = 60, .height = 30, .color = 0x0000", scene)
        self.assertEqual(scene.count(".radius = 10 }"), 1)
        self.assertIn("eqml_ui_emit_values(ui, \"go\"", scene)
        self.assertIn("static const int32_t ints[] = { 3 };", scene)
        for name, value in (("node_first", 1), ("node_first_label", 2), ("node_first_area", 3), ("property_level", 0)):
            self.assertIn(f"eqml_app_{name} = {value},", header)
        # The second one has no name, thus the program does not see it.
        self.assertNotIn("lamp_1", header)

    def test_repeater(self):
        scene, header = self.compile(
            'Repeater { id: rows; model: 3; Item { y: index * 20; width: 9; height: 9\n'
            '    Text { id: name; text: "" }\n    Lamp { title: "L" + (index + 1) } } }\n'
            'Repeater { model: ["a", qsTr("b")]; Text { text: modelData; x: index } } MouseArea {}', header=True)
        self.assertEqual(re.findall(r"_ITEM, \.parent = 0, \.x = 0, \.y = (\d+)", scene), ["0", "20", "40"])
        self.assertEqual(re.findall(r'\.text = "(L\d)"', scene), ["L1", "L2", "L3"])
        self.assertIn('.text = "b"', scene)
        for name, value in (("count_rows", 3), ("step_rows", 5), ("text_step_rows", 1), ("node_rows_item", 1),
                            ("node_rows_name", 2), ("text_rows_name", 0)):
            self.assertIn(f"eqml_app_{name} = {value},", header)
        self.assertNotIn("rows_1", header)

    def test_lists(self):
        view = ("ListView { id: view; width: 50; height: 40; clip: true; boundsBehavior: Flickable.StopAtBounds\n"
                "    spacing: 3; model: 4; delegate: Rectangle { width: 50; height: 20 } }")
        scene, header = self.compile(view + ' Box { y: 50; Lamp { title: "x" } Rectangle { height: 9 } }', header=True)
        self.assertIn(".kind = EQML_NODE_FLICKABLE, .parent = 0", scene)
        self.assertIn(".spacing = 3", scene)
        self.assertIn(", .clip = 1, .content = 2, .content_height = 0 }", scene)
        self.assertIn(", .clip = 1, .content = 9, .content_height = 6 }", scene)
        # The objects of the instance are in the column.
        self.assertIn(".kind = EQML_NODE_RECT, .parent = 9, .x = 0, .y = 0, .width = 40", scene)
        self.assertIn("eqml_ui_bar_y(ui, 8, 40)", scene)
        self.assertIn("eqml_extent(eqml_ui_bar_height(ui, 8, 40))", scene)
        self.assertIn("if (uses & (EQML_USES_SCROLL)) {", scene)
        self.assertIn("eqml_app_count_view = 4,", header)
        self.assertIn("eqml_app_node_view_item = 3,", header)

    def test_bindings(self):
        scene, header = self.compile(
            'Text { id: t; text: app.n > 0 ? app.n + " %" : qsTr("none"); color: app.on ? "red" : app.tint }\n'
            'Text { text: app.name } Text { text: on ? qsTr("yes") : "no"; visible: app.name != "" }\n'
            'Text { text: qsTr("%1 of %2").arg(app.n).arg(app.name) }\n'
            'Rectangle { id: r; x: Math.round(app.n * 90 / 100); width: Math.min(app.n, 50); height: 5\n'
            '    Behavior on x { NumberAnimation { duration: 70 } } }\n'
            'MouseArea { id: m; onPressed: { app.n += 5; app.on = !app.on; app.name = "x" } }\n'
            'Rectangle { color: m.pressed ? "red" : "blue"; width: 1; height: 1 }',
            'property int n: 7; property bool on: true; property string name: "Ann"; property color tint: "lime"', True)
        self.assertIn("static const int32_t ints[] = { 7, 1, 2016 };", scene)
        self.assertRegex(scene, r'texts\[\] = \{\n    "Ann",\n    NULL,\n    NULL,\n\};')
        self.assertIn("eqml_ui_set_color(ui, 1, (uint16_t)((eqml_ui_int(ui, 1)) ? (63488) : (eqml_ui_int(ui, 2))))", scene)
        self.assertRegex(scene, r"EQML_NODE_TEXT, .*\.text_slot = 0,")
        self.assertIn('eqml_ui_set_label(ui, 3, ((eqml_ui_int(ui, 1)) ? (eqml_translate(_eqml_context, "yes", NULL)) : ("no")))', scene)
        self.assertIn("eqml_ui_animate(ui, 5, EQML_AXIS_X, eqml_round_div(", scene)
        self.assertIn(", 70, EQML_LINEAR)", scene)
        self.assertIn("(uses & (EQML_USES_PRESS))", scene)
        self.assertIn("eqml_ui_set_int(ui, 1, (!(eqml_ui_int(ui, 1))))", scene)
        self.assertIn("eqml_app_text_name = 0,", header)
        self.assertEqual(scene.count("eqml_string_arg("), 2)

    def test_context(self):
        files = [("Card", 'import QtQuick\nText { property string note; text: qsTr("Hi", "a") + note }\n')]
        scene = self.compile('Card { note: qsTr("Here") } MouseArea {}', files=files, context="Main")
        self.assertIn('eqml_translate("Card", "Hi", "a")', scene)
        self.assertIn('eqml_translate(_eqml_context, "Here", NULL)', scene)

    def test_scopes(self):
        files = [("Btn", 'import QtQuick\nItem { id: b; property int v; property bool on; signal picked(int n)\n'
                  '    width: 20; height: 9; Rectangle { width: b.v; height: 1; visible: b.on\n'
                  '        MouseArea { onClicked: b.picked(app.n + b.v) } } }\n')]
        root = "property int n: 1; property int m: 1"
        # The parameter hides the index of the Repeater, and has one value.
        for handler in ("onPicked: (index) => { app.n = index; app.m = index }", "onPicked: { app.n = n; app.m = n }"):
            scene = self.compile("Repeater { model: 2; Btn { v: 7; " + handler + " } }", root, files=files)
            self.assertEqual(len(re.findall(r"int32_t _eqml_local_\d+ = ", scene)), 2)
            self.assertEqual(len(re.findall(r"eqml_ui_set_int\(ui, [01], _eqml_local_\d+\)", scene)), 4)
        files.append(("Big", 'import QtQuick\nBtn { id: g; property int q: 3 }\n'))
        scene = self.compile("Repeater { model: 2; Big { v: 4; onPicked: app.n = n } }", root, files=files)
        self.assertEqual(len(re.findall(r"eqml_ui_set_int\(ui, 0, _eqml_local_\d+\)", scene)), 2)
        # A name in the handler of the component is not that of the scene.
        files.append(("Let", 'import QtQuick\nMouseArea { id: c; signal hit(int i); onClicked: { let m = 9; c.hit(m) } }\n'))
        scene = self.compile("Let { onHit: (i) => { app.n = i + m } }", root, files=files)
        self.assertIn("(int64_t)(eqml_ui_int(ui, 1))", scene)
        with self.assertRaisesRegex(QmlError, "is not a MouseArea"):
            self.compile("MouseArea { Btn { on: containsPress } }", root, files=files)
        scene = self.compile("Btn { v: width - 5 }", root, files=files)
        self.assertIn(".width = 15, .height = 1", scene)
        with self.assertRaisesRegex(QmlError, "cannot use parent"):
            self.compile("Btn { v: parent.width }", root, files=files)
        with self.assertRaisesRegex(QmlError, "needs the id"):
            self.compile("Rectangle { visible: containsPress } MouseArea {}", root)
        self.assertIn("eqml_ui_pressed(ui, 1)", self.compile("MouseArea { x: pressed ? 1 : 2 }", root))

    def test_component_on_component(self):
        files = [("Big", 'import QtQuick\nLamp { id: big; property string word; side: 40; title: word; on: true\n'
                  '    Rectangle { id: dot; width: 1; height: 1 } }\n')]
        scene, header = self.compile('Big { id: b; word: "W"; y: 4 }', header=True, files=files)
        self.assertIn(".y = 4, .width = 80, .height = 40, .color = 0xffff", scene)
        self.assertIn('.text = "W"', scene)
        self.assertIn("eqml_app_node_b_dot = 4,", header)

    def test_errors(self):
        wrong = [
            ("Lamp { other: 1 }", r"5:8: unsupported Rectangle field other"),
            ("Nothing { }", "5:1"),
            ('Lamp { dark: "#111111" }', "5:8: the property dark is readonly"),
            ("Repeater { model: app.n; Item { } } MouseArea {}", "constant number or a list"),
            ("Repeater { model: 2 }", "a model and a delegate"),
            ("Flickable { width: 9; height: 9 }", "boundsBehavior"),
            ("Text { text: app.n / 2 + \"\" } MouseArea {}", "Math.round"),
            ("Text { text: app.missing } MouseArea {}", r"5:14: unsupported property reference app.missing"),
            ("Rectangle { width: app.on } MouseArea {}", "has the type bool and not int"),
            ("Column { Rectangle { y: 3 } }", "Column determines"),
            ('Text { id: t; text: "" + app.n } MouseArea { onClicked: t.text = "a" }', "has a binding"),
            ("Rectangle { id: r; x: app.n } MouseArea { onClicked: r.x = 4 }", "x is controlled by a binding"),
            ("Lamp { onPressed: (a, b) => app.n = a }", "more parameters"),
        ]
        for body, reason in wrong:
            with self.subTest(body=body), self.assertRaisesRegex(QmlError, reason):
                self.compile(body, "property int n: 1; property bool on: false")
        files = [("Bad", 'import QtQuick\nItem {\n    property int opacity: 1\n}\n'),
                 ("Loop", 'import QtQuick\nItem { Loop { } }\n'),
                 ("LoopA", 'import QtQuick\nLoopB { width: 1 }\n'), ("LoopB", 'import QtQuick\nLoopA { width: 2 }\n'),
                 ("Must", 'import QtQuick\nItem { required property int a; Text { text: 5 5 } }\n'),
                 ("Wrong", 'import QtQuick\nItem {\n    Text { size: 3 }\n}\n')]
        for body, reason in (("Bad { }", r"Bad\.qml:3:18: an item of Qt has a property opacity"), ("Loop { }", "no end"),
                             ("LoopA { }", "no end"),
                             ("Must { }", "requires the property a"), ("Wrong { }", r"Wrong\.qml:3:12: unsupported")):
            with self.subTest(body=body), self.assertRaisesRegex(QmlError, reason):
                self.compile(body, files=files)

    def test_constants(self):
        for source, want in (("2 + 3 * 4", "14"), ("10 / 4", "2.5"), ("10 / 5", "2"), ("7 % 3 * 2", "2"),
                             ("(a + 1) * 2", "(a + 1) * 2"), ("a - (b - 1)", "a - (b - 1)"), ("!(a && b)", "!(a && b)"),
                             ("true ? a : b", "a"), ("false || a > 1", "a > 1"), ("1 < 2 && a", "true && a"), ("1.5 & 1", "1.5 & 1"), ("a && true", "a && true"),
                             ("true || a", "true"),
                             ('"q-".charAt(1)', '"-"'), ('"q-".charAt(0).toUpperCase()', '"Q"'),
                             ('"ab".length == 2', "true"), ("Math.floor(7 / 2) - a", "3 - a"), ("-3 + 1", "-2"),
                             ("a ? 0.6 : 1.0", "a ? 0.6 : 1.0"), ("Math.max(1, 2, 3)", "3"), ("a.b(1 + 1)", "a.b(2)")):
            with self.subTest(source=source):
                self.assertEqual(fold(Parser(source).expression_source()), want)


if __name__ == "__main__":
    unittest.main()
