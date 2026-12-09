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

    from test_merge import (
        CARRIED,
        CHOSEN,
        CONFLICT_SET,
        GETATTR_RECEIPT,
        HEAD,
        LABEL,
        LABELS,
        PRINTS,
        changed_lines,
        conflict_set,
        conflicting,
        pricing,
        run_label,
        run_receipt,
        tree_bytes,
        two_conflicts,
    )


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


@unittest.skipUnless(HAVE_DISPLAY, "needs a display; run under xvfb-run")
class ConflictWindow(unittest.TestCase):
    """The conflict set in the window: two decisions, each its own, nothing chosen for you."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name, "accepted")
        self.window = self.open(conflict_set())
        self.rounding, self.label = self.window.result.hunks
        self.card = self.window.cards[self.rounding]
        self.label_card = self.window.cards[self.label]

    def open(self, result, out=None):
        window = Workbench(result, out or self.out)
        self.addCleanup(window.destroy)
        window.show_all()
        settle()
        return window

    def take(self, card, choice):
        card.versions[choice].take.clicked()
        settle()

    def pane(self, window=None):
        buffer = (window or self.window).views["merged"].get_buffer()
        return code_between(buffer, buffer.get_start_iter(), buffer.get_end_iter()).splitlines()

    def merged(self, name, window=None):
        """The lines the merged pane shows for one file."""
        window = window or self.window
        buffer = window.views["merged"].get_buffer()
        later = [merged.name for merged in window.result.files]
        later = later[later.index(name) + 1 :]
        # A blank line and the next file's name come between two files.
        end = buffer.get_iter_at_line(window._rows[later[0]][0] - 2) if later else buffer.get_end_iter()
        return code_between(buffer, buffer.get_iter_at_line(window._rows[name][0]), end).splitlines()

    def shown(self, choice, card=None):
        buffer = (card or self.card).versions[choice].view.get_buffer()
        return buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), False) + "\n"

    def taken(self, card=None):
        versions = (card or self.card).versions
        return [choice for choice, column in versions.items() if column.get_style_context().has_class("taken")]

    def labels(self, card):
        return [column.take.get_label() for column in card.versions.values() if column.take is not None]

    def state(self, card):
        """Everything a card shows about its own decision."""
        headings = [column.heading.get_text() for column in card.versions.values()]
        texts = [self.shown(choice, card) for choice, column in card.versions.items() if column.view is not None]
        return card.title.get_text().split("  ·  ")[1], self.taken(card), headings, texts

    def assert_every_version_is_readable(self, card=None):
        """Each version shows all of its lines, however they wrap: not a one-line summary of them."""
        card = card or self.card
        hunk = card.hunk
        views = {choice: column.view for choice, column in card.versions.items() if column.view is not None}

        def cut_short(view):
            top, height = view.get_line_yrange(view.get_buffer().get_end_iter())
            return top + height > view.get_allocated_height()

        settle(lambda: not any(cut_short(view) for view in views.values()))
        for choice, view in views.items():
            self.assertEqual(self.shown(choice, card), hunk.text(choice), choice)
            self.assertTrue(view.get_mapped(), choice)
            self.assertFalse(cut_short(view), choice)
            lines = len(hunk.text(choice).splitlines())
            self.assertGreaterEqual(view.get_allocated_height(), lines * self.window._line_height, choice)

    def test_each_conflict_is_its_own_decision_with_its_versions_side_by_side(self):
        self.assertEqual(list(self.window.cards), [self.rounding, self.label])
        self.assertTrue(self.card.title.get_text().startswith("Conflict 1 of 2  pricing.py line 4"))
        self.assertTrue(self.label_card.title.get_text().startswith("Conflict 2 of 2  pricing.py line 16"))
        self.assertEqual(list(self.card.versions), ["left", "right", "candidate"])
        self.assert_every_version_is_readable()
        self.assertEqual(self.shown("left"), CHOSEN["left"][0])
        self.assertEqual(self.shown("right"), CHOSEN["right"][0])
        self.assertEqual(self.shown("candidate"), CHOSEN["candidate"][0])
        self.assert_every_version_is_readable(self.label_card)
        self.assertEqual(self.shown("left", self.label_card), LABEL["left"])
        self.assertEqual(self.shown("right", self.label_card), LABEL["right"])

        # Side by side, each under the pane it belongs with, one conflict under the other.
        panes = [self.window.scrollers[side].translate_coordinates(self.window, 0, 0) for side in self.window.views]
        rows = []
        for card in (self.card, self.label_card):
            places = [column.translate_coordinates(self.window, 0, 0) for column in card.versions.values()]
            self.assertEqual(len({y for _, y in places}), 1)
            for (x, y), (pane_x, pane_y) in zip(places, panes):
                self.assertLessEqual(abs(x - pane_x), 4)
                self.assertGreater(y, pane_y)
            rows.append(places[0][1])
            for column in card.versions.values():
                if column.take is not None:
                    self.assertTrue(column.take.is_ancestor(column))
                    self.assertTrue(column.take.get_mapped())
        self.assertGreater(rows[1], rows[0])

    def test_label_has_no_candidate_to_take_and_its_card_says_why(self):
        column = self.label_card.versions["candidate"]
        self.assertIsNone(column.take)
        self.assertIsNone(column.view)

        def buttons(widget):
            if isinstance(widget, Gtk.Button):
                yield widget
            elif isinstance(widget, Gtk.Container):
                for child in widget.get_children():
                    yield from buttons(child)

        self.assertEqual(list(buttons(column)), [])
        self.assertEqual(len(list(buttons(self.label_card))), 2)
        self.assertEqual(len(list(buttons(self.card))), 3)
        self.assertEqual(column.heading.get_text(), "Merged candidate")
        self.assertTrue(column.missing.get_mapped())
        self.assertEqual(
            column.missing.get_text(),
            "No candidate for this one: both branches rewrite \u201cUSD\u201d, so their edits cannot be combined "
            "for you. Take the left or the right version.",
        )
        # It stays that way once the conflict is decided.
        self.take(self.label_card, "right")
        self.assertEqual(list(buttons(column)), [])
        self.assertEqual(column.heading.get_text(), "Merged candidate  not taken")
        self.assertTrue(column.missing.get_mapped())

    def test_nothing_is_chosen_to_begin_with(self):
        self.assertEqual(self.window.picks, {})
        self.assertEqual(self.window.counter.get_text(), "0 of 2 decided")
        self.assertTrue(self.window.counter.get_mapped())
        for card in (self.card, self.label_card):
            self.assertEqual(self.taken(card), [])
            self.assertIn("undecided", card.title.get_text())
            self.assertTrue(all(column.take.get_sensitive() for column in card.versions.values() if column.take))
        self.assertFalse(self.window.accept_button.get_sensitive())
        self.assertEqual(self.window.status.get_text(), "2 conflicts to decide before you can accept.")
        pane = self.pane()
        self.assertEqual(pane.count("<<<<<<< left"), 2)
        self.assertNotIn('    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)', pane)
        self.assertIn("pricing.py  2 conflicts to decide", pane)

    def test_accept_cannot_be_forced_before_every_decision(self):
        for left, picked in ((2, None), (1, self.card), (1, None)):
            if picked:
                self.take(picked, "candidate")
            self.window.accept_button.clicked()
            self.window._on_accept(self.window.accept_button)
            settle()
            self.assertFalse(self.out.exists())
            self.assertIn(f"{left} conflict(s) left to decide", self.window.status.get_text())
            self.assertFalse(self.window.accepted)

    def test_counter_reads_one_then_two_of_two_and_accept_waits_for_it(self):
        label_before = self.state(self.label_card)
        label_block = self.merged("pricing.py")[-5:]
        self.assertEqual(label_block[0], "<<<<<<< left")

        self.take(self.card, "candidate")
        self.assertEqual(self.window.counter.get_text(), "1 of 2 decided")
        self.assertFalse(self.window.accept_button.get_sensitive())
        self.assertEqual(self.window.picks, {self.rounding: "candidate"})
        # The label conflict is exactly as it was, on its card and in the merged pane.
        self.assertEqual(self.state(self.label_card), label_before)
        self.assertEqual(self.merged("pricing.py")[-5:], label_block)
        self.assertEqual(self.merged("pricing.py")[:6], (HEAD + CHOSEN["candidate"][0]).splitlines())
        self.assertIn("pricing.py  1 conflict to decide", self.pane())
        self.assertTrue(
            self.window.status.get_text().startswith(
                "1 conflict to decide before you can accept (merged candidate taken for 1 conflict so far)."
            )
        )

        rounding_before = self.state(self.card)
        self.take(self.label_card, "right")
        self.assertEqual(self.window.counter.get_text(), "2 of 2 decided")
        self.assertTrue(self.window.accept_button.get_sensitive())
        self.assertEqual(self.window.picks, {self.rounding: "candidate", self.label: "right"})
        self.assertEqual(self.state(self.card), rounding_before)
        self.assertEqual(self.taken(self.label_card), ["right"])
        self.assertEqual(self.merged("pricing.py"), pricing("candidate", "right").splitlines())
        self.assertTrue(
            self.window.status.get_text().startswith(
                "Right taken for 1 conflict, merged candidate taken for 1 conflict. Rename"
            )
        )

    def test_either_conflict_can_be_decided_first(self):
        rounding_before = self.state(self.card)
        rounding_block = self.merged("pricing.py")[3:12]
        self.assertEqual((rounding_block[0], rounding_block[-1]), ("<<<<<<< left", ">>>>>>> right"))

        self.take(self.label_card, "right")
        self.assertEqual(self.window.counter.get_text(), "1 of 2 decided")
        self.assertFalse(self.window.accept_button.get_sensitive())
        self.assertEqual(self.state(self.card), rounding_before)
        self.assertEqual(self.merged("pricing.py")[3:12], rounding_block)
        self.assertEqual(self.merged("pricing.py")[-1], LABEL["right"].rstrip("\n"))
        self.assertEqual(self.taken(self.label_card), ["right"])

        self.take(self.card, "candidate")
        self.assertEqual(self.window.counter.get_text(), "2 of 2 decided")
        self.assertTrue(self.window.accept_button.get_sensitive())
        self.assertEqual(self.taken(self.label_card), ["right"])
        self.assertEqual(self.merged("pricing.py"), pricing("candidate", "right").splitlines())

    def test_taking_a_version_on_one_conflict_does_not_reset_the_other(self):
        self.take(self.card, "candidate")
        self.take(self.label_card, "right")
        for card, other, choices in (
            (self.card, self.label_card, ("left", "right", "candidate")),
            (self.label_card, self.card, ("left", "right")),
        ):
            kept = self.state(other)
            for choice in choices:
                self.take(card, choice)
                self.assertEqual(self.taken(card), [choice])
                self.assertEqual(self.state(other), kept, (card.hunk.index, choice))
                self.assertEqual(self.window.counter.get_text(), "2 of 2 decided")
                self.assertTrue(self.window.accept_button.get_sensitive())
                wanted = pricing(self.window.picks[self.rounding], self.window.picks[self.label])
                self.assertEqual(self.merged("pricing.py"), wanted.splitlines())
        self.assertEqual(self.window.picks, {self.rounding: "candidate", self.label: "right"})

    def test_shortcuts_belong_to_the_first_conflict_still_undecided(self):
        alt = Gdk.ModifierType.MOD1_MASK
        self.assertEqual(self.labels(self.card), ["Take _left", "Take _right", "Take _candidate"])
        self.assertEqual(self.labels(self.label_card), ["Take left", "Take right"])

        self.assertTrue(self.window.mnemonic_activate(Gdk.KEY_c, alt))
        settle()
        self.assertEqual(self.window.picks, {self.rounding: "candidate"})
        self.assertEqual(self.labels(self.card), ["Take left", "Take right", "✓ Taken"])
        self.assertEqual(self.labels(self.label_card), ["Take _left", "Take _right"])

        # The label has no candidate, so Alt+C now means nothing; Alt+R is the label's, not the rounding's.
        self.assertFalse(self.window.mnemonic_activate(Gdk.KEY_c, alt))
        self.assertTrue(self.window.mnemonic_activate(Gdk.KEY_r, alt))
        settle()
        self.assertEqual(self.window.picks, {self.rounding: "candidate", self.label: "right"})
        self.assertEqual(self.labels(self.card), ["Take left", "Take right", "✓ Taken"])
        self.assertEqual(self.labels(self.label_card), ["Take left", "✓ Taken"])
        self.assertFalse(self.window.mnemonic_activate(Gdk.KEY_l, alt))
        self.assertEqual(self.window.picks, {self.rounding: "candidate", self.label: "right"})

    def test_taking_the_candidate_fills_the_merged_pane_and_keeps_every_version(self):
        self.take(self.card, "candidate")
        self.assertEqual(self.merged("pricing.py")[:6], (HEAD + CHOSEN["candidate"][0]).splitlines())
        self.assertEqual(self.pane().count("<<<<<<< left"), 1)

        # What was not taken is still there in full, and can still be taken instead.
        self.assert_every_version_is_readable()
        self.assertEqual(self.taken(), ["candidate"])
        self.assertIn("✓ taken", self.card.versions["candidate"].heading.get_text())
        self.assertFalse(self.card.versions["candidate"].take.get_sensitive())
        for choice in ("left", "right"):
            self.assertIn("not taken", self.card.versions[choice].heading.get_text())
            self.assertTrue(self.card.versions[choice].take.get_sensitive())
        self.assertIn("taking the merged candidate", self.card.title.get_text())
        self.assertTrue(self.window.conflict_panel.get_mapped())

    def test_merged_pane_follows_a_change_of_mind(self):
        self.take(self.label_card, "left")
        buffer = self.window.views["merged"].get_buffer()
        tints = {
            "candidate": {"left": [3, 4, 9], "mixed": [5]},
            "left": {"left": [3, 4, 5, 9]},
            "right": {"right": [5], "left": [9]},
        }
        for choice in ("candidate", "left", "right", "candidate"):
            self.take(self.card, choice)
            first = self.window._rows["pricing.py"][0]
            self.assertEqual(self.merged("pricing.py"), pricing(choice, "left").splitlines(), choice)
            self.assertEqual(self.taken(), [choice])
            for kind in ("left", "right", "mixed", "conflict"):
                lines = sorted({line - first for line, _ in tagged(buffer, kind)})
                self.assertEqual(lines, tints[choice].get(kind, []), (choice, kind))
            self.assertTrue(self.window.accept_button.get_sensitive())
            self.assert_every_version_is_readable()
        self.take(self.label_card, "right")
        first = self.window._rows["pricing.py"][0]
        self.assertEqual(sorted({line - first for line, _ in tagged(buffer, "right")}), [9])

    def test_every_pair_of_choices_is_accepted_and_runs(self):
        for number, (rounding, label) in enumerate((r, l) for r in CHOSEN for l in LABEL):
            with self.subTest(rounding=rounding, label=label):
                out = Path(self.tmp.name, f"{rounding}-{label}")
                window = self.open(conflict_set(), out)
                cards = [window.cards[hunk] for hunk in window.result.hunks]
                order = [(cards[0], rounding), (cards[1], label)]
                # Half of them the label first.
                for card, choice in order[:: -1 if number % 2 else 1]:
                    self.assertFalse(window.accept_button.get_sensitive())
                    self.take(card, choice)
                self.assertTrue(window.accept_button.get_sensitive())
                window.accept_button.clicked()
                settle()
                self.assertEqual(sorted(path.name for path in out.iterdir()), ["pricing.py", "receipt.py"])
                self.assertEqual((out / "pricing.py").read_text(), pricing(rounding, label))
                for name in ("pricing.py", "receipt.py"):
                    self.assertEqual((out / name).read_text().splitlines(), self.merged(name, window))
                self.assertEqual(run_receipt(out), (0, PRINTS[rounding], ""))
                self.assertEqual(run_label(out), (0, LABELS[label], ""))
                self.assertIn("Accepted with", window.status.get_text())

                # Accepting settles it: the versions stay to read, the buttons no longer take.
                self.assertFalse(window.accept_button.get_sensitive())
                self.assertEqual(window.counter.get_text(), "2 of 2 decided")
                for card, choice in order:
                    takes = [column.take for column in card.versions.values() if column.take]
                    self.assertFalse(any(take.get_sensitive() for take in takes))
                    self.assert_every_version_is_readable(card)
                    self.assertEqual(self.taken(card), [choice])
                window.destroy()

    def test_the_two_picks_in_either_order_accept_the_same_tree(self):
        trees, panes = [], []
        for name, order in (("rounding-first", (0, 1)), ("label-first", (1, 0))):
            out = Path(self.tmp.name, name)
            window = self.open(conflict_set(), out)
            cards = [window.cards[hunk] for hunk in window.result.hunks]
            for index in order:
                self.take(cards[index], ("candidate", "right")[index])
            window.accept_button.clicked()
            settle()
            trees.append(tree_bytes(out))
            panes.append(self.pane(window))
            self.assertEqual(run_receipt(out), (0, "3.11", ""))
            self.assertEqual(run_label(out), (0, "USD 1", ""))
        self.assertEqual(sorted(trees[0]), ["pricing.py", "receipt.py"])
        self.assertEqual(trees[0], trees[1])
        self.assertEqual(panes[0], panes[1])
        self.assertEqual(trees[0]["pricing.py"].decode(), pricing("candidate", "right"))

    def test_receipt_follows_the_rounding_choice_with_nothing_left_to_clear(self):
        original = (CONFLICT_SET / "receipt.py").read_text()
        buffer = self.window.views["merged"].get_buffer()
        self.assertEqual(self.merged("receipt.py"), original.splitlines())
        self.assertEqual(tagged(buffer, "carried"), [])

        def check(choice):
            shown = "\n".join(self.merged("receipt.py")) + "\n"
            first = self.window._rows["receipt.py"][0]
            carried = [line - first for line, _ in tagged(buffer, "carried")]
            if choice == "right":
                self.assertEqual(shown, original)
                self.assertEqual(carried, [])
                self.assertIn("receipt.py  unchanged", self.pane())
            else:
                self.assertEqual(changed_lines(original, shown), CARRIED, choice)
                # The import and the call, and no other line.
                self.assertEqual(sorted(set(carried)), [2, 23], choice)
                self.assertIn("receipt.py  2 carried rename", self.pane())
            # No flag is raised, so the choices alone are enough to accept.
            self.assertEqual(self.window.result.flags, [])
            self.assertEqual(tagged(buffer, "check"), [])
            self.assertFalse(hasattr(self.window, "flag_list"), choice)

        for choice in ("candidate", "right", "left"):
            self.take(self.card, choice)
            check(choice)
            self.assertFalse(self.window.accept_button.get_sensitive(), choice)
        # The label has no say in the receipt.
        for label in ("right", "left"):
            self.take(self.label_card, label)
            check("left")
            self.assertTrue(self.window.accept_button.get_sensitive(), label)

        self.window.accept_button.clicked()
        settle()
        self.assertEqual(changed_lines(original, (self.out / "receipt.py").read_text()), CARRIED)
        self.assertEqual(run_receipt(self.out), (0, PRINTS["left"], ""))

    def test_right_alone_writes_the_receipt_back_byte_for_byte(self):
        self.take(self.card, "right")
        self.take(self.label_card, "left")
        self.window.accept_button.clicked()
        settle()
        self.assertEqual((self.out / "receipt.py").read_bytes(), (CONFLICT_SET / "receipt.py").read_bytes())
        self.assertEqual(
            self.window.status.get_text().split(" Wrote")[0],
            "Accepted with left taken for 1 conflict, right taken for 1 conflict.",
        )
        self.assertEqual(run_receipt(self.out), (0, PRINTS["right"], ""))

    def test_versions_stay_whole_when_a_narrow_window_wraps_them(self):
        heights = [column.view.get_allocated_height() for column in self.card.versions.values()]
        self.window.resize(760, 640)
        settle(lambda: self.window.get_allocated_width() <= 760)
        self.assertLessEqual(self.window.get_allocated_width(), 760)
        self.assert_every_version_is_readable()
        for column, before in zip(self.card.versions.values(), heights):
            self.assertGreater(column.view.get_allocated_height(), before)
        self.card.versions["left"].take.clicked()
        settle()
        self.assert_every_version_is_readable()
        self.assertLessEqual(self.window.get_allocated_width(), 760)

    def test_taking_a_version_does_not_resize_the_window(self):
        before = self.window.get_size()
        for card, choice in ((self.card, "candidate"), (self.label_card, "right"), (self.card, "left")):
            card.versions[choice].take.clicked()
            settle(timeout=0.3, until=lambda: False)
            self.assertEqual(self.window.get_size(), before, choice)

    def test_words_each_branch_changed_are_tinted_in_every_version(self):
        def words(choice, side):
            return [text for _, text in tagged(self.card.versions[choice].view.get_buffer(), f"word-{side}")]

        self.assertEqual(words("left", "left"), ["subtotal", "value", "value"])
        self.assertEqual(words("left", "right"), [])
        self.assertEqual(words("right", "right"), [", rounding=ROUND_HALF_UP"])
        self.assertEqual(words("right", "left"), [])
        self.assertEqual(words("candidate", "left"), ["subtotal", "value", "value"])
        self.assertEqual(words("candidate", "right"), [", rounding=ROUND_HALF_UP"])

        def label_words(choice, side):
            return [text for _, text in tagged(self.label_card.versions[choice].view.get_buffer(), f"word-{side}")]

        self.assertEqual((label_words("left", "left"), label_words("left", "right")), (["US$"], []))
        self.assertEqual((label_words("right", "right"), label_words("right", "left")), (["USD "], []))

    def test_accept_waits_for_every_conflict(self):
        window = self.open(two_conflicts())
        first, second = (window.cards[hunk] for hunk in window.result.hunks)
        self.assertEqual(window.status.get_text(), "2 conflicts to decide before you can accept.")
        self.assertEqual(window.counter.get_text(), "0 of 2 decided")
        self.assertIn("Conflict 1 of 2", first.title.get_text())
        self.assertIn("Conflict 2 of 2", second.title.get_text())

        second.versions["right"].take.clicked()
        settle()
        self.assertFalse(window.accept_button.get_sensitive())
        self.assertEqual(
            window.status.get_text(), "1 conflict to decide before you can accept (right taken for 1 conflict so far)."
        )
        self.assertEqual(self.pane(window)[1:6], ["<<<<<<< left", "a = 2", "=======", "a = 3", ">>>>>>> right"])
        self.assertEqual(self.pane(window)[-1], "b = 3")
        self.assertEqual((self.taken(first), self.taken(second)), ([], ["right"]))
        self.assertEqual(window.counter.get_text(), "1 of 2 decided")
        self.assertIn("settings.py line 8", second.title.get_text())

        first.versions["left"].take.clicked()
        settle()
        self.assertTrue(window.accept_button.get_sensitive())
        self.assertEqual(self.pane(window)[1:], ["a = 2", "keep_one = 0", "keep_two = 0", "b = 3"])
        self.assertIn("settings.py line 4", second.title.get_text())
        self.assertEqual(window.status.get_text(), "Left taken for 1 conflict, right taken for 1 conflict.")
        for card in (first, second):
            self.assertIsNone(card.versions["candidate"].view)
            for choice in ("left", "right"):
                self.assertTrue(card.versions[choice].view.get_mapped())
                self.assertEqual(self.shown(choice, card), card.hunk.text(choice))

    def test_no_candidate_is_offered_when_the_same_words_changed(self):
        window = self.open(conflicting())
        card = window.cards[window.result.hunks[0]]
        self.assertIsNone(card.versions["candidate"].take)
        self.assertIsNone(card.versions["candidate"].view)
        why = card.versions["candidate"].missing.get_text()
        self.assertIn("both branches add different text at the same place", why)
        self.assertEqual(window.counter.get_text(), "0 of 1 decided")
        self.assertEqual(self.shown("left", card), "    return sum(prices, 0)\n")
        self.assertEqual(self.shown("right", card), "    return sum(prices, 1)\n")
        card.versions["right"].take.clicked()
        settle()
        self.assertTrue(window.accept_button.get_sensitive())
        self.assertIn("    return sum(prices, 1)", self.pane(window))

    def test_version_that_deletes_the_lines_says_so_and_can_be_taken(self):
        window = self.open(merge([Source("a.txt", "a\nb\nc\n", "a\nc\n", "a\nR\nc\n")]))
        card = window.cards[window.result.hunks[0]]
        self.assertEqual(self.shown("left", card), "(removes these lines)\n")
        self.assertEqual(self.shown("right", card), "R\n")
        card.versions["left"].take.clicked()
        settle()
        self.assertEqual(self.pane(window)[1:], ["a", "c"])
        self.assertTrue(window.accept_button.get_sensitive())

    def test_deciding_the_rounding_brings_the_rename_and_its_flags_and_undoing_it_takes_them_away(self):
        caller = 'from pricing import total\nimport pricing\n\nprint(total([1, 2]), getattr(pricing, "total")([1]))\n'
        source = load_sources(parse_args(["--fixtures", str(CONFLICT_SET)]))[0]
        window = self.open(merge([source, Source("receipt.py", caller, caller, caller)]))
        rounding, label = (window.cards[hunk] for hunk in window.result.hunks)
        lookup = 'print(subtotal([1, 2]), getattr(pricing, "{}")([1]))'
        self.assertFalse(hasattr(window, "flag_list"))
        self.assertEqual(self.merged("receipt.py", window), caller.splitlines())

        self.take(rounding, "left")
        self.assertIn(lookup.format("total"), self.pane(window))
        rows = window.flag_list.get_children()
        self.assertEqual(len(rows), 1)
        self.assertTrue(window.flag_panel.get_mapped())
        self.assertTrue(rows[0].text.get_text().endswith('receipt.py line 4: "total" is looked up on pricing by name'))
        self.assertEqual(
            window.status.get_text().split(" Rename")[0],
            "1 conflict to decide and 1 flagged place to check before you can accept "
            "(left taken for 1 conflict so far).",
        )
        rows[0].rename.clicked()
        settle()
        self.assertIn(lookup.format("subtotal"), self.pane(window))
        self.assertFalse(window.accept_button.get_sensitive())

        # Deciding the label keeps the flag's answer, since the flag itself did not change.
        self.take(label, "right")
        self.assertIn(lookup.format("subtotal"), self.pane(window))
        self.assertEqual(window.flag_list.get_children(), [])
        self.assertFalse(window.flag_panel.get_visible())
        self.assertTrue(window.accept_button.get_sensitive())

        # With right the function keeps its name: nothing is carried and nothing is flagged.
        self.take(rounding, "right")
        self.assertEqual(self.merged("receipt.py", window), caller.splitlines())
        self.assertEqual((window.result.flags, window.renamed, window.pending), ([], [], []))
        self.assertFalse(window.flag_panel.get_visible())
        self.assertTrue(window.accept_button.get_sensitive())

        # Taking the rename again asks again.
        self.take(rounding, "candidate")
        self.assertIn(lookup.format("total"), self.pane(window))
        rows = window.flag_list.get_children()
        self.assertEqual(len(rows), 1)
        self.assertTrue(window.flag_panel.get_mapped())
        self.assertFalse(window.accept_button.get_sensitive())
        self.assertEqual(self.taken(label), ["right"])
        rows[0].rename.clicked()
        settle()
        self.assertTrue(window.accept_button.get_sensitive())
        window.accept_button.clicked()
        settle()
        self.assertEqual(run_receipt(self.out), (0, "3.00 1.00", ""))


if __name__ == "__main__":
    unittest.main()
