"""GDI+ helper HWND must never be demoted/shown (taskbar twin)."""
from orchestrator.processctl import is_helper_top_level_window


def test_gdi_plus_window_is_helper() -> None:
    assert is_helper_top_level_window("GDI+ Window (metaeditor64.exe)", "GDI+ Hook Window Class")
    assert is_helper_top_level_window("GDI+ Window", "")
    assert is_helper_top_level_window("", "GDI+ Hook Window Class")


def test_real_metaeditor_is_not_helper() -> None:
    assert not is_helper_top_level_window("MetaEditor", "MetaEditor64")
    assert not is_helper_top_level_window("terminal64", "MetaQuotes::MetaTrader::5.00")


def test_ime_is_helper() -> None:
    assert is_helper_top_level_window("Default IME", "")
