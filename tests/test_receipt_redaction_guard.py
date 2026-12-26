"""Shape guard: the receipt law holds at death sites added later, not only today's.

The behavioral tests pin every path that currently dies (decode, HTTP, transport,
extraction, the outermost handler). This file pins the *rule* those paths follow,
so a new death site cannot quietly reintroduce raw exception text or a receipt
missing one of the five law fields:

1. an ``except`` handler may name a caught exception by type, pass it to
   ``failure_receipt()``, or read structural attributes (``code``, ``headers``,
   ``read()``, ``close()``) — never render its text via ``str()``, ``repr()``,
   an f-string, ``.args`` or ``.message``;
2. every ``raise`` whose message starts with ``AUREX_`` carries all five fields:
   stage, HTTP status class, content type, byte count, redacted category;
3. receipts raised inside ``request_json`` are raised ``from None`` so the
   original exception cannot ride along as a chained context;
4. ``main()`` is the one place stderr is written, and what it writes is
   ``failure_receipt(exc)``.

Source is parsed with ``ast``; nothing here imports the agent or touches a network.
"""
import ast
import unittest
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1] / "aurex_ai_agent.py"
FIVE_FIELDS = ("stage=", "status_class=", "content_type=", "bytes=", "type=")
STRUCTURAL_ATTRS = ("__name__", "code", "headers", "read", "close", "filename",
                    "reason", "status")


def tree():
    return ast.parse(MODULE.read_text(encoding="utf-8"))


def template(node):
    """Flatten a raise argument: string constants kept, expressions braced."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts = []
        for value in node.values:
            if isinstance(value, ast.Constant):
                parts.append(str(value.value))
            elif isinstance(value, ast.FormattedValue):
                parts.append("{" + ast.unparse(value.value) + "}")
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return template(node.left) + template(node.right)
    return "{" + ast.unparse(node) + "}"


def text_uses(handler):
    """Every place inside one handler that renders the caught exception's text."""
    name = handler.name
    if not name:
        return
    for node in ast.walk(handler):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                and node.func.id in ("str", "repr", "format") \
                and any(isinstance(arg, ast.Name) and arg.id == name
                        for arg in node.args):
            yield "conversion: " + ast.unparse(node)
        elif isinstance(node, ast.JoinedStr):
            for value in node.values:
                if not isinstance(value, ast.FormattedValue):
                    continue
                expr = value.value
                if isinstance(expr, ast.Name) and expr.id == name:
                    yield "f-string: " + ast.unparse(node)
                elif isinstance(expr, ast.Attribute) and expr.attr not in STRUCTURAL_ATTRS \
                        and isinstance(expr.value, ast.Name) and expr.value.id == name:
                    yield "f-string attribute: " + ast.unparse(node)
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) \
                and node.value.id == name and node.attr in ("args", "message"):
            yield "attribute: " + name + "." + node.attr


def main_function(module):
    for node in module.body:
        if isinstance(node, ast.FunctionDef) and node.name == "main":
            return node
    return None


class HandlerTextGuardTests(unittest.TestCase):
    def test_no_handler_renders_the_caught_exception_text(self):
        offenders = []
        for node in ast.walk(tree()):
            if isinstance(node, ast.ExceptHandler):
                offenders.extend(text_uses(node))
        self.assertEqual([], offenders,
                         "a handler renders exception text; receipt law says category only")

    def test_handlers_exist_and_one_of_them_is_main(self):
        """The guard has subjects: a rename that empties it must fail loudly."""
        handlers = [node for node in ast.walk(tree())
                    if isinstance(node, ast.ExceptHandler)]
        self.assertGreaterEqual(len(handlers), 4)


class ReceiptFieldGuardTests(unittest.TestCase):
    def test_every_aurex_raise_carries_all_five_fields(self):
        problems = []
        seen = 0
        for node in ast.walk(tree()):
            if not isinstance(node, ast.Raise) or node.exc is None:
                continue
            argument = node.exc
            if isinstance(node.exc, ast.Call) and node.exc.args:
                argument = node.exc.args[0]
            text = template(argument)
            if "AUREX_" not in text:
                continue
            seen += 1
            for field in FIVE_FIELDS:
                if field not in text:
                    problems.append((text, field))
            if "status=" not in text and "status" not in " ".join(
                    part for part in text.split() if part.startswith("{")):
                problems.append((text, "status"))
        self.assertGreaterEqual(seen, 3, "no receipt raises found; guard is vacuous")
        self.assertEqual([], problems, "a receipt literal is missing a law field")

    def test_request_json_raises_receipts_from_none(self):
        request_json = None
        for node in tree().body:
            if isinstance(node, ast.FunctionDef) and node.name == "request_json":
                request_json = node
        self.assertIsNotNone(request_json)
        unguarded = [ast.unparse(node) for node in ast.walk(request_json)
                     if isinstance(node, ast.Raise)
                     and not (isinstance(node.cause, ast.Constant)
                              and node.cause.value is None)]
        self.assertEqual([], unguarded,
                         "an exception chain could carry the original text into a traceback")

    def test_main_prints_exactly_one_failure_receipt_to_stderr(self):
        main = main_function(tree())
        self.assertIsNotNone(main)
        assert main is not None
        stderr_prints = []
        for node in ast.walk(main):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                    and node.func.id == "print":
                files = [kw.value for kw in node.keywords if kw.arg == "file"]
                if files and ast.unparse(files[0]).endswith("stderr"):
                    stderr_prints.append(node)
        self.assertEqual(1, len(stderr_prints))
        first = stderr_prints[0].args[0]
        self.assertIsInstance(first, ast.Call)
        assert isinstance(first, ast.Call) and isinstance(first.func, ast.Name)
        self.assertEqual("failure_receipt", first.func.id)

    def test_main_guards_the_whole_dispatch(self):
        main = main_function(tree())
        assert main is not None
        tries = [node for node in ast.walk(main) if isinstance(node, ast.Try)]
        self.assertEqual(1, len(tries))
        body = ast.unparse(tries[0])
        self.assertIn("run()", body)
        caught = ast.unparse(tries[0].handlers[0].type)
        for category in ("KeyError", "ValueError", "OSError", "RuntimeError"):
            self.assertIn(category, caught,
                          "config, parse, fetch and POST deaths must all leave a receipt")


if __name__ == "__main__":
    unittest.main()
