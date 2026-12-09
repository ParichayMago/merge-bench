"""Lets the suite run where git is not installed.

The workbench asks git for one thing, `git merge-file`, to merge the text of the two sides.
Without git on PATH that one command is answered here by a plain diff3, so the tests still
check what the workbench makes of the merge. Where git is present it does the merging as
usual, and every answer is compared with the stand-in's, so the two cannot drift apart on
anything this suite merges.

The stand-in is for these tests only: on files with many repeated lines it can line the
sides up differently from git.
"""

from __future__ import annotations

import difflib
import re
import shutil
import subprocess
import sys
from unittest import mock

HAVE_GIT = shutil.which("git") is not None

_LINE = re.compile(rb"[^\n]*\n|[^\n]+")
real_run = subprocess.run
_patch = None


def _matches(base: list[bytes], side: list[bytes]):
    return difflib.SequenceMatcher(None, base, side, autojunk=False).get_matching_blocks()


def _shared(base: list[bytes], left: list[bytes], right: list[bytes]):
    """Stretches of base that both sides kept: (base start, base end, left start, right start)."""
    with_left, with_right = _matches(base, left), _matches(base, right)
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
    yield len(base), len(base), len(left), len(right)


def merge_file(left: bytes, base: bytes, right: bytes, labels=("left", "base", "right")) -> tuple[bytes, int]:
    """Three-way merge of whole files; returns the text and the number of conflicts."""
    left, base, right = (_LINE.findall(text) for text in (left, base, right))
    merged: list[bytes] = []
    conflicts = 0
    at_base = at_left = at_right = 0
    for start, end, in_left, in_right in _shared(base, left, right):
        was, ours, theirs = base[at_base:start], left[at_left:in_left], right[at_right:in_right]
        if ours == theirs or theirs == was:
            merged += ours
        elif ours == was:
            merged += theirs
        else:
            conflicts += 1
            merged += [b"<<<<<<< %s\n" % labels[0].encode(), *ours, b"=======\n", *theirs]
            merged += [b">>>>>>> %s\n" % labels[2].encode()]
        merged += base[start:end]
        at_base, at_left, at_right = end, in_left + end - start, in_right + end - start
    return b"".join(merged), conflicts


def _run(command, *args, **kwargs):
    if list(command[:2]) != ["git", "merge-file"]:
        return real_run(command, *args, **kwargs)
    options, paths = list(command[2:]), []
    labels = []
    while options:
        option = options.pop(0)
        if option == "-L":
            labels.append(options.pop(0))
        elif option != "-p":
            paths.append(option)
    texts = []
    for path in paths:
        with open(path, "rb") as handle:
            texts.append(handle.read())
    merged, conflicts = merge_file(*texts, labels=labels or ("left", "base", "right"))
    if not HAVE_GIT:
        return subprocess.CompletedProcess(command, min(conflicts, 127), merged, b"")
    result = real_run(command, *args, **kwargs)
    if (result.stdout, result.returncode) != (merged, min(conflicts, 127)):
        raise AssertionError(
            "the stand-in for git merge-file disagrees with git:\n"
            f"git gave {result.returncode} conflict(s) and\n{result.stdout.decode('utf-8', 'replace')}\n"
            f"the stand-in gave {conflicts} and\n{merged.decode('utf-8', 'replace')}"
        )
    return result


def setUpModule():
    """Route `git merge-file` through the stand-in for the tests of a module."""
    global _patch
    if _patch is None:
        if not HAVE_GIT:
            print("git not found: merging text with the stand-in in tests/git_stub.py", file=sys.stderr)
        _patch = mock.patch("subprocess.run", _run)
        _patch.start()


def tearDownModule():
    global _patch
    if _patch is not None:
        _patch.stop()
        _patch = None
