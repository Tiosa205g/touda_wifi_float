"""全局 pytest 夹具：在每个测试后恢复被修改的全局主题与配色状态，避免跨用例串扰。"""

from __future__ import annotations

import sys

import pytest


@pytest.fixture(autouse=True)
def _isolate_global_theme_state():
    """若测试修改了 ui.theme 或 qfluentwidgets 全局主题状态，测试结束后自动还原。"""
    theme_mod = sys.modules.get("ui.theme")
    qcfg_mod = sys.modules.get("qfluentwidgets.common.config")

    if theme_mod is not None:
        orig_mode = theme_mod.get_current_theme_mode()
        orig_scheme = theme_mod.get_current_color_scheme_id()
        orig_accent_mode = theme_mod.get_current_accent_mode()
        orig_custom_accent = theme_mod.get_current_custom_accent()
    else:
        orig_mode = None
        orig_scheme = None
        orig_accent_mode = None
        orig_custom_accent = None

    orig_qtheme = qcfg_mod.qconfig.themeMode.value if qcfg_mod is not None else None

    try:
        yield
    finally:
        theme_mod_after = sys.modules.get("ui.theme")
        qcfg_mod_after = sys.modules.get("qfluentwidgets.common.config")

        if theme_mod_after is not None:
            target_mode = orig_mode if orig_mode is not None else theme_mod_after.DEFAULT_THEME_MODE
            target_scheme = orig_scheme if orig_scheme is not None else theme_mod_after.DEFAULT_COLOR_SCHEME
            target_accent_mode = (
                orig_accent_mode if orig_accent_mode is not None else theme_mod_after.DEFAULT_ACCENT_MODE
            )
            target_custom_accent = (
                orig_custom_accent if orig_custom_accent is not None else theme_mod_after.DEFAULT_CUSTOM_ACCENT
            )
            changed = (
                theme_mod_after.get_current_theme_mode() != target_mode
                or theme_mod_after.get_current_color_scheme_id() != target_scheme
                or theme_mod_after.get_current_accent_mode() != target_accent_mode
                or theme_mod_after.get_current_custom_accent() != target_custom_accent
            )
            if changed:
                theme_mod_after.apply_app_theme(
                    theme_mode=target_mode,
                    color_scheme=target_scheme,
                    accent_mode=target_accent_mode,
                    custom_accent=target_custom_accent,
                )

        if qcfg_mod_after is not None:
            from qfluentwidgets import Theme, setTheme

            target_qtheme = orig_qtheme if orig_qtheme is not None else Theme.LIGHT
            if qcfg_mod_after.qconfig.themeMode.value != target_qtheme:
                setTheme(target_qtheme)
