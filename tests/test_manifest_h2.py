"""Manifest h2 requirement checks across supported Home Assistant versions."""

from __future__ import annotations

import json
from importlib import metadata
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.version import InvalidVersion, Version

from custom_components.blueprints_updater import ha_compat

_MANIFEST_PATH = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "blueprints_updater"
    / "manifest.json"
)
_H2_PACKAGE = "h2"
_SUPPORTED_OPERATORS = {">=", ">", "<=", "<", "==", "==="}


def _manifest_h2_specifier() -> SpecifierSet:
    """Return the h2 specifier declared by the integration manifest."""
    manifest = json.loads(_MANIFEST_PATH.read_text(encoding="utf-8"))
    requirements = [
        requirement
        for raw in manifest.get("requirements", [])
        if (requirement := Requirement(raw)).name == _H2_PACKAGE
    ]
    assert len(requirements) == 1, "Manifest must declare exactly one h2 requirement"
    return requirements[0].specifier


def _engine_h2_specifier() -> SpecifierSet:
    """Return the h2 specifier from the active HTTPX engine's HTTP/2 extra."""
    engine_name = ha_compat.httpx.__name__
    for raw in metadata.requires(engine_name) or []:
        requirement = Requirement(raw)
        if requirement.name != _H2_PACKAGE:
            continue
        if requirement.marker is not None and not requirement.marker.evaluate({"extra": "http2"}):
            continue
        return requirement.specifier
    raise AssertionError(f"{engine_name} does not declare an h2 requirement for its HTTP/2 extra")


def _lower_bound(specifier: SpecifierSet) -> tuple[Version, bool] | None:
    """Return the tightest lower bound of a specifier set."""
    bound: tuple[Version, bool] | None = None
    for item in specifier:
        if item.operator in (">=", ">"):
            candidate = (Version(item.version), item.operator == ">=")
        elif item.operator in ("==", "==="):
            candidate = (Version(item.version), True)
        else:
            continue
        if bound is None or _lower_is_tighter(candidate, bound):
            bound = candidate
    return bound


def _upper_bound(specifier: SpecifierSet) -> tuple[Version, bool] | None:
    """Return the tightest upper bound of a specifier set."""
    bound: tuple[Version, bool] | None = None
    for item in specifier:
        if item.operator in ("<=", "<"):
            candidate = (Version(item.version), item.operator == "<=")
        elif item.operator in ("==", "==="):
            candidate = (Version(item.version), True)
        else:
            continue
        if bound is None or _upper_is_tighter(candidate, bound):
            bound = candidate
    return bound


def _lower_is_tighter(
    candidate: tuple[Version, bool],
    current: tuple[Version, bool],
) -> bool:
    """Return whether a lower bound is strictly tighter than another."""
    if candidate[0] != current[0]:
        return candidate[0] > current[0]
    return not candidate[1] and current[1]


def _lower_is_tighter_or_equal(
    candidate: tuple[Version, bool],
    reference: tuple[Version, bool],
) -> bool:
    """Return whether a lower bound is at least as tight as a reference."""
    if candidate[0] != reference[0]:
        return candidate[0] > reference[0]
    return not candidate[1] or reference[1]


def _upper_is_tighter(
    candidate: tuple[Version, bool],
    current: tuple[Version, bool],
) -> bool:
    """Return whether an upper bound is strictly tighter than another."""
    if candidate[0] != current[0]:
        return candidate[0] < current[0]
    return not candidate[1] and current[1]


def _upper_is_tighter_or_equal(
    candidate: tuple[Version, bool],
    reference: tuple[Version, bool],
) -> bool:
    """Return whether an upper bound is at least as tight as a reference."""
    if candidate[0] != reference[0]:
        return candidate[0] < reference[0]
    return not candidate[1] or reference[1]


def _is_specifier_subset(child: SpecifierSet, parent: SpecifierSet) -> bool:
    """Return whether every version allowed by child is also allowed by parent."""
    for item in (*child, *parent):
        if item.operator not in _SUPPORTED_OPERATORS:
            raise AssertionError(f"Unsupported h2 specifier operator: {item.operator!r} in {item}")
        if item.operator in ("==", "==="):
            try:
                Version(item.version)
            except InvalidVersion:
                raise AssertionError(
                    f"Unsupported h2 specifier {item}: wildcard and arbitrary "
                    "equality are not supported"
                ) from None

    child_lower = _lower_bound(child)
    child_upper = _upper_bound(child)
    parent_lower = _lower_bound(parent)
    parent_upper = _upper_bound(parent)

    lower_ok = parent_lower is None or (
        child_lower is not None and _lower_is_tighter_or_equal(child_lower, parent_lower)
    )
    upper_ok = parent_upper is None or (
        child_upper is not None and _upper_is_tighter_or_equal(child_upper, parent_upper)
    )
    return lower_ok and upper_ok


def test_manifest_h2_spec_is_supported_by_active_engine() -> None:
    """The manifest h2 range must be valid for the active Home Assistant engine."""
    manifest_spec = _manifest_h2_specifier()
    engine_spec = _engine_h2_specifier()
    engine_name = ha_compat.httpx.__name__
    engine_version = metadata.version(engine_name)
    assert _is_specifier_subset(manifest_spec, engine_spec), (
        f"Manifest h2 specifier {manifest_spec} is not a subset of "
        f"{engine_name} {engine_version} HTTP/2 specifier {engine_spec}. "
        "Update the manifest h2 bound or raise the minimum Home Assistant version "
        "in hacs.json and tools/compatibility_matrix.json."
    )


def test_installed_h2_is_supported_by_active_engine() -> None:
    """The installed h2 must satisfy the active engine's HTTP/2 specifier.

    CI installs h2 without a pin, so this test fails early when a new h2 major
    release is not yet supported by the Home Assistant HTTPX engine. At runtime
    the integration falls back to HTTP/1.1 instead of failing requests.
    """
    engine_spec = _engine_h2_specifier()
    engine_name = ha_compat.httpx.__name__
    engine_version = metadata.version(engine_name)
    h2_version = metadata.version("h2")
    assert engine_spec.contains(h2_version, prereleases=True), (
        f"Installed h2 {h2_version} is not supported by "
        f"{engine_name} {engine_version} HTTP/2 specifier {engine_spec}. "
        "HTTP/2 falls back to HTTP/1.1 at runtime."
    )


@pytest.mark.parametrize(
    ("child", "parent", "expected"),
    [
        (">=3,<5", ">=3,<5", True),
        (">=4,<5", ">=3,<5", True),
        (">=3,<5", ">=4,<5", False),
        (">=3,<5", ">=3,<6", True),
        (">=3,<6", ">=3,<5", False),
        (">=5,<6", ">=3,<5", False),
        (">3,<5", ">=3,<5", True),
        (">=3,<5", ">3,<5", False),
        ("<5", ">=3,<5", False),
        (">=3,<5", "<5", True),
    ],
)
def test_specifier_subset(child: str, parent: str, expected: bool) -> None:
    """Subset checks cover equal, narrower, wider, and disjoint h2 ranges."""
    assert _is_specifier_subset(SpecifierSet(child), SpecifierSet(parent)) is expected


@pytest.mark.parametrize("spec", ["==3.*", "===foobar"])
def test_specifier_subset_rejects_unsupported_exact_forms(spec: str) -> None:
    """Wildcard and arbitrary equality forms fail with a clear message."""
    with pytest.raises(AssertionError, match="wildcard and arbitrary equality"):
        _is_specifier_subset(SpecifierSet(spec), SpecifierSet(">=3,<5"))
