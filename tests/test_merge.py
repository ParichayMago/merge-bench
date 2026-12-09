import contextlib
import io
import subprocess
import sys
import tempfile
import textwrap
import time
import tokenize
import unittest
from pathlib import Path
from unittest import mock

from git_stub import HAVE_GIT, merge_file, real_run, setUpModule, tearDownModule  # noqa: F401

from workbench.__main__ import FIXTURES, load_sources, main, parse_args
from workbench.merge import MergeError, Rename, Source, accept, carry_rename, changed_spans, decide, merge, resolved
from workbench.rename import find_renames

RENAME = Rename("pricing.py", "total", "subtotal", "left")


def carried(text, name="caller.py"):
    return carry_rename(RENAME, name, textwrap.dedent(text)).text


def names(text):
    tokens = tokenize.generate_tokens(io.StringIO(text).readline)
    return [token.string for token in tokens if token.type == tokenize.NAME]


def run_receipt(tree):
    proc = subprocess.run([sys.executable, "receipt.py"], cwd=tree, capture_output=True, text=True)
    return proc.returncode, proc.stdout.strip(), proc.stderr


def run_pricing(tree, prices='[Decimal("1.005"), Decimal("2.10")]'):
    """Add up prices with the function an accepted pricing.py defines, whichever name it kept."""
    code = (
        "from decimal import Decimal\n"
        "import pricing\n"
        'function = getattr(pricing, "subtotal", None) or pricing.total\n'
        f"print(function.__name__, function({prices}))\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=tree, capture_output=True, text=True)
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


CONFLICT_SET = FIXTURES / "conflict"
HEAD = "from decimal import Decimal, ROUND_HALF_UP\n\n\n"
# What each choice for the conflict set's first conflict, over the rounding, leaves in pricing.py,
# and the function and sum that gives for 1.005 and 2.10.
CHOSEN = {
    "left": (
        "def subtotal(prices):\n"
        '    value = sum(prices, Decimal("0"))\n'
        '    return value.quantize(Decimal("0.01"))\n',
        "subtotal 3.10",
    ),
    "right": (
        "def total(prices):\n"
        '    total = sum(prices, Decimal("0"))\n'
        '    return total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)\n',
        "total 3.11",
    ),
    "candidate": (
        "def subtotal(prices):\n"
        '    value = sum(prices, Decimal("0"))\n'
        '    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)\n',
        "subtotal 3.11",
    ),
}


# The second conflict is over the return line of label(); nothing combines the two rewrites of it.
LABEL_BASE = '    return f"{amount} USD"\n'
LABEL = {"left": '    return f"{amount} US$"\n', "right": '    return f"USD {amount}"\n'}
LABELS = {"left": "1 US$", "right": "USD 1"}  # what label(1) gives with each


def pricing(rounding, label):
    """The conflict set's pricing.py with a version taken for each of its two conflicts."""
    return HEAD + CHOSEN[rounding][0] + "\n\ndef label(amount):\n" + LABEL[label]


def run_label(tree):
    proc = subprocess.run(
        [sys.executable, "-c", "import pricing; print(pricing.label(1))"], cwd=tree, capture_output=True, text=True
    )
    return proc.returncode, proc.stdout.strip(), proc.stderr


def tree_bytes(tree):
    """Every file under a directory with its bytes, leaving out what Python caches on a run."""
    files = (path for path in sorted(Path(tree).rglob("*")) if path.is_file() and "__pycache__" not in path.parts)
    return {str(path.relative_to(tree)): path.read_bytes() for path in files}


# What the conflict set's receipt prints once each choice is accepted, and the only lines of it
# that taking the rename (the candidate or left) changes.
PRINTS = {"candidate": "3.11", "left": "3.10", "right": "3.11"}
CARRIED = [
    ("from pricing import total", "from pricing import subtotal"),
    ("    return total(prices)", "    return subtotal(prices)"),
]


def conflict_set():
    return merge(load_sources(parse_args(["--fixtures", str(CONFLICT_SET)])))


def changed_lines(before, after):
    before, after = before.splitlines(), after.splitlines()
    assert len(before) == len(after)
    return [(old, new) for old, new in zip(before, after) if old != new]


def two_conflicts():
    base = "a = 1\nkeep_one = 0\nkeep_two = 0\nb = 1\n"
    return merge([Source("settings.py", base, base.replace("1", "2"), base.replace("1", "3"))])


RATE_BASE = "def total(prices):\n    return sum(prices) * RATE\n\n\nRATE = 1\n"


def rename_beside_a_conflict(caller="from pricing import total\n\nprint(total([1, 2]))\n"):
    """Left renames the function; both sides change RATE, which is the only conflict."""
    left = RATE_BASE.replace("def total", "def subtotal").replace("RATE = 1", "RATE = 2")
    right = RATE_BASE.replace("RATE = 1", "RATE = 3")
    return merge([Source("pricing.py", RATE_BASE, left, right), Source("receipt.py", caller, caller, caller)])


class ConflictFixture(unittest.TestCase):
    """The second fixture set: the branches collide in two places, each for a person to decide."""

    def setUp(self):
        self.result = conflict_set()
        self.rounding, self.label = self.result.hunks
        self.receipt = Path(CONFLICT_SET, "receipt.py").read_text()

    def decided(self, rounding=None, label=None):
        picks = {self.rounding: rounding, self.label: label}
        return decide(self.result, {hunk: choice for hunk, choice in picks.items() if choice})

    def test_set_stands_apart_from_the_clean_one(self):
        self.assertEqual([merged.name for merged in self.result.files], ["pricing.py", "receipt.py"])
        self.assertEqual(
            sorted(path.name for path in CONFLICT_SET.iterdir() if path.is_file()),
            ["base.py", "left.py", "receipt.py", "right.py"],
        )
        self.assertNotEqual(self.receipt, Path(FIXTURES, "receipt.py").read_text())
        clean = merge(load_sources(parse_args([])))
        self.assertTrue(clean.clean)
        self.assertEqual(clean.hunks, [])
        self.assertEqual([merged.name for merged in clean.files], ["pricing.py", "receipt.py"])

    def test_branches_make_the_edits_asked_for(self):
        base, left, right = (Path(CONFLICT_SET, f"{side}.py").read_text() for side in ("base", "left", "right"))
        self.assertEqual(
            base,
            HEAD + 'def total(prices):\n    total = sum(prices, Decimal("0"))\n'
            '    return total.quantize(Decimal("0.01"))\n'
            "\n\ndef label(amount):\n" + LABEL_BASE,
        )
        self.assertEqual(left, pricing("left", "left"))
        self.assertEqual(right, pricing("right", "right"))

    def test_receipt_uses_the_name_as_function_local_and_attribute(self):
        lines = self.receipt.splitlines()
        for line in (
            "from pricing import total",
            '    total = Decimal("0")',
            "        total += price",
            "    if summary.total <= 0:",
            '    prices = [Decimal("1.005"), Decimal("2.10")]',
            "    return total(prices)",
        ):
            self.assertEqual(lines.count(line), 1, line)
        self.assertEqual(self.receipt.count("total("), 1)
        with tempfile.TemporaryDirectory() as tmp:
            # Before either branch: the receipt runs against the base as it stands.
            Path(tmp, "pricing.py").write_text(Path(CONFLICT_SET, "base.py").read_text())
            Path(tmp, "receipt.py").write_text(self.receipt)
            self.assertEqual(run_receipt(tmp), (0, "3.10", ""))
            self.assertEqual(run_label(tmp), (0, "1 USD", ""))

    def test_rename_is_seen_though_left_renames_the_local_with_it(self):
        self.assertEqual(self.result.renames, [RENAME])

    def test_two_conflicts_are_left_undecided(self):
        self.assertFalse(self.result.clean)
        self.assertEqual(self.result.conflicts, 2)
        self.assertEqual(self.result.picks, {})
        self.assertEqual((self.rounding.index, self.label.index), (0, 1))
        self.assertEqual((self.rounding.left, self.rounding.right), (CHOSEN["left"][0], CHOSEN["right"][0]))
        label = self.label
        self.assertEqual((label.left, label.base, label.right), (LABEL["left"], LABEL_BASE, LABEL["right"]))
        rounding = "<<<<<<< left\n" + self.rounding.left + "=======\n" + self.rounding.right + ">>>>>>> right\n"
        label = "<<<<<<< left\n" + LABEL["left"] + "=======\n" + LABEL["right"] + ">>>>>>> right\n"
        self.assertEqual(self.result.files[0].merged, HEAD + rounding + "\n\ndef label(amount):\n" + label)
        self.assertEqual(self.result.files[0].spans, {self.rounding: (3, 12), self.label: (15, 20)})
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(MergeError, "2 conflict"):
                accept(self.result, tmp)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_candidate_combines_the_rounding_edits_and_is_only_offered(self):
        self.assertEqual(self.rounding.candidate, CHOSEN["candidate"][0])
        self.assertIsNone(self.rounding.no_candidate)
        wanted = '    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)'
        self.assertIn(wanted, self.rounding.candidate.splitlines())
        self.assertNotIn(wanted, self.result.files[0].merged.splitlines())

    def test_label_has_no_candidate_and_says_why(self):
        self.assertIsNone(self.label.candidate)
        self.assertEqual(self.label.no_candidate, "both branches rewrite \u201cUSD\u201d")
        with self.assertRaisesRegex(MergeError, "no merged candidate to take: both branches rewrite"):
            self.decided("candidate", "candidate")

    def test_deciding_one_conflict_leaves_the_other_as_it_was(self):
        blocks = {
            hunk: "".join(self.result.files[0].merged.splitlines(keepends=True)[start:end])
            for hunk, (start, end) in self.result.files[0].spans.items()
        }
        only_rounding = self.decided(rounding="candidate")
        self.assertEqual((only_rounding.conflicts, only_rounding.picks), (1, {self.rounding: "candidate"}))
        self.assertEqual(
            only_rounding.files[0].merged,
            HEAD + CHOSEN["candidate"][0] + "\n\ndef label(amount):\n" + blocks[self.label],
        )
        self.assertEqual(only_rounding.files[0].spans, {self.rounding: (3, 6), self.label: (9, 14)})

        only_label = self.decided(label="right")
        self.assertEqual((only_label.conflicts, only_label.picks), (1, {self.label: "right"}))
        self.assertEqual(
            only_label.files[0].merged, HEAD + blocks[self.rounding] + "\n\ndef label(amount):\n" + LABEL["right"]
        )
        for half in (only_rounding, only_label):
            self.assertFalse(half.clean)
            with tempfile.TemporaryDirectory() as tmp:
                with self.assertRaisesRegex(MergeError, "1 conflict"):
                    accept(half, tmp)
                self.assertEqual(list(Path(tmp).iterdir()), [])
        # Deciding does not change the merge it started from.
        self.assertEqual((self.result.conflicts, self.result.picks), (2, {}))

    def test_every_pair_of_choices_gives_the_same_file_in_either_order(self):
        for rounding in CHOSEN:
            for label in LABEL:
                with self.subTest(rounding=rounding, label=label):
                    one_way = decide(self.decided(rounding=rounding), {self.rounding: rounding, self.label: label})
                    other_way = decide(self.decided(label=label), {self.label: label, self.rounding: rounding})
                    self.assertTrue(one_way.clean)
                    self.assertEqual(one_way.files[0].merged, pricing(rounding, label))
                    for one, other in zip(one_way.files, other_way.files):
                        self.assertEqual((one.merged, one.marks, one.spans), (other.merged, other.marks, other.spans))
                    self.assertEqual(one_way.picks, other_way.picks)
                    self.assertEqual((one_way.carried, one_way.flags), (other_way.carried, other_way.flags))

    def test_changing_one_decision_keeps_the_other(self):
        both = self.decided("candidate", "right")
        changed = decide(both, {**both.picks, self.rounding: "left"})
        self.assertEqual(changed.files[0].merged, pricing("left", "right"))
        changed = decide(changed, {**changed.picks, self.label: "left"})
        self.assertEqual(changed.files[0].merged, pricing("left", "left"))
        self.assertEqual(both.files[0].merged, pricing("candidate", "right"))

    def test_receipt_follows_the_rounding_decision_whatever_the_label(self):
        for label in (None, "left", "right"):
            for rounding in ("candidate", "left"):
                with self.subTest(rounding=rounding, label=label):
                    result = self.decided(rounding, label)
                    receipt = result.files[1]
                    self.assertEqual(changed_lines(self.receipt, receipt.merged), CARRIED)
                    self.assertEqual([(c.name, c.places) for c in result.carried], [("receipt.py", 2)])
                    self.assertEqual(receipt.marks["merged"], {2: "carried", 23: "carried"})
                    self.assertEqual(names(receipt.merged).count("subtotal"), 2)
                    self.assertEqual(names(receipt.merged).count("total"), names(self.receipt).count("total") - 2)
                    # Nothing is left for a person to clear.
                    self.assertEqual(result.flags, [])
            for rounding in (None, "right"):
                with self.subTest(rounding=rounding, label=label):
                    # Undecided, the function may yet keep its name; with right it does.
                    result = self.decided(rounding, label)
                    self.assertEqual(result.files[1].merged, self.receipt)
                    self.assertEqual((result.carried, result.flags), ([], []))
                    self.assertEqual(result.files[1].marks["merged"], {})

    def test_every_accepted_tree_runs_and_right_gives_the_receipt_back_byte_for_byte(self):
        original = Path(CONFLICT_SET, "receipt.py").read_bytes()
        for rounding, (_, function) in CHOSEN.items():
            for label, labelled in LABELS.items():
                with self.subTest(rounding=rounding, label=label), tempfile.TemporaryDirectory() as tmp:
                    # No flags are passed as kept or renamed: there are none to decide.
                    accept(self.decided(rounding, label), tmp)
                    self.assertEqual(sorted(path.name for path in Path(tmp).iterdir()), ["pricing.py", "receipt.py"])
                    self.assertEqual(Path(tmp, "pricing.py").read_text(), pricing(rounding, label))
                    written = Path(tmp, "receipt.py").read_bytes()
                    if rounding == "right":
                        self.assertEqual(written, original)
                    else:
                        self.assertEqual(changed_lines(original.decode(), written.decode()), CARRIED)
                    self.assertEqual(run_receipt(tmp), (0, PRINTS[rounding], ""))
                    self.assertEqual(run_pricing(tmp), (0, function, ""))
                    self.assertEqual(run_label(tmp), (0, labelled, ""))

    def test_candidate_for_the_rounding_and_right_for_the_label(self):
        with tempfile.TemporaryDirectory() as one, tempfile.TemporaryDirectory() as other:
            accept(decide(self.decided(rounding="candidate"), {self.rounding: "candidate", self.label: "right"}), one)
            accept(decide(self.decided(label="right"), {self.label: "right", self.rounding: "candidate"}), other)
            self.assertEqual(run_receipt(one), (0, "3.11", ""))
            self.assertEqual(run_label(one), (0, "USD 1", ""))
            self.assertEqual(tree_bytes(one), tree_bytes(other))
            self.assertEqual(sorted(tree_bytes(one)), ["pricing.py", "receipt.py"])

    def test_choices_can_be_given_with_the_merge(self):
        sources = load_sources(parse_args(["--fixtures", str(CONFLICT_SET)]))
        result = merge(sources, {self.rounding: "right", self.label: "left"})
        self.assertEqual(result.files[0].merged, pricing("right", "left"))

    def test_lines_of_a_decided_conflict_are_marked_by_where_they_came_from(self):
        marks = {choice: self.decided(choice, "left").files[0].marks["merged"] for choice in CHOSEN}
        self.assertEqual(marks["left"], {3: "left", 4: "left", 5: "left", 9: "left"})
        self.assertEqual(marks["right"], {5: "right", 9: "left"})
        self.assertEqual(marks["candidate"], {3: "left", 4: "left", 5: "mixed", 9: "left"})
        self.assertEqual(self.decided("candidate", "right").files[0].marks["merged"][9], "right")
        self.assertEqual(set(self.result.files[0].marks["merged"].values()), {"left", "right", "conflict"})

    def test_words_each_branch_changed_can_be_told_apart(self):
        def words(before, after):
            return [after[start:end] for start, end in changed_spans(before, after)]

        hunk = self.rounding
        self.assertEqual(words(hunk.base, hunk.left), ["subtotal", "value", "value"])
        self.assertEqual(words(hunk.base, hunk.right), [", rounding=ROUND_HALF_UP"])
        self.assertEqual(words(hunk.right, hunk.candidate), ["subtotal", "value", "value"])
        self.assertEqual(words(hunk.left, hunk.candidate), [", rounding=ROUND_HALF_UP"])
        self.assertEqual(words(self.label.base, self.label.left), ["US$"])
        self.assertEqual(words(self.label.base, self.label.right), ["USD "])

    @unittest.skipUnless(HAVE_GIT, "needs git, to see that it cannot merge the set either")
    def test_git_itself_cannot_merge_the_set(self):
        paths = [str(CONFLICT_SET / f"{side}.py") for side in ("left", "base", "right")]
        proc = real_run(["git", "merge-file", "-p", *paths], capture_output=True)
        # Left to itself git reports one conflict: it joins two that are three lines apart or
        # fewer. Asked for the base lines as well, as the workbench asks, it keeps them apart.
        self.assertEqual(proc.returncode, 1)
        proc = real_run(["git", "merge-file", "-p", "--diff3", *paths], capture_output=True)
        self.assertEqual(proc.returncode, 2)


def function(head, *body):
    return f"def {head}:\n" + "".join(f"    {line}\n" for line in body)


class RenamedWithItsLocals(unittest.TestCase):
    """A renamed function is still that function when its own locals were renamed along with it."""

    BASE = function("total(prices)", "total = sum(prices)", "return total * RATE")
    RENAMED = function("subtotal(prices)", "value = sum(prices)", "return value * RATE")

    def renames(self, left, base=BASE):
        found = find_renames("pricing.py", base, {"left": left, "right": base})
        return [(rename.old, rename.new) for rename in found]

    def test_local_renamed_everywhere(self):
        self.assertEqual(self.renames(self.RENAMED), [("total", "subtotal")])

    def test_two_locals_trading_names(self):
        base = function("total(a)", "x = a + 1", "y = a + 2", "return x - y")
        left = function("subtotal(a)", "y = a + 1", "x = a + 2", "return y - x")
        self.assertEqual(self.renames(left, base), [("total", "subtotal")])

    def test_changes_that_are_more_than_a_local_rename(self):
        cases = {
            "the local is renamed in one place": ("subtotal(prices)", "value = sum(prices)", "return total * RATE"),
            "the parameter is renamed": ("subtotal(items)", "total = sum(items)", "return total * RATE"),
            "a global is renamed": ("subtotal(prices)", "total = sum(prices)", "return total * FEE"),
            "the local takes a global's name": ("subtotal(prices)", "RATE = sum(prices)", "return RATE * RATE"),
            "the body changes too": ("subtotal(prices)", "value = sum(prices)", "return value + RATE"),
            "an attribute is renamed": ("subtotal(prices)", "value = sum(prices)", "return value * RATE.real"),
        }
        for why, left in cases.items():
            with self.subTest(why):
                self.assertEqual(self.renames(function(*left)), [])

    def test_names_that_are_not_plain_locals_cannot_be_renamed(self):
        cases = {
            "declared global": ("total(prices)", "global total", "{0} = sum(prices)", "return {0}"),
            "seen by an inner function": ("total(prices)", "{0} = sum(prices)", "return (lambda: {0})()"),
            "bound by a comprehension": ("total(prices)", "{0} = 0", "return [{0} for {0} in prices]"),
            "read through locals()": ("total(prices)", "{0} = sum(prices)", "return locals()"),
            "also a default, read outside": ("total(prices, start={0})", "{0} = sum(prices)", "return {0}"),
            "bound by an import": ("total(prices)", "import total", "{0} = sum(prices)", "return {0}"),
            "bound by a handler": ("total(prices)", "try:", "    {0} = 1", "except E as total:", "    pass"),
        }
        for why, lines in cases.items():
            with self.subTest(why):
                base = function(*lines).format("total")
                renamed = function(*lines).format("value").replace("def total", "def subtotal")
                self.assertEqual(self.renames(renamed, base), [])
                # The same function renamed with nothing else touched is still a rename.
                self.assertEqual(self.renames(base.replace("def total", "def subtotal"), base), [("total", "subtotal")])


class Decisions(unittest.TestCase):
    def test_every_conflict_needs_its_own_decision(self):
        result = two_conflicts()
        first, second = result.hunks
        self.assertEqual((result.conflicts, first.index, second.index), (2, 0, 1))
        self.assertEqual((first.left, first.right, first.base), ("a = 2\n", "a = 3\n", "a = 1\n"))
        half = decide(result, {second: "right"})
        self.assertEqual(half.conflicts, 1)
        self.assertFalse(half.clean)
        self.assertEqual(
            half.files[0].merged,
            "<<<<<<< left\na = 2\n=======\na = 3\n>>>>>>> right\nkeep_one = 0\nkeep_two = 0\nb = 3\n",
        )
        self.assertEqual(half.files[0].spans, {first: (0, 5), second: (7, 8)})
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(MergeError):
                accept(half, tmp)
            self.assertEqual(list(Path(tmp).iterdir()), [])
            done = decide(half, {**half.picks, first: "left"})
            self.assertTrue(done.clean)
            accept(done, tmp)
            self.assertEqual(Path(tmp, "settings.py").read_text(), "a = 2\nkeep_one = 0\nkeep_two = 0\nb = 3\n")

    def test_no_candidate_when_both_sides_change_the_same_words(self):
        result = conflicting()
        hunk = result.hunks[0]
        self.assertEqual((hunk.left, hunk.right), ("    return sum(prices, 0)\n", "    return sum(prices, 1)\n"))
        self.assertIsNone(hunk.candidate)
        self.assertEqual(hunk.no_candidate, "both branches add different text at the same place")
        with self.assertRaisesRegex(MergeError, "no merged candidate"):
            decide(result, {hunk: "candidate"})
        self.assertTrue(decide(result, {hunk: "left"}).clean)

    def test_candidate_that_would_not_parse_is_not_offered(self):
        # Word by word these combine into "a "b", which neither branch wrote and Python cannot read.
        result = merge([Source("s.py", "s = 'a b'\n", 's = "a b"\n', "s = 'a \"b'\n")])
        self.assertEqual(result.conflicts, 1)
        self.assertIsNone(result.hunks[0].candidate)
        self.assertEqual(result.hunks[0].no_candidate, "combined word by word, the two edits do not parse as Python")
        # Text that is not Python to begin with is combined as it stands.
        prose = merge([Source("notes.txt", "one two three.\n", "One two three.\n", "one two four.\n")])
        self.assertEqual(prose.hunks[0].candidate, "One two four.\n")

    def test_words_side_by_side_combine_and_the_same_word_does_not(self):
        beside = merge([Source("a.py", "x = f(a, b)\n", "x = g(a, b)\n", "x = f(a, c)\n")])
        self.assertEqual(beside.hunks[0].candidate, "x = g(a, c)\n")
        same = merge([Source("a.py", "x = f(a, b)\n", "x = g(a, b)\n", "x = h(a, b)\n")])
        self.assertIsNone(same.hunks[0].candidate)

    def test_long_conflict_is_combined_line_by_line_without_a_long_wait(self):
        base = "".join(f"value_{n} = compute(argument_one, argument_two, {n})\n" for n in range(300))
        left, right = base.replace("argument_one", "first"), base.replace("argument_two", "second")
        started = time.monotonic()
        result = merge([Source("big.py", base, left, right)])
        self.assertEqual(len(result.hunks), 1)
        self.assertEqual(result.hunks[0].candidate, left.replace("argument_two", "second"))
        self.assertEqual(len(changed_spans(base, result.hunks[0].candidate)), 600)
        self.assertLess(time.monotonic() - started, 10)

    def test_decisions_must_be_about_this_merge(self):
        result = two_conflicts()
        first = result.hunks[0]
        with self.assertRaises(MergeError):
            decide(result, {first: "base"})
        with self.assertRaises(MergeError):
            decide(result, {conflicting().hunks[0]: "left"})

    def test_rename_does_not_wait_for_a_conflict_that_cannot_change_it(self):
        result = rename_beside_a_conflict()
        hunk = result.hunks[0]
        self.assertEqual((hunk.left, hunk.right), ("RATE = 2\n", "RATE = 3\n"))
        self.assertEqual([(rename.old, rename.new) for rename in result.renames], [("total", "subtotal")])
        # RATE is still undecided, but the function is subtotal whichever way that goes.
        renamed = "from pricing import subtotal\n\nprint(subtotal([1, 2]))\n"
        self.assertEqual(result.conflicts, 1)
        self.assertEqual([(carried.name, carried.places) for carried in result.carried], [("receipt.py", 2)])
        self.assertEqual(result.files[1].merged, renamed)
        self.assertIn("<<<<<<< left", result.files[0].merged)
        for choice, printed in (("left", "6"), ("right", "9")):
            with self.subTest(choice):
                decided = decide(result, {hunk: choice})
                self.assertEqual([(carried.name, carried.places) for carried in decided.carried], [("receipt.py", 2)])
                self.assertEqual(decided.files[1].merged, renamed)
                with tempfile.TemporaryDirectory() as tmp:
                    accept(decided, tmp)
                    self.assertEqual(run_receipt(tmp), (0, printed, ""))

    def test_rename_waits_while_an_undecided_conflict_could_bring_the_old_name_back(self):
        base = "def total(prices):\n    return sum(prices)\n\n\nRATE = 1\n"
        left = base.replace("def total", "def subtotal").replace("RATE = 1", "RATE = 2")
        right = base.replace("RATE = 1", "def total():\n    return 3")
        caller = "from pricing import total\n"
        result = merge([Source("pricing.py", base, left, right), Source("receipt.py", caller, caller, caller)])
        hunk = result.hunks[0]
        self.assertEqual(result.carried, [])
        self.assertEqual(decide(result, {hunk: "right"}).carried, [])
        self.assertEqual(decide(result, {hunk: "left"}).files[1].merged, "from pricing import subtotal\n")

    def test_lines_that_look_like_markers_are_kept_as_code(self):
        notes = 'NOTES = """\n<<<<<<< left\n||||||| base\n=======\n>>>>>>> right\n"""\n'
        result = merge([Source("a.py", notes + "x = 1\n", notes + "x = 2\n", notes + "x = 3\n")])
        self.assertEqual(result.conflicts, 1)
        hunk = result.hunks[0]
        self.assertEqual((hunk.left, hunk.base, hunk.right), ("x = 2\n", "x = 1\n", "x = 3\n"))
        self.assertEqual(decide(result, {hunk: "right"}).files[0].merged, notes + "x = 3\n")

    def test_file_that_ends_without_a_newline_keeps_ending_that_way(self):
        result = merge([Source("a.txt", "a\nb", "a\nL", "a\nR\n")])
        hunk = result.hunks[0]
        self.assertEqual((hunk.left, hunk.base, hunk.right), ("L", "b", "R\n"))
        self.assertEqual(result.files[0].merged, "a\n<<<<<<< left\nL\n=======\nR\n>>>>>>> right\n")
        self.assertEqual(decide(result, {hunk: "left"}).files[0].merged, "a\nL")
        self.assertEqual(decide(result, {hunk: "right"}).files[0].merged, "a\nR\n")

    def test_windows_line_endings_survive_a_decision(self):
        result = merge([Source("a.txt", "a\r\nb\r\nc\r\n", "a\r\nL\r\nc\r\n", "a\r\nR\r\nc\r\n")])
        hunk = result.hunks[0]
        self.assertEqual((hunk.left, hunk.right), ("L\r\n", "R\r\n"))
        self.assertEqual(decide(result, {hunk: "left"}).files[0].merged, "a\r\nL\r\nc\r\n")
        self.assertIn("<<<<<<< left\r\n", result.files[0].merged)

    def test_side_that_deletes_the_lines_can_be_taken(self):
        result = merge([Source("a.txt", "a\nb\nc\n", "a\nc\n", "a\nR\nc\n")])
        hunk = result.hunks[0]
        self.assertEqual((hunk.left, hunk.right), ("", "R\n"))
        self.assertEqual(decide(result, {hunk: "left"}).files[0].merged, "a\nc\n")
        self.assertEqual(result.files[0].merged, "a\n<<<<<<< left\n=======\nR\n>>>>>>> right\nc\n")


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
