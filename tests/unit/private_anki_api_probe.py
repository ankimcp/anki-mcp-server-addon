"""Check private Anki API uses against the installed Anki (run as a subprocess).

``test_private_anki_api.py`` runs this script with the test interpreter and
feeds it the uses ``private_anki_api_scan.py`` found, as JSON on stdin; the
report is written to the file named by ``--out`` (not stdout, so anything Anki
prints on import cannot corrupt it). It runs in a fresh process because the
unit-test conftest replaces ``aqt`` with a stub; here ``anki``/``aqt`` are the
real, installed ones (or, for the checker's own tests, a fake tree passed with
``--path``).

Each receiver path is followed step by step over real modules and classes.
Where a value only exists at runtime (``aqt.mw`` is None until Anki starts,
instance attributes are set in methods) its type comes from Anki's own source:
module and class annotations, ``self.<name>: T`` annotations, and
``self.<name> = SomeClass(...)`` (or ``= typed_param.attr``) assignments in the
class's methods, all walked through the MRO. A union type is followed on every
member, and a name must exist on all of them. A private name counts as present
when ``inspect.getattr_static`` finds it, when a class in the MRO annotates it,
or when one of its methods assigns ``self.<name>``. A call to it is checked
against ``inspect.signature`` (argument count and keyword names) when the
target is a Python function; a C/pyo3 callable or a callable stored in an
attribute is reported as not checkable.

Every use gets exactly one result, whatever happens checking another one: a
module that cannot be imported is MISSING for that use, any other failure is
reported as a probe error for that use.
"""
from __future__ import annotations

import argparse
import ast
import functools
import importlib
import importlib.util
import importlib.metadata
import inspect
import json
import sys
import types
from dataclasses import dataclass
from pathlib import Path

ANKI_PACKAGES = ("anki", "aqt", "_aqt")


def union_members(node: ast.AST) -> list[ast.AST]:
    """Members of a ``X | Y`` / ``Optional[X]`` / ``Union[X, Y]`` annotation, ``None`` dropped (as in the scanner)."""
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


@dataclass(frozen=True)
class Module:
    obj: types.ModuleType


@dataclass(frozen=True)
class Root:
    """The top level: looking a name up imports it as a top-level package."""


@dataclass(frozen=True)
class Class:
    cls: type


@dataclass(frozen=True)
class Instance:
    cls: type


@dataclass(frozen=True)
class Function:
    fn: object
    drop_first: bool


@dataclass(frozen=True)
class OneOf:
    """A value that is any one of ``members`` at runtime (a union annotation)."""

    members: frozenset


class Unknown:
    def __init__(self, reason: str) -> None:
        self.reason = reason


class Missing(Exception):
    def __init__(self, owner: str) -> None:
        super().__init__(owner)
        self.owner = owner


def _describe(state) -> str:
    if isinstance(state, Module):
        return f"module {state.obj.__name__}"
    if isinstance(state, Root):
        return "top level"
    if isinstance(state, Class):
        return f"class {_qualname(state.cls)}"
    if isinstance(state, Instance):
        return f"{_qualname(state.cls)} instance"
    if isinstance(state, Function):
        return f"function {getattr(state.fn, '__qualname__', state.fn)}"
    if isinstance(state, OneOf):
        return " | ".join(sorted(_describe(m) for m in state.members))
    return f"unknown ({state.reason})"


def _qualname(cls: type) -> str:
    return f"{cls.__module__}.{cls.__qualname__}"


def _is_anki(state) -> bool:
    if isinstance(state, OneOf):
        return all(_is_anki(m) for m in state.members)
    if isinstance(state, Root):
        return True
    if isinstance(state, Module):
        name = state.obj.__name__
    elif isinstance(state, Function):
        name = getattr(state.fn, "__module__", "")
    else:
        name = getattr(state.cls, "__module__", "")
    return (name or "").split(".")[0] in ANKI_PACKAGES


def _join(states: list):
    """One state for a value that can be any of ``states``."""
    flat = set()
    for state in states:
        if isinstance(state, Unknown):
            return state
        flat |= state.members if isinstance(state, OneOf) else {state}
    return next(iter(flat)) if len(flat) == 1 else OneOf(frozenset(flat))


def _instances(classes: frozenset | None):
    return _join([Instance(c) for c in classes]) if classes else None


# ---------------------------------------------------------------------------
# Source access
# ---------------------------------------------------------------------------
@functools.lru_cache(maxsize=None)
def _module_tree(module_name: str) -> ast.Module | None:
    module = sys.modules.get(module_name)
    try:
        source = inspect.getsource(module) if module is not None else None
    except (OSError, TypeError):
        source = None
    return ast.parse(source) if source else None


def _class_node(cls: type) -> ast.ClassDef | None:
    tree = _module_tree(cls.__module__)
    if tree is None:
        return None
    nodes: list = [tree]
    for part in cls.__qualname__.split("."):
        found = None
        for parent in nodes:
            for child in getattr(parent, "body", ()):
                if isinstance(child, ast.ClassDef) and child.name == part:
                    found = child
        if found is None:
            return None
        nodes = [found]
    return nodes[0]


def _import_binding(body_owner: ast.AST, name: str, package: str | None):
    """Object bound to ``name`` by an import anywhere under ``body_owner`` (incl. TYPE_CHECKING)."""
    for node in ast.walk(body_owner):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if (alias.asname or alias.name) == name:
                    base = importlib.util.resolve_name("." * node.level + (node.module or ""), package) if node.level else node.module
                    module = importlib.import_module(base)
                    if hasattr(module, alias.name):
                        return getattr(module, alias.name)
                    return importlib.import_module(f"{base}.{alias.name}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname == name:
                    return importlib.import_module(alias.name)
                if alias.asname is None and alias.name.split(".")[0] == name:
                    return importlib.import_module(name)
    raise LookupError(name)


_NOT_FOUND = object()


def _resolve_name(name: str, module_name: str, func: ast.AST | None = None):
    import builtins

    module = sys.modules[module_name]
    package = module.__package__ or module_name.rpartition(".")[0]
    if func is not None:
        try:
            return _import_binding(func, name, package)
        except (LookupError, ImportError):
            pass
    if name in vars(module):
        return vars(module)[name]
    tree = _module_tree(module_name)
    if tree is not None:
        try:
            return _import_binding(tree, name, package)
        except (LookupError, ImportError):
            pass
    return getattr(builtins, name, _NOT_FOUND)


# ---------------------------------------------------------------------------
# Type inference from Anki's source
# ---------------------------------------------------------------------------
def _eval_type_expr(node: ast.AST, module_name: str, func: ast.AST | None = None) -> frozenset | None:
    """The classes an annotation-like expression names (several for a union), or None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        try:
            node = ast.parse(node.value, mode="eval").body
        except SyntaxError:
            return None
    members = union_members(node)
    found: set = set()
    for member in members:
        if isinstance(member, ast.Constant) and isinstance(member.value, str):
            classes = _eval_type_expr(member, module_name, func)
            if classes is None:
                return None
            found |= classes
            continue
        cls = _eval_dotted(member, module_name, func) if isinstance(member, (ast.Name, ast.Attribute)) else None
        if not isinstance(cls, type):
            return None
        found.add(cls)
    return frozenset(found) or None


def _eval_dotted(node: ast.AST, module_name: str, func: ast.AST | None):
    if isinstance(node, ast.Name):
        value = _resolve_name(node.id, module_name, func)
        return None if value is _NOT_FOUND else value
    if isinstance(node, ast.Attribute):
        base = _eval_dotted(node.value, module_name, func)
        if base is None:
            return None
        if hasattr(base, node.attr):
            return getattr(base, node.attr)
        if isinstance(base, types.ModuleType):
            try:
                return importlib.import_module(f"{base.__name__}.{node.attr}")
            except ImportError:
                return None
    return None


def _annotation_types(annotation, module_name: str) -> frozenset | None:
    if isinstance(annotation, str):
        return _eval_type_expr(ast.Constant(annotation), module_name)
    if isinstance(annotation, type):
        return frozenset({annotation})
    import typing

    members = [a for a in typing.get_args(annotation) if a is not type(None)]
    if members and all(isinstance(m, type) for m in members):
        return frozenset(members)
    return None


_IN_PROGRESS: set = set()


def _value_types(node: ast.AST, module_name: str, func: ast.AST | None) -> frozenset | None:
    """Classes of the value an assignment's right-hand side produces, or None."""
    if isinstance(node, (ast.BoolOp, ast.IfExp)):
        operands = node.values if isinstance(node, ast.BoolOp) else [node.body, node.orelse]
        found: set = set()
        for operand in operands:
            if isinstance(operand, ast.Constant) and operand.value is None:
                continue
            classes = _value_types(operand, module_name, func)
            if classes is None:
                return None
            found |= classes
        return frozenset(found) or None
    if isinstance(node, ast.Call):
        target = _eval_dotted(node.func, module_name, func)
        if isinstance(target, type):
            return frozenset({target})
        if callable(target):
            hints = _raw_annotations(target)
            if "return" in hints:
                return _annotation_types(hints["return"], getattr(target, "__module__", module_name))
        return None
    if isinstance(node, ast.Name) and isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
        for arg in [*func.args.posonlyargs, *func.args.args, *func.args.kwonlyargs]:
            if arg.arg == node.id and arg.annotation is not None:
                return _eval_type_expr(arg.annotation, module_name, func)
        return None
    if isinstance(node, ast.Attribute):
        # ``self.web = mw.web`` with ``mw: AnkiQt``: the attribute's type on the typed parameter.
        owners = _value_types(node.value, module_name, func)
        if owners is None:
            return None
        found = set()
        for owner in owners:
            key = (owner, node.attr)
            if key in _IN_PROGRESS:
                return None
            _IN_PROGRESS.add(key)
            try:
                state, _ = lookup(Instance(owner), node.attr)
            except (Missing, LookupError, ImportError):
                return None
            finally:
                _IN_PROGRESS.discard(key)
            members = state.members if isinstance(state, OneOf) else {state}
            if not all(isinstance(m, Instance) for m in members):
                return None
            found |= {m.cls for m in members}
        return frozenset(found)
    return None


def _raw_annotations(obj) -> dict:
    try:
        return dict(inspect.get_annotations(obj))
    except Exception:  # noqa: BLE001
        return {}


def _instance_declarations(cls: type, name: str) -> tuple[list[tuple[str, frozenset | None]], list[tuple[str, frozenset | None]]]:
    """Where an instance attribute is declared in the MRO: (annotations, assignments), each (description, classes)."""
    annotated, assigned = [], []
    for klass in inspect.getmro(cls):
        annotations = _raw_annotations(klass)
        if name in annotations:
            annotated.append((f"annotated on {_qualname(klass)}", _annotation_types(annotations[name], klass.__module__)))
        node = _class_node(klass)
        if node is None:
            continue
        for item in node.body:
            if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            params = [*item.args.posonlyargs, *item.args.args]
            if not params:
                continue
            self_name = params[0].arg
            for sub in ast.walk(item):
                if isinstance(sub, ast.Assign):
                    pairs = [(t, sub.value, None) for t in sub.targets]
                elif isinstance(sub, ast.AnnAssign):
                    pairs = [(sub.target, sub.value, sub.annotation)]
                else:
                    continue
                for target, value, annotation in pairs:
                    if (
                        isinstance(target, ast.Attribute)
                        and target.attr == name
                        and isinstance(target.value, ast.Name)
                        and target.value.id == self_name
                    ):
                        where = f"assigned in {_qualname(klass)}.{item.name} ({inspect.getsourcefile(klass)}:{sub.lineno})"
                        if annotation is not None:
                            annotated.append((where, _eval_type_expr(annotation, klass.__module__, item)))
                        elif value is not None and not (isinstance(value, ast.Constant) and value.value is None):
                            assigned.append((where, _value_types(value, klass.__module__, item)))
                        else:
                            assigned.append((where, frozenset()))
    return annotated, assigned


# ---------------------------------------------------------------------------
# Following a receiver path
# ---------------------------------------------------------------------------
def _from_object(value):
    if isinstance(value, types.ModuleType):
        return Module(value)
    if isinstance(value, type):
        return Class(value)
    if inspect.isroutine(value):
        return Function(value, drop_first=False)
    if value is None:
        return Unknown("value is None and has no annotation")
    return Instance(type(value))


def _import(dotted: str) -> types.ModuleType:
    """Import ``dotted``; Missing when it (or a package on its path) does not exist."""
    try:
        return importlib.import_module(dotted)
    except ModuleNotFoundError as exc:
        if exc.name and (dotted == exc.name or dotted.startswith(exc.name + ".")):
            raise Missing(f"module {dotted} (no module named {exc.name!r})") from None
        raise


def lookup(state, name: str):
    """(new state, how it was found); raises Missing when ``name`` is not there."""
    if isinstance(state, OneOf):
        found = []
        for member in sorted(state.members, key=_describe):
            try:
                found.append(lookup(member, name))
            except Missing as exc:
                raise Missing(
                    f"{exc.owner}, one member of the union {_describe(state)} (a name must exist on every member;"
                    " where only one member can reach this code, narrow the value with an annotated local,"
                    " e.g. `s: V3Scheduler = col.sched`)"
                ) from None
        return _join([s for s, _ in found]), "; ".join(dict.fromkeys(how for _, how in found))

    if isinstance(state, Root):
        try:
            return Module(importlib.import_module(name)), "top-level package"
        except ModuleNotFoundError as exc:
            if exc.name == name:
                raise Missing("the top level (no such package)") from None
            raise

    if isinstance(state, Module):
        module = state.obj
        if hasattr(module, name):
            value = getattr(module, name)
            annotations = _raw_annotations(module)
            if name in annotations:
                classes = _annotation_types(annotations[name], module.__name__)
                if classes:
                    return _instances(classes), f"module attribute of {module.__name__} (annotated)"
            if value is None:
                return Unknown(f"{module.__name__}.{name} is None and not annotated"), f"module attribute of {module.__name__}"
            return _from_object(value), f"module attribute of {module.__name__}"
        try:
            return Module(importlib.import_module(f"{module.__name__}.{name}")), f"submodule of {module.__name__}"
        except ModuleNotFoundError as exc:
            if exc.name != f"{module.__name__}.{name}":
                raise
        raise Missing(f"module {module.__name__}")

    if isinstance(state, (Class, Instance)):
        cls = state.cls
        try:
            raw = inspect.getattr_static(cls, name)
        except AttributeError:
            raw = _NOT_FOUND
        if raw is not _NOT_FOUND:
            owner = next((k for k in inspect.getmro(cls) if name in vars(k)), cls)
            how = f"class attribute of {_qualname(owner)} (getattr_static)"
            if isinstance(raw, staticmethod):
                return Function(raw.__func__, drop_first=False), how
            if isinstance(raw, classmethod):
                return Function(raw.__func__, drop_first=True), how
            if isinstance(raw, (property, functools.cached_property)):
                getter = raw.fget if isinstance(raw, property) else raw.func
                hint = _raw_annotations(getter).get("return")
                classes = _annotation_types(hint, getter.__module__) if hint is not None else None
                return (_instances(classes) or Unknown("property without a return annotation")), how
            if inspect.isroutine(raw):
                return Function(raw, drop_first=isinstance(state, Instance)), how
            annotations = _raw_annotations(owner)
            if name in annotations:
                annotated = _annotation_types(annotations[name], owner.__module__)
                if annotated:
                    return _instances(annotated), how
            return _from_object(raw), how
        if isinstance(state, Instance):
            annotated, assigned = _instance_declarations(cls, name)
            declarations = annotated or assigned
            if declarations:
                how = declarations[0][0]
                if any(t is None for _, t in declarations):
                    return Unknown(f"{_qualname(cls)}.{name}: type not inferable"), how
                classes = frozenset().union(*(t for _, t in declarations))
                return (_instances(classes) or Unknown(f"{_qualname(cls)}.{name}: only ever None")), how
        else:
            if name in _raw_annotations(cls):
                return Unknown("class-level annotation only"), f"annotated on {_qualname(cls)}"
        raise Missing(_qualname(cls))

    raise LookupError(_describe(state))


def call(state):
    if isinstance(state, OneOf):
        return _join([call(m) for m in state.members])
    if isinstance(state, Class):
        return Instance(state.cls)
    if isinstance(state, Function):
        hint = _raw_annotations(state.fn).get("return")
        classes = _annotation_types(hint, getattr(state.fn, "__module__", "builtins")) if hint is not None else None
        return _instances(classes) or Unknown("call result has no resolvable return annotation")
    return Unknown(f"call of {_describe(state)}")


def _type_of(state):
    if isinstance(state, OneOf):
        return _join([_type_of(m) for m in state.members])
    if isinstance(state, Instance):
        return Class(state.cls)
    if isinstance(state, Class):
        return Class(type(state.cls))
    return Unknown(f"type() of {_describe(state)}")


def follow(steps: list) -> object:
    """The state a receiver path leads to; raises Missing when a module on it does not exist."""
    state = None
    for step in steps:
        op = step[0]
        if isinstance(state, Unknown):
            return state
        if op == "import":
            state = Module(_import(step[1]))
        elif op == "root":
            state = Root()
        elif op == "attr":
            try:
                state, _ = lookup(state, step[1])
            except Missing as exc:
                return Unknown(f"{step[1]!r} not found on {exc.owner}")
            except LookupError as exc:
                return Unknown(f"cannot look up {step[1]!r} on {exc}")
        elif op == "call":
            state = call(state)
        elif op == "type":
            state = _type_of(state)
        elif op == "instance":
            if isinstance(state, Class):
                state = Instance(state.cls)
            else:
                state = Unknown(f"annotation is not a class: {_describe(state)}")
        else:
            return Unknown(f"unknown step {op!r}")
    return state


# ---------------------------------------------------------------------------
# Call compatibility
# ---------------------------------------------------------------------------
def check_call(target, shape: dict) -> tuple[str, str]:
    """('ok' | 'mismatch' | 'unchecked', detail)."""
    if isinstance(target, OneOf):
        checks = [check_call(m, shape) for m in sorted(target.members, key=_describe)]
        statuses = {s for s, _ in checks}
        status = "mismatch" if "mismatch" in statuses else "unchecked" if "unchecked" in statuses else "ok"
        return status, " | ".join(d for _, d in checks)
    if not isinstance(target, Function):
        return "unchecked", f"not a function ({_describe(target)})"
    fn = target.fn
    if not (inspect.isfunction(fn) or inspect.ismethod(fn)):
        return "unchecked", "opaque callable (no Python signature)"
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError) as exc:
        return "unchecked", f"no signature: {exc}"
    params = list(signature.parameters.values())
    if target.drop_first and params:
        params = params[1:]
    signature = signature.replace(parameters=params)
    kinds = {p.name: p.kind for p in params}
    has_var_kw = any(p.kind is p.VAR_KEYWORD for p in params)
    has_var_pos = any(p.kind is p.VAR_POSITIONAL for p in params)
    problems = []
    for keyword in shape["keywords"]:
        kind = kinds.get(keyword)
        if kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY):
            continue
        if not has_var_kw:
            problems.append(f"no keyword parameter {keyword!r}")
    if not shape["star_args"] and not shape["star_kwargs"]:
        try:
            signature.bind(*([object()] * shape["positional"]), **{k: object() for k in shape["keywords"]})
        except TypeError as exc:
            problems.append(str(exc))
    elif not shape["star_args"] and not has_var_pos:
        positional = [p for p in params if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
        if shape["positional"] > len(positional):
            problems.append(f"{shape['positional']} positional arguments, at most {len(positional)} accepted")
    where = f"{fn.__module__}.{fn.__qualname__}{signature}"
    return ("mismatch", f"{'; '.join(dict.fromkeys(problems))} -- installed: {where}") if problems else ("ok", where)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def check_use(use: dict) -> dict:
    result = {"where": use["where"], "expr": use["expr"], "name": use["name"]}
    override = use.get("kind") == "override"
    try:
        receiver = follow(use["receiver"])
    except Missing as exc:
        return {**result, "status": "missing", "detail": f"{exc.owner} does not exist"}
    if isinstance(receiver, Unknown):
        return {**result, "status": "unresolved", "detail": receiver.reason}
    result["owner"] = _describe(receiver)
    anki = _is_anki(receiver)
    if override and not anki:
        return {**result, "status": "not_anki", "detail": f"base resolves to {_describe(receiver)}"}
    try:
        target, how = lookup(receiver, use["name"])
    except Missing as exc:
        detail = f"{use['name']!r} not found on {exc.owner}"
        if override:
            detail += (
                " -- the add-on subclass defines it: if it overrides an Anki member, that member was renamed or"
                " removed and the override no longer runs; if it is the add-on's own, rename it without the leading"
                " underscore, or to a `__double` name (mangled per class, so Anki cannot collide with it)"
            )
        return {**result, "status": "missing", "detail": detail}
    except LookupError as exc:
        return {**result, "status": "unresolved", "detail": f"cannot look up {use['name']!r} on {exc}"}
    if not anki:
        return {**result, "status": "not_anki", "detail": f"resolves to {_describe(receiver)}; {how}"}
    result.update(status="ok", detail=how)
    if use.get("call"):
        call_status, call_detail = check_call(target, use["call"])
        result.update(call_status=call_status, call_detail=call_detail)
    return result


def check_use_safely(use: dict) -> dict:
    try:
        return check_use(use)
    except Exception as exc:  # noqa: BLE001 -- one use must never hide the others
        return {
            "where": use["where"], "expr": use["expr"], "name": use["name"],
            "status": "error", "detail": f"{type(exc).__name__}: {exc}",
        }


def _version(dist: str) -> str:
    try:
        return importlib.metadata.version(dist)
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True, help="file the JSON report is written to")
    parser.add_argument("--path", action="append", default=[], help="prepend to sys.path (checker self-tests)")
    args = parser.parse_args()
    sys.path[:0] = args.path
    uses = json.load(sys.stdin)
    import aqt  # noqa: F401 -- fail here, with the import error, if Anki cannot load

    out = {
        "anki": f"aqt {_version('aqt')}, anki {_version('anki')}, Python {sys.version.split()[0]}",
        "results": [check_use_safely(use) for use in uses],
    }
    Path(args.out).write_text(json.dumps(out), encoding="utf-8")


if __name__ == "__main__":
    main()
