"""Three-way merge of a few Python files, with function renames carried into callers."""

from __future__ import annotations

import difflib
import os
import subprocess
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from .rename import Rename, carry_rename, defines_only_new, find_renames, source_lines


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


@dataclass
class MergedFile:
    source: Source
    merged: str
    conflicts: int
    # Line index -> what put the line there: "left", "right", "both", "carried", "conflict".
    marks: dict[str, dict[int, str]]

    @property
    def name(self) -> str:
        return self.source.name


@dataclass
class Merge:
    files: list[MergedFile]
    renames: list[Rename]
    carried: list[Carried]
    flags: list[Flag]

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


def merge(sources: list[Source]) -> Merge:
    texts = {}
    conflicts = {}
    for src in sources:
        texts[src.name], conflicts[src.name] = _merge_text(src)

    renames = [
        rename
        for src in sources
        for rename in find_renames(src.name, src.base, {"left": src.left, "right": src.right})
    ]
    carried_lines: dict[str, set[int]] = {src.name: set() for src in sources}
    carried = []
    flags = []
    for rename in renames:
        if conflicts[rename.module] or not defines_only_new(texts[rename.module], rename):
            continue
        for src in sources:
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
        marks = _marks(src, texts[src.name], carried_lines[src.name])
        files.append(MergedFile(src, texts[src.name], conflicts[src.name], marks))
    return Merge(files, renames, carried, flags)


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
        raise MergeError(f"{result.conflicts} conflict(s) left to resolve")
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


def _merge_text(src: Source) -> tuple[str, int]:
    with tempfile.TemporaryDirectory() as tmp:
        paths = {}
        for version in ("left", "base", "right"):
            paths[version] = Path(tmp, version)
            paths[version].write_bytes(getattr(src, version).encode("utf-8"))
        command = ["git", "merge-file", "-p", "-L", "left", "-L", "base", "-L", "right"]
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


def _changed(before: list[str], after: list[str]) -> set[int]:
    matcher = difflib.SequenceMatcher(None, before, after, autojunk=False)
    return {
        index
        for tag, _, _, start, end in matcher.get_opcodes()
        if tag != "equal"
        for index in range(start, end)
    }


def _marks(src: Source, merged: str, carried: set[int]) -> dict[str, dict[int, str]]:
    base = source_lines(src.base)
    left = source_lines(src.left)
    right = source_lines(src.right)
    result = source_lines(merged)
    not_left, not_right = _changed(left, result), _changed(right, result)
    merged_marks = {
        index: _origin(index not in not_left, index not in not_right)
        for index in _changed(base, result)
    }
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
