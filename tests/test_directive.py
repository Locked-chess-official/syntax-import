import unittest

from syntax_import import DirectiveError, parse_directive


def parse(src):
    return parse_directive(src, "t.spy")


class DirectiveTests(unittest.TestCase):
    def test_no_directive(self):
        d, text = parse("x = 1\n")
        self.assertIsNone(d)
        self.assertEqual(text, "x = 1\n")

    def test_first_line(self):
        d, text = parse("syntax import a.b\nx = 1\n")
        self.assertEqual((d.module_name, d.lineno), ("a.b", 1)) # type: ignore
        self.assertEqual(text, "\nx = 1\n")  # directive line blanked, line count unchanged

    def test_after_comments_shebang_and_blank_lines(self):
        src = "#!/usr/bin/env python\n# -*- coding: utf-8 -*-\n\n# comment\nsyntax import m  # trailing comment\nx = 1\n"
        d, text = parse(src)
        self.assertEqual((d.module_name, d.lineno), ("m", 5)) # type: ignore
        self.assertEqual(text.splitlines()[4], "")
        self.assertEqual(len(text.splitlines()), len(src.splitlines()))

    def test_after_docstring(self):
        d, _ = parse('"""module doc\nmulti-line"""\n# c\nsyntax import m\nfrom __future__ import annotations\n')
        self.assertEqual((d.module_name, d.lineno), ("m", 4)) # type: ignore

    def test_backslash_continuation(self):
        d, text = parse("syntax import \\\n    pkg.mod\nx = 1\n")
        self.assertEqual((d.module_name, d.lineno, d.end_lineno), ("pkg.mod", 1, 2)) # type: ignore
        self.assertEqual(text, "\n\nx = 1\n")

    def assertDirectiveError(self, src, lineno, fragment):
        with self.assertRaises(DirectiveError) as cm:
            parse(src)
        self.assertIsInstance(cm.exception, SyntaxError)
        self.assertEqual(cm.exception.filename, "t.spy")
        self.assertEqual(cm.exception.lineno, lineno)
        self.assertIn(fragment, cm.exception.msg)

    def test_after_code(self):
        self.assertDirectiveError("x = 1\nsyntax import m\n", 2, "top of the file")

    def test_after_second_string(self):
        self.assertDirectiveError('"""doc"""\n"another"\nsyntax import m\n', 3, "top of the file")

    def test_after_future(self):
        self.assertDirectiveError("from __future__ import annotations\nsyntax import m\n", 2, "__future__")

    def test_duplicate(self):
        self.assertDirectiveError("syntax import a\nx = 1\nsyntax import b\n", 3, "only one")

    def test_duplicate_adjacent(self):
        self.assertDirectiveError("syntax import a\nsyntax import b\n", 2, "only one")

    def test_indented(self):
        self.assertDirectiveError("if True:\n    syntax import m\n", 2, "top of the file")

    def test_multiple_modules_in_one_directive(self):
        self.assertDirectiveError("syntax import a, b\n", 1, "composite syntax module")

    def test_invalid_form(self):
        self.assertDirectiveError("syntax import a.(b)\n", 1, "invalid")
        self.assertDirectiveError("syntax import\n", 1, "invalid")

    def test_directive_text_inside_string_is_ignored(self):
        d, _ = parse('syntax import m\ns = """\nsyntax import other\n"""\n')
        self.assertEqual(d.module_name, "m") # type: ignore

    def test_untokenizable_custom_syntax_still_checked(self):
        # an unclosed triple quote breaks tokenize; the duplicate is still found by the line scan
        src = "syntax import a\nx = 1\nsyntax import b\ns = '''\n"
        self.assertDirectiveError(src, 3, "only one")
        d, _ = parse("syntax import a\ns = '''\n")
        self.assertEqual(d.module_name, "a") # type: ignore

    def test_plain_identifier_named_syntax_is_fine(self):
        d, _ = parse("syntax = 1\nprint(syntax)\n")
        self.assertIsNone(d)


if __name__ == "__main__":
    unittest.main()
