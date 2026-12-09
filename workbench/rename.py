"""Find function renames and carry them into the code that refers to the function.

Every occurrence of the old name is resolved the way Python would resolve it. An occurrence
is rewritten only when it can only be the renamed function; one that might be is flagged
and left as written.
"""

from __future__ import annotations

import ast
import copy
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import PurePosixPath

SIDES = ("left", "right")

# What a name can be bound to in a scope.
FUNCTION = "function"  # the renamed function, imported under its own name
MODULE = "module"  # the module that defines it
PACKAGE = "package"  # the top-level package of that module, from `import a.b`
STAR_MODULE = "star-module"  # whatever `from <module> import *` brought in
STAR_OTHER = "star-other"  # whatever some other star import brought in
OTHER = "other"

LOOKUPS_BY_NAME = {"getattr", "hasattr", "setattr", "delattr"}

_LINE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")


def source_lines(text: str, keepends: bool = False) -> list[str]:
    """Lines as Python counts them; str.splitlines also breaks on form feeds and the like."""
    lines = _LINE.findall(text)
    return lines if keepends else [line.rstrip("\r\n") for line in lines]


@dataclass(frozen=True)
class Rename:
    module: str
    old: str
    new: str
    side: str


@dataclass
class Carry:
    text: str
    lines: set[int] = field(default_factory=set)  # indices of the lines rewritten
    places: int = 0
    # Each occurrence left alone: (line number, first column, column after the last, reason,
    # whether those columns hold exactly the old name and so can be renamed on their own).
    flags: list[tuple[int, int, int, str, bool]] = field(default_factory=list)


def _functions(text: str) -> dict[str, ast.AST] | None:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    return {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _shape(node: ast.AST, names: bool = True) -> str:
    """A function without its own name, and with names=False without the names it uses either."""
    clone = copy.copy(node) if names else copy.deepcopy(node)
    clone.name = ""
    if not names:
        for name in _names(clone):
            name.id = ""
    return ast.dump(clone)


def _names(function: ast.AST) -> list[ast.Name]:
    return [node for node in ast.walk(function) if isinstance(node, ast.Name)]


# What makes a name inside a function mean something other than that function's own local.
_INNER_SCOPES = tuple(
    getattr(ast, kind)
    for kind in ("FunctionDef", "AsyncFunctionDef", "Lambda", "ClassDef", "TypeAlias")
    if hasattr(ast, kind)  # type statements came with Python 3.12
)
LOCALS_BY_NAME = {"locals", "vars", "dir", "eval", "exec"}


def _held_names(function: ast.AST) -> set[str] | None:
    """The names in a function that are not plain locals of it, so renaming them is a real change.

    None when no local can be told apart safely: the function holds another scope, or reads its
    locals by name.
    """
    args = function.args
    params = [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
    params = [param for param in params if param is not None]
    held = {param.arg for param in params}
    # Decorators, defaults and annotations are read outside the function.
    outside = [*function.decorator_list, *args.defaults, *args.kw_defaults, function.returns]
    outside += [param.annotation for param in params]
    for expression in outside:
        if expression is not None:
            held.update(name.id for name in _names(expression))
    for statement in function.body:
        for node in ast.walk(statement):
            if isinstance(node, _INNER_SCOPES):
                return None
            if isinstance(node, ast.Name) and node.id in LOCALS_BY_NAME:
                return None
            if isinstance(node, (ast.Global, ast.Nonlocal)):
                held.update(node.names)
            elif isinstance(node, ast.alias):
                held.add(node.asname or node.name.split(".")[0])
            elif isinstance(node, ast.comprehension):
                # Bound in the comprehension only; the same name outside it is something else.
                held.update(name.id for name in _names(node.target))
            elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
                held.add(node.name)
            elif isinstance(node, ast.MatchMapping) and node.rest:
                held.add(node.rest)
    return held


def _same_function(before: ast.AST, after: ast.AST) -> bool:
    """Whether a function changed in nothing but its name and what it calls its own locals."""
    if _shape(before) == _shape(after):
        return True
    if _shape(before, names=False) != _shape(after, names=False):
        return False
    held = _held_names(before), _held_names(after)
    if None in held:
        return False
    # The two are the same tree apart from names, so their names come in the same order.
    names = _names(before), _names(after)
    bound = [{name.id for name in side if not isinstance(name.ctx, ast.Load)} for side in names]
    forward: dict[str, str] = {}
    backward: dict[str, str] = {}
    for old, new in zip(*names):
        # Each name stands for one name on the other side, everywhere, and the other way round.
        if forward.setdefault(old.id, new.id) != new.id or backward.setdefault(new.id, old.id) != old.id:
            return False
    return all(
        old == new or (old in bound[0] and new in bound[1] and old not in held[0] and new not in held[1])
        for old, new in forward.items()
    )


def find_renames(name: str, base: str, sides: dict[str, str]) -> list[Rename]:
    """Top-level functions a side renamed, changing nothing else but the names of their own locals."""
    before = _functions(base)
    if before is None:
        return []
    found: dict[str, Rename] = {}
    disputed = set()
    for side in SIDES:
        after = _functions(sides[side])
        if after is None:
            continue
        added = [new for new in after if new not in before]
        for old in before:
            if old in after:
                continue
            matches = [new for new in added if _same_function(before[old], after[new])]
            if len(matches) != 1:
                continue
            if old in found and found[old].new != matches[0]:
                disputed.add(old)
            found.setdefault(old, Rename(name, old, matches[0], side))
    return [rename for old, rename in found.items() if old not in disputed]


def defines_only_new(text: str, rename: Rename) -> bool:
    functions = _functions(text)
    return functions is not None and rename.new in functions and rename.old not in functions


def module_name(file_name: str) -> str:
    return ".".join(PurePosixPath(file_name).with_suffix("").parts)


class _Scope:
    def __init__(self, kind: str, parent: _Scope | None = None):
        self.kind = kind  # "module", "function", "class" or "comprehension"
        self.parent = parent
        self.module = parent.module if parent else self
        self.bindings: dict[str, set[str]] = {}
        self.globals: set[str] = set()
        self.nonlocals: set[str] = set()

    def bind(self, name: str, kind: str, walrus: bool = False) -> _Scope:
        scope = self
        while walrus and scope.kind == "comprehension":
            scope = scope.parent
        if name in scope.globals:
            scope = scope.module
        elif name in scope.nonlocals:
            scope = scope.parent
            while scope.kind != "function" and scope.parent:
                scope = scope.parent
        scope.bindings.setdefault(name, set()).add(kind)
        return scope

    def lookup(self, name: str) -> _Scope | None:
        """The scope whose binding a read of `name` here sees, as Python resolves it."""
        scope = self
        while scope is not None:
            if name in scope.globals:
                scope = scope.module
            if name in scope.bindings and (scope is self or scope.kind != "class"):
                return scope
            scope = scope.parent
        return None


def _verdict(kinds: set[str]) -> str:
    if FUNCTION in kinds:
        return "rename" if kinds <= {FUNCTION, STAR_MODULE} else "mixed"
    return "star" if STAR_MODULE in kinds else "leave"


def _dotted(node: ast.AST) -> str | None:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    return ".".join([node.id, *reversed(parts)])


class _References(ast.NodeVisitor):
    """Sorts every occurrence of the old name into rewrite, flag or leave alone."""

    def __init__(self, tree: ast.AST, rename: Rename, defining: bool):
        self.old = rename.old
        self.size = len(rename.old.encode("utf-8"))
        self.target = module_name(rename.module)
        self.defining = defining
        self.scope = _Scope("module")
        if defining:
            self.scope.bind(self.old, FUNCTION)
        self.names: list[tuple[_Scope, ast.Name]] = []
        self.attributes: list[tuple[_Scope, ast.Attribute]] = []
        self.imports: list[tuple[_Scope, ast.alias]] = []
        self.lookups: list[tuple[_Scope, ast.AST, ast.Constant]] = []
        self.spans: set[tuple[int, int, int]] = set()  # (line number, start byte, end byte)
        # (line number, start byte, end byte, reason, text to find the old name at the end of)
        self.flags: set[tuple[int, int, int | None, str, str | None]] = set()
        self.visit(tree)
        self._resolve()

    @contextmanager
    def _inside(self, kind: str):
        outer = self.scope
        self.scope = _Scope(kind, outer)
        try:
            yield
        finally:
            self.scope = outer

    # Scopes

    def _function(self, node: ast.AST, body: list[ast.AST]) -> None:
        args = node.args
        params = [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
        params = [param for param in params if param is not None]
        outside = [
            *getattr(node, "decorator_list", []),
            *args.defaults,
            *args.kw_defaults,
            *(param.annotation for param in params),
            getattr(node, "returns", None),
        ]
        for expression in outside:
            if expression is not None:
                self.visit(expression)
        with self._inside("function"):
            for param in params:
                self.scope.bind(param.arg, OTHER)
            for child in body:
                self.visit(child)

    def visit_FunctionDef(self, node: ast.AST) -> None:
        self.scope.bind(node.name, OTHER)
        self._function(node, node.body)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._function(node, [node.body])

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.scope.bind(node.name, OTHER)
        for expression in [*node.decorator_list, *node.bases, *(keyword.value for keyword in node.keywords)]:
            self.visit(expression)
        with self._inside("class"):
            for child in node.body:
                self.visit(child)

    def _comprehension(self, node: ast.AST) -> None:
        first, *rest = node.generators
        self.visit(first.iter)
        with self._inside("comprehension"):
            self.visit(first.target)
            for child in [*first.ifs, *rest]:
                self.visit(child)
            if isinstance(node, ast.DictComp):
                self.visit(node.key)
                self.visit(node.value)
            else:
                self.visit(node.elt)

    visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = _comprehension

    # Bindings

    def visit_Global(self, node: ast.Global) -> None:
        self.scope.globals.update(node.names)

    def visit_Nonlocal(self, node: ast.Nonlocal) -> None:
        self.scope.nonlocals.update(node.names)

    def visit_Name(self, node: ast.Name) -> None:
        if not isinstance(node.ctx, ast.Load):
            self.scope.bind(node.id, OTHER)
        elif node.id == self.old:
            self.names.append((self.scope, node))

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self.scope.bind(node.target.id, OTHER, walrus=True)
        self.visit(node.value)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.name:
            self.scope.bind(node.name, OTHER)
        self.generic_visit(node)

    def _capture(self, node: ast.AST) -> None:
        name = node.rest if isinstance(node, ast.MatchMapping) else node.name
        if name:
            self.scope.bind(name, OTHER)
        self.generic_visit(node)

    visit_MatchAs = visit_MatchStar = visit_MatchMapping = _capture

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            root = alias.name.split(".")[0]
            if alias.asname:
                kind = MODULE if alias.name == self.target else OTHER
            elif "." not in self.target:
                kind = MODULE if root == self.target else OTHER
            else:
                kind = PACKAGE if root == self.target.split(".")[0] else OTHER
            self.scope.bind(alias.asname or root, kind)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        package, _, stem = self.target.rpartition(".")
        if node.level:
            # A relative import is resolved by its last component only.
            from_target = node.module is not None and node.module.rpartition(".")[2] == stem
            from_package = node.module is None or node.module.rpartition(".")[2] == package.rpartition(".")[2]
        else:
            from_target = node.module == self.target
            from_package = bool(package) and node.module == package
        for alias in node.names:
            if alias.name == "*":
                self.scope.bind(self.old, STAR_MODULE if from_target else STAR_OTHER)
            elif from_target and alias.name == self.old:
                if alias.asname:
                    # The local name survives, so only the imported name changes.
                    self.spans.add((alias.lineno, alias.col_offset, alias.col_offset + self.size))
                    self.scope.bind(alias.asname, OTHER)
                else:
                    self.imports.append((self.scope.bind(self.old, FUNCTION), alias))
            elif from_package and alias.name == stem:
                self.scope.bind(alias.asname or alias.name, MODULE)
            else:
                self.scope.bind(alias.asname or alias.name, OTHER)

    # Occurrences that are not plain names

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr == self.old:
            self.attributes.append((self.scope, node))
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        function = node.func
        if isinstance(function, ast.Name) and function.id in LOOKUPS_BY_NAME and len(node.args) >= 2:
            name = node.args[1]
            if isinstance(name, ast.Constant) and name.value == self.old:
                self.lookups.append((self.scope, node.args[0], name))
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if node.value == f"{self.target}.{self.old}":
            self._flag(node, f'"{node.value}" names the function in a string', node.value)

    def _exports(self, node: ast.AST) -> None:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if self.defining and any(isinstance(target, ast.Name) and target.id == "__all__" for target in targets):
            for item in ast.walk(node.value):
                if isinstance(item, ast.Constant) and item.value == self.old:
                    self._flag(item, f'"{self.old}" is listed in __all__', self.old)
        self.generic_visit(node)

    visit_Assign = visit_AugAssign = _exports

    # Verdicts

    def _flag(self, node: ast.AST, reason: str, inside: str | None = None) -> None:
        """Flag a node; for a string literal, `inside` is the value whose tail is the old name."""
        # A node that runs past its first line is marked to the end of that line.
        end = node.end_col_offset if node.end_lineno == node.lineno else None
        self.flags.add((node.lineno, node.col_offset, end, reason, inside))

    def _resolve(self) -> None:
        old = self.old
        mixed = f"{old} is bound to more than the renamed function here"
        star = f"{old} may come from a star import"
        for scope, alias in self.imports:
            if _verdict(scope.bindings[old]) == "rename":
                self.spans.add((alias.lineno, alias.col_offset, alias.col_offset + self.size))
            else:
                self.flags.add((alias.lineno, alias.col_offset, alias.col_offset + self.size, mixed, None))
        for scope, node in self.names:
            found = scope.lookup(old)
            if found is None:
                continue
            verdict = _verdict(found.bindings[old])
            if found.kind == "class":
                # A class body reads its own binding once it exists and the outer one before.
                outer = found.parent.lookup(old)
                if verdict != "leave" or (outer and _verdict(outer.bindings[old]) != "leave"):
                    self._flag(node, f"{old} is read in a class body that also binds it")
            elif verdict == "rename":
                self.spans.add((node.lineno, node.col_offset, node.end_col_offset))
            elif verdict != "leave":
                self._flag(node, mixed if verdict == "mixed" else star)
        for scope, node in self.attributes:
            verdict = self._is_target(scope, node.value)
            if verdict == "rename":
                self.spans.add((node.end_lineno, node.end_col_offset - self.size, node.end_col_offset))
            elif verdict == "mixed":
                reason = f"{_dotted(node.value)} is not always the {self.target} module here"
                self.flags.add((node.end_lineno, node.end_col_offset - self.size, node.end_col_offset, reason, None))
        for scope, base, name in self.lookups:
            if self._is_target(scope, base) != "leave":
                self._flag(name, f'"{old}" is looked up on {self.target} by name', old)

    def _is_target(self, scope: _Scope, node: ast.AST) -> str:
        """Whether an expression is the defining module: "rename" for yes, "mixed", or "leave"."""
        chain = _dotted(node)
        if chain is None:
            return "leave"
        root = chain.split(".")[0]
        found = scope.lookup(root)
        if found is None:
            return "leave"
        kinds = found.bindings[root]
        wanted = MODULE if chain == root else PACKAGE if chain == self.target else None
        if wanted not in kinds:
            return "leave"
        return "rename" if kinds == {wanted} and found.kind != "class" else "mixed"


def carry_rename(rename: Rename, name: str, text: str) -> Carry:
    """Apply a rename to the references in one file, flagging the ones that are unclear."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return Carry(text)
    references = _References(tree, rename, defining=name == rename.module)
    lines = source_lines(text, keepends=True)
    old, new = rename.old.encode("utf-8"), rename.new.encode("utf-8")
    carry = Carry(text)

    flags = set()
    for lineno, start, end, reason, inside in references.flags:
        raw = lines[lineno - 1].encode("utf-8")
        if inside is not None and end is not None:
            # Narrow a string literal to the name inside it, when it is spelled out once.
            literal, wanted = raw[start:end], inside.encode("utf-8")
            if literal.count(wanted) == 1:
                end = start + literal.index(wanted) + len(wanted)
                start = end - len(old)
        flags.add((lineno, start, end, reason, end is not None and raw[start:end] == old))

    rewritten: dict[int, list[int]] = {}
    for lineno, start, end in sorted(references.spans, reverse=True):
        raw = lines[lineno - 1].encode("utf-8")
        if raw[start:end] != old:
            flags.add((lineno, 0, None, f"{rename.old} could not be located on this line", False))
            continue
        lines[lineno - 1] = (raw[:start] + new + raw[end:]).decode("utf-8")
        rewritten.setdefault(lineno, []).append(start)
        carry.lines.add(lineno - 1)
        carry.places += 1
    carry.text = "".join(lines)

    for lineno, start, end, reason, renameable in sorted(flags, key=lambda flag: (flag[0], flag[1], flag[3])):
        raw = lines[lineno - 1].rstrip("\r\n").encode("utf-8")
        # Rewrites earlier on the same line moved this occurrence along.
        moved = (len(new) - len(old)) * sum(1 for other in rewritten.get(lineno, []) if other < start)
        first = len(raw[: start + moved].decode("utf-8"))
        last = len(raw.decode("utf-8")) if end is None else len(raw[: end + moved].decode("utf-8"))
        carry.flags.append((lineno, first, last, reason, renameable))
    return carry
