"""The translation files match each other and the keys the code uses.

Reads the sources instead of importing them, so it runs with plain pytest.
tests/ha/test_init.py checks the entity names and states of a set up entry.
"""
from __future__ import annotations

import ast
from collections.abc import Iterator
import json
from pathlib import Path
from string import Formatter
from typing import Any

import pytest

INTEGRATION = Path(__file__).parents[1] / "custom_components" / "draytek_vigor"
STRINGS = json.loads((INTEGRATION / "strings.json").read_text(encoding="utf-8"))
LANGUAGES = {
    path.stem: json.loads(path.read_text(encoding="utf-8")) for path in (INTEGRATION / "translations").glob("*.json")
}
MODULES = {path.name: ast.parse(path.read_text(encoding="utf-8")) for path in INTEGRATION.glob("*.py")}
# Home Assistant's own flow helpers abort with these; the code never names them.
HELPER_ABORTS = {"already_configured", "already_in_progress", "reauth_successful", "reconfigure_successful"}


def _flat(data: dict[str, Any], prefix: str = "") -> dict[str, str]:
    flat: dict[str, str] = {}
    for key, value in data.items():
        flat |= _flat(value, f"{prefix}{key}.") if isinstance(value, dict) else {f"{prefix}{key}": value}
    return flat


def _placeholders(text: str) -> set[str]:
    return {name for _, name, _, _ in Formatter().parse(text) if name is not None}


def _keywords(tree: ast.AST, name: str) -> Iterator[ast.expr]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            yield from (keyword.value for keyword in node.keywords if keyword.arg == name)


def _constants(tree: ast.AST, value: ast.expr) -> set[str]:
    """The strings a keyword can carry: a literal, or a variable only set to literals."""
    if isinstance(value, ast.Constant):
        return {value.value}
    assert isinstance(value, ast.Name), f"line {value.lineno}: cannot tell the key from {ast.unparse(value)}"
    assigned = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == value.id for t in node.targets)
    ]
    assert assigned and all(isinstance(node, ast.Constant) for node in assigned), value.id
    return {node.value for node in assigned if isinstance(node, ast.Constant)}


def test_english_and_german_exist() -> None:
    assert {"de", "en"} <= set(LANGUAGES)
    assert LANGUAGES["en"] == STRINGS


@pytest.mark.parametrize("language", sorted(LANGUAGES))
def test_same_keys_and_placeholders(language: str) -> None:
    english, other = _flat(STRINGS), _flat(LANGUAGES[language])
    assert set(other) == set(english)
    assert [key for key, text in other.items() if not text.strip()] == []
    assert {key: _placeholders(text) for key, text in other.items()} == {
        key: _placeholders(text) for key, text in english.items()
    }


def test_exception_keys() -> None:
    used: set[str] = set()
    for tree in MODULES.values():
        for value in _keywords(tree, "translation_key"):
            # An error passed on under another type keeps its key.
            if not (isinstance(value, ast.Attribute) and value.attr == "translation_key"):
                used |= _constants(tree, value)
    assert used == set(STRINGS["exceptions"])


def test_home_assistant_errors_are_translated() -> None:
    """No free English text in an error Home Assistant shows."""
    shown = {"ConfigEntryAuthFailed", "ConfigEntryError", "ConfigEntryNotReady", "HomeAssistantError"}
    shown |= {"ServiceValidationError", "UpdateFailed"}
    for name, tree in MODULES.items():
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in shown:
                keywords = {keyword.arg for keyword in node.keywords}
                assert not node.args, f"{name}:{node.lineno}"
                assert {"translation_domain", "translation_key"} <= keywords, f"{name}:{node.lineno}"


def test_config_flow_keys() -> None:
    tree = MODULES["config_flow.py"]
    config = STRINGS["config"]

    steps = set().union(*(_constants(tree, value) for value in _keywords(tree, "step_id")))
    assert steps == set(config["step"])

    aborts = set().union(*(_constants(tree, value) for value in _keywords(tree, "reason")))
    assert aborts | HELPER_ABORTS == set(config["abort"])

    errors = {
        value.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Dict)
        for key, value in zip(node.keys, node.values, strict=True)
        if isinstance(key, ast.Constant) and key.value == "base" and isinstance(value, ast.Constant)
    }
    assert errors == set(config["error"])
