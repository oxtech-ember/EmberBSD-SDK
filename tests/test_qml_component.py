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

    def test_geometry(self):
        scene = self.compile(
            'Row { id: line; Text { text: app.name } }\n'
            'Rectangle { x: 90 - line.width; width: line.width + 4; height: line.height; visible: line.visible\n'
            '    Rectangle { anchors.fill: parent; anchors.margins: 1 } MouseArea { id: m; anchors.fill: parent } }\n'
            'Text { width: app.n * 2; wrapMode: Text.Wrap; text: "a b" }\n'
            'MouseArea { onClicked: app.n = m.width + parent.width }',
            "property int n: 1; property string name")
        self.assertIn("(uses & (EQML_USES_GEOMETRY))", scene)
        self.assertIn("eqml_ui_width(ui, 1)", scene)
        self.assertIn("eqml_ui_set_visible(ui, 3, eqml_ui_visible(ui, 1))", scene)
        self.assertIn("eqml_ui_width(ui, 3)", scene)
        self.assertRegex(scene, r"eqml_ui_set_size\(ui, 6, .*, 0\)")
        self.assertIn("eqml_extent((int32_t)_eqml_wide_0), eqml_extent((int32_t)_eqml_wide_1)", scene)
        self.assertIn("(int64_t)(eqml_ui_width(ui, 5)) + (int64_t)(eqml_ui_width(ui, 0))", scene)
        for body in ("Rectangle { id: a; width: b.width } Rectangle { id: b; width: a.width + 1 } MouseArea {}",
                     "Column { id: c; Rectangle { height: 3; width: c.width } }",
                     "Column { id: c; Rectangle { height: 3; width: 3; visible: c.height > 1 } }",
                     "Text { id: t; text: t.width + app.name } MouseArea {}",
                     "Item { id: i; Item { id: j; visible: k.visible } } Item { id: k; visible: j.visible } MouseArea {}"):
            with self.subTest(body=body), self.assertRaisesRegex(QmlError, "needs its own result"):
                self.compile(body, "property string name")

    def test_a_binding_runs_only_for_its_properties(self):
        scene = self.compile("Item { visible: app.n > 0 } Item { visible: app.name != '' } MouseArea { }".replace("'", '"'),
                             "property int m: 1; property int n: 1; property string name")
        self.assertIn("if (uses & (EQML_USES_VALUE(1))) {\n\t\tif (eqml_ui_set_visible(ui, 1, ", scene)
        self.assertIn("if (uses & (EQML_USES_VALUE(0))) {\n\t\tif (eqml_ui_set_visible(ui, 2, ", scene)

    def test_number_as_text(self):
        scene = self.compile("Text { text: app.n } MouseArea { }", "property int n: 1")
        self.assertRegex(scene, r'snprintf\(_eqml_concat_0, .*"%s%d", "", \(int\)\(eqml_ui_int\(ui, 0\)\)\)')

    def test_width_and_height_are_separate(self):
        self.compile("Rectangle { width: app.n; height: width } MouseArea { }", "property int n: 1")
        self.compile("Item { id: a; width: b.width; height: 2 } Item { id: b; width: app.n; height: a.height } MouseArea { }",
                     "property int n: 1")
        self.compile("Text { id: t; width: 100; text: t.width + app.n } MouseArea { }", "property int n: 1")

    def test_places(self):
        scene = self.compile(
            'Row { id: line; x: app.n; Item { id: one; width: 5; height: 5 } Item { id: two; width: 5; height: 5 } }\n'
            'Rectangle { id: mark; x: line.x + two.x; y: height; width: 4; height: app.n }\n'
            'Text { id: low; anchors.bottom: parent.bottom; text: app.name; visible: y > 9 }\n'
            'MouseArea { onClicked: app.n = low.y + mark.x }', "property int n: 1; property string name")
        self.assertIn("(int64_t)(eqml_ui_coordinate(ui, 1, EQML_AXIS_X)) + (int64_t)(eqml_ui_coordinate(ui, 3, EQML_AXIS_X))",
                      scene)
        self.assertIn("if (uses & (EQML_USES_GEOMETRY | EQML_USES_PLACE)) {", scene)
        self.assertLess(scene.index("eqml_ui_animate(ui, 1, EQML_AXIS_X"), scene.index("eqml_ui_animate(ui, 4, EQML_AXIS_X"))
        for body in ("Rectangle { x: x + app.n } MouseArea { }",
                     "Item { id: a; x: b.x } Item { id: b; x: a.x } MouseArea { }",
                     "Row { Item { height: 1; width: b.x } Item { id: b; width: 1; height: 1 } } MouseArea { }",
                     "Item { id: a; anchors.horizontalCenter: parent.horizontalCenter; width: a.x } MouseArea { }"):
            with self.subTest(body=body), self.assertRaisesRegex(QmlError, "needs its own result"):
                self.compile(body, "property int n: 1")

    def test_places_without_a_loop(self):
        for body in ("Item { width: a.x + app.n; Item { id: a; anchors.left: parent.left } }",
                     "Item { height: a.y + app.n; Item { id: a; anchors.top: parent.top } }",
                     "Rectangle { id: m; x: b.x } Row { Item { width: 2; height: 2 } Item { id: b } Item { visible: m.x > 3 } }",
                     "Grid { columns: 2; Item { id: a } Item { id: b; height: 3 } Item { width: 2; height: b.y + 1 } }"):
            with self.subTest(body=body):
                self.compile(body + " MouseArea { }", "property int n: 1")
        for body in ("Row { Item { visible: b.x < 10 } Item { id: b } }",
                     "Grid { columns: 2; Item { } Item { id: b } Item { width: b.x + 1 } }",
                     "Grid { columns: 2; Item { } Item { id: b } Item { width: 7; visible: b.x > 4 } }"):
            with self.subTest(body=body), self.assertRaisesRegex(QmlError, "needs its own result"):
                self.compile(body + " MouseArea { }")

    def test_a_statement_settles_before_it_reads_a_text(self):
        properties = "property int n: 1; property string name"
        for call in ("app.name = app.name + a.x", "app.name = app.name + a.width", "app.name = app.name + m.pressed", 'if (app.name + a.x == "") app.n = 2'):
            scene = self.compile("Item { id: a; width: app.n } MouseArea { id: m; onClicked: { app.n = 7; " + call + " } }", properties)
            handler = scene[scene.index("_eqml_handler_"):]
            self.assertLess(handler.index("eqml_ui_set_int(ui, 0, 7)"), handler.index("eqml_ui_frame(ui) == NULL"))
            self.assertLess(handler.index("eqml_ui_frame(ui) == NULL"), handler.index("eqml_ui_string(ui, 0)"))
        self.assertNotIn("eqml_ui_frame", self.compile("Item { id: a } MouseArea { onClicked: app.n = a.x }", properties))

    def test_a_long_text_in_a_choice(self):
        for text in ('app.n > 40 ? "x" + app.n : app.n + 1 > 20 ? app.name : app.other',
                     "app.n > 20 ? (app.on && app.n + 2 > 3 ? app.name : app.other) : app.other"):
            scene = self.compile("Text { text: " + text + " } MouseArea { }",
                                 "property int n: 1; property bool on: true; property string name; property string other")
            self.assertNotRegex(scene, r"eqml_string_copy\(.*eqml_ui_string")
        nested = self.compile('Text { text: app.n > 9 ? app.name : app.n > 1 ? "n" + app.n : app.name } MouseArea { }',
                              "property int n: 1; property string name")
        self.assertRegex(nested, r"_eqml_choice_\d+ = _eqml_choice_\d+;")
        self.assertNotRegex(nested, r"eqml_string_copy\(\w+, (_eqml_choice_\d+|eqml_ui_string.*)\)")
        scene = self.compile('Text { text: app.n > 1 ? qsTr("Many: %1").arg(app.n) : app.name } MouseArea { }',
                             "property int n: 1; property string name")
        self.assertRegex(scene, r"eqml_string_copy\(_eqml_choice_\d+_text, _eqml_arg_\d+\)")
        self.assertRegex(scene, r"_eqml_choice_\d+ = eqml_ui_string\(ui, 0\);")

    def test_sources_come_first(self):
        chain = "".join(f"Rectangle {{ id: r{i}; width: r{i + 1}.width + 1 }} " for i in range(9))
        scene = self.compile(chain + "Rectangle { id: r9; width: app.n } MouseArea { }", "property int n: 1")
        self.assertEqual(re.findall(r"set_size\(ui, (\d+)", scene), [str(i) for i in range(10, 0, -1)])

    def test_changing_rows(self):
        for model in ("Math.min(app.n, 3)", "Math.min(3, app.n)"):
            scene, header = self.compile(
                "Column { Repeater { id: rows; model: " + model + "\n    Rectangle { width: 4; height: 4; "
                "visible: app.on } } }", "property int n: 1; property bool on: true", True)
            self.assertIn("eqml_app_count_rows = 3,", header)
            self.assertIn("eqml_ui_set_visible(ui, 4, ((((2) < (eqml_ui_int(ui, 0)))) && (eqml_ui_int(ui, 1))))", scene)
        scene = self.compile("ListView { width: 9; height: 9; boundsBehavior: Flickable.StopAtBounds; "
                             "model: Math.min(app.n, 2); delegate: Rectangle { width: 4; height: 4 } }", "property int n: 1")
        self.assertIn("((1) < (eqml_ui_int(ui, 0)))", scene)

    def test_grid(self):
        scene = self.compile("Grid { columns: 3; spacing: 2; Text { text: app.name } MouseArea { width: 4; height: 4 } }",
                             "property string name")
        self.assertRegex(scene, r"EQML_NODE_GRID, .*\.spacing = 2, \.columns = 3 ")
        with self.assertRaisesRegex(QmlError, "at most 32"):
            self.compile("Grid { columns: 33; MouseArea { } }")

    def test_translations(self):
        scene = self.compile(
            'Text { text: qsTr("%n files", "", app.n) } Text { text: qsTrId("greeting") }\n'
            'Text { text: qsTrId("many", app.n); visible: Qt.uiLanguage != "ru" }\n'
            'MouseArea { onClicked: Qt.uiLanguage = Qt.uiLanguage == "ru" ? "en" : "ru" }', "property int n: 1")
        self.assertIn('eqml_translate_count(_eqml_count_0, sizeof(_eqml_count_0), _eqml_context, "%n files", "", '
                      "eqml_ui_int(ui, 0)) != 0", scene)
        self.assertIn('.text = "greeting"', scene)
        self.assertIn('.context = ""', scene)
        self.assertIn('sizeof(_eqml_count_0), "", "many", NULL, ', scene)
        self.assertIn('(strcmp(eqml_language(), "ru") != 0)', scene)
        self.assertIn("eqml_ui_set_language(ui, ", scene)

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
            ("Repeater { model: app.n; Item { } } MouseArea {}", "constant number, a list"),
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
