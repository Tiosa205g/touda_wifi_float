"""TOTP 插件与共享工具单元测试：URI/Google 迁移码解析、二维码编解码、DPAPI、加密备份、双向同步与只读服务。"""

import base64
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import quote

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
import shiboken6
from PySide6.QtCore import QRect, QTimer, Qt
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import QAbstractButton, QApplication, QDialog, QMainWindow, QWidget

from src.config import CfgParse
from src.totp_utils import (
    ClipboardGuard,
    ScreenCaptureOverlay,
    TotpClockSync,
    build_otpauth_uri,
    decode_qr_from_qimage,
    decrypt_backup_payload,
    dpapi_decrypt,
    dpapi_encrypt,
    encrypt_backup_payload,
    generate_totp,
    get_totp_now,
    ms_until_next_second,
    normalize_secret,
    parse_google_migration_uri,
    parse_import_text,
    parse_otpauth_uri,
    render_qr_qpixmap,
    run_totp_import_dialog,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGINS_DIR = REPO_ROOT / "plugins"
if str(PLUGINS_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGINS_DIR))


def _load_totp_module():
    path = PLUGINS_DIR / "TOTP验证器" / "main.py"
    spec = importlib.util.spec_from_file_location("test_totp_plugin_mod", str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


totp_mod = _load_totp_module()


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _pb_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _pb_bytes(field_num: int, data: bytes) -> bytes:
    return _pb_varint((field_num << 3) | 2) + _pb_varint(len(data)) + data


def _pb_int(field_num: int, val: int) -> bytes:
    return _pb_varint((field_num << 3) | 0) + _pb_varint(val)


def test_otpauth_uri_roundtrip_and_totp_generation():
    secret = "JBSWY3DPEHPK3PXP"
    uri = build_otpauth_uri(
        name="GitHub",
        secret=secret,
        issuer="GitHub",
        account="alice@example.com",
        digits=6,
        period=30,
        algorithm="SHA1",
    )
    parsed = parse_otpauth_uri(uri)
    assert parsed is not None
    assert parsed.secret == secret
    assert parsed.issuer == "GitHub"
    assert parsed.account == "alice@example.com"
    assert parsed.digits == 6
    assert parsed.period == 30
    assert parsed.algorithm == "SHA1"

    code, remain, period = generate_totp(secret, at_time=59)
    assert len(code) == 6 and code.isdigit()
    assert remain == 1 and period == 30
    assert normalize_secret("jbsw-y3dp ehpk 3pxp") == secret


def test_google_migration_protobuf_decoder():
    sec1 = base64.b32decode("JBSWY3DPEHPK3PXP")
    sec2 = base64.b32decode("GEZDGNBVGY3TQOJQ")
    otp1 = (
        _pb_bytes(1, sec1)
        + _pb_bytes(2, b"STU:24sanzhang")
        + _pb_bytes(3, b"STU")
        + _pb_int(4, 1)  # SHA1
        + _pb_int(5, 1)  # 6 digits
        + _pb_int(6, 2)  # TOTP
    )
    otp2 = (
        _pb_bytes(1, sec2)
        + _pb_bytes(2, b"alice@github.com")
        + _pb_bytes(3, b"GitHub")
        + _pb_int(4, 2)  # SHA256
        + _pb_int(5, 2)  # 8 digits
        + _pb_int(6, 2)  # TOTP
    )
    hotp_skip = (
        _pb_bytes(1, sec1)
        + _pb_bytes(2, b"hotp-item")
        + _pb_int(6, 1)  # HOTP -> should be skipped
    )
    payload = _pb_bytes(1, otp1) + _pb_bytes(1, otp2) + _pb_bytes(1, hotp_skip)
    uri = "otpauth-migration://offline?data=" + quote(base64.b64encode(payload).decode("ascii"))

    entries = parse_google_migration_uri(uri)
    assert len(entries) == 2
    assert entries[0].secret == "JBSWY3DPEHPK3PXP"
    assert entries[0].issuer == "STU"
    assert entries[0].account == "24sanzhang"
    assert entries[0].digits == 6 and entries[0].algorithm == "SHA1"
    assert entries[1].secret == "GEZDGNBVGY3TQOJQ"
    assert entries[1].digits == 8 and entries[1].algorithm == "SHA256"

    # parse_import_text 也能识别迁移码与纯密钥
    mixed = parse_import_text(f"{uri}\nJBSWY3DPEHPK3PXP\n")
    assert len(mixed) == 3


def test_qr_render_and_decode_roundtrip_without_pil_or_numpy(qapp):
    uri = "otpauth://totp/STU:24sanzhang?secret=JBSWY3DPEHPK3PXP&issuer=STU"
    pm = render_qr_qpixmap(uri, scale=6, border=4)
    assert not pm.isNull()
    decoded = decode_qr_from_qimage(pm.toImage())
    assert uri in decoded


def test_encrypted_backup_roundtrip_and_tamper_rejection():
    entries = [
        {"name": "汕大 WebVPN", "secret": "JBSWY3DPEHPK3PXP", "issuer": "STU", "account": "24test", "digits": 6, "period": 30}
    ]
    enc = encrypt_backup_payload(entries, "StrongPass123!")
    assert enc["format"] == "touda-totp-backup"
    assert decrypt_backup_payload(enc, "StrongPass123!") == entries

    with pytest.raises(ValueError):
        decrypt_backup_payload(enc, "WrongPass")

    tampered = dict(enc)
    ct = bytearray(base64.b64decode(tampered["ciphertext"]))
    ct[0] ^= 0xFF
    tampered["ciphertext"] = base64.b64encode(bytes(ct)).decode("ascii")
    with pytest.raises(ValueError):
        decrypt_backup_payload(tampered, "StrongPass123!")


def test_dpapi_roundtrip_and_corrupted_blob():
    enc = dpapi_encrypt("JBSWY3DPEHPK3PXP")
    assert enc.startswith(("dpapi:", "b64:"))
    assert dpapi_decrypt(enc) == "JBSWY3DPEHPK3PXP"

    with pytest.raises(ValueError):
        dpapi_decrypt("dpapi:not-valid-dpapi-blob!!!")


def test_vault_self_healing_webvpn_sync_and_readonly_service(qapp):
    CfgParse.clear_cache()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        main_toml = tmp / "main.toml"
        main_toml.write_text('[webvpn]\nname = "24sanzhang"\nkey = "JBSWY3DPEHPK3PXP"\n', encoding="utf-8")

        # 预先写入一个损坏的旧 DPAPI WebVPN 绑定条目，验证插件启动自愈不崩溃
        vault_file = tmp / "totp" / "vault.json"
        vault_file.parent.mkdir(parents=True, exist_ok=True)
        vault_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "entries": [
                        {
                            "id": "legacy-webvpn",
                            "name": "汕大 WebVPN",
                            "issuer": "STU WebVPN",
                            "account": "24sanzhang",
                            "group": "校园",
                            "secret_enc": "dpapi:AAAA",
                            "digits": 6,
                            "period": 30,
                            "algorithm": "SHA1",
                            "pinned": True,
                            "is_webvpn_link": True,
                            "created_at": 1700000000,
                            "updated_at": 1700000000,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        fake_wv = MagicMock()
        fake_wv.name = "24sanzhang"
        fake_wv.password = "pwd"
        fake_wv.key = "JBSWY3DPEHPK3PXP"

        class FakeAPI:
            wifi = None
            webvpn = fake_wv
            cfg = CfgParse
            VERSION = "test"
            CFG_DIR = str(tmp)
            MAIN_CFG = str(main_toml)
            LINKS_CFG = str(tmp / "links.toml")
            logger = MagicMock()
            app = qapp
            parent = None

        plg = totp_mod.Plugin()
        assert plg.start(FakeAPI()) is True

        # 只读服务应成功取码且绝不泄露任何密钥字段
        svc = plg.get_totp_service()
        res = svc.get_code("webvpn")
        assert res is not None
        assert len(res["code"]) == 6 and res["code"].isdigit()
        for forbidden in ("secret", "_secret", "secret_enc"):
            assert forbidden not in res
        for meta in svc.list_entries():
            for forbidden in ("secret", "_secret", "secret_enc"):
                assert forbidden not in meta

        # 反向同步：插件内修改绑定密钥应回写 main.toml 并热更新 webvpn
        plg.push_to_webvpn("GEZDGNBVGY3TQOJQ", "24sanzhang")
        assert CfgParse(str(main_toml)).get("webvpn", "key") == "GEZDGNBVGY3TQOJQ"
        fake_wv.update_config.assert_called_with("24sanzhang", "pwd", "GEZDGNBVGY3TQOJQ")

        # 菜单标题必须稳定（不包含 6 位实时口令）
        menu = plg.get_menu()
        labels = [m["function"] for m in menu]
        assert "打开 TOTP 验证器" in labels
        assert any(lbl == "复制：汕大 WebVPN" for lbl in labels)
        assert not any(res["code"] in lbl for lbl in labels)

        # 离屏构建管理面板无异常
        dlg = totp_mod.TotpManagerDialog(plg)
        dlg.rebuild_list()
        dlg.close()
        plg.on_disable()


def test_clipboard_guard_clears_only_when_unchanged(qapp):
    cb = qapp.clipboard()
    ClipboardGuard.copy_code("654321", clear_after_sec=60, app=qapp)
    assert cb.text() == "654321"

    # 若用户复制了其他内容，超时回调不得误清
    cb.setText("user_other_text")
    ClipboardGuard._on_timeout()
    assert cb.text() == "user_other_text"

    # 若剪贴板仍为该口令，超时回调应清空
    ClipboardGuard.copy_code("112233", clear_after_sec=60, app=qapp)
    ClipboardGuard._on_timeout()
    assert cb.text() == ""
    ClipboardGuard.cancel()


def test_screen_capture_overlay_modal_and_hidpi_crop(qapp):
    ov = ScreenCaptureOverlay(parent=None)
    assert isinstance(ov, QDialog)
    assert ov.windowModality() == Qt.ApplicationModal
    assert not ov.testAttribute(Qt.WA_DeleteOnClose)

    # 模拟 2x 高 DPI 截屏缓冲，验证 _to_pixmap_rect 按物理像素精确换算
    pm = QPixmap(200, 100)
    pm.setDevicePixelRatio(2.0)
    pm.fill(QColor(0, 0, 0))
    painter = QPainter(pm)
    painter.fillRect(QRect(50, 25, 40, 20), QColor(255, 0, 0))
    painter.end()
    ov._full_pixmap = pm

    phys = ov._to_pixmap_rect(QRect(50, 25, 40, 20))
    assert phys == QRect(100, 50, 80, 40)
    cropped = pm.copy(phys).toImage()
    assert cropped.pixelColor(10, 10).getRgb()[:3] == (255, 0, 0)
    ov.close()


def test_run_totp_import_dialog_screen_capture_from_modal_and_mainwindow(qapp):
    import time
    from ui.components.frameless_dialog import FramelessDialog

    uri = "otpauth://totp/STU:24sanzhang?secret=JBSWY3DPEHPK3PXP&issuer=STU"
    qr_img = render_qr_qpixmap(uri, scale=6, border=4).toImage()
    cancel_overlay_called = [False]

    class _FakeAcceptOverlay(QDialog):
        def __init__(self, parent=None):
            super().__init__(parent)
            self.setWindowModality(Qt.ApplicationModal)
            self.captured_image = qr_img

        def exec(self):
            return QDialog.Accepted

    class _FakeCancelOverlay(QDialog):
        def __init__(self, parent=None):
            super().__init__(parent)
            self.setWindowModality(Qt.ApplicationModal)
            self.captured_image = None

        def exec(self):
            cancel_overlay_called[0] = True
            return QDialog.Rejected

    def _find_screen_btn(dlg_widget):
        for btn in dlg_widget.findChildren(QAbstractButton):
            if btn.text() == "屏幕框选扫码":
                return btn
        return None

    def _reject_open_dialogs(outer_dlg=None):
        children = []
        for w in QApplication.topLevelWidgets():
            if not isinstance(w, QDialog):
                continue
            try:
                if not shiboken6.isValid(w):
                    continue
                if w is outer_dlg:
                    continue
                if w.isVisible() or w.isModal():
                    children.append(w)
            except RuntimeError:
                continue
        for w in children:
            try:
                if shiboken6.isValid(w):
                    w.reject()
            except RuntimeError:
                pass
        if outer_dlg is not None:
            try:
                if shiboken6.isValid(outer_dlg):
                    outer_dlg.reject()
            except RuntimeError:
                pass

    def _stop_timers(timers: list[QTimer]):
        for t in timers:
            try:
                if shiboken6.isValid(t):
                    t.stop()
            except RuntimeError:
                pass
        timers.clear()

    # 1. 从模态 FramelessDialog（模拟 TotpManagerDialog.exec()）启动扫码导入：不崩溃、不误删 dlg、成功识别二维码
    outer = FramelessDialog()
    captured_entries = []
    cb_errors: list[BaseException] = []
    p1_timers: list[QTimer] = []

    def _trigger_import():
        poll_timer = QTimer(outer)
        poll_timer.setInterval(25)
        deadline = time.monotonic() + 5.0
        p1_timers.append(poll_timer)

        def _poll_click_screen():
            try:
                active = QApplication.activeModalWidget()
                if isinstance(active, FramelessDialog) and active is not outer:
                    btn = _find_screen_btn(active)
                    if btn is not None:
                        poll_timer.stop()
                        btn.click()
                        return
                if time.monotonic() >= deadline:
                    poll_timer.stop()
                    cb_errors.append(TimeoutError("inner import dialog did not become active in time"))
                    _reject_open_dialogs(outer)
            except BaseException as exc:
                poll_timer.stop()
                cb_errors.append(exc)
                _reject_open_dialogs(outer)

        poll_timer.timeout.connect(_poll_click_screen)
        poll_timer.start()

        try:
            with patch("src.totp_utils.ScreenCaptureOverlay", _FakeAcceptOverlay):
                res = run_totp_import_dialog(parent=outer, webvpn_mode=False)
                captured_entries.extend(res)
            assert shiboken6.isValid(outer)
            assert outer.windowOpacity() == pytest.approx(1.0)
        except BaseException as exc:
            cb_errors.append(exc)
        finally:
            _stop_timers(p1_timers)
            if shiboken6.isValid(outer):
                outer.accept()

    p1_watchdog = QTimer(outer)
    p1_watchdog.setSingleShot(True)
    p1_watchdog.setInterval(8000)

    def _p1_timeout():
        cb_errors.append(TimeoutError("modal import dialog timed out"))
        _stop_timers(p1_timers)
        _reject_open_dialogs(outer)

    p1_watchdog.timeout.connect(_p1_timeout)
    p1_timers.append(p1_watchdog)
    p1_watchdog.start()

    try:
        QTimer.singleShot(30, _trigger_import)
        outer.exec()
    finally:
        _stop_timers(p1_timers)
        if shiboken6.isValid(outer):
            outer.close()

    assert not cb_errors, f"modal capture callback error: {cb_errors[0]!r}"
    assert len(captured_entries) == 1
    assert captured_entries[0].secret == "JBSWY3DPEHPK3PXP"

    # 2. 从非模态 QMainWindow（模拟 SettingsWindow）启动扫码并取消：恢复窗口可见与 dlg 透明度且保持有效
    mw = QMainWindow()
    child = QWidget(mw)
    mw.setCentralWidget(child)
    mw.show()
    qapp.processEvents()

    import_dlg_ref = []
    cancel_errors: list[BaseException] = []
    p2_timers: list[QTimer] = []

    click_poll = QTimer(mw)
    click_poll.setInterval(25)
    click_deadline = time.monotonic() + 5.0
    p2_timers.append(click_poll)

    restore_poll = QTimer(mw)
    restore_poll.setInterval(25)
    restore_deadline = [0.0]
    p2_timers.append(restore_poll)

    def _poll_verify_restored_and_reject():
        try:
            dlg_obj = import_dlg_ref[0] if import_dlg_ref else None
            if dlg_obj is None or not shiboken6.isValid(dlg_obj):
                restore_poll.stop()
                cancel_errors.append(AssertionError("import dialog destroyed unexpectedly"))
                _reject_open_dialogs()
                return
            if (
                cancel_overlay_called[0]
                and mw.isVisible()
                and dlg_obj.windowOpacity() >= 0.99
            ):
                restore_poll.stop()
                try:
                    assert dlg_obj.windowOpacity() == pytest.approx(1.0)
                    assert mw.isVisible()
                except BaseException as exc:
                    cancel_errors.append(exc)
                finally:
                    if shiboken6.isValid(dlg_obj):
                        dlg_obj.reject()
                return
            if time.monotonic() >= restore_deadline[0]:
                restore_poll.stop()
                cancel_errors.append(TimeoutError("window/opacity restore after cancel timed out"))
                if shiboken6.isValid(dlg_obj):
                    dlg_obj.reject()
        except BaseException as exc:
            restore_poll.stop()
            cancel_errors.append(exc)
            _reject_open_dialogs()

    restore_poll.timeout.connect(_poll_verify_restored_and_reject)

    def _poll_click_screen_then_close():
        try:
            active = QApplication.activeModalWidget()
            if isinstance(active, FramelessDialog):
                btn = _find_screen_btn(active)
                if btn is not None:
                    click_poll.stop()
                    import_dlg_ref.append(active)
                    restore_deadline[0] = time.monotonic() + 5.0
                    restore_poll.start()
                    btn.click()
                    return
            if time.monotonic() >= click_deadline:
                click_poll.stop()
                cancel_errors.append(TimeoutError("mainwindow import dialog did not become active in time"))
                _reject_open_dialogs()
        except BaseException as exc:
            click_poll.stop()
            cancel_errors.append(exc)
            _reject_open_dialogs()

    click_poll.timeout.connect(_poll_click_screen_then_close)
    click_poll.start()

    p2_watchdog = QTimer(mw)
    p2_watchdog.setSingleShot(True)
    p2_watchdog.setInterval(8000)

    def _p2_timeout():
        cancel_errors.append(TimeoutError("cancel capture dialog timed out"))
        _stop_timers(p2_timers)
        _reject_open_dialogs()

    p2_watchdog.timeout.connect(_p2_timeout)
    p2_timers.append(p2_watchdog)
    p2_watchdog.start()

    try:
        with patch("src.totp_utils.ScreenCaptureOverlay", _FakeCancelOverlay):
            res_cancel = run_totp_import_dialog(parent=child, webvpn_mode=True)
    finally:
        _stop_timers(p2_timers)
        mw_visible = mw.isVisible()
        if shiboken6.isValid(mw):
            mw.close()

    assert not cancel_errors, f"cancel capture callback error: {cancel_errors[0]!r}"
    assert res_cancel == []
    assert mw_visible


def test_generate_totp_rfc6238_and_clock_offset():
    # RFC 6238 SHA1 标准测试密钥 ("12345678901234567890" 的 Base32 编码)
    rfc_secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    try:
        TotpClockSync.reset(clear_listeners=True)

        code_59, remain_59, period_59 = generate_totp(rfc_secret, digits=6, period=30, algorithm="SHA1", at_time=59)
        assert code_59 == "287082"
        assert remain_59 == 1 and period_59 == 30

        code_1111, remain_1111, _ = generate_totp(rfc_secret, digits=6, period=30, algorithm="SHA1", at_time=1111111109)
        assert code_1111 == "081804"
        assert remain_1111 == 1

        # 应用 +28.5s 偏移后，未传 at_time 的 generate_totp 应与 at_time=base+28.5 完全一致
        # 注：1_700_000_020 % 30 == 10，加 28.5s 后跨入下一个 30s 窗口
        base_wall = 1_700_000_020.0
        with patch("src.totp_utils.time.time", return_value=base_wall), patch(
            "src.totp_utils.time.monotonic", return_value=1000.0
        ):
            TotpClockSync.apply_offset(28.5, source="NTP (mock)")
            synced_code, synced_rem, _ = generate_totp(rfc_secret)
            expected_code, expected_rem, _ = generate_totp(rfc_secret, at_time=base_wall + 28.5)
            assert synced_code == expected_code
            assert synced_rem == expected_rem

            # use_clock_sync=False 忽略偏移，使用原始本机时间
            raw_code, raw_rem, _ = generate_totp(rfc_secret, use_clock_sync=False)
            raw_expected, raw_exp_rem, _ = generate_totp(rfc_secret, at_time=base_wall)
            assert raw_code == raw_expected
            assert raw_rem == raw_exp_rem
            assert synced_code != raw_code
    finally:
        TotpClockSync.reset(clear_listeners=True)


def test_clock_sync_ntp_http_fallback_and_clock_jump_guard():
    try:
        TotpClockSync.reset(clear_listeners=True)

        # 1. 多 NTP 样本一致时取均值收敛
        ntp_map = {
            "ntp.aliyun.com": (28.48, 0.08),
            "ntp.tencent.com": (28.52, 0.05),
            "cn.pool.ntp.org": (28.50, 0.15),
            "time.windows.com": (28.55, 0.25),
        }
        with patch("src.totp_utils._query_ntp_offset", side_effect=lambda h, timeout=1.2: ntp_map.get(h)):
            ok = TotpClockSync.sync_now(force=True)
            assert ok is True
            st = TotpClockSync.get_status()
            assert st["synced"] is True
            assert st["source"].startswith("NTP (")
            assert st["offset_sec"] == pytest.approx(28.50, abs=0.05)

        # 2. NTP 全部失败时自动降级到 HTTP Date
        TotpClockSync.reset(clear_listeners=True)
        with patch("src.totp_utils._query_ntp_offset", return_value=None), patch(
            "src.totp_utils._query_http_offset", return_value=(12.3, 0.08)
        ):
            ok = TotpClockSync.sync_now(force=True)
            assert ok is True
            st = TotpClockSync.get_status()
            assert st["synced"] is True
            assert st["source"].startswith("HTTP (")
            assert st["offset_sec"] == pytest.approx(12.3, abs=0.01)

        # 3. 模拟用户手动修复 Windows 系统时间（本机时钟突然向前跳变 +28.5s）：应立即归零旧偏移防止双倍叠加
        TotpClockSync.reset(clear_listeners=True)
        clock_state = {"wall": 1_700_000_000.0, "mono": 500.0}
        with patch("src.totp_utils.time.time", side_effect=lambda: clock_state["wall"]), patch(
            "src.totp_utils.time.monotonic", side_effect=lambda: clock_state["mono"]
        ), patch.object(TotpClockSync, "sync_async") as mock_resync:
            TotpClockSync.apply_offset(28.5, source="NTP (mock)")
            assert get_totp_now() == pytest.approx(1_700_000_028.5)

            # 用户同步系统时间：wall 跳变 +28.5s，mono 仅前进 1s
            clock_state["wall"] += 29.5
            clock_state["mono"] += 1.0
            now_after_fix = get_totp_now()
            assert now_after_fix == pytest.approx(clock_state["wall"])
            assert TotpClockSync.get_status()["offset_sec"] == pytest.approx(0.0)
            mock_resync.assert_called_once_with(force=True)

        # 4. 模拟休眠唤醒（wall 跳变 +3600s，mono 暂停未走）：应保留当前偏移并触发重校准，绝不算成负偏移
        TotpClockSync.reset(clear_listeners=True)
        clock_state = {"wall": 1_700_000_000.0, "mono": 500.0}
        with patch("src.totp_utils.time.time", side_effect=lambda: clock_state["wall"]), patch(
            "src.totp_utils.time.monotonic", side_effect=lambda: clock_state["mono"]
        ), patch.object(TotpClockSync, "sync_async") as mock_resync:
            TotpClockSync.apply_offset(28.5, source="NTP (mock)")
            clock_state["wall"] += 3600.0
            now_after_wake = get_totp_now()
            assert now_after_wake == pytest.approx(clock_state["wall"] + 28.5)
            assert TotpClockSync.get_status()["offset_sec"] == pytest.approx(28.5)
            mock_resync.assert_called_once_with(force=True)
    finally:
        TotpClockSync.reset(clear_listeners=True)


def test_ms_until_next_second_alignment():
    # 59.015 -> 距离 60.000 还有 985ms，加 15ms 缓冲 = 1000ms
    assert 1000 <= ms_until_next_second(59.015) <= 1001
    # 59.750（二进制精确表示）-> 距离 60.000 还有 250ms，加 15ms 缓冲 = 265ms
    assert ms_until_next_second(59.750) == 265
    # 59.900 -> 约 115~116ms（含二进制浮点 ceil 裕量）
    assert 115 <= ms_until_next_second(59.900) <= 116
    # 60.000 -> 整秒边界，下一次应落在 61.015（1015ms）
    assert ms_until_next_second(60.000) == 1015
    # 任意相位下 t + delay_ms/1000 必定严格跨入下一整秒
    for frac in (0.0, 0.001, 0.25, 0.5, 0.985, 0.999):
        t = 1_700_000_059.0 + frac
        delay = ms_until_next_second(t)
        assert int(t + delay / 1000.0) >= int(t) + 1


def test_totp_dialog_clock_banner_precise_timer_and_custom_period(qapp):
    CfgParse.clear_cache()
    try:
        TotpClockSync.reset(clear_listeners=True)
        TotpClockSync.apply_offset(28.5, source="NTP (ntp.tencent.com)")

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            main_toml = tmp / "main.toml"
            main_toml.write_text("[webvpn]\n", encoding="utf-8")

            class FakeAPI:
                wifi = None
                webvpn = None
                cfg = CfgParse
                VERSION = "test"
                CFG_DIR = str(tmp)
                MAIN_CFG = str(main_toml)
                LINKS_CFG = str(tmp / "links.toml")
                logger = MagicMock()
                app = qapp
                parent = None

            with patch.object(TotpClockSync, "sync_async"):
                plg = totp_mod.Plugin()
                assert plg.start(FakeAPI()) is True
                entry = plg.vault.add_entry(name="Custom45", secret="JBSWY3DPEHPK3PXP", period=45)

                dlg = totp_mod.TotpManagerDialog(plg)
                assert dlg._tick_timer.isSingleShot() is True
                assert dlg._tick_timer.timerType() == Qt.PreciseTimer
                assert "本机慢 28.5s" in dlg.clock_pill.text()
                dlg.close()

                # 编辑自定义周期 45s 条目时应完整保留 45s 而不被重置为 30s
                edit_dlg = totp_mod._EntryEditDialog(entry)
                assert edit_dlg.cmb_period.currentData() == 45
                edit_dlg.close()
                plg.on_disable()
    finally:
        TotpClockSync.reset(clear_listeners=True)


def test_totp_plugin_popover_shortcut_and_host_notify(qapp):
    """验证 TOTP 验证器插件浮卡快捷入口元数据安全性、时钟状态、宿主联动通知与回调打开窗口。"""
    from qfluentwidgets import FluentIcon as FIF
    from src.plugin_manager import Manager

    CfgParse.clear_cache()
    plg = None
    try:
        TotpClockSync.reset(clear_listeners=True)
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            main_toml = tmp / "main.toml"
            main_toml.write_text("[webvpn]\n", encoding="utf-8")

            fake_parent = MagicMock()
            fake_pm = Manager.__new__(Manager)
            fake_pm.notify_popover_shortcuts_changed = MagicMock()

            class FakeAPI:
                wifi = None
                webvpn = None
                cfg = CfgParse
                VERSION = "test"
                CFG_DIR = str(tmp)
                MAIN_CFG = str(main_toml)
                LINKS_CFG = str(tmp / "links.toml")
                logger = MagicMock()
                app = qapp
                parent = fake_parent
                pm = fake_pm

            with patch.object(TotpClockSync, "sync_async"):
                plg = totp_mod.Plugin()
                assert plg.start(FakeAPI()) is True
                fake_pm.plugins = [
                    {"id": "TOTP验证器", "name": "TOTP验证器", "object": plg},
                ]

                # 1. 空保险库时返回默认快捷入口
                shortcuts = fake_pm.get_popover_shortcuts()
                assert len(shortcuts) == 1
                sc = shortcuts[0]
                assert sc["id"] == "totp_authenticator"
                assert sc["label"] == "TOTP 验证器"
                assert sc["icon"] is FIF.FINGERPRINT
                assert sc["badge"] == ""
                assert sc["tone"] == "default"
                assert "暂无令牌" in sc["tooltip"]

                # 2. 添加置顶与 WebVPN 绑定条目，并应用时钟偏移；严禁泄露密钥与实时口令
                pinned_secret = "JBSWY3DPEHPK3PXP"
                wv_secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
                plg.vault.add_entry(name="GitHub", secret=pinned_secret, pinned=True)
                plg.vault.add_entry(name="STU WebVPN", secret=wv_secret, is_webvpn_link=True)
                TotpClockSync.apply_offset(5.2, source="NTP (mock)")

                sc_loaded = fake_pm.get_popover_shortcuts()[0]
                tip = sc_loaded["tooltip"]
                assert "已管理 2 个动态口令账号" in tip
                assert "含 WebVPN 绑定" in tip
                assert "置顶令牌：GitHub" in tip
                assert "已自动修正（本机慢 5.2s）" in tip

                code_pinned, _, _ = generate_totp(pinned_secret)
                code_wv, _, _ = generate_totp(wv_secret)
                exposed = "\n".join([sc_loaded["label"], sc_loaded["badge"], tip])
                assert pinned_secret not in exposed
                assert wv_secret not in exposed
                assert code_pinned not in exposed
                assert code_wv not in exposed

                # 3. notify_menu_changed 同时通知菜单与浮卡快捷入口刷新
                plg.notify_menu_changed()
                fake_parent._refresh_dynamic_menus.assert_called_once_with(force=True)
                fake_pm.notify_popover_shortcuts_changed.assert_called_once()

                # 4. 点击快捷入口回调打开非模态 TotpManagerDialog
                sc_loaded["callback"]()
                qapp.processEvents()
                assert isinstance(plg._dialog, totp_mod.TotpManagerDialog)
                assert plg._dialog.isVisible() is True
    finally:
        if plg is not None:
            plg.on_disable()
        TotpClockSync.reset(clear_listeners=True)

