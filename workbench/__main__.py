"""Open the merge workbench: python3 -m workbench"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .merge import MergeError, Source, merge, read_text, shown_path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "fixtures"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python3 -m workbench",
        description="Review a three-way merge in three panes and accept the result.",
    )
    parser.add_argument(
        "--fixtures",
        metavar="DIR",
        default=FIXTURES,
        help="a directory holding base.py, left.py and right.py, and receipt.py when the set has a caller; "
        "fixtures/conflict is the set whose edits collide (default: fixtures)",
    )
    parser.add_argument("--base", help="the file before either edit (default: base.py in the fixtures directory)")
    parser.add_argument("--left", help="the file on the left branch (default: left.py there)")
    parser.add_argument("--right", help="the file on the right branch (default: right.py there)")
    parser.add_argument("--name", default="pricing.py", help="name of that file in the merged tree")
    parser.add_argument(
        "--caller",
        action="append",
        metavar="FILE",
        help="a file neither branch edited that renames should be carried into (repeatable; "
        "default: receipt.py in the fixtures directory, if there is one)",
    )
    parser.add_argument("--out", default=ROOT / "build" / "accepted", help="where Accept writes the merged tree")
    args = parser.parse_args(argv)
    fixtures = Path(args.fixtures)
    for side in ("base", "left", "right"):
        if getattr(args, side) is None:
            setattr(args, side, fixtures / f"{side}.py")
    if args.caller is None:
        receipt = fixtures / "receipt.py"
        args.caller = [receipt] if receipt.exists() else []
    return args


def load_sources(args: argparse.Namespace) -> list[Source]:
    versions = {side: read_text(getattr(args, side)) for side in ("base", "left", "right")}
    paths = {side: shown_path(getattr(args, side)) for side in ("left", "right")}
    sources = [Source(args.name, paths=paths, **versions)]
    for caller in args.caller:
        text = read_text(caller)
        shown = shown_path(caller)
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
