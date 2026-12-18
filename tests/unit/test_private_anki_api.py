"""Every private Anki API the add-on uses must exist in the installed Anki.

Private Anki API (underscore names on Anki's objects, private ``anki``/``aqt``
modules) is used only with the maintainer's approval, and this canary checks
every use: ``private_anki_api_scan.py`` finds them in the add-on's source --
there is no list of approved names to keep in sync -- and
``private_anki_api_probe.py`` checks each one against the installed Anki,
including the signature of every call it can inspect.

Needs a real ``anki``/``aqt`` install. Without one the test is skipped; the
Anki version matrix and the daily Anki compatibility canary set
``ANKIMCP_TEST_REQUIRE_ANKI=1``, which turns a missing Anki into a failure so
the check can never silently skip there.
"""
from __future__ import annotations

import importlib.metadata
import os
from pathlib import Path

import pytest

from .private_anki_api_scan import describe_receiver, find_problems, run_probe, scan_addon

REQUIRE_ANKI = os.environ.get("ANKIMCP_TEST_REQUIRE_ANKI") == "1"

REPO_ROOT = Path(__file__).resolve().parents[2]
ADDON_ROOT = REPO_ROOT / "anki_mcp_server"


def _missing_anki_dists() -> list[str]:
    missing = []
    for dist in ("anki", "aqt"):
        try:
            importlib.metadata.version(dist)
        except importlib.metadata.PackageNotFoundError:
            missing.append(dist)
    return missing


@pytest.fixture(scope="module")
def installed_anki() -> None:
    # Distribution metadata, not ``import aqt``: the conftest has stubbed aqt in this process.
    missing = _missing_anki_dists()
    if not missing:
        return
    reason = f"Anki is not installed ({', '.join(missing)} missing); the private API canary needs a real Anki"
    if REQUIRE_ANKI:
        pytest.fail(f"{reason}, and ANKIMCP_TEST_REQUIRE_ANKI=1 requires it")
    pytest.skip(reason)


def test_every_private_anki_api_use_exists_in_installed_anki(installed_anki: None) -> None:
    scan = scan_addon(ADDON_ROOT, display_root=REPO_ROOT)
    report = run_probe(scan.uses)
    assert [(r["where"], r["expr"], r["name"]) for r in report["results"]] == [
        (u.where, u.expr, u.name) for u in scan.uses
    ], "the probe must return exactly one result per use, in order"

    print(f"Checked against {report['anki']}:")
    qt_overrides = 0
    for result, use in zip(report["results"], scan.uses):
        if use.kind == "override" and result["status"] == "not_anki":
            qt_overrides += 1  # a private name on an add-on subclass of a Qt class (aqt.qt)
            continue
        notes = [result.get("owner"), result["detail"]]
        if result.get("call_status"):
            notes.append(f"call {result['call_status']}: {result['call_detail']}")
        print(f"  {result['where']}: {result['expr']} -> {result['status']} ({'; '.join(n for n in notes if n)})")
    print(f"  ({qt_overrides} private names on add-on subclasses of non-Anki classes, not checked)")
    for use in scan.foreign:
        print(f"  not Anki: {use.where}: {use.expr} -> {describe_receiver(use.receiver)}")

    problems = find_problems(scan, report)
    assert not problems, (
        f"Private Anki API used by the add-on is not supported by {report['anki']}:\n  "
        + "\n  ".join(problems)
    )
    # Would pass vacuously if no use reached the probe as Anki's: the add-on does use private
    # Anki API, and the private names on its Qt subclasses do not count.
    assert any(u.kind == "use" and r["status"] == "ok" for u, r in zip(scan.uses, report["results"])), (
        f"no private Anki API use under {ADDON_ROOT} was found and confirmed by the probe"
    )
