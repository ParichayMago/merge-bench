"""Three panes side by side: the left branch, the right branch and the merged result."""

from __future__ import annotations

from pathlib import Path

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

from .merge import Flag, Merge, MergeError, accept, shown_path  # noqa: E402
from .rename import source_lines  # noqa: E402

MARGIN = 10
FOCUS = "focus"
NUMBER = "number"
PANES = (("left", "Left branch"), ("right", "Right branch"), ("merged", "Merged result"))

# Mark kind -> (colour, legend text). Tints are translucent so they read on light and dark themes.
KINDS = {
    "left": ("#3584e4", "left edit"),
    "right": ("#e5a50a", "right edit"),
    "both": ("#9141ac", "same edit on both"),
    "carried": ("#2ec27e", "carried rename"),
    "check": ("#ff7800", "left for you to check"),
    "conflict": ("#e01b24", "conflict"),
}


def _rgba(colour: str, alpha: float) -> Gdk.RGBA:
    rgba = Gdk.RGBA()
    rgba.parse(colour)
    rgba.alpha = alpha
    return rgba


def code_between(buffer: Gtk.TextBuffer, start: Gtk.TextIter, end: Gtk.TextIter) -> str:
    """The text between two positions of a pane, without the line numbers."""
    tag = buffer.get_tag_table().lookup(NUMBER)
    parts = []
    position = start.copy()
    while position.compare(end) < 0:
        stop = position.copy()
        if not stop.forward_to_tag_toggle(tag) or stop.compare(end) > 0:
            stop = end.copy()
        if not position.has_tag(tag):
            parts.append(buffer.get_text(position, stop, False))
        position = stop
    return "".join(parts)


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


class Workbench(Gtk.Window):
    def __init__(self, result: Merge, out_dir: str | Path):
        super().__init__(title="Merge workbench")
        self.result = result
        self.out_dir = Path(out_dir)
        self.views: dict[str, Gtk.TextView] = {}
        self.scrollers: dict[str, Gtk.ScrolledWindow] = {}
        self.pending = list(result.flags)  # flags nobody has decided yet
        self.kept: list[Flag] = []  # flags read and left as written
        self.renamed: list[Flag] = []  # flags rewritten to the new name by hand
        self.focused: Flag | None = None
        self.accepted = False
        self._rows: dict[str, tuple[int, int]] = {}  # file -> (buffer line of its line 1, width of the number)
        # What tints each line of the merged pane; renaming a flag by hand adds to it.
        self._kinds = {merged.name: dict(merged.marks["merged"]) for merged in result.files}

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.add(root)

        panes = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=1, homogeneous=True)
        for side, title in PANES:
            panes.pack_start(self._pane(side, title), True, True, 0)
        root.pack_start(panes, True, True, 0)
        root.pack_start(Gtk.Separator(), False, False, 0)
        if result.flags:
            root.pack_start(self._flags(), False, False, 0)
        root.pack_start(self._footer(), False, False, 0)
        self._refresh()
        self._size_to_monitor()

        self.connect("key-press-event", self._on_key)

    def _size_to_monitor(self) -> None:
        # Big enough that no line has to wrap or scroll out of sight, when the screen allows it.
        longest = rows = 0
        for view in self.views.values():
            buffer = view.get_buffer()
            text = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), False)
            longest = max([longest, *(len(line.expandtabs()) for line in text.splitlines())])
            rows = max(rows, buffer.get_line_count())
        gutter = 2 * MARGIN + 24
        width = max(900, len(PANES) * (int(longest * self._char_width) + gutter))
        height = max(620, int(rows * self._line_height) + 160)
        if self.pending:
            height += 40 + 43 * min(len(self.pending), 4)
        display = Gdk.Display.get_default()
        monitor = display.get_primary_monitor() or display.get_monitor(0) if display else None
        if monitor:
            area = monitor.get_workarea()
            width = min(width, int(area.width * 0.92))
            height = min(height, int(area.height * 0.85))
        self.set_default_size(width, height)

    def _pane(self, side: str, title: str) -> Gtk.Widget:
        heading = Gtk.Label(xalign=0)
        heading.set_markup(f"<b>{title}</b>")
        heading.set_margin_start(10)
        heading.set_margin_top(8)
        heading.set_margin_bottom(8)

        view = Gtk.TextView(editable=False, cursor_visible=False, monospace=True)
        view.set_name(f"{side}-view")
        view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        view.set_left_margin(MARGIN)
        view.set_right_margin(MARGIN)
        view.set_top_margin(6)
        view.set_bottom_margin(10)
        sample = view.create_pango_layout("0" * 40).get_pixel_size()
        self._char_width, self._line_height = sample[0] / 40, sample[1]
        self._fill(view.get_buffer(), side)
        view.connect("copy-clipboard", self._on_copy)

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_overlay_scrolling(False)
        scroller.add(view)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.pack_start(heading, False, False, 0)
        box.pack_start(Gtk.Separator(), False, False, 0)
        box.pack_start(scroller, True, True, 0)
        self.views[side] = view
        self.scrollers[side] = scroller
        return box

    def _fill(self, buffer: Gtk.TextBuffer, side: str) -> None:
        buffer.create_tag("file", weight=Pango.Weight.BOLD, pixels_above_lines=4, pixels_below_lines=4)
        buffer.create_tag("note", foreground_rgba=_rgba("#888888", 1.0))
        buffer.create_tag(NUMBER, foreground_rgba=_rgba("#888888", 1.0))
        for kind, (colour, _) in KINDS.items():
            buffer.create_tag(kind, paragraph_background_rgba=_rgba(colour, 0.25))
        buffer.create_tag(FOCUS, background_rgba=_rgba(KINDS["check"][0], 0.85), weight=Pango.Weight.BOLD)

        end = buffer.get_end_iter
        for number, merged in enumerate(self.result.files):
            src = merged.source
            if number:
                buffer.insert(end(), "\n")
            buffer.insert_with_tags_by_name(end(), src.name, "file")
            buffer.insert_with_tags_by_name(end(), self._note(merged, side) + "\n", "file", "note")
            text = merged.merged if side == "merged" else getattr(src, side)
            marks = merged.marks[side]
            lines = source_lines(text)
            digits = len(str(len(lines)))
            flagged = set()
            if side == "merged":
                self._rows[src.name] = (buffer.get_line_count() - 1, digits + 2)
                flagged = {flag.line - 1 for flag in self.pending if flag.name == src.name}
            for index, line in enumerate(lines):
                # Numbering the source lines keeps a wrapped line from reading as two.
                number = f"{index + 1:>{digits}}  "
                tags = [self._hang(buffer, len(number), line)]
                if index in marks:
                    tags.append(marks[index])
                if index in flagged:
                    tags.append("check")
                buffer.insert_with_tags_by_name(end(), number, NUMBER, *tags)
                buffer.insert_with_tags_by_name(end(), line + "\n", *tags)

    def _hang(self, buffer: Gtk.TextBuffer, gutter: int, line: str) -> str:
        """Tag that sets a wrapped line's continuation one level deeper than the line itself."""
        expanded = line.expandtabs()
        depth = gutter + len(expanded) - len(expanded.lstrip()) + 4
        name = f"hang-{depth}"
        if buffer.get_tag_table().lookup(name) is None:
            buffer.create_tag(name, indent=-round(depth * self._char_width))
        return name

    def _note(self, merged, side: str) -> str:
        src = merged.source
        if side == "merged":
            if merged.conflicts:
                return f"  {merged.conflicts} conflict(s)"
            kinds = list(self._kinds[src.name].values())
            counts = [f"{kinds.count(kind)} {text}" for kind, (_, text) in KINDS.items() if kind in kinds]
            return "  " + " · ".join(counts) if counts else "  unchanged"
        parts = []
        if src.paths.get(side):
            parts.append(src.paths[side])
        if getattr(src, side) == src.base:
            parts.append("unchanged")
        return "  " + " · ".join(parts) if parts else ""

    def _flags(self) -> Gtk.Widget:
        """The occurrences the rename left alone, each to be looked at and decided."""
        heading = Gtk.Label(xalign=0)
        heading.set_markup(
            "<b>Left as written</b>  These might be the renamed function. Click one to see it in the "
            "merged result, then choose Rename if it is, or Keep as written if it is not."
        )
        heading.set_ellipsize(Pango.EllipsizeMode.END)
        heading.set_margin_start(10)
        heading.set_margin_top(8)
        heading.set_margin_bottom(4)

        self.flag_list = Gtk.ListBox()
        self.flag_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.flag_list.connect("row-activated", lambda _list, row: self.show_flag(row.flag))
        for flag in self.pending:
            self.flag_list.add(self._flag_row(flag))

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_propagate_natural_height(True)
        scroller.set_max_content_height(172)
        scroller.add(self.flag_list)

        self.flag_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.flag_panel.pack_start(heading, False, False, 0)
        self.flag_panel.pack_start(scroller, False, False, 0)
        self.flag_panel.pack_start(Gtk.Separator(), False, False, 0)
        return self.flag_panel

    def _flag_row(self, flag: Flag) -> Gtk.ListBoxRow:
        text = Gtk.Label(xalign=0)
        text.set_markup(
            f'<span foreground="{KINDS["check"][0]}">■</span> '
            f"{GLib.markup_escape_text(flag.name)} line {flag.line}: {GLib.markup_escape_text(flag.reason)}"
        )
        text.set_ellipsize(Pango.EllipsizeMode.END)
        text.set_tooltip_text(flag.reason)

        row = Gtk.ListBoxRow()
        row.flag = flag
        row.text = text
        row.rename = Gtk.Button(label="Rename")
        if flag.renameable:
            row.rename.set_tooltip_text(f"Rewrite this one occurrence as {flag.rename.new}")
        else:
            row.rename.set_sensitive(False)
            row.rename.set_tooltip_text(f"{flag.rename.old} is not spelled out here, so it cannot be rewritten for you")
        row.rename.connect("clicked", lambda _button: self.rename_flag(row))
        row.keep = Gtk.Button(label="Keep as written")
        row.keep.set_tooltip_text("You have read this occurrence and it stays as it is")
        row.keep.connect("clicked", lambda _button: self.keep_flag(row))

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        box.set_margin_start(10)
        box.set_margin_end(8)
        box.set_margin_top(2)
        box.set_margin_bottom(2)
        box.pack_start(text, True, True, 0)
        box.pack_end(row.keep, False, False, 0)
        box.pack_end(row.rename, False, False, 0)
        row.add(box)
        return row

    def _flag_range(self, flag: Flag) -> tuple[Gtk.TextIter, Gtk.TextIter]:
        """Where a flagged occurrence is in the merged pane now."""
        buffer = self.views["merged"].get_buffer()
        first, gutter = self._rows[flag.name]
        line = first + flag.line - 1
        # Occurrences renamed earlier on the line have pushed this one along.
        start = gutter + flag.start
        for other in self.renamed:
            if (other.name, other.line) == (flag.name, flag.line) and other.start < flag.start:
                start += len(other.rename.new) - len(other.rename.old)
        length = len(flag.rename.new) if flag in self.renamed else flag.end - flag.start
        return buffer.get_iter_at_line_offset(line, start), buffer.get_iter_at_line_offset(line, start + length)

    def _line_range(self, name: str, line: int) -> tuple[Gtk.TextIter, Gtk.TextIter]:
        buffer = self.views["merged"].get_buffer()
        start = buffer.get_iter_at_line(self._rows[name][0] + line - 1)
        end = start.copy()
        end.forward_line()
        return start, end

    def _clear_focus(self) -> None:
        buffer = self.views["merged"].get_buffer()
        buffer.remove_tag_by_name(FOCUS, buffer.get_start_iter(), buffer.get_end_iter())
        self.focused = None

    def _scroll_to(self, position: Gtk.TextIter) -> None:
        view = self.views["merged"]
        buffer = view.get_buffer()
        mark = buffer.get_mark(FOCUS)
        if mark is None:
            mark = buffer.create_mark(FOCUS, position, True)
        else:
            buffer.move_mark(mark, position)
        view.scroll_to_mark(mark, 0.0, True, 0.0, 0.4)

    def show_flag(self, flag: Flag) -> None:
        """Scroll the merged pane to a flagged occurrence and highlight it."""
        self._clear_focus()
        start, end = self._flag_range(flag)
        self.views["merged"].get_buffer().apply_tag_by_name(FOCUS, start, end)
        self._scroll_to(start)
        self.focused = flag

    def keep_flag(self, row: Gtk.ListBoxRow) -> None:
        """Record that a flagged occurrence was read and stays as written."""
        self.kept.append(row.flag)
        self._decided(row)

    def rename_flag(self, row: Gtk.ListBoxRow) -> None:
        """Rewrite one flagged occurrence to the new name, and nothing else on its line."""
        flag = row.flag
        buffer = self.views["merged"].get_buffer()
        if self.focused == flag:
            self._clear_focus()
        start, end = self._flag_range(flag)
        tags = start.get_tags()
        buffer.delete(start, end)
        buffer.insert_with_tags(start, flag.rename.new, *tags)
        self.renamed.append(flag)

        # The line now reads like any other the rename was carried into.
        index = flag.line - 1
        start, end = self._line_range(flag.name, flag.line)
        if self._kinds[flag.name].get(index) not in (None, "carried"):
            buffer.remove_tag_by_name(self._kinds[flag.name][index], start, end)
        buffer.apply_tag_by_name("carried", start, end)
        self._kinds[flag.name][index] = "carried"
        self._renote(flag.name)
        self._scroll_to(self._flag_range(flag)[0])
        self._decided(row)

    def _renote(self, name: str) -> None:
        """Bring the counts beside a file's name in the merged pane up to date."""
        buffer = self.views["merged"].get_buffer()
        merged = next(merged for merged in self.result.files if merged.name == name)
        start = buffer.get_iter_at_line_offset(self._rows[name][0] - 1, len(name))
        end = start.copy()
        if not end.ends_line():
            end.forward_to_line_end()
        buffer.delete(start, end)
        buffer.insert_with_tags_by_name(start, self._note(merged, "merged"), "file", "note")

    def _decided(self, row: Gtk.ListBoxRow) -> None:
        flag = row.flag
        self.pending.remove(flag)
        if self.focused == flag:
            self._clear_focus()
        if not any((other.name, other.line) == (flag.name, flag.line) for other in self.pending):
            self.views["merged"].get_buffer().remove_tag_by_name("check", *self._line_range(flag.name, flag.line))
        self.flag_list.remove(row)
        if not self.pending:
            self.flag_panel.set_no_show_all(True)
            self.flag_panel.hide()
        self._refresh()

    def _footer(self) -> Gtk.Widget:
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        bar.set_border_width(8)

        self.status = Gtk.Label(xalign=0)
        self.status.set_ellipsize(Pango.EllipsizeMode.END)
        bar.pack_start(self.status, True, True, 0)

        used = {kind for merged in self.result.files for marks in merged.marks.values() for kind in marks.values()}
        if self.result.flags:
            used.update(("check", "carried"))
        for kind, (colour, text) in KINDS.items():
            if kind in used:
                legend = Gtk.Label()
                legend.set_markup(f'<span foreground="{colour}">■</span> {text}')
                bar.pack_start(legend, False, False, 0)

        self.accept_button = Gtk.Button.new_with_mnemonic("_Accept merge")
        self.accept_button.set_name("accept")
        self.accept_button.get_style_context().add_class("suggested-action")
        self.accept_button.connect("clicked", self._on_accept)
        bar.pack_end(self.accept_button, False, False, 0)
        return bar

    def _decisions(self) -> str:
        counts = []
        if self.renamed:
            counts.append(f"{len(self.renamed)} renamed")
        if self.kept:
            counts.append(f"{len(self.kept)} kept as written")
        return ", ".join(counts)

    def _summary(self) -> str:
        result = self.result
        if not result.clean:
            return f"{result.conflicts} conflict(s) to resolve before this merge can be accepted."
        decisions = self._decisions()
        parts = []
        if self.pending:
            count = len(self.pending)
            so_far = f" ({decisions} so far)" if decisions else ""
            parts.append(f"{count} flagged place{'s' if count != 1 else ''} to check before you can accept{so_far}.")
        elif decisions:
            parts.append(f"{decisions}.")
        parts.append("Both sides merge cleanly.")
        for rename in result.renames:
            carried = [c for c in result.carried if c.rename == rename]
            if carried:
                where = _join([f"{c.name} ({c.places} place{'s' if c.places != 1 else ''})" for c in carried])
                parts.append(f"Rename {rename.old} → {rename.new} carried into {where}.")
        return " ".join(parts)

    def _set_status(self, text: str) -> None:
        self.status.set_text(text)
        self.status.set_tooltip_text(text)

    def _refresh(self) -> None:
        self.accept_button.set_sensitive(self.result.clean and not self.pending and not self.accepted)
        if not self.accepted:
            self._set_status(self._summary())

    def _on_accept(self, _button: Gtk.Button) -> None:
        try:
            written = accept(self.result, self.out_dir, kept=self.kept, renamed=self.renamed)
        except (MergeError, OSError) as error:
            self._set_status(f"Could not accept the merge: {error}")
            return
        self.accepted = True
        self.accept_button.set_sensitive(False)
        self.accept_button.set_label("Accepted")
        decisions = self._decisions()
        how = f"Accepted with {decisions}." if decisions else "Accepted."
        self._set_status(f"{how} Wrote " + _join([shown_path(path) for path in written]) + ".")

    def _on_copy(self, view: Gtk.TextView) -> None:
        buffer = view.get_buffer()
        bounds = buffer.get_selection_bounds()
        if bounds:
            clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            clipboard.set_text(code_between(buffer, *bounds), -1)
        view.stop_emission_by_name("copy-clipboard")

    def _on_key(self, _window: Gtk.Window, event: Gdk.EventKey) -> bool:
        control = event.state & Gdk.ModifierType.CONTROL_MASK
        if control and event.keyval in (Gdk.KEY_w, Gdk.KEY_q):
            self.close()
            return True
        return False


def run(result: Merge, out_dir: str | Path) -> None:
    if not Gtk.init_check()[0]:
        raise MergeError("no display to open the workbench on")
    window = Workbench(result, out_dir)
    window.connect("destroy", Gtk.main_quit)
    window.show_all()
    Gtk.main()
