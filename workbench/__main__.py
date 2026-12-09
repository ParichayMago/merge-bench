"""Open the merge workbench: python3 -m workbench"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from .merge import MergeError, Source, merge, read_text

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "fixtures"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python3 -m workbench",
        description="Review a three-way merge in three panes and accept the result.",
    )
    parser.add_argument("--base", default=FIXTURES / "base.py", help="the file before either edit")
    parser.add_argument("--left", default=FIXTURES / "left.py", help="the file on the left branch")
    parser.add_argument("--right", default=FIXTURES / "right.py", help="the file on the right branch")
    parser.add_argument("--name", default="pricing.py", help="name of that file in the merged tree")
    parser.add_argument(
        "--caller",
        action="append",
        metavar="FILE",
        help="a file neither branch edited that renames should be carried into (repeatable)",
    )
    parser.add_argument("--out", default=ROOT / "build" / "accepted", help="where Accept writes the merged tree")
    args = parser.parse_args(argv)
    if args.caller is None:
        args.caller = [FIXTURES / "receipt.py"]
    return args


def _shown(path: str | Path) -> str:
    relative = os.path.relpath(path)
    return str(Path(path).resolve()) if relative.startswith("..") else relative


def load_sources(args: argparse.Namespace) -> list[Source]:
    versions = {side: read_text(getattr(args, side)) for side in ("base", "left", "right")}
    paths = {side: _shown(getattr(args, side)) for side in ("left", "right")}
    sources = [Source(args.name, paths=paths, **versions)]
    for caller in args.caller:
        text = read_text(caller)
        shown = _shown(caller)
        sources.append(Source(Path(caller).name, text, text, text, {"left": shown, "right": shown}))
    names = [source.name for source in sources]
    if len(set(names)) != len(names):
        raise MergeError("two files would land on the same name in the merged tree")
    return sources


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        result = merge(load_sources(args))
        from .ui import run

        run(result, args.out)
    except (MergeError, OSError, UnicodeDecodeError) as error:
        print(f"workbench: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
