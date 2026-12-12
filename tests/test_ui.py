"""ui.py helpers that need no display."""
import json

import pytest

import ui


def test_fit_geometry_keeps_a_window_that_fits():
    assert ui.fit_geometry("1200x800+100+50", 1920, 1080, 800, 500) == "1200x800+100+50"


def test_fit_geometry_moves_a_window_from_a_missing_monitor_back():
    assert ui.fit_geometry("1600x1000+2500+40", 1920, 1080, 800, 500) == "1600x1000+320+40"


def test_fit_geometry_shrinks_to_the_screen_and_keeps_the_minimum():
    assert ui.fit_geometry("3000x2000+0+0", 1366, 768, 800, 500) == "1366x768+0+0"
    assert ui.fit_geometry("100x100+10+10", 1366, 768, 800, 500) == "800x500+10+10"


@pytest.mark.parametrize("bad", ["", "garbage", "800x600", "x+1+2"])
def test_fit_geometry_rejects_unparsable(bad):
    assert ui.fit_geometry(bad, 1920, 1080, 800, 500) is None


def test_ui_state_round_trip(tmp_path):
    state = ui.UiState(geometry="1000x700+5+6", zoomed=True, list_width=320, console_height=200,
                       theme=ui.THEME_DARK)
    state.save(str(tmp_path))
    assert ui.UiState.load(str(tmp_path)) == state


def test_ui_state_ignores_broken_or_wrong_values(tmp_path):
    assert ui.UiState.load(str(tmp_path)) == ui.UiState()             # no file yet
    (tmp_path / ui.UiState.FILENAME).write_text("{not json")
    assert ui.UiState.load(str(tmp_path)) == ui.UiState()
    (tmp_path / ui.UiState.FILENAME).write_text(json.dumps(
        {"geometry": 5, "list_width": "wide", "theme": "purple", "zoomed": True}))
    state = ui.UiState.load(str(tmp_path))
    assert state == ui.UiState(zoomed=True)                            # only the valid value is kept


def test_resolve_theme(monkeypatch):
    assert ui.resolve_theme(ui.THEME_LIGHT) == ui.THEME_LIGHT
    assert ui.resolve_theme(ui.THEME_DARK) == ui.THEME_DARK
    monkeypatch.setattr(ui, "detect_dark_mode", lambda: True)
    assert ui.resolve_theme(ui.THEME_SYSTEM) == ui.THEME_DARK
    monkeypatch.setattr(ui, "detect_dark_mode", lambda: None)          # unknown: light
    assert ui.resolve_theme(ui.THEME_SYSTEM) == ui.THEME_LIGHT


def test_palettes_have_the_same_keys():
    assert ui.PALETTES[ui.THEME_LIGHT].keys() == ui.PALETTES[ui.THEME_DARK].keys()


def test_chips_and_icons_have_the_requested_size():
    width = ui.chip_width(["outtake", "delete"], 24)
    assert ui.tag_chip("outtake", "#2f6fd6", 24, width).size == (width, 24)
    for name in ("folder", "outtake", "delete", "move", "compare", "keyboard", "console"):
        img = ui.icon(name, "#000000", 20)
        assert img.size == (20, 20) and img.getbbox() is not None      # something is drawn
