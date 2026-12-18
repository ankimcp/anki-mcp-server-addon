"""The private Anki API canary's own machinery, against a fake add-on and a fake Anki.

``test_private_anki_api.py`` can only go red when Anki changes, so this file
proves it would: a small add-on package exercises every way the scanner
classifies a receiver (and every way it refuses to guess), and a small
``anki``/``aqt`` tree, shaped like the real one (``aqt.mw`` annotated under
TYPE_CHECKING, the reviewer created in a method, the backend assigned in
``__init__``, ``Collection.sched`` a union), is what the probe checks it
against. Needs no Anki, so it runs in the plain unit-test job too.
"""
from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from .private_anki_api_scan import DECLARE_ADVICE, describe_receiver, find_problems, run_probe, scan_addon

FAKE_ANKI = {
    "aqt/__init__.py": """
        from __future__ import annotations
        from typing import TYPE_CHECKING
        if TYPE_CHECKING:
            from aqt.main import AnkiQt

        print("aqt prints this on import; the probe's report must survive it")

        mw: AnkiQt = None  # set on init


        class DialogManager:
            _dialogs: dict = {}

            def _private_open(self, name: str, *, focus: bool = True) -> None:
                pass


        dialogs = DialogManager()
    """,
    "aqt/main.py": """
        from __future__ import annotations
        from anki.collection import Collection
        from aqt.webview import MainWebView


        class AnkiQt:
            col: Collection
            web: MainWebView

            def setupReviewer(self) -> None:
                from aqt.reviewer import Reviewer
                self.reviewer = Reviewer(self)
    """,
    "aqt/webview.py": """
        class MainWebView:
            def _private_web(self) -> None:
                pass
    """,
    "aqt/reviewer.py": """
        from __future__ import annotations
        from typing import TYPE_CHECKING
        if TYPE_CHECKING:
            from aqt.main import AnkiQt


        class Base:
            def _inherited(self) -> None:
                pass


        class Reviewer(Base):
            def __init__(self, mw: AnkiQt) -> None:
                self.web = mw.web
                self._answeredIds: list[int] = []
                self._v3 = None

            def _answerCard(self, ease: int) -> None:
                pass

            @property
            def _typed_prop(self) -> Base:
                return Base()

            @property
            def _untyped_prop(self):
                return Base()

            @staticmethod
            def _static(x: int) -> None:
                pass

            @classmethod
            def _cls(cls, x: int) -> None:
                pass
    """,
    # Functions the probe follows through ``call`` steps: Optional/Union return annotations.
    "aqt/factories.py": """
        from __future__ import annotations
        import typing
        from typing import Optional, Union
        from anki.scheduler import DummyScheduler, V3Scheduler
        from aqt.reviewer import Reviewer


        def current_reviewer() -> Optional[Reviewer]:
            return None


        def qualified_reviewer() -> typing.Optional[Reviewer]:
            return None


        def any_scheduler() -> Union[V3Scheduler, DummyScheduler]:
            return V3Scheduler()


        def untyped_factory():
            return Reviewer(None)
    """,
    # Not Anki's (as PyQt is not), but re-exported by aqt.qt like the real Qt classes.
    "fakeqt/__init__.py": """
        class QObject:
            pass
    """,
    "aqt/qt.py": """
        from fakeqt import QObject
    """,
    "aqt/private_helpers.py": """
        def _helper(x):
            return x
    """,
    "_aqt/__init__.py": "",
    "_aqt/forms.py": "",
    "anki/__init__.py": "",
    "anki/collection.py": """
        from __future__ import annotations
        from anki._backend import RustBackend
        from anki.scheduler import DummyScheduler, V3Scheduler


        class Collection:
            sched: V3Scheduler | DummyScheduler

            def __init__(self, backend: RustBackend | None = None) -> None:
                self._backend = backend or RustBackend()

            def _load_scheduler(self) -> None:
                pass
    """,
    "anki/scheduler.py": """
        class V3Scheduler:
            def _shared(self) -> None:
                pass

            def _only_v3(self) -> None:
                pass

            def _shared_sig(self, x: int) -> None:
                pass


        class DummyScheduler:
            def _shared(self) -> None:
                pass

            def _shared_sig(self) -> None:
                pass
    """,
    "anki/_backend.py": """
        class RustBackend:
            def grade_now(self, *, card_ids, rating):
                pass
    """,
}

FAKE_ADDON = {
    "__init__.py": "",
    "helpers.py": """
        from __future__ import annotations
        from typing import TYPE_CHECKING
        if TYPE_CHECKING:
            from anki.collection import Collection


        def _own_helper():
            return 1


        def get_col() -> Collection:
            from aqt import mw
            return mw.col


        def get_mw() -> "AnkiQt":
            from aqt import mw
            return mw


        def untyped_helper():
            from aqt import mw
            return mw.reviewer


        SHARED_REVIEWER = untyped_helper()


        if TYPE_CHECKING:
            from aqt.main import AnkiQt
    """,
    "tools.py": """
        import os
        from typing import Any

        from aqt import mw, dialogs
        from aqt.private_helpers import _helper
        from aqt.reviewer import Reviewer
        from . import helpers
        from .helpers import get_col, get_mw


        class Own:
            def __init__(self) -> None:
                self._state = 1

            def read(self) -> int:
                return self._state + helpers._own_helper() + self.__class__.__name__.__len__()


        class Window(Reviewer):
            def go(self) -> None:
                self._inherited()
                self._missing_inherited()


        def present(reviewer: Reviewer) -> None:
            mw.reviewer._answerCard(3)
            mw.reviewer._answerCard(3, 4)
            mw.reviewer._answerCard(rating=3)
            len(mw.reviewer._answeredIds)
            getattr(reviewer, "_v3", None)
            mw.reviewer._gone()
            dialogs._private_open("Browser", focus=False)
            dialogs._private_open("Browser", bogus=True)
            col = get_col()
            col._backend.grade_now(card_ids=[1], rating=3)
            col._backend.grade_now(card_ids=[1], stars=3)
            mw.col._load_scheduler()
            get_mw().col._load_scheduler()
            _helper(1)
            os._exit
            mystery._x
            make()._y
    """,
    # Untyped receivers, statically invisible access forms, subclass overrides.
    "access_forms.py": """
        import builtins
        import copy
        import importlib
        import operator
        from typing import Any

        from _aqt import forms
        from _aqt import gone_forms
        from aqt import mw
        from aqt.reviewer import Reviewer
        from .helpers import SHARED_REVIEWER, get_col, untyped_helper


        def untyped_param(parent):
            parent._gone_untyped


        def any_param(form: Any):
            form._gone_any


        def swapped():
            col, reviewer = mw.reviewer, mw.col
            reviewer._answerCard(3)


        def loop_target():
            for r in [mw.reviewer]:
                r._gone_loop


        def typed_elsewhere():
            untyped_helper()._gone_helper
            SHARED_REVIEWER._gone_shared
            held = untyped_helper()
            held._gone_held


        def invisible() -> None:
            builtins.getattr(mw.reviewer, "_gone_builtins")
            g = getattr
            g(mw.reviewer, "_gone_alias")
            vars(mw.reviewer)["_gone_vars"]
            mw.reviewer.__dict__["_gone_dict"]
            object.__getattribute__(mw.reviewer, "_gone_objga")
            mw.reviewer.__getattribute__("_gone_boundga")
            operator.attrgetter("_gone_attrgetter")
            operator.methodcaller("_gone_methodcaller")
            importlib.import_module("anki._gone_mod")
            __import__("aqt._gone_mod2")


        class MyReviewer(Reviewer):
            def _answerCard(self, ease: int) -> None:
                super()._answerCard(ease)
                super()._gone_super()

            def _renamedInAnki(self) -> None:
                self._own_state = 1

            def __own_mangled(self) -> None:
                self.__own_mangled_state = 1
                self.__own_mangled_state


        def typed_class() -> None:
            type(mw.reviewer)._answerCard
            copy.copy(mw.reviewer)._gone_copy


        def unions() -> None:
            col = get_col()
            col.sched._shared()
            col.sched._only_v3()
            mw.reviewer.web._private_web()
    """,
    # Attribute names that are not literals.
    "dynamic_names.py": """
        import asyncio
        from typing import Any, Protocol

        from aqt import mw

        _PLAIN_TAG = "ankimcp_tag"
        _PRIVATE_NAME = "_gone_const"


        def nonliteral(reviewer: Any, attr: str, handler):
            getattr(mw.reviewer, attr)
            getattr(reviewer, attr)
            getattr(handler, _PLAIN_TAG, False)
            getattr(mw.reviewer, _PRIVATE_NAME)


        class Swappable(Protocol):
            pass


        # Shaped like media_download._AttributeSwaps.
        class Swaps:
            def __init__(self) -> None:
                self._undo: list = []

            def set(self, obj: Swappable, name: str, value: Any) -> None:
                old = getattr(obj, name, None)
                setattr(obj, name, value)

                def restore() -> None:
                    delattr(obj, name)
                    setattr(obj, name, old)

                self._undo.append(restore)

            def undo(self) -> None:
                for restore in reversed(self._undo):
                    restore()
                self._undo.clear()


        class AnySwaps:
            def set(self, any_obj: Any, any_name: str, value: Any) -> None:
                setattr(any_obj, any_name, value)


        class TupleSwaps:
            def __init__(self) -> None:
                self._undo: list = []

            def set(self, obj: Swappable, name: str) -> None:
                self._undo.append((obj, name))

            def undo(self) -> None:
                for obj, name in self._undo:
                    hasattr(obj, name)


        def use_swaps(target: Any) -> None:
            Swaps().set(target, "plain_attr", 1)
            AnySwaps().set(target, "plain_attr", 1)
            TupleSwaps().set(target, "plain_attr")


        # Calls and references to other ``set`` methods, with private strings and on untyped receivers.
        def unrelated_set_calls(loop: asyncio.AbstractEventLoop, done, store, key) -> None:
            loop.call_soon_threadsafe(done.set)
            store.set(key, "_private_value")
            store.set("_private_key", 1)
            done.set()


        _OWN_FIELDS = ("port", "host")


        class OwnConfig:
            port = 1
            host = ""


        def own_fields(config: OwnConfig) -> None:
            for field_name in _OWN_FIELDS:
                getattr(config, field_name)
            for literal_name in ("plain_a", "plain_b"):
                getattr(mw.reviewer, literal_name)


        ALIASED = ["plain"]


        def poison_alias() -> None:
            alias = ALIASED
            alias.append("_gone_aliased")


        def read_aliased() -> None:
            for aliased_name in ALIASED:
                getattr(mw.reviewer, aliased_name)


        PASSED = ["plain"]


        def add_name(names: list) -> None:
            names.append("_gone_passed")


        def read_passed() -> None:
            add_name(PASSED)
            for passed_name in PASSED:
                getattr(mw.reviewer, passed_name)


        REBOUND_NAMES = ("plain",)


        def poison_global() -> None:
            global REBOUND_NAMES
            REBOUND_NAMES = REBOUND_NAMES + ("_gone_rebound",)


        def read_rebound() -> None:
            for rebound_name in REBOUND_NAMES:
                getattr(mw.reviewer, rebound_name)
    """,
    # Values handed back by stdlib modules that can hold any object.
    "library_values.py": """
        import importlib
        import queue
        import threading
        import types
        from concurrent.futures import Future

        from anki.collection import Collection
        from aqt import mw

        _LOCAL = threading.local()


        def on_done(fut: Future) -> None:
            col = fut.result()
            col._gone_future


        def from_queue(q: queue.Queue) -> None:
            queue.Queue().get()._gone_queue
            q.get()._gone_queue_param


        def from_local() -> None:
            _LOCAL.col._gone_local
            threading.local().col._gone_local_direct


        def from_namespace() -> None:
            types.SimpleNamespace(col=mw.col).col._gone_namespace


        def from_import_module() -> None:
            importlib.import_module("aqt.reviewer").Reviewer._gone_import_module


        def declared(fut: Future, q: queue.Queue) -> None:
            col: Collection = fut.result()
            col._gone_declared_future
            queued: Collection = q.get()
            queued._gone_declared_queue
    """,
    "broken_import.py": """
        from anki._backend_gone import RustBackend
    """,
    # How a receiver gets its type: properties, rebinding, declarations, unions, class hierarchies.
    "receiver_types.py": """
        from __future__ import annotations

        import sys
        import typing
        from functools import cached_property
        from typing import Any, Optional, Union, cast

        import aqt
        from aqt import mw
        from aqt.factories import any_scheduler, current_reviewer, qualified_reviewer, untyped_factory
        from aqt.qt import QObject
        from aqt.reviewer import Reviewer
        from .helpers import get_col


        class Own:
            pass


        class Holder:
            @property
            def untyped(self):
                return mw.reviewer

            @property
            def typed(self) -> Reviewer:
                return mw.reviewer

            @cached_property
            def cached(self) -> Reviewer:
                return mw.reviewer

            @property
            def settable(self) -> Reviewer:
                return mw.reviewer

            @settable.setter
            def settable(self, value: Reviewer) -> None:
                pass

            def use(self) -> None:
                self.untyped._gone_prop_untyped
                self.typed._gone_prop_typed
                self.cached._gone_prop_cached
                self.settable._answerCard(3)


        REBOUND = Own()
        SAME = mw.reviewer


        def rebind() -> None:
            global REBOUND, SAME
            REBOUND = mw.reviewer
            SAME = mw.reviewer


        def use_rebound() -> None:
            REBOUND._gone_global
            SAME._answerCard(3)


        def use_nonlocal() -> None:
            r = Own()

            def inner() -> None:
                nonlocal r
                r = mw.reviewer

            inner()
            r._gone_nonlocal


        def forms() -> None:
            mw.reviewer.__setattr__("_gone_setattr", 1)
            object.__setattr__(mw.reviewer, "_gone_objsetattr", 1)
            mw.reviewer.__delattr__("_gone_delattr")
            object.__delattr__(mw.reviewer, "_gone_objdelattr")
            sys.modules["anki._gone_sysmod"]
            match mw.reviewer:
                case Reviewer(_gone_match=v):
                    pass
                case Reviewer(_answerCard=f):
                    pass


        class Multi(QObject, Reviewer):
            def _gone_multi(self) -> None:
                pass

            def go(self) -> None:
                self._answerCard(3)


        class Mixin:
            def hook(self) -> None:
                self._gone_mixin()
                self._answerCard(3)

            def _gone_mixin_override(self) -> None:
                pass


        class Mixed(Mixin, Reviewer):
            pass


        class AttrReviewer(Reviewer):
            _gone_class_attr = 1
            _gone_class_ann: int = 2
            _answeredIds: list = []

            def go(self) -> None:
                self.__class__._gone_self_class


        def declared(rs: list, pair: tuple, x: Any) -> None:
            r: Reviewer
            for r in rs:
                r._gone_declared_for
            s: Reviewer
            s, o = pair
            s._gone_declared_unpack
            t: Reviewer = x
            t._gone_declared_assign
            cast(Reviewer, x)._gone_declared_cast


        def optional_params(
            a: Optional[Reviewer], b: "typing.Optional[Reviewer]", c: Union[Reviewer, None], d: Union[Reviewer, Own]
        ) -> None:
            a._gone_optional
            b._gone_qualified_optional
            c._gone_union_none
            d._gone_union_mixed


        def branches(c: bool, own: Own) -> None:
            (mw.reviewer if c else mw.reviewer)._gone_ifexp
            (mw.reviewer or None)._gone_boolop
            (mw.reviewer if c else own)._gone_mixed


        def probe_paths(args: tuple, kw: dict) -> None:
            mw.reviewer.__class__._answerCard
            mw.reviewer.__class__._gone_dunder_class
            mw.reviewer._typed_prop._inherited()
            mw.reviewer._untyped_prop._anything
            mw.reviewer._static(1)
            mw.reviewer._static(1, 2)
            mw.reviewer._cls(1)
            mw.reviewer._cls(1, 2)
            get_col().sched._shared_sig(1)
            mw.reviewer._answerCard(*args)
            mw.reviewer._answerCard(1, 2, **kw)


        def probe_calls_and_types() -> None:
            Reviewer(mw)._answerCard(3)
            current_reviewer()._answerCard(3)
            current_reviewer()._gone_optional_call
            qualified_reviewer()._answerCard
            any_scheduler()._shared()
            any_scheduler()._only_v3()
            untyped_factory()._anything_call
            type(get_col().sched)._shared
            type(get_col().sched)._only_v3
            type(aqt)._gone_type_module
    """,
}


def _at(code: str, module: str = "tools.py") -> str:
    """``fakeaddon/<module>:<line>`` of the first line containing ``code``."""
    lines = textwrap.dedent(FAKE_ADDON[module]).splitlines()
    return f"fakeaddon/{module}:{next(i for i, line in enumerate(lines, 1) if code in line)}"


def _forms(code: str) -> str:
    return _at(code, "access_forms.py")


def _names(code: str) -> str:
    return _at(code, "dynamic_names.py")


def _lib(code: str) -> str:
    return _at(code, "library_values.py")


def _types(code: str) -> str:
    return _at(code, "receiver_types.py")


def _write_tree(root: Path, files: dict[str, str]) -> None:
    for rel, source in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source), encoding="utf-8")


@pytest.fixture(scope="module")
def fake(tmp_path_factory):
    root = tmp_path_factory.mktemp("private_api")
    _write_tree(root / "anki_site", FAKE_ANKI)
    _write_tree(root / "fakeaddon", FAKE_ADDON)
    scan = scan_addon(root / "fakeaddon", package="fakeaddon", display_root=root)
    report = run_probe(scan.uses, extra_paths=[root / "anki_site"])
    return scan, report


def _by_expr(report: dict) -> dict[str, dict]:
    return {r["expr"]: r for r in report["results"]}


def _problems_at(scan, report, where: str) -> list[str]:
    return [p for p in find_problems(scan, report) if p.startswith(f"{where}: ")]


def _one_problem(scan, report, where: str) -> str:
    problems = _problems_at(scan, report, where)
    assert len(problems) == 1, problems
    return problems[0]


def test_scanner_finds_private_anki_uses_and_skips_the_addons_own(fake):
    scan, _ = fake
    found = {(u.expr, describe_receiver(u.receiver)) for u in scan.uses}
    assert ("mw.reviewer._answerCard", "aqt.mw.reviewer") in found
    assert ("dialogs._private_open", "aqt.dialogs") in found
    # A parameter annotated with an Anki class.
    assert ("getattr(reviewer, '_v3', None)", "<aqt.reviewer.Reviewer instance>") in found
    # The add-on's own functions, followed through their return annotations.
    assert ("col._backend", "<anki.collection.Collection instance>") in found
    assert ("get_mw().col._load_scheduler", "<aqt.main.AnkiQt instance>.col") in found
    # Reached through a private object, so private API too.
    assert ("col._backend.grade_now", "<anki.collection.Collection instance>._backend") in found
    # Not defined by the add-on class, so inherited from its Anki base.
    assert ("self._inherited", "<aqt.reviewer.Reviewer instance>") in found
    assert ("from aqt.private_helpers import _helper", "aqt.private_helpers") in found
    exprs = {u.expr for u in scan.uses if u.file.endswith("tools.py")}
    assert not any("_state" in e or "_own_helper" in e or "__" in e for e in exprs)
    assert {u.expr for u in scan.foreign} == {"os._exit"}


def test_scanner_reports_receivers_it_cannot_resolve(fake):
    scan, _ = fake
    assert [(u.where, u.expr) for u in scan.unresolved if "tools.py" in u.file] == [
        (_at("mystery._x"), "mystery._x"),
        (_at("make()._y"), "make()._y"),
    ]


def test_probe_confirms_existing_private_api(fake):
    _, report = fake
    results = _by_expr(report)
    for expr in (
        "mw.reviewer._answerCard",
        "mw.reviewer._answeredIds",
        "getattr(reviewer, '_v3', None)",
        "col._backend",
        "col._backend.grade_now",
        "mw.col._load_scheduler",
        "get_mw().col._load_scheduler",
        "self._inherited",
    ):
        assert results[expr]["status"] == "ok", results[expr]
    assert results["from aqt.private_helpers import _helper"]["status"] == "ok"


def test_probe_reports_missing_private_api(fake):
    scan, report = fake
    problems = find_problems(scan, report)
    assert f"{_at('_gone()')}: `mw.reviewer._gone` -- MISSING: '_gone' not found on aqt.reviewer.Reviewer" in problems
    assert (
        f"{_at('_missing_inherited()')}: `self._missing_inherited` -- MISSING: "
        "'_missing_inherited' not found on aqt.reviewer.Reviewer"
    ) in problems


def test_probe_checks_call_signatures(fake):
    scan, report = fake
    problems = "\n".join(find_problems(scan, report))
    assert f"{_at('_answerCard(3, 4)')}: `mw.reviewer._answerCard(...)` -- CALL INCOMPATIBLE: too many positional" in problems
    assert f"{_at('_answerCard(rating=3)')}: `mw.reviewer._answerCard(...)` -- CALL INCOMPATIBLE: no keyword parameter 'rating'" in problems
    assert f"{_at('bogus=True')}: `dialogs._private_open(...)` -- CALL INCOMPATIBLE: no keyword parameter 'bogus'" in problems
    assert f"{_at('stars=3')}: `col._backend.grade_now(...)` -- CALL INCOMPATIBLE: no keyword parameter 'stars'" in problems
    ok_calls = {r["where"] for r in report["results"] if r.get("call_status") == "ok"}
    assert ok_calls >= {_at("_answerCard(3)"), _at("focus=False"), _at("card_ids=[1], rating=3"), _at("mw.col._load_scheduler()")}


def test_probe_reports_unresolvable_names(fake):
    scan, report = fake
    assert _problems_at(scan, report, _at("mystery._x")) == [
        f"{_at('mystery._x')}: `mystery._x` -- receiver not resolvable (cannot tell what `mystery` is); "
        + DECLARE_ADVICE
    ]
    assert len(_problems_at(scan, report, _at("make()._y"))) == 1


def test_every_use_gets_exactly_one_result(fake):
    scan, report = fake
    assert scan.uses
    assert [(r["where"], r["expr"], r["name"]) for r in report["results"]] == [(u.where, u.expr, u.name) for u in scan.uses]


def test_report_survives_anki_printing_to_stdout(fake):
    # The fake aqt prints on import, like a noisy Anki build or add-on hook would.
    assert "print(" in FAKE_ANKI["aqt/__init__.py"]
    _, report = fake
    assert report["results"]


# -- untyped receivers ---------------------------------------------------------
def test_no_guessing_by_name(fake):
    """An unannotated, Any, unpacked or loop-bound receiver is unresolved, never matched to aqt.mw by its name."""
    scan, report = fake
    for code, expr in (
        ("parent._gone_untyped", "parent._gone_untyped"),
        ("form._gone_any", "form._gone_any"),
        ("reviewer._answerCard(3)", "reviewer._answerCard"),
        ("r._gone_loop", "r._gone_loop"),
    ):
        assert [p for p in _problems_at(scan, report, _forms(code))] == [
            f"{_forms(code)}: `{expr}` -- receiver not resolvable (cannot tell what `{expr.split('.')[0]}` is); "
            + DECLARE_ADVICE
        ]


def test_unresolved_names_the_place_elsewhere_that_lacks_a_type(fake):
    scan, report = fake
    helper_def = _at("def untyped_helper", "helpers.py")
    assert (
        f"cannot tell what `untyped_helper()` is; `untyped_helper` ({helper_def}) has no return annotation"
        in _one_problem(scan, report, _forms("_gone_helper"))
    )
    # Through a local assignment.
    assert f"`untyped_helper` ({helper_def}) has no return annotation" in _one_problem(scan, report, _forms("_gone_held"))
    # A name imported from another add-on module.
    assert (
        f"`SHARED_REVIEWER` gets its value at {_at('SHARED_REVIEWER =', 'helpers.py')}"
        in _one_problem(scan, report, _forms("_gone_shared"))
    )
    # A property of an add-on class.
    assert (
        f"cannot tell what `self.untyped` is; `untyped` gets its value at {_types('def untyped')}"
        in _one_problem(scan, report, _types("_gone_prop_untyped"))
    )


# -- values handed back by libraries -------------------------------------------
def test_values_from_generic_stdlib_modules_are_unresolved(fake):
    """A Future's result, a queue item, a thread-local or namespace attribute, an imported module: any object."""
    scan, report = fake
    for name, receiver in (
        ("_gone_future", "col"),
        ("_gone_queue", "queue.Queue().get()"),
        ("_gone_queue_param", "q.get()"),
        ("_gone_local", "_LOCAL.col"),
        ("_gone_local_direct", "threading.local().col"),
        ("_gone_namespace", "types.SimpleNamespace(col=mw.col).col"),
        ("_gone_import_module", "importlib.import_module('aqt.reviewer').Reviewer"),
    ):
        problem = _one_problem(scan, report, _lib(name))
        assert f"receiver not resolvable (cannot tell what `{receiver}` is" in problem, problem
    assert not any("library_values" in u.file for u in scan.foreign)


def test_values_from_libraries_resolve_once_declared(fake):
    scan, report = fake
    for name in ("_gone_declared_future", "_gone_declared_queue"):
        assert f"MISSING: '{name}' not found on anki.collection.Collection" in _one_problem(scan, report, _lib(name))


# -- attribute names that are not literals --------------------------------------
def test_nonliteral_attribute_names(fake):
    scan, report = fake
    for code in ("getattr(mw.reviewer, attr)", "getattr(reviewer, attr)", "setattr(any_obj, any_name, value)"):
        problem = _one_problem(scan, report, _names(code))
        assert "cannot be traced to literals" in problem and "may be an Anki object" in problem, problem
    # A constant that is not private: nothing to check, whatever the receiver.
    assert _problems_at(scan, report, _names("_PLAIN_TAG, False")) == []
    # A constant that is private: checked like a literal.
    assert _problems_at(scan, report, _names("mw.reviewer, _PRIVATE_NAME")) == [
        f"{_names('mw.reviewer, _PRIVATE_NAME')}: `getattr(mw.reviewer, _PRIVATE_NAME)` -- MISSING: "
        "'_gone_const' not found on aqt.reviewer.Reviewer"
    ]
    # A loop over a literal tuple is traced; one over a constant holding a tuple is not,
    # which is quiet only because the receiver is the add-on's own class.
    assert _problems_at(scan, report, _names("getattr(mw.reviewer, literal_name)")) == []
    assert _problems_at(scan, report, _names("getattr(config, field_name)")) == []


def test_dynamic_names_on_a_declared_non_anki_receiver_are_not_checked(fake):
    """The media_download._AttributeSwaps shape: ``obj`` is an add-on Protocol, so names set on it are trusted."""
    scan, report = fake
    for code in (
        "getattr(obj, name, None)", "setattr(obj, name, value)", "delattr(obj, name)", "setattr(obj, name, old)",
    ):
        assert _problems_at(scan, report, _names(code)) == []


def test_unrelated_set_methods_do_not_affect_other_code(fake):
    """``done.set`` / ``store.set(...)`` on untyped receivers, with private strings, say nothing about ``Swaps.set``."""
    scan, report = fake
    first = _names("def unrelated_set_calls")
    lines = range(int(first.rsplit(":", 1)[1]), int(_names("done.set()").rsplit(":", 1)[1]) + 1)
    assert not any(_problems_at(scan, report, f"fakeaddon/dynamic_names.py:{line}") for line in lines)
    assert _problems_at(scan, report, _names("getattr(obj, name, None)")) == []


def test_names_read_out_of_containers_are_not_traced(fake):
    """A name read back out of a list or tuple is unresolved when the receiver may be Anki's.

    Each mutation below (through an alias, by a function the list is passed to, by a
    ``global`` rebinding) would slip a private name past a check that traced the
    container's literal contents.
    """
    scan, report = fake
    for code, name in (
        ("getattr(mw.reviewer, aliased_name)", "aliased_name"),
        ("getattr(mw.reviewer, passed_name)", "passed_name"),
        ("getattr(mw.reviewer, rebound_name)", "rebound_name"),
    ):
        problem = _one_problem(scan, report, _names(code))
        assert f"attribute name `{name}` cannot be traced to literals" in problem, problem
        assert "may be an Anki object" in problem
    # A receiver read back out of a tuple has lost its declared type.
    assert "and `obj` may be an Anki object" in _one_problem(scan, report, _names("hasattr(obj, name)"))


# -- statically invisible forms, private modules, overrides ---------------------
def test_statically_invisible_forms_are_checked(fake):
    scan, report = fake
    for code, name in (
        ("builtins.getattr", "_gone_builtins"),
        ("g(mw.reviewer", "_gone_alias"),
        ("vars(mw.reviewer)", "_gone_vars"),
        ("__dict__[", "_gone_dict"),
        ("object.__getattribute__", "_gone_objga"),
        ("mw.reviewer.__getattribute__", "_gone_boundga"),
    ):
        problems = _problems_at(scan, report, _forms(code))
        assert len(problems) == 1 and f"MISSING: '{name}' not found on aqt.reviewer.Reviewer" in problems[0], problems
    for code in ("attrgetter", "methodcaller"):
        problems = _problems_at(scan, report, _forms(code))
        assert len(problems) == 1 and "object it is applied to is not visible" in problems[0], problems
    assert any("MISSING: '_gone_mod' not found on module anki" in p for p in _problems_at(scan, report, _forms("import_module(")))
    assert any("MISSING: '_gone_mod2' not found on module aqt" in p for p in _problems_at(scan, report, _forms("__import__(")))


def test_missing_private_module_is_reported_per_use(fake):
    scan, report = fake
    where = _at("_backend_gone", "broken_import.py")
    assert sorted(_problems_at(scan, report, where)) == sorted([
        f"{where}: `from anki._backend_gone import RustBackend` -- MISSING: '_backend_gone' not found on module anki",
        f"{where}: `from anki._backend_gone import RustBackend` -- MISSING: "
        "module anki._backend_gone (no module named 'anki._backend_gone') does not exist",
    ])


def test_private_aqt_package(fake):
    scan, report = fake
    assert _problems_at(scan, report, _forms("import forms")) == []
    assert _problems_at(scan, report, _forms("import gone_forms")) == [
        f"{_forms('import gone_forms')}: `from _aqt import gone_forms` -- MISSING: 'gone_forms' not found on module _aqt"
    ]


def test_subclass_overrides_are_checked_on_the_anki_base(fake):
    scan, report = fake
    results = {r["expr"]: r for r in report["results"]}
    assert results["class MyReviewer: _answerCard"]["status"] == "ok"
    for code, name in (("def _renamedInAnki", "_renamedInAnki"), ("self._own_state", "_own_state")):
        problem = _one_problem(scan, report, _forms(code))
        assert f"`class MyReviewer: {name}` -- MISSING: '{name}' not found on aqt.reviewer.Reviewer" in problem
        assert "the override no longer runs" in problem
        assert "rename it without the leading underscore, or to a `__double` name" in problem
    # A ``__double`` (mangled) name is the subclass's own: never checked against Anki.
    assert not any("__own_mangled" in u.expr for u in scan.uses)
    for code in ("def __own_mangled", "self.__own_mangled_state = 1"):
        assert _problems_at(scan, report, _forms(code)) == []
    assert _problems_at(scan, report, _forms("super()._answerCard(ease)")) == []
    assert _problems_at(scan, report, _forms("super()._gone_super()")) == [
        f"{_forms('super()._gone_super()')}: `super()._gone_super` -- MISSING: '_gone_super' not found on aqt.reviewer.Reviewer"
    ]


def test_type_and_untyped_helpers(fake):
    scan, report = fake
    assert _problems_at(scan, report, _forms("type(mw.reviewer)._answerCard")) == []
    assert _by_expr(report)["type(mw.reviewer)._answerCard"]["status"] == "ok"
    problems = _problems_at(scan, report, _forms("copy.copy(mw.reviewer)"))
    assert len(problems) == 1 and "receiver not resolvable" in problems[0]


def test_union_members_are_all_checked(fake):
    scan, report = fake
    assert _problems_at(scan, report, _forms("col.sched._shared()")) == []
    assert _by_expr(report)["col.sched._shared"]["call_status"] == "ok"
    # The message names the member that lacks it and how to narrow the value.
    assert _problems_at(scan, report, _forms("col.sched._only_v3()")) == [
        f"{_forms('col.sched._only_v3()')}: `col.sched._only_v3` -- MISSING: '_only_v3' not found on "
        "anki.scheduler.DummyScheduler, one member of the union anki.scheduler.DummyScheduler instance | "
        "anki.scheduler.V3Scheduler instance (a name must exist on every member; where only one member can reach "
        "this code, narrow the value with an annotated local, e.g. `s: V3Scheduler = col.sched`)"
    ]
    # ``self.web = mw.web`` with ``mw: AnkiQt``: the type comes from the typed parameter.
    assert _problems_at(scan, report, _forms("mw.reviewer.web._private_web()")) == []
    assert _by_expr(report)["mw.reviewer.web._private_web"]["status"] == "ok"


# -- how receivers get their types -----------------------------------------------
def test_properties_are_typed_by_their_getter(fake):
    scan, report = fake
    assert "cannot tell what `self.untyped` is" in _one_problem(scan, report, _types("_gone_prop_untyped"))
    for name in ("_gone_prop_typed", "_gone_prop_cached"):
        assert f"MISSING: '{name}' not found on aqt.reviewer.Reviewer" in _one_problem(scan, report, _types(name))
    # A property with a setter: the setter does not hide the getter's type.
    assert _by_expr(report)["self.settable._answerCard"]["status"] == "ok"


def test_rebinding_through_global_and_nonlocal(fake):
    scan, report = fake
    for name in ("_gone_global", "_gone_nonlocal"):
        assert "receiver not resolvable" in _one_problem(scan, report, _types(name))
    # Rebound to the same Anki object: still resolved and checked.
    assert _by_expr(report)["SAME._answerCard"]["status"] == "ok"


def test_setattr_delattr_sys_modules_and_match_forms(fake):
    scan, report = fake
    for name in ("_gone_setattr", "_gone_objsetattr", "_gone_delattr", "_gone_objdelattr", "_gone_match"):
        assert f"MISSING: '{name}' not found on aqt.reviewer.Reviewer" in _one_problem(scan, report, _types(name))
    assert "MISSING: '_gone_sysmod' not found on module anki" in _one_problem(scan, report, _types("_gone_sysmod"))
    assert _by_expr(report)["Reviewer(_answerCard=f)"]["status"] == "ok"


def test_every_anki_base_and_mixin_is_checked(fake):
    scan, report = fake
    # An override is checked on every Anki base; the Qt one is not Anki's.
    multi = [r for r in report["results"] if r["expr"] == "class Multi: _gone_multi"]
    assert sorted(r["status"] for r in multi) == ["missing", "not_anki"]
    # Inherited with several external bases: which one provides it is not known; the class is named.
    assert (
        f"is of add-on class `Multi` ({_types('class Multi')}) with several external bases"
        in _one_problem(scan, report, _types("self._answerCard(3)"))
    )
    # A mixin's ``self._x`` and its private methods are checked on the Anki base of the class
    # mixing it in, which the use names.
    problem = _one_problem(scan, report, _types("self._gone_mixin()"))
    assert f"`self._gone_mixin (in Mixed at {_types('class Mixed')})`" in problem
    assert "MISSING: '_gone_mixin' not found on aqt.reviewer.Reviewer" in problem
    assert "the override no longer runs" in _one_problem(scan, report, _types("def _gone_mixin_override"))
    # ``self._answerCard(3)`` in Mixin.hook (the one in Multi.go is the unresolved one above).
    assert [
        r["status"] for r in report["results"]
        if r["expr"].startswith("self._answerCard (in Mixed") and "receiver_types.py" in r["where"]
    ] == ["ok"]


def test_class_level_overrides(fake):
    scan, report = fake
    for name in ("_gone_class_attr", "_gone_class_ann"):
        assert f"`class AttrReviewer: {name}` -- MISSING" in _one_problem(scan, report, _types(name))
    assert _by_expr(report)["class AttrReviewer: _answeredIds"]["status"] == "ok"


def test_documented_declarations_resolve_the_receiver(fake):
    """Each form the failure message advises: ``x: T`` before a loop or unpacking, ``x: T = ...``, ``cast``."""
    scan, report = fake
    for name in ("_gone_declared_for", "_gone_declared_unpack", "_gone_declared_assign", "_gone_declared_cast"):
        assert f"MISSING: '{name}' not found on aqt.reviewer.Reviewer" in _one_problem(scan, report, _types(name))
    for advice in ("`x: T`", "`x: T = ...`", "parameter or return annotation", "`cast(T, ...)`"):
        assert advice in DECLARE_ADVICE


def test_optional_and_union_annotations_in_the_addon(fake):
    scan, report = fake
    for name in ("_gone_optional", "_gone_qualified_optional", "_gone_union_none"):
        assert f"MISSING: '{name}' not found on aqt.reviewer.Reviewer" in _one_problem(scan, report, _types(name))
    # Two different classes: the scanner does not pick one.
    assert "cannot tell what `d` is" in _one_problem(scan, report, _types("_gone_union_mixed"))


def test_class_of_an_instance(fake):
    scan, report = fake
    assert _by_expr(report)["mw.reviewer.__class__._answerCard"]["status"] == "ok"
    for name in ("_gone_dunder_class", "_gone_self_class"):
        assert f"MISSING: '{name}' not found on aqt.reviewer.Reviewer" in _one_problem(scan, report, _types(name))


def test_conditional_receivers(fake):
    scan, report = fake
    for name in ("_gone_ifexp", "_gone_boolop"):
        assert f"MISSING: '{name}' not found on aqt.reviewer.Reviewer" in _one_problem(scan, report, _types(name))
    assert "receiver not resolvable" in _one_problem(scan, report, _types("_gone_mixed"))


def test_probe_descriptors_and_call_shapes(fake):
    scan, report = fake
    results = _by_expr(report)
    # A property is followed through its getter's return annotation; without one it is unresolved.
    assert results["mw.reviewer._typed_prop._inherited"]["status"] == "ok"
    assert "property without a return annotation" in _one_problem(scan, report, _types("_untyped_prop._anything"))
    # staticmethod / classmethod signatures (cls dropped).
    assert {r["call_status"] for r in report["results"] if r["where"] in (_types("_static(1)"), _types("_cls(1)"))} == {"ok"}
    assert "too many positional" in _one_problem(scan, report, _types("_static(1, 2)"))
    assert "too many positional" in _one_problem(scan, report, _types("_cls(1, 2)"))
    # A call on a union is checked on every member.
    assert "CALL INCOMPATIBLE" in _one_problem(scan, report, _types("_shared_sig(1)"))
    # ``*args`` cannot be counted; positional arguments next to ``**kw`` still can.
    assert _problems_at(scan, report, _types("_answerCard(*args)")) == []
    assert "2 positional arguments, at most 1 accepted" in _one_problem(scan, report, _types("_answerCard(1, 2, **kw)"))


def test_probe_follows_calls_and_type(fake):
    """``call`` steps: a class makes an instance, a function its Optional/Union return annotation; and ``type()``."""
    scan, report = fake
    results = _by_expr(report)
    for code, expr in (
        ("Reviewer(mw)._answerCard(3)", "Reviewer(mw)._answerCard"),
        ("current_reviewer()._answerCard(3)", "current_reviewer()._answerCard"),
        ("qualified_reviewer()._answerCard", "qualified_reviewer()._answerCard"),
        ("any_scheduler()._shared()", "any_scheduler()._shared"),
        ("type(get_col().sched)._shared", "type(get_col().sched)._shared"),
    ):
        assert _problems_at(scan, report, _types(code)) == [], code
        assert results[expr]["status"] == "ok", results[expr]
    assert results["Reviewer(mw)._answerCard"]["call_status"] == "ok"
    assert (
        "MISSING: '_gone_optional_call' not found on aqt.reviewer.Reviewer"
        in _one_problem(scan, report, _types("_gone_optional_call"))
    )
    for code in ("any_scheduler()._only_v3()", "type(get_col().sched)._only_v3"):
        assert "MISSING: '_only_v3' not found on anki.scheduler.DummyScheduler, one member of the union" in (
            _one_problem(scan, report, _types(code))
        )
    assert (
        "receiver not resolvable in Anki: call result has no resolvable return annotation"
        in _one_problem(scan, report, _types("_anything_call"))
    )
    assert "receiver not resolvable in Anki: type() of module aqt" in _one_problem(scan, report, _types("_gone_type_module"))


def test_exactly_the_deliberate_faults_are_reported(fake):
    scan, report = fake
    problems = find_problems(scan, report)
    expected_sites = [
        # tools.py
        _at("_answerCard(3, 4)"), _at("_answerCard(rating=3)"), _at("_gone()"), _at("bogus=True"),
        _at("stars=3"), _at("_missing_inherited()"), _at("mystery._x"), _at("make()._y"),
        # access_forms.py
        _forms("import gone_forms"), _forms("parent._gone_untyped"), _forms("form._gone_any"),
        _forms("reviewer._answerCard(3)"), _forms("r._gone_loop"), _forms("_gone_helper"), _forms("_gone_shared"),
        _forms("_gone_held"), _forms("builtins.getattr"), _forms("g(mw.reviewer"), _forms("vars(mw.reviewer)"),
        _forms("__dict__["), _forms("object.__getattribute__"), _forms("mw.reviewer.__getattribute__"),
        _forms("attrgetter"), _forms("methodcaller"), _forms("import_module("), _forms("__import__("),
        _forms("super()._gone_super()"), _forms("def _renamedInAnki"), _forms("self._own_state"),
        _forms("copy.copy(mw.reviewer)"), _forms("col.sched._only_v3()"),
        # dynamic_names.py
        _names("getattr(mw.reviewer, attr)"), _names("getattr(reviewer, attr)"), _names("mw.reviewer, _PRIVATE_NAME"),
        _names("setattr(any_obj, any_name, value)"), _names("hasattr(obj, name)"),
        _names("getattr(mw.reviewer, aliased_name)"), _names("getattr(mw.reviewer, passed_name)"),
        _names("getattr(mw.reviewer, rebound_name)"),
        # library_values.py
        _lib("_gone_future"), _lib("Queue().get()._gone_queue"),
        _lib("_gone_queue_param"), _lib("_LOCAL.col._gone_local"), _lib("_gone_local_direct"),
        _lib("_gone_namespace"), _lib("_gone_import_module"), _lib("_gone_declared_future"),
        _lib("_gone_declared_queue"),
        # broken_import.py (two uses on one line)
        _at("_backend_gone", "broken_import.py"), _at("_backend_gone", "broken_import.py"),
        # receiver_types.py
        _types("_gone_prop_untyped"), _types("_gone_prop_typed"), _types("_gone_prop_cached"), _types("_gone_global"),
        _types("_gone_nonlocal"), _types("_gone_setattr"), _types("_gone_objsetattr"), _types("_gone_delattr"),
        _types("_gone_objdelattr"), _types("_gone_sysmod"), _types("_gone_match"), _types("def _gone_multi"),
        _types("self._answerCard(3)"), _types("self._gone_mixin()"), _types("def _gone_mixin_override"),
        _types("_gone_class_attr"), _types("_gone_class_ann"), _types("_gone_self_class"), _types("_gone_declared_for"),
        _types("_gone_declared_unpack"), _types("_gone_declared_assign"), _types("_gone_declared_cast"),
        _types("a._gone_optional"), _types("_gone_qualified_optional"),
        _types("_gone_union_none"), _types("_gone_union_mixed"),
        _types("_gone_ifexp"), _types("_gone_boolop"), _types("_gone_mixed"), _types("_gone_dunder_class"),
        _types("_untyped_prop._anything"), _types("_static(1, 2)"), _types("_cls(1, 2)"), _types("_shared_sig(1)"),
        _types("_answerCard(1, 2, **kw)"), _types("_gone_optional_call"), _types("any_scheduler()._only_v3()"),
        _types("_anything_call"), _types("type(get_col().sched)._only_v3"), _types("_gone_type_module"),
    ]
    assert sorted(p.split(": ", 1)[0] for p in problems) == sorted(expected_sites), "\n".join(problems)
