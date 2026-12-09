import contextlib
import io
import subprocess
import sys
import tempfile
import textwrap
import tokenize
import unittest
from pathlib import Path
from unittest import mock

from git_stub import HAVE_GIT, merge_file, real_run, setUpModule, tearDownModule  # noqa: F401

from workbench.__main__ import FIXTURES, load_sources, main, parse_args
from workbench.merge import MergeError, Rename, Source, accept, carry_rename, merge, resolved

RENAME = Rename("pricing.py", "total", "subtotal", "left")


def carried(text, name="caller.py"):
    return carry_rename(RENAME, name, textwrap.dedent(text)).text


def names(text):
    tokens = tokenize.generate_tokens(io.StringIO(text).readline)
    return [token.string for token in tokens if token.type == tokenize.NAME]


def run_receipt(tree):
    proc = subprocess.run([sys.executable, "receipt.py"], cwd=tree, capture_output=True, text=True)
    return proc.returncode, proc.stdout.strip(), proc.stderr


class FixtureMerge(unittest.TestCase):
    def setUp(self):
        self.sources = load_sources(parse_args([]))
        self.result = merge(self.sources)
        self.files = {merged.name: merged for merged in self.result.files}

    def test_function_keeps_the_rename_and_the_rounding_fix(self):
        self.assertTrue(self.result.clean)
        self.assertEqual(
            self.files["pricing.py"].merged,
            "from decimal import Decimal, ROUND_HALF_UP\n"
            "\n"
            "\n"
            "def subtotal(prices):\n"
            '    value = sum(prices, Decimal("0"))\n'
            '    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)\n',
        )
        self.assertEqual(self.files["pricing.py"].marks["merged"], {3: "left", 5: "right"})

    def test_rename_is_carried_into_the_receipt(self):
        self.assertEqual(self.result.renames, [RENAME])
        receipt = self.files["receipt.py"]
        before = receipt.source.base.splitlines()
        after = receipt.merged.splitlines()
        self.assertIn("from pricing import total", before)
        self.assertIn("    return total(prices)", before)
        self.assertIn("from pricing import subtotal", after)
        self.assertIn("    return subtotal(prices)", after)
        changed = [index for index, (old, new) in enumerate(zip(before, after)) if old != new]
        self.assertEqual(len(before), len(after))
        self.assertEqual(receipt.marks["merged"], dict.fromkeys(changed, "carried"))
        self.assertEqual(len(changed), 2)

    def test_lookalikes_in_the_receipt_come_back_unchanged(self):
        receipt = self.files["receipt.py"]
        before = receipt.source.base.splitlines()
        after = receipt.merged.splitlines()
        for line in (
            "        self.total = total",
            '    total = Decimal("0")',
            "        total += price",
            "    return Summary(len(prices), total)",
            "def require_charge(count, total):",
            "    require_charge(summary.count, total=summary.total)",
        ):
            self.assertIn(line, before)
            self.assertIn(line, after)
        changed = [(old, new) for old, new in zip(before, after) if old != new]
        self.assertEqual(
            changed,
            [
                ("from pricing import total", "from pricing import subtotal"),
                ("    return total(prices)", "    return subtotal(prices)"),
            ],
        )
        self.assertEqual(names(receipt.source.base).count("total"), 12)
        self.assertEqual(names(receipt.merged).count("total"), 10)
        self.assertEqual(names(receipt.merged).count("subtotal"), 2)
        self.assertEqual(self.result.flags, [])

    def test_module_attribute_is_renamed_and_an_objects_own_attribute_is_not(self):
        caller = textwrap.dedent(
            """\
            from decimal import Decimal

            import pricing
            from pricing import total


            class Summary:
                def __init__(self, total):
                    self.total = total


            def receipt(prices):
                summary = Summary(total(prices))
                assert pricing.total(prices) == summary.total
                return summary.total


            if __name__ == "__main__":
                print(receipt([Decimal("1.005"), Decimal("2.10"), Decimal("0.40")]))
            """
        )
        pricing = self.sources[0]
        result = merge([pricing, Source("receipt.py", caller, caller, caller)])
        before, after = caller.splitlines(), result.files[1].merged.splitlines()
        changed = [(old, new) for old, new in zip(before, after) if old != new]
        self.assertEqual(
            changed,
            [
                ("from pricing import total", "from pricing import subtotal"),
                ("    summary = Summary(total(prices))", "    summary = Summary(subtotal(prices))"),
                (
                    "    assert pricing.total(prices) == summary.total",
                    "    assert pricing.subtotal(prices) == summary.total",
                ),
            ],
        )
        self.assertIn("    return summary.total", after)
        self.assertIn("        self.total = total", after)
        self.assertEqual(result.flags, [])
        self.assertEqual([(carried.name, carried.places) for carried in result.carried], [("receipt.py", 3)])
        with tempfile.TemporaryDirectory() as tmp:
            accept(result, tmp)
            self.assertEqual(run_receipt(tmp), (0, "3.51", ""))

    def test_receipt_adds_three_prices_before_and_after(self):
        with tempfile.TemporaryDirectory() as tmp:
            before = Path(tmp, "before")
            before.mkdir()
            for source in self.sources:
                (before / source.name).write_text(source.base)
            self.assertEqual(run_receipt(before), (0, "3.505", ""))

            written = accept(self.result, Path(tmp, "after"))
            self.assertEqual([path.name for path in written], ["pricing.py", "receipt.py"])
            self.assertEqual(run_receipt(Path(tmp, "after")), (0, "3.51", ""))

    def test_plain_text_merge_would_leave_the_receipt_broken(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "pricing.py").write_text(self.files["pricing.py"].merged)
            Path(tmp, "receipt.py").write_text(self.files["receipt.py"].source.base)
            code, _, stderr = run_receipt(tmp)
            self.assertNotEqual(code, 0)
            self.assertIn("ImportError", stderr)


class CarryRename(unittest.TestCase):
    def test_only_references_to_the_function_change(self):
        text = """\
            from pricing import total, other

            totals = [total]  # total of totals
            label = "total"


            def report(order, total=None):
                return total


            def running():
                total = 0
                return total


            def use(order):
                return order.total + total([1], total=2)
            """
        expected = """\
            from pricing import subtotal, other

            totals = [subtotal]  # total of totals
            label = "total"


            def report(order, total=None):
                return total


            def running():
                total = 0
                return total


            def use(order):
                return order.total + subtotal([1], total=2)
            """
        self.assertEqual(carried(text), textwrap.dedent(expected))

    def test_module_attribute_and_alias(self):
        self.assertEqual(
            carried("import pricing\nimport pricing as p\nx = pricing.total(a) + p.total(b)\n"),
            "import pricing\nimport pricing as p\nx = pricing.subtotal(a) + p.subtotal(b)\n",
        )
        self.assertEqual(
            carried("from pricing import total as add\nx = add(a)\n"),
            "from pricing import subtotal as add\nx = add(a)\n",
        )

    def test_unrelated_total_is_left_alone(self):
        for text in (
            "from billing import total\nx = total(a)\n",
            "def total(a):\n    return a\n\nx = total(1)\n",
            "import billing\nx = billing.total(a)\n",
        ):
            carry = carry_rename(RENAME, "caller.py", text)
            self.assertEqual((carry.text, carry.lines, carry.places, carry.flags), (text, set(), 0, []))

    def test_calls_inside_the_defining_module(self):
        text = "def subtotal(prices):\n    return 0\n\n\ndef twice(prices):\n    return 2 * total(prices)\n"
        self.assertEqual(carried(text, "pricing.py"), text.replace("total(prices)\n", "subtotal(prices)\n"))

    def test_scopes_decide_which_total_is_meant(self):
        text = """\
            from pricing import total


            class Order:
                total = 0

                def due(self, prices):
                    return total(prices) + self.total


            def nested(prices):
                def inner():
                    return total(prices)

                return inner() + sum(total for total in prices)


            def shadowed(prices):
                total = 0

                def inner():
                    return total

                return inner()


            def other_bindings(prices, files):
                for total in prices:
                    pass
                with open(files) as total:
                    pass
                return (lambda total: total)(1)


            def local_import(prices):
                from pricing import total

                return total(prices)
            """
        expected = text.replace("from pricing import total", "from pricing import subtotal")
        expected = expected.replace("return total(prices)", "return subtotal(prices)")
        carry = carry_rename(RENAME, "caller.py", textwrap.dedent(text))
        self.assertEqual(carry.text, textwrap.dedent(expected))
        self.assertEqual(carry.places, 5)
        self.assertEqual(carry.flags, [])

    def test_imported_under_another_name(self):
        self.assertEqual(
            carried("from pricing import total as total\nx = total(a)\n"),
            "from pricing import subtotal as total\nx = total(a)\n",
        )

    def test_shadowed_module_name(self):
        text = "import pricing\n\n\ndef f(pricing):\n    return pricing.total\n"
        carry = carry_rename(RENAME, "caller.py", text)
        self.assertEqual((carry.text, carry.flags), (text, []))

    def test_non_ascii_line(self):
        self.assertEqual(
            carried('from pricing import total\nx = ("\u20ac", total(a))\n'),
            'from pricing import subtotal\nx = ("\u20ac", subtotal(a))\n',
        )


GETATTR_RECEIPT = textwrap.dedent(
    """\
    from decimal import Decimal

    import pricing

    LEDGER_KEY = "pricing.total"
    HAD_OLD_NAME = hasattr(pricing, "total")


    def receipt():
        prices = [Decimal("1.005"), Decimal("2.10"), Decimal("0.40")]
        return getattr(pricing, "total")(prices)


    if __name__ == "__main__":
        print(receipt())
    """
)


class RenameOneFlag(unittest.TestCase):
    """A flagged occurrence can be renamed by hand, on its own."""

    def setUp(self):
        pricing = load_sources(parse_args([]))[0]
        self.result = merge([pricing, Source("receipt.py", GETATTR_RECEIPT, GETATTR_RECEIPT, GETATTR_RECEIPT)])
        self.flags = {flag.line: flag for flag in self.result.flags}

    def test_the_string_lookup_is_flagged_not_rewritten(self):
        self.assertEqual(self.result.files[1].merged, GETATTR_RECEIPT)
        self.assertEqual(sorted(self.flags), [5, 6, 11])
        self.assertEqual(len(self.result.flags), 3)
        self.assertEqual(self.flags[11].reason, '"total" is looked up on pricing by name')
        self.assertTrue(all(flag.renameable for flag in self.result.flags))

    def test_keeping_the_lookup_as_written_breaks_the_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            accept(self.result, tmp, kept=self.result.flags)
            self.assertEqual(Path(tmp, "receipt.py").read_text(), GETATTR_RECEIPT)
            code, _, stderr = run_receipt(tmp)
            self.assertNotEqual(code, 0)
            self.assertIn("AttributeError", stderr)

    def test_renaming_the_lookup_and_keeping_the_rest_prints_the_rounded_sum(self):
        lookup = self.flags[11]
        rest = [self.flags[5], self.flags[6]]
        with tempfile.TemporaryDirectory() as tmp:
            accept(self.result, tmp, kept=rest, renamed=[lookup])
            written = Path(tmp, "receipt.py").read_text()
            changed = [
                (old, new) for old, new in zip(GETATTR_RECEIPT.splitlines(), written.splitlines()) if old != new
            ]
            self.assertEqual(
                changed,
                [
                    (
                        '    return getattr(pricing, "total")(prices)',
                        '    return getattr(pricing, "subtotal")(prices)',
                    )
                ],
            )
            self.assertEqual(run_receipt(tmp), (0, "3.51", ""))

    def test_each_flag_is_renamed_without_touching_the_rest_of_its_line(self):
        line = 'x = total(a) + getattr(pricing, "total")(a) + total(b)  # total'
        caller = f"from pricing import total\nimport pricing\ntotal = cached(total)\n{line}\n"
        pricing = load_sources(parse_args([]))[0]
        result = merge([pricing, Source("receipt.py", caller, caller, caller)])
        on_line = [flag for flag in result.flags if flag.line == 4]
        self.assertEqual(len(on_line), 3)
        expected = [
            'x = subtotal(a) + getattr(pricing, "total")(a) + total(b)  # total',
            'x = total(a) + getattr(pricing, "subtotal")(a) + total(b)  # total',
            'x = total(a) + getattr(pricing, "total")(a) + subtotal(b)  # total',
        ]
        for flag, wanted in zip(on_line, expected):
            text = resolved(result, [flag])["receipt.py"]
            self.assertEqual(text.splitlines()[3], wanted)
            self.assertEqual(text.splitlines()[:3], caller.splitlines()[:3])
        self.assertEqual(
            resolved(result, on_line)["receipt.py"].splitlines()[3],
            'x = subtotal(a) + getattr(pricing, "subtotal")(a) + subtotal(b)  # total',
        )
        self.assertEqual(resolved(result)["receipt.py"], caller)

    def test_every_flag_needs_exactly_one_decision(self):
        lookup, rest = self.flags[11], [self.flags[5], self.flags[6]]
        with tempfile.TemporaryDirectory() as tmp:
            for kept, renamed in (([], [lookup]), (rest, []), (self.result.flags, [lookup])):
                with self.assertRaises(MergeError):
                    accept(self.result, tmp, kept=kept, renamed=renamed)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_an_occurrence_that_is_not_spelled_out_cannot_be_renamed(self):
        caller = 'import pricing\nf = getattr(pricing, "to" "tal")\n'
        pricing = load_sources(parse_args([]))[0]
        result = merge([pricing, Source("receipt.py", caller, caller, caller)])
        self.assertEqual([flag.renameable for flag in result.flags], [False])
        with self.assertRaises(MergeError):
            resolved(result, result.flags)


class Flags(unittest.TestCase):
    """Occurrences that might be the function are reported and left exactly as written."""

    def check(self, text, lines, name="caller.py"):
        text = textwrap.dedent(text)
        carry = carry_rename(RENAME, name, text)
        self.assertEqual(carry.text, text)
        self.assertEqual(carry.places, 0)
        self.assertEqual(sorted({flag[0] for flag in carry.flags}), lines)

    def test_name_rebound_at_module_level(self):
        self.check("from pricing import total\ntotal = cached(total)\nx = total(a)\n", [1, 2, 3])

    def test_import_with_a_fallback(self):
        text = """\
            try:
                from pricing import total
            except ImportError:
                from billing import total
            x = total(a)
            """
        self.check(text, [2, 5])

    def test_rebound_through_global(self):
        text = """\
            from pricing import total


            def reset():
                global total
                total = None


            def use(a):
                return total(a)
            """
        self.check(text, [1, 10])

    def test_star_imports(self):
        self.check("from pricing import *\nx = total(a)\n", [2])
        self.check("from pricing import total\nfrom billing import *\nx = total(a)\n", [1, 3])

    def test_class_body_that_also_binds_the_name(self):
        text = "from pricing import total\n\n\nclass Order:\n    total = total([1])\n"
        carry = carry_rename(RENAME, "caller.py", text)
        self.assertEqual(carry.text.splitlines()[4], "    total = total([1])")
        self.assertEqual([flag[0] for flag in carry.flags], [5])

    def test_module_name_rebound(self):
        self.check("import pricing\npricing = billing\nx = pricing.total(a)\n", [3])

    def test_references_inside_strings(self):
        self.check('import pricing\nf = getattr(pricing, "total")\n', [2])
        self.check('from unittest import mock\npatch = mock.patch("pricing.total")\n', [2])
        self.check('__all__ = ["total"]\n\n\ndef subtotal(prices):\n    return 0\n', [1], name="pricing.py")

    def test_flags_reach_the_merge_result(self):
        base = "def total(prices):\n    return sum(prices)\n"
        left = base.replace("total", "subtotal")
        caller = "from pricing import *\nx = total([])\n"
        result = merge([Source("pricing.py", base, left, base), Source("receipt.py", caller, caller, caller)])
        self.assertEqual([(flag.name, flag.line) for flag in result.flags], [("receipt.py", 2)])
        self.assertIn("star import", result.flags[0].reason)
        self.assertEqual(result.files[1].merged, caller)
        self.assertEqual(result.carried, [])

    def test_flags_point_at_the_occurrence(self):
        text = (
            "from pricing import total\n"
            "import pricing\n"
            "total = cached(total)\n"
            'x = pricing.total("\u20ac") + total(a) + getattr(pricing, "total")(a) + pricing.total(a)\n'
        )
        carry = carry_rename(RENAME, "caller.py", text)
        lines = carry.text.splitlines()
        self.assertEqual(
            lines[3],
            'x = pricing.subtotal("\u20ac") + total(a) + getattr(pricing, "total")(a) + pricing.subtotal(a)',
        )
        marked = [(line, start, lines[line - 1][start:end], alone) for line, start, end, _, alone in carry.flags]
        self.assertEqual(
            marked,
            [(1, 20, "total", True), (3, 15, "total", True), (4, 28, "total", True), (4, 57, "total", True)],
        )

    def test_a_string_is_narrowed_to_the_name_inside_it(self):
        text = (
            "import pricing\n"
            'patch = mock.patch("pricing.total")\n'
            "f = getattr(pricing, 'total')\n"
            'g = getattr(pricing, "to" "tal")\n'
            'h = getattr(pricing, """total\n""".strip())\n'
        )
        carry = carry_rename(RENAME, "caller.py", text)
        self.assertEqual(carry.text, text)
        lines = text.splitlines()
        marked = [(line, lines[line - 1][start:end], alone) for line, start, end, _, alone in carry.flags]
        self.assertEqual(marked, [(2, "total", True), (3, "total", True), (4, '"to" "tal"', False)])

    def test_accept_waits_for_every_flag_to_be_reviewed(self):
        base = "def total(prices):\n    return sum(prices)\n"
        caller = "from pricing import total\ntotal = cached(total)\nx = total([])\n"
        result = merge([Source("pricing.py", base, base.replace("total", "subtotal"), base), Source("receipt.py", caller, caller, caller)])
        self.assertEqual(len(result.flags), 3)
        with tempfile.TemporaryDirectory() as tmp:
            for reviewed in ([], result.flags[:2]):
                with self.assertRaises(MergeError):
                    accept(result, tmp, reviewed)
                self.assertEqual(list(Path(tmp).iterdir()), [])
            accept(result, tmp, result.flags)
            self.assertEqual(Path(tmp, "receipt.py").read_text(), caller)


def conflicting():
    base = "def total(prices):\n    return sum(prices)\n"
    left = base.replace("sum(prices)", "sum(prices, 0)")
    right = base.replace("sum(prices)", "sum(prices, 1)")
    caller = "from pricing import total\nx = total([])\n"
    return merge([Source("pricing.py", base, left, right), Source("receipt.py", caller, caller, caller)])


class Refusals(unittest.TestCase):
    def test_conflict_is_reported_and_cannot_be_accepted(self):
        result = conflicting()
        self.assertFalse(result.clean)
        self.assertEqual(result.conflicts, 1)
        self.assertIn("<<<<<<< left", result.files[0].merged)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(MergeError):
                accept(result, tmp)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_changed_body_is_not_a_rename(self):
        base = "def total(prices):\n    return sum(prices)\n"
        left = "def subtotal(prices):\n    return sum(prices) + 1\n"
        caller = "from pricing import total\nx = total([])\n"
        result = merge([Source("pricing.py", base, left, base), Source("receipt.py", caller, caller, caller)])
        self.assertEqual(result.renames, [])
        self.assertEqual(result.files[1].merged, caller)

    def test_accept_refuses_paths_outside_the_tree(self):
        result = merge([Source("../escape.py", "a\n", "a\n", "a\n")])
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(MergeError):
                accept(result, Path(tmp, "out"))
            self.assertFalse(Path(tmp, "escape.py").exists())


class WithoutGit(unittest.TestCase):
    def test_stand_in_merges_the_two_edits_of_the_example(self):
        base, left, right = (Path(FIXTURES, f"{side}.py").read_bytes() for side in ("base", "left", "right"))
        merged, conflicts = merge_file(left, base, right)
        self.assertEqual(conflicts, 0)
        self.assertEqual(
            merged.decode().splitlines()[3:],
            [
                "def subtotal(prices):",
                '    value = sum(prices, Decimal("0"))',
                '    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)',
            ],
        )

    def test_stand_in_reports_edits_to_the_same_line_as_a_conflict(self):
        merged, conflicts = merge_file(b"a\nLEFT\nc\n", b"a\nb\nc\n", b"a\nRIGHT\nc\n")
        self.assertEqual(conflicts, 1)
        self.assertEqual(merged, b"a\n<<<<<<< left\nLEFT\n=======\nRIGHT\n>>>>>>> right\nc\n")

    def test_missing_git_is_reported_plainly(self):
        sources = load_sources(parse_args([]))
        with mock.patch("subprocess.run", side_effect=FileNotFoundError(2, "No such file or directory", "git")):
            with self.assertRaisesRegex(MergeError, "git was not found on PATH"):
                merge(sources)
            errors = io.StringIO()
            with contextlib.redirect_stderr(errors):
                self.assertEqual(main([]), 1)
        self.assertIn("workbench: git was not found on PATH", errors.getvalue())

    @unittest.skipUnless(HAVE_GIT, "needs git, to compare it with the stand-in")
    def test_git_itself_merges_the_example_the_same_way(self):
        base, left, right = (Path(FIXTURES, f"{side}.py").read_bytes() for side in ("base", "left", "right"))
        with tempfile.TemporaryDirectory() as tmp:
            for name, text in (("left", left), ("base", base), ("right", right)):
                Path(tmp, name).write_bytes(text)
            proc = real_run(["git", "merge-file", "-p", "left", "base", "right"], cwd=tmp, capture_output=True)
        self.assertEqual((proc.stdout, proc.returncode), merge_file(left, base, right))


if __name__ == "__main__":
    unittest.main()
