"""Three panes side by side: the left branch, the right branch and the merged result."""

from __future__ import annotations

import os
from pathlib import Path

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

from .merge import Merge, MergeError, accept  # noqa: E402

MARGIN = 10
FLAGS_SHOWN = 6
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

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.add(root)

        panes = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=1, homogeneous=True)
        for side, title in PANES:
            panes.pack_start(self._pane(side, title), True, True, 0)
        root.pack_start(panes, True, True, 0)
        root.pack_start(Gtk.Separator(), False, False, 0)
        if result.flags:
            root.pack_start(self._flags(), False, False, 0)
            root.pack_start(Gtk.Separator(), False, False, 0)
        root.pack_start(self._footer(), False, False, 0)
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

        end = buffer.get_end_iter
        for number, merged in enumerate(self.result.files):
            src = merged.source
            if number:
                buffer.insert(end(), "\n")
            buffer.insert_with_tags_by_name(end(), src.name, "file")
            buffer.insert_with_tags_by_name(end(), self._note(merged, side) + "\n", "file", "note")
            text = merged.merged if side == "merged" else getattr(src, side)
            marks = merged.marks[side]
            lines = text.splitlines()
            digits = len(str(len(lines)))
            for index, line in enumerate(lines):
                # Numbering the source lines keeps a wrapped line from reading as two.
                number = f"{index + 1:>{digits}}  "
                tags = [self._hang(buffer, len(number), line)]
                if index in marks:
                    tags.append(marks[index])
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
            kinds = list(merged.marks[side].values())
            counts = [f"{kinds.count(kind)} {text}" for kind, (_, text) in KINDS.items() if kind in kinds]
            return "  " + " · ".join(counts) if counts else "  unchanged"
        parts = []
        if src.paths.get(side):
            parts.append(src.paths[side])
        if getattr(src, side) == src.base:
            parts.append("unchanged")
        return "  " + " · ".join(parts) if parts else ""

    def _flags(self) -> Gtk.Widget:
        """What the rename did not dare rewrite, one line each."""
        flags = self.result.flags
        colour = KINDS["check"][0]
        lines = [
            f'<span foreground="{colour}">■</span> {GLib.markup_escape_text(flag.name)} line {flag.line}: '
            f"{GLib.markup_escape_text(flag.reason)}"
            for flag in flags[:FLAGS_SHOWN]
        ]
        if len(flags) > FLAGS_SHOWN:
            lines.append(f"and {len(flags) - FLAGS_SHOWN} more")
        self.flag_list = Gtk.Label(xalign=0)
        self.flag_list.set_markup("\n".join(lines))
        self.flag_list.set_line_wrap(True)
        self.flag_list.set_selectable(True)
        self.flag_list.set_margin_start(8)
        self.flag_list.set_margin_end(8)
        self.flag_list.set_margin_top(6)
        self.flag_list.set_margin_bottom(6)
        return self.flag_list

    def _footer(self) -> Gtk.Widget:
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        bar.set_border_width(8)

        self.status = Gtk.Label(label=self._summary(), xalign=0)
        self.status.set_ellipsize(Pango.EllipsizeMode.END)
        self.status.set_tooltip_text(self.status.get_text())
        bar.pack_start(self.status, True, True, 0)

        used = {kind for merged in self.result.files for marks in merged.marks.values() for kind in marks.values()}
        for kind, (colour, text) in KINDS.items():
            if kind in used:
                legend = Gtk.Label()
                legend.set_markup(f'<span foreground="{colour}">■</span> {text}')
                bar.pack_start(legend, False, False, 0)

        self.accept_button = Gtk.Button.new_with_mnemonic("_Accept merge")
        self.accept_button.set_name("accept")
        self.accept_button.get_style_context().add_class("suggested-action")
        self.accept_button.set_sensitive(self.result.clean)
        self.accept_button.connect("clicked", self._on_accept)
        bar.pack_end(self.accept_button, False, False, 0)
        return bar

    def _summary(self) -> str:
        result = self.result
        if not result.clean:
            return f"{result.conflicts} conflict(s) to resolve before this merge can be accepted."
        parts = ["Both sides merge cleanly."]
        for rename in result.renames:
            carried = [c for c in result.carried if c.rename == rename]
            if carried:
                where = _join([f"{c.name} ({c.places} place{'s' if c.places != 1 else ''})" for c in carried])
                parts.append(f"Rename {rename.old} → {rename.new} carried into {where}.")
        if result.flags:
            count = len(result.flags)
            parts.append(f"{count} place{'s' if count != 1 else ''} left as written for you to check.")
        return " ".join(parts)

    def _set_status(self, text: str) -> None:
        self.status.set_text(text)
        self.status.set_tooltip_text(text)

    def _on_accept(self, _button: Gtk.Button) -> None:
        try:
            written = accept(self.result, self.out_dir)
        except (MergeError, OSError) as error:
            self._set_status(f"Could not accept the merge: {error}")
            return
        self.accept_button.set_sensitive(False)
        self.accept_button.set_label("Accepted")
        self._set_status("Accepted. Wrote " + _join([os.path.relpath(path) for path in written]) + ".")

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
