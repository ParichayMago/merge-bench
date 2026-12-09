import os
import tempfile
import time
import unittest
from pathlib import Path

HAVE_DISPLAY = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))

if HAVE_DISPLAY:
    import gi

    gi.require_version("Gdk", "3.0")
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gdk, Gtk

    from workbench.__main__ import load_sources, parse_args
    from workbench.merge import Source, merge
    from workbench.ui import Workbench, code_between

    from test_merge import conflicting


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

    def test_unclear_occurrences_are_listed_and_left_as_written(self):
        base = "def total(prices):\n    return sum(prices)\n"
        caller = "from pricing import total\ntotal = cached(total)\nx = total([])\n"
        sources = [Source("pricing.py", base, base.replace("total", "subtotal"), base), Source("receipt.py", caller, caller, caller)]
        window = self.open(merge(sources))
        listed = window.flag_list.get_text().splitlines()
        self.assertEqual(len(listed), 3)
        self.assertTrue(listed[0].endswith("receipt.py line 1: total is bound to more than the renamed function here"))
        self.assertIn("3 places left as written for you to check", window.status.get_text())
        self.assertEqual(self.code("merged", window)[-3:], caller.splitlines())

    def test_conflicts_cannot_be_accepted(self):
        window = self.open(conflicting())
        self.assertFalse(window.accept_button.get_sensitive())
        self.assertIn("1 conflict", window.status.get_text())
        self.assertIn("<<<<<<< left", self.code("merged", window))


if __name__ == "__main__":
    unittest.main()
