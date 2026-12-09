"""Three-way merge of a few Python files, with function renames carried into callers."""

from __future__ import annotations

import ast
import difflib
import os
import re
import subprocess
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from itertools import accumulate
from pathlib import Path, PurePosixPath

from .rename import Rename, carry_rename, defines_only_new, find_renames, source_lines


CHOICES = ("left", "right", "candidate")

_TOKEN = re.compile(r"\w+|\r\n|[\r\n]|[^\S\r\n]+|[^\w\s]")
_MARKER_RUN = re.compile(r"<+|\|+|=+|>+")


class MergeError(Exception):
    pass


@dataclass(frozen=True)
class Source:
    """One file of the merge. `name` is its path in the merged tree."""

    name: str
    base: str
    left: str
    right: str
    paths: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Carried:
    rename: Rename
    name: str
    places: int


@dataclass(frozen=True)
class Flag:
    """An occurrence of a renamed function's old name that was left for a person to judge."""

    rename: Rename
    name: str
    line: int
    start: int  # columns of the occurrence within the line
    end: int
    reason: str
    renameable: bool  # whether those columns hold just the old name


@dataclass(frozen=True)
class Hunk:
    """A stretch the two sides changed differently, for a person to settle as one decision."""

    name: str
    index: int  # which of the file's conflicts this is, from 0
    base: str
    left: str
    right: str
    candidate: str | None  # both edits combined word by word, when they can be
    no_candidate: str | None = None  # otherwise, why they cannot

    def text(self, choice: str) -> str:
        if choice not in CHOICES:
            raise MergeError(f"{choice!r} is not one of {', '.join(CHOICES)}")
        text = getattr(self, choice)
        if text is None:
            raise MergeError(
                f"conflict {self.index + 1} in {self.name} has no merged candidate to take: {self.no_candidate}"
            )
        return text


@dataclass
class MergedFile:
    source: Source
    merged: str
    conflicts: int  # conflicts nobody has decided yet; those show as conflict markers in `merged`
    # Line index -> what put the line there: "left", "right", "both", "mixed", "carried", "conflict".
    marks: dict[str, dict[int, str]]
    hunks: list[Hunk] = field(default_factory=list)  # every conflict of the file, decided or not
    spans: dict[Hunk, tuple[int, int]] = field(default_factory=dict)  # the lines of `merged` each one fills

    @property
    def name(self) -> str:
        return self.source.name


@dataclass
class Merge:
    files: list[MergedFile]
    renames: list[Rename]
    carried: list[Carried]
    flags: list[Flag]
    picks: dict[Hunk, str] = field(default_factory=dict)  # the version taken for each decided conflict
    sources: list[Source] = field(default_factory=list)
    # Each file as git merged it: runs of merged lines with the conflicts between them.
    parts: dict[str, list[list[str] | Hunk]] = field(default_factory=dict)

    @property
    def hunks(self) -> list[Hunk]:
        return [hunk for merged in self.files for hunk in merged.hunks]

    @property
    def conflicts(self) -> int:
        return sum(f.conflicts for f in self.files)

    @property
    def clean(self) -> bool:
        return self.conflicts == 0


def shown_path(path: str | Path) -> str:
    """A path as a person should see it: relative when it is under the working directory."""
    relative = os.path.relpath(path)
    return str(Path(path).resolve()) if relative.startswith("..") else relative


def read_text(path: str | Path) -> str:
    with open(path, encoding="utf-8", newline="") as handle:
        return handle.read()


def merge(sources: list[Source], picks: Mapping[Hunk, str] | None = None) -> Merge:
    """Merge the files, taking for each conflict in `picks` the version chosen for it."""
    return _assemble(list(sources), {src.name: _merge_parts(src) for src in sources}, dict(picks or {}))


def decide(result: Merge, picks: Mapping[Hunk, str]) -> Merge:
    """The same merge with exactly these conflicts decided, each as "left", "right" or "candidate"."""
    return _assemble(result.sources, result.parts, dict(picks))


def _assemble(sources: list[Source], parts: dict[str, list[list[str] | Hunk]], picks: dict[Hunk, str]) -> Merge:
    known = {part for file_parts in parts.values() for part in file_parts if isinstance(part, Hunk)}
    for hunk in picks:
        if hunk not in known:
            raise MergeError(f"conflict {hunk.index + 1} in {hunk.name} is not a conflict of this merge")

    texts = {}
    conflicts = {}
    spans: dict[str, dict[Hunk, tuple[int, int]]] = {}
    for src in sources:
        lines: list[str] = []
        spans[src.name] = {}
        for part in parts[src.name]:
            if isinstance(part, Hunk):
                block = source_lines(part.text(picks[part]), keepends=True) if part in picks else _markers(part)
                spans[src.name][part] = (len(lines), len(lines) + len(block))
                lines += block
            else:
                lines += part
        texts[src.name] = "".join(lines)
        conflicts[src.name] = sum(1 for hunk in spans[src.name] if hunk not in picks)

    renames = [
        rename
        for src in sources
        for rename in find_renames(src.name, src.base, {"left": src.left, "right": src.right})
    ]
    carried_lines: dict[str, set[int]] = {src.name: set() for src in sources}
    carried = []
    flags = []
    for rename in renames:
        if not _settled(rename, parts[rename.module], picks):
            continue
        for src in sources:
            # A file with a conflict still undecided is not Python yet; it is carried into after.
            if conflicts[src.name]:
                continue
            carry = carry_rename(rename, src.name, texts[src.name])
            texts[src.name] = carry.text
            carried_lines[src.name] |= carry.lines
            if carry.places:
                carried.append(Carried(rename, src.name, carry.places))
            flags += [Flag(rename, src.name, *flag) for flag in carry.flags]

    files = []
    for src in sources:
        taken = {
            index: picks[hunk]
            for hunk, (start, end) in spans[src.name].items()
            if hunk in picks
            for index in range(start, end)
        }
        marks = _marks(src, texts[src.name], carried_lines[src.name], taken)
        hunks = list(spans[src.name])
        files.append(MergedFile(src, texts[src.name], conflicts[src.name], marks, hunks, spans[src.name]))
    return Merge(files, renames, carried, flags, picks, sources, parts)


def _settled(rename: Rename, parts: list[list[str] | Hunk], picks: dict[Hunk, str]) -> bool:
    """Whether the defining file ends up with only the new name, whatever its undecided conflicts get.

    A rename then follows from the decisions that bear on it, and does not wait for the others.
    """
    undecided = [part for part in parts if isinstance(part, Hunk) and part not in picks]

    def text(tried: Hunk | None = None, choice: str = "left") -> str:
        pieces = []
        for part in parts:
            if isinstance(part, Hunk):
                pieces.append(part.text(choice if part == tried else picks.get(part, "left")))
            else:
                pieces += part
        return "".join(pieces)

    # Each undecided conflict is tried every way with the others held still. That covers every
    # combination unless two conflicts each define the function, which waits for a decision anyway
    # before anything is accepted.
    tries = [text()]
    for hunk in undecided:
        tries += [text(hunk, choice) for choice in ("right", "candidate") if getattr(hunk, choice) is not None]
    return all(defines_only_new(tried, rename) for tried in tries)


def resolved(result: Merge, renamed: Iterable[Flag] = ()) -> dict[str, str]:
    """The text of each merged file once the given flagged occurrences are renamed as well."""
    texts = {merged.name: source_lines(merged.merged, keepends=True) for merged in result.files}
    # Later columns first, so a rename does not move the ones still to be applied on its line.
    for flag in sorted(set(renamed), key=lambda flag: flag.start, reverse=True):
        if flag not in result.flags:
            raise MergeError(f"{flag.name} line {flag.line} is not a flag of this merge")
        line = texts[flag.name][flag.line - 1]
        if not flag.renameable or line[flag.start : flag.end] != flag.rename.old:
            raise MergeError(f"{flag.name} line {flag.line} cannot be renamed on its own")
        texts[flag.name][flag.line - 1] = line[: flag.start] + flag.rename.new + line[flag.end :]
    return {name: "".join(lines) for name, lines in texts.items()}


def accept(
    result: Merge, out_dir: str | Path, kept: Iterable[Flag] = (), renamed: Iterable[Flag] = ()
) -> list[Path]:
    """Write the merged tree under out_dir and return the files written.

    Every flag has to be decided first: `kept` are the occurrences a person read and left as
    written, `renamed` the ones they had rewritten to the new name.
    """
    if not result.clean:
        raise MergeError(f"{result.conflicts} conflict(s) left to decide")
    kept, renamed = set(kept), set(renamed)
    if kept & renamed:
        raise MergeError("a flagged place cannot be both kept and renamed")
    undecided = len(set(result.flags) - kept - renamed)
    if undecided:
        raise MergeError(f"{undecided} flagged place(s) not yet checked")
    texts = resolved(result, renamed)
    out_dir = Path(out_dir)
    targets = []
    for merged in result.files:
        name = PurePosixPath(merged.name)
        if name.is_absolute() or ".." in name.parts:
            raise MergeError(f"{merged.name} is not a path inside the merged tree")
        targets.append((out_dir / name, texts[merged.name]))
    for path, text in targets:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
    return [path for path, _ in targets]


def _merge_file(left: str, base: str, right: str, marker_size: int) -> tuple[str, int]:
    """What `git merge-file` makes of three versions: the text, and how many conflicts are in it."""
    with tempfile.TemporaryDirectory() as tmp:
        paths = {}
        for version, text in (("left", left), ("base", base), ("right", right)):
            paths[version] = Path(tmp, version)
            paths[version].write_bytes(text.encode("utf-8"))
        # --diff3 puts the base lines of each conflict between the two sides.
        command = ["git", "merge-file", "-p", "--diff3", f"--marker-size={marker_size}"]
        command += ["-L", "left", "-L", "base", "-L", "right"]
        try:
            proc = subprocess.run(
                command + [str(paths[v]) for v in ("left", "base", "right")],
                capture_output=True,
            )
        except FileNotFoundError:
            raise MergeError("git was not found on PATH; the workbench uses it to merge the two sides") from None
    # git merge-file exits with the number of conflicts (at most 127); anything else is an error.
    if not 0 <= proc.returncode <= 127:
        raise MergeError(proc.stderr.decode("utf-8", "replace").strip() or "git merge-file failed")
    return proc.stdout.decode("utf-8"), proc.returncode


def _merge_parts(src: Source) -> list[list[str] | Hunk]:
    """One file as git merges it: runs of merged lines, with the conflicts between them."""
    versions = {"left": src.left, "base": src.base, "right": src.right}
    # Markers longer than any run of marker characters that starts a line cannot be mistaken for code.
    runs = (_MARKER_RUN.match(line) for text in versions.values() for line in source_lines(text))
    size = 1 + max([6, *(len(run.group()) for run in runs if run)])
    output, count = _merge_file(src.left, src.base, src.right, size)

    opening, middle, divider, closing = "<" * size + " left", "|" * size + " base", "=" * size, ">" * size + " right"
    found: list[list[str] | dict[str, list[str]]] = [[]]
    into = None  # the side of a conflict being read, None between conflicts
    for line in source_lines(output, keepends=True):
        marker = line.rstrip("\r\n")
        if into is None and marker == opening:
            found.append({"left": [], "base": [], "right": []})
            into = "left"
        elif into == "left" and marker == middle:
            into = "base"
        elif into == "base" and marker == divider:
            into = "right"
        elif into == "right" and marker == closing:
            found.append([])
            into = None
        elif into:
            found[-1][into].append(line)
        else:
            found[-1].append(line)
    found = [part for part in found if part]
    conflicts = [part for part in found if isinstance(part, dict)]
    if into or (count < 127 and len(conflicts) != count):
        raise MergeError(f"could not read the conflicts git reported in {src.name}")

    texts = [{side: "".join(lines) for side, lines in part.items()} for part in conflicts]
    if texts and found[-1] is conflicts[-1]:
        # At the end of a file git ends each side with a newline, whether or not the file did.
        for side, text in texts[-1].items():
            while text and text[-1] in "\r\n" and not versions[side].endswith(text[-1]):
                text = text[:-1]
            texts[-1][side] = text

    def whole(candidate_at: int | None = None) -> str:
        pieces, number = [], 0
        for part in found:
            if isinstance(part, dict):
                pieces.append(candidates[number] if number == candidate_at else texts[number]["left"])
                number += 1
            else:
                pieces += part
        return "".join(pieces)

    combined = [_combine(text["base"], text["left"], text["right"]) for text in texts]
    candidates, reasons = [candidate for candidate, _ in combined], [reason for _, reason in combined]
    if _parses(whole()):
        # Words that combine can still come out as broken code; such a candidate is not offered.
        for number, candidate in enumerate(candidates):
            if candidate is not None and not _parses(whole(number)):
                candidates[number] = None
                reasons[number] = "combined word by word, the two edits do not parse as Python"

    parts: list[list[str] | Hunk] = []
    for part in found:
        if isinstance(part, dict):
            number = sum(1 for earlier in parts if isinstance(earlier, Hunk))
            text = texts[number]
            part = Hunk(
                src.name, number, text["base"], text["left"], text["right"], candidates[number], reasons[number]
            )
        parts.append(part)
    return parts


def _parses(text: str) -> bool:
    try:
        ast.parse(text)
    except (SyntaxError, ValueError):
        return False
    return True


def _markers(hunk: Hunk) -> list[str]:
    """An undecided conflict as git would write it into the file."""
    eol = "\r\n" if "\r\n" in hunk.left + hunk.right else "\n"
    lines = [f"<<<<<<< left{eol}"]
    for text, closing in ((hunk.left, "======="), (hunk.right, ">>>>>>> right")):
        lines += source_lines(text, keepends=True)
        if text and text[-1] not in "\r\n":
            lines[-1] += eol
        lines.append(closing + eol)
    return lines


# The most words on each side of a stretch that are lined up one by one; lining up takes time
# that grows steeply with their number, so a longer stretch is treated as changed throughout.
_WORDS_AT_ONCE = 600


def _aligned(before: str, after: str) -> tuple[list[str], list[str], list[tuple[int, int, int]]]:
    """The words of two texts and where they match: (index in before, index in after, how many).

    Lines are matched first and words only within the lines that differ, which keeps a long
    conflict quick to read and stops a word from being matched to its twin on a far-off line.
    """
    old_lines, new_lines = (source_lines(text, keepends=True) for text in (before, after))
    old, new = ([_TOKEN.findall(line) for line in lines] for lines in (old_lines, new_lines))
    old_at, new_at = ([0, *accumulate(len(words) for words in lines)] for lines in (old, new))
    blocks = []

    def match(i1: int, i2: int, j1: int, j2: int) -> None:
        a = [word for words in old[i1:i2] for word in words]
        b = [word for words in new[j1:j2] for word in words]
        if len(a) <= _WORDS_AT_ONCE and len(b) <= _WORDS_AT_ONCE:
            for i, j, size in difflib.SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks():
                if size:
                    blocks.append((old_at[i1] + i, new_at[j1] + j, size))

    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes():
        if tag == "equal":
            blocks.append((old_at[i1], new_at[j1], old_at[i2] - old_at[i1]))
        elif tag == "replace" and i2 - i1 == j2 - j1:
            for offset in range(i2 - i1):
                match(i1 + offset, i1 + offset + 1, j1 + offset, j1 + offset + 1)
        elif tag == "replace":
            match(i1, i2, j1, j2)
    blocks.append((old_at[-1], new_at[-1], 0))
    return [word for words in old for word in words], [word for words in new for word in words], blocks


def _stable(with_left: list[tuple[int, int, int]], with_right: list[tuple[int, int, int]]):
    """Stretches of base that both sides kept: (base start, base end, left start, right start)."""
    i = j = 0
    while i < len(with_left) and j < len(with_right):
        base_left, in_left, size_left = with_left[i]
        base_right, in_right, size_right = with_right[j]
        start = max(base_left, base_right)
        end = min(base_left + size_left, base_right + size_right)
        if start < end:
            yield start, end, in_left + start - base_left, in_right + start - base_right
        if base_left + size_left < base_right + size_right:
            i += 1
        else:
            j += 1
    yield with_left[-1][0], with_left[-1][0], with_left[-1][1], with_right[-1][1]


def _combine(base: str, left: str, right: str) -> tuple[str | None, str | None]:
    """Both sides' edits to a conflict applied word by word, or else why they cannot be: (text, reason)."""
    was, ours, with_left = _aligned(base, left)
    _, theirs, with_right = _aligned(base, right)
    combined: list[str] = []
    at_base = at_left = at_right = 0
    for start, end, in_left, in_right in _stable(with_left, with_right):
        before, mine, yours = was[at_base:start], ours[at_left:in_left], theirs[at_right:in_right]
        if mine == yours or yours == before:
            combined += mine
        elif mine == before:
            combined += yours
        else:
            words = " ".join("".join(before).split())
            if not words:
                return None, "both branches add different text at the same place"
            if len(words) > 40:
                words = words[:39] + "…"
            return None, f"both branches rewrite \u201c{words}\u201d"
        combined += was[start:end]
        at_base, at_left, at_right = end, in_left + end - start, in_right + end - start
    return "".join(combined), None


def changed_spans(before: str, after: str) -> list[tuple[int, int]]:
    """The stretches of `after`, as character offsets, whose words are not in `before`."""
    _, new, blocks = _aligned(before, after)
    offsets = [0, *accumulate(len(word) for word in new)]
    spans = []
    at = 0
    for _, start, size in blocks:
        if at < start:
            spans.append((offsets[at], offsets[start]))
        at = start + size
    return spans


def _changed(before: list[str], after: list[str]) -> set[int]:
    matcher = difflib.SequenceMatcher(None, before, after, autojunk=False)
    return {
        index
        for tag, _, _, start, end in matcher.get_opcodes()
        if tag != "equal"
        for index in range(start, end)
    }


def _marks(src: Source, merged: str, carried: set[int], taken: dict[int, str]) -> dict[str, dict[int, str]]:
    base = source_lines(src.base)
    left = source_lines(src.left)
    right = source_lines(src.right)
    result = source_lines(merged)
    not_left, not_right = _changed(left, result), _changed(right, result)
    merged_marks = {
        index: _origin(index not in not_left, index not in not_right)
        for index in _changed(base, result)
    }
    for index, choice in taken.items():
        # A line of a decided conflict that neither side has as written is the two edits combined.
        if merged_marks.get(index) == "conflict":
            merged_marks[index] = "mixed" if choice == "candidate" else choice
    merged_marks.update(dict.fromkeys(carried, "carried"))
    return {
        "left": dict.fromkeys(_changed(base, left), "left"),
        "right": dict.fromkeys(_changed(base, right), "right"),
        "merged": merged_marks,
    }


def _origin(in_left: bool, in_right: bool) -> str:
    if in_left and in_right:
        return "both"
    if in_left:
        return "left"
    if in_right:
        return "right"
    return "conflict"
