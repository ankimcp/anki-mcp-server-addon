"""Static discovery of the private Anki API the add-on uses.

Stdlib only, no Anki needed. Parses every ``.py`` under the add-on package
(``vendor/`` excluded) and reports each access to an underscore name on an
object that is, or may be, Anki's. Nothing here lists API names: the uses come
from the source, and ``private_anki_api_probe.py`` checks them against the
installed Anki.

Forms detected:

* attribute access (load, store, del): ``mw.reviewer._answerCard``;
* ``getattr``/``hasattr``/``setattr``/``delattr`` however they are bound
  (``builtins.getattr``, ``g = getattr``), ``object.__getattribute__(o, n)``,
  ``o.__getattribute__(n)`` and the same for ``__setattr__``/``__delattr__``,
  ``vars(o)[n]`` and ``o.__dict__[n]``. A name that is not a literal is
  traced to the strings it can hold only when it is a constant or the target
  of a plain ``for`` over a literal tuple/list/set. Any other name (a
  parameter, a name read back out of a list, dict or tuple) is unresolved
  unless the receiver is declared as something that is not Anki's (an add-on
  class or Protocol, a library class): then nothing is checked, so a helper
  that takes such an object and a name is trusted not to be handed an Anki
  object;
* a class pattern with a private keyword (``case Reviewer(_x=v):``);
* ``import`` / ``from ... import`` of a private ``anki``/``aqt``/``_aqt``
  module or name, and ``importlib.import_module`` / ``__import__`` /
  ``sys.modules[...]`` with a module name that traces to literals;
* ``operator.attrgetter`` / ``operator.methodcaller`` with a private (or
  untraceable) name: always unresolved, the object they are applied to is
  not visible;
* private names an add-on subclass of an Anki class defines (methods, class
  attributes, ``self._x = ...``), its own or from an add-on mixin it inherits:
  each must exist on every Anki base, or the override silently stops being
  used when Anki renames the member.

Not detected (do not use these for Anki objects): ``inspect.getattr_static``,
``functools.partial(getattr, ...)``, ``vars(o).get(...)`` and other dict
methods on ``vars()``/``__dict__``/``sys.modules``, ``importlib``/
``__import__``/``sys.modules`` with a module name that does not trace to
literals, ``exec``/``eval``, a function assigned onto an Anki class
(``Reviewer.f = Own.f``: its ``self`` is typed as ``Own``), a decorator that
changes what a function returns (the return annotation is trusted), and a
public name on a private object held in a variable (only ``a._b.c`` in one
expression is followed).

Telling Anki's objects from the add-on's own is done by evaluating the
receiver expression symbolically, from real type information only:

* names bound by imports: a relative import is the add-on, an absolute one is
  an external dotted path (``from aqt import mw`` -> ``aqt`` . ``mw``);
* names bound by assignment, a parameter annotation or ``def``/``class`` in
  the enclosing scopes (including assignments made through ``global`` /
  ``nonlocal``), following the add-on's own calls and properties through their
  return annotations and its own classes through their attribute assignments;
  a declared type (``x: T``, ``x: T = ...``, an annotated parameter) wins over
  the name's other bindings; ``typing.cast(T, x)`` is ``T``, ``type(x)`` and
  ``x.__class__`` are the class of ``x``;
* ``self``/``cls``/``super()`` of an add-on class: an attribute the add-on
  class (or an add-on base) defines is the add-on's own; one it does not define
  is inherited, so it is checked on the external base class (with several
  external bases, one of them Anki's, it is unresolved; in an add-on mixin with
  no external base, it is checked on the Anki base of every add-on class that
  mixes it in).

There is no guessing by name: a receiver that cannot be evaluated -- an
unannotated or ``Any`` parameter, the result of an unannotated helper or
property, a ``for``/``with``/comprehension target, tuple unpacking, the result
of a builtin or of a stdlib module whose results can be any object
(``copy.copy``, ``Future.result()``, ``queue.Queue().get()``,
``importlib.import_module``, ...) -- is reported as unresolved and fails the
canary. Declare its type -- ``x: T`` (also before a
``for``/``with``/unpacking that binds ``x``), ``x: T = ...``, a parameter or
return annotation, or ``cast(T, ...)``; ``TYPE_CHECKING`` imports are enough --
so it can be checked. A union annotation is checked on every member.

Private names on objects that resolve outside ``anki``/``aqt`` (the vendored
MCP SDK, the stdlib) are collected in ``ScanResult.foreign`` and not checked.
A value a non-Anki library hands back is taken to be that library's own
object, except from the generic modules in ``_GENERIC_PACKAGES``; a
third-party call that returns whatever it was given (``anyio.to_thread
.run_sync(lambda: mw.col)``) is not caught.
"""
from __future__ import annotations

import ast
import builtins
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, NamedTuple, Union

ANKI_PACKAGES = frozenset({"anki", "aqt", "_aqt"})

# Generic packages: calling into them yields a value whose type the call does not fix
# (``copy.copy(x)``, ``next(it)``, ``fut.result()``, ``q.get()``, ``local().x``), and an
# annotation naming them (``Any``, ``list``, ``Future``) says nothing about the object.
# Either way the value is unknown, never "not Anki".
_GENERIC_PACKAGES = frozenset({
    "builtins", "copy", "weakref", "functools", "operator", "itertools", "typing", "typing_extensions",
    "collections", "asyncio", "concurrent", "queue", "threading", "multiprocessing", "types", "contextvars",
    "importlib", "contextlib", "dataclasses", "inspect", "sys", "gc", "pickle", "heapq", "random", "selectors",
})
_ATTR_FUNCS = frozenset({"getattr", "hasattr", "setattr", "delattr"})
_DUNDER_ATTR_METHODS = frozenset({"__getattribute__", "__setattr__", "__delattr__"})
_INTERESTING_CALL_ATTRS = _ATTR_FUNCS | _DUNDER_ATTR_METHODS | {"__import__", "import_module", "attrgetter", "methodcaller"}
_PROPERTIES = frozenset({"property", "cached_property"})
_OBJECT = (("import", "builtins"), ("attr", "object"))
DECLARE_ADVICE = "declare its type: `x: T` or `x: T = ...` on a local, a parameter or return annotation, or `cast(T, ...)`"

Step = tuple  # ("import", "aqt") | ("root",) | ("attr", name) | ("call",) | ("instance",) | ("type",)


def is_private(name: str) -> bool:
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__") and len(name) > 4)


def union_members(node: ast.AST) -> list[ast.AST]:
    """Members of a ``X | Y`` / ``Optional[X]`` / ``Union[X, Y]`` annotation, ``None`` dropped.

    A node that is not a union is its own single member. ``private_anki_api_probe.py`` has a copy.
    """
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return union_members(node.left) + union_members(node.right)
    if isinstance(node, ast.Subscript):
        head = node.value.attr if isinstance(node.value, ast.Attribute) else getattr(node.value, "id", None)
        if head in ("Optional", "Union"):
            items = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
            return [m for item in items for m in union_members(item)]
    if isinstance(node, ast.Constant) and node.value is None or isinstance(node, ast.Name) and node.id == "None":
        return []
    return [node]


# ---------------------------------------------------------------------------
# Symbolic values
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Ext:
    """An object outside the add-on, as a path of steps from an import."""

    steps: tuple

    def then(self, *steps: Step) -> "Ext":
        return Ext(self.steps + steps)

    @property
    def package(self) -> str:
        return self.steps[0][1].split(".")[0]


@dataclass(frozen=True)
class AddonModule:
    name: str


@dataclass(frozen=True)
class AddonDef:
    module: str
    lineno: int
    node: ast.AST = field(compare=False, hash=False)


@dataclass(frozen=True)
class AddonClass:
    module: str
    lineno: int
    node: ast.ClassDef = field(compare=False, hash=False)


@dataclass(frozen=True)
class AddonInstance:
    module: str
    lineno: int
    node: ast.ClassDef = field(compare=False, hash=False)


class _Unknown:
    def __repr__(self) -> str:
        return "UNKNOWN"


UNKNOWN = _Unknown()
Value = Union[Ext, AddonModule, AddonDef, AddonClass, AddonInstance, _Unknown]


def _builtin(name: str) -> Ext:
    return Ext((("import", "builtins"), ("attr", name)))


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class CallShape:
    positional: int
    keywords: tuple
    star_args: bool
    star_kwargs: bool

    def to_json(self) -> dict:
        return {
            "positional": self.positional,
            "keywords": list(self.keywords),
            "star_args": self.star_args,
            "star_kwargs": self.star_kwargs,
        }


@dataclass(frozen=True)
class PrivateUse:
    """One private Anki API use; ``receiver`` steps lead to the object ``name`` is looked up on.

    ``kind`` is ``"use"``, or ``"override"`` for a private name an add-on subclass
    defines, checked on its Anki base.
    """

    file: str
    line: int
    expr: str
    receiver: tuple
    name: str
    call: CallShape | None = None
    kind: str = "use"

    @property
    def where(self) -> str:
        return f"{self.file}:{self.line}"

    def to_json(self) -> dict:
        return {
            "where": self.where,
            "expr": self.expr,
            "receiver": [list(s) for s in self.receiver],
            "name": self.name,
            "call": self.call.to_json() if self.call else None,
            "kind": self.kind,
        }


@dataclass(frozen=True)
class Unresolved:
    file: str
    line: int
    expr: str
    reason: str
    advice: str = DECLARE_ADVICE

    @property
    def where(self) -> str:
        return f"{self.file}:{self.line}"


@dataclass
class ScanResult:
    uses: list[PrivateUse] = field(default_factory=list)
    unresolved: list[Unresolved] = field(default_factory=list)
    # Private names on objects that resolve outside anki/aqt (vendored libraries, stdlib).
    foreign: list[PrivateUse] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Scope bookkeeping
# ---------------------------------------------------------------------------
_SCOPES = (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


# How a name is bound in one scope; a name can have several bindings.
class ParamBinding(NamedTuple):
    arg: ast.arg
    func: ast.AST
    index: int  # position among the positional parameters, -1 for keyword-only


class AssignBinding(NamedTuple):
    value: ast.AST
    scope: ast.AST


class AnnotBinding(NamedTuple):
    annotation: ast.AST
    scope: ast.AST
    value: ast.AST | None


class ImportBinding(NamedTuple):
    level: int
    module: str | None
    name: str | None  # None for ``import module``


class DefBinding(NamedTuple):
    node: ast.AST


class ClassBinding(NamedTuple):
    node: ast.ClassDef


class ForBinding(NamedTuple):
    loop: ast.AST  # ast.For, ast.AsyncFor or ast.comprehension


class OpaqueBinding(NamedTuple):
    """A binding whose value is never followed (unpacking, ``with``, ``except``, ``+=``, ...)."""


_OPAQUE = OpaqueBinding()
Binding = Union[ParamBinding, AssignBinding, AnnotBinding, ImportBinding, DefBinding, ClassBinding, ForBinding, OpaqueBinding]


def _target_names(target: ast.AST) -> Iterable[str]:
    """Names an assignment target rebinds (``self.x = ...`` rebinds none)."""
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, (ast.Tuple, ast.List)):
        for element in target.elts:
            yield from _target_names(element)
    elif isinstance(target, ast.Starred):
        yield from _target_names(target.value)


def _binding_line(binding: Binding) -> int | None:
    for field_name in ("node", "arg", "annotation", "value", "loop"):
        node = getattr(binding, field_name, None)
        if isinstance(node, ast.AST):
            return getattr(node, "lineno", None) or getattr(getattr(node, "target", None), "lineno", None)
    return None


def _decorator_names(node: ast.AST) -> set[str]:
    names = set()
    for dec in getattr(node, "decorator_list", ()):
        if isinstance(dec, ast.Name):
            names.add(dec.id)
        elif isinstance(dec, ast.Attribute):
            names.add(dec.attr)
        else:
            names.add("<expr>")
    return names


def _first_param(func: ast.AST) -> str | None:
    params = [*func.args.posonlyargs, *func.args.args]
    return params[0].arg if params else None


class _Module:
    """One parsed add-on module: parents, per-scope bindings, global declarations."""

    def __init__(self, dotted: str, rel_path: str, tree: ast.Module) -> None:
        self.dotted = dotted
        self.rel_path = rel_path
        self.tree = tree
        self.is_package = rel_path.endswith("__init__.py")
        self.parent: dict[ast.AST, ast.AST] = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                self.parent[child] = node
        self._bindings: dict[ast.AST, dict[str, list[Binding]]] = {}
        self._globals: dict[ast.AST, set[str]] = {}

    def scope_chain(self, node: ast.AST) -> list[ast.AST]:
        """Scopes whose names ``node`` can see, innermost first (Python's class-scope rule)."""
        chain = []
        cur = self.parent.get(node)
        while cur is not None:
            if isinstance(cur, _SCOPES):
                if not isinstance(cur, ast.ClassDef) or not chain:
                    chain.append(cur)
            cur = self.parent.get(cur)
        return chain

    def enclosing_function(self, node: ast.AST) -> ast.AST | None:
        cur = self.parent.get(node)
        while cur is not None and not isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
            cur = self.parent.get(cur)
        return cur

    def bindings(self, scope: ast.AST) -> dict[str, list[Binding]]:
        if not self._bindings:
            self._bind_all()
        return self._bindings[scope]

    def _bind_all(self) -> None:
        """Bindings of every scope; an assignment through ``global``/``nonlocal`` binds the scope it names."""
        local = {s: self._local_bindings(s) for s in ast.walk(self.tree) if isinstance(s, _SCOPES)}
        for scope, (found, declared_global, _) in local.items():
            self._bindings[scope] = found
            self._globals[scope] = declared_global
        for scope, (found, declared_global, declared_nonlocal) in local.items():
            for name in declared_global:
                moved = found.pop(name, [])
                self._bindings[self.tree].setdefault(name, []).extend(moved)
            for name in declared_nonlocal:
                moved = found.pop(name, [])
                target = self.parent.get(scope)
                while target is not None and not (
                    isinstance(target, _FUNCS) and name in local[target][0] and name not in local[target][2]
                ):
                    target = self.parent.get(target)
                if target is not None:
                    local[target][0][name].extend(moved)

    def _local_bindings(self, scope: ast.AST) -> tuple[dict[str, list[Binding]], set[str], set[str]]:
        """(bindings made in ``scope`` itself, names it declares global, names it declares nonlocal)."""
        found: dict[str, list[Binding]] = {}
        declared_global: set[str] = set()
        declared_nonlocal: set[str] = set()

        def add(name: str, binding: Binding) -> None:
            found.setdefault(name, []).append(binding)

        if isinstance(scope, _FUNCS):
            args = scope.args
            ordered = [*args.posonlyargs, *args.args]
            for index, arg in enumerate([*ordered, *args.kwonlyargs]):
                add(arg.arg, ParamBinding(arg, scope, index if arg in ordered else -1))
            for arg in (args.vararg, args.kwarg):
                if arg is not None:
                    add(arg.arg, _OPAQUE)
            body: list[ast.AST] = [scope.body] if isinstance(scope, ast.Lambda) else list(scope.body)
        else:
            body = list(scope.body)

        stack = list(reversed(body))
        while stack:
            node = stack.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                add(node.name, DefBinding(node))
                continue
            if isinstance(node, ast.ClassDef):
                add(node.name, ClassBinding(node))
                continue
            if isinstance(node, ast.Lambda):
                continue
            if isinstance(node, ast.Global):
                declared_global.update(node.names)
            elif isinstance(node, ast.Nonlocal):
                declared_nonlocal.update(node.names)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        add(alias.asname, ImportBinding(0, alias.name, None))
                    else:
                        top = alias.name.split(".")[0]
                        add(top, ImportBinding(0, top, None))
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name != "*":
                        add(alias.asname or alias.name, ImportBinding(node.level, node.module, alias.name))
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        add(target.id, AssignBinding(node.value, scope))
                    else:
                        for name in _target_names(target):
                            add(name, _OPAQUE)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                add(node.target.id, AnnotBinding(node.annotation, scope, node.value))
            elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
                add(node.target.id, _OPAQUE)
            elif isinstance(node, ast.NamedExpr):
                add(node.target.id, AssignBinding(node.value, scope))
            elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
                for name in _target_names(node.target):
                    add(name, ForBinding(node))
            elif isinstance(node, ast.withitem) and node.optional_vars is not None:
                for name in _target_names(node.optional_vars):
                    add(name, _OPAQUE)
            elif isinstance(node, ast.ExceptHandler) and node.name:
                add(node.name, _OPAQUE)
            elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
                add(node.name, _OPAQUE)
            elif isinstance(node, ast.MatchMapping) and node.rest:
                add(node.rest, _OPAQUE)
            stack.extend(reversed(list(ast.iter_child_nodes(node))))
        return found, declared_global, declared_nonlocal

    def declared_global(self, scope: ast.AST) -> set[str]:
        self.bindings(scope)
        return self._globals[scope]


# ---------------------------------------------------------------------------
# The scanner
# ---------------------------------------------------------------------------
class Scanner:
    """Scans an add-on package directory; ``package`` is its import name."""

    def __init__(self, root: Path, package: str = "anki_mcp_server", display_root: Path | None = None) -> None:
        self.root = root
        self.package = package
        self.display_root = display_root or root.parent
        self.modules: dict[str, _Module] = {}
        for path in sorted(root.rglob("*.py")):
            rel = path.relative_to(root)
            if rel.parts[0] in ("vendor", "_cache"):
                continue
            parts = [package, *rel.with_suffix("").parts]
            if parts[-1] == "__init__":
                parts.pop()
            source = path.read_text(encoding="utf-8")
            display = path.relative_to(self.display_root).as_posix()
            self.modules[".".join(parts)] = _Module(".".join(parts), display, ast.parse(source, str(path)))
        self._active: set = set()
        self._class_nodes: list[tuple[str, ast.ClassDef]] | None = None

    # -- name resolution -----------------------------------------------------
    def _resolve_import(self, mod: _Module, level: int, module: str | None, name: str | None) -> Value:
        if level:
            target = self._relative_target(mod, level, module)
            if name is None:
                return AddonModule(target)
            return self._addon_module_attr(target, name)
        if module is None:
            return UNKNOWN
        if module.split(".")[0] == self.package:
            return AddonModule(module) if name is None else self._addon_module_attr(module, name)
        ext = Ext((("import", module),))
        return ext if name is None else ext.then(("attr", name))

    @staticmethod
    def _relative_target(mod: _Module, level: int, module: str | None) -> str:
        base = mod.dotted if mod.is_package else mod.dotted.rpartition(".")[0]
        for _ in range(level - 1):
            base = base.rpartition(".")[0]
        return f"{base}.{module}" if module else base

    def _addon_module_attr(self, dotted: str, name: str) -> Value:
        if f"{dotted}.{name}" in self.modules:
            return AddonModule(f"{dotted}.{name}")
        mod = self.modules.get(dotted)
        if mod is None:
            return UNKNOWN
        return self._lookup_in_scope(mod, mod.tree, name)

    def _lookup_in_scope(self, mod: _Module, scope: ast.AST, name: str) -> Value:
        bindings = mod.bindings(scope).get(name)
        if not bindings:
            return UNKNOWN
        return self._guarded(("scope", mod.dotted, id(scope), name), lambda: self._eval_bindings(mod, bindings, name), UNKNOWN)

    def _eval_bindings(self, mod: _Module, bindings: list[Binding], name: str) -> Value:
        """The one value a name with these bindings has; a declared type (``x: T``, an annotated parameter) wins."""
        declared = [
            b for b in bindings
            if isinstance(b, AnnotBinding) or isinstance(b, ParamBinding) and b.arg.annotation is not None
        ]
        values = {
            self._eval_binding(mod, b)
            for b in declared or bindings
            if not self._is_none_assign(b)
            and not (isinstance(b, DefBinding) and _decorator_names(b.node) & {"setter", "deleter"})
        }
        return next(iter(values)) if len(values) == 1 else UNKNOWN

    @staticmethod
    def _is_none_assign(binding: Binding) -> bool:
        return isinstance(binding, AssignBinding) and isinstance(binding.value, ast.Constant) and binding.value.value is None

    def _eval_binding(self, mod: _Module, binding: Binding) -> Value:
        if isinstance(binding, ImportBinding):
            return self._resolve_import(mod, binding.level, binding.module, binding.name)
        if isinstance(binding, AssignBinding):
            return self.eval(mod, binding.value)
        if isinstance(binding, AnnotBinding):
            return self.eval_annotation(mod, binding.annotation)
        if isinstance(binding, DefBinding):
            value = AddonDef(mod.dotted, binding.node.lineno, binding.node)
            # A property's value is what its getter returns: its return annotation, else unknown.
            return self.call_of(value) if _decorator_names(binding.node) & _PROPERTIES else value
        if isinstance(binding, ClassBinding):
            return AddonClass(mod.dotted, binding.node.lineno, binding.node)
        if isinstance(binding, ParamBinding):
            func = binding.func
            owner = mod.parent.get(func)
            if binding.index == 0 and isinstance(owner, ast.ClassDef) and isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                decorators = _decorator_names(func)
                if "staticmethod" not in decorators:
                    if "classmethod" in decorators or func.name in ("__new__", "__init_subclass__", "__class_getitem__"):
                        return AddonClass(mod.dotted, owner.lineno, owner)
                    return AddonInstance(mod.dotted, owner.lineno, owner)
            if binding.arg.annotation is not None:
                return self.eval_annotation(mod, binding.arg.annotation)
            return UNKNOWN
        return UNKNOWN

    def _name_bindings(self, mod: _Module, node: ast.AST, name: str) -> tuple[ast.AST, list[Binding]] | None:
        """(scope, bindings) that ``name`` at ``node`` refers to, or None when unbound in the module."""
        for scope in mod.scope_chain(node):
            if name in mod.declared_global(scope):
                return mod.tree, mod.bindings(mod.tree).get(name, [])
            if name in mod.bindings(scope):
                return scope, mod.bindings(scope)[name]
        return None

    def lookup_name(self, mod: _Module, node: ast.AST, name: str) -> Value:
        found = self._name_bindings(mod, node, name)
        if found is not None:
            return self._lookup_in_scope(mod, found[0], name)
        if hasattr(builtins, name):
            return _builtin(name)
        return UNKNOWN

    # -- expression evaluation ---------------------------------------------
    def eval(self, mod: _Module, node: ast.AST) -> Value:
        if isinstance(node, ast.Name):
            return self.lookup_name(mod, node, node.id)
        if isinstance(node, ast.Attribute):
            return self.attr_of(self.eval(mod, node.value), node.attr)
        if isinstance(node, ast.Call):
            return self._eval_call(mod, node)
        if isinstance(node, (ast.BoolOp, ast.IfExp)):
            operands = node.values if isinstance(node, ast.BoolOp) else [node.body, node.orelse]
            values = {
                self.eval(mod, operand)
                for operand in operands
                if not (isinstance(operand, ast.Constant) and operand.value is None)
            }
            return next(iter(values)) if len(values) == 1 else UNKNOWN
        if isinstance(node, ast.NamedExpr):
            return self.eval(mod, node.value)
        return UNKNOWN

    def _eval_call(self, mod: _Module, node: ast.Call) -> Value:
        func = self.eval(mod, node.func)
        plain = not node.keywords and not any(isinstance(a, ast.Starred) for a in node.args)
        if func == _builtin("getattr") and len(node.args) >= 2 and plain:
            names = self.string_values(mod, node.args[1])
            if names is not None and len(names) == 1:
                return self.attr_of(self.eval(mod, node.args[0]), next(iter(names)))
            return UNKNOWN
        if func == _builtin("type") and len(node.args) == 1 and plain:
            return self._type_of(self.eval(mod, node.args[0]))
        if func == _builtin("super") and not node.args:
            return self._super_value(mod, node)
        if func in (Ext((("import", p), ("attr", "cast"))) for p in ("typing", "typing_extensions")):
            return self.eval_annotation(mod, node.args[0]) if len(node.args) == 2 else UNKNOWN
        return self.call_of(func)

    @staticmethod
    def _type_of(value: Value) -> Value:
        """``type(value)`` / ``value.__class__``."""
        if isinstance(value, AddonInstance):
            return AddonClass(value.module, value.lineno, value.node)
        if isinstance(value, Ext) and value.package not in _GENERIC_PACKAGES:
            return Ext(value.steps[:-1]) if value.steps[-1] == ("instance",) else value.then(("type",))
        return UNKNOWN

    def _super_value(self, mod: _Module, node: ast.AST) -> Value:
        func = mod.enclosing_function(node)
        owner = mod.parent.get(func) if func is not None else None
        if not isinstance(owner, ast.ClassDef):
            return UNKNOWN
        bases = self._class_bases(AddonClass(mod.dotted, owner.lineno, owner))
        if len(bases) != 1:
            return UNKNOWN
        base = bases[0]
        if isinstance(base, AddonClass):
            return AddonInstance(base.module, base.lineno, base.node)
        if isinstance(base, Ext) and base.package not in _GENERIC_PACKAGES:
            return base.then(("instance",))
        return UNKNOWN

    def eval_annotation(self, mod: _Module, node: ast.AST) -> Value:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            try:
                parsed = ast.parse(node.value, mode="eval").body
            except SyntaxError:
                return UNKNOWN
            for child in ast.walk(parsed):
                mod.parent.setdefault(child, node)
            mod.parent[parsed] = node
            return self.eval_annotation(mod, parsed)
        members = union_members(node)
        if members != [node]:
            values = {self.eval_annotation(mod, m) for m in members}
            return next(iter(values)) if len(values) == 1 else UNKNOWN
        if isinstance(node, (ast.Name, ast.Attribute)):
            value = self.eval(mod, node)
            if isinstance(value, AddonClass):
                return AddonInstance(value.module, value.lineno, value.node)
            if isinstance(value, Ext) and value.package not in _GENERIC_PACKAGES:
                return value.then(("instance",))
        return UNKNOWN

    def attr_of(self, value: Value, name: str) -> Value:
        if name == "__class__":
            return self._type_of(value)
        if isinstance(value, Ext):
            return value.then(("attr", name))
        if isinstance(value, AddonModule):
            return self._addon_module_attr(value.name, name)
        if isinstance(value, AddonInstance):
            found = self._addon_instance_attr(value, name)
            if found is not None:
                return found
            base = self._external_base(value)
            return base.then(("instance",), ("attr", name)) if isinstance(base, Ext) else UNKNOWN
        if isinstance(value, AddonClass):
            base = self._external_base(value)
            if not self._addon_defines(value, name) and isinstance(base, Ext):
                return base.then(("attr", name))
        return UNKNOWN

    def call_of(self, value: Value) -> Value:
        if isinstance(value, Ext):
            return UNKNOWN if value.package in _GENERIC_PACKAGES else value.then(("call",))
        if isinstance(value, AddonClass):
            return AddonInstance(value.module, value.lineno, value.node)
        if isinstance(value, AddonDef) and isinstance(value.node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if value.node.returns is not None and not isinstance(value.node, ast.AsyncFunctionDef):
                return self.eval_annotation(self.modules[value.module], value.node.returns)
        return UNKNOWN

    # -- add-on classes ----------------------------------------------------
    def _class_bases(self, cls: AddonClass | AddonInstance) -> list[Value]:
        mod = self.modules[cls.module]
        return [self.eval(mod, base) for base in cls.node.bases]

    def _external_bases(self, cls: AddonClass | AddonInstance) -> list[Ext]:
        """The non-add-on classes in the MRO of an add-on class (``object`` left out)."""
        out: list[Ext] = []
        for base in self._class_bases(cls):
            for ext in self._external_bases(base) if isinstance(base, AddonClass) else [base]:
                if isinstance(ext, Ext) and ext.steps != _OBJECT and ext not in out:
                    out.append(ext)
        return out

    def _external_base(self, cls: AddonClass | AddonInstance) -> Ext | _Unknown | None:
        """Where an inherited name comes from: None without an external base, UNKNOWN when several could."""
        bases = self._external_bases(cls)
        if len(bases) > 1 and any(b.package in ANKI_PACKAGES for b in bases):
            return UNKNOWN
        return bases[0] if bases else None

    def _self_assignments(self, cls: ast.ClassDef, name: str | None) -> list[tuple[str, ast.Attribute, Binding]]:
        """``self.<name>`` assignments in the class's methods (every private one when ``name`` is None).

        Returns (name, attribute node, binding) triples.
        """
        out = []
        for item in cls.body:
            if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            self_name = _first_param(item)
            if self_name is None:
                continue
            for node in ast.walk(item):
                targets: list[tuple[ast.AST, Binding]] = []
                if isinstance(node, ast.Assign):
                    targets = [(t, AssignBinding(node.value, item)) for t in node.targets]
                elif isinstance(node, ast.AnnAssign):
                    targets = [(node.target, AnnotBinding(node.annotation, item, node.value))]
                elif isinstance(node, ast.AugAssign):
                    targets = [(node.target, _OPAQUE)]
                for target, binding in targets:
                    for sub in ast.walk(target):
                        if (
                            isinstance(sub, ast.Attribute)
                            and (sub.attr == name if name is not None else is_private(sub.attr))
                            and isinstance(sub.value, ast.Name)
                            and sub.value.id == self_name
                        ):
                            out.append((sub.attr, sub, binding if sub is target else _OPAQUE))
        return out

    def _addon_defines(self, cls: AddonClass | AddonInstance, name: str) -> bool:
        return self._addon_class_bindings(cls, name) is not None

    def _addon_class_bindings(self, cls: AddonClass | AddonInstance, name: str) -> tuple[_Module, list[Binding]] | None:
        """Where the add-on class, or an add-on base, binds ``name``: (its module, bindings)."""
        mod = self.modules[cls.module]
        found = list(mod.bindings(cls.node).get(name, ())) + [b for _, _, b in self._self_assignments(cls.node, name)]
        if found:
            return mod, found
        for base in self._class_bases(cls):
            if isinstance(base, AddonClass):
                inherited = self._addon_class_bindings(base, name)
                if inherited is not None:
                    return inherited
        return None

    def _addon_instance_attr(self, inst: AddonInstance, name: str) -> Value | None:
        found = self._addon_class_bindings(inst, name)
        if found is None:
            return None
        mod, bindings = found
        return self._guarded(
            ("instance", inst.module, inst.lineno, name), lambda: self._eval_bindings(mod, bindings, name), UNKNOWN
        )

    def _could_be_anki(self, value: Value) -> bool:
        if isinstance(value, (AddonModule, AddonDef)):
            return False
        if isinstance(value, (AddonClass, AddonInstance)):
            value = self._external_base(value)
            if value is None:
                return False
        if isinstance(value, Ext):
            return value.package in ANKI_PACKAGES
        return True

    def _guarded(self, key: tuple, compute, default=None):
        """``compute()``, or ``default`` when it is already being computed (a cycle)."""
        if key in self._active:
            return default
        self._active.add(key)
        try:
            return compute()
        finally:
            self._active.discard(key)

    # -- tracing strings (attribute and module names) ----------------------
    def string_values(self, mod: _Module, node: ast.AST) -> frozenset[str] | None:
        """Every string ``node`` can evaluate to, or None when that cannot be traced."""
        if isinstance(node, ast.Constant):
            return frozenset({node.value}) if isinstance(node.value, str) else None
        if isinstance(node, (ast.IfExp, ast.BoolOp)):
            operands = node.values if isinstance(node, ast.BoolOp) else [node.body, node.orelse]
            return self._union(self.string_values(mod, o) for o in operands)
        if isinstance(node, ast.Name):
            found = self._name_bindings(mod, node, node.id)
            if found is None or not found[1]:
                return None
            scope, bindings = found
            return self._guarded(
                ("strings", mod.dotted, id(scope), node.id),
                lambda: self._union(self._binding_strings(mod, b, node.id) for b in bindings),
            )
        return None

    @staticmethod
    def _union(parts: Iterable[frozenset[str] | None]) -> frozenset[str] | None:
        out: set[str] = set()
        for part in parts:
            if part is None:
                return None
            out |= part
        return frozenset(out)

    def _binding_strings(self, mod: _Module, binding: Binding, name: str) -> frozenset[str] | None:
        if isinstance(binding, AssignBinding):
            if isinstance(binding.value, ast.Constant) and binding.value.value is None:
                return frozenset()
            return self.string_values(mod, binding.value)
        if isinstance(binding, AnnotBinding):
            return self.string_values(mod, binding.value) if binding.value is not None else None
        if isinstance(binding, ImportBinding):
            attr = binding.name
            target = self._relative_target(mod, binding.level, binding.module) if binding.level else binding.module
            other = self.modules.get(target or "")
            bindings = other.bindings(other.tree).get(attr) if attr is not None and other is not None else None
            if not bindings:
                return None
            return self._guarded(
                ("strings", other.dotted, id(other.tree), attr),
                lambda: self._union(self._binding_strings(other, b, attr) for b in bindings),
            )
        if isinstance(binding, ForBinding):
            return self._for_strings(mod, binding.loop, name)
        return None

    def _for_strings(self, mod: _Module, loop: ast.AST, name: str) -> frozenset[str] | None:
        """Strings a plain ``for name in <literal tuple/list/set>`` target takes (also through ``reversed()`` etc.)."""
        target = loop.target
        if not (isinstance(target, ast.Name) and target.id == name):
            return None
        it = loop.iter
        while isinstance(it, ast.Call) and len(it.args) == 1 and not it.keywords:
            if self.eval(mod, it.func) not in {_builtin(n) for n in ("reversed", "list", "tuple", "sorted", "set", "frozenset", "iter")}:
                return None
            it = it.args[0]
        if not isinstance(it, (ast.Tuple, ast.List, ast.Set)) or any(isinstance(e, ast.Starred) for e in it.elts):
            return None
        return self._union(self.string_values(mod, e) for e in it.elts)

    # -- discovery -----------------------------------------------------------
    def scan(self) -> ScanResult:
        result = ScanResult()
        for mod in self.modules.values():
            self._scan_module(mod, result)
        result.uses.sort(key=lambda u: (u.file, u.line, u.expr, u.name))
        result.unresolved.sort(key=lambda u: (u.file, u.line, u.expr))
        return result

    def _call_shape(self, mod: _Module, node: ast.AST) -> CallShape | None:
        parent = mod.parent.get(node)
        if isinstance(parent, ast.Call) and parent.func is node:
            return CallShape(
                positional=sum(1 for a in parent.args if not isinstance(a, ast.Starred)),
                keywords=tuple(k.arg for k in parent.keywords if k.arg is not None),
                star_args=any(isinstance(a, ast.Starred) for a in parent.args),
                star_kwargs=any(k.arg is None for k in parent.keywords),
            )
        return None

    def _scan_module(self, mod: _Module, result: ScanResult) -> None:
        for node in ast.walk(mod.tree):
            if isinstance(node, ast.Attribute) and is_private(node.attr):
                self._classify(mod, node, node.value, node.attr, node, result)
            elif isinstance(node, ast.MatchClass):
                for name in filter(is_private, node.kwd_attrs):
                    # ``case C(_x=v)`` reads ``_x`` from a C instance.
                    self._classify(mod, node, node.cls, name, None, result, self.eval_annotation(mod, node.cls))
            elif isinstance(node, ast.Call):
                self._scan_call(mod, node, result)
            elif isinstance(node, ast.Subscript):
                self._scan_subscript(mod, node, result)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                self._scan_import(mod, node, result)
            elif isinstance(node, ast.ClassDef):
                self._scan_overrides(mod, node, result)

    def _unresolved(self, mod: _Module, site: ast.AST, reason: str, result: ScanResult, advice: str = DECLARE_ADVICE) -> None:
        result.unresolved.append(Unresolved(mod.rel_path, site.lineno, ast.unparse(site), reason, advice))

    def _scan_call(self, mod: _Module, node: ast.Call, result: ScanResult) -> None:
        if isinstance(node.func, ast.Attribute):
            if node.func.attr not in _INTERESTING_CALL_ATTRS:
                return
        elif not isinstance(node.func, ast.Name):
            return
        args = node.args
        if isinstance(node.func, ast.Attribute) and node.func.attr in _DUNDER_ATTR_METHODS:
            owner = self.eval(mod, node.func.value)
            if owner in (_builtin("object"), _builtin("type")):
                if len(args) >= 2:
                    self._dynamic_access(mod, node, args[0], args[1], result)
            elif args:
                self._dynamic_access(mod, node, node.func.value, args[0], result)
            return
        func = self.eval(mod, node.func)
        if not isinstance(func, Ext):
            return
        if func.steps[0] == ("import", "builtins") and len(func.steps) == 2 and func.steps[1][1] in _ATTR_FUNCS:
            if len(args) >= 2 and not any(isinstance(a, ast.Starred) for a in args[:2]):
                self._dynamic_access(mod, node, args[0], args[1], result)
            elif args or node.keywords:
                self._unresolved(
                    mod, node, f"`{func.steps[1][1]}` called with unpacked arguments", result,
                    "pass the object and the name as plain arguments",
                )
        elif func == _builtin("__import__") and args:
            self._dynamic_import(mod, node, args[0], None, result)
        elif func == Ext((("import", "importlib"), ("attr", "import_module"))) and args:
            package = args[1] if len(args) > 1 else next((k.value for k in node.keywords if k.arg == "package"), None)
            self._dynamic_import(mod, node, args[0], package, result)
        elif func in (Ext((("import", "operator"), ("attr", n))) for n in ("attrgetter", "methodcaller")):
            names_nodes = args if func.steps[1][1] == "attrgetter" else args[:1]
            for name_node in names_nodes:
                values = self.string_values(mod, name_node)
                if values is None or any(is_private(part) for v in values for part in v.split(".")):
                    self._unresolved(
                        mod, node,
                        f"`{func.steps[1][1]}` with a private or untraceable name: the object it is applied to is not visible",
                        result,
                        "use plain attribute access on a typed receiver instead",
                    )
                    return

    def _scan_subscript(self, mod: _Module, node: ast.Subscript, result: ScanResult) -> None:
        value = node.value
        if isinstance(value, ast.Attribute) and value.attr == "__dict__":
            self._dynamic_access(mod, node, value.value, node.slice, result)
        elif isinstance(value, ast.Attribute) and value.attr == "modules":
            if self.eval(mod, value) == Ext((("import", "sys"), ("attr", "modules"))):
                # A module name that does not trace to literals is unsupported, as for import_module.
                for dotted in sorted(self.string_values(mod, node.slice) or ()):
                    self._record_module_import(mod, node.lineno, ast.unparse(node), dotted, [], result)
        elif isinstance(value, ast.Call) and len(value.args) == 1 and not value.keywords:
            if self.eval(mod, value.func) == _builtin("vars"):
                self._dynamic_access(mod, node, value.args[0], node.slice, result)

    def _dynamic_access(self, mod: _Module, site: ast.AST, receiver: ast.AST, name_node: ast.AST, result: ScanResult) -> None:
        values = self.string_values(mod, name_node)
        if values is None:
            if self._could_be_anki(self.eval(mod, receiver)):
                self._unresolved(
                    mod, site,
                    f"attribute name `{ast.unparse(name_node)}` cannot be traced to literals, "
                    f"and `{ast.unparse(receiver)}` may be an Anki object",
                    result,
                    "use a literal name, a constant, or a loop over a literal tuple (a parameter, or a name "
                    f"read back out of a list, dict or tuple, is not traced); or if `{ast.unparse(receiver)}` "
                    "is never an Anki object, declare it as an add-on class or Protocol or a library class "
                    "(then names on it are not checked)",
                )
            return
        for name in sorted(values):
            if is_private(name):
                self._classify(mod, site, receiver, name, None, result)

    def _dynamic_import(self, mod: _Module, site: ast.AST, name_node: ast.AST, package_node: ast.AST | None, result: ScanResult) -> None:
        values = self.string_values(mod, name_node)
        if values is None:
            return  # documented as unsupported: a module name that does not trace to literals
        for dotted in sorted(values):
            if dotted.startswith("."):
                packages = self.string_values(mod, package_node) if package_node is not None else None
                if packages is None or len(packages) != 1:
                    if any(is_private(p) for p in dotted.split(".") if p):
                        self._unresolved(
                            mod, site, "relative import of a private module with an untraceable package", result,
                            "use an absolute, literal module name",
                        )
                    continue
                package = next(iter(packages))
                level = len(dotted) - len(dotted.lstrip("."))
                base = package.rsplit(".", level - 1)[0] if level > 1 else package
                dotted = f"{base}.{dotted.lstrip('.')}" if dotted.lstrip(".") else base
            self._record_module_import(mod, site.lineno, ast.unparse(site), dotted, [], result)

    def _scan_import(self, mod: _Module, node: ast.Import | ast.ImportFrom, result: ScanResult) -> None:
        if isinstance(node, ast.ImportFrom):
            if node.level or not node.module:
                return
            modules = [(node.module, [a.name for a in node.names if a.name != "*"])]
        else:
            modules = [(alias.name, []) for alias in node.names]
        for dotted, names in modules:
            self._record_module_import(mod, node.lineno, ast.unparse(node), dotted, names, result)

    @staticmethod
    def _record_module_import(mod: _Module, lineno: int, expr: str, dotted: str, names: list[str], result: ScanResult) -> None:
        parts = dotted.split(".")
        if parts[0] not in ANKI_PACKAGES:
            return
        private_seen = is_private(parts[0])
        if private_seen:
            result.uses.append(PrivateUse(mod.rel_path, lineno, expr, (("root",),), parts[0]))
        for i in range(1, len(parts)):
            if is_private(parts[i]) or private_seen:
                private_seen = True
                result.uses.append(PrivateUse(mod.rel_path, lineno, expr, (("import", ".".join(parts[:i])),), parts[i]))
        for name in names:
            if private_seen or is_private(name):
                result.uses.append(PrivateUse(mod.rel_path, lineno, expr, (("import", dotted),), name))

    def _scan_overrides(self, mod: _Module, node: ast.ClassDef, result: ScanResult) -> None:
        """Private names an add-on subclass of Anki classes defines (itself or in an add-on mixin) must exist on each."""
        cls = AddonClass(mod.dotted, node.lineno, node)
        bases = [b for b in self._external_bases(cls) if b.package in ANKI_PACKAGES]
        if not bases:
            return
        defined = self._private_definitions(mod, node)
        for mixin in self._addon_mixins(cls):
            for name, where in self._private_definitions(self.modules[mixin.module], mixin.node).items():
                defined.setdefault(name, where)
        for base in bases:
            for name, (file, lineno) in defined.items():
                result.uses.append(PrivateUse(
                    file, lineno, f"class {node.name}: {name}", base.then(("instance",)).steps, name, kind="override",
                ))

    def _private_definitions(self, mod: _Module, node: ast.ClassDef) -> dict[str, tuple[str, int]]:
        """Private names a class body or its methods' ``self.<name> = ...`` define: name -> (file, line)."""
        defined: dict[str, tuple[str, int]] = {}
        for item in node.body:
            names: list[str] = []
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names = [item.name]
            elif isinstance(item, ast.Assign):
                names = [n for t in item.targets for n in _target_names(t)]
            elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                names = [item.target.id]
            for name in names:
                defined.setdefault(name, (mod.rel_path, item.lineno))
        for name, attr_node, _ in self._self_assignments(node, None):
            defined.setdefault(name, (mod.rel_path, attr_node.lineno))
        return {n: w for n, w in defined.items() if is_private(n) and not n.startswith("__")}

    def _addon_mixins(self, cls: AddonClass) -> list[AddonClass]:
        """Add-on bases of ``cls`` with no external base of their own (their names land in ``cls``'s MRO)."""
        out: list[AddonClass] = []
        for base in self._class_bases(cls):
            if isinstance(base, AddonClass) and not self._external_bases(base):
                out += [base, *self._addon_mixins(base)]
        return out

    def _subclasses(self, cls: AddonClass | AddonInstance) -> list[AddonClass | AddonInstance]:
        """Add-on classes that inherit from ``cls``, directly or not (as the same kind of value)."""
        if self._class_nodes is None:
            self._class_nodes = [
                (mod.dotted, n) for mod in self.modules.values() for n in ast.walk(mod.tree) if isinstance(n, ast.ClassDef)
            ]

        def inherits(sub: AddonClass) -> bool:
            return any(
                isinstance(b, AddonClass) and (b.node is cls.node or inherits(b)) for b in self._class_bases(sub)
            )

        return [type(cls)(m, n.lineno, n) for m, n in self._class_nodes if n is not cls.node and inherits(AddonClass(m, n.lineno, n))]

    def _classify(
        self,
        mod: _Module,
        site: ast.AST,
        receiver_node: ast.AST,
        name: str,
        attr_node: ast.Attribute | None,
        result: ScanResult,
        receiver: Value | None = None,
    ) -> None:
        if receiver is None:
            receiver = self.eval(mod, receiver_node)
        text = ast.unparse(receiver_node)
        if isinstance(receiver, (AddonModule, AddonDef)):
            return
        if isinstance(receiver, (AddonClass, AddonInstance)):
            if self._addon_defines(receiver, name):
                return  # an override of an Anki member is checked by _scan_overrides
            # Inherited: from the external base, or, in a mixin without one, from the
            # external base of each add-on class that mixes it in.
            mixin = self._external_base(receiver) is None
            by_base: dict = {}
            for owner in self._subclasses(receiver) if mixin else [receiver]:
                if not self._addon_defines(owner, name):
                    by_base.setdefault(self._external_base(owner), []).append(owner)
            by_base.pop(None, None)
            if UNKNOWN in by_base:
                cls = by_base[UNKNOWN][0]
                self._unresolved(
                    mod, site,
                    f"`{text}` is of add-on class `{cls.node.name}` ({self._where(cls)}) with several external bases: "
                    f"cannot tell which provides `{name}`",
                    result, "`cast(Base, ...)` to the class that provides it",
                )
                return
            for base, owners in by_base.items():
                note = f" (in {', '.join(f'{o.node.name} at {self._where(o)}' for o in owners)})" if mixin else ""
                instance = base.then(("instance",)) if isinstance(receiver, AddonInstance) else base
                self._record_use(mod, site, instance, name, attr_node, result, note)
            return
        if isinstance(receiver, _Unknown):
            self._unresolved(mod, site, f"cannot tell what `{text}` is{self._origin(mod, receiver_node)}", result)
            return
        self._record_use(mod, site, receiver, name, attr_node, result)

    def _where(self, value: AddonDef | AddonClass | AddonInstance) -> str:
        return f"{self.modules[value.module].rel_path}:{value.lineno}"

    def _origin(self, mod: _Module, node: ast.AST) -> str:
        """Where else in the add-on an untyped receiver gets its value (``"; ..."``), or ``""``."""
        if isinstance(node, ast.Call):
            func = self.eval(mod, node.func)
            if isinstance(func, AddonDef):
                return f"; `{ast.unparse(node.func)}` ({self._where(func)}) has no return annotation the scanner can use"
            return ""
        found: tuple[_Module, list[Binding]] | None = None
        if isinstance(node, ast.Attribute):
            name, owner = node.attr, self.eval(mod, node.value)
            if isinstance(owner, (AddonClass, AddonInstance)):
                found = self._addon_class_bindings(owner, name)
            elif isinstance(owner, AddonModule) and owner.name in self.modules:
                other = self.modules[owner.name]
                found = other, other.bindings(other.tree).get(name, [])
        elif isinstance(node, ast.Name):
            name = node.id
            scoped = self._name_bindings(mod, node, name)
            bindings = scoped[1] if scoped else []
            if len(bindings) == 1 and isinstance(bindings[0], AssignBinding):
                return self._guarded(("origin", id(node)), lambda: self._origin(mod, bindings[0].value), "")
            if len(bindings) == 1 and isinstance(bindings[0], ImportBinding) and bindings[0].name:
                b = bindings[0]
                other = self.modules.get(self._relative_target(mod, b.level, b.module) if b.level else b.module or "")
                if other is not None:
                    name = b.name
                    found = other, other.bindings(other.tree).get(name, [])
        if not found or not found[1]:
            return ""
        lines = sorted({line for line in map(_binding_line, found[1]) if line})
        return f"; `{name}` gets its value at {found[0].rel_path}:{','.join(map(str, lines)) or '?'}"

    def _record_use(
        self, mod: _Module, site: ast.AST, receiver: Ext, name: str, attr_node: ast.Attribute | None,
        result: ScanResult, note: str = "",
    ) -> None:
        expr = ast.unparse(site) + note
        call = self._call_shape(mod, attr_node) if attr_node is not None else None
        if receiver.package not in ANKI_PACKAGES:
            result.foreign.append(PrivateUse(mod.rel_path, site.lineno, expr, receiver.steps, name, call))
            return
        result.uses.append(PrivateUse(mod.rel_path, site.lineno, expr, receiver.steps, name, call))
        # Whatever is reached through a private object is private API as well.
        steps = receiver.steps + (("attr", name),)
        node = attr_node
        while node is not None:
            parent = mod.parent.get(node)
            if isinstance(parent, ast.Call) and parent.func is node:
                steps = steps + (("call",),)
                node = parent
                parent = mod.parent.get(node)
            if not (isinstance(parent, ast.Attribute) and parent.value is node) or is_private(parent.attr):
                break  # a private name further on is classified (and followed) on its own
            result.uses.append(PrivateUse(
                mod.rel_path, parent.lineno, ast.unparse(parent), steps, parent.attr,
                self._call_shape(mod, parent),
            ))
            steps = steps + (("attr", parent.attr),)
            node = parent


def scan_addon(root: Path, package: str = "anki_mcp_server", display_root: Path | None = None) -> ScanResult:
    return Scanner(root, package, display_root).scan()


def describe_receiver(steps: Iterable) -> str:
    """Human-readable form of a receiver path, e.g. ``aqt.mw.reviewer``."""
    out = ""
    for step in steps:
        op = step[0]
        if op == "import":
            out = step[1]
        elif op == "root":
            out = "<top level>"
        elif op == "attr":
            out = f"{out}.{step[1]}"
        elif op == "call":
            out = f"{out}()"
        elif op == "instance":
            out = f"<{out} instance>"
        elif op == "type":
            out = f"type({out})"
    return out


PROBE = Path(__file__).with_name("private_anki_api_probe.py")


def run_probe(uses: Iterable[PrivateUse], extra_paths: Iterable[Path] = (), timeout: float = 300) -> dict:
    """Check ``uses`` against the Anki importable by this interpreter, in a fresh process.

    Fresh because the unit-test conftest has replaced ``aqt`` with a stub in
    this one. ``-P`` keeps ``tests/unit`` off the probe's ``sys.path``. The
    report comes back in a file, so whatever Anki prints on import cannot
    corrupt it.
    """
    import json
    import os
    import subprocess
    import sys
    import tempfile

    with tempfile.TemporaryDirectory(prefix="ankimcp-probe-") as tmp:
        out_path = Path(tmp) / "report.json"
        command = [sys.executable, "-P", str(PROBE), "--out", str(out_path)]
        for path in extra_paths:
            command += ["--path", str(path)]
        env = dict(os.environ)
        env.setdefault("QT_QPA_PLATFORM", "offscreen")
        proc = subprocess.run(
            command,
            input=json.dumps([u.to_json() for u in uses]),
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout,
        )
        if proc.returncode != 0 or not out_path.exists():
            raise RuntimeError(
                f"private API probe failed (exit {proc.returncode}):\n{proc.stderr.strip()}\n{proc.stdout.strip()}"
            )
        return json.loads(out_path.read_text(encoding="utf-8"))


def find_problems(scan: ScanResult, report: dict) -> list[str]:
    """One line per use the installed Anki does not support, or that could not be checked."""
    problems = [
        f"{u.where}: `{u.expr}` -- receiver not resolvable ({u.reason}); {u.advice}"
        for u in scan.unresolved
    ]
    for r in report["results"]:
        if r["status"] == "missing":
            problems.append(f"{r['where']}: `{r['expr']}` -- MISSING: {r['detail']}")
        elif r["status"] == "unresolved":
            problems.append(f"{r['where']}: `{r['expr']}` -- receiver not resolvable in Anki: {r['detail']}")
        elif r["status"] not in ("ok", "not_anki"):
            problems.append(f"{r['where']}: `{r['expr']}` -- PROBE ERROR: {r['detail']}")
        elif r.get("call_status") == "mismatch":
            problems.append(f"{r['where']}: `{r['expr']}(...)` -- CALL INCOMPATIBLE: {r['call_detail']}")
    return problems
