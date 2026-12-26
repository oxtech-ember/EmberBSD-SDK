# EmberBSD QML

The SDK compiles a small, explicit QML profile to C99 scene data. The target
uses the [EmberBSD Runtime renderer](https://github.com/oxtech-ember/EmberBSD-Runtime/tree/main/qml)
and has no QML parser, JavaScript engine or Qt library dependency. Static
scenes use application-owned model values. Interactive scenes carry a bounded
node tree and compiled C callbacks for the supported handlers.

From the SDK checkout, run the generator with the native SDK Python:

```sh
"$HOST_PREFIX/bin/python3.15" scripts/qml-compile.py Weather.qml -o weather-scene.c
```

Compile that file for the target with the renderer's `qml/` include directory.
It exports `const struct eqml_scene eqml_app`; `--name dashboard` exports
`eqml_dashboard` instead. Generated C checks scene ABI 11 at compile time. The
[weather example](https://github.com/oxtech-ember/EmberBSD-Examples/tree/main/desktop/mosaico-weather)
exercises cross-linking, model updates and the RGB565 wsdisplay backend.

## Using a scene from C

Add `--header dashboard.h --name dashboard` to emit a header alongside the
scene C file. Include it in the controller and link the generated C file and
Runtime. The header declares `eqml_dashboard`. For an interactive scene it
also exports integer constants for the following source-level bindings.

| QML object | Generated constant | Runtime use |
| --- | --- | --- |
| Node with `id: marker` | `eqml_dashboard_node_marker` | Identify the node for visibility, coordinates or input. |
| Mutable `Text { id: reading }` | `eqml_dashboard_text_reading` | Pass the slot to `eqml_ui_set` to change the label. |
| Root `property int level`, `bool` or `color` | `eqml_dashboard_property_level` | Pass it to `eqml_ui_set_int` and `eqml_ui_int`. A color is RGB565. |
| Root `property string name` | `eqml_dashboard_text_name` | Pass the slot to `eqml_ui_set`. |
| `Repeater { id: rows }` | `eqml_dashboard_node_rows_ID`, `step_rows`, `count_rows`, `text_step_rows` | The object `ID` of the first row, the distance to the same object of the next row, the number of rows, and the distance of their text slots. The object of a row without an id is `rows_item`. |
| Object `ID` in a component `panel` | `eqml_dashboard_node_panel_ID` | As other nodes. |
| Declared `Behavior on x` of `marker` | `eqml_dashboard_duration_x_marker` | Pass the duration with the node and `EQML_AXIS_X` to `eqml_ui_set_coordinate`. The y axis uses `duration_y_`. |

A `Text` with an initial literal becomes mutable when a compiled handler
assigns its text. Omit the initial `text` field to declare a label that the
controller fills. Static scenes export the scene declaration alone.
Regenerate both outputs together when the scene changes. The compiler keeps
the modification time of each file whose contents already match.

## Static profile

| Construct | Accepted values |
| --- | --- |
| Module and root | `import QtQuick` or `import QtQuick 2.0` and one `Rectangle` or `Item` with literal `width`, `height` (1–4096). `Item` uses the renderer's white default background. Other versioned module imports are rejected. |
| Model | Root `property int name: constant`, signed 32-bit. Text bindings can reference integer properties by name or `rootId.name`. A root boolean literal may select a static layout branch; it is evaluated at compile time and is not exported as a mutable scene property. |
| Children | `Rectangle`, `Item`, `Text`, `Image`, `Grid` and `Row` items. A nested rectangle takes literal `width` and `height` (0–4096, default zero) and can contain children. An optional `id` must be unique within the scene. |
| Grid | Static left-to-right layout of fixed-size rectangles. Optional integer `columns` (1–4096, default 4), `spacing` (0–4096, default 0), and parent-centering anchors. Row and column sizes follow their largest cells. The compiler computes positions on the host; the grid's implicit dimensions must fit within 4096 × 4096. |
| Row | Static horizontal layout of fixed-size rectangles. Integer `spacing` (0–4096, default 0), optional parent-centering anchors, and `layoutDirection` as `Qt.LeftToRight`, `Qt.RightToLeft`, or the supported root-boolean ternary form. The compiler evaluates the boolean literal; it is not a mutable runtime property and no live QML binding is kept. Zero-sized children do not participate. Visible children retain their own sizes and are top-aligned. The implicit dimensions must fit within 4096 × 4096. |
| Colors | Opaque `#RRGGBB` or one of the 16 basic SVG color names, case insensitive. Rectangles default to white and text to black. |
| Paint order | Integer `z` sorts siblings (signed 32-bit, default zero); ties keep declaration order. A negative-z child paints before its parent. Each sibling paints its whole subtree; children can extend outside their parent. The scene bounds clip the final image. |
| String bindings | Literals in UTF-8 without control characters (up to 4096 bytes per literal part), or one `qsTr()`, and a literal with one root integer joined with `+`, e.g. `"T=" + gauge.value + " C"`; changing the integer takes effect on the next render |
| Round corners | `radius` of a `Rectangle`. As in Qt, it is at most half of the shorter side. |
| Geometry | Signed integer `x`, `y` offsets (16-bit) relative to the parent. Grid and Row determine the offsets of their children. Text, Grid and Row support `anchors.horizontalCenter`, `anchors.verticalCenter`, or `anchors.centerIn` relative to their immediate parent. |
| Font | Integer `font.pixelSize` from 7 to 64 (default 14), `font.family` with a [FontLoader](#fonts), `font.weight`, `font.bold` and `font.variableAxes`, also in a `font { }` group. Without a family the Runtime supplies its bitmap font with ASCII, the Russian letters and a few signs. It draws `?` for another letter. |
| Text lines | `\n` in a text, `width`, `wrapMode` (`Text.NoWrap`, `Text.WordWrap`, `Text.Wrap`), `horizontalAlignment` (`Text.AlignLeft`, `Text.AlignHCenter`, `Text.AlignRight`), `elide` (`Text.ElideRight`), `maximumLineCount` and `lineHeight` (a factor from 0.5 to 4) |
| Syntax | Double-quoted strings with JSON escapes, line and block comments, newlines or semicolons between fields |

## Interactive profile

An interactive scene uses a fixed-size `Rectangle` or `Item` root with nested
`Rectangle`, `Item`, `Text`, `Image`, `MouseArea`, `Column`, `Row`, `Grid` and
`Flickable` nodes. An `Item` positions its children without drawing a background.
The viewport clears to white. The compiler emits nodes in parent-first order and
sorts nonnegative sibling `z` values stably; a negative `z` is rejected. The Runtime
resolves supported parent-relative anchors and bottom-to-top/bottom dependencies;
layout cycles are rejected during compilation. A scene may contain at most 2048
nodes and 1024 string slots. A text that a handler or the application changes is
limited to 4095 bytes, and the result of `+`, `arg()` or a translation with a number
to 255 bytes, as a text in a `let` variable. `MouseArea` supports a position and a
size or `anchors.fill: parent`, `preventStealing`, `pressAndHoldInterval`,
`acceptedButtons` (default left button or `Qt.AllButtons`), `hoverEnabled`, and
`Drag` to a `Rectangle`. Drag defaults to both axes; each enabled axis requires
constant minimum and maximum bounds.

`MouseArea` handlers support `onEntered`, `onExited`, `onPressed`,
`onReleased`, `onClicked`, `onDoubleClicked`, `onPressAndHold`, `onCanceled` and
`onPositionChanged` (while the finger is down); `Text`
supports `onTextChanged`. `onEntered`, `onExited` and `onTextChanged` do not
take a mouse event argument. Handler bodies are compiled to C from a bounded
JavaScript subset (expressions, assignments, local declarations and `if`).
Local declarations may not shadow QML object ids.
Mouse input fields, supported Qt button/modifier constants, text slots,
`containsPress`, and `mapToItem` are type-checked by the host compiler. Text
labels may be literal strings; mutable labels use stable Runtime string slots.
Handlers may read and assign `id.visible` as a boolean. Initial visibility
defaults to true and accepts a boolean literal or a [binding](#properties-and-bindings). Hiding a parent also hides its
children. Interactive `Rectangle`, `Item` and `Image` nodes accept literal opacity from zero through one
and the existing `containsPress` binding. A transparent visible item can still
receive pointer events.

An identified root can declare application signals with up to eight `int` or
`bool` parameters. A handler can
emit one with a standalone call qualified by the root id, as in this example:

```qml
Rectangle {
    id: panel
    width: 200; height: 100
    signal refreshRequested()
    MouseArea { anchors.fill: parent; onClicked: panel.refreshRequested() }
}
```

The compiler resolves the name at build time. The application receives the
signal through its Runtime signal handler. `console.log()` uses the separate
diagnostic callback. Signal names must be unique within the supported scene
namespace. The application reads the arguments with `eqml_ui_argument()`. A signal
has no return value.

Identified `Rectangle`, `Item` and `Image` nodes also support `x` and `y` reads
and assignments in handlers. `+=` uses checked signed 32-bit arithmetic. An axis with no anchor
updates immediately; `Behavior on x` or `Behavior on y` accepts only
`NumberAnimation` with `duration` and an optional `easing.type`, and animates
assignments to that axis. Coordinate writes to an anchored axis and behaviors on
anchored axes are rejected.

### Properties and bindings

The root can have `int`, `bool`, `string` and `color` properties. The application
and the handlers write them, and all expressions that use them follow:

```qml
Rectangle {
    id: panel
    property int volume: 40
    property bool muted: false
    property string place
    Text { text: panel.muted ? qsTr("Quiet") : qsTr("Volume %1 %").arg(panel.volume) }
    Rectangle { height: 8; width: Math.round(panel.volume * 384 / 100); radius: 4 }
    Text { text: panel.place; visible: panel.place != "" }
    MouseArea { id: area; onClicked: panel.muted = !panel.muted }
    Rectangle { color: area.containsPress ? "white" : "gray" }
}
```

An expression can be the value of `text`, `visible`, `color`, `x`, `y`, `width` and
`height` (an `Image` has the size of its file, and a `Text` can have a `width`). It
can use the properties of the root, `pressed` and `containsPress` of an area,
`contentY` and `visibleArea` of a flickable, `x`, `y`, `width`, `height` and
`visible` of any object with an id, the size of the `parent`, `qsTr()`,
`Qt.uiLanguage`, `arg()`, the usual operators, `? :`, `Math.min()` and `Math.max()`.
Coordinates are full pixels, so write a division as `Math.round(a / b)` or
`Math.floor(a / b)`. As in Qt, `visible` of an object is false while one of its
parents is hidden. The compiler refuses a place, a size or a visibility that needs
its own result. A binding with a place also follows an animation. A handler cannot
assign what has a binding. An expression can continue on the next line after or
before an operator.

A `readonly property` of the root is a constant, which costs nothing on the
target. Use it for colors and for the numbers of pages.

### Columns, rows and lists

`Column`, `Row` and `Grid` place their children with an optional `spacing`. A `Grid`
has at most 32 `columns`, and gives each column and each row its largest size. As in
Qt, a hidden child takes no place, and the parent takes the size of its children.

```qml
Flickable {
    id: list
    width: 480; height: 396
    clip: true; boundsBehavior: Flickable.StopAtBounds
    contentHeight: column.height + 16
    Column {
        id: column; spacing: 10
        Repeater { model: 5; MenuRow { title: qsTr("Row"); onClicked: panel.open(index) } }
    }
}
Rectangle {	// the scroll bar
    x: 470; width: 4; visible: list.visibleArea.heightRatio < 1
    y: Math.round(list.visibleArea.yPosition * 396); height: Math.round(list.visibleArea.heightRatio * 396)
}
```

A `Flickable` moves only up and down. `boundsBehavior: Flickable.StopAtBounds` is
necessary, because the content does not go over its end, and without this line the
same file would do that in Qt. `contentHeight` is a number, or the height of an
object, also with a number. A handler can assign `contentY`. `clip: true` also
works for a `Rectangle` and an `Item`.

A `Repeater` makes one copy of its object for each row during the compilation. Its
`model` is a constant number, or a list of constants such as `[qsTr("One"),
qsTr("Two")]`. The object can use `index` and `modelData`. A list with a changing
number of rows has a `model` with the largest number, such as `Math.min(panel.count,
24)`. The program contains 24 rows, and shows those that exist. As in Qt, the first
rows keep their objects when the number changes. A `ListView` is the same as a
`Flickable` with a `Column` and a `Repeater`, and has the fields of these three.

### Components

An object can come from a file in the same directory: `MenuRow { }` is
`MenuRow.qml`. The file can have properties (`int`, `bool`, `string`, `color`, `var`
for a list, `required`, `readonly`), signals, and
`default property alias content: ID.data` for the place of the objects in an
instance:

```qml
// MenuRow.qml
import QtQuick
Rectangle {
    id: row
    property string title
    signal clicked()
    width: 424; height: 76; radius: 18
    Text { x: 64; y: 15; text: row.title }
    MouseArea { anchors.fill: parent; onClicked: row.clicked() }
}
```

The compiler puts the objects of the file into the scene, and the values of the
instance into the expressions. Thus an instance costs no more than its objects, but
nothing can change its properties later: give it an expression with a property of
the root. A value cannot use
`parent`, because it goes to other objects: use an id. The root of a component can be
another component. A component cannot have
handlers for its own signals or functions. The context of its `qsTr()` is the name of
its file, as for `lupdate`. The messages of the compiler have the name of the file.

### Declared animations

A nested `Rectangle`, `Item` or `Image` can declare one animation for each of
`x`, `y` and `opacity`. It starts with the scene and needs no handler:

```qml
Image {
    source: "planet.png"
    SequentialAnimation on y {
        loops: Animation.Infinite
        NumberAnimation { to: 40; duration: 900; easing.type: Easing.InOutSine }
        PauseAnimation { duration: 200 }
        NumberAnimation { to: 90; duration: 900; easing.type: Easing.InOutSine }
    }
    NumberAnimation on opacity { from: 0.3; to: 1; duration: 1500; loops: Animation.Infinite }
}
```

`to` and `duration` are required. `from` is permitted in a `NumberAnimation` on a
property and in the first object of a `SequentialAnimation`. `loops` is a
positive integer or `Animation.Infinite`. `easing.type` accepts `Linear`,
`InQuad`, `OutQuad`, `InOutQuad`, `InCubic`, `OutCubic`, `InOutCubic`, `InSine`,
`OutSine`, `InOutSine`, `InBack`, `OutBack`, `InBounce` and `OutBounce`. The
compiler refuses a `Behavior`, an anchor, a drag or an assignment for a property
that has such an animation. Other animation types are outside this profile. A
scene with a declared animation is interactive, also without a `MouseArea`. The
animation of a hidden object needs no processor time, and continues at the place of
the current time when the object is visible again.

## Fonts

A `FontLoader` in the root gives a TTF or OTF file to the scene. A `Text` selects
it by the name of its family or by the id of the loader:

```qml
FontLoader { id: inter; source: "fonts/Inter.ttf" }
Text {
    text: qsTr("Volume")
    font { family: inter.name; pixelSize: 21; weight: Font.DemiBold }
}
```

Give the FreeType library of the host tools to the compiler, and the TS files if
the scene has translations:

```sh
"$HOST_PREFIX/bin/python3.15" scripts/qml-compile.py Panel.qml -o panel.c \
    --freetype "$HOST_PREFIX/lib/libfreetype.so" \
    --harfbuzz "$HOST_PREFIX/lib/libharfbuzz.so" --ts i18n/panel_ru.ts
```

The compiler draws the glyphs of each size and style, and the target gets them
with 16 shades for a pixel. The file itself does not go to the target. A label
that does not change gets only the letters of its text and of its translations. A
label that a handler or the application can change gets ASCII, the Russian
letters, usual signs, and all letters of the TS files. The Runtime draws `?` for
another letter.

A variable font needs one file for all weights: `font.weight` sets its axis
`wght`, and `font.variableAxes: { "opsz": 21 }` sets others. For a font without
this axis load the file with the weight. There is no artificial bold or italic.
The lines have the height of Qt Quick. With `--harfbuzz` the compiler also stores
the kerning, so that the letters have the places that HarfBuzz gives in Qt. The
Runtime has no ligatures and no other forms of a letter. With a
`lineHeight` below 1 the last line keeps its full height.

The application can use the fonts for its own pictures with `eqml_text_draw()`:
a `Text` with an id and without a text is in
`eqml_panel.program->nodes[eqml_panel_node_ID].layout.font`.

## Translations

Use the tools of Qt. `qsTr("Start")` and `qsTr("Off", "lamp")` mark the texts in
the QML file, `lupdate` collects them into one TS file for each language, and
Qt Linguist or a text editor changes these files:

```sh
lupdate Panel.qml panel.c -source-language en -target-language ru -ts i18n/panel_ru.ts
"$HOST_PREFIX/bin/python3.15" scripts/qml-translate.py i18n/panel_ru.ts \
    --name panel -o panel-ts.c --header panel-ts.h
```

`qml-translate.py` has the work of `lrelease`, but the result is C, as in Qt for
MCUs, because the target has no loader of QM files. A message without a
translation shows its source. Unfinished translations are included, and vanished
ones are not. `--check-printf` refuses a translation with other `printf()`
conversions than its source. It does not know conversions with a position, for
example `%1$s`, or with a space flag.

If a translation is not correct for a label, the label shows its source.

The application selects the language. The name is that of the TS file:

```c
eqml_set_language(&eqml_panel_translations, "ru");	/* NULL: the sources */
eqml_ui_retranslate(ui);				/* for a running UI */
```

The second call changes the labels that use `qsTr()`. As in Qt, a label
that a handler or the application has assigned keeps its text. For the texts in
the C code use `eqml_translate()`, which works as `QCoreApplication::translate()`.
`lupdate` finds its texts if the program calls it by the name `translate`:

```c
#define translate(context, text) eqml_translate(context, text, NULL)
#define QT_TRANSLATE_NOOP(context, text) text
```

The context of a QML file is its name without the suffix.
`qsTranslate("Panel", "Start")` uses another one. The argument of `qsTr()` must be a
literal. For a value in a text use `arg()`: `qsTr("%1 of %2").arg(a).arg(b)`.

The third argument is the number for `%n`, and selects the plural form: `qsTr("%n
file(s)", "", panel.count)`. The TS file has the forms, and the compiler knows the
rules of Qt Linguist for many European and East Asian languages. Without a
translation the text is the source, also for one. `qsTrId("panel-start")` finds a
message by its id, and shows the id if there is no translation. `Qt.uiLanguage` is
the name of the selected language, or an empty text for the sources. An assignment
in a handler selects another one and shows it: `onClicked: Qt.uiLanguage = "ru"`.

Unsupported QML or JavaScript constructs fail with a source location instead
of being emitted as target code.

The compiler reports unsupported constructs with file, line and column. This
profile is an independently implemented subset. Full Qt Quick, Qt Quick
Ultralite and their platform toolchains remain separate application targets.
Measure the linked executable, resident memory and framebuffer separately.

Regenerate scene C from the original QML after changing the scene ABI. Static
scenes emit a flat list in final paint order, allowing RGB565 scanlines to be
rendered without a scene-tree walk. Interactive scenes retain the bounded node
tree needed for hit-testing, anchors and input dispatch.

## Local PNG images

A nested `Image` loads a double-quoted local `source` relative to the QML
file. Supply `--pngtopam "$HOST_PREFIX/bin/pngtopam"` when compiling images.
The host compiler decodes 8-bit RGB and RGBA PNGs once per distinct file,
embeds RGB565 pixels and includes an 8-bit alpha plane when needed. A scene
can reference up to 1,048,576 distinct image pixels, with up to 4,096 per
axis. Each image uses its intrinsic dimensions and explicit x/y placement.
Interactive handlers can switch its visibility and compare integer values
with `<`, `<=`, `>`, and `>=`. The target reads the linked data directly.
`--pack-images` packs the rows of images with at most 256 RGB565 colors. Images
with few colors become much smaller, but the CPU draws them slower. A display
with a pixel processor unpacks them one time.
