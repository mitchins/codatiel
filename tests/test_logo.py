"""The optional terminal logo must be safe to redirect or display without motion."""
import io
import runpy
from pathlib import Path

import pytest

LOGOS = Path(__file__).resolve().parents[1] / "docs" / "assets" / "logo"
animation = runpy.run_path(str(LOGOS / "ascii_anim.py"))


def test_piped_logo_ignores_terminal_width(monkeypatch):
    monkeypatch.setenv("COLUMNS", "19")
    output = io.StringIO()
    animation["play"](out=output)
    assert output.getvalue() == (LOGOS / "logo.txt").read_text()


@pytest.mark.parametrize("name,value,animate", [
    ("CI", "", False),
    ("CODATIEL_NO_ANIM", "", False),
    ("NO_COLOR", "1", False),
    ("NO_COLOR", "", True),
    ("TERM", "dumb", False),
])
def test_terminal_animation_opt_out(monkeypatch, name, value, animate):
    for key in ("CI", "NO_COLOR", "CODATIEL_NO_ANIM"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setenv(name, value)
    output = io.StringIO()
    monkeypatch.setattr(output, "isatty", lambda: True)
    assert animation["should_animate"](output) is animate
