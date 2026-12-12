import unittest

from syntax_import import (
    INJECT_VARIABLE, install_import_hook, new_context, run_file, run_source, transform, uninstall_import_hook,
)

from .helpers import TempModulesMixin

# writes into the inject dict under its own module name, keeps private data under context[__name__]
WRITER = '''
def text_editor(text, original_text, context):
    context.setdefault(__name__, {})["seen"] = True
    context["__all__"]["__inject__"].setdefault(__name__, {})["answer"] = 42
    context["__all__"]["__inject__"]["flat"] = "also allowed"
    return text, None

def ast_editor(tree, line_map, context):
    assert context[__name__]["seen"]        # same context in both stages
    context["__all__"]["__inject__"][__name__]["ast"] = True
    return tree
'''


class ContextTests(TempModulesMixin):
    def test_variable_name(self):
        self.assertEqual(INJECT_VARIABLE, "__syntax_import_variables__")

    def test_new_context_layout(self):
        self.assertEqual(new_context(), {"__all__": {"__inject__": {}}})

    def test_inject_dict_is_injected_as_variable(self):
        self.write("writer.py", WRITER)
        res = transform("syntax import writer\nv = __syntax_import_variables__\n", "w.spy")
        # private data is under the module's own name, public data under "__all__"
        self.assertEqual(set(res.context), {"__all__", "writer"})
        inject = res.context["__all__"]["__inject__"]
        self.assertEqual(inject, {"writer": {"answer": 42, "ast": True}, "flat": "also allowed"})
        ns = run_source("syntax import writer\nv = __syntax_import_variables__\n", "w.spy")
        self.assertEqual(ns["__syntax_import_variables__"]["writer"], {"answer": 42, "ast": True})
        self.assertIs(ns["v"], ns["__syntax_import_variables__"])

    def test_injected_object_is_the_context_dict(self):
        self.write("writer.py", WRITER)
        from syntax_import import exec_transformed
        res = transform("syntax import writer\n", "w.spy")
        ns = exec_transformed(res)
        self.assertIs(ns[INJECT_VARIABLE], res.context["__all__"]["__inject__"])

    def test_plain_file_gets_nothing_injected(self):
        ns = run_source("x = 1\n", "p.spy")
        self.assertNotIn(INJECT_VARIABLE, ns)

    def test_delegated_modules_share_one_inject_dict(self):
        self.write("writer.py", WRITER)
        self.write("second.py", '''
def text_editor(text, original_text, context):
    inj = context["__all__"]["__inject__"]
    inj.setdefault(__name__, {})["peer_saw_writer"] = "writer" in inj
    return text, None
def ast_editor(tree, line_map, context):
    return tree
''')
        self.write("duo.py", '''
from syntax_import import make_composite
text_editor, ast_editor = make_composite("writer", "second")
''')
        self.write("outer.py", '''
from syntax_import import make_composite
text_editor, ast_editor = make_composite("duo")
''')
        for top in ("duo", "outer"):
            with self.subTest(top=top):
                ns = run_source("syntax import %s\n" % top, "d.spy")
                inj = ns[INJECT_VARIABLE]
                self.assertEqual(inj["writer"], {"answer": 42, "ast": True})
                self.assertEqual(inj["second"], {"peer_saw_writer": True})

    def test_delegation_bookkeeping_lives_in_all(self):
        self.write("writer.py", WRITER)
        self.write("duo.py", '''
from syntax_import import make_composite
text_editor, ast_editor = make_composite("writer")
''')
        res = transform("syntax import duo\n", "d.spy")
        self.assertEqual(set(res.context), {"__all__"})
        self.assertIn("delegation", res.context["__all__"])
        self.assertIn("shared", res.context["__all__"])

    def test_import_hook_injects(self):
        self.write("writer.py", WRITER)
        self.write("modx.spy", "syntax import writer\nvars_ = __syntax_import_variables__\n")
        finder = install_import_hook()
        try:
            import modx  # type: ignore
        finally:
            uninstall_import_hook(finder)
        self.assertEqual(modx.vars_["writer"]["answer"], 42)

    def test_run_file(self):
        self.write("writer.py", WRITER)
        path = self.write("f.spy", "syntax import writer\nanswer = __syntax_import_variables__['writer']['answer']\n")
        self.assertEqual(run_file(path)["answer"], 42)

    def test_pipe_example_follows_the_convention(self):
        name = "syntax_import.examples.pipe"
        res = transform("syntax import %s\nx = [3, 1] |> sorted\ny = x\n    |> len\n" % name, "p.spy")
        self.assertEqual(res.context[name]["marker"], "__pipe__")
        self.assertNotIn("pipe_marker", res.context)
        ns = run_source("syntax import %s\nx = [3, 1] |> sorted\ny = x\n    |> len\n" % name, "p.spy")
        self.assertEqual(ns[INJECT_VARIABLE][name]["stats"], {"pipes": 2, "joined_lines": 1})
        self.assertEqual(ns["y"], 2)

    def test_combo_example_keeps_pipe_data_under_pipe_name(self):
        res = transform("syntax import syntax_import.examples.combo\nx = [1] |> len\n", "c.spy")
        stats = res.context["__all__"]["__inject__"]["syntax_import.examples.pipe"]["stats"]
        self.assertEqual(stats["pipes"], 1)
        shared = res.context["__all__"]["shared"]["syntax_import.examples.combo"]
        self.assertEqual(shared["trace"], ["syntax_import.examples.pipe", "syntax_import.examples.unless"])


if __name__ == "__main__":
    unittest.main()
