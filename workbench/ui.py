"""Three panes side by side: the left branch, the right branch and the merged result."""

from __future__ import annotations

from pathlib import Path

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

from .merge import Flag, Hunk, Merge, MergeError, accept, changed_spans, decide, resolved, shown_path  # noqa: E402
from .rename import source_lines  # noqa: E402

MARGIN = 10
CONFLICTS_HEIGHT = 320  # the conflicts scroll once they are taller than this, or than a share of the screen
FOCUS = "focus"
NUMBER = "number"
PANES = (("left", "Left branch"), ("right", "Right branch"), ("merged", "Merged result"))
# The versions of a conflict, in the order of the panes above them:
# (choice, title, button, as counted in the status line).
VERSIONS = (
    ("left", "Left branch", "Take _left", "left"),
    ("right", "Right branch", "Take _right", "right"),
    ("candidate", "Merged candidate", "Take _candidate", "merged candidate"),
)

# Mark kind -> (colour, legend text). Tints are translucent so they read on light and dark themes.
KINDS = {
    "left": ("#3584e4", "left edit"),
    "right": ("#e5a50a", "right edit"),
    "both": ("#9141ac", "same edit on both"),
    "mixed": ("#00a3a3", "both edits combined"),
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


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'s' if number != 1 else ''}"


CSS = b"""
.version { border: 2px solid transparent; padding: 4px 6px 6px 6px; }
.version.taken { border-color: @theme_selected_bg_color; }
.fold { padding: 0 8px 0 2px; min-height: 0; }
"""


def _style() -> None:
    screen = Gdk.Screen.get_default()
    if screen is not None and not getattr(_style, "done", False):
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        _style.done = True


class Workbench(Gtk.Window):
    def __init__(self, result: Merge, out_dir: str | Path):
        super().__init__(title="Merge workbench")
        self.result = result
        self.out_dir = Path(out_dir)
        self.views: dict[str, Gtk.TextView] = {}
        self.scrollers: dict[str, Gtk.ScrolledWindow] = {}
        self.picks: dict[Hunk, str] = dict(result.picks)  # the version taken for each decided conflict
        self.cards: dict[Hunk, Gtk.Box] = {}
        self.pending = list(result.flags)  # flags nobody has decided yet
        self.kept: list[Flag] = []  # flags read and left as written
        self.renamed: list[Flag] = []  # flags rewritten to the new name by hand
        self.focused: Flag | None = None
        self.accepted = False
        # When and where a click last folded or opened a conflict, moving what is under the pointer.
        self._moved: tuple[int, float, float] | None = None
        self._rows: dict[str, tuple[int, int]] = {}  # file -> (buffer line of its line 1, width of the number)
        # What tints each line of the merged pane; renaming a flag by hand adds to it.
        self._kinds = {merged.name: dict(merged.marks["merged"]) for merged in result.files}
        _style()

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.add(root)

        panes = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=1, homogeneous=True)
        for side, title in PANES:
            panes.pack_start(self._pane(side, title), True, True, 0)
        root.pack_start(panes, True, True, 0)
        root.pack_start(Gtk.Separator(), False, False, 0)
        # Conflicts to decide, then flagged occurrences to check; each only when there are some.
        self.panels = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        root.pack_start(self.panels, False, False, 0)
        if result.hunks:
            self.panels.pack_start(self._conflicts(), False, False, 0)
        if result.flags:
            self.panels.pack_start(self._flags(), False, False, 0)
        root.pack_start(self._footer(), False, False, 0)
        self._show_picks()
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
        if self.cards:
            # Room for every version of every conflict, up to a share of the screen; past that they scroll.
            limit = max(CONFLICTS_HEIGHT, int(monitor.get_workarea().height * 0.4)) if monitor else CONFLICTS_HEIGHT
            self.conflict_scroller.set_max_content_height(limit)
            cards = 0
            for hunk in self.cards:
                lines = max(len(source_lines(text or "")) for text in (hunk.left, hunk.right, hunk.candidate))
                cards += (int(lines * self._line_height) + 84) if self.is_open(hunk) else 34
            height += min(limit, cards) + 40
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
        self._tags(view.get_buffer())
        self._fill(view.get_buffer(), side)
        view.connect("copy-clipboard", self._on_copy)

        scroller = Gtk.ScrolledWindow()
        # Lines wrap at whatever width the pane is given; the text must not set that width itself,
        # or new text in a pane could push the window wider.
        scroller.set_policy(Gtk.PolicyType.EXTERNAL, Gtk.PolicyType.AUTOMATIC)
        scroller.set_overlay_scrolling(False)
        scroller.add(view)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.pack_start(heading, False, False, 0)
        box.pack_start(Gtk.Separator(), False, False, 0)
        box.pack_start(scroller, True, True, 0)
        self.views[side] = view
        self.scrollers[side] = scroller
        return box

    def _tags(self, buffer: Gtk.TextBuffer) -> None:
        buffer.create_tag("file", weight=Pango.Weight.BOLD, pixels_above_lines=4, pixels_below_lines=4)
        buffer.create_tag("note", foreground_rgba=_rgba("#888888", 1.0))
        buffer.create_tag(NUMBER, foreground_rgba=_rgba("#888888", 1.0))
        for kind, (colour, _) in KINDS.items():
            buffer.create_tag(kind, paragraph_background_rgba=_rgba(colour, 0.25))
        buffer.create_tag(FOCUS, background_rgba=_rgba(KINDS["check"][0], 0.85), weight=Pango.Weight.BOLD)
        # The words an edit changed, in the versions of a conflict.
        for side in ("left", "right"):
            buffer.create_tag(f"word-{side}", background_rgba=_rgba(KINDS[side][0], 0.35))

    def _fill(self, buffer: Gtk.TextBuffer, side: str) -> None:
        texts = resolved(self.result, self.renamed) if side == "merged" else {}
        end = buffer.get_end_iter
        for number, merged in enumerate(self.result.files):
            src = merged.source
            if number:
                buffer.insert(end(), "\n")
            buffer.insert_with_tags_by_name(end(), src.name, "file")
            buffer.insert_with_tags_by_name(end(), self._note(merged, side) + "\n", "file", "note")
            text = texts[src.name] if side == "merged" else getattr(src, side)
            marks = self._kinds[src.name] if side == "merged" else merged.marks[side]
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
                return f"  {_count(merged.conflicts, 'conflict')} to decide"
            kinds = list(self._kinds[src.name].values())
            counts = [f"{kinds.count(kind)} {text}" for kind, (_, text) in KINDS.items() if kind in kinds]
            return "  " + " · ".join(counts) if counts else "  unchanged"
        parts = []
        if src.paths.get(side):
            parts.append(src.paths[side])
        if getattr(src, side) == src.base:
            parts.append("unchanged")
        return "  " + " · ".join(parts) if parts else ""

    def _conflicts(self) -> Gtk.Widget:
        """Every conflict as one decision: its versions side by side, each with a button to take it."""
        title = Gtk.Label(xalign=0)
        title.set_markup("<b>Conflicts</b>")
        self.counter = Gtk.Label(xalign=0)
        self.counter.set_name("decided")
        about = Gtk.Label(xalign=0)
        about.set_text(
            "Both branches changed these lines, so nothing is chosen for you. "
            "Take one version of each. A decided conflict folds to one row; open it to reread what you "
            "gave up or to change your mind."
        )
        about.set_ellipsize(Pango.EllipsizeMode.END)
        heading = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        heading.pack_start(title, False, False, 0)
        heading.pack_start(self.counter, False, False, 0)
        heading.pack_start(about, True, True, 0)
        heading.set_margin_start(10)
        heading.set_margin_end(10)
        heading.set_margin_top(8)
        heading.set_margin_bottom(4)

        cards = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        for hunk in self.result.hunks:
            self.cards[hunk] = self._card(hunk)
            cards.pack_start(self.cards[hunk], False, False, 0)

        # The versions of a conflict scroll together, so their lines stay beside each other.
        self.conflict_scroller = Gtk.ScrolledWindow()
        self.conflict_scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.conflict_scroller.set_overlay_scrolling(False)
        self.conflict_scroller.set_propagate_natural_height(True)
        self.conflict_scroller.set_max_content_height(CONFLICTS_HEIGHT)
        self.conflict_scroller.add(cards)

        self.conflict_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.conflict_panel.pack_start(heading, False, False, 0)
        self.conflict_panel.pack_start(self.conflict_scroller, False, False, 0)
        self.conflict_panel.pack_start(Gtk.Separator(), False, False, 0)
        return self.conflict_panel

    def _card(self, hunk: Hunk) -> Gtk.Box:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        card.hunk = hunk
        # One row says which conflict this is and what was taken for it. Undecided, the row is
        # plain text over the versions; decided, it is a button that folds them away and back.
        card.title = Gtk.Label(xalign=0)
        card.title.set_margin_start(10)
        card.title.set_margin_bottom(2)
        card.row = Gtk.Label(xalign=0)
        card.arrow = Gtk.Image()
        inside = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        inside.pack_start(card.arrow, False, False, 0)
        inside.pack_start(card.row, False, False, 0)
        card.toggle = Gtk.Button(relief=Gtk.ReliefStyle.NONE)
        card.toggle.set_name("fold")
        card.toggle.get_style_context().add_class("fold")
        card.toggle.add(inside)
        card.toggle.set_margin_start(2)
        card.toggle.connect("clicked", lambda _button: self.set_open(hunk, not self.is_open(hunk)))
        card.where = Gtk.Label(xalign=0)
        card.where.set_ellipsize(Pango.EllipsizeMode.END)
        card.where.get_style_context().add_class("dim-label")
        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        head.pack_start(card.title, False, False, 0)
        head.pack_start(card.toggle, False, False, 0)
        head.pack_start(card.where, True, True, 0)
        card.pack_start(head, False, False, 0)

        # The same three columns as the panes, so each version sits under the pane it belongs to.
        card.columns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=1, homogeneous=True)
        card.versions = {}
        for choice, title, take, _ in VERSIONS:
            card.versions[choice] = self._version(hunk, choice, title, take)
            card.columns.pack_start(card.versions[choice], True, True, 0)
        card.pack_start(card.columns, False, False, 0)
        # Which of these show is this window's to say, not show_all's.
        for widget in (card.title, card.toggle, card.columns):
            widget.show_all()
            widget.set_no_show_all(True)
        card.columns.set_visible(hunk not in self.picks)
        return card

    def is_open(self, hunk: Hunk) -> bool:
        """Whether a conflict's versions are on screen, rather than folded to its one row."""
        return self.cards[hunk].columns.get_visible()

    def set_open(self, hunk: Hunk, wanted: bool) -> None:
        """Fold a decided conflict to its row, or open it again. Only what is on screen changes."""
        card = self.cards[hunk]
        wanted = wanted or hunk not in self.picks  # an undecided conflict needs its versions to be decided
        if wanted == self.is_open(hunk):
            return
        card.columns.set_visible(wanted)
        self._show_fold(card)
        self._moved = self._click()
        if wanted:
            # Its versions take room from the panes; keep the lines they are about in sight.
            self._scroll_to_hunk(hunk)

    def _show_fold(self, card: Gtk.Box) -> None:
        showing = card.columns.get_visible()
        card.arrow.set_from_icon_name("pan-down-symbolic" if showing else "pan-end-symbolic", Gtk.IconSize.BUTTON)
        card.toggle.set_tooltip_text("Fold this conflict to one row" if showing else "Show its versions again")

    def _version(self, hunk: Hunk, choice: str, title: str, take: str) -> Gtk.Box:
        """One version of a conflict: what it is, its lines, and the button that takes it."""
        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        column.get_style_context().add_class("version")
        column.title = title
        column.heading = Gtk.Label(xalign=0)
        column.heading.set_ellipsize(Pango.EllipsizeMode.END)
        # The button sits beside the title, where it stays in reach however long the version is.
        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        head.pack_start(column.heading, True, True, 0)
        column.pack_start(head, False, False, 0)

        text = getattr(hunk, choice)
        column.view = column.take = column.take_label = None
        if text is None:
            # Nothing to take, so no button: the column says why instead.
            column.missing = Gtk.Label(xalign=0, yalign=0)
            column.missing.set_text(
                f"No candidate for this one: {hunk.no_candidate}, so their edits cannot be combined for you. "
                "Take the left or the right version."
            )
            column.missing.set_line_wrap(True)
            column.missing.set_max_width_chars(40)
            column.missing.set_margin_start(MARGIN)
            column.missing.set_margin_top(4)
            column.pack_start(column.missing, True, True, 0)
            return column

        view = Gtk.TextView(editable=False, cursor_visible=False, monospace=True)
        view.set_name(f"{choice}-version")
        view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        view.set_left_margin(MARGIN)
        view.set_right_margin(MARGIN)
        view.set_top_margin(4)
        view.set_bottom_margin(4)
        buffer = view.get_buffer()
        self._tags(buffer)
        shown = text[:-2] if text.endswith("\r\n") else text[:-1] if text.endswith(("\r", "\n")) else text
        for line in source_lines(shown, keepends=True):
            buffer.insert_with_tags_by_name(buffer.get_end_iter(), line, self._hang(buffer, 0, line))
        if not text:
            buffer.insert_with_tags_by_name(buffer.get_end_iter(), "(removes these lines)", "note")
        # Tint the words each branch's edit put there, so the versions can be told apart at a glance.
        words = {
            "left": {"left": changed_spans(hunk.base, text)},
            "right": {"right": changed_spans(hunk.base, text)},
            "candidate": {"left": changed_spans(hunk.right, text), "right": changed_spans(hunk.left, text)},
        }[choice]
        for side, spans in words.items():
            for span in spans:
                start, end = (buffer.get_iter_at_offset(min(offset, len(shown))) for offset in span)
                buffer.apply_tag_by_name(f"word-{side}", start, end)
        column.view = view
        # As wide as its column, and kept as tall as its lines come to once they wrap at that
        # width, so a version is never cut short; a text view does not ask for that height itself.
        frame = Gtk.ScrolledWindow()
        frame.set_policy(Gtk.PolicyType.EXTERNAL, Gtk.PolicyType.EXTERNAL)
        frame.add(view)
        # A first guess, for before the view has a width to wrap at.
        rows = buffer.get_line_count()
        frame.set_min_content_height(int(rows * self._line_height) + view.get_top_margin() + view.get_bottom_margin())
        view.connect("size-allocate", self._on_version_width, frame)
        column.pack_start(frame, True, True, 0)

        column.take = Gtk.Button.new_with_mnemonic(take)
        column.take_label = take
        column.take.set_name(f"take-{choice}")
        column.take.connect("clicked", self._on_take_clicked, hunk, choice)
        column.take.connect("mnemonic-activate", self._on_take_shortcut, hunk, choice)
        head.pack_end(column.take, False, False, 0)
        return column

    def _on_version_width(self, view: Gtk.TextView, allocation: Gdk.Rectangle, frame: Gtk.ScrolledWindow) -> None:
        if getattr(view, "fitted_width", None) != allocation.width:
            view.fitted_width = allocation.width
            # Measured once the view has wrapped its lines again, which it does before idle time.
            GLib.idle_add(self._fit_version, view, frame)

    def _fit_version(self, view: Gtk.TextView, frame: Gtk.ScrolledWindow) -> bool:
        if view.get_realized():
            top, height = view.get_line_yrange(view.get_buffer().get_end_iter())
            wanted = top + height + view.get_top_margin() + view.get_bottom_margin()
            if frame.get_min_content_height() != wanted:
                frame.set_min_content_height(wanted)
        return GLib.SOURCE_REMOVE

    @staticmethod
    def _click() -> tuple[int, float, float] | None:
        """When and where on the screen the click being handled happened, if it is a click."""
        event = Gtk.get_current_event()
        if event is None or event.type != Gdk.EventType.BUTTON_RELEASE:
            return None
        return (event.get_time(), *event.get_root_coords()[1:])

    def _on_take_clicked(self, _button: Gtk.Button, hunk: Hunk, choice: str) -> None:
        # Folding or opening a conflict moves the others, and can put one of their buttons under
        # the pointer. The second click of a double click must not decide a conflict that way;
        # a click anywhere else is meant, however soon it comes.
        click = self._click()
        if click is not None and self._moved is not None:
            settings = self.get_settings()
            soon = 0 <= click[0] - self._moved[0] <= settings.get_property("gtk-double-click-time")
            reach = settings.get_property("gtk-double-click-distance")
            if soon and all(abs(now - then) <= reach for now, then in zip(click[1:], self._moved[1:])):
                return
        self.take(hunk, choice)

    def _on_take_shortcut(self, _button: Gtk.Button, cycling: bool, hunk: Hunk, choice: str) -> bool:
        if cycling:
            return False  # something else shares the shortcut: GTK moves between the two
        # GTK would hold the press a quarter of a second before it counted as a click, and drop
        # an Alt+A typed in that time. Taking the version at once lets Accept follow straight away.
        self.take(hunk, choice)
        return True

    def take(self, hunk: Hunk, choice: str) -> None:
        """Decide a conflict, or change the decision; the merged result is rebuilt from the picks."""
        if self.accepted or self.picks.get(hunk) == choice:
            return
        first = hunk not in self.picks
        focus = self.get_focus()
        held = focus is not None and focus.is_ancestor(self.cards[hunk])
        try:
            result = decide(self.result, {**self.picks, hunk: choice})
        except MergeError as error:
            self._set_status(f"Could not take that version: {error}")
            return
        self.result = result
        self.picks = dict(result.picks)
        # Decisions about flags stand for the occurrences that are still flagged the same way.
        self.kept = [flag for flag in self.kept if flag in result.flags]
        self.renamed = [flag for flag in self.renamed if flag in result.flags]
        self.pending = [flag for flag in result.flags if flag not in self.kept and flag not in self.renamed]
        self._kinds = {merged.name: dict(merged.marks["merged"]) for merged in result.files}
        for flag in self.renamed:
            self._kinds[flag.name][flag.line - 1] = "carried"

        self.focused = None
        buffer = self.views["merged"].get_buffer()
        buffer.set_text("")
        self._fill(buffer, "merged")
        self._show_flags()
        self._show_picks()
        if first:
            # Decided, it folds to its row and hands the room back to the panes. A change of
            # mind in a conflict opened again leaves it open, to go on comparing.
            self.set_open(hunk, False)
            if held:
                # The button that was pressed is out of sight; its row is where the keyboard goes on.
                self.cards[hunk].toggle.grab_focus()
        self._show_legend()
        self._refresh()
        self._scroll_to_hunk(hunk)

    def _scroll_to_hunk(self, hunk: Hunk) -> None:
        merged = next(merged for merged in self.result.files if merged.name == hunk.name)
        buffer = self.views["merged"].get_buffer()
        self._scroll_to(buffer.get_iter_at_line(self._rows[hunk.name][0] + merged.spans[hunk][0]))

    def _show_picks(self) -> None:
        """Bring every conflict's row, outline and buttons in line with what has been taken."""
        lines = {hunk: merged.spans[hunk][0] + 1 for merged in self.result.files for hunk in merged.hunks}
        if self.cards:
            self.counter.set_text(f"{len(self.picks)} of {len(self.cards)} decided")
        # Alt+L, Alt+R and Alt+C belong to the first conflict still undecided, so that each
        # shortcut means one button however many conflicts there are.
        undecided = [hunk for hunk in self.cards if hunk not in self.picks]
        current = undecided[0] if undecided and not self.accepted else None
        for number, (hunk, card) in enumerate(self.cards.items(), 1):
            taken = self.picks.get(hunk)
            which = f"<b>Conflict {number} of {len(self.cards)}</b>"
            card.title.set_markup(f'{which}, <span foreground="{KINDS["conflict"][0]}">undecided</span>')
            if taken:
                card.row.set_markup(f"{which}, took {card.versions[taken].title.lower()}")
            card.where.set_text(f"{hunk.name} line {lines[hunk]}")
            card.title.set_visible(not taken)
            card.toggle.set_visible(bool(taken))
            if not taken:
                card.columns.set_visible(True)
            self._show_fold(card)
            for choice, column in card.versions.items():
                style = column.get_style_context()
                if choice == taken:
                    style.add_class("taken")
                    column.heading.set_markup(f"<b>{column.title}</b>  ✓ taken")
                else:
                    style.remove_class("taken")
                    column.heading.set_markup(f"<b>{column.title}</b>" + ("  not taken" if taken else ""))
                if column.take is not None:
                    label = column.take_label if hunk == current else column.take_label.replace("_", "")
                    column.take.set_label("✓ Taken" if choice == taken else label)
                    column.take.set_sensitive(choice != taken and not self.accepted)

    def _show_flags(self) -> None:
        """List the flags of the merge as it now stands; taking a version can add or drop some."""
        if not hasattr(self, "flag_list"):
            if not self.result.flags:
                return
            self.panels.pack_start(self._flags(), False, False, 0)
        else:
            for row in self.flag_list.get_children():
                self.flag_list.remove(row)
            for flag in self.pending:
                self.flag_list.add(self._flag_row(flag))
        self.flag_panel.set_no_show_all(not self.pending)
        if self.pending:
            self.flag_panel.show_all()
        else:
            self.flag_panel.hide()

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

        self.legend = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        bar.pack_start(self.legend, False, False, 0)
        self._show_legend()

        self.accept_button = Gtk.Button.new_with_mnemonic("_Accept merge")
        self.accept_button.set_name("accept")
        self.accept_button.get_style_context().add_class("suggested-action")
        self.accept_button.connect("clicked", self._on_accept)
        bar.pack_end(self.accept_button, False, False, 0)
        return bar

    def _show_legend(self) -> None:
        for entry in self.legend.get_children():
            self.legend.remove(entry)
        used = {kind for merged in self.result.files for marks in merged.marks.values() for kind in marks.values()}
        if self.result.flags:
            used.update(("check", "carried"))
        for kind, (colour, text) in KINDS.items():
            if kind in used:
                entry = Gtk.Label()
                entry.set_markup(f'<span foreground="{colour}">■</span> {text}')
                self.legend.pack_start(entry, False, False, 0)
        self.legend.show_all()

    def _decisions(self) -> str:
        counts = []
        taken = list(self.picks.values())
        for choice, _, _, short in VERSIONS:
            if choice in taken:
                counts.append(f"{short} taken for {_count(taken.count(choice), 'conflict')}")
        if self.renamed:
            counts.append(f"{len(self.renamed)} renamed")
        if self.kept:
            counts.append(f"{len(self.kept)} kept as written")
        return ", ".join(counts)

    def _summary(self) -> str:
        result = self.result
        decisions = self._decisions()
        waiting = []
        if result.conflicts:
            waiting.append(f"{_count(result.conflicts, 'conflict')} to decide")
        if self.pending:
            waiting.append(f"{_count(len(self.pending), 'flagged place')} to check")
        parts = []
        if waiting:
            so_far = f" ({decisions} so far)" if decisions else ""
            parts.append(f"{' and '.join(waiting)} before you can accept{so_far}.")
        elif decisions:
            parts.append(f"{decisions[0].upper()}{decisions[1:]}.")
        if not result.hunks:
            parts.append("Both sides merge cleanly.")
        for rename in result.renames:
            carried = [c for c in result.carried if c.rename == rename]
            if carried:
                where = _join([f"{c.name} ({_count(c.places, 'place')})" for c in carried])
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
        self._show_picks()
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
