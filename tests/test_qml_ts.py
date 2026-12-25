# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from emberbsd_sdk.qml import QmlError
from emberbsd_sdk.qml_ts import compile_translations, read_ts


def ts(messages, language="ru"):
    return f"""<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE TS>
<TS version="2.1" language="{language}">
<context>
    <name>Main</name>
{messages}
</context>
</TS>
""".encode()


def message(source, translation, state="", note="", attributes=""):
    comment = f"<comment>{note}</comment>" if note else ""
    kind = f' type="{state}"' if state else ""
    return f"<message{attributes}><source>{source}</source>{comment}<translation{kind}>{translation}</translation></message>"


class TranslationTest(unittest.TestCase):
    def test_messages_are_sorted_and_missing_ones_are_null(self):
        russian = read_ts(ts(message("Start", "Старт") + message("Off", "Нет") + message("Off", "Погашена", note="lamp") +
                             message("Old", "Старое", "vanished") + message("New", "", "unfinished")))
        german = read_ts(ts(message("Off", "Aus &lt;1&gt;\n?", "unfinished"), "de_DE"))
        self.assertEqual(russian[0], "ru")
        source, header = compile_translations([russian, german], "panel")
        self.assertLess(source.index('"Main", "New"'), source.index('"Main", "Off", NULL'))
        self.assertLess(source.index('"Main", "Off", NULL'), source.index('"Main", "Off", "lamp"'))
        self.assertLess(source.index('"Main", "Off", "lamp"'), source.index('"Main", "Start"'))
        self.assertNotIn("Old", source)
        self.assertIn('/* ru */\n    NULL,\n    "Нет",\n    "Погашена",\n    "Старт",', source)
        self.assertIn('/* de_DE */\n    NULL,\n    "Aus <1>\\n\\?",\n    NULL,\n    NULL,', source)
        self.assertIn("messages, 4, languages, 2", source)
        self.assertIn("extern const struct eqml_translations eqml_panel_translations;", header)

    def test_printf_conversions(self):
        good = ts(message("%d %%, %s", "%d %% и %s"))
        read_ts(good, True)
        bad = ts(message("%d of %s", "%s из %d"))
        read_ts(bad)
        with self.assertRaisesRegex(QmlError, "needs exactly %d %s"):
            read_ts(bad, True)

        for text in ("%d %n", "%d %*d", "%d %a", "%d %Lf", "%d %", "% d"):
            with self.subTest(text=text), self.assertRaisesRegex(QmlError, "needs exactly %d$"):
                read_ts(ts(message("%d", text)), True)
        read_ts(ts(message("50% done", "готово 50 %")), True)

    def test_refusals(self):
        for data, reason in [(b"<TS", "not XML"), (ts("", ""), "language"),
                             (ts(message("%n", "", attributes=' numerus="yes"')), "plural"),
                             (ts(message("a", "b", attributes=' id="x"')), "with an id"),
                             (ts(message("a", "b") + message("a", "c")), "two messages"),
                             (ts(message("a", '<byte value="x1"/>')), "byte"),
                             (ts(message('a<byte value="x9"/>', "b")), "byte")]:
            with self.subTest(reason=reason), self.assertRaisesRegex(QmlError, reason):
                read_ts(data)
        with self.assertRaisesRegex(QmlError, "same language"):
            compile_translations([read_ts(ts("")), read_ts(ts(""))])

    def test_cli(self):
        with tempfile.TemporaryDirectory() as work:
            file, output, header = (Path(work) / name for name in ("app_ru.ts", "ts.c", "ts.h"))
            args = [sys.executable, "-B", str(ROOT / "scripts/qml-translate.py"), str(file), "-o", str(output),
                    "--header", str(header)]
            file.write_bytes(ts(message("Start", "Старт")))
            subprocess.run(args, check=True)
            self.assertIn("Старт", output.read_text(encoding="utf-8"))
            saved = output.read_bytes()
            file.write_bytes(b"<TS")
            result = subprocess.run(args, capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn("app_ru.ts:", result.stderr)
            self.assertEqual(output.read_bytes(), saved)


if __name__ == "__main__":
    unittest.main()
