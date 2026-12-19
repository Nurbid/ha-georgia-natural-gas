"""Portal login cookies must stay off Home Assistant's shared HTTP session."""

from __future__ import annotations

import ast
from pathlib import Path

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "gng"


def _source(name: str) -> str:
    return (COMPONENT / name).read_text(encoding="utf-8")


def _call_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                names.add(func.id)
            elif isinstance(func, ast.Attribute):
                names.add(func.attr)
    return names


def test_setup_entry_creates_a_dedicated_cookie_session() -> None:
    """Config-entry setup must not reuse the shared Home Assistant session."""

    source = _source("__init__.py")
    tree = ast.parse(source)
    calls = _call_names(tree)

    assert "async_get_clientsession" not in source
    assert "async_create_clientsession" in calls
    assert "CookieJar" in source


def test_config_flow_uses_a_short_lived_cookie_session() -> None:
    """Credential checks must not write portal cookies onto the shared session."""

    source = _source("config_flow.py")
    tree = ast.parse(source)
    calls = _call_names(tree)

    assert "async_get_clientsession" not in source
    assert "async_create_clientsession" in calls
    assert "CookieJar" in source
    assert "detach" in calls or "close" in calls
