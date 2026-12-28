"""全屏窗口检测与规则匹配纯逻辑单元测试。"""

import pytest

from src.fullscreen_monitor import (
    FULLSCREEN_HIDE_MODE_ALL,
    FULLSCREEN_HIDE_MODE_LIST,
    FULLSCREEN_HIDE_MODE_OFF,
    FullscreenWindowInfo,
    format_fullscreen_label,
    is_fullscreen_window_geometry,
    is_rect_covering_monitor,
    matches_fullscreen_rule,
    normalize_fullscreen_hide_apps,
    normalize_fullscreen_hide_mode,
    normalize_fullscreen_rule,
    should_hide_for_fullscreen,
)

_WS_MAXIMIZE = 0x01000000
_WS_CAPTION = 0x00C00000
_WS_THICKFRAME = 0x00040000
_WS_POPUP = 0x80000000


def _make_info(
    proc: str = "chrome.exe",
    rule_key: str = "chrome.exe",
    win_class: str = "Chrome_WidgetWin_1",
    title: str = "Video",
) -> FullscreenWindowInfo:
    return FullscreenWindowInfo(
        hwnd=12345,
        process_name=proc,
        rule_key=rule_key,
        window_class=win_class,
        title=title,
        monitor_rect=(0, 0, 1920, 1080),
    )


def test_normalize_mode_and_rules():
    assert normalize_fullscreen_hide_mode(None) == FULLSCREEN_HIDE_MODE_LIST
    assert normalize_fullscreen_hide_mode("") == FULLSCREEN_HIDE_MODE_LIST
    assert normalize_fullscreen_hide_mode("invalid") == FULLSCREEN_HIDE_MODE_LIST
    assert normalize_fullscreen_hide_mode("ALL") == FULLSCREEN_HIDE_MODE_ALL
    assert normalize_fullscreen_hide_mode(" off ") == FULLSCREEN_HIDE_MODE_OFF
    assert normalize_fullscreen_hide_mode("list") == FULLSCREEN_HIDE_MODE_LIST

    assert normalize_fullscreen_rule("") == ""
    assert normalize_fullscreen_rule('  "  "  ') == ""
    assert normalize_fullscreen_rule("Chrome") == "chrome.exe"
    assert normalize_fullscreen_rule('"C:\\Program Files\\App\\PotPlayerMini64.exe"') == "potplayermini64.exe"
    assert normalize_fullscreen_rule("/usr/bin/mpv") == "mpv.exe"
    assert normalize_fullscreen_rule("  CLASS:  MediaPlayerClassicW ") == "class:mediaplayerclassicw"
    assert normalize_fullscreen_rule("class:") == ""

    assert normalize_fullscreen_hide_apps(None) == []
    assert normalize_fullscreen_hide_apps("Chrome, chrome.exe; YuanShen\nclass:FooBar\n") == [
        "chrome.exe",
        "yuanshen.exe",
        "class:foobar",
    ]
    assert normalize_fullscreen_hide_apps(["  mpv ", "C:\\a\\mpv.exe", "VLC.EXE", ""]) == [
        "mpv.exe",
        "vlc.exe",
    ]


def test_matches_and_should_hide_for_fullscreen():
    chrome = _make_info()
    uwp_fallback = _make_info(proc="", rule_key="class:unitywndclass", win_class="UnityWndClass", title="Game")

    assert matches_fullscreen_rule(chrome, "CHROME") is True
    assert matches_fullscreen_rule(chrome, "chrome.exe") is True
    assert matches_fullscreen_rule(chrome, "class:chrome_widgetwin_1") is True
    assert matches_fullscreen_rule(chrome, "firefox.exe") is False
    assert matches_fullscreen_rule(uwp_fallback, "class:unitywndclass") is True
    assert matches_fullscreen_rule(uwp_fallback, "unity.exe") is False

    assert should_hide_for_fullscreen(FULLSCREEN_HIDE_MODE_OFF, ["chrome.exe"], chrome) is False
    assert should_hide_for_fullscreen(FULLSCREEN_HIDE_MODE_ALL, [], chrome) is True
    assert should_hide_for_fullscreen(FULLSCREEN_HIDE_MODE_ALL, [], None) is False
    assert should_hide_for_fullscreen(FULLSCREEN_HIDE_MODE_LIST, ["firefox.exe"], chrome) is False
    assert should_hide_for_fullscreen(FULLSCREEN_HIDE_MODE_LIST, ["Chrome"], chrome) is True
    assert should_hide_for_fullscreen(FULLSCREEN_HIDE_MODE_LIST, ["chrome.exe"], None) is False


def test_format_fullscreen_label():
    short = _make_info(proc="vlc.exe")
    assert format_fullscreen_label(short) == "vlc.exe"
    long_info = _make_info(proc="SuperLongApplicationNameExecutable.exe")
    label = format_fullscreen_label(long_info, max_len=16)
    assert len(label) == 16
    assert label.endswith("…")


def test_fullscreen_window_geometry_taskbar_and_no_taskbar():
    mon = (0, 0, 1920, 1080)
    work_with_taskbar = (0, 0, 1920, 1040)
    work_no_taskbar = (0, 0, 1920, 1080)

    assert is_rect_covering_monitor((0, 0, 1920, 1080), mon) is True
    assert is_rect_covering_monitor((-1, -1, 1919, 1079), mon, tolerance=2) is True
    assert is_rect_covering_monitor((0, 0, 1920, 1040), mon, tolerance=2) is False
    assert is_rect_covering_monitor((0, 0, 0, 0), mon) is False

    # 有任务栏屏幕：普通最大化窗口止于工作区，不覆盖任务栏 -> False
    assert (
        is_fullscreen_window_geometry(
            (0, 0, 1920, 1040),
            mon,
            work_with_taskbar,
            style=_WS_MAXIMIZE | _WS_CAPTION | _WS_THICKFRAME,
            is_zoomed=True,
        )
        is False
    )
    # 有任务栏屏幕：F11/无边框全屏覆盖整屏 -> True
    assert (
        is_fullscreen_window_geometry(
            (0, 0, 1920, 1080),
            mon,
            work_with_taskbar,
            style=_WS_POPUP,
            is_zoomed=False,
        )
        is True
    )
    # 无任务栏副屏/自动隐藏任务栏：带标题栏且可调大小的最大化窗口 -> False
    assert (
        is_fullscreen_window_geometry(
            (0, 0, 1920, 1080),
            mon,
            work_no_taskbar,
            style=_WS_MAXIMIZE | _WS_CAPTION | _WS_THICKFRAME,
            is_zoomed=True,
        )
        is False
    )
    # 无任务栏副屏/自动隐藏任务栏：无边框/独占全屏 -> True
    assert (
        is_fullscreen_window_geometry(
            (0, 0, 1920, 1080),
            mon,
            work_no_taskbar,
            style=_WS_POPUP,
            is_zoomed=False,
        )
        is True
    )
