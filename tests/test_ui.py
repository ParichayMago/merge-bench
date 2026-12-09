import os
import tempfile
import time
import unittest
from pathlib import Path

from git_stub import setUpModule, tearDownModule  # noqa: F401

HAVE_DISPLAY = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))

if HAVE_DISPLAY:
    import gi

    gi.require_version("Gdk", "3.0")
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gdk, Gtk

    from workbench.__main__ import load_sources, parse_args
    from workbench.merge import Source, merge
    from workbench.ui import Workbench, code_between

    from test_merge import GETATTR_RECEIPT, conflicting, run_receipt


def settle(until=lambda: True, timeout=3.0):
    deadline = time.monotonic() + timeout
    while True:
        while Gtk.events_pending():
            Gtk.main_iteration()
        if until() or time.monotonic() > deadline:
            return
        time.sleep(0.01)


@unittest.skipUnless(HAVE_DISPLAY, "needs a display; run under xvfb-run")
class WorkbenchWindow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name, "accepted")
        self.window = self.open(merge(load_sources(parse_args([]))))

    def open(self, result):
        window = Workbench(result, self.out)
        self.addCleanup(window.destroy)
        window.show_all()
        settle()
        return window

    def code(self, side, window=None):
        buffer = (window or self.window).views[side].get_buffer()
        return code_between(buffer, buffer.get_start_iter(), buffer.get_end_iter()).splitlines()

    def test_three_panes_show_each_side_and_the_result(self):
        self.assertEqual(list(self.window.views), ["left", "right", "merged"])
        left, right, merged = (self.code(side) for side in ("left", "right", "merged"))
        rounding = '    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)'
        self.assertIn("def subtotal(prices):", left)
        self.assertIn("    return value", left)
        self.assertIn("def total(prices):", right)
        self.assertIn(rounding, right)
        self.assertIn("def subtotal(prices):", merged)
        self.assertIn(rounding, merged)
        self.assertIn("    return subtotal(prices)", merged)
        self.assertNotIn("def total(prices):", merged)
        self.assertNotIn("    return total(prices)", merged)

        widths = {self.window.scrollers[side].get_allocated_width() for side in self.window.views}
        self.assertLessEqual(max(widths) - min(widths), 2)

    def test_each_pane_scrolls_on_its_own(self):
        self.window.resize(900, 220)
        settle(lambda: self.window.get_allocated_height() <= 220)
        adjustments = {side: scroller.get_vadjustment() for side, scroller in self.window.scrollers.items()}
        for side, adjustment in adjustments.items():
            self.assertGreater(adjustment.get_upper(), adjustment.get_page_size(), side)
        for moved in adjustments:
            for adjustment in adjustments.values():
                adjustment.set_value(0)
            adjustments[moved].set_value(adjustments[moved].get_upper())
            settle()
            for side, adjustment in adjustments.items():
                if side == moved:
                    self.assertGreater(adjustment.get_value(), 0, side)
                else:
                    self.assertEqual(adjustment.get_value(), 0, side)

    def test_accept_writes_the_merged_tree(self):
        self.assertFalse(self.out.exists())
        self.assertTrue(self.window.accept_button.get_sensitive())
        self.window.accept_button.clicked()
        settle()
        self.assertEqual(sorted(path.name for path in self.out.iterdir()), ["pricing.py", "receipt.py"])
        receipt = (self.out / "receipt.py").read_text().splitlines()
        self.assertEqual(receipt, self.code("merged")[-len(receipt) :])
        self.assertFalse(self.window.accept_button.get_sensitive())
        self.assertIn("Accepted", self.window.status.get_text())

    def test_copy_leaves_out_the_line_numbers(self):
        view = self.window.views["merged"]
        buffer = view.get_buffer()
        buffer.select_range(buffer.get_iter_at_line(1), buffer.get_iter_at_line(7))
        view.emit("copy-clipboard")
        copied = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).wait_for_text()
        self.assertEqual(copied, self.window.result.files[0].merged)

    def test_clean_merge_shows_no_flags(self):
        self.assertEqual(self.window.result.flags, [])
        self.assertFalse(hasattr(self.window, "flag_list"))
        self.assertNotIn("to check", self.window.status.get_text())

    def test_conflicts_cannot_be_accepted(self):
        window = self.open(conflicting())
        self.assertFalse(window.accept_button.get_sensitive())
        self.assertIn("1 conflict", window.status.get_text())
        self.assertIn("<<<<<<< left", self.code("merged", window))



FILLER = "".join(f"def helper_{number}():\n    return {number}\n\n\n" for number in range(12))
CALLER = (
    "from pricing import total\n"
    "import pricing\n\n\n"
    + FILLER
    + "total = cached(total)\n\n\n"
    + "def due(prices):\n"
    + '    return pricing.total(prices) + total(prices) + getattr(pricing, "total")(prices)\n'
)


def tagged(buffer, name):
    """(buffer line, text) of every stretch carrying a tag, line by line."""
    tag = buffer.get_tag_table().lookup(name)
    found = []
    position = buffer.get_start_iter()
    while True:
        if not position.starts_tag(tag) and not position.forward_to_tag_toggle(tag):
            return found
        if not position.starts_tag(tag):
            continue
        start = position.copy()
        position.forward_to_tag_toggle(tag)
        lines = buffer.get_text(start, position, False).split("\n")
        found += [(start.get_line() + offset, line) for offset, line in enumerate(lines) if line]


@unittest.skipUnless(HAVE_DISPLAY, "needs a display; run under xvfb-run")
class FlaggedMerge(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name, "accepted")
        base = "def total(prices):\n    return sum(prices)\n"
        sources = [
            Source("pricing.py", base, base.replace("total", "subtotal"), base),
            Source("receipt.py", CALLER, CALLER, CALLER),
        ]
        self.window = Workbench(merge(sources), self.out)
        self.addCleanup(self.window.destroy)
        self.window.show_all()
        self.window.resize(1300, 420)
        settle(lambda: self.window.get_allocated_height() <= 420)
        self.buffer = self.window.views["merged"].get_buffer()
        self.rows = self.window.flag_list.get_children()

    def merged_line(self, flag):
        """The line of the merged result a flag is on, as the pane shows it."""
        first, gutter = self.window._rows[flag.name]
        start = self.buffer.get_iter_at_line(first + flag.line - 1)
        end = start.copy()
        end.forward_to_line_end()
        return start.get_line(), self.buffer.get_text(start, end, False)[gutter:]

    def test_flags_are_listed_and_accept_is_off(self):
        listed = [row.text.get_text() for row in self.rows]
        self.assertEqual(len(listed), 4)
        self.assertTrue(listed[0].endswith("receipt.py line 1: total is bound to more than the renamed function here"))
        self.assertTrue(listed[-1].endswith('receipt.py line 57: "total" is looked up on pricing by name'))
        self.assertFalse(self.window.accept_button.get_sensitive())
        self.assertIn("4 flagged places to check before you can accept", self.window.status.get_text())
        self.assertEqual(len(tagged(self.buffer, "check")), 3)

    def test_accept_cannot_be_forced_while_flags_remain(self):
        self.window.accept_button.clicked()
        self.window._on_accept(self.window.accept_button)
        settle()
        self.assertFalse(self.out.exists())
        self.assertIn("not yet checked", self.window.status.get_text())

    def test_clicking_an_entry_scrolls_to_and_highlights_the_occurrence(self):
        adjustments = {side: scroller.get_vadjustment() for side, scroller in self.window.scrollers.items()}
        self.assertEqual([adjustment.get_value() for adjustment in adjustments.values()], [0, 0, 0])
        self.assertEqual(tagged(self.buffer, "focus"), [])

        row = self.rows[2]
        self.assertEqual((row.flag.line, row.flag.reason), (57, "total is bound to more than the renamed function here"))
        row.activate()
        view = self.window.views["merged"]

        def in_view():
            visible = view.get_visible_rect()
            top, height = view.get_line_yrange(self.window._flag_range(row.flag)[0])
            return visible.y <= top and top + height <= visible.y + visible.height

        settle(in_view)

        line, text = self.merged_line(row.flag)
        self.assertEqual(text, '    return pricing.subtotal(prices) + total(prices) + getattr(pricing, "total")(prices)')
        self.assertEqual(tagged(self.buffer, "focus"), [(line, "total")])
        start, _ = self.window._flag_range(row.flag)
        self.assertEqual(text[: start.get_line_offset() - self.window._rows["receipt.py"][1]], "    return pricing.subtotal(prices) + ")

        self.assertTrue(in_view())
        self.assertGreater(adjustments["merged"].get_value(), 0)
        self.assertEqual(adjustments["left"].get_value(), 0)
        self.assertEqual(adjustments["right"].get_value(), 0)

        self.rows[3].activate()
        settle()
        self.assertEqual(tagged(self.buffer, "focus"), [(line, "total")])
        start, _ = self.window._flag_range(self.rows[3].flag)
        before = text[: start.get_line_offset() - self.window._rows["receipt.py"][1]]
        self.assertTrue(before.endswith('getattr(pricing, "'), before)

    def test_clearing_every_entry_brings_accept_back(self):
        self.rows[2].activate()
        settle()
        line, _ = self.merged_line(self.rows[2].flag)

        # Two flags share the last line: it stays tinted until both are cleared.
        self.rows[2].keep.clicked()
        settle()
        self.assertEqual(tagged(self.buffer, "focus"), [])
        self.assertEqual(len(self.window.flag_list.get_children()), 3)
        self.assertIn(line, [found for found, _ in tagged(self.buffer, "check")])
        self.assertFalse(self.window.accept_button.get_sensitive())

        self.rows[3].keep.clicked()
        settle()
        self.assertNotIn(line, [found for found, _ in tagged(self.buffer, "check")])
        self.assertTrue(self.window.flag_panel.get_visible())
        self.assertFalse(self.window.accept_button.get_sensitive())

        self.rows[0].keep.clicked()
        settle()
        self.assertFalse(self.window.accept_button.get_sensitive())
        self.assertIn("1 flagged place to check before you can accept", self.window.status.get_text())
        self.assertFalse(self.out.exists())
        self.rows[1].keep.clicked()
        settle()
        self.assertEqual(self.window.flag_list.get_children(), [])
        self.assertFalse(self.window.flag_panel.get_visible())
        self.assertEqual(tagged(self.buffer, "check"), [])
        self.assertIn("4 kept as written.", self.window.status.get_text())
        self.assertNotIn("renamed", self.window.status.get_text())
        self.assertTrue(self.window.accept_button.get_sensitive())

        self.window.accept_button.clicked()
        settle()
        written = (self.out / "receipt.py").read_text()
        self.assertEqual(written, CALLER.replace("pricing.total(prices)", "pricing.subtotal(prices)"))
        self.assertFalse(self.window.accept_button.get_sensitive())

    def test_renaming_one_occurrence_leaves_the_rest_of_its_line(self):
        name_row, string_row = self.rows[2], self.rows[3]
        line, _ = self.merged_line(name_row.flag)
        string_row.rename.clicked()
        settle()
        self.assertEqual(
            self.merged_line(name_row.flag)[1],
            '    return pricing.subtotal(prices) + total(prices) + getattr(pricing, "subtotal")(prices)',
        )
        self.assertEqual(len(self.window.flag_list.get_children()), 3)
        self.assertFalse(self.window.accept_button.get_sensitive())
        self.assertIn("3 flagged places to check before you can accept (1 renamed so far)", self.window.status.get_text())
        # The other occurrence on the line is still waiting, so the line is still marked.
        self.assertIn(line, [found for found, _ in tagged(self.buffer, "check")])

        name_row.activate()
        settle()
        self.assertEqual(tagged(self.buffer, "focus"), [(line, "total")])
        name_row.rename.clicked()
        settle()
        self.assertEqual(
            self.merged_line(name_row.flag)[1],
            '    return pricing.subtotal(prices) + subtotal(prices) + getattr(pricing, "subtotal")(prices)',
        )
        self.assertEqual(tagged(self.buffer, "focus"), [])
        self.assertNotIn(line, [found for found, _ in tagged(self.buffer, "check")])

    def test_a_rename_earlier_on_the_line_moves_the_later_highlight(self):
        name_row, string_row = self.rows[2], self.rows[3]
        name_row.rename.clicked()
        string_row.activate()
        settle()
        line, text = self.merged_line(string_row.flag)
        self.assertEqual(text, '    return pricing.subtotal(prices) + subtotal(prices) + getattr(pricing, "total")(prices)')
        self.assertEqual(tagged(self.buffer, "focus"), [(line, "total")])
        start, _ = self.window._flag_range(string_row.flag)
        before = text[: start.get_line_offset() - self.window._rows["receipt.py"][1]]
        self.assertTrue(before.endswith('getattr(pricing, "'), before)


@unittest.skipUnless(HAVE_DISPLAY, "needs a display; run under xvfb-run")
class RenameFlagInWindow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name, "accepted")
        pricing = load_sources(parse_args([]))[0]
        sources = [pricing, Source("receipt.py", GETATTR_RECEIPT, GETATTR_RECEIPT, GETATTR_RECEIPT)]
        self.window = Workbench(merge(sources), self.out)
        self.addCleanup(self.window.destroy)
        self.window.show_all()
        settle()
        self.buffer = self.window.views["merged"].get_buffer()
        self.rows = {row.flag.line: row for row in self.window.flag_list.get_children()}

    def pane(self):
        return code_between(self.buffer, self.buffer.get_start_iter(), self.buffer.get_end_iter()).splitlines()

    def test_rename_the_lookup_keep_the_rest_accept_and_run(self):
        self.assertEqual(sorted(self.rows), [5, 6, 11])
        self.assertEqual(self.rows[11].text.get_text().split(": ", 1)[1], '"total" is looked up on pricing by name')
        self.assertIn('    return getattr(pricing, "total")(prices)', self.pane())
        self.assertFalse(self.window.accept_button.get_sensitive())

        self.rows[11].rename.clicked()
        settle()
        self.assertIn('    return getattr(pricing, "subtotal")(prices)', self.pane())
        self.assertNotIn('    return getattr(pricing, "total")(prices)', self.pane())
        self.assertFalse(self.window.accept_button.get_sensitive())

        self.rows[5].keep.clicked()
        self.assertFalse(self.window.accept_button.get_sensitive())
        self.rows[6].keep.clicked()
        settle()
        self.assertEqual(self.window.flag_list.get_children(), [])
        self.assertTrue(self.window.status.get_text().startswith("1 renamed, 2 kept as written."))
        self.assertTrue(self.window.accept_button.get_sensitive())

        self.window.accept_button.clicked()
        settle()
        written = (self.out / "receipt.py").read_text()
        self.assertEqual(
            written, GETATTR_RECEIPT.replace('getattr(pricing, "total")', 'getattr(pricing, "subtotal")')
        )
        self.assertEqual(written.splitlines(), self.pane()[-len(written.splitlines()) :])
        self.assertIn("Accepted with 1 renamed, 2 kept as written.", self.window.status.get_text())
        self.assertEqual(run_receipt(self.out), (0, "3.51", ""))

    def test_a_renamed_line_looks_carried_and_a_kept_line_does_not(self):
        first = self.window._rows["receipt.py"][0]
        lines = {line: first + line - 1 for line in self.rows}
        self.assertEqual(tagged(self.buffer, "carried"), [])
        self.assertEqual([found for found, _ in tagged(self.buffer, "check")], sorted(lines.values()))
        self.assertIn("receipt.py  unchanged", self.pane())

        self.rows[11].rename.clicked()
        self.rows[5].keep.clicked()
        settle()
        carried = tagged(self.buffer, "carried")
        self.assertEqual([found for found, _ in carried], [lines[11]])
        self.assertTrue(carried[0][1].endswith('    return getattr(pricing, "subtotal")(prices)'))
        self.assertEqual([found for found, _ in tagged(self.buffer, "check")], [lines[6]])
        self.assertIn("receipt.py  1 carried rename", self.pane())

    def test_rename_is_off_for_an_occurrence_that_is_not_spelled_out(self):
        caller = 'import pricing\nf = getattr(pricing, "to" "tal")\n'
        pricing = load_sources(parse_args([]))[0]
        window = Workbench(merge([pricing, Source("receipt.py", caller, caller, caller)]), self.out)
        self.addCleanup(window.destroy)
        row = window.flag_list.get_children()[0]
        self.assertFalse(row.rename.get_sensitive())
        self.assertTrue(row.keep.get_sensitive())


if __name__ == "__main__":
    unittest.main()
