# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Compile the TS files of Qt Linguist to C tables, as lrelease makes QM files."""
import re
from xml.etree import ElementTree

from emberbsd_sdk.qml import QmlError
from emberbsd_sdk.qml_script import c_string

# %d and its relatives in a text for printf(). In a normal text a space can come
# after a percent sign, so the space flag does not count.
CONVERSION = re.compile(r"%[-+#0]*(?:\*|[0-9]*)(?:\.(?:\*|[0-9]*))?(?:hh|h|ll|l|j|z|t|L)?[diouxXaAeEfFgGcspn%]")


# How many forms a message with a number has in a language, and the form for n, as
# in Qt Linguist.
ONE, TWO, FEW = (1, "0"), (2, "n != 1"), (2, "n > 1")
SLAVIC = (3, "n % 10 == 1 && n % 100 != 11 ? 0 : n % 10 >= 2 && n % 10 <= 4 && (n % 100 < 10 || n % 100 >= 20) ? 1 : 2")
PLURALS = {**dict.fromkeys(("ja", "ko", "zh", "vi", "th", "id", "ms", "hu", "tr", "fa"), ONE),
           **dict.fromkeys(("en", "de", "nl", "sv", "da", "nb", "nn", "fi", "et", "it", "es", "pt_PT", "el", "bg", "ca",
                            "eu", "gl", "sq", "he", "hi", "ka"), TWO),
           **dict.fromkeys(("fr", "pt", "hy"), FEW),
           **dict.fromkeys(("ru", "uk", "be", "sr", "hr", "bs"), SLAVIC),
           **dict.fromkeys(("cs", "sk"), (3, "n == 1 ? 0 : n >= 2 && n <= 4 ? 1 : 2")),
           "pl": (3, "n == 1 ? 0 : n % 10 >= 2 && n % 10 <= 4 && (n % 100 < 10 || n % 100 >= 20) ? 1 : 2"),
           "ro": (3, "n == 1 ? 0 : n == 0 || (n % 100 >= 1 && n % 100 <= 19) ? 1 : 2"),
           "sl": (4, "n % 100 == 1 ? 0 : n % 100 == 2 ? 1 : n % 100 == 3 || n % 100 == 4 ? 2 : 3"),
           "lt": (3, "n % 10 == 1 && n % 100 != 11 ? 0 : n % 10 != 0 && (n % 100 < 10 || n % 100 > 19) ? 1 : 2"),
           "lv": (3, "n % 10 == 1 && n % 100 != 11 ? 0 : n != 0 ? 1 : 2"),
           "is": (2, "n % 10 != 1 || n % 100 == 11"),
           "ga": (3, "n == 1 ? 0 : n == 2 ? 1 : 2")}


def plural(language):
    language = language.replace("-", "_")
    return PLURALS.get(language) or PLURALS.get(language.split("_")[0])


def conversions(text):
    return CONVERSION.findall(text)


def _same_format(source, text):
    """Report if printf() can have the translation in place of the source."""
    if conversions(text) != conversions(source):
        return False
    return not conversions(source) or "%" not in CONVERSION.sub("", text)


def _text(element, where):
    if element is None:
        return ""
    if len(element):
        raise QmlError(f"{where}: <{element[0].tag}> is unsupported")
    return element.text or ""


def read_ts(data, check_printf=False):
    """Return the language and {(source, context, disambiguation): text}.

    A message with an id has the id as its source and the context "". The forms of
    a message with a number are one text with zeros between them.
    """
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError as error:
        raise QmlError(f"{error.position[0]}:{error.position[1] + 1}: this is not XML") from None
    language = root.get("language", "")
    if root.tag != "TS" or not re.fullmatch(r"[A-Za-z]{2,3}([_-][A-Za-z0-9]+)*", language):
        raise QmlError("1:1: expected <TS> with a language, for example \"ru\"")
    messages = {}
    for context in root.iter("context"):
        name = context.findtext("name", "")
        for message in context.iter("message"):
            where = f"{name}: {message.findtext('source', '')!r}"
            source, note = (_text(message.find(tag), where) for tag in ("source", "comment"))
            translation = message.find("translation")
            state = "" if translation is None else translation.get("type", "")
            if state in ("obsolete", "vanished"):
                continue
            if message.get("numerus") == "yes":
                rule = plural(language)
                if rule is None:
                    raise QmlError(f"{where}: the plural forms of {language} are not known")
                forms = [] if translation is None else [_text(form, where) for form in translation.iter("numerusform")]
                if any(forms) and (len(forms) != rule[0] or not all(forms)):
                    raise QmlError(f"{where}: {language} needs {rule[0]} plural forms")
                text = "\0".join(forms) if any(forms) else ""
            else:
                text = _text(translation, where)
            key = source, name, note
            if message.get("id") is not None:
                key = message.get("id"), "", ""
            if key in messages:
                raise QmlError(f"{where}: there are two messages")
            # printf() with other conversions than the program has is an error in C.
            if check_printf and text and message.get("numerus") != "yes" and not _same_format(source, text):
                raise QmlError(f"{where}: the translation needs exactly "
                               f"{' '.join(conversions(source)) or 'no conversion'}")
            messages[key] = text or None
    return language, messages


def compile_translations(files, name="app"):
    """Return a C99 translation unit and its header. A file is (language, messages)."""
    if not re.fullmatch(r"[a-z][A-Za-z0-9_]*", name):
        raise QmlError("the name must begin with a lowercase ASCII letter and contain only identifier characters")
    languages = [language for language, _ in files]
    if len(set(languages)) != len(languages):
        raise QmlError("two files have the same language")
    # eqml_translate() compares bytes.
    keys = sorted({key for _, messages in files for key in messages},
                  key=lambda key: [part.encode() for part in key])
    counted = {key for _, messages in files for key, text in messages.items() if text and "\0" in text}
    lines = ["/* Generated by EmberBSD qml-translate. */", "#include <stddef.h>", "", '#include "eqml.h"', "",
             "static const struct eqml_message messages[] = {"]
    for source, context, note in keys:
        lines.append(f"    {{ {c_string(context)}, {c_string(source)}, {c_string(note) if note else 'NULL'}, "
                     f"{int((source, context, note) in counted)} }},")
    if not keys:
        lines.append("    { NULL, NULL, NULL, 0 }")
    lines += ["};", ""]
    forms = {}
    for index, (language, messages) in enumerate(files):
        lines.append(f"static const char *const texts{index}[] = {{ /* {language} */")
        texts = [messages.get(key) for key in keys] or [None]
        # A file without the forms has one text for all numbers.
        texts = [text if key not in counted or not text or "\0" in text or not plural(language) else
                 "\0".join([text] * plural(language)[0]) for key, text in zip(keys or [None], texts)]
        # The zero has three digits, because a digit can come after it.
        lines += ["    NULL," if text is None else "    " + '\\000'.join(
            c_string(form)[1:-1] for form in text.split("\0")).join('""') + "," for text in texts]
        lines += ["};", ""]
        if any(text and "\0" in text for text in texts):
            lines += ["static unsigned int", f"form{index}(uint32_t n)", "{", f"\treturn {plural(language)[1]};", "}", ""]
            forms[index] = f"form{index}"
    lines.append("static const struct eqml_language languages[] = {")
    lines += [f"    {{ {c_string(language)}, texts{index}, {forms.get(index, 'NULL')} }},"
              for index, language in enumerate(languages)]
    lines += ["};", "", f"const struct eqml_translations eqml_{name}_translations = {{",
              f"    messages, {len(keys)}, languages, {len(files)}", "};", ""]
    guard = f"EMBERBSD_QML_TRANSLATIONS_{name}_H"
    header = ["/* Generated by EmberBSD qml-translate. */", f"#ifndef {guard}", f"#define {guard}", "",
              '#include "eqml.h"', "", f"extern const struct eqml_translations eqml_{name}_translations;", "",
              f"#endif /* {guard} */", ""]
    return "\n".join(lines), "\n".join(header)
